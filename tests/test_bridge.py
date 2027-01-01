import importlib.util
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from curl_cffi import CurlError

from muse_cli import bridge, demo, dictation, extras, gateway, media
from muse_cli.gateway import AuthError, GatewayError

NOT_FOUND = '{"ok":false,"error":{"code":"not_found","message":"session not found"}}'


def ev(seq, role="assistant", text="hi", status="completed", reply_to="", data=None,
       at=None, session_id=None):
    mid = f"{role}-msg-{seq}"
    payload = {"display_text": text, "content": text, "role": role, "message_id": mid,
               "reply_to_message_id": reply_to, "session_id": session_id or "main-uuid",
               "is_thread": bool(session_id)}
    if status:
        payload["status"] = status
    if data:
        payload["data"] = data
    e = {"event_name": f"message.{role}", "seq": seq, "message_id": mid, "role": role,
         "occurred_at_ms": 1794117896000 + seq if at is None else at,
         "display_text_updated_at_ms": 1794117899999, "reply_to_message_id": reply_to,
         "resources": [], "payload": payload}
    return e


def widget(seq, kind, text="", data=None, fallback=None, wid=None):
    mid = f"widget-msg-{seq}"
    payload = {"kind": kind, "id": wid or f"w{seq}", "role": "assistant", "message_id": mid,
               "display_text": text, "fallback_text": text if fallback is None else fallback,
               "data": data or {}, "state": {"data": {}, "version": 0}}
    return {"event_name": "delta.presentation", "seq": seq, "message_id": mid, "role": "assistant",
            "occurred_at_ms": 1794117896000 + seq, "reply_to_message_id": "", "resources": [],
            "payload": payload}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeGW:
    vm_id = "vm-1"

    def __init__(self):
        self.events = []
        self.fail = None
        self.calls = []
        self.opened = []
        self.approvals = {"pending_approvals": []}

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        self.calls.append((method, body))
        if self.fail:
            raise self.fail
        if method == "chat.history":
            evs = list(self.events)
            if body.get("before_seq"):
                evs = [e for e in evs if e["seq"] < body["before_seq"]]
            return {"chat_events": evs[-body.get("limit", 20):]}
        if method == "chat.unread_count":
            return {"unread_count": 2}
        if method == "identity":
            return {"name": "Muse"}
        if method == "egress.approvals":
            return self.approvals
        if method == "egress.approval.decide":
            return {"ok": True}
        return {}

    def _open(self, method, path_params=None, body=None, query=None):
        self.opened.append((method, body))
        return 3

    def close(self):
        pass


def make(gw=None, clock=None):
    events = []
    gw = gw or FakeGW()
    clock = clock or Clock()
    b = bridge.Backend(lambda name, data: events.append((name, data)), clock=clock,
                       connect=lambda cfg: gw, cfg={"node_id": "n1", "cookies_file": "x"})
    st = {"session_id": None, "title": "main chat"}
    b.load_state = lambda: dict(st)
    b.save_state = lambda s: st.update(s)
    return b, gw, clock, events


def names(events):
    return [n for n, _ in events]


class MessageMappingTest(unittest.TestCase):
    def test_final_reply_with_image(self):
        img = {"path": "sandbox://workspace/cat.png", "mime": "image/png", "byte_len": 123,
               "label": "cat", "variants": {"original": "https://x/media/raw/workspace/cat.png"}}
        m = bridge.to_message(ev(5, text="Here", data={"images": [img]}))
        self.assertEqual(m, {"seq": 5, "id": "assistant-msg-5", "role": "assistant",
                             "text": "Here", "at_ms": 1794117896005, "final": True,
                             "push": False, "reply_to": None,
                             "files": [{"path": "sandbox://workspace/cat.png", "kind": "image",
                                        "mime": "image/png", "label": "cat", "byte_len": 123}],
                             "choices": [], "card": None, "widget": False})

    def test_option_widget_becomes_choices(self):
        e = ev(10, text="Which one?\n\n[hatch_widget:widget-abc]\n\nTell me.")
        e["payload"]["widgets"] = [
            {"kind": "option", "widget_id": "widget-abc", "data": {"options": ["Red", "Blue", 3]},
             "state": {"data": {}, "version": 0}},
            {"kind": "map", "widget_id": "widget-map", "data": {}}]
        m = bridge.to_message(e)
        self.assertEqual(m["text"], "Which one?\n\n\n\nTell me.")
        self.assertEqual(m["choices"], [{"id": "widget-abc", "options": ["Red", "Blue"], "selected": None}])
        e["payload"]["widgets"][0]["state"] = {"data": {"selectedText": "Blue"}, "version": 1}
        self.assertEqual(bridge.to_message(e)["choices"][0]["selected"], "Blue")
        e["payload"]["display_text"] = e["payload"]["content"] = "Pick one\n\n[[hatch_widget:widget-abc]]"
        self.assertEqual(bridge.to_message(e)["text"], "Pick one")

    def test_user_attachment_becomes_a_file(self):
        e = ev(11, role="user", status=None,
               text="[image:image/jpeg workspace/uploads/u1/shot.jpg] what is this?")
        e["payload"]["metadata"] = {"attachments": [
            {"path": "workspace/uploads/u1/shot.jpg", "mime_type": "image/jpeg",
             "filename": "image_0.jpg", "bytes_len": 2048}]}
        m = bridge.to_message(e)
        self.assertEqual(m["text"], "what is this?")
        self.assertEqual(m["files"], [{"path": "sandbox://workspace/uploads/u1/shot.jpg", "kind": "image",
                                       "mime": "image/jpeg", "label": "image_0.jpg", "byte_len": 2048}])
        e["payload"]["display_text"] = e["payload"]["content"] = "[image:image/jpeg workspace/uploads/u1/shot.jpg]"
        self.assertEqual(bridge.to_message(e)["text"], "")

    def test_draft_push_user_and_fallback_time(self):
        self.assertFalse(bridge.to_message(ev(6, status=None))["final"])
        self.assertTrue(bridge.to_message(ev(7, reply_to="assistant-msg-7"))["push"])
        raw = ev(9, text="product is $10")  # completed, but its links are not filled in yet
        raw["payload"]["display_text_ready"] = False
        self.assertFalse(bridge.to_message(raw)["final"])
        user = bridge.to_message(ev(8, role="user", status=None, at=0))
        self.assertEqual((user["role"], user["final"], user["push"]), ("user", True, False))
        self.assertEqual(user["at_ms"], 1794117899999)

    def test_a_push_points_at_itself_but_is_not_a_quote(self):
        m = bridge.to_message(ev(7, reply_to="assistant-msg-7"))
        self.assertEqual((m["push"], m["reply_to"]), (True, None))

    def test_an_assistant_message_quoting_another_keeps_the_target(self):
        m = bridge.to_message(ev(17, reply_to="assistant-msg-3"))
        self.assertEqual((m["push"], m["reply_to"]), (False, "assistant-msg-3"))

    def test_skips_other_events_and_empty_messages(self):
        self.assertIsNone(bridge.to_message({"event_name": "agent.status", "seq": 1}))
        self.assertIsNone(bridge.to_message(ev(9, text="")))

    def test_presented_image_becomes_a_widget_message(self):
        img = {"path": "sandbox://workspace/imagine_media/sq.webp", "mime": "image/webp",
               "byte_len": 17394, "label": "blue square", "missing": False}
        m = bridge.to_message(widget(12, "image", text="blue square",
                                     data={"fallback_text": f"![blue square]({img['path']})", "images": [img]}))
        self.assertEqual(m, {"seq": 12, "id": "widget-msg-12", "role": "assistant", "text": "",
                             "at_ms": 1794117896012, "final": True, "push": False,
                             "files": [{"path": img["path"], "kind": "image", "mime": "image/webp",
                                        "label": "blue square", "byte_len": 17394}],
                             "choices": [], "card": None, "widget": True})

    def test_presented_file_keeps_its_details(self):
        f = {"path": "sandbox://workspace/seats.pdf", "mime": "application/pdf",
             "byte_len": 667438, "label": "Seat map PDF"}
        m = bridge.to_message(widget(13, "file", text="Seat map PDF",
                                     data={"fallback_text": f"[Seat map PDF]({f['path']})", "file": f}))
        self.assertEqual(m["files"], [{"path": f["path"], "kind": "file", "mime": "application/pdf",
                                       "label": "Seat map PDF", "byte_len": 667438}])

    def test_presented_links_and_tasks_become_cards(self):
        link = bridge.to_message(widget(14, "external_link", text="[Start the survey](https://e.com/s?a=1)",
                                        data={"url": "https://e.com/s?a=1"}))
        self.assertEqual(link["card"], {"id": "w14", "kind": "external_link", "title": "Start the survey",
                                        "subtitle": None, "url": "https://e.com/s?a=1", "status": None})
        conn = bridge.to_message(widget(15, "internal_link_action_card", text="",
                                        fallback="[Connect Google Calendar](https://agent.meta.ai/c/gc)",
                                        data={"title": "Google Calendar", "subtitle": "Connector",
                                              "data": {"url": "https://agent.meta.ai/c/gc"}}))["card"]
        self.assertEqual((conn["title"], conn["subtitle"], conn["url"]),
                         ("Google Calendar", "Connector", "https://agent.meta.ai/c/gc"))
        space = bridge.to_message(widget(16, "space_build_completed", text="\u2068Our trip\u2069 is ready",
                                         fallback="[Our trip](https://agent.meta.ai/space/our-trip)",
                                         data={"summary": "Our trip is ready \u2014 a scrapbook."}))["card"]
        self.assertEqual((space["title"], space["subtitle"], space["url"]),
                         ("Our trip is ready", "a scrapbook.", "https://agent.meta.ai/space/our-trip"))
        task = bridge.to_message(widget(17, "browser_task", text="Book a table",
                                        data={"title": "Browser", "status": "Completed",
                                              "display_state": "completed",
                                              "current_site": {"domain": "example.com"}}))["card"]
        self.assertEqual((task["title"], task["subtitle"], task["status"], task["url"]),
                         ("Book a table", "example.com", "completed", None))
        generic = bridge.to_message(widget(20, "browser_task", text="Task completed",
                                           data={"activity_title_source": "state", "display_state": "completed",
                                                 "current_site": {"domain": "e.com", "page_title": "Your trip"}}))
        self.assertEqual(generic["card"]["title"], "Your trip")
        bare = bridge.to_message(widget(21, "browser_task", text="Stopped",
                                        data={"activity_title_source": "state", "display_state": "stopped"}))
        self.assertEqual((bare["card"]["title"], bare["card"]["status"]), ("Browser task", "stopped"))
        note = bridge.to_message(widget(18, "html", text="Seat recheck\n\nChecks the map on Thursday.",
                                        data={"html": "<p>…</p>"}))["card"]
        self.assertEqual((note["title"], note["subtitle"]), ("Seat recheck", "Checks the map on Thursday."))
        self.assertIsNone(bridge.to_message(widget(19, "voice_options", text="", data={"options": []})))

    def test_repeated_widget_keeps_only_its_latest_version(self):
        rows = bridge.to_messages([ev(1), widget(2, "browser_task", text="Book", wid="bt"),
                                   ev(3), widget(4, "browser_task", text="Book", wid="bt")])
        self.assertEqual([m["seq"] for m in rows], [1, 3, 4])

    def test_sessions_main_first_then_pinned_then_recent(self):
        rows = [bridge.to_session(s) for s in [
            {"session_id": "a", "title": "old", "is_thread": True, "updated_at_ms": 1},
            {"session_id": "b", "title": "new", "is_thread": True, "updated_at_ms": 9},
            {"session_id": "p", "title": "pin", "is_thread": True, "pinned": True, "updated_at_ms": 2},
            {"session_id": "m", "title": "", "is_primary": True, "is_thread": False,
             "updated_at_ms": 0, "unread_count": 4},
        ]]
        out = bridge.sort_sessions(rows)
        self.assertEqual([r["title"] for r in out], ["main chat", "pin", "new", "old"])
        self.assertIsNone(out[0]["session_id"])
        self.assertEqual(out[0]["unread"], 4)


