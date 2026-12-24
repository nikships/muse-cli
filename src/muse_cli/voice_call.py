"""Voice call signaling: ULLC Compact Thrift, media endpoint and call lifecycle.

`voice.calls.join` takes base64 of two concatenated Compact Thrift structs: a
header (client session, transaction id) and a body holding the JOIN request.
The field ids below were read from the web bundle; which optional fields the
server requires, and the media itself (ICE, DTLS, RTP), are unverified. See
docs/PROTOCOL.md.
"""
import base64
import json
import logging
import secrets
import socket
import threading
import time
import uuid
from concurrent.futures import Future, wait
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone

from . import media
from .gateway import AuthError, GatewayError

log = logging.getLogger(__name__)

# Thrift compact type ids.
_STOP, _TRUE, _FALSE, _BYTE, _I16, _I32, _I64, _DOUBLE, _BINARY, _LIST, _SET, _MAP, _STRUCT = range(13)

# Header struct.
H_CLIENT_SESSION_ID, H_SERVER_INFO_DATA, H_TRANSACTION_ID = 1, 2, 3
# Body struct.
B_JOIN_REQUEST, B_JOIN_RESPONSE = 1, 2
# JOIN request.
J_CLIENT_UFRAG, J_SERVER_UFRAG, J_SECRETS, J_CLIENT_DTLS_FINGERPRINT = 1, 2, 3, 4
J_SERVER_PUBLIC_KEY, J_EDGERAY_VIP, J_APP_MESSAGES, J_CLIENT_DTLS_MODE = 5, 6, 7, 8
J_AUDIO_TRACK_TYPE, J_VIDEO_TRACK_TYPE, J_VIP_TYPE, J_ENABLE_DTLS_IN_STUN = 11, 12, 13, 14
J_AI_SESSION_CALLING_PARAMS, J_USE_CASE = 16, 17
J_CLIENT_AUDIO_SSRC = 20
S_CLIENT_ICE_PWD, S_SERVER_ICE_PWD, S_SERVER_PRIVATE_KEY = 2, 3, 4
# JOIN response.
R_SERVER_UFRAG, R_VIP_IP4, R_VIP_IP6 = 1, 2, 3

DTLS_ACTIVE, DTLS_PASSIVE = 1, 2
TRACK_UNKNOWN, TRACK_GENAI_AUDIO = 0, 1
HATCH_USE_CASE = 26
META_AI_CALLEE = "156025504001094"
COSMOS_OPUS_PT = 111
VIP_TYPES = {"UNKNOWN": 0, "META_AI_AT_GEDGE": 1, "META_AI": 2, "WAVEFORM": 3, "SG": 4,
             "SG_AT_GEDGE": 5, "KEPLER": 6, "MNEMO": 7, "HATCH": 8}


class VoiceCallError(Exception):
    """A call failed. `kind` is "auth" when the login has expired."""

    def __init__(self, message, kind=None):
        super().__init__(message)
        self.kind = kind


