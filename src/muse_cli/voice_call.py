"""Voice call signaling: ULLC Compact Thrift, media endpoint and call lifecycle.

`voice.calls.join` takes base64 of two concatenated Compact Thrift structs: a
header (client session, transaction id) and a body holding the JOIN request.
The field ids below were read from the web bundle; which optional fields the
server requires, and the media itself (ICE, DTLS, RTP), are unverified. See
docs/PROTOCOL.md.
"""
import base64
import threading

from .audio import AudioError, microphone_error, require_recorder

# Thrift compact type ids.
_STOP, _TRUE, _FALSE, _BYTE, _I16, _I32, _I64, _DOUBLE, _BINARY, _LIST, _SET, _MAP, _STRUCT = range(13)

# Header struct.
H_CLIENT_SESSION_ID, H_SERVER_INFO_DATA, H_TRANSACTION_ID = 1, 2, 3
# Body struct.
B_JOIN_REQUEST, B_JOIN_RESPONSE = 1, 2
# JOIN request.
J_CLIENT_UFRAG, J_SERVER_UFRAG, J_SECRETS, J_CLIENT_DTLS_FINGERPRINT = 1, 2, 3, 4
J_SERVER_PUBLIC_KEY, J_EDGERAY_VIP, J_CLIENT_DTLS_MODE = 5, 6, 8
J_AUDIO_TRACK_TYPE, J_VIDEO_TRACK_TYPE, J_VIP_TYPE, J_ENABLE_DTLS_IN_STUN = 11, 12, 13, 14
J_CLIENT_AUDIO_SSRC = 20
S_SRTP_KEY, S_CLIENT_ICE_PWD, S_SERVER_ICE_PWD, S_SERVER_PRIVATE_KEY = 1, 2, 3, 4
# JOIN response.
R_SERVER_UFRAG, R_VIP_IP4, R_VIP_IP6, R_AUDIO_SSRC = 1, 2, 3, 5

DTLS_ACTIVE, DTLS_PASSIVE = 1, 2
TRACK_UNKNOWN, TRACK_GENAI_AUDIO = 0, 1
VIP_TYPES = {"UNKNOWN": 0, "META_AI_AT_GEDGE": 1, "META_AI": 2, "WAVEFORM": 3, "SG": 4,
             "SG_AT_GEDGE": 5, "KEPLER": 6, "MNEMO": 7, "HATCH": 8}


class VoiceCallError(Exception):
    pass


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

    def i64(self):
        # Zigzag decoding is the same at either width.
        return self.i32()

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
                self.skip(b & 0x0F)
        elif ftype == _MAP:
            n = self.varint()
            if n:
                kinds = self.byte()
                for _ in range(n):
                    self.skip(kinds >> 4)
                    self.skip(kinds & 0x0F)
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
    if join.get("srtp_key"):
        w.field(S_SRTP_KEY, _BINARY)
        w.string(join["srtp_key"])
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
    reply = {"server_ufrag": None, "vip_ip4": None, "vip_ip6": None, "audio_ssrc": None}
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
                elif iid == R_AUDIO_SSRC and itype == _I64:
                    reply["audio_ssrc"] = r.i64()
                else:
                    r.skip(itype)
            r.struct_end()
        else:
            r.skip(ftype)
    r.struct_end()
    if header["transaction_id"] is None:
        raise VoiceCallError("JOIN reply has no transaction id")
    return header, reply


def capture_command():
    """The microphone command a call records with, or an actionable error."""
    try:
        return require_recorder()
    except AudioError as e:
        raise VoiceCallError(microphone_error(str(e))) from None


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
        elif line.startswith("a=fingerprint:") and "client_dtls_fingerprint" not in found:
            found["client_dtls_fingerprint"] = line.split(" ", 1)[-1]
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


def join_fields(params, endpoint, server):
    """Our SDP parameters plus the passive side's identity and ICE secrets."""
    needed = ("server_ufrag", "server_ice_pwd", "server_private_key", "server_public_key")
    missing = [k for k in needed if not server.get(k)]
    if missing:
        raise VoiceCallError("The call's server identity is missing " + ", ".join(missing) + ".")
    join = dict(params)
    join.update({k: server[k] for k in needed})
    join["edgeray_vip"] = endpoint.get("vip_type") or "UNKNOWN"
    return join


