import base64
import threading
import time
import unittest
from concurrent.futures import Future
from datetime import datetime, timezone
from unittest import mock
from uuid import UUID

from muse_cli import audio, media, voice_call as vc
from muse_cli.gateway import AuthError, GatewayError


JOIN = {
    "client_ufrag": "u",
    "server_ufrag": "v",
    "client_ice_pwd": "p",
    "server_ice_pwd": "q",
    "server_private_key": "k",
    "client_dtls_fingerprint": "f",
    "server_public_key": "K",
    "edgeray_vip": "vip",
    "vip_type": "META_AI",
    "enable_dtls_in_stun": False,
}

# Hand-assembled from the Compact Thrift spec, not from the writer under test.
JOIN_BYTES = bytes.fromhex(
    "18027331250e00"                      # header: session "s1", transaction 7
    "1c"                                  # body: field 1 (struct) = JOIN_REQUEST
    "180175" "180176" "1c"                # client ufrag, server ufrag, secrets
    "280170" "180171" "18016b" "00"       # client pwd, server pwd, private key
    "180166" "18014b" "1803766970"        # fingerprint, public key, vip
    "2504" "3502" "1500" "1504" "12" "00"  # dtls passive, audio, video, vip type, stun
    "00"                                  # stop body
)

REPLY_BYTES = bytes.fromhex(
    "18027331250e00"                      # header: session "s1", transaction 7
    "2c"                                  # body: field 2 (struct) = JOIN_RESPONSE
    "18027632" "180831302e302e302e31" "36a413" "00"
    "00"
)


