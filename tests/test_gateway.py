import base64
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from curl_cffi.requests.websockets import WebSocketTimeout

from muse_cli import gateway
from muse_cli.gateway import (ROUTES, SERVICE_IDS, AuthError, Gateway, GatewayError,
                              NoiseTransportFrame, ServiceFrame, ServiceResponse)


def make_gateway(frames):
    """A Gateway whose socket yields `frames` (already-serialized transport frames)."""
    gw = Gateway.__new__(Gateway)
    gw._send_lock = threading.Lock()
    gw._recv_lock = threading.Lock()
    gw._chunks = {}
    gw.ws = MagicMock()
    gw.ws.recv.side_effect = [(f, 0) for f in frames]
    gw.noise = MagicMock()
    gw.noise.encrypt.side_effect = lambda data: data
    gw.noise.decrypt.side_effect = lambda data: data
    return gw


def response_payload(body, stream_id=7):
    sf = ServiceFrame(stream_id=stream_id)
    sf.response.status = 200
    sf.response.body = body
    sf.response.end_body = True
    return ServiceResponse(payload=sf.SerializeToString()).SerializeToString()


def transport(payload, chunk_id=1, index=0, total=1):
    return NoiseTransportFrame(chunk_id=chunk_id, chunk_index=index, total_chunks=total,
                               payload=payload).SerializeToString()


class SendEnvelopeTest(unittest.TestCase):
    def test_small_request_keeps_single_frame(self):
        gw = make_gateway([])
        with patch.object(gateway.os, "urandom", return_value=b"\xff" * 8):
            gw._send_envelope(1, b"small")
        payload = gateway.ServiceRequest(service=1, payload=b"small").SerializeToString()
        gw.ws.send_bytes.assert_called_once_with(transport(payload, chunk_id=-1))

    def test_large_request_splits_one_serialized_envelope(self):
        gw = make_gateway([])
        gw.stream = 7
        body = {"items": [{"type": "text", "text": "abc" * 50000}]}

        def encrypt(data):
            self.assertTrue(gw._send_lock.locked())
            self.assertLessEqual(len(data) + 16, 65535)
            return data

        gw.noise.encrypt.side_effect = encrypt
        gw._open("chat.stream", body=body)
        frames = [NoiseTransportFrame.FromString(call.args[0])
                  for call in gw.ws.send_bytes.call_args_list]
        self.assertGreaterEqual(len(frames), 3)
        self.assertEqual(len({fr.chunk_id for fr in frames}), 1)
        for i, fr in enumerate(frames):
            self.assertEqual((fr.chunk_index, fr.total_chunks), (i, len(frames)))
        request = gateway.ServiceRequest.FromString(b"".join(fr.payload for fr in frames))
        sf = ServiceFrame.FromString(request.payload)
        self.assertEqual(sf.stream_id, 7)
        self.assertTrue(sf.request.end_body)
        self.assertEqual(json.loads(sf.request.body), body)

    def test_exact_chunk_boundary_has_no_empty_tail(self):
        gw = make_gateway([])
        payload = gateway.ServiceRequest(service=1, payload=b"abc").SerializeToString()
        with patch.object(gateway, "TRANSPORT_CHUNK_SIZE", 1):
            gw._send_envelope(1, b"abc")
        self.assertEqual(gw.ws.send_bytes.call_count, len(payload))

    def test_send_failure_stops_without_replaying_the_request(self):
        gw = make_gateway([])
        gw.ws.send_bytes.side_effect = [None, OSError("disconnected")]
        with self.assertRaises(OSError):
            gw._send_envelope(1, b"x" * (3 * gateway.TRANSPORT_CHUNK_SIZE))
        self.assertEqual(gw.ws.send_bytes.call_count, 2)
        self.assertFalse(gw._send_lock.locked())