def remote_sdp(endpoint, reply, fingerprint):
    """The answer SDP a Cosmos call expects: ICE-lite, DTLS passive, Opus."""
    if not fingerprint:
        raise VoiceCallError("The media endpoint did not offer a DTLS fingerprint.")
    if not reply.get("server_ufrag"):
        raise VoiceCallError("The JOIN reply has no server ICE user fragment.")
    host = endpoint.get("ip4") or endpoint.get("ip6") or endpoint["host"]
    port = endpoint.get("port") or 3478
    ssrc = reply.get("audio_ssrc")
    lines = [
        "v=0",
        f"o=- 0 2 IN IP4 {host}",
        "s=-",
        "t=0 0",
        "a=ice-lite",
        "a=group:BUNDLE 0",
        f"m=audio {port} UDP/TLS/RTP/SAVPF 111",
        f"c=IN IP4 {host}",
        "a=rtcp:9 IN IP4 0.0.0.0",
        f"a=ice-ufrag:{reply['server_ufrag']}",
        "a=ice-options:ice-lite",
        f"a=fingerprint:sha-256 {fingerprint}",
        "a=setup:passive",
        "a=mid:0",
        "a=sendrecv",
        "a=rtcp-mux",
        "a=rtpmap:111 opus/48000/2",
        "a=fmtp:111 minptime=10;useinbandfec=1",
    ]
    if ssrc:
        lines.append(f"a=ssrc:{ssrc} cname:cosmos")
    return "\r\n".join(lines) + "\r\n"


def media_endpoint_of(gw):
    """The call's media endpoint, as the route returns it."""
    return media_endpoint(gw.call_json("voice.calls.media_endpoint"))


def send_join(gw, session_id, transaction_id, join, **admission):
    """One JOIN on `gw`; returns the header and reply it carries."""
    payload = join_payload(session_id, transaction_id, join)
    answer = gw.call_json("voice.calls.join", body=join_body(payload, **admission))
    raw = answer.get("payload_b64") if isinstance(answer, dict) else None
    if not raw:
        raise VoiceCallError("The voice service did not answer the JOIN.")
    return parse_join_reply(raw)


def join_call(gw, session_id, transaction_id, join, **admission):
    """Look the endpoint up, then send one JOIN on `gw`, and read its reply."""
    endpoint = media_endpoint_of(gw)
    return endpoint, send_join(gw, session_id, transaction_id, join, **admission)


def join_body(payload_b64, **admission):
    """The JSON `voice.calls.join` body: admission fields plus the payload."""
    body = {k: v for k, v in admission.items() if v is not None}
    body["payload_b64"] = payload_b64
    body.setdefault("call_media_type", "audio")
    return body


class VoiceCall:
    """One call attempt; the worker owns the media session and its teardown."""

    def __init__(self, attempt_id, emit, connect):
        self.attempt_id = attempt_id
        self.emit = emit
        self.connect = connect
        self.running = False
        self.stop_requested = threading.Event()
        self.cancelled = threading.Event()

    def say(self, state, **data):
        try:
            self.emit("voice_call", {"attempt_id": self.attempt_id, "state": state, **data})
        except Exception:
            pass

    def start(self):
        self.running = True
        threading.Thread(target=self.run, daemon=True, name="voice-call").start()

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
        self.running = False

    def run(self):
        state, data = "error", {}
        session = None
        try:
            self.say("connecting")
            session = self.connect(self.stop_requested)
            if self.cancelled.is_set():
                return
            self.say("active")
            reason = session.wait(self.stop_requested) or "ended"
            state, data = "ended", {"reason": reason}
        except Exception as e:  # the worker reports errors, it never crashes
            if self.stop_requested.is_set():
                # The user hung up while it was still connecting.
                state, data = "ended", {"reason": "hung up"}
            elif isinstance(e, VoiceCallError):
                data = {"message": str(e)}
            else:
                # Name what broke: a bare "interrupted" hides the cause.
                data = {"message": f"The call was interrupted: {e}"}
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            self.running = False
            if not self.cancelled.is_set():
                self.say(state, **data)