class _Writer:
    def __init__(self):
        self.buf = bytearray()
        self.last = 0
        self.stack = []

    def varint(self, n):
        while n > 0x7F:
            self.buf.append((n & 0x7F) | 0x80)
            n >>= 7
        self.buf.append(n)

    def i32(self, v):
        self.varint(((v << 1) ^ (v >> 31)) & 0xFFFFFFFF)

    def i64(self, v):
        self.varint(((v << 1) ^ (v >> 63)) & 0xFFFFFFFFFFFFFFFF)

    def binary(self, b):
        self.varint(len(b))
        self.buf += b

    def string(self, s):
        self.binary(s.encode())

    def struct_begin(self):
        self.stack.append(self.last)
        self.last = 0

    def struct_end(self):
        self.last = self.stack.pop()

    def field(self, fid, ftype):
        delta = fid - self.last
        if 0 < delta <= 15:
            self.buf.append((delta << 4) | ftype)
        else:
            self.buf.append(ftype)
            self.i32(fid)
        self.last = fid

    def stop(self):
        self.buf.append(_STOP)


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0
        self.last = 0
        self.stack = []

    def byte(self):
        if self.pos >= len(self.data):
            raise VoiceCallError("truncated JOIN reply")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def varint(self):
        n = shift = 0
        while True:
            b = self.byte()
            n |= (b & 0x7F) << shift
            if not b & 0x80:
                return n
            shift += 7

    def i32(self):
        n = self.varint()
        return (n >> 1) ^ -(n & 1)

    def binary(self):
        n = self.varint()
        out = self.data[self.pos:self.pos + n]
        if len(out) != n:
            raise VoiceCallError("truncated JOIN reply")
        self.pos += n
        return out

    def string(self):
        return self.binary().decode("utf-8", "replace")

    def struct_begin(self):
        self.stack.append(self.last)
        self.last = 0

    def struct_end(self):
        self.last = self.stack.pop()

    def field(self):
        b = self.byte()
        if b == _STOP:
            return None
        ftype = b & 0x0F
        delta = b >> 4
        fid = self.last + delta if delta else self.i32()
        self.last = fid
        return fid, ftype

    def skip_item(self, ftype):
        # A boolean field lives in its header; inside a container it is a byte.
        self.skip(_BYTE if ftype in (_TRUE, _FALSE) else ftype)

    def skip(self, ftype):
        if ftype in (_TRUE, _FALSE):
            return
        if ftype == _BYTE:
            self.byte()
        elif ftype in (_I16, _I32, _I64):
            self.varint()
        elif ftype == _DOUBLE:
            self.pos += 8
        elif ftype == _BINARY:
            self.binary()
        elif ftype in (_LIST, _SET):
            b = self.byte()
            n = b >> 4
            if n == 15:
                n = self.varint()
            for _ in range(n):
                self.skip_item(b & 0x0F)
        elif ftype == _MAP:
            n = self.varint()
            if n:
                kinds = self.byte()
                for _ in range(n):
                    self.skip_item(kinds >> 4)
                    self.skip_item(kinds & 0x0F)
        elif ftype == _STRUCT:
            self.struct_begin()
            while True:
                f = self.field()
                if f is None:
                    break
                self.skip(f[1])
            self.struct_end()
        else:
            raise VoiceCallError(f"unsupported Thrift type {ftype}")


def _join_struct(w, join):
    w.struct_begin()
    w.field(J_CLIENT_UFRAG, _BINARY)
    w.string(join["client_ufrag"])
    w.field(J_SERVER_UFRAG, _BINARY)
    w.string(join["server_ufrag"])
    w.field(J_SECRETS, _STRUCT)
    w.struct_begin()
    w.field(S_CLIENT_ICE_PWD, _BINARY)
    w.string(join["client_ice_pwd"])
    w.field(S_SERVER_ICE_PWD, _BINARY)
    w.string(join["server_ice_pwd"])
    w.field(S_SERVER_PRIVATE_KEY, _BINARY)
    w.string(join["server_private_key"])
    w.stop()
    w.struct_end()
    w.field(J_CLIENT_DTLS_FINGERPRINT, _BINARY)
    w.string(join["client_dtls_fingerprint"])
    w.field(J_SERVER_PUBLIC_KEY, _BINARY)
    w.string(join["server_public_key"])
    w.field(J_EDGERAY_VIP, _BINARY)
    w.string(join["edgeray_vip"])
    messages = join.get("app_messages")
    if messages:
        w.field(J_APP_MESSAGES, _LIST)
        w.buf.append((len(messages) << 4) | _STRUCT)
        for topic, payload in messages.items():
            w.struct_begin()
            w.field(1, _BINARY)
            w.string(topic)
            w.field(2, _BINARY)
            w.string(json.dumps(payload, separators=(",", ":")))
            w.stop()
            w.struct_end()
    w.field(J_CLIENT_DTLS_MODE, _I32)
    w.i32(DTLS_ACTIVE if join.get("client_dtls_mode") == "ACTIVE" else DTLS_PASSIVE)
    w.field(J_AUDIO_TRACK_TYPE, _I32)
    w.i32(TRACK_GENAI_AUDIO)
    w.field(J_VIDEO_TRACK_TYPE, _I32)
    w.i32(TRACK_UNKNOWN)
    if join.get("vip_type") in VIP_TYPES:
        w.field(J_VIP_TYPE, _I32)
        w.i32(VIP_TYPES[join["vip_type"]])
    w.field(J_ENABLE_DTLS_IN_STUN, _TRUE if join.get("enable_dtls_in_stun") else _FALSE)
    if join.get("ai_session_calling_params"):
        w.field(J_AI_SESSION_CALLING_PARAMS, _BINARY)
        w.binary(join["ai_session_calling_params"])
    if join.get("use_case") is not None:
        w.field(J_USE_CASE, _I32)
        w.i32(join["use_case"])
    if join.get("client_audio_ssrc"):
        w.field(J_CLIENT_AUDIO_SSRC, _I64)
        w.i64(int(join["client_audio_ssrc"]))
    w.stop()
    w.struct_end()