class ReadFrameTest(unittest.TestCase):
    def test_single_frame(self):
        gw = make_gateway([transport(response_payload(b"hi"))])
        sf = gw._read_frame()
        self.assertEqual(sf.stream_id, 7)
        self.assertEqual(sf.response.body, b"hi")

    def test_frame_without_total_chunks_counts_as_one(self):
        raw = NoiseTransportFrame(chunk_id=1, payload=response_payload(b"hi")).SerializeToString()
        self.assertEqual(make_gateway([raw])._read_frame().response.body, b"hi")

    def test_reassembles_chunks(self):
        payload = response_payload(b"x" * 5000)
        third = len(payload) // 3
        parts = [payload[:third], payload[third:2 * third], payload[2 * third:]]
        gw = make_gateway([transport(p, chunk_id=-5, index=i, total=3) for i, p in enumerate(parts)])
        sf = gw._read_frame()
        self.assertEqual(sf.response.body, b"x" * 5000)
        self.assertEqual(gw.ws.recv.call_count, 3)
        self.assertEqual(gw._chunks, {})

    def test_reassembles_out_of_order_and_interleaved(self):
        a, b = response_payload(b"a" * 100, 1), response_payload(b"b" * 100, 2)
        frames = [
            transport(a[:40], chunk_id=10, index=0, total=2),
            transport(b[40:], chunk_id=11, index=1, total=2),
            transport(b[:40], chunk_id=11, index=0, total=2),
            transport(a[40:], chunk_id=10, index=1, total=2),
        ]
        gw = make_gateway(frames)
        first, second = gw._read_frame(), gw._read_frame()
        self.assertEqual((first.stream_id, first.response.body), (2, b"b" * 100))
        self.assertEqual((second.stream_id, second.response.body), (1, b"a" * 100))
        self.assertEqual(gw._chunks, {})

    def test_single_frames_between_chunks_are_not_swallowed(self):
        payload = response_payload(b"y" * 200, 1)
        frames = [
            transport(payload[:50], chunk_id=3, index=0, total=2),
            transport(response_payload(b"small", 2), chunk_id=4),
            transport(payload[50:], chunk_id=3, index=1, total=2),
        ]
        gw = make_gateway(frames)
        self.assertEqual(gw._read_frame().response.body, b"small")
        self.assertEqual(gw._read_frame().response.body, b"y" * 200)


class WebSocketUpgradeTest(unittest.TestCase):
    def run_upgrade(self, *statuses, on_retry=None):
        remaining = iter(statuses)
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status = next(remaining, 500)
                seen.append(status)
                self.send_response(status)
                if status == 101:
                    key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                    accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
                    self.send_header("Upgrade", "websocket")
                    self.send_header("Connection", "Upgrade")
                    self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                try:
                    gateway._open_websocket(
                        f"ws://127.0.0.1:{server.server_port}/v1/noise?auth_token=must-not-leak",
                        on_retry=on_retry,
                    ).terminate()
                    return seen, None
                except GatewayError as e:
                    return seen, e
            finally:
                server.shutdown()
                thread.join()

    def test_transient_upgrade_recovers(self):
        self.assertEqual(self.run_upgrade(502, 101), ([502, 101], None))

    def test_persistent_outage_stops_after_three_attempts(self):
        seen, error = self.run_upgrade(502, 503, 504, 101)
        self.assertEqual(seen, [502, 503, 504])
        self.assertEqual(error.status, 504)
        self.assertIn("temporarily unavailable", str(error))
        self.assertNotIn("must-not-leak", str(error))

    def test_forbidden_is_not_retried(self):
        woke = []
        seen, error = self.run_upgrade(403, 101, on_retry=woke.append)
        self.assertEqual(seen, [403])
        self.assertEqual(error.status, 403)
        self.assertEqual(woke, [])

    def test_retry_calls_wake_once_on_502(self):
        woke = []
        seen, error = self.run_upgrade(502, 502, 101, on_retry=woke.append)
        self.assertEqual((seen, error, woke), ([502, 502, 101], None, [502]))


def frame_payload(stream_id, kind, body=b"", end=False, status=200, headers=()):
    sf = ServiceFrame(stream_id=stream_id)
    if kind == "response":
        sf.response.status = status
        sf.response.body = body
        sf.response.end_body = end
        for k, v in headers:
            h = sf.response.headers.add()
            h.key, h.value = k, v
    else:
        sf.body_chunk.data = body
        sf.body_chunk.end_body = end
    return transport(ServiceResponse(payload=sf.SerializeToString()).SerializeToString())


def sending_gateway(frames=()):
    gw = make_gateway(list(frames))
    gw.stream = 7
    gw.sent = []
    gw._send_envelope = lambda service, data: gw.sent.append((service, ServiceFrame.FromString(data)))
    return gw


