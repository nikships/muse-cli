import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from curl_cffi import CurlECode, CurlError

from muse_cli import __version__, acp
from muse_cli.gateway import AuthError, GatewayError


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeWriter:
    def __init__(self):
        self.messages = []
        self.lock = threading.Lock()

    def send(self, obj):
        with self.lock:
            self.messages.append(obj)

    def by_id(self, rpc_id):
        return [m for m in self.messages if m.get("id") == rpc_id]

    def updates(self, session_id=None):
        out = []
        for m in self.messages:
            if m.get("method") != "session/update":
                continue
            p = m.get("params") or {}
            if session_id is None or p.get("sessionId") == session_id:
                out.append(p)
        return out


class FakeGW:
    vm_id = "vm-test"

    def __init__(self):
        self.sessions = []
        self.events = {}
        self.calls = []
        self.opened = []
        self.fail = None
        self.cancel_fail = None
        self.approvals = {"pending_approvals": []}
        self.approval_fail = None
        self.next_id = 1

    def call_json(self, method, path_params=None, body=None, query=None, timeout=None):
        self.calls.append((method, body))
        if method == "chat.cancel" and self.cancel_fail:
            raise self.cancel_fail
        if method == "egress.approvals" and self.approval_fail:
            raise self.approval_fail
        if self.fail:
            raise self.fail
        if method == "egress.approvals":
            return self.approvals
        if method == "egress.approval.decide":
            return {"ok": True}
        if method == "sessions.list":
            return {"sessions": list(self.sessions)}
        if method == "chat.history":
            sid = (body or {}).get("session_id")
            evs = list(self.events.get(sid, []))
            before_seq = (body or {}).get("before_seq")
            if before_seq is not None:
                evs = [e for e in evs if (e.get("seq") or 0) < before_seq]
            limit = (body or {}).get("limit", 40)
            return {"chat_events": evs[-limit:], "has_more": len(evs) > limit}
        if method == "session.start":
            sid = f"side-{self.next_id}"
            self.next_id += 1
            self.events.setdefault(sid, [])
            return {"session_id": sid}
        if method == "session.delete":
            sid = (body or {}).get("session_id")
            self.sessions = [s for s in self.sessions if s.get("session_id") != sid]
            return {"ok": True}
        if method == "chat.cancel":
            return {"ok": True}
        return {}

    def _open(self, method, path_params=None, body=None, query=None):
        self.opened.append((method, body))
        if self.fail:
            raise self.fail
        return 1

    def close(self):
        pass


def make_server(gw=None, clock=None, connect=None, settle=3.0):
    writer = FakeWriter()
    clock = clock or Clock()
    if connect is None:
        gw = gw or FakeGW()
        connect = lambda cfg: gw
    srv = acp.Server(
        writer.send,
        clock=clock,
        connect=connect,
        cfg={"node_id": "test-node", "cookies_file": ""},
        settle=settle,
    )
    return srv, gw, clock, writer


class InitializeAndWireTest(unittest.TestCase):
    def test_initialize_succeeds_without_connecting_even_if_auth_fails(self):
        called = []

        def bad_connect(cfg):
            called.append(cfg)
            raise AuthError("no cookies")

        srv, _, _, writer = make_server(connect=bad_connect)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}},
        }))
        self.assertEqual(called, [])
        self.assertEqual(len(writer.messages), 1)
        resp = writer.messages[0]
        self.assertEqual(resp["jsonrpc"], "2.0")
        self.assertEqual(resp["id"], 1)
        result = resp["result"]
        self.assertEqual(result["protocolVersion"], 1)
        self.assertEqual(result["agentInfo"], {
            "name": "muse",
            "title": "Muse",
            "version": __version__,
        })
        self.assertEqual(result["agentCapabilities"], {
            "loadSession": True,
            "sessionCapabilities": {"list": {}, "delete": {}},
            "promptCapabilities": {
                "image": False,
                "audio": False,
                "embeddedContext": False,
            },
        })

    def test_parse_error_invalid_request_and_unknown_method(self):
        srv, _, _, writer = make_server()
        srv.handle_line("{bad json")
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2}))
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "no/such"}))
        # Unknown notification is ignored silently.
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        self.assertEqual(writer.messages[0]["error"]["code"], -32700)
        self.assertIsNone(writer.messages[0]["id"])
        self.assertEqual(writer.messages[1]["error"]["code"], -32600)
        self.assertEqual(writer.messages[1]["id"], 2)
        self.assertEqual(writer.messages[2]["error"]["code"], -32601)
        self.assertEqual(writer.messages[2]["id"], 3)
        self.assertEqual(len(writer.messages), 3)


class SessionLifecycleTest(unittest.TestCase):
    def test_session_list_orders_main_pinned_recency_and_skips_archived(self):
        gw = FakeGW()
        gw.sessions = [
            {"session_id": "old", "title": "Old", "is_thread": True, "pinned": False,
             "archived": False, "updated_at_ms": 1700000000000},
            {"session_id": "arch", "title": "Archived", "is_thread": True, "pinned": True,
             "archived": True, "updated_at_ms": 1700000500000},
            {"session_id": "main-uuid", "title": "Server topic", "is_primary": True,
             "is_thread": False, "pinned": False, "archived": False, "updated_at_ms": 1700000100000},
            {"session_id": "pin", "title": "Pinned", "is_thread": True, "pinned": True,
             "archived": False, "updated_at_ms": 1700000001000},
            {"session_id": "new", "title": "Newer", "is_thread": True, "pinned": False,
             "archived": False, "updated_at_ms": 1700000200000},
        ]
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "session/list",
            "params": {},
        }))
        sessions = writer.by_id(10)[0]["result"]["sessions"]
        self.assertEqual([s["sessionId"] for s in sessions], ["main", "pin", "new", "old"])
        self.assertEqual(sessions[0]["title"], "main chat")
        for s in sessions:
            self.assertEqual(s["cwd"], os.getcwd())
        self.assertEqual(sessions[1]["updatedAt"], "2023-11-14T22:13:21.000Z")

    def test_session_list_filters_by_cwd_and_persists_without_relabeling(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as tmp:
            cwd_file = str(Path(tmp) / "acp-cwds.json")
            gw = FakeGW()
            writer = FakeWriter()
            srv = acp.Server(
                writer.send,
                clock=Clock(),
                connect=lambda cfg: gw,
                cfg={"node_id": "test-node", "cookies_file": ""},
                cwd_file=cwd_file,
            )
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/new",
                "params": {"cwd": "/repo/src"},
            }))
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/new",
                "params": {"cwd": "/repo/tests"},
            }))
            gw.sessions = [
                {"session_id": "main-uuid", "title": "Main", "is_primary": True,
                 "is_thread": False, "updated_at_ms": 1700000000000},
                {"session_id": "web-1", "title": "Web chat", "is_thread": True,
                 "updated_at_ms": 1700000001000},
                {"session_id": "side-1", "title": "Src chat", "is_thread": True,
                 "updated_at_ms": 1700000002000},
                {"session_id": "side-2", "title": "Tests chat", "is_thread": True,
                 "updated_at_ms": 1700000003000},
            ]

            # Filtered list returns only matching ACP sessions with their stored cwd.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "session/list",
                "params": {"cwd": "/repo/tests"},
            }))
            self.assertEqual(
                [(s["sessionId"], s["cwd"]) for s in writer.by_id(3)[0]["result"]["sessions"]],
                [("side-2", "/repo/tests")],
            )
            # Trailing slash matches normalized stored cwd without relabeling.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 4, "method": "session/list",
                "params": {"cwd": "/repo/src/"},
            }))
            self.assertEqual(
                [(s["sessionId"], s["cwd"]) for s in writer.by_id(4)[0]["result"]["sessions"]],
                [("side-1", "/repo/src")],
            )
            # Non-matching filter returns an empty list.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 12, "method": "session/list",
                "params": {"cwd": "/repo/other"},
            }))
            self.assertEqual(writer.by_id(12)[0]["result"]["sessions"], [])

            # Unfiltered list keeps account-wide chats and preserves bound cwds.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": "session/list",
                "params": {},
            }))
            by_id = {s["sessionId"]: s["cwd"] for s in writer.by_id(5)[0]["result"]["sessions"]}
            self.assertEqual(by_id, {
                "main": os.getcwd(),
                "web-1": os.getcwd(),
                "side-1": "/repo/src",
                "side-2": "/repo/tests",
            })

            # Invalid/relative cwd values fail with -32602.
            for rid, method, bad_cwd in (
                (6, "session/list", "relative/path"),
                (7, "session/list", ""),
                (8, "session/list", 123),
                (9, "session/new", "relative/path"),
            ):
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0", "id": rid, "method": method, "params": {"cwd": bad_cwd},
                }))
                self.assertEqual(writer.by_id(rid)[0]["error"]["code"], acp.INVALID_PARAMS)

            # A restarted Server loads persisted cwd associations from disk.
            writer2 = FakeWriter()
            srv2 = acp.Server(
                writer2.send,
                clock=Clock(),
                connect=lambda cfg: gw,
                cfg={"node_id": "test-node", "cookies_file": ""},
                cwd_file=cwd_file,
            )
            srv2.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 10, "method": "session/list",
                "params": {"cwd": "/repo/src"},
            }))
            self.assertEqual(
                [(s["sessionId"], s["cwd"]) for s in writer2.by_id(10)[0]["result"]["sessions"]],
                [("side-1", "/repo/src")],
            )

            # Deleting a session removes its persisted cwd mapping.
            srv2.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 11, "method": "session/delete",
                "params": {"sessionId": "side-1"},
            }))
            saved = json.loads(Path(cwd_file).read_text(encoding="utf-8"))
            self.assertNotIn("side-1", saved)
            self.assertEqual(saved["side-2"], "/repo/tests")

    def test_session_new_creates_side_chat_with_static_model_option(self):
        gw = FakeGW()
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "session/new",
            "params": {"cwd": "/home/user/repo"},
        }))
        result = writer.by_id(11)[0]["result"]
        self.assertEqual(result["sessionId"], "side-1")
        self.assertEqual(result["configOptions"][0]["id"], "model")
        self.assertEqual(result["configOptions"][0]["currentValue"], "muse/muse")
        self.assertEqual(result["configOptions"][0]["options"], [{"value": "muse/muse", "name": "Muse"}])

    def test_session_delete_refuses_main_and_deletes_side_chat(self):
        gw = FakeGW()
        gw.sessions = [{"session_id": "side-1", "title": "Side", "is_thread": True}]
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "session/delete",
            "params": {"sessionId": "main"},
        }))
        self.assertEqual(writer.by_id(12)[0]["error"]["code"], -32602)

        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 13,
            "method": "session/delete",
            "params": {"sessionId": "side-1"},
        }))
        self.assertEqual(writer.by_id(13)[0]["result"], {})
        self.assertEqual(gw.sessions, [])


def ev(seq, role="assistant", text="hi", status="completed", reply_to="", commentary=False, session_id=None, display_text_ready=None):
    mid = f"{role}-msg-{seq}"
    payload = {
        "display_text": text,
        "content": text,
        "role": role,
        "message_id": mid,
        "reply_to_message_id": reply_to,
        "session_id": session_id or "main-uuid",
        "is_thread": bool(session_id),
    }
    if status:
        payload["status"] = status
    if display_text_ready is not None:
        payload["display_text_ready"] = display_text_ready
    if commentary:
        payload["metadata"] = {"message_kind": "commentary"}
    return {
        "event_name": f"message.{role}",
        "seq": seq,
        "message_id": mid,
        "role": role,
        "occurred_at_ms": 1700000000000 + seq,
        "reply_to_message_id": reply_to,
        "resources": [],
        "payload": payload,
    }