class FramingTest(unittest.TestCase):
    def run_lines(self, backend, lines):
        buf = io.StringIO()
        w = bridge.Writer(buf)
        for line in lines:
            bridge.handle(backend, w, line)
        return [json.loads(x) for x in buf.getvalue().splitlines()]

    def test_responses_match_ids_one_per_line(self):
        b, *_ = make()
        out = self.run_lines(b, ['{"id": 7, "method": "ping", "params": {}}',
                                 '{"id": "x", "method": "ping"}'])
        self.assertEqual(out, [{"id": 7, "result": {"pong": True}},
                               {"id": "x", "result": {"pong": True}}])

    def test_bad_requests(self):
        b, *_ = make()
        out = self.run_lines(b, ["not json", '{"id": 1, "method": "nope"}',
                                 '{"id": 2, "method": "ping", "params": [1]}',
                                 '{"id": 3, "method": "send", "params": {"text": "hi"}}',
                                 '{"id": 4, "method": "session_op", "params": {"op": "zap"}}'])
        self.assertEqual([o["id"] for o in out], [None, 1, 2, 3, 4])
        self.assertTrue(all(o["error"]["kind"] == "bad_request" for o in out))

    def test_shutdown_stops(self):
        b, *_ = make()
        w = bridge.Writer(io.StringIO())
        self.assertFalse(bridge.handle(b, w, '{"id": 1, "method": "shutdown"}'))
        self.assertTrue(bridge.handle(b, w, '{"id": 2, "method": "ping"}'))

    def test_send_events_follow_its_response(self):
        b, gw, *_ = make()
        gw.events = [ev(1)]
        out = self.run_lines(b, ['{"id": 1, "method": "open", "params": {"session_id": null}}',
                                 '{"id": 2, "method": "send", "params": {"text": "hello"}}'])
        self.assertEqual(out[-2], {"id": 2, "result": {"sent": True, "baseline": 1}})
        self.assertEqual(out[-1]["event"], "thinking")
        self.assertEqual(gw.opened[0][0], "chat.stream")
        self.assertEqual(gw.opened[0][1]["items"], [{"type": "text", "text": "hello"}])
        self.assertNotIn("session_id", gw.opened[0][1])
        self.assertNotIn("in_reply_to", gw.opened[0][1])

    def test_send_quotes_a_message_natively(self):
        b, gw, *_ = make()
        gw.events = [ev(1)]
        self.run_lines(b, ['{"id": 1, "method": "open", "params": {"session_id": null}}',
                           '{"id": 2, "method": "send", "params": {"text": "hi", '
                           '"in_reply_to": "assistant-msg-1"}}'])
        self.assertEqual(gw.opened[0][1]["in_reply_to"], "assistant-msg-1")

    def test_reply_target_survives_the_history_mapping(self):
        e = ev(7, role="user", text="hi")
        e["reply_to_message_id"] = "assistant-msg-3"
        self.assertEqual(bridge.to_message(e)["reply_to"], "assistant-msg-3")