def join_payload(client_session_id, transaction_id, join):
    """The two concatenated structs `voice.calls.join` expects, base64 encoded."""
    w = _Writer()
    w.struct_begin()
    w.field(H_CLIENT_SESSION_ID, _BINARY)
    w.string(client_session_id)
    w.field(H_TRANSACTION_ID, _I32)
    w.i32(transaction_id)
    w.stop()
    w.struct_end()
    header = bytes(w.buf)
    w = _Writer()
    w.struct_begin()
    w.field(B_JOIN_REQUEST, _STRUCT)
    _join_struct(w, join)
    w.stop()
    w.struct_end()
    return base64.b64encode(header + bytes(w.buf)).decode("ascii")


def parse_join_reply(raw):
    """Read the header and JOIN response out of a base64 reply."""
    try:
        data = base64.b64decode(raw)
    except (ValueError, TypeError):
        raise VoiceCallError("invalid JOIN reply") from None
    r = _Reader(data)
    header = {"client_session_id": "", "server_info_data": None, "transaction_id": None}
    r.struct_begin()
    while True:
        f = r.field()
        if f is None:
            break
        fid, ftype = f
        if fid == H_CLIENT_SESSION_ID and ftype == _BINARY:
            header["client_session_id"] = r.string()
        elif fid == H_SERVER_INFO_DATA and ftype == _BINARY:
            header["server_info_data"] = r.string()
        elif fid == H_TRANSACTION_ID and ftype == _I32:
            header["transaction_id"] = r.i32()
        else:
            r.skip(ftype)
    r.struct_end()
    reply = {"server_ufrag": None, "vip_ip4": None, "vip_ip6": None}
    r.struct_begin()
    while True:
        f = r.field()
        if f is None:
            break
        fid, ftype = f
        if fid == B_JOIN_RESPONSE and ftype == _STRUCT:
            r.struct_begin()
            while True:
                inner = r.field()
                if inner is None:
                    break
                iid, itype = inner
                if iid == R_SERVER_UFRAG and itype == _BINARY:
                    reply["server_ufrag"] = r.string()
                elif iid == R_VIP_IP4 and itype == _BINARY:
                    reply["vip_ip4"] = r.string()
                elif iid == R_VIP_IP6 and itype == _BINARY:
                    reply["vip_ip6"] = r.string()
                else:
                    r.skip(itype)
            r.struct_end()
        else:
            r.skip(ftype)
    r.struct_end()
    if header["transaction_id"] is None:
        raise VoiceCallError("JOIN reply has no transaction id")
    return header, reply


def media_endpoint(d):
    """The Cosmos endpoint from `voice.calls.media_endpoint`, or an error."""
    if not isinstance(d, dict) or not d.get("host"):
        raise VoiceCallError("The voice service did not offer a media endpoint.")
    if not d.get("enable_media_to_cosmos"):
        raise VoiceCallError("This account has no Cosmos media bridge, so calls can't connect.")
    return {
        "host": d["host"],
        "port": d.get("port"),
        "vip_type": d.get("vip_type") or "UNKNOWN",
        "ip4": d.get("ip4_address"),
        "ip6": d.get("ip6_address"),
    }


def client_params(sdp):
    """Read our ICE credentials, DTLS fingerprint and audio SSRC from our own SDP.

    These are the values aiortc actually negotiated, so the JOIN offers the
    same identity the media stack will use. DTLS-SRTP derives its keys from
    the handshake, so no static SRTP key goes in the JOIN.
    """
    found = {}
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("a=ice-ufrag:") and "client_ufrag" not in found:
            found["client_ufrag"] = line[len("a=ice-ufrag:"):]
        elif line.startswith("a=ice-pwd:") and "client_ice_pwd" not in found:
            found["client_ice_pwd"] = line[len("a=ice-pwd:"):]
        elif line.startswith("a=fingerprint:sha-256 ") and "client_dtls_fingerprint" not in found:
            found["client_dtls_fingerprint"] = line[len("a=fingerprint:"):]
        elif line.startswith("a=ssrc:") and "client_audio_ssrc" not in found:
            found["client_audio_ssrc"] = int(line[len("a=ssrc:"):].split(" ", 1)[0])
    missing = [name for name, key in (
        ("ICE user fragment", "client_ufrag"),
        ("ICE password", "client_ice_pwd"),
        ("DTLS fingerprint", "client_dtls_fingerprint"),
        ("audio SSRC", "client_audio_ssrc"),
    ) if not found.get(key)]
    if missing:
        raise VoiceCallError("The call's SDP is missing the " + ", ".join(missing) + ".")
    found["client_dtls_mode"] = "ACTIVE"
    return found


