import base64
import threading
import time
import unittest
from unittest import mock

from muse_cli import audio, voice_call as vc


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
                                 "vip_ip6": None, "audio_ssrc": 1234})

    def test_optional_fields_are_omitted_when_absent(self):
        join = dict(JOIN, vip_type=None, client_audio_ssrc=None)
        self.assertNotEqual(vc.join_payload("s1", 7, join), base64.b64encode(JOIN_BYTES).decode())
        join["client_audio_ssrc"] = 42
        self.assertNotEqual(vc.join_payload("s1", 7, join), base64.b64encode(JOIN_BYTES).decode())

    def test_a_reply_without_a_transaction_id_is_rejected(self):
        raw = base64.b64encode(bytes.fromhex("1802733100")).decode()
        with self.assertRaises(vc.VoiceCallError):
            vc.parse_join_reply(raw)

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
        self.assertEqual(body, {"call_id": "c1", "payload_b64": "abc", "call_media_type": "audio"})

    def test_the_audio_join_body_carries_the_admission_and_payload(self):
        endpoint = vc.media_endpoint({"host": "cosmos.example", "port": 3478, "vip_type": "META_AI",
                                      "enable_media_to_cosmos": True})
        payload = vc.join_payload("s1", 7, JOIN)
        body = vc.join_body(payload, call_id="c1", admission={"client_session_id": "s1"})
        self.assertEqual(body, {"call_id": "c1", "admission": {"client_session_id": "s1"},
                                "payload_b64": payload, "call_media_type": "audio"})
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
    def collect(self, call, until, timeout=2.0):
        events = []
        call.emit = lambda name, data: events.append((name, data))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not until(events):
            time.sleep(0.01)
        return events

    def test_a_call_reports_connecting_active_and_ended(self):
        session = FakeSession()
        call = vc.VoiceCall("a1", None, lambda stop: session)
        events = []
        call.emit = lambda name, data: events.append((name, data))
        call.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(events) < 2:
            time.sleep(0.01)
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "active"])
        self.assertTrue(call.stop())
        while time.monotonic() < deadline and len(events) < 3:
            time.sleep(0.01)
        self.assertEqual(events[2][1], {"attempt_id": "a1", "state": "ended", "reason": "hung up"})
        self.assertTrue(session.closed)
        self.assertFalse(call.running)

    def test_hanging_up_while_connecting_is_not_an_error(self):
        def connect(stop):
            stop.set()
            raise vc.VoiceCallError("The call was cancelled.")

        call = vc.VoiceCall("a1", None, connect)
        events = []
        call.emit = lambda name, data: events.append((name, data))
        call.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not events:
            time.sleep(0.01)
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "ended"])
        self.assertEqual(events[-1][1], {"attempt_id": "a1", "state": "ended", "reason": "hung up"})

    def test_a_failed_connect_reports_an_error(self):
        def connect(stop):
            raise vc.VoiceCallError("no media engine")
        call = vc.VoiceCall("a2", None, connect)
        events = []
        call.emit = lambda name, data: events.append((name, data))
        call.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(events) < 2:
            time.sleep(0.01)
        self.assertEqual(events[-1][1]["state"], "error")
        self.assertEqual(events[-1][1]["message"], "no media engine")
        self.assertFalse(call.running)

    def test_cancel_does_not_report_an_end(self):
        call = vc.VoiceCall("a3", None, lambda stop: FakeSession())
        events = []
        call.emit = lambda name, data: events.append((name, data))
        call.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(events) < 2:
            time.sleep(0.01)
        call.cancel()
        time.sleep(0.05)
        self.assertEqual([e[1]["state"] for e in events], ["connecting", "active"])

    def test_stop_before_start_does_nothing(self):
        self.assertFalse(vc.VoiceCall("a4", None, lambda stop: FakeSession()).stop())


class CaptureTest(unittest.TestCase):
    def test_capture_uses_the_shared_recorder(self):
        with mock.patch("muse_cli.audio.recorder_command", return_value=["arecord", "-q"]):
            self.assertEqual(vc.capture_command(), ["arecord", "-q"])

    def test_a_missing_recorder_is_actionable(self):
        with mock.patch("muse_cli.audio.recorder_command", return_value=None), \
                mock.patch("muse_cli.audio.sys.platform", "linux"):
            with self.assertRaises(vc.VoiceCallError) as e:
                vc.capture_command()
        self.assertIn("Install arecord", str(e.exception))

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
        return self._answer

    def close(self):
        self.closed = True


class JoinCallTest(unittest.TestCase):
    def test_the_endpoint_comes_before_the_join(self):
        gw = FakeGateway()
        endpoint, (_, reply) = vc.join_call(gw, "s1", 7, JOIN, call_id="c1")
        self.assertEqual([c[0] for c in gw.calls], ["voice.calls.media_endpoint", "voice.calls.join"])
        self.assertEqual(endpoint["host"], "cosmos.example")
        self.assertEqual(reply["server_ufrag"], "v2")

    def test_the_join_body_carries_the_payload_and_the_admission(self):
        gw = FakeGateway()
        vc.join_call(gw, "s1", 7, JOIN, call_id="c1")
        body = gw.calls[1][1]
        self.assertEqual(body["call_id"], "c1")
        self.assertEqual(body["call_media_type"], "audio")
        self.assertEqual(body["payload_b64"], vc.join_payload("s1", 7, JOIN))

    def test_an_account_without_cosmos_never_sends_a_join(self):
        gw = FakeGateway(endpoint={"host": "h", "enable_media_to_cosmos": False})
        with self.assertRaises(vc.VoiceCallError):
            vc.join_call(gw, "s1", 7, JOIN)
        self.assertEqual([c[0] for c in gw.calls], ["voice.calls.media_endpoint"])

    def test_a_join_without_a_reply_is_an_error(self):
        gw = FakeGateway(answer={})
        with self.assertRaises(vc.VoiceCallError):
            vc.join_call(gw, "s1", 7, JOIN)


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
        self.assertEqual(p["client_dtls_fingerprint"], "AB:CD:EF")
        self.assertEqual(p["client_audio_ssrc"], 12345)
        self.assertEqual(p["client_dtls_mode"], "ACTIVE")

    def test_a_sdp_without_credentials_is_rejected(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.client_params("v=0\n")

    def test_the_join_carries_the_server_identity(self):
        with self.assertRaises(vc.VoiceCallError):
            vc.join_fields(vc.client_params(SDP), {"host": "h"}, {"server_ufrag": "s"})
        join = vc.join_fields(vc.client_params(SDP), {"host": "h", "vip_type": "META_AI"}, {
            "server_ufrag": "s", "server_ice_pwd": "p",
            "server_private_key": "k", "server_public_key": "u"})
        self.assertEqual((join["server_ufrag"], join["edgeray_vip"]), ("s", "META_AI"))
        self.assertEqual(join["client_ufrag"], "abcd")

    def test_the_answer_is_ice_lite_and_dtls_passive(self):
        sdp = vc.remote_sdp({"host": "h", "ip4": "10.0.0.1", "port": 3478},
                            {"server_ufrag": "v2", "audio_ssrc": 1234}, "AA:BB")
        for line in ("a=ice-lite", "a=setup:passive", "a=ice-ufrag:v2", "a=fingerprint:sha-256 AA:BB", "a=ssrc:1234"):
            self.assertIn(line, sdp)
        with self.assertRaises(vc.VoiceCallError):
            vc.remote_sdp({"host": "h"}, {"server_ufrag": "v2"}, None)


if __name__ == "__main__":
    unittest.main()
