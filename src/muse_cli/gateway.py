"""Muse gateway client: HTTPS auth + WebSocket/Noise-XX transport + protobuf envelopes.

Derived from the muse.ai web app's own protocol (route table + framing observed
in its client bundle). Talks to the user's personal VM gateway directly.
No browser needed after the initial cookie export.
"""
import json
import os
import re
import struct
import threading
import time
import urllib.parse
import uuid
import queue as queue_mod

from curl_cffi import CurlECode, CurlOpt, requests as rq
from curl_cffi.requests import WebSocket
from curl_cffi.requests.exceptions import CurlError
from curl_cffi.requests.websockets import WebSocketTimeout
from noise.connection import NoiseConnection, Keypair
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"
RETRYABLE_UPGRADE_STATUS = (502, 503, 504)

_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(os.path.join(_HERE, f"desc{_i}.bin"), "rb") as fh:
        _fd.ParseFromString(fh.read())
    _pool.Add(_fd)


def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))


NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")

with open(os.path.join(_HERE, "routes.json")) as fh:
    ROUTES = {e["method"]: e for e in json.load(fh)}

SERVICE_IDS = {"daemon": 0, "sentinel": 1, "vault": 2, "authd": 3, "ssh_access": 4, "yolk": 5}
DEFAULT_TIMEOUT = 30
HATCH_APP_ID = "hatch-web"
# Keep the serialized transport header and Noise tag within the 65535-byte limit.
TRANSPORT_CHUNK_SIZE = 60 * 1024


class AuthError(RuntimeError):
    pass


def is_timeout(e):
    return isinstance(e, (TimeoutError, rq.exceptions.Timeout)) or (
        isinstance(e, CurlError) and e.code == CurlECode.OPERATION_TIMEDOUT)


def error_text(e):
    """str(e), but never curl's own text: a connection URL contains the hatch token."""
    if not isinstance(e, CurlError):
        return str(e)
    if is_timeout(e):
        return "timed out"
    try:
        # 0 means no curl code, and a closed WebSocket has a close code instead.
        name = CurlECode(e.code or -1).name
    except ValueError:
        return "connection lost"
    return f"{name.lower().replace('_', ' ')} (curl error {int(e.code)})"


def media_path(ref):
    """Map a sandbox path / media URL / resource dict to a /media/raw/... path."""
    if isinstance(ref, dict):
        ref = (ref.get("variants") or {}).get("original") or ref.get("path") or ref.get("url")
        if not ref:
            raise ValueError("resource has no path or variants.original")
    ref = str(ref)
    if ref.startswith("sandbox://"):
        rel = ref[len("sandbox://"):]
    elif ref.startswith(("https://", "http://")):
        rel = urllib.parse.urlsplit(ref).path
    else:
        rel = ref
    rel = rel.lstrip("/")
    if rel.startswith("media/raw/"):
        rel = rel[len("media/raw/"):]
    rel = urllib.parse.unquote(rel)
    if not rel or ".." in rel.split("/"):
        raise ValueError(f"bad sandbox path: {ref!r}")
    return "/media/raw/" + urllib.parse.quote(rel, safe="/")


class GatewayError(RuntimeError):
    def __init__(self, status, payload):
        super().__init__(f"gateway status={status} payload={payload!r}")
        self.status = status
        self.payload = payload


def _hatch_headers(cookies, access_token=None):
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cookie": cookies,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def _post_hatch_token(url, cookies, key, label):
    r = rq.post(url, headers=_hatch_headers(cookies), data=b"",
                impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"{label} -> {r.status_code} {r.text[:120]} "
                        "(cookies expired? re-export)")
    try:
        token = r.json()[key]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not token:
        raise AuthError(f"{label} returned no {key}")
    return token


def fetch_access_token(cookies):
    return _post_hatch_token("https://muse.ai/api/auth/check", cookies,
                             "access_token", "auth/check")