class SessionLoadTest(unittest.TestCase):
    def test_load_replays_in_seq_order_with_message_ids_and_primes_dedup(self):
        gw = FakeGW()
        gw.sessions = [{"session_id": "side-1", "title": "Trip planning", "is_thread": True}]
        gw.events["side-1"] = [
            ev(3, "assistant", "Done!", session_id="side-1"),
            ev(1, "user", "Plan a trip", status=None, session_id="side-1"),
            ev(2, "assistant", "Let me check...", commentary=True, session_id="side-1"),
        ]
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/list", "params": {}}))
        writer.messages.clear()

        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 20,
            "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/x"},
        }))
        # All notifications must arrive before the response.
        self.assertEqual(writer.messages[-1]["id"], 20)
        self.assertEqual(writer.messages[-1]["result"]["configOptions"][0]["id"], "model")
        updates = [m["params"]["update"] for m in writer.messages[:-1]]
        self.assertEqual(updates[0]["sessionUpdate"], "session_info_update")
        self.assertEqual(updates[0]["title"], "Trip planning")
        self.assertEqual(
            [(u["sessionUpdate"], u["messageId"], u["content"]["text"]) for u in updates[1:]],
            [
                ("user_message_chunk", "user-msg-1", "Plan a trip"),
                ("agent_thought_chunk", "assistant-msg-2", "Let me check..."),
                ("agent_message_chunk", "assistant-msg-3", "Done!"),
            ],
        )

        # Advancing past idle_poll must not re-emit already replayed messages.
        writer.messages.clear()
        clock.advance(10.0)
        srv.tick()
        self.assertEqual(writer.updates("side-1"), [])

    def test_load_pages_back_with_before_seq_and_replays_oldest_first(self):
        gw = FakeGW()
        gw.sessions = [{"session_id": "side-1", "title": "Long chat", "is_thread": True}]
        total = 42  # 21 two-message turns across the 40-event page boundary
        gw.events["side-1"] = [
            ev(i, "user" if i % 2 == 1 else "assistant", f"msg-{i}", session_id="side-1")
            for i in range(1, total + 1)
        ]
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 21,
            "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/x"},
        }))
        self.assertEqual(writer.messages[-1]["id"], 21)
        chunks = [
            m["params"]["update"]["content"]["text"]
            for m in writer.messages[:-1]
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"].endswith("_chunk")
        ]
        self.assertEqual(len(chunks), total)
        self.assertEqual(chunks[0], "msg-1")
        self.assertEqual(chunks[-1], "msg-42")
        self.assertEqual(chunks, [f"msg-{i}" for i in range(1, total + 1)])

        # Guard against a buggy server returning the same page with has_more=True forever.
        gw_stuck = FakeGW()
        orig_call = gw_stuck.call_json
        calls = []

        def stuck_call(method, path_params=None, body=None, query=None, timeout=None):
            calls.append((method, body))
            if method == "chat.history":
                return {"chat_events": [ev(5, "assistant", "same")], "has_more": True}
            return orig_call(method, path_params, body, query, timeout)

        gw_stuck.call_json = stuck_call
        srv2, _, _, writer2 = make_server(gw=gw_stuck)
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 22,
            "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/x"},
        }))
        self.assertEqual(len(calls), 2)
        replayed = [
            m["params"]["update"]["content"]["text"]
            for m in writer2.messages[:-1]
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(replayed, ["same"])


class PromptStreamingAndCancelTest(unittest.TestCase):
    def test_prompt_buffers_mutable_drafts_streams_commentary_and_settles(self):
        gw = FakeGW()
        gw.events[None] = [ev(1, "user", "hi", status=None)]
        srv, _, clock, writer = make_server(gw=gw, settle=3.0)

        # Load main first to prime floor=1.
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        writer.messages.clear()

        # session/prompt must return immediately (non-blocking).
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "status?"}]},
        }))
        self.assertEqual(writer.by_id(2), [])
        self.assertEqual(len(gw.opened), 1)
        self.assertEqual(gw.opened[0][0], "chat.stream")
        self.assertNotIn("session_id", gw.opened[0][1])

        # Commentary arrives: thought chunk, must NOT start settle window.
        gw.events[None].append(ev(2, "assistant", "Checking...", commentary=True))
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(
            [(u["update"]["sessionUpdate"], u["update"]["content"]["text"]) for u in writer.updates("main")],
            [("agent_thought_chunk", "Checking...")],
        )
        # Even 5s after commentary, turn stays open (waiting for real answer).
        clock.advance(5.0)
        srv.tick()
        self.assertEqual(writer.by_id(2), [])

        # Draft appears, grows monotonically, then finalizes. Mutable drafts are
        # buffered so append-only ACP chunks cannot corrupt rewritten answers.
        gw.events[None].append(ev(3, "assistant", "Hello", status=None))
        clock.advance(1.0)
        srv.tick()
        gw.events[None][-1] = ev(3, "assistant", "Hello world", status=None)
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(
            [
                u["update"]["content"]["text"]
                for u in writer.updates("main")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            ],
            [],
        )
        gw.events[None][-1] = ev(3, "assistant", "Hello world!", status="completed")
        clock.advance(1.0)
        srv.tick()

        chunks = [
            u["update"]["content"]["text"]
            for u in writer.updates("main")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(chunks, ["Hello world!"])
        self.assertEqual("".join(chunks), "Hello world!")
        self.assertEqual(writer.by_id(2), [])

        # Settle window (3.0s) has not elapsed yet at +2.0s.
        clock.advance(2.0)
        srv.tick()
        self.assertEqual(writer.by_id(2), [])

        # At +3.0s after final reply, prompt resolves with end_turn.
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(writer.by_id(2)[0]["result"], {"stopReason": "end_turn"})

    def test_non_monotonic_draft_rewrite_emits_clean_final_text(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "go"}]},
        }))
        gw.events[None] = [ev(1, "assistant", "Helo", status=None)]
        clock.advance(1.0)
        srv.tick()
        gw.events[None] = [ev(1, "assistant", "Hello!", status=None)]
        clock.advance(1.0)
        srv.tick()
        gw.events[None] = [ev(1, "assistant", "Hello!", status="completed")]
        clock.advance(1.0)
        srv.tick()
        chunks = [
            u["update"]["content"]["text"]
            for u in writer.updates("main")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(chunks, ["Hello!"])
        self.assertEqual("".join(chunks), "Hello!")

    def test_display_text_ready_false_withheld_during_streaming_and_replay(self):
        # Streaming: completed message with display_text_ready=False stays buffered
        # and does not start the settle window until links are rendered.
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "desk?"}]},
        }))
        gw.events[None] = [
            ev(1, "assistant", "product is $20", status="completed", display_text_ready=False)
        ]
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(writer.updates("main"), [])
        self.assertEqual(srv.sessions["main"].turn.last_reply_seq, 0)

        # Past settle window, turn must remain open waiting for display_text_ready=True.
        clock.advance(5.0)
        srv.tick()
        self.assertEqual(writer.by_id(1), [])

        gw.events[None] = [
            ev(1, "assistant", "[Desk](https://example.com/desk) is $20", status="completed", display_text_ready=True)
        ]
        clock.advance(1.0)
        srv.tick()
        chunks = [
            u["update"]["content"]["text"]
            for u in writer.updates("main")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(chunks, ["[Desk](https://example.com/desk) is $20"])
        self.assertEqual("".join(chunks), "[Desk](https://example.com/desk) is $20")
        clock.advance(2.0)
        srv.tick()
        self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})

        # Replay: session/load omits display_text_ready=False until the next poll renders it.
        gw2 = FakeGW()
        gw2.events["side-1"] = [
            ev(1, "user", "desk?", status=None, session_id="side-1"),
            ev(2, "assistant", "product is $20", status="completed", session_id="side-1", display_text_ready=False),
        ]
        srv2, _, clock2, writer2 = make_server(gw=gw2, settle=2.0)
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/repo"},
        }))
        replayed = [
            u["update"]["content"]["text"]
            for u in writer2.updates("side-1")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(replayed, [])
        writer2.messages.clear()
        gw2.events["side-1"][1] = ev(
            2, "assistant", "[Desk](https://example.com/desk) is $20",
            status="completed", session_id="side-1", display_text_ready=True,
        )
        clock2.advance(acp.IDLE_POLL)
        srv2.tick()
        polled = [
            u["update"]["content"]["text"]
            for u in writer2.updates("side-1")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(polled, ["[Desk](https://example.com/desk) is $20"])

        # Active-turn reload with display_text_ready=False must not mark last_reply_seq or shrink deadline.
        gw3 = FakeGW()
        srv3, _, clock3, _ = make_server(gw=gw3, settle=2.0)
        srv3.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "desk?"}]},
        }))
        initial_deadline = srv3.sessions["side-1"].turn.deadline
        gw3.events["side-1"] = [
            ev(1, "assistant", "product is $20", status="completed", session_id="side-1", display_text_ready=False),
        ]
        srv3.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 4, "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/repo"},
        }))
        self.assertEqual(srv3.sessions["side-1"].turn.last_reply_seq, 0)
        self.assertEqual(srv3.sessions["side-1"].turn.deadline, initial_deadline)

    def test_session_cancel_resolves_immediately_and_swallows_cancel_errors(self):
        gw = FakeGW()
        gw.cancel_fail = GatewayError(404, '{"error":"not supported"}')
        srv, _, clock, writer = make_server(gw=gw, settle=3.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "think long"}]},
        }))
        self.assertEqual(writer.by_id(5), [])
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "method": "session/cancel",
            "params": {"sessionId": "side-1"},
        }))
        self.assertEqual(writer.by_id(5)[0]["result"], {"stopReason": "cancelled"})
        self.assertIn(("chat.cancel", {"session_id": "side-1"}), gw.calls)
        # Advancing clock later must not emit a duplicate response for id 5.
        clock.advance(10.0)
        srv.tick()
        self.assertEqual(len(writer.by_id(5)), 1)

    def test_no_reply_timeout_returns_timeout_error_not_end_turn(self):
        gw = FakeGW()
        gw.events[None] = [ev(1, "user", "hi", status=None)]
        srv, _, clock, writer = make_server(gw=gw, settle=3.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 6, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "slow task"}]},
        }))
        # Commentary alone does not count as a reply.
        gw.events[None].append(ev(2, "assistant", "Working on it...", commentary=True))
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(writer.by_id(6), [])

        clock.advance(srv.wait)
        srv.tick()
        resp = writer.by_id(6)[0]
        self.assertNotIn("result", resp)
        self.assertEqual(resp["error"]["code"], acp.TIMEOUT_ERROR)
        self.assertIn("timed out", resp["error"]["message"].lower())
        self.assertIsNone(srv.sessions["main"].turn)


class OutOfTurnAndMultiSessionTest(unittest.TestCase):
    def test_idle_poll_delivers_late_followup_and_proactive_push(self):
        gw = FakeGW()
        gw.events[None] = [ev(1, "user", "hi", status=None)]
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        writer.messages.clear()

        # Proactive push arrives during idle poll (8s).
        gw.events[None].append(ev(2, "assistant", "Reminder: feed sourdough!", reply_to="assistant-msg-2"))
        clock.advance(7.0)
        srv.tick()
        self.assertEqual(writer.updates("main"), [])
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(
            [u["update"]["content"]["text"] for u in writer.updates("main")],
            ["Reminder: feed sourdough!"],
        )

    def test_two_sessions_run_independently_and_cancel_only_targets_one(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "one"}]},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "two"}]},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "method": "session/cancel",
            "params": {"sessionId": "side-1"},
        }))
        self.assertEqual(writer.by_id(2)[0]["result"], {"stopReason": "cancelled"})
        self.assertEqual(writer.by_id(1), [])

        gw.events[None] = [ev(1, "assistant", "Answer one", session_id=None)]
        clock.advance(1.0)
        srv.tick()
        clock.advance(2.0)
        srv.tick()
        self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})