class OpenRequestTest(unittest.TestCase):
    def test_only_call_routes_send_the_hatch_app_header(self):
        gw = sending_gateway()
        for method in ("voice.calls.media_endpoint", "voice.calls.join", "voice.end_call", "chat.stream"):
            gw._open(method)
        headers = [{h.key: h.value for h in frame.request.headers} for _, frame in gw.sent]
        self.assertEqual([h.get("x-app-id") for h in headers], ["hatch-web"] * 3 + [None])

    def test_list_query_values_become_repeated_keys(self):
        gw = sending_gateway()
        gw._open("voice.catalog", query={"source": "library", "gender": ["F", "M"], "query": None})
        self.assertEqual(gw.sent[0][1].request.path,
                         "/api/voice/catalog?source=library&gender=F&gender=M")

    def test_empty_body_routes_drop_the_body(self):
        gw = sending_gateway()
        gw._open("dyi.export", body={"x": 1})
        req = gw.sent[0][1].request
        self.assertEqual(req.body, b"")
        self.assertNotIn("content-type", [h.key for h in req.headers])

    def test_new_services_use_their_ids(self):
        gw = sending_gateway()
        gw._open("rv_migration.enable_export")
        gw._open("ssh.operator.enable")
        self.assertEqual([s for s, _ in gw.sent], [5, 4])


class StreamingRequestTest(unittest.TestCase):
    def test_request_to_streams_chunks_and_returns_headers(self):
        gw = sending_gateway([
            frame_payload(3, "body_chunk", b"other stream", end=True),
            frame_payload(7, "response", b"PK", headers=[("Content-Type", "application/zip")]),
            frame_payload(7, "body_chunk", b"ab"),
            frame_payload(7, "body_chunk", b"cd", end=True),
        ])
        fh, seen = io.BytesIO(), []
        headers = gw.request_to(fh, "dyi.export", on_progress=seen.append)
        self.assertEqual(fh.getvalue(), b"PKabcd")
        self.assertEqual(headers["content-type"], "application/zip")
        self.assertEqual(seen, [2, 4, 6])

    def test_error_status_raises_without_writing(self):
        gw = sending_gateway([
            frame_payload(7, "response", b'{"error":"nope"}', end=True, status=403)])
        fh = io.BytesIO()
        with self.assertRaises(GatewayError) as ctx:
            gw.request_to(fh, "dyi.export")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("nope", str(ctx.exception))
        self.assertEqual(fh.getvalue(), b"")

    def test_request_joins_body_chunks(self):
        gw = sending_gateway([frame_payload(7, "response", b'{"a":'),
                              frame_payload(7, "body_chunk", b"1}", end=True)])
        self.assertEqual(gw.call_json("tasks.list"), {"a": 1})


class ResponseDeadlineTest(unittest.TestCase):
    def stalling_gateway(self, frames, arrival=4):
        gw = sending_gateway()
        clock = [0]
        pending = list(frames)

        def recv(timeout=None):
            if pending:
                clock[0] += arrival
                return pending.pop(0), 0
            if timeout is None:
                raise AssertionError("socket wait has no time limit")
            clock[0] += timeout
            raise WebSocketTimeout("no data")
        gw.ws.recv.side_effect = recv
        return gw, clock

    def test_silent_socket_times_out_within_the_request_timeout(self):
        gw, clock = self.stalling_gateway([])
        with patch.object(gateway.time, "monotonic", lambda: clock[0]), \
                self.assertRaises(TimeoutError):
            gw.request("tasks.list", timeout=5)
        self.assertLessEqual(clock[0], 5)

    def test_reply_that_stalls_between_chunks_times_out_within_the_request_timeout(self):
        payload = response_payload(b"x" * 5000)
        gw, clock = self.stalling_gateway(
            [transport(payload[:2500], chunk_id=-5, index=0, total=2)])
        with patch.object(gateway.time, "monotonic", lambda: clock[0]), \
                self.assertRaises(TimeoutError):
            gw.request("tasks.list", timeout=5)
        self.assertLessEqual(clock[0], 5)

    def test_stalled_handshake_closes_socket_and_times_out(self):
        ws = MagicMock()
        ws.recv.side_effect = WebSocketTimeout("no handshake reply")
        with patch.object(gateway, "WebSocket", return_value=ws), \
                self.assertRaises(TimeoutError):
            Gateway("hatch_sess=secret", vm_id="vm1", access_token="at", hatch_token="ht")
        ws.recv.assert_called_once_with(timeout=20)
        ws.close.assert_called_once()
        query = parse_qs(urlsplit(ws.connect.call_args.args[0]).query)
        self.assertEqual(query["app_id"], ["hatch-web"])