class CompactThriftTest(unittest.TestCase):
    def test_join_payload_matches_the_hand_built_bytes(self):
        payload = vc.join_payload("s1", 7, JOIN)
        self.assertEqual(base64.b64decode(payload), JOIN_BYTES)

    def test_join_reply_is_parsed(self):
        header, reply = vc.parse_join_reply(base64.b64encode(REPLY_BYTES).decode())
        self.assertEqual(header, {"client_session_id": "s1", "server_info_data": None, "transaction_id": 7})
        self.assertEqual(reply, {"server_ufrag": "v2", "vip_ip4": "10.0.0.1",
                                 "vip_ip6": None})

    def test_optional_fields_are_omitted_when_absent(self):
        join = dict(JOIN, vip_type=None, client_audio_ssrc=None)
        self.assertNotEqual(vc.join_payload("s1", 7, join), base64.b64encode(JOIN_BYTES).decode())
        join["client_audio_ssrc"] = 42
        self.assertNotEqual(vc.join_payload("s1", 7, join), base64.b64encode(JOIN_BYTES).decode())

    def test_a_reply_without_a_transaction_id_is_rejected(self):
        raw = base64.b64encode(bytes.fromhex("1802733100")).decode()
        with self.assertRaises(vc.VoiceCallError):
            vc.parse_join_reply(raw)

    def test_booleans_inside_a_container_are_skipped(self):
        # An unknown list of three booleans ahead of a string field.
        r = vc._Reader(bytes([0x19, 0x31, 1, 2, 1, 0x18, 2]) + b"ok")
        _, kind = r.field()
        r.skip(kind)
        self.assertEqual(r.field(), (2, vc._BINARY))
        self.assertEqual(r.string(), "ok")

    def test_a_truncated_reply_is_rejected(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.parse_join_reply(base64.b64encode(REPLY_BYTES[:-4]).decode())


class MediaEndpointTest(unittest.TestCase):
    def test_the_raw_endpoint_is_mapped(self):
        # The route answers in snake_case, as the web client receives it.
        self.assertEqual(
            vc.media_endpoint({"host": "cosmos.example", "port": 3478, "vip_type": "META_AI",
                               "ip4_address": "10.0.0.1", "enable_media_to_cosmos": True}),
            {"host": "cosmos.example", "port": 3478, "vip_type": "META_AI", "ip4": "10.0.0.1", "ip6": None})

    def test_an_account_without_cosmos_is_rejected(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.media_endpoint({"host": "cosmos.example", "enable_media_to_cosmos": False})
        with self.assertRaises(vc.VoiceCallError):
            vc.media_endpoint({})

    def test_the_join_body_carries_the_payload_and_drops_empty_admission(self):
        body = vc.join_body("abc", call_id="c1", admission=None)
        self.assertEqual(body, {"call_id": "c1", "payload_b64": "abc", "call_media_type": "audio",
                                "enable_media_to_cosmos": True})

    def test_the_audio_join_body_carries_the_admission_and_payload(self):
        endpoint = vc.media_endpoint({"host": "cosmos.example", "port": 3478, "vip_type": "META_AI",
                                      "enable_media_to_cosmos": True})
        payload = vc.join_payload("s1", 7, JOIN)
        body = vc.join_body(payload, call_id="c1", admission={"client_session_id": "s1"})
        self.assertEqual(body, {"call_id": "c1", "admission": {"client_session_id": "s1"},
                                "payload_b64": payload, "call_media_type": "audio",
                                "enable_media_to_cosmos": True})
        self.assertEqual(endpoint["vip_type"], "META_AI")


class FakeSession:
    def __init__(self, reason="hung up"):
        self.reason = reason
        self.closed = False

    def wait(self, stop):
        stop.wait(2)
        return self.reason

    def close(self):
        self.closed = True


class VoiceCallTest(unittest.TestCase):
    def watch(self, call):
        events = []
        call.emit = lambda name, data: events.append((name, data))
        return events

    def wait(self, events, until, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not until(events):
            time.sleep(0.01)
        return events

    def test_a_call_reports_connecting_active_and_ended(self):
        session = FakeSession()
        call = vc.VoiceCall("a1", None, lambda stop: session)
        events = self.watch(call)
        call.start()
        self.wait(events, lambda ev: len(ev) >= 2)
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "active"])
        self.assertTrue(call.stop())
        self.wait(events, lambda ev: len(ev) >= 3)
        self.assertEqual(events[2][1], {"attempt_id": "a1", "state": "ended", "reason": "hung up"})
        self.assertTrue(session.closed)
        self.assertFalse(call.running)

    def test_hanging_up_while_connecting_is_not_an_error(self):
        def connect(stop):
            stop.set()
            raise media.CallCancelled()

        call = vc.VoiceCall("a1", None, connect)
        events = self.watch(call)
        call.start()
        self.wait(events, lambda ev: bool(ev))
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "ended"])
        self.assertEqual(events[-1][1], {"attempt_id": "a1", "state": "ended", "reason": "hung up"})

    def test_a_failed_connect_reports_an_error(self):
        def connect(stop):
            raise vc.VoiceCallError("no media engine")
        call = vc.VoiceCall("a2", None, connect)
        events = self.watch(call)
        call.start()
        self.wait(events, lambda ev: len(ev) >= 2)
        self.assertEqual(events[-1][1]["state"], "error")
        self.assertEqual(events[-1][1]["message"], "no media engine")
        self.assertFalse(call.running)

    def test_cancel_does_not_report_an_end(self):
        call = vc.VoiceCall("a3", None, lambda stop: FakeSession())
        events = self.watch(call)
        call.start()
        self.wait(events, lambda ev: len(ev) >= 2)
        call.cancel()
        time.sleep(0.05)
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "active"])

    def test_stop_before_start_does_nothing(self):
        self.assertFalse(vc.VoiceCall("a4", None, lambda stop: FakeSession()).stop())