class ErrorKindTest(unittest.TestCase):
    def test_problem_detail_uses_server_reason(self):
        problem = {"type": "emailMailboxNotFound", "title": "Email Mailbox Not Found",
                   "detail": "The requested Muse VM does not have a mailbox.", "status": 404}
        message = json.dumps(problem)
        payload = json.dumps({"ok": False, "error": {"code": "email_upstream_rejected", "message": message}})
        self.assertEqual(bridge.server_reason(GatewayError(404, payload)),
                         ("emailMailboxNotFound", problem["detail"]))
        self.assertEqual(bridge.server_reason(GatewayError(502, payload)), ("email_upstream_rejected", message))

    def call(self, b, method, params=None):
        try:
            return {"result": b.dispatch(method, params or {})}
        except Exception as e:
            return {"error": b.error_of(e)}

    def test_auth_emits_auth_needed(self):
        b, gw, _, events = make()
        gw.fail = AuthError("expired")
        err = self.call(b, "sessions")["error"]
        self.assertEqual(err["kind"], "auth")
        self.assertEqual(events[-1], ("connection", {"state": "auth_needed", "detail": "expired"}))

    def test_auth_on_connect(self):
        def boom(cfg):
            raise AuthError("no cookies")
        b, *_ = make()
        b.connect_fn = boom
        self.assertEqual(self.call(b, "connect")["error"]["kind"], "auth")

    def test_not_found_gateway_timeout(self):
        b, gw, *_ = make()
        gw.fail = GatewayError(404, NOT_FOUND)
        err = self.call(b, "open", {"session_id": "gone"})["error"]
        self.assertEqual((err["kind"], err["status"]), ("not_found", 404))
        gw.fail = GatewayError(500, "boom")
        self.assertEqual(self.call(b, "feed")["error"]["kind"], "gateway")
        gw.fail = TimeoutError("slow")
        self.assertEqual(self.call(b, "goals")["error"]["kind"], "timeout")

    def test_gateway_error_uses_server_reason(self):
        b, gw, *_ = make()
        gw.fail = GatewayError(403, '{"ok":false,"error":{"code":"email_not_enabled",'
                                    '"message":"Muse mail is not enabled for this account"}}')
        err = self.call(b, "email")["error"]
        self.assertEqual(err, {"kind": "gateway", "status": 403, "code": "email_not_enabled",
                               "message": "Muse mail is not enabled for this account"})
        gw.fail = GatewayError(500, "boom")
        err = self.call(b, "feed")["error"]
        self.assertNotIn("code", err)
        self.assertIn("boom", err["message"])

    def test_internal_reconnects_once(self):
        b, gw, *_ = make()
        connects = []
        b.connect_fn = lambda cfg: connects.append(1) or gw
        gw.fail = OSError("connection reset")
        err = self.call(b, "ideas")["error"]
        self.assertEqual(err["kind"], "internal")
        self.assertEqual(len(connects), 2)

    def test_deleted_open_chat_resets_saved_chat(self):
        b, gw, *_ = make()
        b.save_state({"session_id": "gone", "title": "Old"})
        gw.fail = GatewayError(404, NOT_FOUND)
        self.call(b, "open", {"session_id": "gone"})
        self.assertIsNone(b.load_state()["session_id"])


class PollingTest(unittest.TestCase):
    def setUp(self):
        self.b, self.gw, self.clock, self.events = make()
        self.gw.events = [ev(1, role="user"), ev(2)]
        res = self.b.dispatch("connect", {})
        self.assertEqual(res["chat"], {"session_id": None, "title": "main chat"})
        res = self.b.dispatch("open", {"session_id": None})
        self.assertEqual([m["seq"] for m in res["messages"]], [1, 2])
        self.events.clear()

    def advance(self, seconds):
        self.clock.t += seconds
        self.b.tick()

    def messages(self):
        return [d["message"]["seq"] for n, d in self.events if n == "message"]

    def test_each_seq_once_and_not_already_opened(self):
        self.advance(8)
        self.assertEqual(self.messages(), [])
        self.gw.events += [ev(3, reply_to="assistant-msg-3", text="push")]
        self.advance(8)
        self.advance(8)
        self.assertEqual(self.messages(), [3])
        self.assertTrue(self.events[-1][1]["message"]["push"])

    def test_commentary_is_shown_but_is_not_the_reply(self):
        self.b.dispatch("send", {"text": "hi"})
        early = ev(3, text="Let me look")
        early["payload"]["metadata"] = {"message_kind": "commentary"}
        self.gw.events.append(early)
        self.advance(1)
        self.assertTrue(self.events[-1][1]["message"]["commentary"])
        self.advance(bridge.QUIET + 1)
        self.assertTrue(self.b.tracker.sending)
        self.gw.events.append(ev(4))
        self.advance(1)
        self.assertEqual(self.messages(), [3, 4])
        self.assertTrue(self.b.tracker.got_reply)

    def test_main_chat_keeps_its_name(self):
        res = self.b.dispatch("open", {"session_id": None, "title": "About the weather"})
        self.assertEqual(res["chat"], {"session_id": None, "title": "main chat"})
        self.assertEqual(self.b.load_state()["title"], "main chat")

    def test_idle_poll_is_slow(self):
        polls = lambda: sum(1 for m, _ in self.gw.calls if m == "chat.history")
        before = polls()
        self.advance(4)
        self.assertEqual(polls(), before)
        self.advance(4)
        self.assertEqual(polls(), before + 1)

    def test_draft_then_final(self):
        self.gw.events.append(ev(3, status=None, text="Hel"))
        self.advance(8)
        self.advance(8)
        self.gw.events[-1] = ev(3, status=None, text="Hello wor")
        self.advance(8)
        self.gw.events[-1] = ev(3, text="Hello world")
        self.advance(8)
        self.assertEqual([n for n in names(self.events) if n != "unread"],
                         ["draft", "draft", "message"])
        final = [d for n, d in self.events if n == "message"][0]
        self.assertEqual(final["message"]["text"], "Hello world")

    def test_widget_after_reply_is_a_message_not_a_reply(self):
        self.b.dispatch("send", {"text": "draw it"})
        self.gw.events += [ev(3, role="user", text="draw it"), ev(4, text="Here it is")]
        self.advance(1)
        self.gw.events.append(widget(5, "image", data={"images": [{"path": "sandbox://workspace/a.png"}]}))
        self.advance(1)
        msgs = [d["message"] for n, d in self.events if n == "message"]
        self.assertEqual([(m["seq"], m["widget"]) for m in msgs], [(3, False), (4, False), (5, True)])
        self.assertEqual(self.b.dispatch("files", {})["files"][0]["path"], "sandbox://workspace/a.png")

    def test_draft_seen_at_open_is_reported_when_done(self):
        self.gw.events = [ev(1), ev(2, status=None, text="half")]
        self.b.dispatch("open", {"session_id": None})
        self.events.clear()
        self.advance(8)
        self.assertEqual(self.events, [])
        self.gw.events[-1] = ev(2, text="half and whole")
        self.advance(8)
        self.assertEqual(self.messages(), [2])

    def test_send_polls_every_second_until_idle(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, role="user", status=None, text="hi"))
        self.advance(1)
        self.assertEqual(self.messages(), [3])
        self.gw.events.append(ev(4, status=None, text="Wri"))
        self.advance(1)
        self.gw.events[-1] = ev(4, text="Written")
        self.advance(1)
        self.assertEqual(self.messages(), [3, 4])
        self.advance(9)
        self.assertNotIn("idle", names(self.events))
        self.advance(1.01)
        self.assertEqual(self.events[-1], ("idle", {"session_id": None, "replied": True}))
        polls = sum(1 for m, _ in self.gw.calls if m == "chat.history")
        self.advance(1)
        self.assertEqual(sum(1 for m, _ in self.gw.calls if m == "chat.history"), polls)

    def test_follow_up_extends_quiet(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3))
        self.advance(1)
        self.advance(6)
        self.gw.events.append(ev(4, text="one more thing"))
        self.advance(1)
        self.advance(5)
        self.assertNotIn("idle", names(self.events))
        self.advance(5)
        self.assertIn("idle", names(self.events))

    def test_no_reply_goes_idle_after_wait(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, reply_to="assistant-msg-3"))
        for _ in range(299):
            self.clock.t += 1
            self.b.tick()
        self.assertNotIn("idle", names(self.events))
        self.advance(1)
        self.assertEqual(self.events[-1], ("idle", {"session_id": None, "replied": False}))

    def test_final_assistant_quote_finishes_a_send(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, reply_to="user-msg-1", text="reply with a quote"))
        # The target can appear only inside the payload.
        del self.gw.events[-1]["reply_to_message_id"]
        self.advance(1)
        message = next(d["message"] for n, d in self.events if n == "message")
        self.assertEqual((message["push"], message["reply_to"]), (False, "user-msg-1"))
        self.advance(10.01)
        self.assertEqual(self.events[-1], ("idle", {"session_id": None, "replied": True}))

    def test_unread_every_30s(self):
        for _ in range(8):
            self.advance(4)
        unread = [d for n, d in self.events if n == "unread"]
        self.assertEqual(unread, [{"unread_count": 2}])

    def test_three_failures_go_offline_then_reconnect(self):
        self.gw.fail = GatewayError(502, "bad gateway")
        self.advance(8)
        self.advance(8)
        self.assertNotIn("connection", names(self.events))
        self.advance(8)
        self.assertEqual(self.events[-1][1]["state"], "offline")
        self.gw.fail = None
        self.advance(2)
        states = [d["state"] for n, d in self.events if n == "connection"]
        self.assertEqual(states, ["offline", "connecting", "online"])

    def test_reconnect_backs_off(self):
        self.b.failures = 2
        self.b.failed(OSError("down"))
        self.b.connect_fn = MagicMock(side_effect=OSError("still down"))
        self.advance(2)
        self.assertEqual(self.b.backoff, 4)
        self.advance(3)
        self.assertEqual(self.b.connect_fn.call_count, 1)
        self.advance(1)
        self.assertEqual(self.b.connect_fn.call_count, 2)

    def test_auth_failure_stops_polling(self):
        self.gw.fail = AuthError("expired")
        self.advance(8)
        self.assertEqual(self.events[-1][1]["state"], "auth_needed")
        calls = len(self.gw.calls)
        self.advance(60)
        self.assertEqual(len(self.gw.calls), calls)

    def test_deleted_chat_stops_tracking(self):
        self.gw.events = []
        self.b.dispatch("open", {"session_id": "s1", "title": "Side"})
        self.gw.fail = GatewayError(404, NOT_FOUND)
        self.advance(8)
        self.assertFalse(self.b.tracker.active)
        self.assertEqual(self.events[-1][0], "log")

    def test_history_page_and_files(self):
        self.gw.events = [ev(i) for i in range(1, 6)]
        self.gw.events[1]["payload"]["data"] = {"videos": [{"path": "sandbox://workspace/a.mp4"}]}
        page = self.b.dispatch("history", {"limit": 2, "before_seq": 4})
        self.assertEqual([m["seq"] for m in page["messages"]], [2, 3])
        self.gw.events[3]["payload"]["metadata"] = {"attachments": [
            {"path": "workspace/up/me.png", "mime_type": "image/png", "filename": "me.png", "bytes_len": 9}]}
        files = self.b.dispatch("files", {})["files"]
        # Newest first.
        self.assertEqual(files, [{"seq": 4, "message_id": "assistant-msg-4",
                                  "path": "sandbox://workspace/up/me.png", "kind": "image",
                                  "mime": "image/png", "label": "me.png", "byte_len": 9},
                                 {"seq": 2, "message_id": "assistant-msg-2",
                                  "path": "sandbox://workspace/a.mp4", "kind": "video",
                                  "mime": None, "label": None, "byte_len": None}])
        self.advance(8)
        # 3 came back in the page above, so only 4 and 5 are new.
        self.assertEqual(self.messages(), [4, 5])

    def test_a_download_that_loses_the_connection_reconnects(self):
        self.gw.download_file = MagicMock(side_effect=CurlError("recv failed", 56))
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.b, "renew_gw") as renew:
            row = self.b.dispatch("download", {"path": "sandbox://workspace/r.txt", "dir": tmp})["rows"][0]
            self.assertEqual(row["error"], "recv error (curl error 56)")
            renew.assert_called_once_with()
            self.gw.download_file = MagicMock(side_effect=GatewayError(404, "gone"))
            self.b.dispatch("download", {"path": "sandbox://workspace/r.txt", "dir": tmp})
            renew.assert_called_once_with()

    def test_download_keeps_a_saved_file_of_another_size(self):
        self.gw.download_file = lambda r: b"new version"
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "r.txt"), "wb") as fh:
                fh.write(b"old")
            row = self.b.dispatch("download", {"path": "sandbox://workspace/r.txt", "byte_len": 11,
                                               "dir": tmp})["rows"][0]
            self.assertEqual(os.path.basename(row["file"]), "r (2).txt")
            self.assertEqual(sorted(os.listdir(tmp)), ["r (2).txt", "r.txt"])