def _hatch_calling_params():
    w = _Writer()
    w.field(1, _I32)  # use case
    w.i32(HATCH_USE_CASE)
    w.field(2, _BINARY)  # callee id
    w.string(META_AI_CALLEE)
    w.field(3, _BINARY)  # entrypoint
    w.string("ecto_voice_ai")
    w.stop()
    return w.buf


def join_fields(params, endpoint, server):
    """Hatch audio JOIN fields from the SDP and the selected Cosmos endpoint."""
    needed = ("server_ufrag", "server_ice_pwd", "server_private_key", "server_public_key")
    missing = [k for k in needed if not server.get(k)]
    if missing:
        raise VoiceCallError("The call's server identity is missing " + ", ".join(missing) + ".")
    join = dict(params)
    join.update({k: server[k] for k in needed})
    join["edgeray_vip"] = endpoint["ip6"] or endpoint["ip4"] or endpoint["host"]
    join["vip_type"] = endpoint["vip_type"]
    join["use_case"] = HATCH_USE_CASE
    join["ai_session_calling_params"] = _hatch_calling_params()
    join["app_messages"] = {
        "joining_context": {"peer_id": META_AI_CALLEE, "is_meta_ai_call": True},
        "meta_ai_session_metadata": {
            "entry_point": "user_initiated",
            "call_trigger": "user_initiated",
            "is_experimental_mode": "0",
            "psi_enabled": "0",
            "psi_per_query_opt_in_enabled": "0",
            "video_embodiment_enabled": "0",
            "use_case": str(HATCH_USE_CASE),
            "bot_id": META_AI_CALLEE,
            "enable_genai_unified_response": "true",
        },
    }
    return join


def remote_sdp(endpoint, reply, server, *, stop=None):
    """The answer SDP a Cosmos call expects: ICE-lite, DTLS passive, Opus."""
    fingerprint = server.get("fingerprint")
    if not fingerprint:
        raise VoiceCallError("The call's server identity is missing its DTLS fingerprint.")
    ufrag = reply.get("server_ufrag") or server["server_ufrag"]
    port = endpoint.get("port") or 3478
    hosts = [host for host in (endpoint.get("ip4") or reply.get("vip_ip4"),
                               endpoint.get("ip6") or reply.get("vip_ip6")) if host]
    if not hosts:
        lookup = _background("voice-dns", socket.getaddrinfo, endpoint["host"], port, type=socket.SOCK_STREAM)
        deadline = time.monotonic() + 3
        try:
            while not lookup.done():
                media.check_cancelled(stop)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FutureTimeout()
                wait((lookup,), timeout=min(0.2, remaining))
            media.check_cancelled(stop)
            addresses = lookup.result()
        except (OSError, FutureTimeout):
            raise VoiceCallError("Could not resolve the Cosmos media endpoint.") from None
        hosts = list(dict.fromkeys(address[4][0] for address in addresses))
    lines = [
        "v=0",
        "o=- 0 2 IN IP4 127.0.0.1",
        "s=-",
        "t=0 0",
        "a=ice-lite",
        "a=group:BUNDLE 0",
        f"m=audio {port} {media.ICE_TCP_PROFILE} {COSMOS_OPUS_PT}",
        "c=IN IP4 0.0.0.0",
        *(f"a=candidate:{i} 1 tcp 2122260224 {host} {port} typ host tcptype passive"
          for i, host in enumerate(hosts, 1)),
        "a=end-of-candidates",
        "a=rtcp:9 IN IP4 0.0.0.0",
        f"a=ice-ufrag:{ufrag}",
        f"a=ice-pwd:{server['server_ice_pwd']}",
        f"a=fingerprint:sha-256 {fingerprint}",
        "a=setup:passive",
        "a=mid:0",
        "a=sendrecv",
        "a=rtcp-mux",
        f"a=rtpmap:{COSMOS_OPUS_PT} opus/48000/2",
        f"a=fmtp:{COSMOS_OPUS_PT} minptime=10;useinbandfec=1",
        "a=ssrc:200 cname:conversation_bot_audio",
    ]
    return "\r\n".join(lines) + "\r\n"