class ResourceLinkAndErrorTest(unittest.TestCase):
    def test_resource_link_inlines_utf8_truncates_utf8_safely_lists_dirs_and_warns(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as tmp:
            root = Path(tmp)
            small = root / "hello.txt"
            small.write_text("line 1\nline 2\n", encoding="utf-8")

            # Multi-byte UTF-8 file slightly over 64 KB so raw byte slicing splits a codepoint.
            big = root / "big.txt"
            big.write_bytes(("a" * 65535 + "é" * 20).encode("utf-8"))

            binary = root / "img.bin"
            binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

            sub = root / "many"
            sub.mkdir()
            for i in range(105):
                (sub / f"f{i:03d}.txt").write_text("x", encoding="utf-8")

            missing = root / "does-not-exist.txt"
            bad_utf8 = root / "latin1.txt"
            bad_utf8.write_bytes(b"caf\xe9")

            gw = FakeGW()
            srv, _, _, writer = make_server(gw=gw)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "session/prompt",
                "params": {
                    "sessionId": "main",
                    "prompt": [
                        {"type": "text", "text": "<skill>use carefully</skill>"},
                        {"type": "text", "text": "Inspect these:"},
                        {"type": "resource_link", "uri": small.as_uri()},
                        {"type": "resource_link", "uri": big.as_uri()},
                        {"type": "resource_link", "uri": sub.as_uri()},
                    ],
                },
            }))
            self.assertEqual(len(gw.opened), 1)
            sent = gw.opened[0][1]["items"][0]["text"]
            self.assertIn("<skill>use carefully</skill>", sent)
            self.assertIn("Inspect these:", sent)
            self.assertIn(f'<attached_file path="{small}">\nline 1\nline 2\n\n</attached_file>', sent)
            self.assertIn(f'<attached_file path="{big}">', sent)
            self.assertIn("truncated at 64 KB", sent)
            self.assertNotIn("\ufffd", sent)
            self.assertIn(f'<attached_directory path="{sub}">', sent)
            self.assertIn("f000.txt", sent)
            self.assertIn("f099.txt", sent)
            self.assertNotIn("f100.txt", sent)
            self.assertIn("showing 100 of 105 entries", sent)
            self.assertEqual(writer.by_id(99), [])

            # Case-insensitive localhost URI works per RFC 8089.
            local_uri = small.as_uri().replace("file:///", "file://LOCALHOST/", 1)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 104, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "resource_link", "uri": local_uri}]},
            }))
            self.assertEqual(len(gw.opened), 2)
            self.assertEqual(writer.by_id(104), [])

            fifo = root / "pipe.fifo"
            os.mkfifo(fifo)
            null_uri = small.parent.as_uri().rstrip("/") + "/a%00b"

            # Invalid resource_links and blocks reject with -32602 without dropping _gw.
            for rid, prompt, expect in (
                (100, [{"type": "resource_link", "uri": binary.as_uri()}], "not supported"),
                (101, [{"type": "resource_link", "uri": bad_utf8.as_uri()}], "not supported"),
                (102, [{"type": "resource_link", "uri": missing.as_uri()}], "does-not-exist.txt"),
                (103, [{"type": "resource_link", "uri": "https://example.com/nope"}], "https://example.com/nope"),
                (105, [{"type": "resource_link", "uri": null_uri}], "nul byte"),
                (106, [{"type": "resource_link", "uri": fifo.as_uri()}], "non-regular"),
                (107, ["bare-string"], "content block object"),
                (108, [{"text": "missing type"}], "unsupported content block type"),
            ):
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": "main",
                        "prompt": prompt,
                    },
                }))
                err = writer.by_id(rid)[0]["error"]
                self.assertEqual(err["code"], -32602)
                self.assertIn(expect, err["message"].lower())
            self.assertIsNotNone(srv._gw)
            self.assertEqual(len(gw.opened), 2)

    def test_unloaded_prompt_does_not_replay_old_history(self):
        gw = FakeGW()
        gw.events[None] = [
            ev(1, "assistant", "Old message 1"),
            ev(2, "assistant", "Old message 2"),
        ]
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "new"}]},
        }))
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(writer.updates("main"), [])

        gw.events[None].append(ev(3, "assistant", "Fresh reply"))
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(
            [u["update"]["content"]["text"] for u in writer.updates("main")],
            ["Fresh reply"],
        )

    def test_session_load_during_active_turn_preserves_turn(self):
        gw = FakeGW()
        gw.events["side-1"] = [ev(1, "user", "hi", status=None, session_id="side-1")]
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "work"}]},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/repo"},
        }))
        self.assertEqual(writer.by_id(2)[0]["result"]["configOptions"][0]["id"], "model")
        self.assertEqual(writer.by_id(1), [])

        gw.events["side-1"].append(ev(2, "assistant", "Done after reload", session_id="side-1"))
        clock.advance(1.0)
        srv.tick()
        clock.advance(2.0)
        srv.tick()
        self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})

    def test_idle_poll_auth_error_notifies_and_timeout_error_code(self):
        gw = FakeGW()
        gw.events[None] = [ev(1, "user", "hi", status=None)]
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        writer.messages.clear()

        gw.fail = AuthError("cookies expired")
        clock.advance(8.0)
        srv.tick()
        msgs = [u["update"]["content"]["text"] for u in writer.updates("main")]
        self.assertTrue(any("muse-cli auth export" in m for m in msgs))

        gw.fail = TimeoutError("gateway timed out")
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {"cwd": "/x"},
        }))
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], -32003)

    def test_auth_and_gateway_errors_return_structured_errors_without_crashing(self):
        gw = FakeGW()
        gw.fail = AuthError("cookies expired")
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/list", "params": {"cwd": "/x"},
        }))
        self.assertEqual(writer.by_id(1)[0]["error"]["code"], -32001)
        self.assertIn("muse-cli auth export", writer.by_id(1)[0]["error"]["message"])

        gw.fail = GatewayError(502, '{"error":{"code":"vm_down","message":"VM restarting"}}')
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {"cwd": "/x"},
        }))
        err = writer.by_id(2)[0]["error"]
        self.assertEqual(err["code"], -32002)
        self.assertIn("VM restarting", err["message"])
        self.assertEqual(err["data"]["status"], 502)

    def test_curl_error_is_sanitized_normalized_and_drops_gateway(self):
        gw = FakeGW()
        srv, _, _, writer = make_server(gw=gw)
        gw.fail = CurlError(
            "Failed to WS_SEND https://gw.example/v1/noise?auth_token=TOP_SECRET_TOK",
            CurlECode.BAD_FUNCTION_ARGUMENT,
        )
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "/x"},
        }))
        err = writer.by_id(1)[0]["error"]
        self.assertEqual(err["code"], -32002)
        self.assertNotIn("TOP_SECRET_TOK", err["message"])
        self.assertNotIn("https://", err["message"])
        self.assertIn("curl error 43", err["message"])
        self.assertIsNone(srv._gw)

        gw.fail = CurlError(
            "timeout https://gw.example/?auth_token=ANOTHER_SECRET",
            CurlECode.OPERATION_TIMEDOUT,
        )
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/x"},
        }))
        err2 = writer.by_id(2)[0]["error"]
        self.assertEqual(err2["code"], -32003)
        self.assertEqual(err2["message"], "timed out")
        self.assertIsNone(srv._gw)

    def test_read_calls_reconnect_and_retry_once_on_transient_net_error(self):
        dead = FakeGW()
        dead.fail = CurlError("Failed to WS_SEND https://gw?auth_token=SECRET", CurlECode.BAD_FUNCTION_ARGUMENT)
        live = FakeGW()
        live.sessions = [{"session_id": "s1", "title": "Recovered", "is_thread": True}]
        live.events["s1"] = [ev(1, "assistant", "hello", session_id="s1")]
        pool = [dead, live]
        connected = []

        def connect(cfg):
            gw = pool.pop(0)
            connected.append(gw)
            return gw

        srv, _, _, writer = make_server(connect=connect)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/list", "params": {},
        }))
        self.assertEqual([s["sessionId"] for s in writer.by_id(1)[0]["result"]["sessions"]], ["s1"])
        self.assertEqual(connected, [dead, live])

        # Reload drops a second dead socket (OSError) and succeeds on retry.
        dead2 = FakeGW()
        dead2.fail = OSError("connection reset by peer")
        live2 = FakeGW()
        live2.events["s1"] = [ev(1, "assistant", "reloaded", session_id="s1")]
        srv._gw = dead2
        pool.append(live2)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": "s1", "cwd": "/x"},
        }))
        self.assertEqual(writer.by_id(2)[0]["result"]["configOptions"][0]["id"], "model")
        self.assertIs(srv._gw, live2)

        # Idle reset caught during session/prompt's _baseline read reconnects cleanly before sending.
        dead3 = FakeGW()
        dead3.fail = CurlError("reset", CurlECode.BAD_FUNCTION_ARGUMENT)
        live3 = FakeGW()
        live3.events["s1"] = [ev(1, "assistant", "reloaded", session_id="s1")]
        srv._gw = dead3
        pool.append(live3)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi again"}]},
        }))
        self.assertEqual(writer.by_id(3), [])
        self.assertEqual(len(dead3.opened), 0)
        self.assertEqual(len(live3.opened), 1)
        self.assertIs(srv._gw, live3)

    def test_prompt_send_reset_does_not_double_send_and_preserves_state(self):
        gw = FakeGW()
        gw.events[None] = [ev(10, "assistant", "old")]
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "first"}]},
        }))
        old_floor = srv.sessions["main"].floor
        old_turn = srv.sessions["main"].turn
        attempts = []

        def reset_open(method, path_params=None, body=None, query=None):
            attempts.append(method)
            raise CurlError("Failed to WS_SEND https://gw?auth_token=SECRET", CurlECode.BAD_FUNCTION_ARGUMENT)

        gw._open = reset_open
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "second"}]},
        }))
        self.assertEqual(attempts, ["chat.stream"])
        err = writer.by_id(2)[0]["error"]
        self.assertEqual(err["code"], -32002)
        self.assertNotIn("SECRET", err["message"])
        self.assertIsNone(srv._gw)
        self.assertEqual(srv.sessions["main"].floor, old_floor)
        self.assertIs(srv.sessions["main"].turn, old_turn)
        self.assertEqual(writer.by_id(1), [])

        # TimeoutError and AuthError on read calls are never retried.
        for exc, expected_code in ((AuthError("expired"), -32001), (TimeoutError("slow"), -32003)):
            calls = []

            def count_connect(cfg, _exc=exc):
                g = FakeGW()
                calls.append(g)
                g.fail = _exc
                return g

            srv2, _, _, writer2 = make_server(connect=count_connect)
            srv2.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 10, "method": "session/list", "params": {"cwd": "/x"},
            }))
            self.assertEqual(len(calls), 1)
            self.assertEqual(writer2.by_id(10)[0]["error"]["code"], expected_code)

        # Retry exhaustion on session/list drops _gw and returns sanitized -32002.
        calls2 = []

        def always_curl(cfg):
            g = FakeGW()
            calls2.append(g)
            g.fail = CurlError("dead https://gw?auth_token=S", CurlECode.BAD_FUNCTION_ARGUMENT)
            return g

        srv3, _, _, writer3 = make_server(connect=always_curl)
        srv3.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 11, "method": "session/list", "params": {"cwd": "/x"},
        }))
        self.assertEqual(len(calls2), 2)
        self.assertEqual(writer3.by_id(11)[0]["error"]["code"], -32002)
        self.assertNotIn("auth_token", writer3.by_id(11)[0]["error"]["message"])
        self.assertIsNone(srv3._gw)

        # Retry exhaustion on OSError also normalizes to -32002 (not -32603) and drops _gw.
        calls3 = []

        def always_oserr(cfg):
            g = FakeGW()
            calls3.append(g)
            g.fail = OSError("broken pipe")
            return g

        srv4, _, _, writer4 = make_server(connect=always_oserr)
        srv4.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 12, "method": "session/list", "params": {"cwd": "/x"},
        }))
        self.assertEqual(len(calls3), 2)
        self.assertEqual(writer4.by_id(12)[0]["error"]["code"], -32002)
        self.assertIn("broken pipe", writer4.by_id(12)[0]["error"]["message"])
        self.assertIsNone(srv4._gw)

    def test_empty_sessions_release_idle_gateway_after_grace_window(self):
        gw = FakeGW()
        gw.sessions = [{"session_id": "s1", "title": "One", "is_thread": True}]
        srv, _, clock, _ = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/list", "params": {"cwd": "/x"},
        }))
        self.assertIsNotNone(srv._gw)
        # Rapid follow-up within the grace window reuses the connection.
        clock.advance(acp.EMPTY_IDLE_TTL - 0.5)
        srv.tick()
        self.assertIsNotNone(srv._gw)
        self.assertEqual(srv.next_wake(), clock() + 0.5)
        # Once grace window expires with zero sessions, _gw is dropped.
        clock.advance(0.5)
        srv.tick()
        self.assertIsNone(srv._gw)

        # Deleting the last session also schedules idle release.
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": "s1", "cwd": "/x"},
        }))
        clock.advance(acp.EMPTY_IDLE_TTL * 2)
        srv.tick()
        self.assertIsNotNone(srv._gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/delete", "params": {"sessionId": "s1"},
        }))
        self.assertIsNotNone(srv._gw)
        clock.advance(acp.EMPTY_IDLE_TTL)
        srv.tick()
        self.assertIsNone(srv._gw)

    def test_poll_disconnect_backs_off_and_resumes_out_of_turn_updates(self):
        live1 = FakeGW()
        live1.events[None] = [ev(1, "user", "hi", status=None)]
        live_retry = FakeGW()
        live_retry.events[None] = [
            ev(1, "user", "hi", status=None),
            ev(2, "assistant", "Recovered in poll", reply_to="assistant-msg-2"),
        ]
        live2 = FakeGW()
        live2.events[None] = [
            ev(1, "user", "hi", status=None),
            ev(2, "assistant", "Recovered in poll", reply_to="assistant-msg-2"),
            ev(3, "assistant", "Push after reconnect", reply_to="assistant-msg-3"),
        ]
        attempts = []
        offline = [False]
        plan = [live1, live_retry]

        def connect(cfg):
            attempts.append(cfg)
            if offline[0]:
                raise CurlError("down1", CurlECode.COULDNT_CONNECT)
            return plan.pop(0)

        srv, _, clock, writer = make_server(connect=connect)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load", "params": {"sessionId": "main", "cwd": "/x"},
        }))
        writer.messages.clear()

        # A single transient CurlError inside _poll_session reconnects once immediately.
        live1.fail = CurlError("reset once", CurlECode.BAD_FUNCTION_ARGUMENT)
        clock.advance(acp.IDLE_POLL)
        srv.tick()
        self.assertIs(srv._gw, live_retry)
        self.assertEqual(
            [u["update"]["content"]["text"] for u in writer.updates("main")],
            ["Recovered in poll"],
        )
        writer.messages.clear()

        # Two active turns hitting a CurlError whose retry also fails drop immediately
        # and bump backoff ONCE (to 2s, not N+1 times).
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "one"}]},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "two"}]},
        }))
        live_retry.fail = CurlError("reset https://gw?auth_token=SECRET", CurlECode.BAD_FUNCTION_ARGUMENT)
        offline[0] = True
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            clock.advance(acp.SEND_POLL)
            srv.tick()
        self.assertIsNone(srv._gw)
        self.assertNotIn("SECRET", stderr_buf.getvalue())
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], -32002)
        self.assertEqual(writer.by_id(3)[0]["error"]["code"], -32002)
        self.assertEqual(srv.backoff, 2)
        self.assertEqual(srv.reconnect_at, clock() + 2)
        self.assertEqual(srv.next_wake(), clock() + 1.0)
        clock.advance(1.5)
        self.assertEqual(srv.next_wake(), clock() + 0.5)

        # First reconnect attempt at +2s fails -> backoff doubles to 4s.
        clock.advance(0.5)
        with patch("sys.stderr", stderr_buf):
            srv.tick()
        self.assertIsNone(srv._gw)
        self.assertEqual(srv.backoff, 4)
        self.assertEqual(srv.reconnect_at, clock() + 4)

        # Second reconnect attempt at +4s succeeds, resets backoff, and immediately delivers push.
        offline[0] = False
        plan.append(live2)
        clock.advance(4.0)
        srv.tick()
        self.assertIs(srv._gw, live2)
        self.assertEqual(srv.backoff, 0)
        self.assertIsNone(srv.reconnect_at)
        self.assertEqual(len(attempts), 5)
        self.assertEqual(
            [u["update"]["content"]["text"] for u in writer.updates("main")],
            ["Push after reconnect"],
        )

    def test_backoff_caps_at_max_and_stops_on_auth_error(self):
        live = FakeGW()
        live.events[None] = [ev(1, "user", "hi", status=None)]
        first = True
        fail_with = [CurlError("offline", CurlECode.COULDNT_CONNECT)]
        connect_count = 0

        def connect(cfg):
            nonlocal first, connect_count
            connect_count += 1
            if first:
                first = False
                return live
            raise fail_with[0]

        srv, _, clock, writer = make_server(connect=connect)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load", "params": {"sessionId": "main", "cwd": "/x"},
        }))
        writer.messages.clear()

        live.fail = GatewayError(502, "down")
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            for _ in range(acp.MAX_POLL_FAILURES):
                clock.advance(acp.IDLE_POLL)
                srv.tick()
            expected_backoffs = [4, 8, 16, 32, 60, 60]
            for nxt in expected_backoffs:
                clock.advance(srv.backoff)
                srv.tick()
                self.assertEqual(srv.backoff, nxt)

            # AuthError during reconnect stops spinning permanently.
            fail_with[0] = AuthError("cookies expired")
            clock.advance(srv.backoff)
            srv.tick()
        self.assertIsNone(srv.reconnect_at)
        self.assertEqual(srv.backoff, 0)
        self.assertIsNone(srv._gw)
        msgs = [u["update"]["content"]["text"] for u in writer.updates("main")]
        self.assertTrue(any("muse-cli auth export" in m for m in msgs))

        before = connect_count
        clock.advance(300.0)
        srv.tick()
        self.assertEqual(connect_count, before)

    def test_settle_env_var_and_demo_world_handshake(self):
        for raw, expected in (("0.5", 0.5), ("0", 0.0), ("inf", 3.0), ("1e309", 3.0), ("nan", 3.0), ("-1", 3.0)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"MUSE_ACP_SETTLE": raw}):
                srv, _, _, _ = make_server(settle=None)
                self.assertEqual(srv.settle, expected)

        with patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "inf"}):
            demo_srv = acp.make_server(lambda msg: None, demo=True)
            try:
                self.assertEqual(demo_srv.cfg["node_id"], "demo-node")
                self.assertEqual(demo_srv.send_poll, 0.08)
                self.assertEqual(demo_srv.idle_poll, 2.0)
                self.assertIsNone(demo_srv.cwd_file)
            finally:
                demo_srv.close()
        live_srv = acp.make_server(lambda msg: None, demo=False)
        try:
            self.assertTrue(live_srv.cwd_file.endswith("acp-cwds.json"))
        finally:
            live_srv.close()

    def test_prompt_failure_is_atomic_and_baseline_error_never_replays_stale_history(self):
        gw = FakeGW()
        gw.events[None] = [ev(10, "user", "old q", status=None), ev(11, "assistant", "old answer")]
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)

        # Failed baseline on unloaded session returns error without opening chat.stream.
        gw.fail = GatewayError(503, "temporary failure")
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "hi"}]},
        }))
        self.assertEqual(writer.by_id(1)[0]["error"]["code"], -32002)
        self.assertEqual(gw.opened, [])

        # Successful turn 2 stays active and floor stays intact when turn 3 _open fails.
        gw.fail = None
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "active"}]},
        }))
        gw.events[None].append(ev(12, "user", "unseen", status=None))
        old_floor = srv.sessions["main"].floor
        orig_open = gw._open

        def fail_open(method, path_params=None, body=None, query=None):
            raise GatewayError(500, "stream boom")

        gw._open = fail_open
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "fail"}]},
        }))
        gw._open = orig_open
        self.assertEqual(writer.by_id(3)[0]["error"]["code"], -32002)
        self.assertEqual(writer.by_id(2), [])
        self.assertEqual(srv.sessions["main"].floor, old_floor)

        # Notification without id is ignored and does not create a turn.
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "no id"}]},
        }))
        self.assertNotIn("side-1", srv.sessions)

    def test_stalled_drafts_late_commentary_and_abandoned_draft_floor(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "go"}]},
        }))
        # Stalled commentary draft must not push deadline past initial WAIT on unchanged polls.
        gw.events[None] = [ev(1, "assistant", "Thinking...", status=None, commentary=True)]
        clock.advance(1.0)
        srv.tick()
        first_deadline = srv.sessions["main"].turn.deadline
        clock.advance(10.0)
        srv.tick()
        self.assertEqual(srv.sessions["main"].turn.deadline, first_deadline)

        # Abandoned draft at seq=1 must not prevent finals 2..5 from advancing floor.
        gw.events[None].extend([
            ev(2, "assistant", "Final reply"),
            ev(3, "assistant", "Followup 3"),
            ev(4, "assistant", "Followup 4"),
            ev(5, "assistant", "Followup 5"),
        ])
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(srv.sessions["main"].floor, 5)
        self.assertEqual(set(srv.sessions["main"].pending), {1})

        # Late commentary (seq=1 < last_reply_seq=5) finalizing must not stretch settle back to WAIT.
        settle_deadline = srv.sessions["main"].turn.deadline
        gw.events[None][0] = ev(1, "assistant", "Thinking done", status="completed", commentary=True)
        clock.advance(1.0)
        srv.tick()
        self.assertEqual(srv.sessions["main"].turn.deadline, settle_deadline)

    def test_load_during_active_turn_preserves_floor_and_shrinks_deadline_on_reply(self):
        gw = FakeGW()
        gw.events["side-1"] = [ev(1, "user", "hi", status=None, session_id="side-1")]
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "work"}]},
        }))
        gw.events["side-1"].append(ev(2, "assistant", "Already done", session_id="side-1"))
        clock.advance(0.5)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/repo"},
        }))
        self.assertEqual(srv.sessions["side-1"].floor, 2)
        self.assertEqual(srv.sessions["side-1"].turn.deadline, clock() + 2.0)
        clock.advance(2.0)
        srv.tick()
        self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})

        # Empty history on reload never regresses floor.
        gw.events["side-1"] = []
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "again"}]},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 4, "method": "session/load",
            "params": {"sessionId": "side-1", "cwd": "/repo"},
        }))
        self.assertEqual(srv.sessions["side-1"].floor, 2)

    def test_idle_auth_error_and_repeated_poll_failures_fail_active_turns(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "work"}]},
        }))
        gw.fail = AuthError("expired")
        clock.advance(8.0)
        srv.tick()
        self.assertIsNone(srv._gw)
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], -32001)
        auth_ids = [
            u["update"]["messageId"]
            for u in writer.updates("main")
            if "muse-cli auth export" in u["update"].get("content", {}).get("text", "")
        ]
        self.assertEqual(len(auth_ids), 1)

        # Transient poll failures fail active turn after MAX_POLL_FAILURES and drop _gw.
        gw.fail = None
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": "side-2", "prompt": [{"type": "text", "text": "work"}]},
        }))
        gw.fail = GatewayError(502, "bad gateway")
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            for _ in range(acp.MAX_POLL_FAILURES):
                clock.advance(1.0)
                srv.tick()
        self.assertIsNone(srv._gw)
        self.assertEqual(writer.by_id(3)[0]["error"]["code"], -32002)
        self.assertIn("poll error (side-2, 3/3)", stderr_buf.getvalue())

    def test_iso_ms_overflow_and_session_new_non_dict_response(self):
        gw = FakeGW()
        gw.sessions = [{"session_id": "s1", "title": "Bad ts", "is_thread": True, "updated_at_ms": 1e20}]
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/list", "params": {}}))
        s1 = writer.by_id(1)[0]["result"]["sessions"][0]
        self.assertNotIn("updatedAt", s1)
        self.assertIsNotNone(srv._gw)

        with patch.object(acp.cli, "start_session", return_value=None):
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/x"}}))
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], -32002)
        self.assertIsNotNone(srv._gw)

    def test_demo_gateway_cancel_stops_pending_chunks(self):
        from muse_cli.demo import DemoGateway, World
        clock = Clock(0.0)
        world = World(clock, speed=1.0)
        gw = DemoGateway(world)
        gw._open("chat.stream", body={"items": [{"type": "text", "text": "hello"}]})
        self.assertEqual(len(world.streams), 1)
        res = gw.call_json("chat.cancel", body={})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(world.streams, [])

    def test_stdio_subprocess_demo_full_turn(self):
        env = dict(os.environ, MUSE_CLI_DEMO_SPEED="20", MUSE_ACP_SETTLE="0.1")
        proc = subprocess.Popen(
            [sys.executable, "-m", "muse_cli", "acp", "--demo"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            def read_until(pred):
                msgs = []
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        self.fail(f"EOF waiting for response; stderr={proc.stderr.read()!r}")
                    msg = json.loads(line)
                    msgs.append(msg)
                    if pred(msg):
                        return msgs

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            init = read_until(lambda m: m.get("id") == 1)[-1]
            self.assertEqual(init["result"]["agentInfo"]["name"], "muse")

            send({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}})
            listed = read_until(lambda m: m.get("id") == 2)[-1]
            self.assertEqual(listed["result"]["sessions"][0]["sessionId"], "main")

            send({"jsonrpc": "2.0", "id": 3, "method": "session/load", "params": {"sessionId": "main", "cwd": "/repo"}})
            loaded = read_until(lambda m: m.get("id") == 3)
            self.assertGreater(len(loaded), 2)

            send({
                "jsonrpc": "2.0", "id": 4, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "hello"}]},
            })
            turn = read_until(lambda m: m.get("id") == 4)
            self.assertEqual(turn[-1]["result"], {"stopReason": "end_turn"})
            chunks = [
                m["params"]["update"]["content"]["text"]
                for m in turn[:-1]
                if m.get("method") == "session/update"
                and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
            ]
            self.assertTrue("".join(chunks).strip())
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()