def fetch_hatch_token(cookies, access_token, vm_id):
    r = rq.post(
        "https://muse.ai/api/hatch/token",
        headers=_hatch_headers(cookies, access_token),
        json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
        impersonate="chrome", timeout=20,
    )
    if r.status_code != 200:
        raise AuthError(f"hatch/token -> {r.status_code} {r.text[:160]}")
    try:
        return r.json()["token"]
    except (ValueError, KeyError, TypeError):
        raise AuthError("hatch/token returned no token") from None


def fetch_voyager_token(cookies):
    """Short-lived token for the Voyager dictation WebSocket."""
    r = rq.post("https://muse.ai/api/hatch/voice/voyager-token",
                headers=_hatch_headers(cookies), data=b"", impersonate="chrome", timeout=20)
    if r.status_code in (401, 403):
        raise AuthError("Your muse.ai login was refused. Sign in again.")
    if r.status_code != 200:
        raise GatewayError(r.status_code, "Voyager token request failed")
    try:
        token = r.json()["token"]
    except (ValueError, KeyError, TypeError):
        token = None
    if not isinstance(token, str) or not token:
        raise GatewayError(r.status_code, "Voyager response did not contain a token")
    return token


def load_cookies(path):
    """Accept an 'a=b; c=d' line, {"cookies": {...}} JSON, or a Netscape cookie jar."""
    try:
        # Notepad and PowerShell may start the file with a byte order mark.
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        raise AuthError(f"{path} is not UTF-8 text; save it as UTF-8 or run `muse-cli auth export`") from None
    raw = text.strip()
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and "cookies" in d and isinstance(d["cookies"], dict):
                return "; ".join(f"{k}={v}" for k, v in d["cookies"].items())
            if isinstance(d, dict):
                return "; ".join(f"{k}={v}" for k, v in d.items())
        except json.JSONDecodeError:
            pass
    # Netscape cookie-jar format (checked before 'k=v' substring heuristics so
    # a cookie value containing e.g. base64 'datr=' cannot misclassify a jar).
    parts, jar_rows = [], False
    for line in text.splitlines():
        # curl marks HttpOnly cookies, hatch_sess among them, with this prefix.
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            jar_rows = True
            if cols[0].lower() in ("muse.ai", ".muse.ai"):
                parts.append(f"{cols[5]}={cols[6]}")
    if parts:
        return "; ".join(parts)
    if not jar_rows and ("hatch_sess=" in raw or "datr=" in raw):
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line and ";" in line:
                return line
        return " ".join(raw.split())
    raise AuthError(f"could not parse cookies file {path}")


def fetch_session_info(cookies):
    """Discover the user's assigned personal VM (id + gateway URL)."""
    r = rq.get("https://muse.ai/api/session", headers=_hatch_headers(cookies),
               impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"api/session -> {r.status_code} (cookies expired? re-export)")
    try:
        info = r.json()
    except ValueError:
        raise AuthError(f"api/session returned non-JSON ({r.text[:80]!r})")
    if "vm_id" not in info:
        # The VM is down/restarting: {"status":"unavailable",
        # "vm_resolution_issue":{"kind":"retryable"}}. Not an auth problem,
        # so say so: retry, or wake a known VM id directly.
        raise GatewayError(-1, f"VM unavailable ({info!r}); retry shortly or "
                               "`MUSE_VM_ID=<id> muse-cli wake`")
    return info


def wake_vm(cookies, access_token, vm_id, retry_count=0):
    """Ask muse.ai to wake a sleeping personal VM."""
    r = rq.post("https://muse.ai/api/hatch/vm/wake", headers=_hatch_headers(cookies, access_token),
                json={"vm_id": vm_id, "retry_count": retry_count},
                impersonate="chrome", timeout=15)
    try:
        return r.status_code, (r.json() if r.text else None)
    except ValueError:  # an HTML error page from the edge
        return r.status_code, r.text[:200]