def _call_voice(gw, method, **params):
    try:
        return gw.call_json(method, **params)
    except AuthError as exc:
        raise VoiceCallError(str(exc), kind="auth") from None
    except GatewayError as exc:
        raise VoiceCallError(f"{method}: {exc}") from None


def media_endpoint_of(gw):
    """The call's media endpoint, as the route returns it."""
    return media_endpoint(_call_voice(gw, "voice.calls.media_endpoint", timeout=5,
                                      query={"enable_media_to_cosmos": "true"}))


def send_join(gw, session_id, transaction_id, join, **admission):
    """Send one JOIN and retain its admission response for teardown."""
    payload = join_payload(session_id, transaction_id, join)
    return _call_voice(gw, "voice.calls.join", timeout=10, body=join_body(payload, **admission))


def join_reply(answer):
    raw = answer.get("payload_b64") if isinstance(answer, dict) else None
    if not raw:
        raise VoiceCallError("The voice service did not answer the JOIN.")
    return parse_join_reply(raw)


def end_call(gw, call_id, session_id, started_at):
    ended_at = max(datetime.now(timezone.utc), started_at + timedelta(milliseconds=1))
    answer = _call_voice(gw, "voice.end_call", timeout=10, body={
        "call_id": call_id,
        "client_session_id": session_id,
        "call_started_at": started_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "call_ended_at": ended_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    })
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        raise VoiceCallError("Cosmos did not confirm that the voice call ended.")


def join_body(payload_b64, **admission):
    """The JSON `voice.calls.join` body: admission fields plus the payload."""
    body = {k: v for k, v in admission.items() if v is not None}
    body["payload_b64"] = payload_b64
    body["enable_media_to_cosmos"] = True
    body.setdefault("call_media_type", "audio")
    return body


class VoiceGateway:
    """A reusable Noise connection leased to one voice worker at a time."""

    def __init__(self, connect):
        self._connect = connect
        self._gw = None
        self._in_use = False
        self._closed = False
        self.reused = False
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            if self._closed:
                raise media.CallCancelled()
            if self._in_use:
                raise VoiceCallError("The voice connection is already in use.")
            self._in_use = True
            gw = self._gw
            self.reused = gw is not None
        if gw is None:
            try:
                gw = self._open()
            except Exception:
                self.release(reusable=False)
                raise
        return gw

    def _open(self):
        gw = self._connect()
        with self._lock:
            self._gw = gw
        return gw

    def renew(self):
        """Replace a leased connection that died while it was idle."""
        with self._lock:
            gw, self._gw = self._gw, None
            self.reused = False
        if gw is not None:
            gw.close()
        return self._open()

    def release(self, reusable):
        with self._lock:
            self._in_use = False
            if reusable and not self._closed:
                return
            gw, self._gw = self._gw, None
        if gw is not None:
            gw.close()

    def close(self):
        with self._lock:
            self._closed = True
            if self._in_use:
                return  # The worker releases it after its last request.
            gw, self._gw = self._gw, None
        if gw is not None:
            gw.close()


class CosmosCall:
    """A server-side call and its local media session."""

    def __init__(self, gateway, gw):
        self.gateway = gateway
        self.gw = gw
        self.session = None
        self.call_id = str(uuid.uuid4())
        self.session_id = str(secrets.randbits(32))
        self.started_at = None

    def wait(self, stop):
        return self.session.wait(stop)

    def close(self, reusable=True):
        gw, self.gw = self.gw, None
        if gw is None:
            return
        try:
            if self.session is not None:
                self.session.close()
        finally:
            try:
                if self.started_at is not None:
                    self._end(gw)
            except Exception:
                # A transport failure here leaves the Gateway's socket suspect.
                reusable = False
                raise VoiceCallError("Call ended locally. Cosmos did not confirm the hang-up.") from None
            finally:
                self.gateway.release(reusable)

    def _end(self, gw):
        ended = self.call_id, self.session_id, self.started_at
        try:
            end_call(gw, *ended)
        except VoiceCallError:
            raise  # The service answered.
        except Exception:
            # The connection sat idle for the whole call and may not have survived it.
            end_call(self.gateway.renew(), *ended)