class ReviewRegressionTest(unittest.TestCase):
    def test_auth_error_and_unexpected_error_fail_other_active_turns(self):
        # _reconnect AuthError fails preserved turns instead of hanging forever.
        gws = [FakeGW(), FakeGW()]
        srv, _, clock, writer = make_server(gw=None)
        calls = []

        def connect(cfg):
            calls.append(1)
            idx = len(calls) - 1
            if idx < len(gws):
                return gws[idx]
            raise AuthError("token revoked")

        srv.connect_fn = connect
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi"}]},
        }))
        gws[0].fail = OSError("drop first")
        gws[1].fail = OSError("open failed")
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "s2", "prompt": [{"type": "text", "text": "yo"}]},
        }))
        self.assertIsNotNone(srv.sessions["s1"].turn)
        self.assertIsNotNone(srv.reconnect_at)
        clock.advance(srv.backoff)
        srv.tick()
        self.assertIsNone(srv.sessions["s1"].turn)
        self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.AUTH_ERROR)

        # _error_response AuthError and RuntimeError fail other active turns too.
        for exc, code in ((AuthError("expired"), acp.AUTH_ERROR), (RuntimeError("boom"), acp.INTERNAL_ERROR)):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            gw.fail = exc
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}))
            self.assertIsNone(srv.sessions["s1"].turn)
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], code)
            self.assertEqual(writer.by_id(2)[0]["error"]["code"], code)

    def test_preserved_turn_times_out_while_backing_off(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=3.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi"}]},
        }))
        gw.fail = OSError("network down")
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "s2", "prompt": [{"type": "text", "text": "yo"}]},
        }))
        self.assertIsNone(srv._gw)
        self.assertIsNotNone(srv.reconnect_at)
        self.assertLessEqual(srv.next_wake(), clock() + srv.backoff)
        # Keep reconnect failing past WAIT so the deadline must fire while _gw is None.
        def fail_connect(cfg):
            raise OSError("still down")

        srv.connect_fn = fail_connect
        clock.advance(srv.wait)
        srv.tick()
        self.assertIsNone(srv.sessions["s1"].turn)
        self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.TIMEOUT_ERROR)

    def test_json_constants_null_prompt_id_settle_cap_relative_file_and_bad_sid(self):
        gw = FakeGW()
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line('{"jsonrpc":"2.0","id":NaN,"method":"initialize"}')
        srv.handle_line('{"jsonrpc":"2.0","id":Infinity,"method":"initialize"}')
        self.assertEqual(len(writer.messages), 2)
        for m in writer.messages:
            self.assertEqual(m["error"]["code"], acp.PARSE_ERROR)
        writer.messages.clear()

        with io.StringIO() as err_buf, redirect_stderr(err_buf):
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": None, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "hi"}]},
            }))
        self.assertEqual(writer.messages, [])

        with patch.dict(os.environ, {"MUSE_ACP_SETTLE": "1e308"}):
            self.assertEqual(acp._parse_settle(), acp.DEFAULT_SETTLE)

        with self.assertRaises(acp.BadParams):
            acp._resolve_resource_link("file:relative.txt")

        with patch("muse_cli.acp.cli.start_session", return_value={"session_id": 123}):
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {}}))
        self.assertEqual(writer.by_id(3)[0]["error"]["code"], acp.GATEWAY_ERROR)

    def test_notification_error_is_sanitized_and_not_found_clears_title(self):
        gw = FakeGW()
        srv, _, _, _ = make_server(gw=gw)
        gw.fail = CurlError("Failed to connect https://secret.example/?hatch=tok123", code=7)
        with io.StringIO() as err_buf, redirect_stderr(err_buf):
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "method": "session/list", "params": {}}))
            stderr_out = err_buf.getvalue()
        self.assertNotIn("tok123", stderr_out)
        self.assertIn("curl error 7", stderr_out)

        gw = FakeGW()
        srv, _, clock, _ = make_server(gw=gw)
        srv.titles["gone"] = "Gone Chat"
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "gone", "cwd": "/repo"},
        }))
        gw.fail = GatewayError(404, "not found")
        clock.advance(srv.idle_poll)
        srv.tick()
        self.assertNotIn("gone", srv.sessions)
        self.assertNotIn("gone", srv.titles)

    def test_cli_main_acp_skips_update_check(self):
        from muse_cli import cli
        with patch("muse_cli.cli.start_update_check") as mock_upd, \
             patch("muse_cli.acp.main_cmd") as mock_acp:
            cli.main(["acp", "--demo"])
        mock_upd.assert_not_called()
        mock_acp.assert_called_once()

    def test_foreground_reconnect_timeout_schedules_recovery(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))

        # Timeout on an open connection must not schedule reconnect.
        gw.fail = TimeoutError("slow rpc")
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}))
        self.assertIsNotNone(srv._gw)
        self.assertIsNone(srv.reconnect_at)
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], acp.TIMEOUT_ERROR)

        # Transient drop followed by TimeoutError on reconnect must schedule recovery.
        gw.fail = OSError("socket reset")
        def timeout_connect(cfg):
            raise TimeoutError("gateway connect timed out")

        srv.connect_fn = timeout_connect
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/list", "params": {}}))
        self.assertIsNone(srv._gw)
        self.assertIsNotNone(srv.reconnect_at)
        first_reconnect = srv.reconnect_at
        first_backoff = srv.backoff
        self.assertEqual(writer.by_id(3)[0]["error"]["code"], acp.TIMEOUT_ERROR)

        # Repeated foreground timeouts while reconnect is already pending do not double backoff.
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "session/list", "params": {}}))
        self.assertEqual(srv.reconnect_at, first_reconnect)
        self.assertEqual(srv.backoff, first_backoff)

        # Turn expiry while offline must not push reconnect_at or backoff forward.
        gw2 = FakeGW()
        srv.connect_fn = lambda cfg: gw2
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "hi"}]},
        }))
        gw2.fail = OSError("down")
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 6, "method": "session/prompt",
            "params": {"sessionId": "other", "prompt": [{"type": "text", "text": "yo"}]},
        }))
        srv.connect_fn = timeout_connect
        srv.backoff = 60
        srv.reconnect_at = clock() + srv.wait + 10.0
        expected_reconnect = srv.reconnect_at
        clock.advance(srv.wait)
        srv.tick()
        self.assertIsNone(srv.sessions["main"].turn)
        self.assertEqual(srv.reconnect_at, expected_reconnect)
        self.assertEqual(srv.backoff, 60)

    def test_stalled_rewritten_draft_does_not_extend_deadline_forever(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw, settle=2.0)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "go"}]},
        }))
        gw.events[None] = [ev(1, "assistant", "Helo", status=None)]
        clock.advance(1.0)
        srv.tick()
        gw.events[None] = [ev(1, "assistant", "Hello!", status=None)]
        clock.advance(1.0)
        srv.tick()
        deadline = srv.sessions["main"].turn.deadline

        # Advance right before deadline - settle so an unguarded bump would extend it.
        clock.advance((deadline - clock()) - 0.5)
        for _ in range(3):
            srv.tick()
            self.assertEqual(srv.sessions["main"].turn.deadline, deadline)
            clock.advance(0.2)

        srv.tick()
        self.assertIsNone(srv.sessions["main"].turn)
        self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.TIMEOUT_ERROR)

        # Verify cap_pending after dict updates evicts oldest entry.
        gw = FakeGW()
        srv, _, clock, _ = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        st = srv.sessions["main"]
        st.floor = 0
        evs = [ev(i, "assistant", f"d{i}", status=None) for i in range(10, 10 + acp.MAX_PENDING)]
        srv._apply_events(st, evs, clock())
        srv._apply_events(st, [ev(5, "assistant", "old-draft", status=None)], clock())
        self.assertEqual(len(st.pending), acp.MAX_PENDING)
        self.assertNotIn(5, st.pending)

    def test_adversarial_edge_cases_for_history_prime_and_cwd(self):
        # 1. Empty assistant draft at session/load stays pending and emits once finalized.
        gw = FakeGW()
        gw.events[None] = [ev(1, "user", "hi", status=None), ev(2, "assistant", "", status=None)]
        srv, _, clock, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main"},
        }))
        self.assertIn(2, srv.sessions["main"].pending)
        writer.messages.clear()
        gw.events[None][1] = ev(2, "assistant", "Completed!", status="completed")
        clock.advance(acp.IDLE_POLL)
        srv.tick()
        self.assertEqual(
            [u["update"]["content"]["text"] for u in writer.updates("main")],
            ["Completed!"],
        )

        # 2. session/load retains old.pending when reloaded history omits that seq.
        st = srv.sessions["main"]
        st.pending[1] = "draft"
        gw.events[None] = [ev(2, "assistant", "Completed!", status="completed")]
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/load",
            "params": {"sessionId": "main"},
        }))
        self.assertIn(1, srv.sessions["main"].pending)

        # 3. _full_history keeps newest snapshot on overlapping seq, dedupes seq<=0,
        # ignores non-list chat_events, and caps paging at MAX_HISTORY_PAGES.
        gw2 = FakeGW()
        orig_call = gw2.call_json
        pages = [
            {"chat_events": [ev(0, "assistant", "z0"), ev(10, "assistant", "NEW-10")], "has_more": True},
            {"chat_events": [ev(0, "assistant", "z0"), ev(10, "assistant", "STALE-10")], "has_more": False},
        ]

        def overlap_call(method, path_params=None, body=None, query=None, timeout=None):
            if method == "chat.history":
                return pages.pop(0)
            return orig_call(method, path_params, body, query, timeout)

        gw2.call_json = overlap_call
        srv2, _, _, writer2 = make_server(gw=gw2)
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/load",
            "params": {"sessionId": "main"},
        }))
        replayed = [
            u["update"]["content"]["text"]
            for u in writer2.updates("main")
            if u["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertEqual(replayed, ["z0", "NEW-10"])

        gw2.call_json = lambda method, **kw: {"chat_events": "bad"} if method == "chat.history" else orig_call(method, **kw)
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 4, "method": "session/load",
            "params": {"sessionId": "main"},
        }))
        self.assertEqual(writer2.by_id(4)[0]["result"]["configOptions"][0]["id"], "model")

        page_calls = []

        def infinite_pages(method, path_params=None, body=None, query=None, timeout=None):
            if method == "chat.history":
                page_calls.append(body)
                seq = 10000 - len(page_calls)
                return {"chat_events": [ev(seq, "assistant", f"m{seq}")], "has_more": True}
            return orig_call(method, path_params, body, query, timeout)

        gw2.call_json = infinite_pages
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "session/load",
            "params": {"sessionId": "main"},
        }))
        self.assertEqual(len(page_calls), acp.MAX_HISTORY_PAGES)

        # 4. NUL in cwd fails with -32602; filtered session/list never pollutes self.titles;
        # non-dict acp-cwds.json warns to stderr.
        gw3 = FakeGW()
        gw3.sessions = [{"session_id": "other-1", "title": "Secret Other Chat", "is_thread": True}]
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as tmp:
            bad_file = Path(tmp) / "acp-cwds.json"
            bad_file.write_text('["/a"]', encoding="utf-8")
            with io.StringIO() as err_buf, redirect_stderr(err_buf):
                srv3 = acp.Server(FakeWriter().send, clock=Clock(), connect=lambda cfg: gw3,
                                  cfg={"node_id": "t", "cookies_file": ""}, cwd_file=str(bad_file))
                self.assertIn("expected JSON object", err_buf.getvalue())
            writer3 = FakeWriter()
            srv3.send = writer3.send
            srv3.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 6, "method": "session/list",
                "params": {"cwd": "/repo\x00/bad"},
            }))
            self.assertEqual(writer3.by_id(6)[0]["error"]["code"], acp.INVALID_PARAMS)
            srv3.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 7, "method": "session/list",
                "params": {"cwd": "/repo/none"},
            }))
            self.assertEqual(writer3.by_id(7)[0]["result"]["sessions"], [])
            self.assertNotIn("other-1", srv3.titles)

        # 5. Empty-text finalized assistant clears st.pending; non-hashable message_id
        # and non-int seq do not crash _full_history sorting/dedup.
        gw4 = FakeGW()
        gw4.events[None] = [ev(2, "assistant", "", status=None)]
        srv4, _, clock4, _ = make_server(gw=gw4)
        srv4.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/load", "params": {"sessionId": "main"}}))
        self.assertIn(2, srv4.sessions["main"].pending)
        gw4.events[None] = [ev(2, "assistant", "", status="completed")]
        clock4.advance(acp.IDLE_POLL)
        srv4.tick()
        self.assertNotIn(2, srv4.sessions["main"].pending)

        bad_dict_id = ev(0, "assistant", "no-seq")
        bad_dict_id["seq"] = None
        bad_dict_id["message_id"] = {"bad": 1}
        bad_seq = ev(0, "assistant", "bad-seq")
        bad_seq["seq"] = "abc"
        gw4.events[None] = [bad_seq, bad_dict_id, ev(1, "assistant", "ok")]
        srv4.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": "main"}}))
        self.assertEqual(srv4.sessions["main"].floor, 1)

    def test_resource_link_uses_platform_url2pathname(self):
        import ntpath
        with patch("muse_cli.acp.urllib.request.url2pathname", return_value="C:\\repo\\a b.txt") as mock_u2p, \
             patch("muse_cli.acp.os.path.isabs", ntpath.isabs), \
             patch("muse_cli.acp.os.stat", side_effect=FileNotFoundError("no file")):
            with self.assertRaises(acp.BadParams) as ctx:
                acp._resolve_resource_link("file:///C:/repo/a%20b.txt")
        mock_u2p.assert_called_once_with("/C:/repo/a%20b.txt")
        self.assertIn("C:\\repo\\a b.txt", str(ctx.exception))

        # UNC/authority-like paths (file:////evil.com/...) must reject as BadParams without dropping _gw.
        gw = FakeGW()
        srv, _, _, writer = make_server(gw=gw)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
            "params": {"sessionId": "main", "prompt": [{"type": "resource_link", "uri": "file:////evil.com/share/a.txt"}]},
        }))
        self.assertIsNotNone(srv._gw)
        self.assertEqual(writer.by_id(2)[0]["error"]["code"], acp.INVALID_PARAMS)