def connect_websocket(url, timeout, curl_options=None):
    """Open a WebSocket with TLS verification on; curl_cffi defaults it to None."""
    ws = WebSocket()
    kwargs = {"impersonate": "chrome", "timeout": timeout, "verify": True}
    if curl_options:
        kwargs["curl_options"] = curl_options
    ws.connect(url, **kwargs)
    return ws


def _open_websocket(url, on_retry=None):
    deadline = time.monotonic() + 20
    woke = False
    for delay in (2, 3, None):
        status = None

        def response_header(line):
            nonlocal status
            match = re.match(rb"HTTP/\S+ (\d{3})(?:\s|$)", line)
            if match:
                status = int(match[1])
            return len(line)

        try:
            ws = connect_websocket(url, deadline - time.monotonic(),
                                   {CurlOpt.HEADERFUNCTION: response_header})
            return ws
        except CurlError as e:
            if isinstance(e, rq.exceptions.Timeout) or e.code == CurlECode.OPERATION_TIMEDOUT:
                raise TimeoutError("gateway connect timed out") from None
            if status in RETRYABLE_UPGRADE_STATUS:
                if delay is not None and time.monotonic() + delay < deadline:
                    if not woke and on_retry is not None:
                        woke = True
                        try:
                            on_retry(status)
                        except Exception:
                            pass
                    if time.monotonic() + delay < deadline:
                        time.sleep(delay)
                    if time.monotonic() < deadline:
                        continue
                message = f"Muse's gateway is temporarily unavailable (HTTP {status}). Retry in a moment."
            elif status == 429:
                message = "Muse's gateway got too many connections from you (HTTP 429). Retry in a moment."
            elif status is not None and status >= 300:
                message = f"Muse's gateway refused the WebSocket connection (HTTP {status})."
            else:
                message = f"Could not open a WebSocket to Muse's gateway (curl error {e.code})."
            # Never echo the curl error: a connection URL contains the hatch token.
            raise GatewayError(status if status is not None and status >= 300 else -1,
                               {"error": message}) from None