def cosmos_call(gateway, stop, timeout=20):
    """Prepare local media while the dedicated Gateway looks up its endpoint."""
    media.check_cancelled(stop)
    _, av = media.load()
    lookup = _background("voice-endpoint", _lookup_endpoint, gateway, stop)
    session = None
    try:
        mic, out = media.open_devices(av)
        session, offer = media.attach(mic, out, opus_payload_type=COSMOS_OPUS_PT, ice_tcp=True)
        # Only wait here: result(timeout=...) cannot tell a pending lookup from one that timed out.
        while not wait((lookup,), timeout=0.2).done:
            # A hang-up in this window must not wait out the request.
            media.check_cancelled(stop)
        gw, endpoint = lookup.result()
    except Exception:
        _abandon(lookup, gateway)
        if session is not None:
            session.close()
        raise

    call = CosmosCall(gateway, gw)
    call.session = session
    try:
        media.check_cancelled(stop)
        server = media.server_identity()
        server["server_ufrag"] = secrets.token_hex(8)
        server["server_ice_pwd"] = base64.b64encode(secrets.token_bytes(18)).decode("ascii")
        join = join_fields(client_params(offer), endpoint, server)
        transaction = secrets.randbelow(0x7fffffff) + 1
        media.check_cancelled(stop)
        answer = send_join(gw, call.session_id, transaction, join, call_id=call.call_id, device="app-audio")
        # Admitted as soon as JOIN returns, even if the reply fails to parse.
        call.started_at = datetime.now(timezone.utc)
        media.check_cancelled(stop)
        _, reply = join_reply(answer)
        answer_sdp = remote_sdp(endpoint, reply, server, stop=stop)
        media.check_cancelled(stop)
        session.run(session.call.accept(answer_sdp))
        session.wait_connected(stop, timeout, "The call did not connect.")
    except media.CallCancelled:
        call.close()
        raise
    except Exception:
        try:
            call.close(reusable=False)
        except VoiceCallError as exc:
            log.warning("%s", exc)
        raise
    return call


def _abandon(lookup, gateway):
    """Give up on an endpoint lookup, and on the Gateway it would hand back."""
    if lookup.cancel():
        return

    def discard(done):
        if done.exception() is None:
            gateway.release(reusable=False)

    lookup.add_done_callback(discard)


def _background(name, fn, *args, **kwargs):
    result = Future()

    def run():
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(fn(*args, **kwargs))
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True, name=name).start()
    return result


def _lookup_endpoint(gateway, stop):
    media.check_cancelled(stop)
    gw = gateway.acquire()
    try:
        media.check_cancelled(stop)
        try:
            return gw, media_endpoint_of(gw)
        except VoiceCallError:
            raise  # The service answered.
        except Exception:
            if not gateway.reused:
                raise
            # The connection has been idle since the last call and may be dead.
            media.check_cancelled(stop)
            gw = gateway.renew()
            return gw, media_endpoint_of(gw)
    except Exception:
        gateway.release(reusable=False)
        raise


class VoiceCall:
    """One call attempt; the worker owns the media session and its teardown."""

    def __init__(self, attempt_id, emit, connect):
        self.attempt_id = attempt_id
        self.emit = emit
        self.connect = connect
        self.running = False
        self.stop_requested = threading.Event()
        self.cancelled = threading.Event()
        self._worker = None

    def say(self, state, **data):
        try:
            self.emit("voice_call", {"attempt_id": self.attempt_id, "state": state, **data})
        except Exception:
            pass

    def start(self):
        self.running = True
        self._worker = threading.Thread(target=self.run, daemon=True, name="voice-call")
        self._worker.start()

    def stop(self):
        if not self.running:
            return False
        self.stop_requested.set()
        return True

    def cancel(self):
        self.cancelled.set()
        self.stop_requested.set()

    def close(self):
        self.cancel()
        if self._worker is not None:
            self._worker.join(timeout=18)

    def run(self):
        state, data = "error", {}
        session = None
        try:
            self.say("connecting")
            session = self.connect(self.stop_requested)
            if self.stop_requested.is_set():
                state, data = "ended", {"reason": "hung up"}
                return
            self.say("active")
            reason = session.wait(self.stop_requested) or "ended"
            state, data = "ended", {"reason": reason}
        except media.CallCancelled:
            state, data = "ended", {"reason": "hung up"}
        except Exception as e:  # the worker reports errors, it never crashes
            if isinstance(e, VoiceCallError):
                data = {"message": str(e)}
                if e.kind:
                    data["kind"] = e.kind
            else:
                # Name what broke: a bare "interrupted" hides the cause.
                data = {"message": f"The call was interrupted: {e}"}
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception as e:
                    message = str(e) if isinstance(e, VoiceCallError) else "Could not close the voice call."
                    state, data = "error", {"message": message}
                    if self.cancelled.is_set():
                        log.warning("%s", message)
            self.running = False
            if not self.cancelled.is_set():
                self.say(state, **data)