class LoadCookiesTest(unittest.TestCase):
    def write_jar(self, tmp, text):
        path = os.path.join(tmp, "cookies.txt")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_curl_cookie_jar_keeps_httponly_rows_and_drops_other_sites(self):
        jar = ("# Netscape HTTP Cookie File\n"
               "#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t0\thatch_sess\tsecret\n"
               ".muse.ai\tTRUE\t/\tFALSE\t0\ttheme\tdark\n"
               "muse.ai\tFALSE\t/\tFALSE\t0\tempty\t\n"
               ".notmuse.ai\tTRUE\t/\tFALSE\t0\tlookalike\tx\n"
               "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tsession\tabcdatr=\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_jar(tmp, jar)
            self.assertEqual(gateway.load_cookies(path),
                             "hatch_sess=secret; theme=dark; empty=")

    def test_cookie_jar_with_only_other_sites_raises_auth_error(self):
        jar = ("# Netscape HTTP Cookie File\n"
               "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tsession\tabcdatr=\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_jar(tmp, jar)
            with self.assertRaises(AuthError):
                gateway.load_cookies(path)


    def test_a_byte_order_mark_is_not_part_of_the_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write("hatch_sess=secret; theme=dark")
            self.assertEqual(gateway.load_cookies(path), "hatch_sess=secret; theme=dark")
            with open(path, "w", encoding="utf-16") as fh:
                fh.write("hatch_sess=secret")
            with self.assertRaises(AuthError):
                gateway.load_cookies(path)


class SubscribeTest(unittest.TestCase):
    def subscribe(self, *frames, **kw):
        gw, seen = Gateway.__new__(Gateway), []
        head = ServiceFrame(stream_id=1)
        head.response.status = 200
        with patch.object(gw, "_open", return_value=1), \
                patch.object(gw, "_read_frame", side_effect=[head, *frames, OSError("closed")]):
            try:
                gw.subscribe_raw("chat.subscribe", on_record=seen.append, **kw)
            except gateway.GatewayError as e:
                return seen, e.payload
        return seen, None

    def test_every_event_in_the_last_frame_arrives(self):
        last = ServiceFrame(stream_id=1)
        last.body_chunk.data = b'{"a":1}\n{"a":2}\n{"a":3}'
        last.body_chunk.end_body = True
        self.assertEqual(self.subscribe(last), ([b'{"a":1}', b'{"a":2}', b'{"a":3}'], None))

    def test_no_more_events_than_asked_for(self):
        frame = ServiceFrame(stream_id=1)
        frame.body_chunk.data = b'{"a":1}\n{"a":2}\n{"a":3'
        self.assertEqual(self.subscribe(frame, max_records=1), ([b'{"a":1}'], None))

    def test_a_stream_the_server_resets_is_an_error(self):
        frame, reset = ServiceFrame(stream_id=1), ServiceFrame(stream_id=1)
        frame.body_chunk.data = b'{"a":1}\n'
        reset.reset.code, reset.reset.reason = 2, "gone"
        self.assertEqual(self.subscribe(frame, reset), ([b'{"a":1}'], "stream reset 2: gone"))

    def test_a_refused_subscription_is_an_error_not_an_event(self):
        gw = Gateway.__new__(Gateway)
        head, rest = ServiceFrame(stream_id=1), ServiceFrame(stream_id=1)
        head.response.status = 404
        rest.body_chunk.data = b'{"error":"session not found"}\n'
        rest.body_chunk.end_body = True
        seen = []
        with patch.object(gw, "_open", return_value=1), \
                patch.object(gw, "_read_frame", side_effect=[head, rest, OSError("closed")]), \
                self.assertRaises(gateway.GatewayError) as error:
            gw.subscribe_raw("chat.subscribe", on_record=seen.append)
        self.assertEqual(seen, [])
        self.assertIn("session not found", error.exception.payload)
        self.assertEqual(error.exception.status, 404)


class RouteTableTest(unittest.TestCase):
    def test_routes_are_unique_and_use_known_services(self):
        with open(os.path.join(os.path.dirname(gateway.__file__), "routes.json")) as fh:
            routes = json.load(fh)
        names = [r["method"] for r in routes]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(routes), len(ROUTES))
        for r in routes:
            self.assertIn(r.get("service", "daemon"), SERVICE_IDS, r["method"])
            self.assertIn(r["http"], ("GET", "POST", "PUT", "PATCH", "DELETE"), r["method"])
        for name in ("chat.history", "tasks.run", "tasks.pause", "tasks.resume",
                     "email.threads.list", "dyi.export", "peers.status",
                     "spaces.share.template.tables", "spaces.share.template.withdraw",
                     "spaces.templates.card", "peerGoals.unshare"):
            self.assertIn(name, ROUTES)

    def test_open_validates_missing_path_params_and_supports_wildcards(self):
        gw = object.__new__(gateway.Gateway)
        gw.stream = 1
        sent = []
        gw._send_envelope = lambda svc, raw: sent.append((svc, raw))
        with self.assertRaises(ValueError) as ctx:
            gw._open("tasks.pause")
        self.assertIn("job_id", str(ctx.exception))
        gw._open("spaces.cvm.get", path_params={"slug": "my-space", "subpath": "/assets/a b.js"})
        sf = gateway.ServiceFrame()
        sf.ParseFromString(sent[0][1])
        self.assertEqual(sf.request.path, "/spaces/cvm/my-space/assets/a%20b.js")

    def test_get_merges_legacy_body_with_query_and_drops_get_body(self):
        gw = make_gateway([frame_payload(1, "response", b'{"hits":[]}', end=True)])
        gw.stream = 1
        sent = []
        gw._send_envelope = lambda svc, raw: sent.append((svc, raw))
        gw.request("chat.search", body={"query": "katsu", "limit": 10}, query={"limit": "2"})
        sf = gateway.ServiceFrame()
        sf.ParseFromString(sent[0][1])
        self.assertEqual(sf.request.body, b"")
        self.assertEqual(sf.request.path, "/chat/search?query=katsu&limit=2")

    def test_call_json_defaults_to_route_timeout(self):
        gw = object.__new__(gateway.Gateway)
        seen = []
        def fake_exchange(method, path_params, body, query, timeout, route, sink):
            seen.append(timeout)
            sink(b'{"ok":true}')
            return {}
        gw._exchange = fake_exchange
        gw.call_json("spaces.share.template.tables", path_params={"slug": "s"})
        self.assertEqual(seen, [None])

    def test_service_enum_matches_service_ids(self):
        enum = gateway._pool.FindEnumTypeByName("hatch.noise.ServiceType")
        self.assertEqual({v.name: v.number for v in enum.values},
                         {f"SERVICE_{k.upper()}": v for k, v in SERVICE_IDS.items()})


class ExtractRoutesTest(unittest.TestCase):
    def load(self):
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "extract_routes.py")
        spec = importlib.util.spec_from_file_location("extract_routes", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_parses_route_literals(self):
        mod = self.load()
        src = ('x=[{method:"a.b",httpMethod:"GET",path:"/a/{id}",noiseOnly:!0,requestTimeoutMs:12e4,'
               'maxResponseBytes:1/0},{method:"c",httpMethod:"POST",path:"/c",service:"authd",'
               'aliases:["/old"],streaming:!1,maxResponseBytes:0x2400000}]')
        routes = [mod.parse_route(mod.literal(src, i)) for i in (src.index("{method"), src.index('{method:"c"'))]
        self.assertEqual(routes[0], {"method": "a.b", "http": "GET", "path": "/a/{id}",
                                     "noiseOnly": True, "requestTimeoutMs": 120000})
        self.assertEqual(routes[1], {"method": "c", "http": "POST", "path": "/c", "service": "authd",
                                     "aliases": ["/old"], "streaming": False,
                                     "maxResponseBytes": 0x2400000})

    def test_crawl_follows_immutable_and_legacy_chunk_paths(self):
        mod = self.load()
        pages = {
            "/": '<script src="/_next/static/immutable/chunks/app-1.js"></script>',
            "/_next/static/immutable/chunks/app-1.js": 'a="static/immutable/chunks/routes-2.js";b="static/chunks/old-3.js"',
            "/_next/static/immutable/chunks/routes-2.js": 'c="static/immutable/chunks/app-1.js"',
            "/_next/static/chunks/old-3.js": "",
        }
        fetched = []

        def get(url, **kw):
            path = url[len(mod.ORIGIN):]
            fetched.append(path)
            return MagicMock(status_code=200 if path in pages else 404, text=pages.get(path, ""))

        fake_sess = MagicMock()
        fake_sess.get.side_effect = get
        with patch.object(mod, "load_cookies", return_value={}), \
                patch.object(mod.rq, "get", side_effect=get), \
                patch.object(mod.rq, "Session", return_value=fake_sess):
            chunks = mod.crawl("cookies.txt")
        fake_sess.close.assert_called()
        self.assertEqual(sorted(chunks), ["chunks/old-3.js", "immutable/chunks/app-1.js",
                                          "immutable/chunks/routes-2.js"])
        self.assertEqual(sorted(fetched), sorted(pages))


if __name__ == "__main__":
    unittest.main()