class UnrenderedReplyTest(unittest.TestCase):
    def test_a_reply_is_a_draft_until_its_links_are_filled_in(self):
        for primed in (False, True):  # it also may be what the app finds on opening the chat
            got = []
            t = bridge.Tracker(lambda event, data: got.append((event, data["message"]["text"])))
            raw, done = ev(3, text="product is $10"), ev(3, text="[Chair](https://x.test) is $10")
            raw["payload"]["display_text_ready"], done["payload"]["display_text_ready"] = False, True
            t.open("s", [ev(1), raw] if primed else [ev(1)])
            if not primed:
                t.start_send(1, 0)
                t.update([raw], 1)
                self.assertFalse(t.got_reply)
            t.update([done], 2)
            t.update([done], 3)
            self.assertEqual([x for x in got if x[0] == "message"], [("message", "[Chair](https://x.test) is $10")])


class LoginTest(unittest.TestCase):
    def test_captures_output_and_failure(self):
        b, *_ = make()

        def fail():
            print("cookie export failed.", file=sys.stderr)
            sys.exit(1)
        b.run_login = fail
        res = b.dispatch("login", {})
        self.assertEqual(res, {"ok": False, "log": "cookie export failed.\n"})

    def test_success_reconnects(self):
        b, *_ = make()
        b.run_login = lambda: print("saved 3 muse.ai cookies")
        connects = []
        gw = FakeGW()
        b.connect_fn = lambda cfg: connects.append(1) or gw
        res = b.dispatch("login", {})
        self.assertTrue(res["ok"])
        self.assertIn("saved 3", res["log"])
        self.assertEqual(len(connects), 1)