class ApprovalsAndChoicesTest(unittest.TestCase):
    def test_cancel_discards_outstanding_forms_only_in_that_session(self):
        messages = []
        srv = acp.Server(messages.append)
        main = srv._ensure_session(acp.MAIN_SESSION_ID)
        main.turn = acp._InFlightTurn(1, main.max_seq(), srv.clock() + srv.wait)
        other = srv._ensure_session("side")
        answers = []

        def record(result, error):
            answers.append(result)

        old = srv._send_client_request("elicitation/create", {}, record, main.acp_id)
        keep = srv._send_client_request("elicitation/create", {}, record, other.acp_id)
        srv.h_session_cancel({"sessionId": main.acp_id}, None)
        self.assertEqual(messages[-1]["result"]["stopReason"], "cancelled")
        self.assertEqual(set(srv._pending_client_reqs), {keep})
        srv._handle_client_response(old, {"result": {"action": "accept"}})
        self.assertEqual(answers, [])
        srv._handle_client_response(keep, {"result": {"action": "decline"}})
        self.assertEqual(answers, [{"action": "decline"}])

    def _init(self, srv, elicitation_form=True):
        caps = {"elicitation": {"form": {}}} if elicitation_form else {}
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": caps},
        }))

    def test_two_option_approval_roundtrip_routes_unknown_scope_id_and_pauses_timeout(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw, settle=2.0)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-chat", "prompt": [{"type": "text", "text": "install sshd"}]},
            }))
            writer.messages.clear()

            # session_id is a tool/agent scope id (NOT side-chat), matching live Muse behavior.
            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-1",
                "status": "pending",
                "session_id": "01a2c876-3a89-744f-b928-ce38f1db1668",
                "host": "deb.nodesource.com",
                "method": "CONNECT",
                "path": "deb.nodesource.com:443",
                "message_revision": 4,
                "request_expires_at_ms": 1_600_000,
                "decision_options": [
                    {"kind": "allow_once", "label_text": "Allow"},
                    {"kind": "deny", "label_text": "Deny"},
                ],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()

            reqs = [m for m in writer.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(reqs), 1)
            req = reqs[0]
            self.assertEqual(req["params"]["sessionId"], "side-chat")
            self.assertEqual(
                [(o["kind"], o["name"]) for o in req["params"]["options"]],
                [("allow_once", "Allow"), ("reject_once", "Deny")],
            )

            # Even past WAIT (300s), an active pending approval must prevent no-reply timeout.
            clock.advance(srv.wait + 10.0)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            # Same approval is not re-prompted on subsequent polls.
            self.assertEqual(len([m for m in writer.messages if m.get("method") == "session/request_permission"]), 1)

            # User accepts Allow -> server sends egress.approval.decide with revision.
            allow_id = req["params"]["options"][0]["optionId"]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": allow_id}},
            }))
            decides = [c for c in gw.calls if c[0] == "egress.approval.decide"]
            self.assertEqual(len(decides), 1)
            self.assertEqual(decides[0][1], {
                "approval_id": "apr-1",
                "decision": "allow_once",
                "notification_channel": "ui",
                "expected_message_revision": 4,
            })

            # Wait window refreshes after the decision so Muse gets time to finish.
            self.assertEqual(writer.by_id(1), [])
            clock.advance(srv.wait - 1.0)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])

    def test_multi_scope_approval_uses_elicitation_oneof_and_falls_back_without_cap(self):
        with patch("muse_cli.acp.time.time", return_value=2000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()

            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-scoped",
                "status": "pending",
                "action_label": "Fetch from github.com",
                "short_explanation": "Muse wants to access api.github.com",
                "display": {
                    "detail_rows": [
                        {"label": "Host", "value": "api.github.com"},
                        {"label": "Account", "value": "octocat"},
                    ],
                },
                "message_revision": 7,
                "decision_options": [
                    {"kind": "allow_once", "label_text": "Allow once"},
                    {"kind": "allow_always_scoped", "scope": "destination_domain", "label_text": "Always this domain"},
                    {"kind": "allow_always_scoped", "scope": "account", "label_text": "Always this account"},
                    {"kind": "deny", "label_text": "Deny"},
                ],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()

            elics = [m for m in writer.messages if m.get("method") == "elicitation/create"]
            self.assertEqual(len(elics), 1)
            params = elics[0]["params"]
            self.assertEqual(params["sessionId"], "main")
            self.assertEqual(params["mode"], "form")
            self.assertIn("Host: api.github.com", params["message"])
            self.assertIn("Account: octocat", params["message"])
            prop = params["requestedSchema"]["properties"]["decision"]
            self.assertEqual(len(prop["oneOf"]), 4)
            self.assertEqual(prop["oneOf"][2]["title"], "Always this account")
            self.assertIn("account", prop["oneOf"][2]["description"])

            account_const = prop["oneOf"][2]["const"]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0",
                "id": elics[0]["id"],
                "result": {"action": "accept", "content": {"decision": account_const}},
            }))
            decides = [c for c in gw.calls if c[0] == "egress.approval.decide"]
            self.assertEqual(decides[-1][1], {
                "approval_id": "apr-scoped",
                "decision": "allow_always_scoped",
                "notification_channel": "ui",
                "expected_message_revision": 7,
                "always_scope": "account",
            })

            # Without elicitation.form capability, falls back to session/request_permission.
            gw2 = FakeGW()
            srv2, _, clock2, writer2 = make_server(gw=gw2)
            self._init(srv2, elicitation_form=False)
            srv2.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer2.messages.clear()
            gw2.approvals = gw.approvals
            clock2.advance(srv2.approval_poll)
            srv2.tick()
            self.assertEqual([m for m in writer2.messages if m.get("method") == "elicitation/create"], [])
            perms = [m for m in writer2.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(perms), 1)
            self.assertEqual(len(perms[0]["params"]["options"]), 4)

    def test_expired_and_superseded_approvals_do_not_send_stale_decisions(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0) as wall:
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()

            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-exp",
                "status": "pending",
                "message_revision": 1,
                "request_expires_at_ms": 1_010_000,
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            first_req = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]

            # Approval expires before user clicks.
            wall.return_value = 1011.0
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0",
                "id": first_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": first_req["params"]["options"][0]["optionId"]}},
            }))
            self.assertEqual([c for c in gw.calls if c[0] == "egress.approval.decide"], [])

            # Superseded revision re-prompts and ignores response to the old request.
            writer.messages.clear()
            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-rev",
                "status": "pending",
                "message_revision": 2,
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            old_req = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]

            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-rev",
                "status": "pending",
                "message_revision": 3,
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            all_reqs = [m for m in writer.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(all_reqs), 2)
            # Stale response ignored.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0",
                "id": old_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": old_req["params"]["options"][0]["optionId"]}},
            }))
            self.assertEqual([c for c in gw.calls if c[0] == "egress.approval.decide"], [])

    def test_sentinel_501_backs_off_without_dropping_chat(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()
            gw.approval_fail = GatewayError(501, "sentinel unavailable")
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertIsNotNone(srv._gw)
            self.assertIsNone(srv.reconnect_at)
            calls_after_fail = len([c for c in gw.calls if c[0] == "egress.approvals"])
            self.assertEqual(calls_after_fail, 1)
            # Backed off beyond normal 5s approval_poll.
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertEqual(len([c for c in gw.calls if c[0] == "egress.approvals"]), 1)

            # Still delivers chat updates normally.
            gw.events[None] = [ev(1, "assistant", "Still online", reply_to="assistant-msg-1")]
            clock.advance(srv.idle_poll)
            srv.tick()
            self.assertEqual(
                [u["update"]["content"]["text"] for u in writer.updates("main")],
                ["Still online"],
            )

    def test_approval_arriving_at_timeout_tick_prevents_false_timeout(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "go"}]},
            }))
            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-edge",
                "status": "pending",
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.wait)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            self.assertEqual(len([m for m in writer.messages if m.get("method") == "session/request_permission"]), 1)

    def test_quick_reply_choices_sends_elicitation_and_streams_selected_text(self):
        gw = FakeGW()
        srv, _, clock, writer = make_server(gw=gw)
        self._init(srv, elicitation_form=True)
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        writer.messages.clear()

        msg_ev = ev(2, "assistant", "Continue?\n\n[[hatch_widget:w-1]]", reply_to="assistant-msg-2")
        msg_ev["payload"]["widgets"] = [{
            "kind": "option",
            "widget_id": "w-1",
            "data": {"options": ["Continue install", "Cancel"]},
        }]
        # Already-selected widget must not prompt.
        done_ev = ev(3, "assistant", "Picked?\n\n[[hatch_widget:w-done]]", reply_to="assistant-msg-3")
        done_ev["payload"]["widgets"] = [{
            "kind": "option",
            "widget_id": "w-done",
            "data": {"options": ["A", "B"]},
            "state": {"data": {"selectedText": "A"}},
        }]
        gw.events[None] = [msg_ev, done_ev]
        clock.advance(srv.idle_poll)
        srv.tick()

        elics = [m for m in writer.messages if m.get("method") == "elicitation/create"]
        self.assertEqual(len(elics), 1)
        params = elics[0]["params"]
        self.assertEqual(params["sessionId"], "main")
        self.assertEqual(params["mode"], "form")
        prop = params["requestedSchema"]["properties"]["choice"]
        self.assertEqual(
            prop["oneOf"],
            [
                {"const": "Continue install", "title": "Continue install"},
                {"const": "Cancel", "title": "Cancel"},
            ],
        )

        # Answering sends chat.stream with chosen text.
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0",
            "id": elics[0]["id"],
            "result": {"action": "accept", "content": {"choice": "Continue install"}},
        }))
        self.assertEqual(len(gw.opened), 1)
        self.assertEqual(gw.opened[0][0], "chat.stream")
        self.assertEqual(gw.opened[0][1]["items"], [{"type": "text", "text": "Continue install"}])
        self.assertNotIn("session_id", gw.opened[0][1])

        # Re-polling the same event must not re-prompt.
        writer.messages.clear()
        clock.advance(srv.idle_poll)
        srv.tick()
        self.assertEqual([m for m in writer.messages if m.get("method") == "elicitation/create"], [])

        # Without elicitation.form capability, choices do not send elicitation/create.
        gw2 = FakeGW()
        srv2, _, clock2, writer2 = make_server(gw=gw2)
        self._init(srv2, elicitation_form=False)
        srv2.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "session/load",
            "params": {"sessionId": "main", "cwd": "/repo"},
        }))
        writer2.messages.clear()
        gw2.events[None] = [msg_ev]
        clock2.advance(srv2.idle_poll)
        srv2.tick()
        self.assertEqual([m for m in writer2.messages if m.get("method") == "elicitation/create"], [])

    def test_cancelled_approval_does_not_reprompt_until_revision_changes(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()

            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-cancel",
                "status": "pending",
                "message_revision": 1,
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            req1 = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": req1["id"],
                "result": {"outcome": {"outcome": "cancelled"}},
            }))
            writer.messages.clear()

            # Same revision on next poll must NOT re-prompt.
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertEqual([m for m in writer.messages if m.get("method") == "session/request_permission"], [])

            # Revision bump DOES re-prompt.
            gw.approvals["pending_approvals"][0]["message_revision"] = 2
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertEqual(len([m for m in writer.messages if m.get("method") == "session/request_permission"]), 1)

    def test_review_edge_cases_auth_dedup_reload_choice_delete_and_malformed_frame(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "go"}]},
            }))
            writer.messages.clear()

            # AuthError in _poll_approvals during active turn fails turn without duplicate chunk.
            gw.approval_fail = AuthError("expired")
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.AUTH_ERROR)
            self.assertEqual(writer.updates("main"), [])

            # session/load replacing _SessionState while choice form is pending updates live session.
            gw.approval_fail = None
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            msg_ev = ev(2, "assistant", "Pick?\n\n[[hatch_widget:w-live]]", reply_to="assistant-msg-2")
            msg_ev["payload"]["widgets"] = [{"kind": "option", "widget_id": "w-live", "data": {"options": ["Yes"]}}]
            gw.events[None] = [msg_ev]
            writer.messages.clear()
            clock.advance(srv.idle_poll)
            srv.tick()
            choice_req = [m for m in writer.messages if m.get("method") == "elicitation/create"][0]

            # Malformed frame with non-string method is NOT treated as a client response.
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": choice_req["id"], "method": 123, "result": {"action": "cancel"}}))
            self.assertIn(choice_req["id"], srv._pending_client_reqs)

            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            live_st = srv.sessions["main"]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": choice_req["id"],
                "result": {"action": "accept", "content": {"choice": "Yes"}},
            }))
            self.assertEqual(live_st.next_poll, clock() + srv.send_poll)

            # Deleting a session removes approvals explicitly scoped to it from _approval_rows.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 4, "method": "session/load",
                "params": {"sessionId": "side-del", "cwd": "/repo"},
            }))
            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-del",
                "status": "pending",
                "session_id": "side-del",
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            self.assertIn("apr-del", srv._approval_rows)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": "session/delete",
                "params": {"sessionId": "side-del"},
            }))
            self.assertNotIn("apr-del", srv._approval_rows)

            # session/new updates _last_session_id for routing fallback.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 6, "method": "session/new",
                "params": {"cwd": "/repo"},
            }))
            new_sid = writer.by_id(6)[0]["result"]["sessionId"]
            self.assertEqual(srv._last_session_id, new_sid)

    def test_unhashable_ids_decide_retry_and_duplicate_choices(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            gws = [gw, FakeGW()]
            idx = [0]

            def connect(cfg):
                cur = gws[min(idx[0], len(gws) - 1)]
                idx[0] += 1
                return cur

            srv, _, clock, writer = make_server(connect=connect)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))

            # Unhashable client response id must not crash the actor.
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": [], "result": {}}))
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": {}, "result": {}}))

            # Duplicate choice options are deduplicated and unhashable widget_id does not crash.
            msg_ev = ev(2, "assistant", "Pick?\n\n[[hatch_widget:w-dup]]", reply_to="u-1")
            msg_ev["payload"]["widgets"] = [{
                "kind": "option",
                "widget_id": ["bad"],
                "data": {"options": ["Yes", "Yes", 123, "No"]},
            }]
            gw.events[None] = [msg_ev]
            writer.messages.clear()
            clock.advance(srv.idle_poll)
            srv.tick()
            choice_reqs = [m for m in writer.messages if m.get("method") == "elicitation/create"]
            self.assertEqual(len(choice_reqs), 1)
            one_of = choice_reqs[0]["params"]["requestedSchema"]["properties"]["choice"]["oneOf"]
            self.assertEqual([o["const"] for o in one_of], ["Yes", "No"])

            # Failed egress.approval.decide retries via _call_retry; if still failing, does NOT suppress re-prompting.
            apr = {
                "approval_id": "apr-retry",
                "status": "pending",
                "session_id": "main",
                "message_revision": 1,
                "request_expires_at_ms": 1_600_000,
                "decision_options": [{"kind": "allow_once", "label_text": "Allow"}, {"kind": "deny", "label_text": "Deny"}],
            }
            gw.approvals = {"pending_approvals": [apr]}
            gws[1].approvals = {"pending_approvals": [apr]}
            writer.messages.clear()
            clock.advance(srv.approval_poll)
            srv.tick()
            perm_req = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]

            # Unhashable optionId must not raise.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": perm_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": []}},
            }))

            # Now test retry + clear on failure: reset resolved and fail decide on both gateways.
            srv._resolved_approvals.pop("apr-retry", None)
            writer.messages.clear()
            clock.advance(srv.approval_poll)
            srv.tick()
            perm_req2 = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]

            orig_call = gw.call_json
            orig_call2 = gws[1].call_json

            def fail_decide(method, *a, **kw):
                if method == "egress.approval.decide":
                    raise RuntimeError("WS_SEND (43)")
                return orig_call(method, *a, **kw)

            def fail_decide2(method, *a, **kw):
                if method == "egress.approval.decide":
                    raise RuntimeError("WS_SEND (43)")
                return orig_call2(method, *a, **kw)

            gw.call_json = fail_decide
            gws[1].call_json = fail_decide2
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": perm_req2["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            }))
            self.assertNotIn("apr-retry", srv._resolved_approvals)

            # Next poll re-prompts because the failed decide did not suppress the approval.
            gws[1].call_json = orig_call2
            writer.messages.clear()
            clock.advance(srv.approval_poll)
            srv.tick()
            perm_req3 = [m for m in writer.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(perm_req3), 1)

    def test_decide_transient_drop_schedules_reconnect_and_reprompts(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gws = [FakeGW(), FakeGW(), FakeGW()]
            idx = [0]

            def connect(cfg):
                cur = gws[min(idx[0], len(gws) - 1)]
                idx[0] += 1
                return cur

            apr = {
                "approval_id": "apr-drop",
                "status": "pending",
                "session_id": "main",
                "message_revision": 1,
                "request_expires_at_ms": 1_600_000,
                "decision_options": [
                    {"kind": "allow_once", "label_text": "Allow"},
                    {"kind": "deny", "label_text": "Deny"},
                ],
            }
            for g in gws:
                g.approvals = {"pending_approvals": [apr]}

            srv, _, clock, writer = make_server(connect=connect)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()
            clock.advance(srv.approval_poll)
            srv.tick()
            req1 = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]

            for g in (gws[0], gws[1]):
                orig = g.call_json

                def fail_net(method, *a, _orig=orig, **kw):
                    if method == "egress.approval.decide":
                        raise CurlError("WS_SEND (43)", CurlECode.SEND_ERROR)
                    return _orig(method, *a, **kw)

                g.call_json = fail_net

            with io.StringIO() as err_buf, redirect_stderr(err_buf):
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0", "id": req1["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                }))
                self.assertIn("approval decide error (apr-drop)", err_buf.getvalue())

            self.assertIsNone(srv._gw)
            self.assertIsNotNone(srv.reconnect_at)
            self.assertEqual(srv.backoff, 2)
            self.assertNotIn("apr-drop", srv._resolved_approvals)

            writer.messages.clear()
            clock.advance(srv.backoff)
            srv.tick()
            self.assertIs(srv._gw, gws[2])
            self.assertEqual(srv.backoff, 0)
            self.assertIsNone(srv.reconnect_at)
            # Re-poll approvals shortly after reconnect and re-prompt.
            clock.advance(srv.approval_poll)
            srv.tick()
            reqs2 = [m for m in writer.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(reqs2), 1)

    def test_detail_change_without_revision_bump_invalidates_prompt_and_decision(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            gw = FakeGW()
            srv, _, clock, writer = make_server(gw=gw)
            self._init(srv, elicitation_form=True)
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/load",
                "params": {"sessionId": "main", "cwd": "/repo"},
            }))
            writer.messages.clear()

            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-detail",
                "status": "pending",
                "action_label": "Fetch resource",
                "short_explanation": "Read issue",
                "display": {"detail_rows": [{"label": "Path", "value": "/issues/1"}]},
                "message_revision": 5,
                "decision_options": [
                    {"kind": "allow_once", "label_text": "Allow"},
                    {"kind": "deny", "label_text": "Deny"},
                ],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            old_req = [m for m in writer.messages if m.get("method") == "session/request_permission"][0]
            self.assertNotIn("Path: /issues/1", old_req["params"]["toolCall"]["title"])
            self.assertEqual(
                old_req["params"]["toolCall"]["rawInput"]["details"],
                [{"label": "Path", "value": "/issues/1"}],
            )

            # Same message_revision and options, but detail row changed to /issues/2.
            gw.approvals = {"pending_approvals": [{
                "approval_id": "apr-detail",
                "status": "pending",
                "action_label": "Fetch resource",
                "short_explanation": "Read issue",
                "display": {"detail_rows": [{"label": "Path", "value": "/issues/2"}]},
                "message_revision": 5,
                "decision_options": [
                    {"kind": "allow_once", "label_text": "Allow"},
                    {"kind": "deny", "label_text": "Deny"},
                ],
            }]}
            clock.advance(srv.approval_poll)
            srv.tick()
            all_reqs = [m for m in writer.messages if m.get("method") == "session/request_permission"]
            self.assertEqual(len(all_reqs), 2)

            # Stale response to the invalidated prompt must not send a decision.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": old_req["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            }))
            self.assertEqual([c for c in gw.calls if c[0] == "egress.approval.decide"], [])

            # Direct _decide_approval call with stale review snapshot must also refuse.
            stale_row = {
                **srv._approval_rows["apr-detail"],
                "details": [{"label": "Path", "value": "/issues/1"}],
            }
            srv._decide_approval("apr-detail", stale_row, {"kind": "allow_once", "scope": None}, "main")
            self.assertEqual([c for c in gw.calls if c[0] == "egress.approval.decide"], [])