class CaptureTest(unittest.TestCase):
    def test_the_recorder_prefers_arecord_then_ffmpeg(self):
        with mock.patch("muse_cli.audio.sys.platform", "linux"), \
                mock.patch("muse_cli.audio.shutil.which", side_effect=lambda name: f"/usr/bin/{name}") as which:
            self.assertEqual(audio.recorder_command()[:4], ["arecord", "-q", "-f", "S16_LE"])
            which.side_effect = lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None
            self.assertEqual(audio.recorder_command()[4:8], ["-f", "alsa", "-i", "default"])
            which.side_effect = None
            which.return_value = None
            self.assertIsNone(audio.recorder_command())

    def test_the_recorder_uses_avfoundation_on_darwin(self):
        with mock.patch("muse_cli.audio.sys.platform", "darwin"), \
                mock.patch("muse_cli.audio.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
            cmd = audio.recorder_command()
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(cmd[4:8], ["-f", "avfoundation", "-i", "none:default"])

    def test_capture_uses_the_shared_recorder(self):
        with mock.patch("muse_cli.audio.recorder_command", return_value=["arecord", "-q"]):
            self.assertEqual(audio.require_recorder(), ["arecord", "-q"])

    def test_a_missing_recorder_is_actionable(self):
        with mock.patch("muse_cli.audio.recorder_command", return_value=None), \
                mock.patch("muse_cli.audio.sys.platform", "linux"):
            with self.assertRaises(audio.AudioError) as e:
                audio.require_recorder()
        self.assertIn("Install arecord", str(e.exception))

    def test_windows_gets_a_clear_error_instead_of_a_recorder(self):
        with mock.patch("muse_cli.audio.sys.platform", "win32"), \
                mock.patch("muse_cli.audio.shutil.which", return_value="C:/ffmpeg/ffmpeg.exe"):
            self.assertIsNone(audio.recorder_command())
            with self.assertRaises(audio.AudioError) as e:
                audio.require_recorder()
        self.assertIn("macOS and Linux", str(e.exception))

    def test_the_recorder_does_not_chatter_into_the_log(self):
        with mock.patch.object(audio.subprocess, "Popen", return_value=mock.Mock()) as popen:
            audio.start_recorder(["arecord", "-q"])
        self.assertEqual(popen.call_args.kwargs["stderr"], audio.subprocess.DEVNULL)

    def test_terminate_leaves_a_finished_recorder_alone(self):
        proc = mock.Mock()
        proc.poll.return_value = 0
        audio.terminate(proc)
        proc.terminate.assert_not_called()

    def test_terminate_survives_a_recorder_that_exits_first(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.terminate.side_effect = ProcessLookupError
        audio.terminate(proc)
        proc.wait.assert_called_once_with(timeout=1)


class FakeGateway:
    def __init__(self, endpoint=None, answer=None):
        self.calls = []
        self.closed = False
        self._endpoint = endpoint if endpoint is not None else {
            "host": "cosmos.example", "port": 3478, "vip_type": "META_AI",
            "ip4_address": "10.0.0.1", "enable_media_to_cosmos": True,
        }
        self._answer = answer if answer is not None else {
            "payload_b64": base64.b64encode(REPLY_BYTES).decode()
        }

    def call_json(self, method, **kwargs):
        self.calls.append((method, kwargs.get("body")))
        if method == "voice.calls.media_endpoint":
            return self._endpoint
        if method == "voice.end_call":
            return {"ok": True}
        return self._answer

    def close(self):
        self.closed = True


class JoinCallTest(unittest.TestCase):
    def test_the_join_selects_cosmos(self):
        gw = FakeGateway()
        vc.send_join(gw, "s1", 7, JOIN)
        self.assertIs(gw.calls[-1][1]["enable_media_to_cosmos"], True)

    def connect_cosmos(self, gateway, stop=None, accept_error=None):
        caller = mock.Mock()
        caller.run.side_effect = [SDP, accept_error]
        caller.call.pc.connectionState = "connected"
        identity = {"server_private_key": "key", "server_public_key": "cert",
                    "fingerprint": "AA:BB"}
        with (mock.patch.object(media, "load", return_value=(None, None)),
              mock.patch.object(media, "open_devices", return_value=(None, None)),
              mock.patch.object(media, "Session", return_value=caller),
              mock.patch.object(media, "server_identity", return_value=identity)):
            return vc.cosmos_call(gateway, stop)

    def gateway_for(self, gw):
        gateway = vc.VoiceGateway(lambda: gw)
        self.addCleanup(gateway.close)
        return gateway

    def test_a_cosmos_call_sends_hatch_audio_admission(self):
        gw = FakeGateway()
        call = self.connect_cosmos(self.gateway_for(gw))
        self.addCleanup(call.close)
        self.assertEqual([method for method, _ in gw.calls], ["voice.calls.media_endpoint", "voice.calls.join"])
        body = gw.calls[-1][1]
        self.assertEqual(UUID(body["call_id"]).version, 4)
        self.assertEqual(body["device"], "app-audio")
        self.assertEqual(body["call_media_type"], "audio")
        payload = base64.b64decode(body["payload_b64"])
        self.assertIn(b"\x19\x2c\x18\x0fjoining_context", payload)  # field 7, list of two structs
        self.assertIn(b"meta_ai_session_metadata", payload)
        calling_params = (b"\x15\x34\x18\x0f156025504001094\x18\x0decto_voice_ai\x00")
        self.assertIn(b"\x28\x23" + calling_params + b"\x15\x34", payload)  # fields 16 and 17

    def test_hanging_up_ends_the_same_cosmos_call_before_closing_gateway(self):
        gw = FakeGateway()
        connect = mock.Mock(return_value=gw)
        gateway = vc.VoiceGateway(connect)
        self.addCleanup(gateway.close)
        call = self.connect_cosmos(gateway)
        self.assertFalse(gw.closed)
        joined_body = gw.calls[-1][1]
        call.close()
        call.close()
        self.assertEqual([method for method, _ in gw.calls], [
            "voice.calls.media_endpoint", "voice.calls.join", "voice.end_call"])
        ended_body = gw.calls[-1][1]
        self.assertEqual(ended_body["call_id"], joined_body["call_id"])
        self.assertEqual(ended_body["client_session_id"], call.session_id)
        self.assertLess(ended_body["call_started_at"], ended_body["call_ended_at"])
        self.assertFalse(gw.closed)
        self.connect_cosmos(gateway).close()
        connect.assert_called_once_with()
        gateway.close()
        self.assertTrue(gw.closed)

    def test_an_unconfirmed_end_is_reported_and_discards_the_connection(self):
        gw = FakeGateway()
        send = gw.call_json
        gw.call_json = lambda method, **kw: {"ok": False} if method == "voice.end_call" else send(method, **kw)
        gateway = self.gateway_for(gw)
        call = self.connect_cosmos(gateway)
        call.session.wait.return_value = "hung up"
        events = []
        vc.VoiceCall("a1", lambda name, data: events.append(data), lambda stop: call).run()
        self.assertEqual(events[-1]["state"], "error")
        self.assertIn("Cosmos did not confirm the hang-up", events[-1]["message"])
        self.assertTrue(gw.closed)

    def test_a_transport_error_while_ending_discards_the_connection(self):
        gw = FakeGateway()
        send = gw.call_json

        def fail_end(method, **kw):
            if method == "voice.end_call":
                raise OSError("socket closed")
            return send(method, **kw)

        gw.call_json = fail_end
        call = self.connect_cosmos(self.gateway_for(gw))
        with self.assertRaisesRegex(vc.VoiceCallError, "Cosmos did not confirm the hang-up"):
            call.close()
        self.assertTrue(gw.closed)

    def gateway_that_dies(self, method):
        """A connection that breaks on its second `method`, and the one after it."""
        dead, fresh = FakeGateway(), FakeGateway()
        send = dead.call_json

        def call_json(name, **kw):
            if name == method and any(sent == "voice.end_call" for sent, _ in dead.calls):
                raise OSError("socket closed")
            return send(name, **kw)

        dead.call_json = call_json
        connect = mock.Mock(side_effect=[dead, fresh])
        gateway = vc.VoiceGateway(connect)
        self.addCleanup(gateway.close)
        self.connect_cosmos(gateway).close()
        return gateway, dead, fresh

    def test_a_connection_that_died_between_calls_is_replaced(self):
        gateway, dead, fresh = self.gateway_that_dies("voice.calls.media_endpoint")
        self.connect_cosmos(gateway).close()
        self.assertTrue(dead.closed)
        self.assertEqual([method for method, _ in fresh.calls], [
            "voice.calls.media_endpoint", "voice.calls.join", "voice.end_call"])

    def test_a_connection_that_died_during_the_call_still_hangs_up(self):
        gateway, dead, fresh = self.gateway_that_dies("voice.end_call")
        call = self.connect_cosmos(gateway)
        call.close()
        self.assertTrue(dead.closed)
        self.assertEqual([(method, body["call_id"]) for method, body in fresh.calls],
                         [("voice.end_call", call.call_id)])
        self.assertFalse(fresh.closed)

    def test_a_first_connection_that_fails_is_not_retried(self):
        gw = mock.Mock()
        gw.call_json.side_effect = OSError("socket closed")
        connect = mock.Mock(return_value=gw)
        with self.assertRaisesRegex(OSError, "socket closed"):
            vc._lookup_endpoint(vc.VoiceGateway(connect), threading.Event())
        connect.assert_called_once_with()

    def test_an_unparseable_reply_still_ends_the_admitted_call(self):
        gw = FakeGateway(answer={"payload_b64": "!!!!"})
        with self.assertRaises(vc.VoiceCallError):
            self.connect_cosmos(self.gateway_for(gw))
        self.assertEqual([method for method, _ in gw.calls], [
            "voice.calls.media_endpoint", "voice.calls.join", "voice.end_call"])
        self.assertEqual(gw.calls[-1][1]["call_id"], gw.calls[-2][1]["call_id"])

    def test_a_hang_up_before_a_connection_is_opened_starts_no_gateway(self):
        connect = mock.Mock()
        gateway = vc.VoiceGateway(connect)
        self.addCleanup(gateway.close)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(media.CallCancelled):
            vc._lookup_endpoint(gateway, stop)
        connect.assert_not_called()

    def test_the_end_call_allows_for_a_slow_vm(self):
        gw = mock.Mock()
        gw.call_json.return_value = {"ok": True}
        vc.end_call(gw, "c1", "s1", datetime.now(timezone.utc))
        self.assertEqual(gw.call_json.call_args.kwargs["timeout"], 10)

    def test_a_device_failure_returns_before_the_endpoint_lookup_finishes(self):
        gw = FakeGateway()
        gateway = self.gateway_for(gw)
        gateway.acquire()
        lookup = Future()
        lookup.set_running_or_notify_cancel()
        exception = lookup.exception

        def check_done(*args, **kwargs):
            self.assertTrue(lookup.done(), "checking an incomplete lookup blocks")
            return exception(*args, **kwargs)

        with (mock.patch.object(vc, "_background", return_value=lookup),
              mock.patch.object(media, "load", return_value=(None, None)),
              mock.patch.object(media, "open_devices", side_effect=audio.AudioError("missing mic")),
              mock.patch.object(lookup, "exception", side_effect=check_done)):
            with self.assertRaisesRegex(audio.AudioError, "missing mic"):
                vc.cosmos_call(gateway, None)
            self.assertFalse(gw.closed)
            with self.assertRaisesRegex(vc.VoiceCallError, "already in use"):
                gateway.acquire()
            lookup.set_result((gw, gw._endpoint))
            self.assertTrue(gw.closed)

    def test_a_failed_end_does_not_hide_the_media_start_error(self):
        gw = FakeGateway()
        send = gw.call_json
        gw.call_json = lambda method, **kw: {"ok": False} if method == "voice.end_call" else send(method, **kw)
        with self.assertLogs(vc.__name__, level="WARNING") as logs:
            with self.assertRaisesRegex(media.MediaError, "bad remote answer"):
                self.connect_cosmos(self.gateway_for(gw), accept_error=media.MediaError("bad remote answer"))
        self.assertIn("Cosmos did not confirm the hang-up", logs.output[-1])
        self.assertTrue(gw.closed)

    def test_cancellation_before_join_sends_no_requests(self):
        gw = FakeGateway()
        stop = threading.Event()
        stop.set()
        connect = mock.Mock(return_value=gw)
        with self.assertRaises(media.CallCancelled):
            self.connect_cosmos(vc.VoiceGateway(connect), stop)
        connect.assert_not_called()
        self.assertEqual(gw.calls, [])

    def test_a_hang_up_does_not_wait_out_the_endpoint_lookup(self):
        gw = FakeGateway()
        gateway = self.gateway_for(gw)
        gateway.acquire()
        lookup = Future()
        lookup.set_running_or_notify_cancel()
        caller = mock.Mock()
        caller.run.return_value = SDP
        stop = threading.Event()
        timer = threading.Timer(0.3, stop.set)
        with (mock.patch.object(vc, "_background", return_value=lookup),
              mock.patch.object(media, "load", return_value=(None, None)),
              mock.patch.object(media, "open_devices", return_value=(None, None)),
              mock.patch.object(media, "Session", return_value=caller)):
            timer.start()
            try:
                with self.assertRaises(media.CallCancelled):
                    vc.cosmos_call(gateway, stop)
            finally:
                timer.cancel()
        self.assertEqual(gw.calls, [])
        lookup.set_result((gw, gw._endpoint))
        self.assertTrue(gw.closed)

    def test_a_timeout_on_the_replacement_connection_ends_the_call(self):
        dead, fresh = mock.Mock(), mock.Mock()
        dead.call_json.side_effect = OSError("socket closed")
        fresh.call_json.side_effect = TimeoutError("no response for voice.calls.media_endpoint")
        gateway = vc.VoiceGateway(mock.Mock(side_effect=[dead, fresh]))
        self.addCleanup(gateway.close)
        gateway.acquire()
        gateway.release(reusable=True)
        caller = mock.Mock()
        caller.run.return_value = SDP
        events = []
        call = vc.VoiceCall("a1", lambda _event, data: events.append(data),
                            lambda stop: vc.cosmos_call(gateway, stop))
        with (mock.patch.object(media, "load", return_value=(None, None)),
              mock.patch.object(media, "open_devices", return_value=(None, None)),
              mock.patch.object(media, "Session", return_value=caller)):
            call.start()
            call._worker.join(5)
            stuck = call._worker.is_alive()
            call.close()  # A worker that is stuck must not outlive the test.
        self.assertFalse(stuck, "the call stayed on connecting")
        self.assertEqual([e["state"] for e in events], ["connecting", "error"])
        self.assertIn("no response for voice.calls.media_endpoint", events[-1]["message"])
        for gw in (dead, fresh):
            self.assertEqual([c.args[0] for c in gw.call_json.call_args_list], ["voice.calls.media_endpoint"])
            gw.close.assert_called_once_with()
        self.assertFalse(gateway._in_use)
        caller.close.assert_called_once_with()

    def test_cancellation_during_join_ends_the_admitted_call(self):
        gw = FakeGateway()
        stop = threading.Event()
        send = gw.call_json

        def cancel_on_join(method, **kwargs):
            if method == "voice.calls.join":
                stop.set()
            return send(method, **kwargs)

        gw.call_json = cancel_on_join
        gateway = self.gateway_for(gw)
        with self.assertRaises(media.CallCancelled):
            self.connect_cosmos(gateway, stop)
        self.assertEqual(gw.calls[-1][0], "voice.end_call")
        self.assertEqual(gw.calls[-1][1]["call_id"], gw.calls[-2][1]["call_id"])
        self.assertFalse(gw.closed)

    def test_the_endpoint_requests_cosmos(self):
        gw = mock.Mock()
        gw.call_json.return_value = FakeGateway()._endpoint
        vc.media_endpoint_of(gw)
        gw.call_json.assert_called_once_with("voice.calls.media_endpoint",
                                             timeout=5,
                                             query={"enable_media_to_cosmos": "true"})

    def test_gateway_errors_name_the_failed_voice_route(self):
        for method, send in (("voice.calls.media_endpoint", lambda gw: vc.media_endpoint_of(gw)),
                             ("voice.calls.join", lambda gw: vc.send_join(gw, "s1", 7, JOIN))):
            with self.subTest(method=method):
                gw = mock.Mock()
                gw.call_json.side_effect = GatewayError(400, "voice_app_id_required")
                with self.assertRaises(vc.VoiceCallError) as ctx:
                    send(gw)
                self.assertIn(method, str(ctx.exception))
                self.assertIn("voice_app_id_required", str(ctx.exception))

    def test_an_expired_login_is_marked_as_auth(self):
        gw = mock.Mock()
        gw.call_json.side_effect = AuthError("Your muse.ai login was refused.")
        with self.assertRaises(vc.VoiceCallError) as ctx:
            vc.media_endpoint_of(gw)
        self.assertEqual(ctx.exception.kind, "auth")

    def test_an_account_without_cosmos_never_sends_a_join(self):
        gw = FakeGateway(endpoint={"host": "h", "enable_media_to_cosmos": False})
        with self.assertRaises(vc.VoiceCallError):
            self.connect_cosmos(self.gateway_for(gw))
        self.assertEqual([c[0] for c in gw.calls], ["voice.calls.media_endpoint"])

    def test_a_join_without_a_reply_is_an_error(self):
        gw = FakeGateway(answer={})
        with self.assertRaises(vc.VoiceCallError):
            self.connect_cosmos(self.gateway_for(gw))


SDP = """v=0
o=- 1 2 IN IP4 127.0.0.1
m=audio 40000 UDP/TLS/RTP/SAVPF 111
a=ice-ufrag:abcd
a=ice-pwd:wxyz
a=fingerprint:sha-256 AB:CD:EF
a=ssrc:12345 cname:local
"""


class SdpTest(unittest.TestCase):
    def test_the_parameters_come_from_our_own_sdp(self):
        p = vc.client_params(SDP)
        self.assertEqual(p["client_ufrag"], "abcd")
        self.assertEqual(p["client_ice_pwd"], "wxyz")
        self.assertEqual(p["client_dtls_fingerprint"], "sha-256 AB:CD:EF")
        self.assertEqual(p["client_audio_ssrc"], 12345)
        self.assertEqual(p["client_dtls_mode"], "ACTIVE")

    def test_a_sdp_without_credentials_is_rejected(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.client_params("v=0\n")

    def test_the_join_carries_the_server_identity(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.join_fields(vc.client_params(SDP), {"host": "h"}, {"server_ufrag": "s"})
        endpoint = {"host": "cosmos.example", "vip_type": "HATCH",
                    "ip4": "192.0.2.1", "ip6": "2001:db8::1"}
        join = vc.join_fields(vc.client_params(SDP), endpoint, {
            "server_ufrag": "s", "server_ice_pwd": "p",
            "server_private_key": "k", "server_public_key": "u"})
        self.assertEqual(join["edgeray_vip"], "2001:db8::1")
        self.assertEqual(join["vip_type"], "HATCH")
        self.assertEqual(join["server_ufrag"], "s")
        self.assertEqual(join["client_ufrag"], "abcd")

    def test_the_answer_is_ice_lite_and_dtls_passive(self):
        endpoint = {"host": "h", "ip4": "192.0.2.1", "port": 3478}
        server = {"server_ufrag": "v1", "server_ice_pwd": "test-password", "fingerprint": "AA:BB"}
        sdp = vc.remote_sdp(endpoint, {"server_ufrag": "v2", "vip_ip6": "2001:db8::1"}, server)
        for line in ("a=ice-lite", "a=setup:passive", "a=ice-ufrag:v2", "a=ice-pwd:test-password",
                     "m=audio 3478 TCP/DTLS/RTP/SAVPF 111",
                     "a=fingerprint:sha-256 AA:BB", "a=ssrc:200 cname:conversation_bot_audio",
                     "1 tcp 2122260224 192.0.2.1 3478 typ host tcptype passive",
                     "1 tcp 2122260224 2001:db8::1 3478 typ host tcptype passive"):
            self.assertIn(line, sdp)
        with self.assertRaises(vc.VoiceCallError):
            vc.remote_sdp(endpoint, {}, {})

    def test_an_endpoint_dns_lookup_can_be_cancelled(self):
        endpoint = {"host": "cosmos.example"}
        server = {"server_ufrag": "v1", "server_ice_pwd": "test-password", "fingerprint": "AA:BB"}
        stop = threading.Event()
        with (mock.patch.object(vc, "_background", return_value=Future()),
              mock.patch.object(vc, "wait", side_effect=lambda *args, **kwargs: stop.set()) as wait):
            with self.assertRaises(media.CallCancelled):
                vc.remote_sdp(endpoint, {}, server, stop=stop)
        wait.assert_called_once()


if __name__ == "__main__":
    unittest.main()