class StdoutIsolationTest(unittest.TestCase):
    def test_stray_print_goes_to_stderr(self):
        code = ("import os, sys\n"
                "from muse_cli import bridge\n"
                "w = bridge.Writer(bridge.isolate_stdout())\n"
                "print('stray print')\n"
                "os.write(1, b'raw fd write\\n')\n"
                "w.event('ready', {})\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout, '{"event":"ready","data":{}}\n')
        self.assertIn("stray print", r.stderr)
        self.assertIn("raw fd write", r.stderr)


class DemoBridgeTest(unittest.TestCase):
    """The demo bridge end to end, as the app runs it."""

    def setUp(self):
        env = dict(os.environ, MUSE_CLI_DEMO_SPEED="20")
        env.pop("MUSE_CLI_DEMO", None)
        self.p = subprocess.Popen([sys.executable, "-m", "muse_cli.bridge", "--demo"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=env)
        self.next_id = 0
        self.seen = []

    def tearDown(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()

    def read(self):
        line = self.p.stdout.readline()
        self.assertTrue(line, "bridge closed its stdout")
        msg = json.loads(line)
        self.seen.append(msg)
        return msg

    def call(self, method, **params):
        self.next_id += 1
        self.p.stdin.write(json.dumps({"id": self.next_id, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            msg = self.read()
            if msg.get("id") == self.next_id:
                self.assertNotIn("error", msg)
                return msg["result"]

    def test_full_session(self):
        start = time.time()
        self.assertEqual(self.read(), {"event": "ready",
                                       "data": {"version": bridge.__version__, "demo": True}})
        self.assertEqual(self.call("connect")["vm_id"], "demo-vm")
        sessions = self.call("sessions")["sessions"]
        self.assertEqual(len(sessions), 6)
        self.assertIsNone(sessions[0]["session_id"])
        self.assertTrue(sessions[1]["pinned"])
        self.assertTrue(any(s["unread"] for s in sessions))
        opened = self.call("open", session_id=None, title="main chat")
        msgs = opened["messages"]
        self.assertGreaterEqual(len(msgs), 10)
        self.assertTrue(any(m["files"] for m in msgs))
        self.assertTrue(any("```" in m["text"] for m in msgs))
        self.assertTrue(any(m["push"] for m in msgs))
        self.assertTrue(self.call("send", text="can you plan my week?")["sent"])
        kinds = []
        while "idle" not in kinds:
            msg = self.read()
            if "event" in msg:
                kinds.append(msg["event"])
            self.assertLess(time.time() - start, 10)
        self.assertEqual(kinds[0], "thinking")
        self.assertGreaterEqual(kinds.count("draft"), 3)
        finals = [m["data"]["message"] for m in self.seen if m.get("event") == "message"]
        self.assertEqual([m["role"] for m in finals], ["user", "assistant"])
        self.assertIn("Your week", finals[1]["text"])
        self.assertLess(kinds.index("draft"), kinds.index("message", 2))
        self.assertEqual(len({m["seq"] for m in finals}), 2)

        chat = self.call("new_chat", title="Garden ideas")["chat"]
        titles = [s["title"] for s in self.call("sessions")["sessions"]]
        self.assertIn("Garden ideas", titles)
        self.call("session_op", op="pin", session_id=chat["session_id"])
        self.call("session_op", op="delete", session_id="demo-books")
        self.assertEqual(len(self.call("sessions")["sessions"]), 6)
        self.assertEqual(len(self.call("feed")["units"]), 8)
        units = self.call("feed")["units"]
        self.assertTrue(all(u["summary"] and u["emoji"] and u["why"] for u in units))
        self.assertEqual(units[1]["source"], "Google Calendar")
        self.call("feed_react", unit="demo-unit-3", reaction="like")
        self.assertEqual(self.call("feed")["units"][2]["reaction"], "like")
        self.assertEqual(len(self.call("goals")["goals"]), 4)
        ideas = self.call("ideas")["ideas"]
        self.assertEqual((len(ideas), len({i["section"] for i in ideas})), (6, 2))
        tasks = self.call("tasks")["tasks"]
        self.assertEqual(len(tasks), 4)
        self.assertEqual(tasks[0]["schedule"], "daily@07:30:00")
        self.assertTrue(tasks[0]["pausable"])
        self.assertEqual(self.call("task_pause", id="demo-task-1")["enabled"], False)
        self.assertFalse([t for t in self.call("tasks")["tasks"] if t["id"] == "demo-task-1"][0]["enabled"])
        self.assertEqual(self.call("task_resume", id="demo-task-1")["enabled"], True)
        self.assertTrue([t for t in self.call("tasks")["tasks"] if t["id"] == "demo-task-1"][0]["enabled"])
        self.assertTrue(self.call("task_runs")["runs"])
        mail = self.call("email")
        self.assertEqual(len(mail["threads"]), 3)
        self.assertTrue(self.call("email_thread", id=mail["threads"][0]["id"])["messages"])
        self.call("open", session_id=None)
        files = self.call("files")["files"]
        self.assertTrue(files)
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.call("download", path=files[0]["path"], dir=tmp)["rows"]
            with open(rows[0]["file"], "rb") as fh:
                self.assertTrue(fh.read().startswith(b"\x89PNG"))
        self.assertTrue(self.call("login")["ok"])
        self.assertEqual(self.call("shutdown"), {})
        self.assertEqual(self.p.wait(timeout=5), 0)

    def test_exits_on_stdin_eof(self):
        self.read()
        self.p.stdin.close()
        self.assertEqual(self.p.wait(timeout=5), 0)


class DemoWorldTest(unittest.TestCase):
    def test_demo_dictation_stays_offline(self):
        events = []
        b = demo.DemoBackend(lambda name, data: events.append((name, data)))
        params = {"recording_id": "demo"}
        self.assertEqual(b.m_dictation_start(params), {"starting": True})
        self.assertEqual(b.m_dictation_stop(params), {"stopping": True})
        self.assertEqual(b.after, [
            ("dictation", {"recording_id": "demo", "state": "recording"}),
            ("dictation", {"recording_id": "demo", "state": "done", "text": "This is a demo transcript."}),
        ])

    def test_reply_streams_then_completes(self):
        clock = Clock(0)
        w = demo.World(clock, speed=1)
        w.send(demo.MAIN, "any code tips?")
        clock.t = 1.0
        last = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(last["event_name"], "message.user")
        clock.t = 1.5
        draft = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertNotIn("status", draft["payload"])
        clock.t = 60
        done = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(done["payload"]["status"], "completed")
        self.assertIn("```python", done["payload"]["display_text"])

    def test_send_can_quote_a_message(self):
        clock = Clock(0)
        w = demo.World(clock, speed=1)
        w.send(demo.MAIN, "which one?", reply_to="assistant-msg-3")
        last = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(last["reply_to_message_id"], "assistant-msg-3")

    def test_keyword_replies(self):
        self.assertIn("getaway", demo.pick_reply("Book a trip to Lisbon"))
        self.assertEqual(demo.pick_reply("zzz"), demo.DEFAULT_REPLY)


class DictationTest(unittest.TestCase):
    def run_without_microphone(self, session):
        proc = MagicMock(stdout=io.BytesIO())
        proc.poll.return_value = 0
        session.recorder = lambda: dictation.ProcessRecorder(proc)
        session.prepare = None
        session.run()

    def test_voyager_token_uses_the_cookie_session(self):
        r = MagicMock(status_code=200)
        r.json.return_value = {"token": "voyager-token"}
        with patch("muse_cli.gateway.rq.post", return_value=r) as post:
            token = gateway.fetch_voyager_token("hatch_sess=example")
        self.assertEqual(token, "voyager-token")
        self.assertEqual(post.call_args.args[0], "https://muse.ai/api/hatch/voice/voyager-token")
        self.assertEqual(post.call_args.kwargs["headers"]["Cookie"], "hatch_sess=example")
        self.assertEqual(post.call_args.kwargs["data"], b"")

    def test_close_reaps_recorder_that_exits_while_being_signalled(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.terminate.side_effect = ProcessLookupError
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.proc = dictation.ProcessRecorder(proc)
        session.close()
        proc.wait.assert_called_once_with(timeout=1)
        self.assertIsNone(session.proc)

    def test_stop_before_the_recorder_starts_still_stops_it(self):
        proc = MagicMock(stdout=io.BytesIO())
        proc.poll.return_value = None
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.recorder = lambda: dictation.ProcessRecorder(proc)
        session.connect = MagicMock()
        session.transcribe = MagicMock(return_value="")
        session.stop()
        session.run()
        proc.terminate.assert_called_once()

    def test_pcm_is_split_into_eighty_millisecond_frames(self):
        buf = b"a" * dictation.FRAME_BYTES * 2 + b"b" * 10
        frames, rest = dictation.frame_chunks(buf)
        self.assertEqual([len(f) for f in frames], [dictation.FRAME_BYTES] * 2)
        self.assertEqual(rest, b"b" * 10)
        frames, rest = dictation.frame_chunks(buf, final=True)
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[-1][:10], b"b" * 10)
        self.assertEqual(frames[-1][10:], b"\x00" * (dictation.FRAME_BYTES - 10))
        self.assertEqual(rest, b"")

    def test_stop_drains_pcm_through_eof_before_ending_stream(self):
        clock = Clock()
        first = b"a" * dictation.FRAME_BYTES
        second = b"b" * dictation.FRAME_BYTES
        tail = b"c" * 10

        def recorder_queue():
            yield first
            clock.t += 0.6
            yield queue.Empty
            yield second
            yield tail
            yield None

        chunks = MagicMock()
        chunks.get.side_effect = recorder_queue()
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "hello", "final": true}}', 0)

        def send(payload, **kwargs):
            if isinstance(payload, str):
                self.assertEqual(chunks.get.call_count, 5)

        ws.send.side_effect = send
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        with patch.object(dictation.time, "monotonic", clock):
            self.assertEqual(session.transcribe(chunks, 0.0), "hello")
        self.assertEqual([call.args[0] for call in ws.send.call_args_list], [
            first, second, tail.ljust(dictation.FRAME_BYTES, b"\x00"), json.dumps({"endStream": {}}),
        ])

    def test_silence_with_no_transcript_points_at_the_microphone(self):
        chunks = MagicMock()
        chunks.get.side_effect = [bytes(dictation.FRAME_BYTES), None]
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "", "final": true}}', 0)
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        with self.assertRaisesRegex(dictation.DictationError, "only silence"):
            session.transcribe(chunks, 0.0)

    def test_quiet_speech_with_no_transcript_is_not_an_error(self):
        chunks = MagicMock()
        chunks.get.side_effect = [b"\x01" * dictation.FRAME_BYTES, None]
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "", "final": true}}', 0)
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        self.assertEqual(session.transcribe(chunks, 0.0), "")

    def test_prepare_runs_before_the_recorder_and_reports_its_failure(self):
        emit = MagicMock()
        recorder = MagicMock()
        prepare = MagicMock(side_effect=dictation.DictationError("Could not install voice support: offline."))
        d = dictation.Dictation("recording", emit, MagicMock(), recorder=recorder, prepare=prepare)
        d.run()
        prepare.assert_called_once_with(d.cancelled, d.say)
        recorder.assert_not_called()
        emit.assert_called_once_with("dictation", {"recording_id": "recording", "state": "error",
                                                  "kind": "dictation",
                                                  "message": "Could not install voice support: offline."})

    def test_the_sound_card_is_used_without_the_alsa_tools(self):
        b, _, _, _ = make()
        with patch.object(media, "_alsa_tools", return_value=False), \
                patch.object(dictation.Dictation, "start"):
            b.m_dictation_start({"recording_id": "card"})
        self.assertIs(b.dictation.recorder, dictation.card_recorder)
        self.assertEqual(b.dictation.prepare, b._dictation_stack)
        b.dictation = None
        with patch.object(media, "_alsa_tools", return_value=True), \
                patch.object(dictation.Dictation, "start"):
            b.m_dictation_start({"recording_id": "alsa"})
        self.assertIs(b.dictation.recorder, dictation.process_recorder)
        self.assertIsNone(b.dictation.prepare)

    def test_dictation_installs_the_voice_extra_like_a_call(self):
        b, _, _, _ = make()
        said = []
        with patch.object(media, "load", side_effect=[media.MediaUnavailable("missing"), None]), \
                patch.object(extras, "install_voice") as install, \
                patch("muse_cli.bridge._reload_media"):
            b._dictation_stack(threading.Event(), lambda state: said.append(state))
        install.assert_called_once()
        self.assertEqual(said, ["installing"])
        with patch.object(media, "load", side_effect=media.MediaUnavailable("missing")), \
                patch.object(extras, "install_voice", side_effect=extras.InstallError("no pip")):
            with self.assertRaisesRegex(dictation.DictationError, "no pip"):
                b._dictation_stack(threading.Event(), lambda state: None)

    @unittest.skipIf(importlib.util.find_spec("av") is None, "the voice extra is not installed")
    def test_card_recorder_resamples_to_16_khz_and_drains_after_close(self):
        import av

        class FakeInput:
            stopped = False

            def __init__(self, sd):
                self.blocks = [b"\x10\x00" * 3840] * 3

            def read(self, size, timeout):
                return self.blocks.pop(0) if self.blocks else b""

            def close(self):
                pass

        with patch.object(dictation.devices, "Input", FakeInput):
            rec = dictation.CardRecorder(MagicMock(), av)
        rec.close()
        out = b"".join(iter(lambda: rec.read(dictation.FRAME_BYTES), b""))
        self.assertEqual(len(out), 3840 * 3 // 3 * 2)

    def test_handshake_names_the_audio_encoding_and_stream_end(self):
        hello = json.loads(dictation.hello("token"))
        self.assertEqual(hello["audioEncoding"], "PCM_16KHZ")
        self.assertEqual(hello["model"], "prod")
        self.assertEqual(hello["authorization"], {"accessToken": "token"})

        class WS:
            def __init__(self):
                self.sent = []

            def send(self, payload, flags=None, timeout=None):
                self.sent.append(payload)

        ws = WS()
        d = dictation.Dictation("recording", lambda *a: None, lambda: "token")
        d.ws = ws
        d.end_stream()
        self.assertEqual(json.loads(ws.sent[-1]), {"endStream": {}})

    def test_auth_errors_keep_their_kind(self):
        emit = MagicMock()
        d = dictation.Dictation("recording", emit, MagicMock(side_effect=AuthError("expired")))
        self.run_without_microphone(d)
        emit.assert_called_once_with("dictation", {"recording_id": "recording", "state": "error",
                                                  "kind": "auth", "message": "expired"})

    def test_handshake_surfaces_a_server_error_even_with_a_session_id(self):
        class WS:
            def send(self, payload, flags=None, timeout=None):
                pass

            def recv(self, timeout=None):
                return (b'{"error": {"message": "You must specify the \'audioEncoding\' attribute"}, '
                        b'"sessionId": "voyager/duplex/1"}'), 0

            def close(self):
                pass

        emit = MagicMock()
        d = dictation.Dictation("recording", emit, lambda: "token", ws_factory=WS)
        self.run_without_microphone(d)
        emit.assert_called_once_with("dictation", {
            "recording_id": "recording", "state": "error", "kind": "dictation",
            "message": "The dictation service refused the session: You must specify the 'audioEncoding' attribute",
        })

    def test_server_transcript_shape(self):
        self.assertIsNone(dictation.transcript_of({"audioProgress": {"audioProcessedMs": 80}}))
        self.assertEqual(dictation.transcript_of(
            {"transcript": {"transcript": " hello ", "final": False}}), ("hello", False))
        self.assertEqual(dictation.transcript_of(
            {"transcript": {"transcript": "hello", "final": True}}), ("hello", True))

    def test_backend_start_and_stop_relay_to_one_session(self):
        b, _, _, events = make()
        session = MagicMock()
        session.running = True
        session.recording_id = "recording"
        params = {"recording_id": "recording"}
        with patch("muse_cli.bridge.Dictation", return_value=session) as cls:
            self.assertEqual(b.m_dictation_start(params), {"starting": True})
            cls.assert_called_once()
            session.start.assert_called_once()
            self.assertEqual(b.m_dictation_stop(params), {"stopping": True})
            session.stop.assert_called_once()
            with self.assertRaises(bridge.BadRequest):
                b.m_dictation_start(params)
        self.assertEqual(events, [])

    def test_missing_login_is_an_auth_error(self):
        b, _, _, events = make()
        with patch("muse_cli.bridge.load_cookies", side_effect=FileNotFoundError("gone")), \
                patch.object(dictation.Dictation, "start", autospec=True, side_effect=self.run_without_microphone):
            b.m_dictation_start({"recording_id": "recording"})
        self.assertEqual(events[0][1]["kind"], "auth")

    def test_voyager_outage_keeps_the_chat_gateway_online(self):
        b, gw, _, events = make()
        b.gw()
        events.clear()
        response = MagicMock(status_code=503, text="private upstream body")
        with patch("muse_cli.bridge.load_cookies", return_value="a=b"), \
                patch("muse_cli.gateway.rq.post", return_value=response), \
                patch.object(dictation.Dictation, "start", autospec=True, side_effect=self.run_without_microphone):
            b.m_dictation_start({"recording_id": "recording"})
        self.assertIs(b._gw, gw)
        self.assertEqual(events, [("dictation", {"recording_id": "recording", "state": "error",
                                                "kind": "dictation", "message": "The dictation service was interrupted. Try again."})])

class FakeCall:
    def __init__(self):
        self.closed = False

    def wait(self, stop):
        # Only the stop event ends the call: a broken hang-up must time out.
        return "hung up" if stop.wait(2) else "ended"

    def close(self):
        self.closed = True


class VoiceCallTest(unittest.TestCase):
    def start(self, b):
        return b.dispatch("voice_call_start", {"attempt_id": "a1"})

    def setUp(self):
        # No test may reach PyPI for the voice extra.
        install = patch("muse_cli.extras.install_voice",
                        side_effect=extras.InstallError(f"Could not install. {extras.MANUAL}"))
        self.install = install.start()
        self.addCleanup(install.stop)

    def test_a_missing_webrtc_stack_names_the_extra(self):
        b, gw, clock, events = make()
        with patch("muse_cli.media.load", side_effect=media.MediaUnavailable("pip install 'muse-cli[voice]'")):
            with self.assertRaises(bridge.VoiceCallError) as e:
                b.voice_connect(None)
        self.assertIn("muse-cli[voice]", str(e.exception))
        self.install.assert_called_once()

    def test_a_missing_webrtc_stack_is_installed_before_the_call(self):
        b, gw, clock, events = make()
        session = FakeCall()
        self.install.side_effect = None
        missing = media.MediaUnavailable("pip install 'muse-cli[voice]'")
        with (patch.dict(os.environ), patch("muse_cli.media.load", side_effect=[missing, None]),
              patch.object(bridge, "_reload_media") as reload,
              patch.object(bridge, "cosmos_call", return_value=session)):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.assertIs(b.voice_connect(threading.Event()), session)
        self.install.assert_called_once()
        reload.assert_called_once()

    def test_a_call_reports_connecting_then_active(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.assertIsNone(self.start(b))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(events) < 2:
            time.sleep(0.01)
        self.assertEqual(events, [
            ("voice_call", {"attempt_id": "a1", "state": "connecting"}),
            ("voice_call", {"attempt_id": "a1", "state": "active"}),
        ])

    def test_hanging_up_reports_the_end(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.start(b)
        self.assertTrue(b.voice.stop())
        self.assertEqual(b.dispatch("voice_call_stop", {"attempt_id": "a1"}), {"stopping": True})
        started = time.monotonic()
        deadline = started + 1.5
        while time.monotonic() < deadline and not any(e[1].get("state") == "ended" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "ended", "reason": "hung up"}), events)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_a_second_call_is_refused(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: FakeCall()
        self.start(b)
        with self.assertRaises(bridge.BadRequest):
            self.start(b)

    def test_a_call_can_start_again_after_hanging_up(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: FakeCall()
        self.start(b)
        b.dispatch("voice_call_stop", {"attempt_id": "a1"})
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and b.voice.running:
            time.sleep(0.01)
        self.assertFalse(b.voice.running)

    def test_hanging_up_without_a_call_is_refused(self):
        b, gw, clock, events = make()
        with self.assertRaises(bridge.BadRequest):
            b.dispatch("voice_call_stop", {"attempt_id": "a1"})

    def test_a_call_without_a_sound_card_ends_with_an_error_not_a_crash(self):
        # Windows has no ALSA tools, so it is the sound card or nothing.
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(return_value=gw)
        with (patch.dict(os.environ), patch.object(bridge.media.sys, "platform", "win32"),
              patch.object(bridge.media.devices, "portaudio", return_value=None)):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.start(b)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and b.voice.running:
                time.sleep(0.01)
        self.assertFalse(b.voice.running)
        last = [e[1] for e in events if e[0] == "voice_call"][-1]
        self.assertEqual(last["state"], "error")
        self.assertRegex(last["message"], "voice extra")

    def test_a_call_uses_the_local_audio_path(self):
        b, gw, clock, events = make()
        session = MagicMock()
        with patch.dict(os.environ, {"MUSE_CLI_VOICE_COSMOS": "0"}), patch.object(
            bridge.media, "local_call", return_value=session
        ) as local:
            self.assertIs(b.voice_connect(threading.Event()), session)
        self.assertEqual(local.call_args.kwargs.get("stop").__class__, threading.Event)

    def test_cosmos_is_default_and_uses_the_injected_connector(self):
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(return_value=gw)
        stop = threading.Event()
        session = FakeCall()

        def cosmos(gateway, stopping):
            self.assertIs(stopping, stop)
            self.assertIs(gateway.acquire(), gw)
            gateway.release(reusable=True)
            return session

        with patch.dict(os.environ), patch.object(bridge, "cosmos_call", side_effect=cosmos):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.assertIs(b.voice_connect(stop), session)
        b.connect_fn.assert_called_once_with(b.config())
        self.assertIsNone(b._gw)
        b.close()

    def test_a_failed_connect_is_reported_as_a_voice_error(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: (_ for _ in ()).throw(
            bridge.VoiceCallError("Voice calls aren't available yet."))
        self.start(b)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(e[1].get("state") == "error" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "error",
                                      "message": "Voice calls aren't available yet."}), events)

    def test_an_expired_login_is_marked_as_auth(self):
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(side_effect=AuthError("no cookies at x"))
        with self.assertRaises(bridge.VoiceCallError) as e:
            b._connect_voice()
        self.assertEqual(e.exception.kind, "auth")

    def test_an_expired_login_reaches_the_app_as_auth(self):
        b, gw, clock, events = make()
        error = bridge.VoiceCallError("Could not open the call's connection: no cookies")
        error.kind = "auth"
        b.voice_connect = lambda stop: (_ for _ in ()).throw(error)
        self.start(b)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(e[1].get("state") == "error" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "error",
                                      "message": "Could not open the call's connection: no cookies",
                                      "kind": "auth"}), events)

    def test_closing_the_bridge_ends_the_call(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.start(b)
        b.close()
        self.assertIsNone(b.voice)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not session.closed:
            time.sleep(0.01)
        self.assertTrue(session.closed)


class ApprovalTest(unittest.TestCase):
    def test_normalize_pending_newest_and_expiry(self):
        now = 10_000
        d = {"pending_approvals": [
            {"approval_id": "a1", "status": "pending", "requested_at_ms": 1,
             "host": "api.example.com", "method": "POST", "path": "/upload",
             "purpose_summary": "Send the report", "message_revision": 2,
             "decision_options": ["allow_once", "deny"], "request_expires_at_ms": 20_000},
            {"approval_id": "a1", "status": "pending", "requested_at_ms": 2,
             "action_label": "Newer copy", "request_expires_at_ms": 20_000},
            {"approval_id": "a2", "status": "pending", "requested_at_ms": 3,
             "request_expires_at_ms": 9_999},
            {"approval_id": "a3", "status": "approved", "requested_at_ms": 4},
        ]}
        rows = bridge.normalize_approvals(d, now)
        self.assertEqual([r["id"] for r in rows], ["a1"])
        self.assertEqual(rows[0]["action"], "Newer copy")
        self.assertEqual([o["kind"] for o in rows[0]["options"]], ["allow_once", "deny"])
        legacy = bridge.normalize_approvals({"pending": [
            {"approval_id": "b1", "status": "pending", "reason": "Read mail"},
            {"approval_id": "b2", "reason": "No status field"}]}, now)
        self.assertEqual([r["action"] for r in legacy], ["Read mail", "No status field"])

    def test_decide_body(self):
        b, gw, clock, events = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "message_revision": 3}]}
        b.poll_approvals()
        events.clear()
        b.m_approval_decide({"id": "a1", "decision": "allow_once", "revision": 3})
        decide = [c for c in gw.calls if c[0] == "egress.approval.decide"]
        self.assertEqual(decide[0][1], {"approval_id": "a1", "decision": "allow_once",
                                        "notification_channel": "ui",
                                        "expected_message_revision": 3})
        # The controller removes the row; the next poll is the server truth.
        self.assertEqual([e for e in events if e[0] == "approvals"], [])

    def test_poll_failure_keeps_chat_online(self):
        b, gw, clock, events = make()
        gw.fail = GatewayError(501, "sentinel unavailable")
        b.poll_approvals()
        self.assertIsNone(b.reconnect_at)
        self.assertEqual(b.approval_failures, 1)
        self.assertGreater(b.next_approvals, clock.t + b.approval_poll)
        self.assertEqual([e for e in events if e[0] == "approvals"], [])

    def test_transient_failure_backs_off_then_recovers(self):
        b, gw, clock, events = make()
        gw.fail = GatewayError(500, "boom")
        b.poll_approvals()
        self.assertEqual(b.approval_failures, 1)
        self.assertGreater(b.next_approvals - clock.t, b.approval_poll)
        gw.fail = None
        gw.approvals = {"pending_approvals": [
            {"approval_id": "a1", "status": "pending", "host": "h", "requested_at_ms": 1}]}
        b.poll_approvals()
        self.assertEqual(b.approval_failures, 0)
        self.assertEqual(events[-1][0], "approvals")
        self.assertEqual(events[-1][1]["pending"][0]["id"], "a1")

    def test_known_deadlines_expire_in_backoff_and_offline(self):
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect), patch("muse_cli.bridge.time.time", return_value=1000) as wall:
                b, gw, clock, events = make()
                gw.approvals = {"pending_approvals": [
                    {"approval_id": "expiring", "request_expires_at_ms": 1_003_000},
                    {"approval_id": "later", "request_expires_at_ms": 1_020_000},
                    {"approval_id": "no-deadline"},
                ]}
                b.poll_approvals()
                gw.fail = GatewayError(501, "sentinel unavailable")
                b.poll_approvals()
                if disconnect:
                    b.drop_gw()
                    b.reconnect_at = clock.t + 10
                sentinel_calls = gw.calls[:]
                clock.t += 3
                wall.return_value += 3
                b.tick()
                self.assertEqual(events[-1][0], "approvals")
                self.assertEqual([r["id"] for r in events[-1][1]["pending"]], ["later", "no-deadline"])
                self.assertEqual(gw.calls, sentinel_calls)

    def test_expired_decision_is_not_sent_even_before_tick(self):
        with patch("muse_cli.bridge.time.time", return_value=1000) as wall:
            b, gw, _, _ = make()
            gw.approvals = {"pending_approvals": [
                {"approval_id": "expiring", "request_expires_at_ms": 1_001_000},
            ]}
            b.poll_approvals()
            wall.return_value += 1
            with self.assertRaises(GatewayError):
                b.m_approval_decide({"id": "expiring", "decision": "deny"})
            self.assertNotIn("egress.approval.decide", [method for method, _ in gw.calls])

    def test_server_options_are_preserved(self):
        now = 10_000
        rows = bridge.normalize_approvals({"pending": [
            {"approval_id": "c1", "status": "pending", "action_label": "Post a GitHub issue comment",
             "decision_options": ["allow", "deny"]}]}, now)
        self.assertEqual([o["kind"] for o in rows[0]["options"]], ["allow", "deny"])
        self.assertEqual(rows[0]["action"], "Post a GitHub issue comment")
        only_allow = bridge.normalize_approvals({"pending": [
            {"approval_id": "c2", "status": "pending", "decision_options": ["allow"]}]}, now)
        self.assertEqual([o["kind"] for o in only_allow[0]["options"]], ["allow"])
        no_options = bridge.normalize_approvals({"pending": [
            {"approval_id": "c3", "status": "pending"}]}, now)
        self.assertEqual([o["kind"] for o in no_options[0]["options"]], ["allow_once", "deny"])

    def test_explicit_empty_decision_options_stays_empty(self):
        row = bridge.approval_row({"approval_id": "empty", "decision_options": []}, 10_000)
        self.assertEqual(row["options"], [])

    def test_approval_row_prefers_scope_thread_id_over_session_scope_id(self):
        direct = {
            "approval_id": "t1",
            "status": "pending",
            "session_scope_id": "01a2c876-3a89-744f-b928-ce38f1db1668",
            "scope": {
                "session_scope_id": "01a2c876-3a89-744f-b928-ce38f1db1668",
                "thread_id": "036dc510-24a4-4eb6-8f15-b5f58b894b83",
                "runtime_request_trace": {"thread_id": "trace-thread"},
            },
        }
        row = bridge.approval_row(direct, 10_000)
        self.assertEqual(row["session_id"], "036dc510-24a4-4eb6-8f15-b5f58b894b83")

        traced = {
            "approval_id": "t2",
            "status": "pending",
            "scope": {
                "session_scope_id": "scope-only",
                "runtime_request_trace": {"thread_id": "036dc510-24a4-4eb6-8f15-b5f58b894b83"},
            },
        }
        from_trace = bridge.approval_row(traced, 10_000)
        self.assertEqual(from_trace["session_id"], "036dc510-24a4-4eb6-8f15-b5f58b894b83")

        unbound = {
            "approval_id": "t3",
            "status": "pending",
            "session_scope_id": "scope-fallback",
            "scope": {"thread_id": None, "runtime_request_trace": None},
        }
        fallback = bridge.approval_row(unbound, 10_000)
        self.assertEqual(fallback["session_id"], "scope-fallback")

        snapshot = {"pending_approvals": [direct, traced, unbound]}
        loaded = {direct["session_scope_id"], "trace-thread"}
        self.assertEqual(bridge.normalize_approvals(snapshot, 10_000, loaded_threads=loaded), [fallback])
        loaded.add(row["session_id"])
        self.assertEqual(bridge.normalize_approvals(snapshot, 10_000, loaded_threads=loaded),
                         [row, from_trace, fallback])

    def test_display_card_fields(self):
        now = 10_000
        item = {
            "approval_id": "g1", "status": "pending",
            "display": {
                "action_description": "Post a GitHub issue comment",
                "short_explanation": "Muse wants to add an \"eyes\" reaction to issue 1.",
                "permission_question": {"text": "Allow {assistant} to perform this action on your GitHub account?"},
                "request_preview_document": {"blocks": [{"rows": [
                    {"label": "Action", "value": "Post a GitHub issue comment"},
                    {"label": "Account", "value": "example-account"}]}]},
                "display_name": "GitHub",
            },
            "decision_options": [
                {"kind": "allow_once", "label": {"kind": "allow"}, "label_text": "Allow"},
                {"kind": "deny", "label": {"kind": "deny_for_this_task"}, "label_text": "Deny"},
            ],
        }
        row = bridge.normalize_approvals({"pending_approvals": [item]}, now)[0]
        self.assertEqual(row["title"], "Allow Muse to perform this action on your GitHub account?")
        self.assertEqual(row["action"], "Post a GitHub issue comment")
        self.assertEqual(row["summary"], "Muse wants to add an \"eyes\" reaction to issue 1.")
        self.assertEqual(row["details"], [{"label": "Action", "value": "Post a GitHub issue comment"},
                                          {"label": "Account", "value": "example-account"}])
        self.assertEqual([o["kind"] for o in row["options"]], ["allow_once", "deny"])

    def test_scoped_option_keeps_scope(self):
        now = 10_000
        row = bridge.normalize_approvals({"pending": [{
            "approval_id": "n1", "status": "pending",
            "decision_options": [
                {"kind": "allow_once", "label_text": "Allow"},
                {"kind": "allow_always_scoped", "label": {"kind": "allow_always_scoped", "scope": "destination_domain"},
                 "label_text": "Always allow this site"},
                {"kind": "allow_always_scoped", "scope": "account", "label_text": "Always allow this account"},
                {"kind": "allow_always_scoped", "scope": "destination_domain"},
                {"kind": "deny", "label_text": "Deny"}]}]}, now)[0]
        self.assertEqual(row["options"][1], {"kind": "allow_always_scoped",
                                             "label": "Always allow this site",
                                             "scope": "destination_domain"})
        self.assertEqual([o["scope"] for o in row["options"]], [None, "destination_domain", "account", None])

    def test_scoped_decision_includes_scope(self):
        b, gw, clock, events = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "decision_options": [
            {"kind": "allow_always_scoped", "scope": "destination_domain"},
            {"kind": "allow_always_scoped", "scope": "account"},
        ]}]}
        b.poll_approvals()
        b.m_approval_decide({"id": "a1", "decision": "allow_always_scoped",
                             "scope": "account"})
        decide = [c for c in gw.calls if c[0] == "egress.approval.decide"][0][1]
        self.assertEqual(decide["always_scope"], "account")

    def test_queued_decision_cannot_use_old_revision_or_unoffered_scope(self):
        b, gw, _, _ = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "message_revision": 2,
                                    "decision_options": [{"kind": "allow_always_scoped", "scope": "site"}]}]}
        b.poll_approvals()
        for rev, scope in [(1, "site"), (2, "account")]:
            with self.subTest(rev=rev, scope=scope), self.assertRaises(GatewayError):
                b.m_approval_decide({"id": "a1", "decision": "allow_always_scoped",
                                     "revision": rev, "scope": scope})
        self.assertNotIn("egress.approval.decide", [method for method, _ in gw.calls])

    def test_empty_decision_rejected(self):
        b, gw, clock, events = make()
        with self.assertRaises(bridge.BadRequest):
            b.m_approval_decide({"id": "a1", "decision": ""})


class StdinTest(unittest.TestCase):
    def test_a_library_can_look_at_stdin_while_the_bridge_waits_for_requests(self):
        # numpy does this while it loads, and on Windows it used to wait forever.
        code = ("import os, sys, threading\n"
                "from muse_cli import bridge\n"
                "fd = bridge.isolate_stdin()\n"
                "threading.Thread(target=os.read, args=(fd, 1), daemon=True).start()\n"
                "threading.Event().wait(0.3)\n"
                "os.fstat(0)\n"
                "print(os.read(0, 1), flush=True)\n"
                "os._exit(0)\n")
        with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                out = proc.stdout.readline()
            finally:
                proc.kill()
        self.assertEqual(out.strip(), "b''")


if __name__ == "__main__":
    unittest.main()