class Gateway:
    """One authenticated connection to the personal VM gateway."""

    def __init__(self, cookies, vm_id=None, access_token=None, hatch_token=None):
        if vm_id is None:
            vm_id = fetch_session_info(cookies)["vm_id"]
        self.vm_id = vm_id
        access_token = access_token or fetch_access_token(cookies)
        hatch_token = hatch_token or fetch_hatch_token(cookies, access_token, vm_id)
        url = (f"wss://{GATEWAY_HOST}/v1/noise?vm_id={vm_id}"
               f"&auth_token={urllib.parse.quote(hatch_token, safe='')}"
               f"&app_id={HATCH_APP_ID}")
        # verify=True is required: curl_cffi's WebSocket.connect defaults to
        # verify=None, which disables TLS certificate verification entirely.
        # A sleeping VM often answers HTTP 502 until /api/hatch/vm/wake is sent.
        self.ws = _open_websocket(url, on_retry=lambda _st: wake_vm(cookies, access_token, vm_id))
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            m2, _ = self.ws.recv(timeout=20)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            assert noise.handshake_finished
        except (WebSocketTimeout, rq.exceptions.Timeout):
            self.close()
            raise TimeoutError("gateway handshake timed out") from None
        except BaseException:
            self.close()
            raise
        self.noise = noise
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._chunks = {}   # chunk_id -> {chunk_index: payload}, guarded by _recv_lock

    # -- low-level framing -------------------------------------------------
    def _send_envelope(self, service_id, frame_bytes):
        with self._send_lock:
            payload = ServiceRequest(service=service_id, payload=frame_bytes).SerializeToString()
            chunk_id = struct.unpack("<q", os.urandom(8))[0]
            size = TRANSPORT_CHUNK_SIZE
            total = max(1, (len(payload) + size - 1) // size)
            for index in range(total):
                start = index * size
                fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=index, total_chunks=total,
                                         payload=payload[start:start + size])
                self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))

    def _read_frame(self, deadline=None):
        # Serialized so two threads can never interleave ws.recv / Noise
        # decrypt (which corrupts the transport state -> BAD_DECRYPT).
        # Callers must still avoid *logical* races: only one thread should
        # be consuming frames at a time, or responses get misrouted.
        with self._recv_lock:
            # A reply bigger than one Noise message (65535 bytes) arrives as
            # several transport frames sharing a chunk_id; only the joined
            # payload is a ServiceResponse. Keep reading until it is whole.
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("gateway response timed out")
                try:
                    data, _flags = self.ws.recv(timeout=remaining)
                except WebSocketTimeout:
                    raise TimeoutError("gateway response timed out") from None
                pt = bytes(self.noise.decrypt(bytes(data)))
                ntf = NoiseTransportFrame()
                ntf.ParseFromString(pt)
                payload = bytes(ntf.payload)
                total = ntf.total_chunks or 1
                if total == 1:
                    break
                parts = self._chunks.setdefault(ntf.chunk_id, {})
                parts[ntf.chunk_index] = payload
                if all(i in parts for i in range(total)):
                    del self._chunks[ntf.chunk_id]
                    payload = b"".join(parts[i] for i in range(total))
                    break
        sr = ServiceResponse()
        sr.ParseFromString(payload)
        sf = ServiceFrame()
        sf.ParseFromString(sr.payload)
        return sf

    def _open(self, method, path_params=None, body=None, query=None, route=None):
        route = route or ROUTES[method]
        path = route["path"]
        for k, v in (path_params or {}).items():
            if "{*" + k + "}" in path:
                path = path.replace("{*" + k + "}", urllib.parse.quote(str(v).lstrip("/"), safe="/"))
            else:
                safe = "/" if k.startswith("*") else ""
                path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=safe))
        missing = re.findall(r"\{([^{}]+)\}", path)
        if missing:
            raise ValueError(f"missing path parameter(s) for {method}: {', '.join(missing)}")
        if query:
            # Lists become repeated keys (gender=F&gender=M), which is what
            # filter params such as voice.catalog's expect.
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        if route.get("requestBody") == "empty":
            body = None
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if method in ("voice.calls.media_endpoint", "voice.calls.join", "voice.end_call"):
            app = req.headers.add()
            app.key = "x-app-id"
            app.value = HATCH_APP_ID
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        frame = ServiceFrame(stream_id=self.stream)
        frame.request.CopyFrom(req)
        sid = self.stream
        self.stream += 1
        self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                            frame.SerializeToString())
        return sid

    # -- unary request/response --------------------------------------------
    def _exchange(self, method, path_params, body, query, timeout, route, sink):
        """Send one request; feed 2xx body bytes to sink(bytes). Returns headers.

        An error status buffers its body instead, so it can be reported.
        timeout=None uses the route's own requestTimeoutMs from the web client.
        """
        route = route or ROUTES[method]
        if timeout is None:
            timeout = route.get("requestTimeoutMs", DEFAULT_TIMEOUT * 1000) / 1000
        if route["http"] == "GET" and body is not None:
            if isinstance(body, dict):
                merged = dict(body)
                if query:
                    merged.update(query)
                query = merged
            body = None
        sid = self._open(method, path_params, body, query, route=route)
        status, headers, err, done = None, {}, [], False
        deadline = time.monotonic() + timeout

        def feed(data):
            if data:
                (sink if 200 <= status < 300 else err.append)(data)

        while time.monotonic() < deadline and not done:
            sf = self._read_frame(deadline=deadline)
            if sf.stream_id != sid:
                continue
            kind = sf.WhichOneof("kind")
            if kind == "response":
                status = sf.response.status
                headers = {h.key.lower(): h.value for h in sf.response.headers}
                feed(bytes(sf.response.body))
                done = sf.response.end_body
            elif kind == "body_chunk" and status is not None:
                feed(bytes(sf.body_chunk.data))
                done = sf.body_chunk.end_body
            elif kind == "reset":
                raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
        if status is None:
            raise TimeoutError(f"no response for {method}")
        if status < 200 or status >= 300:
            raise GatewayError(status, b"".join(err)[:500].decode("utf-8", "replace"))
        if not done:
            raise TimeoutError(f"{method} response did not finish within {timeout:.0f}s")
        return headers

    def request(self, method, path_params=None, body=None, query=None, timeout=None,
                route=None):
        chunks = []
        self._exchange(method, path_params, body, query, timeout, route, chunks.append)
        return b"".join(chunks)

    def request_to(self, fh, method, path_params=None, body=None, query=None, timeout=None,
                   route=None, on_progress=None):
        """Stream a (binary) response body into file object fh; return its headers."""
        written = [0]

        def sink(data):
            fh.write(data)
            written[0] += len(data)
            if on_progress:
                on_progress(written[0])
        return self._exchange(method, path_params, body, query, timeout, route, sink)

    # -- files the agent produced (sandbox://...) ---------------------------
    def download_file(self, ref, timeout=300):
        """Return the bytes of a file in the agent's sandbox.

        `ref` is a `sandbox://workspace/...` path, a media URL from a
        resource's `variants` (https://<vm>.metaaivm.com/media/raw/...), a
        bare `/media/raw/...` path, or a resource dict with `path`/`variants`.
        The web app loads these from GET /media/raw/<path> on the VM; here
        the same request rides the Noise tunnel (plain TLS to the per-VM
        host is reset at the edge).
        """
        path = media_path(ref)
        route = {"method": "media.raw", "http": "GET", "path": path}
        return self.request("media.raw", timeout=timeout, route=route)

    def call_json(self, method, path_params=None, body=None, query=None, timeout=None):
        raw = self.request(method, path_params, body, query, timeout)
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise GatewayError(-1, f"non-JSON response: {raw[:200]!r}")
        if isinstance(d, dict) and d.get("ok") is False:
            raise GatewayError(-1, f"api error: {d.get('error')}")
        return d.get("result", d) if isinstance(d, dict) else d

    # -- subscriptions (ndjson event streams) -------------------------------
    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120,
                      on_record=None):
        """Open a subscription; returns list of raw record bytes.

        ``on_record`` is called with each record the moment it arrives, for
        callers that show events live instead of after the stream ends.
        """
        sid = self._open(method, path_params, body, query)
        buf, records, refused = b"", [], None
        q: queue_mod.Queue = queue_mod.Queue()
        stop = False

        def reader():
            try:
                while not stop:
                    q.put(self._read_frame())
            except Exception as e:  # noqa: BLE001
                q.put(e)

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + overall_timeout
        idle = time.time() + idle_timeout
        try:
            while time.time() < deadline and len(records) < max_records:
                try:
                    sf = q.get(timeout=2)
                except queue_mod.Empty:
                    if time.time() > idle:
                        break
                    continue
                if isinstance(sf, Exception):
                    raise sf
                if sf.stream_id != sid:
                    continue
                idle = time.time() + idle_timeout
                kind = sf.WhichOneof("kind")
                ended = False
                if kind == "response":
                    if sf.response.status and not 200 <= sf.response.status < 300:
                        refused = sf.response.status
                    if sf.response.body:
                        buf += bytes(sf.response.body)
                    ended = sf.response.end_body
                elif kind == "body_chunk":
                    buf += bytes(sf.body_chunk.data)
                    ended = sf.body_chunk.end_body
                elif kind == "reset":
                    raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
                if refused:
                    if ended:
                        break
                    continue
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        records.append(line)
                        if on_record:
                            on_record(line)
                        if len(records) >= max_records:
                            break
                if ended:
                    break
        finally:
            nonlocal_stop = True
            stop = nonlocal_stop
        if refused:
            raise GatewayError(refused, buf[:500].decode("utf-8", "replace"))
        if buf.strip() and len(records) < max_records:
            records.append(buf)
            if on_record:
                on_record(buf)
        return records

    def subscribe_json(self, *a, **kw):
        out = []
        for line in self.subscribe_raw(*a, **kw):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