class FakeStreamGW:
    def __init__(self, script=None):
        self.script = script
        self.calls = []
        self.started = threading.Event()
        self.closed = threading.Event()
        self._emit_fn = None

    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120,
                      on_record=None):
        self.calls.append((method, body))
        self._emit_fn = on_record
        self.started.set()
        if self.script is not None:
            self.script(self)
        self.closed.wait(timeout=2.0)
        return []

    def push(self, obj):
        if self._emit_fn is not None:
            self._emit_fn(json.dumps(obj).encode("utf-8"))

    def close(self):
        self.closed.set()


class LiveStreamTest(unittest.TestCase):
    def _wait_until(self, pred, timeout=2.0):
        ev = threading.Event()
        for _ in range(int(timeout / 0.01)):
            if pred():
                return True
            ev.wait(0.01)
        return pred()

    def _make(self, stream_connect, gw=None, settle=3.0, debounce=0.5, max_wait=1800.0):
        gw = gw or FakeGW()
        writer = FakeWriter()
        clock = Clock()
        srv = acp.Server(
            writer.send,
            clock=clock,
            connect=lambda cfg: gw,
            stream_connect=stream_connect,
            cfg={"node_id": "test-node", "cookies_file": ""},
            settle=settle,
            stream_debounce=debounce,
            max_wait=max_wait,
        )
        srv.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {"elicitation": {"form": {}}}},
        }))
        writer.messages.clear()
        return srv, gw, clock, writer

    def test_agent_status_streams_deduped_thought_bullets_on_dedicated_gw(self):
        streams = []

        def connect_stream(cfg):
            s = FakeStreamGW()
            streams.append(s)
            return s

        gw = FakeGW()
        srv, gw, clock, writer = self._make(connect_stream, gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "check"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            # Stream uses its own Gateway and scopes chat.subscribe to side-1.
            self.assertIsNot(streams[0], gw)
            self.assertEqual(
                streams[0].calls[0],
                ("chat.subscribe", {"capabilities": ["chat_cancel", "delta_stream"], "session_id": "side-1"}),
            )

            def send_status(code, text):
                streams[0].push({
                    "event": "agent.status",
                    "payload": {
                        "activity_code": code,
                        "activity_text": text,
                        "session_id": "side-1",
                        "is_thread": True,
                    },
                })

            send_status("online", "online")
            send_status("working", "is working")
            send_status("working", "Reviewing logs")
            send_status("working", "Reviewing logs")
            send_status("working", "Editing MEMORY.md")
            send_status("responding", "is responding")

            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 6))
            srv.tick()
            thoughts = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_thought_chunk"
            ]
            self.assertEqual(thoughts, ["- Reviewing logs\n", "- Editing MEMORY.md\n"])
        finally:
            srv.close()
        self.assertTrue(streams[0].closed.is_set())

    def test_delta_streaming_dedups_against_history_and_fast_settles_on_task_completed(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "status?"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            s.push({
                "event": "delta.message_start",
                "payload": {"message_id": "assistant-msg-1", "message_seq": 5, "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "assistant-msg-1", "message_seq": 5, "text": "Hello ", "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "assistant-msg-1", "message_seq": 5, "text": "world", "session_id": "side-1", "is_thread": True},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()

            # Same message arrives via chat.history while still streaming -> no duplicate text.
            gw.events["side-1"] = [ev(5, "assistant", "Hello world!", reply_to="user-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "assistant-msg-1",
                    "message_seq": 5,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "assistant-msg-1", "role": "assistant", "content": [{"type": "text", "text": "Hello world!"}]}]},
                },
            })
            s.push({
                "event": "task.status",
                "payload": {"status": "completed", "active_subagent_count": 0, "session_id": "side-1", "is_thread": True},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Hello world!")
            # Fast-settled immediately without waiting for srv.settle (3.0s).
            self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})
        finally:
            srv.close()

    def test_delta_done_before_history_reconciles_and_emits_tail_only(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-2", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "m-9", "message_seq": 9, "text": "Part 1", "session_id": "side-2", "is_thread": True},
            })
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-9",
                    "message_seq": 9,
                    "session_id": "side-2",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-9", "role": "assistant", "content": [{"type": "text", "text": "Part 1 + 2"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()
            before_history = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-2")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(before_history, "Part 1 + 2")

            # History returns the same completed seq afterwards -> ignored.
            gw.events["side-2"] = [ev(9, "assistant", "Part 1 + 2", reply_to="u-1", session_id="side-2")]
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-2")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Part 1 + 2")
        finally:
            srv.close()

    def test_poll_draft_before_delta_stream_does_not_duplicate_prefix_or_final(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "watch?"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # chat.history poll sees a 1-char draft before delta.text_append arrives.
            gw.events["side-1"] = [ev(5, "assistant", "Yo", status=None, reply_to="user-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            # delta stream then delivers the full message from the beginning + done.
            s.push({
                "event": "delta.message_start",
                "payload": {"message_id": "m-5", "message_seq": 5, "seq": 1, "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "m-5", "message_seq": 5, "seq": 2, "text": "Yo", "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "m-5", "message_seq": 5, "seq": 3, "text": ", let's watch!", "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-5",
                    "message_seq": 5,
                    "seq": 4,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-5", "role": "assistant", "content": [{"type": "text", "text": "Yo, let's watch!"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 4))
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Yo, let's watch!")
        finally:
            srv.close()

    def test_delta_stream_restart_and_duplicate_chunk_seq_dedup(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "watch?"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Stream emits 1 token, then status, then restarts with message_start and replays from start.
            s.push({"event": "delta.message_start", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 1, "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 2, "text": "Yo", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "agent.status", "payload": {"activity_code": "working", "activity_text": "Searching memory", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.message_start", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 1, "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 2, "text": "Yo", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 3, "text": ", watch!", "session_id": "side-1", "is_thread": True}})
            # Exact duplicate chunk seq replayed.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 3, "text": ", watch!", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-5",
                    "message_seq": 5,
                    "seq": 4,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-5", "role": "assistant", "content": [{"type": "text", "text": "Yo, watch!"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 8))
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Yo, watch!")
        finally:
            srv.close()

    def test_delta_stream_lower_chunk_seq_resets_without_message_start(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 2, "text": "Yo", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 3, "text": ", ", "session_id": "side-1", "is_thread": True}})
            # Stream restarts from seq 2 without delta.message_start.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 2, "text": "Yo", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 3, "text": ", ", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 4, "text": "done!", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-6",
                    "message_seq": 6,
                    "seq": 5,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-6", "role": "assistant", "content": [{"type": "text", "text": "Yo, done!"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 6))
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Yo, done!")
        finally:
            srv.close()

    def test_delta_tail_avoids_full_reemit_when_prev_ends_with_full(self):
        self.assertEqual(acp._delta_tail("YoYo, watch!", "Yo, watch!"), "")
        self.assertEqual(acp._delta_tail("Yo", "Yo, watch!"), ", watch!")
        self.assertEqual(acp._delta_tail("Helo", "Hello!"), "Hello!")
        self.assertEqual(acp._delta_tail("", "Hello!"), "Hello!")
        self.assertEqual(acp._delta_tail("Hello!", ""), "")

    def test_late_delta_after_message_done_is_ignored_and_final_cleans_delta_state(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-7", "message_seq": 7, "seq": 2, "text": "Hello", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-7",
                    "message_seq": 7,
                    "seq": 3,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-7", "role": "assistant", "content": [{"type": "text", "text": "Hello!"}]}]},
                },
            })
            # Late delta after message_done (before chat.history clears pending) must be ignored.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-7", "message_seq": 7, "seq": 4, "text": " stale", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()

            # chat.history confirms final -> no duplicate text, and delta tracking dicts are cleaned.
            gw.events["side-1"] = [ev(7, "assistant", "Hello!", reply_to="u-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Hello!")
            st = srv.sessions["side-1"]
            self.assertEqual(st.delta_texts, {})
            self.assertEqual(st.delta_seqs, {})
            self.assertEqual(st.text_sealed, set())
        finally:
            srv.close()

    def test_session_load_during_active_draft_preserves_delta_buffer(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-8", "message_seq": 8, "seq": 2, "text": "Hello,", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()

            # session/load while seq=8 is still an in-flight draft in chat.history (st.floor == 8).
            gw.events["side-1"] = [ev(8, "assistant", "Hello,", status=None, reply_to="u-1", session_id="side-1")]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/load",
                "params": {"sessionId": "side-1", "cwd": "/repo"},
            }))
            self.assertIn("result", writer.by_id(2)[0])

            # Next delta chunk must continue streaming live instead of stalling.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-8", "message_seq": 8, "seq": 3, "text": " world", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()

            chunks = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            ]
            self.assertEqual(chunks[-1], " world")
        finally:
            srv.close()

    def test_task_subagents_and_service_notice_emit_thought_bullets(self):
        streams = []
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]))
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "run"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            s.push({
                "event": "task.status",
                "payload": {"status": "weird_future_state", "active_subagent_count": 2, "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "task.status",
                "payload": {"status": "running", "active_subagent_count": 2, "session_id": "side-1", "is_thread": True},
            })
            s.push({
                "event": "service.notice",
                "payload": {"code": 1012, "message": "The service is restarting for an update."},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()
            thoughts = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_thought_chunk"
            ]
            self.assertEqual(
                thoughts,
                ["- Active subagents: 2\n", "- Service notice (1012): The service is restarting for an update.\n"],
            )
            self.assertEqual(writer.by_id(1), [])
        finally:
            srv.close()

    def test_approvals_snapshot_pushes_immediately_and_routes_by_thread_id(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            streams = []
            srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]))
            try:
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "session/load",
                    "params": {"sessionId": "side-a", "cwd": "/repo"},
                }))
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0", "id": 2, "method": "session/load",
                    "params": {"sessionId": "side-b", "cwd": "/repo"},
                }))
                self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
                writer.messages.clear()
                streams[0].push({
                    "event": "approvals.snapshot",
                    "payload": {
                        "emitted_at_ms": 1000000,
                        "pending_approvals": [{
                            "approval_id": "apr-push",
                            "status": "pending",
                            "message_revision": 1,
                            "scope": {
                                "session_scope_id": "tool-scope-999",
                                "thread_id": "side-b",
                            },
                            "decision_options": [
                                {"kind": "allow_once", "label_text": "Allow"},
                                {"kind": "deny", "label_text": "Deny"},
                            ],
                        }],
                    },
                })
                self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
                srv.tick()
                perms = [m for m in writer.messages if m.get("method") == "session/request_permission"]
                self.assertEqual(len(perms), 1)
                self.assertEqual(perms[0]["params"]["sessionId"], "side-b")
            finally:
                srv.close()

    def test_approvals_snapshot_ignores_unloaded_thread_id(self):
        with patch("muse_cli.acp.time.time", return_value=1000.0):
            streams = []
            srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]))
            try:
                srv.handle_line(json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "session/load",
                    "params": {"sessionId": "side-a", "cwd": "/repo"},
                }))
                self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
                writer.messages.clear()
                streams[0].push({
                    "event": "approvals.snapshot",
                    "payload": {
                        "emitted_at_ms": 1000000,
                        "pending_approvals": [
                            {
                                "approval_id": "apr-other",
                                "status": "pending",
                                "message_revision": 1,
                                "scope": {
                                    "session_scope_id": "tool-scope-1",
                                    "thread_id": "unloaded-thread",
                                },
                                "decision_options": [
                                    {"kind": "allow_once", "label_text": "Allow"},
                                    {"kind": "deny", "label_text": "Deny"},
                                ],
                            },
                            {
                                "approval_id": "apr-loaded",
                                "status": "pending",
                                "message_revision": 1,
                                "scope": {
                                    "session_scope_id": "tool-scope-2",
                                    "thread_id": "side-a",
                                },
                                "decision_options": [
                                    {"kind": "allow_once", "label_text": "Allow"},
                                    {"kind": "deny", "label_text": "Deny"},
                                ],
                            },
                        ],
                    },
                })
                self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
                srv.tick()
                perms = [m for m in writer.messages if m.get("method") == "session/request_permission"]
                self.assertEqual(len(perms), 1)
                self.assertEqual(perms[0]["params"]["sessionId"], "side-a")
                self.assertEqual(perms[0]["params"]["toolCall"]["toolCallId"], "approval-apr-loaded")
            finally:
                srv.close()

    def test_inactivity_timeout_extends_on_live_status_up_to_max_wait(self):
        streams = []
        srv, gw, clock, writer = self._make(
            lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]),
            max_wait=450.0,
        )
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "long"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            # At t+250s, a live step pushes deadline to min(t+450, t+550) = t+450.
            clock.advance(250.0)
            streams[0].push({
                "event": "agent.status",
                "payload": {"activity_code": "working", "activity_text": "Building", "session_id": "side-1", "is_thread": True},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            # Past original 300s wait -> still alive.
            clock.advance(100.0)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            # Past hard max_wait (450s) -> times out cleanly.
            clock.advance(105.0)
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.TIMEOUT_ERROR)
        finally:
            srv.close()

    def test_stream_pins_to_active_turn_and_debounces_idle_switches(self):
        streams = []
        srv, gw, clock, writer = self._make(
            lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]),
            debounce=0.5,
        )
        try:
            # Startup multi-tab restore: rapid session/load calls while idle -> only 1 initial stream,
            # then 1 debounced switch after 0.5s to the last loaded tab.
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/load", "params": {"sessionId": "main", "cwd": "/r"}}))
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": "s1", "cwd": "/r"}}))
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/load", "params": {"sessionId": "s2", "cwd": "/r"}}))
            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "session/load", "params": {"sessionId": "s3", "cwd": "/r"}}))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            self.assertEqual(streams[0].calls[0][1], {"capabilities": ["chat_cancel", "delta_stream"]})
            clock.advance(0.49)
            srv.tick()
            self.assertEqual(len(streams), 1)
            clock.advance(0.02)
            srv.tick()
            self.assertTrue(self._wait_until(lambda: len(streams) == 2 and streams[1].started.is_set()))
            self.assertEqual(streams[1].calls[0][1]["session_id"], "s3")

            # Prompt on s1 switches immediately; peeking at s2 via session/load MUST NOT cut off s1.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": "session/prompt",
                "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "work"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 3 and streams[2].started.is_set()))
            self.assertEqual(streams[2].calls[0][1]["session_id"], "s1")

            srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "session/load", "params": {"sessionId": "s2", "cwd": "/r"}}))
            clock.advance(1.0)
            srv.tick()
            self.assertEqual(len(streams), 3)
            self.assertFalse(streams[2].closed.is_set())
        finally:
            srv.close()

    def test_stream_auth_error_stops_permanently_and_fails_active_turn(self):
        attempts = []

        def connect_auth_fail(cfg):
            attempts.append(1)
            raise AuthError("expired token")

        srv, gw, clock, writer = self._make(connect_auth_fail)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.AUTH_ERROR)
            # Subsequent prompts do not restart a permanently auth-failed stream unless re-auth.
            self.assertEqual(len(attempts), 1)
            self.assertTrue(srv._stream._auth_failed)
        finally:
            srv.close()

    def test_stream_backoff_escalates_on_drop_after_connect_and_resets_after_record(self):
        events = []

        class FlakyStreamGW:
            def __init__(self, emit_record=False):
                self.emit_record = emit_record
                self.closed = threading.Event()

            def subscribe_raw(self, method, on_record=None, **kwargs):
                if self.emit_record and on_record is not None:
                    on_record(json.dumps({"event": "model_lock.updated", "payload": {}}).encode("utf-8"))
                # Drop immediately after connecting (or emitting one record).
                return []

            def close(self):
                self.closed.set()

        calls = []

        def connect(cfg):
            idx = len(calls)
            calls.append(idx)
            return FlakyStreamGW(emit_record=(idx == 2))

        worker = acp._StreamWorker("main", None, 1, lambda: {}, connect, events.append)
        waits = []
        orig_wait = worker.stop_ev.wait

        def fake_wait(t):
            waits.append(t)
            if len(waits) >= 4:
                worker.stop_ev.set()
            return worker.stop_ev.is_set()

        worker.stop_ev.wait = fake_wait
        worker._run()
        # Drop #0 -> 2, Drop #1 -> 4, Record + Drop #2 -> reset then 2, Drop #3 -> 4.
        self.assertEqual(waits, [2, 4, 2, 4])

    def test_main_chat_deltas_and_choices_survive_history_reconciliation(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "main", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            self.assertEqual(s.calls[0][1], {"capabilities": ["chat_cancel", "delta_stream"]})
            s.push({
                "event": "delta.text_append",
                "payload": {"message_id": "uuid-real-7", "message_seq": 7, "text": "Pick one", "is_thread": False},
            })
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "uuid-real-7",
                    "message_seq": 7,
                    "is_thread": False,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "uuid-real-7", "role": "assistant", "content": [{"type": "text", "text": "Pick one?\n\n[[hatch_widget:w-7]]"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()

            # Slow backup approval poll while stream is connected.
            self.assertGreaterEqual(srv._approval_interval(), 30.0)

            # History arrives with choices widget (stripped by bridge.to_message) ->
            # no duplicate text AND choices still elicit!
            h_ev = ev(7, "assistant", "Pick one?\n\n[[hatch_widget:w-7]]", reply_to="u-1")
            h_ev["payload"]["widgets"] = [{"kind": "option", "widget_id": "w-7", "data": {"options": ["A", "B"]}}]
            gw.events[None] = [h_ev]
            clock.advance(srv.send_poll)
            srv.tick()
            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("main")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Pick one?\n\n[[hatch_widget:w-7]]")
            elics = [m for m in writer.messages if m.get("method") == "elicitation/create"]
            self.assertEqual(len(elics), 1)
        finally:
            srv.close()

    def test_history_final_first_seals_against_late_delta_and_empty_delta_done_falls_back(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Case 1: chat.history final arrives first -> late delta.text_append & delta.message_done
            # (with different raw widget text) must not re-emit text.
            gw.events["side-1"] = [ev(10, "assistant", "Done first", reply_to="u-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            s.push({"event": "delta.text_append", "payload": {"message_id": "m-10", "message_seq": 10, "text": "Done first", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-10", "message_seq": 10, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-10", "role": "assistant", "content": [{"type": "text", "text": "Done first\n\n[[hatch_widget:w-10]]"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()

            # Case 2: empty delta.message_done (no transcript, no prior append) does NOT seal ->
            # chat.history final still delivers text as fallback.
            s.push({
                "event": "delta.message_done",
                "payload": {"message_id": "m-11", "message_seq": 11, "session_id": "side-1", "is_thread": True, "status": "completed"},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertNotIn(11, srv.sessions["side-1"].text_sealed)

            gw.events["side-1"].append(ev(11, "assistant", "Fallback text", reply_to="u-1", session_id="side-1"))
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Done firstFallback text")
        finally:
            srv.close()

    def test_connected_stream_suppresses_poll_drafts_but_keeps_commentary_and_disconnect_fallback(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertTrue(srv._stream_active_for("side-1"))

            # While stream is connected for side-1: non-commentary poll draft is suppressed
            # (and mutable poll drafts are buffered until final); commentary stays pending.
            commentary = ev(12, "assistant", "Thinking...", status=None, reply_to="u-1", commentary=True, session_id="side-1")
            draft = ev(13, "assistant", "Draft from poll", status=None, reply_to="u-1", session_id="side-1")
            gw.events["side-1"] = [commentary, draft]
            clock.advance(srv.send_poll)
            srv.tick()

            msg_chunks = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            ]
            thought_chunks = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_thought_chunk"
            ]
            self.assertEqual(msg_chunks, [])
            self.assertEqual(thought_chunks, [])
            self.assertIn(12, srv.sessions["side-1"].pending)
            self.assertNotIn(13, srv.sessions["side-1"].pending)

            # Once stream disconnects, poll fallback tracks seq 13 pending (buffered until final).
            srv._stream.connected = False
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertIn(13, srv.sessions["side-1"].pending)
            self.assertEqual(
                [
                    u["update"]["content"]["text"]
                    for u in writer.updates("side-1")
                    if u["update"]["sessionUpdate"] == "agent_message_chunk"
                ],
                [],
            )

            # Empty delta.message_done after a poll-only draft must NOT seal seq,
            # so chat.history final still delivers the full final text.
            streams[0].push({
                "event": "delta.message_done",
                "payload": {"message_id": "m-13", "message_seq": 13, "session_id": "side-1", "is_thread": True, "status": "completed"},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertNotIn(13, srv.sessions["side-1"].text_sealed)

            gw.events["side-1"] = [
                ev(12, "assistant", "Thinking...", status="completed", reply_to="u-1", commentary=True, session_id="side-1"),
                ev(13, "assistant", "Draft from poll + tail", reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()
            all_thought = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_thought_chunk"
            )
            all_msg = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(all_thought, "Thinking...")
            self.assertEqual(all_msg, "Draft from poll + tail")
        finally:
            srv.close()

    def test_sealed_seq_ignores_duplicate_delta_start_and_done_and_midstream_drop_falls_back(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Sealed seq=20 ignores duplicate delta.message_start and duplicate delta.message_done.
            s.push({"event": "delta.message_done", "payload": {"message_id": "m-20", "message_seq": 20, "session_id": "side-1", "is_thread": True, "status": "completed", "transcript": {"messages": [{"id": "m-20", "role": "assistant", "content": [{"type": "text", "text": "Sealed"}]}]}}})
            s.push({"event": "delta.message_start", "payload": {"message_id": "m-20", "message_seq": 20, "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.message_done", "payload": {"message_id": "m-20", "message_seq": 20, "session_id": "side-1", "is_thread": True, "status": "completed", "transcript": {"messages": [{"id": "m-20", "role": "assistant", "content": [{"type": "text", "text": "Different"}]}]}}})

            # Mid-message stream drop on seq=21 (never sealed): chat.history final completes the tail.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-21", "message_seq": 21, "text": "Half", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 4))
            srv.tick()

            gw.events["side-1"] = [ev(21, "assistant", "Half + rest", reply_to="u-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "SealedHalf + rest")
        finally:
            srv.close()

    def test_delta_done_keeps_full_text_and_clears_stale_task_completed(self):
        streams = []
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]))
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            # Early stale task.status=completed followed by new working status + delta.message_done
            # must NOT fast-settle immediately.
            s.push({"event": "task.status", "payload": {"status": "completed", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "agent.status", "payload": {"activity_code": "working", "activity_text": "Starting step 2", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_seq": 3,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "real-uuid-3", "role": "assistant", "content": [{"type": "text", "text": "Done part"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Done part")
        finally:
            srv.close()

    def test_session_load_preserves_draft_texts_for_still_pending_seq(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            streams[0].push({
                "event": "delta.text_append",
                "payload": {"message_id": "m-5", "message_seq": 5, "text": "Hello world", "session_id": "side-1", "is_thread": True},
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()

            # Reload while history still has seq 5 pending (display_text_ready=False).
            gw.events["side-1"] = [
                ev(5, "assistant", "Hello world", status="completed", session_id="side-1", display_text_ready=False),
            ]
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/load",
                "params": {"sessionId": "side-1", "cwd": "/repo"},
            }))
            self.assertEqual(srv.sessions["side-1"].draft_texts.get(5), "Hello world")
            self.assertEqual(srv.sessions["side-1"].delta_msg_ids.get(5), "m-5")

            # Once history finalizes seq 5, only the unseen tail is emitted.
            gw.events["side-1"] = [
                ev(5, "assistant", "Hello world!", status="completed", session_id="side-1", display_text_ready=True),
            ]
            clock.advance(srv.send_poll)
            srv.tick()
            chunks = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            ]
            self.assertEqual(chunks, ["Hello world", "!"])
        finally:
            srv.close()

    def test_resolve_stream_session_does_not_misroute_unloaded_sessions(self):
        srv, gw, clock, writer = self._make(lambda cfg: FakeStreamGW())
        try:
            srv.sessions["side-1"] = acp._SessionState("side-1", "side-1")
            self.assertIsNone(srv._resolve_stream_session("side-1", {"is_thread": False, "session_id": "main-uuid"}))
            self.assertIsNone(srv._resolve_stream_session("side-1", {"is_thread": True, "session_id": "side-other"}))
            self.assertIs(
                srv._resolve_stream_session("side-1", {"is_thread": True, "session_id": "side-1"}),
                srv.sessions["side-1"],
            )
            srv.sessions["main"] = acp._SessionState("main", None)
            self.assertIs(
                srv._resolve_stream_session("side-1", {"is_thread": False, "session_id": "main-uuid"}),
                srv.sessions["main"],
            )
        finally:
            srv.close()

    def test_apply_events_clears_draft_state_when_pending_becomes_non_message(self):
        srv, gw, clock, writer = self._make(lambda cfg: FakeStreamGW())
        try:
            st = acp._SessionState("side-1", "side-1")
            st.pending[7] = ""
            st.draft_texts[7] = "stale"
            st.delta_msg_ids[7] = "mid-7"
            srv._apply_events(st, [{"event_name": "system.note", "seq": 7, "payload": {}}], 1000.0)
            self.assertEqual(st.pending, {})
            self.assertEqual(st.draft_texts, {})
            self.assertEqual(st.delta_msg_ids, {})
            self.assertEqual(st.floor, 7)
        finally:
            srv.close()

    def test_delta_message_done_commentary_does_not_set_reply_seq_or_block_inactivity(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(
            lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]),
            gw=gw,
            max_wait=900.0,
        )
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "check"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Ordering (a): history finalizes commentary seq=5 first, then delta.message_done arrives.
            gw.events["side-1"] = [
                ev(5, "assistant", "Let me check...", status="completed", reply_to="u-1", commentary=True, session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.last_reply_seq, 0)

            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-5",
                    "message_seq": 5,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-5", "role": "assistant", "content": [{"type": "text", "text": "Let me check..."}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.last_reply_seq, 0)
            self.assertEqual(srv.sessions["side-1"].turn.delta_done_seq, 5)

            # Advancing past settle must NOT complete session/prompt.
            clock.advance(srv.settle + 1.0)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])

            # Subsequent task.status=running extends deadline because last_reply_seq is still 0.
            before_dl = srv.sessions["side-1"].turn.deadline
            clock.advance(100.0)
            s.push({"event": "task.status", "payload": {"status": "running", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertGreater(srv.sessions["side-1"].turn.deadline, before_dl)

            # Ordering (b): delta.message_done arrives BEFORE history for commentary seq=6,
            # followed by task.status=completed then task.status=running and commentary history.
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-6",
                    "message_seq": 6,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-6", "role": "assistant", "content": [{"type": "text", "text": "Still working..."}]}]},
                },
            })
            s.push({"event": "task.status", "payload": {"status": "completed", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            self.assertEqual(srv.sessions["side-1"].turn.last_reply_seq, 0)

            s.push({"event": "task.status", "payload": {"status": "running", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            gw.events["side-1"].append(
                ev(6, "assistant", "Still working...", status="completed", reply_to="u-1", commentary=True, session_id="side-1"),
            )
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.last_reply_seq, 0)
            clock.advance(srv.settle + 1.0)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])

            # Real reply seq=7: delta.message_done + task.status=completed arrive before history,
            # turn waits until authoritative history confirms reply, then fast-settles immediately.
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-7",
                    "message_seq": 7,
                    "session_id": "side-1",
                    "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-7", "role": "assistant", "content": [{"type": "text", "text": "All done"}]}]},
                },
            })
            s.push({"event": "task.status", "payload": {"status": "completed", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()
            self.assertEqual(writer.by_id(1), [])

            gw.events["side-1"].append(ev(7, "assistant", "All done", reply_to="u-1", session_id="side-1"))
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})
        finally:
            srv.close()

    def test_delta_tail_whitespace_normalization_and_unsealed_history_fallback(self):
        self.assertEqual(acp._delta_tail("Hello\n", "Hello"), "")
        self.assertEqual(acp._delta_tail("  Hello\n", "Hello"), "")
        self.assertEqual(acp._delta_tail("  Hello\n", "Hello\nworld"), "world")
        self.assertEqual(acp._delta_tail("Hello\n", "Hello\nworld"), "world")
        self.assertEqual(acp._delta_tail("  ", "Hello"), "Hello")
        self.assertEqual(acp._delta_tail("\t", "  "), "")
        self.assertEqual(acp._delta_tail("Hello", "   "), "")
        self.assertEqual(acp._delta_tail("  YoYo, watch!\n", "Yo, watch!"), "")
        self.assertEqual(acp._delta_tail("Helo", "Hello!"), "Hello!")

        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Unsealed stream emits trailing newline; history final strips it -> no duplicate text.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "text": "Hello\n", "session_id": "side-1", "is_thread": True}})
            # Unsealed stream emits leading+trailing whitespace; history final adds suffix -> tail only.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "text": "  Alpha\n", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 2))
            srv.tick()

            gw.events["side-1"] = [
                ev(5, "assistant", "Hello\n", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "  Alpha\nBeta", reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            by_mid = {}
            for u in writer.updates("side-1"):
                upd = u["update"]
                if upd["sessionUpdate"] == "agent_message_chunk":
                    by_mid[upd["messageId"]] = by_mid.get(upd["messageId"], "") + upd["content"]["text"]
            self.assertEqual(by_mid["m-5"], "Hello\n")
            self.assertEqual(by_mid["m-6"], "  Alpha\nBeta")
        finally:
            srv.close()

    def test_polling_deadline_extensions_clamped_to_hard_deadline(self):
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: FakeStreamGW(), gw=gw, max_wait=450.0)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "long"}]},
            }))
            start = clock()
            hard = start + 450.0

            # Commentary draft + final near max_wait must never exceed hard_deadline.
            clock.advance(250.0)
            gw.events["side-1"] = [
                ev(5, "assistant", "Working...", status=None, reply_to="u-1", commentary=True, session_id="side-1"),
            ]
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.deadline, hard)

            clock.advance(190.0)  # t + 440s
            gw.events["side-1"] = [
                ev(5, "assistant", "Working done", status="completed", reply_to="u-1", commentary=True, session_id="side-1"),
            ]
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.deadline, hard)

            # Non-commentary draft update at t + 449s (with settle=3.0) must clamp to hard_deadline.
            clock.advance(9.0)  # t + 449s
            gw.events["side-1"].append(
                ev(6, "assistant", "Almost...", status=None, reply_to="u-1", session_id="side-1"),
            )
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.deadline, hard)

            # Past hard_deadline -> times out cleanly.
            clock.advance(2.0)  # t + 451s
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.TIMEOUT_ERROR)

            # Final reply arriving near hard_deadline also clamps settle deadline to hard_deadline.
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "long-2"}]},
            }))
            hard2 = clock() + 450.0
            clock.advance(449.0)
            gw.events["side-1"].append(
                ev(8, "assistant", "Final answer", reply_to="u-2", session_id="side-1"),
            )
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.deadline, hard2)
        finally:
            srv.close()

    def test_sealed_history_final_emits_enriched_links_without_duplicating_equal_or_widget_text(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "show lamp"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # A1: Product card enrichment (display_text_ready: false -> true adds markdown link).
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "text": "See product", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-5", "message_seq": 5, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-5", "role": "assistant", "content": [{"type": "text", "text": "See product"}]}]},
                },
            })
            # A2: Equal text (no duplicate).
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "text": "Exact match", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-6", "message_seq": 6, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-6", "role": "assistant", "content": [{"type": "text", "text": "Exact match"}]}]},
                },
            })
            # A3: Widget placeholder stripped by bridge.to_message (no duplicate).
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-7", "message_seq": 7, "text": "Pick one?\n\n[[hatch_widget:w-7]]", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-7", "message_seq": 7, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-7", "role": "assistant", "content": [{"type": "text", "text": "Pick one?\n\n[[hatch_widget:w-7]]"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 6))
            srv.tick()

            # History first delivers display_text_ready=False for seq=5.
            gw.events["side-1"] = [
                ev(5, "assistant", "See product", reply_to="u-1", session_id="side-1", display_text_ready=False),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            # Then display_text_ready=True arrives with enriched link, plus seq=6 equal & seq=7 widget.
            w_ev = ev(7, "assistant", "Pick one?\n\n[[hatch_widget:w-7]]", reply_to="u-1", session_id="side-1")
            w_ev["payload"]["widgets"] = [{"kind": "option", "widget_id": "w-7", "data": {"options": ["A", "B"]}}]
            gw.events["side-1"] = [
                ev(5, "assistant", "See [Lamp](https://shop/lamp)", reply_to="u-1", session_id="side-1", display_text_ready=True),
                ev(6, "assistant", "Exact match", reply_to="u-1", session_id="side-1"),
                w_ev,
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            by_mid = {}
            for u in writer.updates("side-1"):
                upd = u["update"]
                if upd["sessionUpdate"] == "agent_message_chunk":
                    by_mid[upd["messageId"]] = by_mid.get(upd["messageId"], "") + upd["content"]["text"]
            self.assertEqual(by_mid["m-5"], "See product\n\nSee [Lamp](https://shop/lamp)")
            self.assertEqual(by_mid["m-6"], "Exact match")
            self.assertEqual(by_mid["m-7"], "Pick one?\n\n[[hatch_widget:w-7]]")
        finally:
            srv.close()

    def test_delta_done_without_transcript_after_missing_chunk_falls_back_to_history(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # seq=5: missing middle chunk + message_done with no transcript.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 1, "text": "Hello ", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 3, "text": "!", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.message_done", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 4, "session_id": "side-1", "is_thread": True, "status": "completed"}})

            # seq=6: missing middle chunk + message_done with mismatched transcript id.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 1, "text": "Foo ", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 3, "text": "!", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-6", "message_seq": 6, "seq": 4, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "wrong-id", "role": "assistant", "content": [{"type": "text", "text": "Foo bar!"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 6))
            srv.tick()
            self.assertNotIn(5, srv.sessions["side-1"].text_sealed)
            self.assertNotIn(6, srv.sessions["side-1"].text_sealed)

            gw.events["side-1"] = [
                ev(5, "assistant", "Hello world!", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "Foo bar!", reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            by_mid = {}
            for u in writer.updates("side-1"):
                upd = u["update"]
                if upd["sessionUpdate"] == "agent_message_chunk":
                    by_mid[upd["messageId"]] = by_mid.get(upd["messageId"], "") + upd["content"]["text"]
            self.assertIn("Hello world!", by_mid["m-5"])
            self.assertIn("Foo bar!", by_mid["m-6"])
        finally:
            srv.close()

    def test_streaming_second_message_after_final_reply_extends_settle_until_final(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(
            lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]),
            gw=gw,
            settle=3.0,
        )
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertTrue(srv._stream_active_for("side-1"))

            # First reply seq=5 arrives final in chat.history.
            gw.events["side-1"] = [ev(5, "assistant", "First reply", reply_to="u-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].turn.last_reply_seq, 5)

            # Second message seq=6 streams message_start + 8 text_append chunks 1s apart (> settle=3.0).
            s.push({"event": "delta.message_start", "payload": {"message_id": "m-6", "message_seq": 6, "seq": 1, "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertEqual(writer.by_id(1), [])

            draft_acc = ""
            for i in range(8):
                chunk = f"part{i} "
                draft_acc += chunk
                clock.advance(1.0)
                s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "seq": i + 2, "text": chunk, "session_id": "side-1", "is_thread": True}})
                gw.events["side-1"] = [
                    ev(5, "assistant", "First reply", reply_to="u-1", session_id="side-1"),
                    ev(6, "assistant", draft_acc, status=None, reply_to="u-1", session_id="side-1"),
                ]
                self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
                srv.tick()
                self.assertEqual(writer.by_id(1), [], f"turn ended early at chunk {i}")

            # Finalize seq=6 in history; turn stays open until settle passes.
            gw.events["side-1"] = [
                ev(5, "assistant", "First reply", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", draft_acc, reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            clock.advance(srv.settle - 0.1)
            srv.tick()
            self.assertEqual(writer.by_id(1), [])
            clock.advance(0.2)
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["result"], {"stopReason": "end_turn"})
        finally:
            srv.close()

    def test_connected_silent_stream_with_growing_poll_drafts_extends_deadline_and_unchanged_times_out(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(
            lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]),
            gw=gw,
            settle=3.0,
            max_wait=60.0,
        )
        srv.wait = 5.0
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertTrue(srv._stream_active_for("side-1"))

            # Stream stays connected but silent while poll drafts grow every 1s past wait=5.0.
            text = ""
            for i in range(10):
                text += f"w{i} "
                gw.events["side-1"] = [ev(5, "assistant", text, status=None, reply_to="u-1", session_id="side-1")]
                clock.advance(1.0)
                srv.tick()
                self.assertEqual(writer.by_id(1), [], f"timed out while draft grew at step {i}")
                self.assertNotIn(5, srv.sessions["side-1"].pending)

            # Once drafts stop changing, turn times out cleanly after settle passes.
            clock.advance(srv.settle + 0.5)
            srv.tick()
            self.assertEqual(writer.by_id(1)[0]["error"]["code"], acp.TIMEOUT_ERROR)
        finally:
            srv.close()

    def test_fast_settle_waits_for_newest_message_history_final(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "multi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # seq=5 is confirmed final in history; seq=6 finishes streaming deltas but is still display_text_ready=False.
            gw.events["side-1"] = [
                ev(5, "assistant", "First reply", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "See product", reply_to="u-1", session_id="side-1", display_text_ready=False),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            s.push({"event": "delta.text_append", "payload": {"message_id": "m-6", "message_seq": 6, "text": "See product", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-6", "message_seq": 6, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-6", "role": "assistant", "content": [{"type": "text", "text": "See product"}]}]},
                },
            })
            s.push({"event": "task.status", "payload": {"status": "completed", "session_id": "side-1", "is_thread": True}})
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()

            # Must NOT fast-settle while seq=6 is still awaiting authoritative history finalization.
            self.assertEqual(writer.by_id(1), [])

            # Once seq=6 becomes display_text_ready=True in history, emit enriched text + fast-settle.
            gw.events["side-1"] = [
                ev(5, "assistant", "First reply", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "See [Lamp](https://shop/lamp)", reply_to="u-1", session_id="side-1", display_text_ready=True),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            self.assertEqual(writer.by_id(1)[0]["result"]["stopReason"], "end_turn")
            by_mid = {}
            for u in writer.updates("side-1"):
                upd = u["update"]
                if upd["sessionUpdate"] == "agent_message_chunk":
                    by_mid[upd["messageId"]] = by_mid.get(upd["messageId"], "") + upd["content"]["text"]
            self.assertEqual(by_mid["m-6"], "See product\n\nSee [Lamp](https://shop/lamp)")
        finally:
            srv.close()

    def test_suppressed_poll_draft_final_still_delivers_after_higher_seq_advances_floor(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "go"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 1))
            srv.tick()
            self.assertTrue(srv._stream_active_for("side-1"))

            # Connected stream missed delta.message_start for seq=5; poll records it only in stream_poll_drafts.
            # Meanwhile seq=6 finalizes first and advances st.floor to 6.
            gw.events["side-1"] = [
                ev(5, "assistant", "Draft five", status=None, reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "Final six", reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()
            self.assertEqual(srv.sessions["side-1"].floor, 6)
            self.assertNotIn(5, srv.sessions["side-1"].pending)
            self.assertIn(5, srv.sessions["side-1"].stream_poll_drafts)

            # When seq=5 later finalizes, freshness must include stream_poll_drafts so it is not dropped.
            gw.events["side-1"] = [
                ev(5, "assistant", "Final five", reply_to="u-1", session_id="side-1"),
                ev(6, "assistant", "Final six", reply_to="u-1", session_id="side-1"),
            ]
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = [
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            ]
            self.assertEqual(chunks, ["Final six", "Final five"])
        finally:
            srv.close()

    def test_delta_message_done_separates_non_prefix_transcript_correction(self):
        streams = []
        gw = FakeGW()
        srv, gw, clock, writer = self._make(lambda cfg: (streams.append(FakeStreamGW()) or streams[-1]), gw=gw)
        try:
            srv.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
                "params": {"sessionId": "side-1", "prompt": [{"type": "text", "text": "hi"}]},
            }))
            self.assertTrue(self._wait_until(lambda: len(streams) == 1 and streams[0].started.is_set()))
            s = streams[0]

            # Middle chunk lost; delta.message_done carries full transcript.
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 1, "text": "Hello ", "session_id": "side-1", "is_thread": True}})
            s.push({"event": "delta.text_append", "payload": {"message_id": "m-5", "message_seq": 5, "seq": 3, "text": "!", "session_id": "side-1", "is_thread": True}})
            s.push({
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-5", "message_seq": 5, "seq": 4, "session_id": "side-1", "is_thread": True,
                    "status": "completed",
                    "transcript": {"messages": [{"id": "m-5", "role": "assistant", "content": [{"type": "text", "text": "Hello world!"}]}]},
                },
            })
            self.assertTrue(self._wait_until(lambda: srv._stream.q.qsize() >= 3))
            srv.tick()

            # Equal history final emits nothing further.
            gw.events["side-1"] = [ev(5, "assistant", "Hello world!", reply_to="u-1", session_id="side-1")]
            clock.advance(srv.send_poll)
            srv.tick()

            chunks = "".join(
                u["update"]["content"]["text"]
                for u in writer.updates("side-1")
                if u["update"]["sessionUpdate"] == "agent_message_chunk"
            )
            self.assertEqual(chunks, "Hello !\n\nHello world!")
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
