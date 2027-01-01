"""JSON-lines bridge between the full-screen app and the gateway.

Run as `python -m muse_cli.bridge [--demo]`. The app (muse_cli/tui) spawns it
and talks to it over pipes; docs/TUI.md is the protocol.
"""
import argparse
import contextlib
import importlib
import io
import json
import os
import queue
import re
import sys
import threading
import time

from . import __version__, audio, cli, extras, media
from .chat import QUIET, WAIT, is_not_found, load_state, save_state
from .dictation import Dictation, DictationError, card_recorder
from .gateway import AuthError, GatewayError, error_text, fetch_voyager_token, load_cookies
from .voice_call import VoiceCall, VoiceCallError, VoiceGateway, cosmos_call


def _reload_media():
    # media.py was imported without aiortc, so its tracks are not real ones.
    importlib.invalidate_caches()
    importlib.reload(media)
    ice_tcp = sys.modules.get("muse_cli.ice_tcp")
    if ice_tcp is not None:
        importlib.reload(ice_tcp)

SEND_POLL = 1      # seconds between history reads from `send` until `idle`
IDLE_POLL = 8      # seconds between history reads otherwise
UNREAD_POLL = 30   # seconds between unread-count reads while online
# shortcut: 5 s matches the app's approval latency; egress.approvals is large,
# upgrade to a snapshot subscription or adaptive poll if bandwidth matters.
APPROVAL_POLL = 5  # seconds between sentinel approval reads while online
POLL_LIMIT = 20    # events per poll; more than a reply burst ever adds
FAILS_OFFLINE = 3  # poll failures in a row before going offline
BACKOFF_MAX = 60
DOWNLOADS = os.path.join("~", "Downloads", "muse")

METHODS = ("connect", "login", "sessions", "open", "history", "send", "new_chat",
           "session_op", "status", "feed", "feed_react", "goals", "goal", "ideas", "idea",
           "idea_exec", "tasks", "task_runs", "task_pause", "task_resume", "email", "email_thread",
           "files", "download", "approvals", "approval_decide", "dictation_start", "dictation_stop",
           "voice_call_start", "voice_call_stop", "ping", "shutdown")
SESSION_OPS = ("rename", "pin", "unpin", "archive", "unarchive", "delete")
REACTIONS = ("like", "love", "dislike")
FILE_KEYS = ("seq", "message_id", "path", "kind", "mime", "label", "byte_len")


class BadRequest(Exception):
    pass


def _payload(ev):
    return ev.get("payload") if isinstance(ev.get("payload"), dict) else {}


# Placeholders the web app swaps for UI: an inline widget, and a file the user attached.
_WIDGET_RE = re.compile(r"[ \t]*\[\[?hatch_widget:[^\]\s]+\]\]?")
_UPLOAD_RE = re.compile(r"[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]")


def uploads(p):
    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
    rows = []
    for a in meta.get("attachments") or []:
        path = a.get("path") if isinstance(a, dict) else None
        if not isinstance(path, str) or not path:
            continue
        mime = a.get("mime_type") or ""
        rows.append({"path": path if "://" in path else "sandbox://" + path.lstrip("/"),
                     "kind": mime.split("/")[0] if mime.split("/")[0] in ("image", "video", "audio") else "file",
                     "mime": mime or None, "label": a.get("filename"), "byte_len": a.get("bytes_len")})
    return rows


def choices(p):
    """Option widgets (quick replies) attached to a message."""
    rows = []
    for w in p.get("widgets") or []:
        if not isinstance(w, dict) or w.get("kind") != "option":
            continue
        opts = [o for o in (w.get("data") or {}).get("options") or [] if isinstance(o, str) and o]
        if not opts:
            continue
        picked = ((w.get("state") or {}).get("data") or {}).get("selectedText")
        rows.append({"id": w.get("widget_id"), "options": opts,
                     "selected": picked if isinstance(picked, str) and picked else None})
    return rows


def to_message(ev):
    """Map one chat.history event to a protocol Message, or None."""
    name = ev.get("event_name")
    if name == "delta.presentation":
        return _presentation(ev)
    if name not in ("message.user", "message.assistant"):
        return None
    p = _payload(ev)
    row = cli.fmt_event(ev)
    files = [{k: r.get(k) for k in FILE_KEYS[2:]} for r in cli.event_resources(ev)]
    for f in uploads(p):
        if f["path"] not in [x["path"] for x in files]:
            files.append(f)
    picks = choices(p)
    text = row["text"] or ""
    if picks:
        text = _WIDGET_RE.sub("", text)
    if files:
        text = _UPLOAD_RE.sub("", text)
    text = text.strip()
    if not text and not files and not picks:
        return None
    assistant = name == "message.assistant"
    mid = row["message_id"]
    reply_to, self_reference = cli.reply_relation(ev, p)
    return {"seq": ev.get("seq"), "id": mid,
            "role": "assistant" if assistant else "user", "text": text,
            "at_ms": (ev.get("occurred_at_ms") or ev.get("display_text_updated_at_ms")
                      or p.get("display_text_updated_at_ms")),
            "final": not assistant or cli.is_finished(p),
            "push": assistant and self_reference,
            **({"commentary": True} if assistant and cli.is_commentary(ev) else {}),
            "reply_to": reply_to,
            "files": files, "choices": picks, "card": None, "widget": False}


def _text(v):
    return _plain(v) or None


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _preview(v):
    """A readable field from a payload preview, never a JSON dump."""
    if isinstance(v, str):
        return _text(v)
    if isinstance(v, dict):
        for k in ("action_label", "action_description", "title", "summary", "description",
                  "display_name", "action", "name"):
            s = _text(v.get(k))
            if s:
                return s
    return None


def _option(x):
    if isinstance(x, str):
        if not x:
            return None
        return {"kind": x, "label": x.replace("_", " "), "scope": None}
    if not isinstance(x, dict):
        return None
    kind = _text(x.get("kind"))
    if not kind:
        return None
    label = _text(x.get("label_text"))
    lab = x.get("label") if isinstance(x.get("label"), dict) else {}
    scope = _text(x.get("scope")) or _text(lab.get("scope"))
    return {"kind": kind, "label": label or _text(lab.get("kind")) or kind.replace("_", " "), "scope": scope}


def approval_expired(deadline, now_ms):
    return deadline is not None and 0 < deadline <= now_ms


_approval_expired = approval_expired


def approval_decide_body(aid, decision, revision=None, scope=None):
    body = {"approval_id": aid, "decision": decision, "notification_channel": "ui"}
    rev = _num(revision)
    if rev is not None and rev >= 0:
        body["expected_message_revision"] = rev
    scope = _text(scope)
    if scope:
        body["always_scope"] = scope
        if decision == "allow_always":
            body["allow_always_scope"] = scope
    return body


def _rows(items):
    for row in items or []:
        if not isinstance(row, dict):
            continue
        label, value = _text(row.get("label")), _text(row.get("value"))
        if label and value:
            yield {"label": label, "value": value}


def _details(display):
    doc = display.get("request_preview_document")
    blocks = doc.get("blocks") if isinstance(doc, dict) else None
    rows = []
    for block in blocks or []:
        if isinstance(block, dict):
            rows.extend(_rows(block.get("rows")))
    return rows or list(_rows(display.get("detail_rows")))


def approval_row(a, now_ms, *, loaded_threads=None):
    """Map one sentinel approval to the row the app draws."""
    if not isinstance(a, dict):
        return None
    status = a.get("status")
    if status is not None and status != "pending":
        return None
    aid = _text(a.get("approval_id"))
    if not aid:
        return None
    exp = _num(a.get("request_expires_at_ms") or a.get("expires_at_ms"))
    if _approval_expired(exp, now_ms):
        return None
    display = a.get("display") if isinstance(a.get("display"), dict) else {}
    scope = a.get("scope") if isinstance(a.get("scope"), dict) else {}
    host, method, path = _text(a.get("host")), _text(a.get("method")), _text(a.get("path"))
    preview_src = a.get("payload_preview") or a.get("payload")
    preview_action = _preview(preview_src)
    summary = (_text(display.get("short_explanation")) or _text(display.get("purpose_summary"))
               or _text(display.get("rich_explanation")) or _text(display.get("scope_summary"))
               or _text(a.get("purpose_summary")) or _text(a.get("short_explanation"))
               or _text(a.get("rich_explanation")) or preview_action
               or _text(display.get("reason")) or _text(a.get("reason")) or "")
    action = (_text(display.get("action_description")) or _text(display.get("action_label"))
              or _text(a.get("action_description")) or _text(a.get("action_label")) or preview_action)
    if not action and host:
        action = f"{method + ' ' if method else ''}{host}{path or ''}"
    action = (action or _text(display.get("display_name")) or _text(a.get("display_name"))
              or _text(display.get("reason")) or _text(a.get("reason")) or "Approval needed")
    question = display.get("permission_question")
    title = _text(question.get("text")) if isinstance(question, dict) else None
    if title:
        name = summary.split(" wants ", 1)[0] if " wants " in summary else "Muse"
        title = title.replace("{assistant}", name)
    title = title or _text(display.get("summary_title")) or action
    raw_opts = a.get("decision_options")
    opts = []
    if isinstance(raw_opts, list):
        seen = set()
        for x in raw_opts:
            o = _option(x)
            if o is not None:
                key = o["kind"], o["scope"]
                if key not in seen:
                    seen.add(key)
                    opts.append(o)
    elif "decision_options" not in a:
        opts = [{"kind": "allow_once", "label": "Allow"}, {"kind": "deny", "label": "Deny"}]
    rev = _num(a.get("message_revision"))
    if rev is not None and rev < 0:
        rev = None
    trace = scope.get("runtime_request_trace") if isinstance(scope.get("runtime_request_trace"), dict) else {}
    thread = _text(scope.get("thread_id")) or _text(trace.get("thread_id"))
    # Sentinel is account-wide. Only a thread ID, not a tool scope ID,
    # definitively identifies a chat outside the current ACP connection.
    if thread and loaded_threads is not None and thread not in loaded_threads:
        return None
    session = (thread or _text(a.get("session_scope_id")) or _text(a.get("session_id"))
               or _text(scope.get("session_scope_id")) or _text(scope.get("session_id")))
    return {"id": aid, "session_id": session, "title": title, "action": action,
            "summary": summary, "details": _details(display), "expires_at_ms": exp,
            "revision": rev, "options": opts}


def normalize_approvals(d, now_ms, *, loaded_threads=None):
    """Keep the pending, unexpired approvals; the newest row wins per id."""
    if not isinstance(d, dict):
        return []
    rows = d.get("pending_approvals")
    if not isinstance(rows, list):
        rows = d.get("pending")
    if not isinstance(rows, list):
        rows = []
    newest = {}
    for a in rows:
        if not isinstance(a, dict):
            continue
        aid = _text(a.get("approval_id"))
        if not aid:
            continue
        at = _num(a.get("requested_at_ms")) or 0
        if aid not in newest or at >= newest[aid][0]:
            newest[aid] = (at, a)
    out = []
    for _, raw in sorted(newest.values(), key=lambda x: x[0]):
        row = approval_row(raw, now_ms, loaded_threads=loaded_threads)
        if row is not None:
            out.append(row)
    return out


_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _plain(s):
    # Display text wraps names in Unicode isolates (U+2068 ... U+2069).
    return s.replace("\u2068", "").replace("\u2069", "").strip() if isinstance(s, str) else ""


def card(p):
    """A small card for a presentation the web app draws as a widget, or None."""
    kind = p.get("kind")
    d = p.get("data") if isinstance(p.get("data"), dict) else {}
    shown = _plain(p.get("display_text"))
    link = _LINK_RE.search(shown) or _LINK_RE.search(_plain(p.get("fallback_text")))
    title, subtitle, url, status = (link.group(1) if link else shown), None, None, None
    if kind == "external_link":
        url = d.get("url") if isinstance(d.get("url"), str) else link and link.group(2)
    elif kind == "internal_link_action_card":
        title = _plain(d.get("title")) or title
        subtitle = _plain(d.get("subtitle")) or None
        inner = d.get("data") if isinstance(d.get("data"), dict) else {}
        url = inner.get("url") if isinstance(inner.get("url"), str) else None
    elif kind == "space_build_completed":
        title = shown or title
        subtitle = _plain(d.get("summary"))
        if title and subtitle.startswith(title):
            subtitle = subtitle[len(title):].lstrip(" \u2014-–:,.")
        subtitle = subtitle or None
        url = link and link.group(2)
    elif kind == "browser_task":
        site = d.get("current_site") if isinstance(d.get("current_site"), dict) else {}
        # A "state" title is just the status again ("Task completed"); the page says more.
        if d.get("activity_title_source") == "state":
            shown = _plain(site.get("page_title"))
        title = shown or "Browser task"
        subtitle = site.get("domain") or None
        status = d.get("display_state") or (d.get("status") or "").lower() or None
    else:
        head, _, rest = shown.partition("\n")
        title, subtitle = (head.strip(), rest.strip() or None) if head.strip() else (title, None)
    if not title:
        return None
    return {"id": p.get("id"), "kind": kind, "title": title, "subtitle": subtitle,
            "url": url or None, "status": status}


def _presentation(ev):
    """An image, file, link or other widget the agent added after its text."""
    p = _payload(ev)
    files = [{k: r.get(k) for k in FILE_KEYS[2:]} for r in cli.event_resources(ev)]
    c = None if files else card(p)
    if not files and not c:
        return None
    return {"seq": ev.get("seq"), "id": p.get("message_id") or ev.get("message_id"),
            "role": "user" if p.get("role") == "user" else "assistant", "text": "",
            "at_ms": ev.get("occurred_at_ms") or p.get("display_text_updated_at_ms"),
            "final": True, "push": False, "files": files, "choices": [], "card": c, "widget": True}


def server_reason(e):
    """(code, message) from a gateway error body such as {"error": {...}}."""
    body = e.payload
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None, None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str):
        return None, err
    if not isinstance(err, dict):
        return None, None
    code = err.get("code") if isinstance(err.get("code"), str) else None
    message = err.get("message") if isinstance(err.get("message"), str) else None
    if e.status == 404 and code == "email_upstream_rejected" and message:
        try:
            problem = json.loads(message)
        except ValueError:
            return code, message
        if isinstance(problem, dict) and problem.get("type") == "emailMailboxNotFound":
            detail = problem.get("detail")
            return "emailMailboxNotFound", detail if isinstance(detail, str) else None
    return code, message


def to_messages(events):
    rows = [m for m in map(to_message, events) if m]
    # A widget that changes (a browser task finishing) comes back under its old id.
    last = {m["card"]["id"]: m["seq"] for m in rows if m["card"] and m["card"]["id"]}
    return [m for m in rows if not (m["card"] and m["card"]["id"]) or last[m["card"]["id"]] == m["seq"]]


def is_main(s):
    if "is_primary" in s:
        return bool(s.get("is_primary"))
    return not s.get("is_thread")


def to_session(s):
    main = is_main(s)
    return {"session_id": None if main else s.get("session_id"),
            "title": s.get("title") or ("main chat" if main else "untitled"),
            "is_thread": bool(s.get("is_thread")), "pinned": bool(s.get("pinned")),
            "archived": bool(s.get("archived")), "updated_at_ms": s.get("updated_at_ms") or 0,
            "unread": s.get("unread_count") or 0}


def sort_sessions(rows):
    return sorted(rows, key=lambda r: (r["session_id"] is not None, not r["pinned"],
                                       -(r["updated_at_ms"] or 0)))


def chat_of(session_id, title=None):
    # The server titles the main chat after its latest topic; it is always "main chat" here.
    if session_id is None:
        return {"session_id": None, "title": "main chat"}
    return {"session_id": session_id, "title": title or "untitled"}


def _str(p, key, required=True):
    v = p.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v:
        raise BadRequest(f"'{key}' must be a non-empty string")
    return v


def _int(p, key, default, low=1, high=500):
    v = p.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise BadRequest(f"'{key}' must be an integer from {low} to {high}")
    return v


class Writer:
    """Writes protocol lines; events come from more than one thread."""

    def __init__(self, fh):
        self.fh = fh
        self.lock = threading.Lock()

    def send(self, obj):
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        with self.lock:
            self.fh.write(line + "\n")
            self.fh.flush()

    def event(self, name, data):
        self.send({"event": name, "data": data})


class Tracker:
    """Turns repeated history reads of the active chat into events.

    Each final message is emitted once. Messages that `open` or `history`
    already returned count as reported, except replies that were still being
    written then: those are emitted when they finish.
    """

    def __init__(self, emit, quiet=QUIET, wait=WAIT):
        self.emit = emit
        self.quiet = quiet
        self.wait = wait
        self.close()

    def close(self):
        self.active = False
        self.session_id = None
        self.seen = set()
        self.pending = set()
        self.drafts = {}
        self.floor = 0
        self.sending = False
        self.got_reply = False
        self.baseline = 0
        self.deadline = None

    def open(self, session_id, events):
        self.close()
        self.active = True
        self.session_id = session_id
        self.prime(events)

    def prime(self, events, newest=True):
        """Mark events the app already has. newest=False for an older page."""
        for ev in events:
            seq = ev.get("seq") or 0
            if newest:
                self.floor = max(self.floor, seq)
            if ev.get("event_name") == "message.assistant" and not cli.is_finished(_payload(ev)):
                self.pending.add(seq)
                m = to_message(ev)
                if m:
                    self.drafts[seq] = m["text"]
            elif to_message(ev):
                self.seen.add(seq)

    def max_seq(self):
        return max([self.floor, *self.seen, *self.pending])

    def update(self, events, now):
        for ev in sorted(events, key=lambda e: e.get("seq") or 0):
            m = to_message(ev)
            if m is None:
                continue
            seq = m["seq"] or 0
            fresh = seq > self.floor or seq in self.pending
            if m["final"]:
                if seq in self.seen or not fresh:
                    continue
                self.seen.add(seq)
                self.pending.discard(seq)
                self.drafts.pop(seq, None)
                self.emit("message", {"session_id": self.session_id, "message": m})
                if self.sending and cli.is_reply(ev, self.baseline):
                    self.got_reply = True
                    self.deadline = now + self.quiet
            elif m["role"] == "assistant" and fresh and self.drafts.get(seq) != m["text"]:
                self.drafts[seq] = m["text"]
                self.emit("draft", {"session_id": self.session_id, "message": m})
                if self.sending:
                    self.deadline = max(self.deadline, now + self.quiet)

    def start_send(self, baseline, now):
        self.sending = True
        self.got_reply = False
        self.baseline = baseline
        self.deadline = now + self.wait

    def check_idle(self, now):
        if self.sending and now >= self.deadline:
            self.sending = False
            self.emit("idle", {"session_id": self.session_id, "replied": self.got_reply})
            return True
        return False


class Backend:
    """Handles requests and polling with one Gateway, all on one thread."""

    send_poll = SEND_POLL
    idle_poll = IDLE_POLL
    unread_poll = UNREAD_POLL
    approval_poll = APPROVAL_POLL
    quiet = QUIET
    wait = WAIT
    demo = False

    def __init__(self, emit, clock=time.monotonic, connect=None, cfg=None):
        self.emit = emit
        self.clock = clock
        self.connect_fn = connect or cli.connect
        self.cfg = cfg
        self.tracker = Tracker(emit, quiet=self.quiet, wait=self.wait)
        self._gw = None
        self.state = None
        self.failures = 0
        self.backoff = 0
        self.reconnect_at = None
        self.next_poll = 0
        self.next_unread = 0
        self.next_approvals = 0
        self.approvals_rows = []
        self.approval_failures = 0
        self.dictation = None
        self.voice = None
        self.voice_gateway = VoiceGateway(self._connect_voice)
        self.after = []

    # -- state the plain chat shares (overridden by the demo) ---------------
    def load_state(self):
        return load_state()

    def save_state(self, st):
        save_state(st)

    def config(self):
        if self.cfg is None:
            self.cfg = cli.load_config()
        return self.cfg

    def run_login(self):
        cli.cmd_auth_export(None)

    def download_dir(self):
        return os.path.expanduser(DOWNLOADS)

    # -- connection --------------------------------------------------------
    def set_state(self, state, detail=None):
        if (state, detail) != self.state:
            self.state = (state, detail)
            self.emit("connection", {"state": state, "detail": detail})

    def gw(self):
        if self._gw is None:
            self.set_state("connecting")
            try:
                self._gw = self.connect_fn(self.config())
            except AuthError as e:
                self.reconnect_at = None
                self.set_state("auth_needed", str(e))
                raise
            except Exception as e:
                self.set_state("offline", error_text(e))
                raise
            self.failures, self.backoff, self.reconnect_at = 0, 0, None
            now = self.clock()
            self.next_poll, self.next_unread = now, now + self.unread_poll
            self.next_approvals = now + 2
            self.approval_failures = 0
            self.set_state("online")
        return self._gw

    def drop_gw(self):
        if self._gw is not None:
            try:
                self._gw.close()
            except Exception:
                pass
            self._gw = None

    def renew_gw(self):
        """Replace a connection that dropped, so the next try works."""
        if self._gw is not None:
            self.drop_gw()
            try:
                self.gw()
            except Exception:
                pass

    def close(self):
        if self.dictation is not None:
            self.dictation.close()
            self.dictation = None
        self.voice_gateway.close()
        if self.voice is not None:
            self.voice.close()
            self.voice = None
        self.drop_gw()

    def auth_lost(self, err):
        self.drop_gw()
        self.reconnect_at = None
        self.set_state("auth_needed", str(err))

    def failed(self, err):
        self.failures += 1
        if self.failures < FAILS_OFFLINE:
            return
        self.drop_gw()
        self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
        self.reconnect_at = self.clock() + self.backoff
        self.set_state("offline", error_text(err))

    def reconnect(self):
        try:
            self.gw()
        except AuthError:
            pass
        except Exception:
            self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
            self.reconnect_at = self.clock() + self.backoff

    # -- the worker loop's periodic work -------------------------------------
    def next_wake(self):
        now = self.clock()
        times = [now + 1]
        if self.reconnect_at is not None:
            times.append(self.reconnect_at)
        elif self._gw is not None:
            times.append(self.next_unread)
            times.append(self.next_approvals)
            if self.tracker.active:
                times.append(self.next_poll)
        if self.tracker.sending:
            times.append(self.tracker.deadline)
        return min(times)

    def tick(self):
        self.expire_approvals()
        now = self.clock()
        if self.reconnect_at is not None:
            if now >= self.reconnect_at:
                self.reconnect()
        elif self._gw is not None:
            if self.tracker.active and now >= self.next_poll:
                self.poll()
            if self._gw is not None and now >= self.next_unread:
                self.poll_unread()
            if self._gw is not None and now >= self.next_approvals:
                self.poll_approvals()
        self.expire_approvals()
        if self.tracker.check_idle(self.clock()):
            self.next_poll = self.clock() + self.idle_poll

    def poll(self):
        t = self.tracker
        try:
            events = self.history_events(t.session_id, POLL_LIMIT)
        except AuthError as e:
            self.auth_lost(e)
            return
        except GatewayError as e:
            if is_not_found(e) and t.session_id:
                self.chat_gone(t.session_id)
                self.emit("log", {"level": "warn", "text": "This chat was deleted."})
            else:
                self.failed(e)
            return
        except Exception as e:
            self.failed(e)
            return
        finally:
            self.next_poll = self.clock() + (self.send_poll if t.sending else self.idle_poll)
        self.failures = 0
        t.update(events, self.clock())

    def fetch_approvals(self):
        # A hung sentinel must not block the single worker thread for the route's 30 s.
        d = self.gw().call_json("egress.approvals", body={}, timeout=5)
        return normalize_approvals(d, int(time.time() * 1000))

    def publish_approvals(self, rows):
        if rows != self.approvals_rows:
            self.approvals_rows = rows
            self.emit("approvals", {"pending": rows})

    def expire_approvals(self):
        now_ms = int(time.time() * 1000)
        self.publish_approvals([row for row in self.approvals_rows
                                if not _approval_expired(row["expires_at_ms"], now_ms)])

    def _approval_backoff(self):
        self.approval_failures += 1
        self.next_approvals = self.clock() + min(
            BACKOFF_MAX, self.approval_poll * 2 ** min(self.approval_failures, 4))

    def poll_approvals(self):
        self.next_approvals = self.clock() + self.approval_poll
        try:
            rows = self.fetch_approvals()
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception:
            # Sentinel may be absent for an account; keep chat online and retry.
            self._approval_backoff()
            return
        self.approval_failures = 0
        self.publish_approvals(rows)

    def poll_unread(self):
        self.next_unread = self.clock() + self.unread_poll
        try:
            d = self._gw.call_json("chat.unread_count")
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception as e:
            self.failed(e)
            return
        self.failures = 0
        self.emit("unread", d)

    def chat_gone(self, session_id):
        if self.tracker.active and self.tracker.session_id == session_id:
            self.tracker.close()
        if self.load_state().get("session_id") == session_id:
            self.save_state({"session_id": None, "title": "main chat"})

    # -- requests ----------------------------------------------------------
    def later(self, name, data):
        self.after.append((name, data))

    def dispatch(self, method, params):
        if method not in METHODS:
            raise BadRequest(f"unknown method '{method}'")
        if not isinstance(params, dict):
            raise BadRequest("params must be an object")
        return getattr(self, "m_" + method)(params)

    def error_of(self, e):
        """Map an exception to a protocol error object."""
        if isinstance(e, BadRequest):
            return {"kind": "bad_request", "message": str(e)}
        if isinstance(e, AuthError):
            self.auth_lost(e)
            return {"kind": "auth", "message": str(e)}
        if isinstance(e, GatewayError):
            kind = "not_found" if is_not_found(e) else "gateway"
            out = {"kind": kind, "message": str(e), "status": e.status}
            code, message = server_reason(e)
            if message:
                out["message"] = message
            if code:
                out["code"] = code
            return out
        if isinstance(e, TimeoutError):
            return {"kind": "timeout", "message": str(e)}
        self.renew_gw()  # Most likely a dropped connection.
        return {"kind": "internal", "message": f"{type(e).__name__}: {error_text(e)}"}

    def history_events(self, session_id, limit, before_seq=None):
        body = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        if before_seq is not None:
            body["before_seq"] = before_seq
        d = self.gw().call_json("chat.history", body=body)
        return sorted(d.get("chat_events", []), key=lambda e: e.get("seq") or 0)

    def need_chat(self):
        if not self.tracker.active:
            raise BadRequest("no chat is open; call `open` first")
        return self.tracker.session_id

    def m_ping(self, p):
        return {"pong": True}

    def m_shutdown(self, p):
        return {}

    def m_connect(self, p):
        gw = self.gw()
        st = self.load_state()
        try:
            ident = gw.call_json("identity")
        except (GatewayError, TimeoutError):
            ident = None
        return {"vm_id": gw.vm_id, "chat": chat_of(st.get("session_id"), st.get("title")),
                "identity": ident}

    def m_login(self, p):
        buf = io.StringIO()
        ok = True
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                self.run_login()
            except SystemExit:
                ok = False
        if ok:
            if self.voice is not None:
                self.voice.stop()
            self.voice_gateway.close()
            self.voice_gateway = VoiceGateway(self._connect_voice)
            self.drop_gw()
            try:
                self.gw()
            except Exception as e:
                buf.write(f"signed in, but could not connect: {e}\n")
        return {"ok": ok, "log": buf.getvalue()}

    def m_sessions(self, p):
        d = self.gw().call_json("sessions.list")
        rows = [to_session(s) for s in d.get("sessions", [])
                if p.get("archived") or not s.get("archived")]
        return {"sessions": sort_sessions(rows)}

    def m_open(self, p):
        sid = _str(p, "session_id", required=False)
        title = p.get("title") if isinstance(p.get("title"), str) else None
        try:
            events = self.history_events(sid, _int(p, "limit", 40))
        except GatewayError as e:
            if sid and is_not_found(e):
                self.chat_gone(sid)
            raise
        chat = chat_of(sid, title)
        self.tracker.open(sid, events)
        self.next_poll = self.clock() + self.idle_poll
        self.save_state(dict(chat))
        return {"chat": chat, "messages": to_messages(events)}

    def m_history(self, p):
        sid = self.need_chat()
        before = p.get("before_seq")
        if before is not None:
            before = _int(p, "before_seq", None, low=1, high=2 ** 62)
        events = self.history_events(sid, _int(p, "limit", 40), before)
        self.tracker.prime(events, newest=before is None)
        return {"messages": to_messages(events)}

    def m_send(self, p):
        text = _str(p, "text")
        reply_to = _str(p, "in_reply_to", required=False)
        sid = self.need_chat()
        gw = self.gw()
        try:
            evs = self.history_events(sid, 1)
            baseline = max([e.get("seq") or 0 for e in evs] or [self.tracker.max_seq()])
        except (GatewayError, TimeoutError):
            baseline = self.tracker.max_seq()
        body = {"items": [{"type": "text", "text": text}],
                "node_id": self.config()["node_id"], "capabilities": {}}
        if sid:
            body["session_id"] = sid
        if reply_to:
            body["in_reply_to"] = reply_to
        gw._open("chat.stream", body=body)
        now = self.clock()
        self.tracker.start_send(baseline, now)
        self.next_poll = now + self.send_poll
        self.later("thinking", {"session_id": sid, "since_ms": int(time.time() * 1000)})
        return {"sent": True, "baseline": baseline}

    def m_new_chat(self, p):
        title = p.get("title") if isinstance(p.get("title"), str) and p.get("title") else None
        d = cli.start_session(self.gw(), title)
        sid = d.get("session_id") or d.get("id")
        if not sid:
            raise GatewayError(-1, "session.start returned no session id")
        try:
            events = self.history_events(sid, 40)
        except (GatewayError, TimeoutError):
            events = []
        chat = chat_of(sid, d.get("title") or title or "new conversation")
        self.tracker.open(sid, events)
        self.next_poll = self.clock() + self.idle_poll
        self.save_state(dict(chat))
        return {"chat": chat}

    def m_session_op(self, p):
        op = p.get("op")
        if op not in SESSION_OPS:
            raise BadRequest(f"'op' must be one of {', '.join(SESSION_OPS)}")
        sid = _str(p, "session_id")
        title = _str(p, "title") if op == "rename" else None
        res = cli.session_op(self.gw(), op, sid, title)
        if op in ("archive", "delete"):
            self.chat_gone(sid)
        elif op == "rename" and self.load_state().get("session_id") == sid:
            self.save_state({"session_id": sid, "title": title})
        return res

    def m_approvals(self, p):
        rows = self.fetch_approvals()
        self.approval_failures = 0
        self.next_approvals = self.clock() + self.approval_poll
        self.publish_approvals(rows)
        return {"pending": rows}

    def m_approval_decide(self, p):
        aid = _str(p, "id")
        decision = p.get("decision")
        # The server's decision_options is the authority; relay what it offered.
        if not isinstance(decision, str) or not decision:
            raise BadRequest("'decision' must be a non-empty string")
        body = approval_decide_body(aid, decision, p.get("revision"), p.get("scope"))
        self.check_approval_decision(aid, body.get("expected_message_revision"), decision, body.get("always_scope"))
        gw = self.gw()
        self.check_approval_decision(aid, body.get("expected_message_revision"), decision, body.get("always_scope"))
        gw.call_json("egress.approval.decide", path_params={"approval_id": aid}, body=body)
        return {"ok": True}

    def check_approval_decision(self, aid, rev, decision, scope):
        self.expire_approvals()
        row = next((row for row in self.approvals_rows if row["id"] == aid), None)
        if row is None:
            raise GatewayError(404, "That approval is no longer waiting.")
        if row["revision"] != rev or not any(
                o["kind"] == decision and o.get("scope") == scope for o in row["options"]):
            raise GatewayError(409, "That approval changed. Refresh and review it again.")

    def m_status(self, p):
        gw = self.gw()
        sess = gw.call_json("sessions.list")
        unread = gw.call_json("chat.unread_count")
        ident = gw.call_json("identity")
        return {"vm_id": gw.vm_id, "sessions": len(sess.get("sessions", [])),
                "unread": unread, "identity": ident}

    def m_feed(self, p):
        limit = _int(p, "limit", 50)
        d = self.gw().call_json("feed.list", query={"limit": limit})
        units = []
        for day, ed, u in cli.feed_units(d):
            row = cli.feed_row(day, ed, u)
            row["summary"] = u.get("summary") or u.get("body_md") or u.get("kicker")
            row["reaction"] = u.get("reaction") or u.get("viewer_reaction")
            row.update({"emoji": u.get("emoji"), "kicker": u.get("kicker"), "category": u.get("category"),
                        "source": u.get("connector_attribution"), "why": u.get("why_did_i_see_this")})
            units.append(row)
        return {"units": units[:limit]}

    def m_feed_react(self, p):
        unit = _str(p, "unit")
        reaction = p.get("reaction", "love")
        if reaction not in REACTIONS:
            raise BadRequest(f"'reaction' must be one of {', '.join(REACTIONS)}")
        return self.gw().call_json("feed.unit.reaction", path_params={"unit_id": unit},
                                   body={"reaction": reaction})

    def m_goals(self, p):
        d = self.gw().call_json("goals.list")
        goals = []
        for g in d.get("goals", []):
            row = cli.goal_row(g)
            row["subtitle"] = row["subtitle"] or g.get("summary")
            goals.append(row)
        return {"goals": goals}

    def m_goal(self, p):
        return self.gw().call_json("goals.get", path_params={"id": _str(p, "id")})

    def m_ideas(self, p):
        d = self.gw().call_json("api.idea-cards.list")
        ideas = []
        for s, c in cli.idea_cards(d):
            row = cli.idea_row(s, c)
            row["summary"] = c.get("summary") or (c.get("content") or {}).get("summary")
            ideas.append(row)
        return {"ideas": ideas}

    def m_idea(self, p):
        return self.gw().call_json("api.idea-cards.detail",
                                   path_params={"ideaCardId": _str(p, "id")})

    def m_idea_exec(self, p):
        idea = _str(p, "id")
        body = {"ideaCardId": idea, "mode": "full"}
        if self.tracker.active and self.tracker.session_id:
            body["session_id"] = self.tracker.session_id
        return self.gw().call_json("api.idea-cards.execute",
                                   path_params={"ideaCardId": idea}, body=body)

    def m_tasks(self, p):
        d = self.gw().call_json("tasks.list")
        return {"tasks": [cli.task_row(s) for s in d.get("schedules", [])]}

    def m_task_runs(self, p):
        body = {"limit": _int(p, "limit", 10)}
        job = _str(p, "job", required=False)
        if job:
            body["job_id"] = job
        d = self.gw().call_json("tasks.runs", body=body)
        return {"runs": [cli.task_run_row(r) for r in d.get("runs", [])]}

    def m_task_pause(self, p):
        return self.gw().call_json("tasks.pause", path_params={"job_id": _str(p, "id")})

    def m_task_resume(self, p):
        return self.gw().call_json("tasks.resume", path_params={"job_id": _str(p, "id")})

    def m_email(self, p):
        gw = self.gw()
        mailbox = gw.call_json("email.mailbox.get")
        d = gw.call_json("email.threads.list", body={})
        return {"mailbox": mailbox, "threads": [cli.email_thread_row(t) for t in d.get("data", [])]}

    def m_email_thread(self, p):
        d = self.gw().call_json("email.threads.get", path_params={"thread_id": _str(p, "id")})
        return {"messages": [cli._email_message(m) for m in d.get("messages", [])
                             if isinstance(m, dict)]}

    def m_files(self, p):
        sid = self.need_chat()
        rows = []
        # 200 is as far back as one chat.history call reaches.
        for m in reversed(to_messages(self.history_events(sid, _int(p, "limit", 200)))):
            for f in m["files"]:
                rows.append({"seq": m["seq"], "message_id": m["id"], **f})
        return {"files": [{k: r.get(k) for k in FILE_KEYS} for r in rows]}

    def m_download(self, p):
        path = _str(p, "path")
        if not (path.startswith("sandbox://") or "/media/raw/" in path):
            raise BadRequest("'path' must be a sandbox:// path or a media URL")
        directory = _str(p, "dir", required=False)
        directory = os.path.expanduser(directory) if directory else self.download_dir()
        size = _int(p, "byte_len", None, low=0, high=2 ** 62)
        rows = cli.save_resources(self.gw(), [{"path": path, "byte_len": size}], directory)
        if rows[0].get("disconnected"):
            self.renew_gw()
        return {"rows": rows}

    def m_dictation_start(self, p):
        recording_id = _str(p, "recording_id")
        if self.dictation is not None and self.dictation.running:
            raise BadRequest("dictation is already recording")
        if self.voice is not None and self.voice.running:
            raise BadRequest("a call is already in progress")
        cookies_file = self.config()["cookies_file"]

        def token_fetch():
            try:
                cookies = load_cookies(cookies_file)
            except OSError:
                raise AuthError("Could not read your muse.ai login. Sign in again.") from None
            return fetch_voyager_token(cookies)

        if media._alsa_tools():
            self.dictation = Dictation(recording_id, self.emit, token_fetch)
        else:
            self.dictation = Dictation(recording_id, self.emit, token_fetch, recorder=card_recorder,
                                       prepare=self._dictation_stack)
        self.dictation.start()
        return {"starting": True}

    def m_dictation_stop(self, p):
        recording_id = _str(p, "recording_id")
        session = self.dictation
        if p.get("cancel") is True:
            if session is not None and session.recording_id == recording_id:
                session.close()
                self.dictation = None
            return {"stopping": False}
        if session is None or session.recording_id != recording_id:
            raise BadRequest("dictation is not recording")
        session.stop()
        return {"stopping": True}

    def _connect_voice(self):
        try:
            return self.connect_fn(self.config())
        except Exception as e:
            raise VoiceCallError(f"Could not open the call's connection: {e}",
                                 kind="auth" if isinstance(e, AuthError) else None) from None

    def _install_voice(self, stop, installing):
        """Install the voice extra the first time a call or dictation needs it.

        True when it was installed just now.
        """
        try:
            media.load()
            return False
        except media.MediaUnavailable:
            pass
        installing()
        extras.install_voice(stop)
        media.check_cancelled(stop)
        _reload_media()
        media.load()
        return True

    def _voice_stack(self, stop):
        voice = self.voice
        try:
            installed = self._install_voice(stop, lambda: voice is not None and voice.say("installing"))
        except extras.InstallError as e:
            raise VoiceCallError(str(e)) from None
        if installed and voice is not None:
            voice.say("connecting")

    def _dictation_stack(self, stop, say):
        """Dictation opens the sound card the way a call does, so it needs the same extra."""
        try:
            self._install_voice(stop, lambda: say("installing"))
        except (extras.InstallError, media.MediaUnavailable) as e:
            raise DictationError(str(e)) from None

    def voice_connect(self, stop):
        """Bring up a Cosmos call or the local audio loopback."""
        try:
            self._voice_stack(stop)
            if os.environ.get("MUSE_CLI_VOICE_COSMOS") == "0":
                return media.local_call(stop=stop)
            return cosmos_call(self.voice_gateway, stop)
        except audio.AudioError as e:
            raise VoiceCallError(audio.microphone_error(str(e))) from None
        except (media.MediaUnavailable, media.MediaError) as e:
            raise VoiceCallError(str(e)) from None

    def m_voice_call_start(self, p):
        attempt_id = _str(p, "attempt_id")
        if self.voice is not None and self.voice.running:
            raise BadRequest("a call is already in progress")
        if self.dictation is not None and self.dictation.running:
            raise BadRequest("dictation is already recording")
        self.voice = VoiceCall(attempt_id, self.emit, self.voice_connect)
        self.voice.start()

    def m_voice_call_stop(self, p):
        attempt_id = _str(p, "attempt_id")
        if self.voice is None or self.voice.attempt_id != attempt_id:
            raise BadRequest("no call is in progress")
        return {"stopping": self.voice.stop()}


def handle(backend, writer, raw):
    """Answer one request line; False when the bridge should exit."""
    try:
        req = json.loads(raw)
    except ValueError as e:
        writer.send({"id": None, "error": {"kind": "bad_request", "message": f"bad JSON: {e}"}})
        return True
    rid = req.get("id") if isinstance(req, dict) else None
    method = req.get("method") if isinstance(req, dict) else None
    try:
        if not isinstance(method, str):
            raise BadRequest("a request is an object with 'id' and 'method'")
        result = backend.dispatch(method, req.get("params") or {})
    except Exception as e:
        backend.after.clear()
        writer.send({"id": rid, "error": backend.error_of(e)})
        return True
    writer.send({"id": rid, "result": result})
    for name, data in backend.after:
        writer.event(name, data)
    backend.after.clear()
    return method != "shutdown"


def serve(backend, fd, writer):
    """Read requests from file descriptor fd until EOF or `shutdown`."""
    q = queue.Queue()

    def reader():
        # os.read, not sys.stdin: a daemon thread blocked inside a buffered
        # reader aborts the interpreter at exit.
        buf = b""
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        q.put(line.decode("utf-8", "replace"))
            if buf.strip():
                q.put(buf.decode("utf-8", "replace"))
        except OSError:
            pass
        finally:
            q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    try:
        while True:
            timeout = min(1.0, max(0.01, backend.next_wake() - backend.clock()))
            try:
                raw = q.get(timeout=timeout)
            except queue.Empty:
                raw = ""
            if raw is None:
                break
            if raw and not handle(backend, writer, raw):
                break
            try:
                backend.tick()
            except Exception as e:
                backend.emit("log", {"level": "error", "text": f"poll failed: {e}"})
    finally:
        backend.close()


def isolate_stdout():
    """Keep fd 1 for the protocol; send stray prints to stderr instead."""
    sys.stdout.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(fd, "w", encoding="utf-8", newline="\n")


def isolate_stdin():
    """Take requests off fd 0. On Windows a blocking read there freezes every
    library that looks at standard input while it loads, and numpy does: the
    first call or dictation would never get past connecting."""
    fd = os.dup(0)
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    return fd


def make_backend(demo, emit):
    if demo:
        from .demo import DemoBackend
        return DemoBackend(emit)
    return Backend(emit)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m muse_cli.bridge",
                                 description="JSON-lines bridge for the muse-cli app")
    ap.add_argument("--demo", action="store_true", help="made-up data, no network")
    args = ap.parse_args(argv)
    demo = args.demo or os.environ.get("MUSE_CLI_DEMO") == "1"
    writer = Writer(isolate_stdout())
    try:
        writer.event("ready", {"version": __version__, "demo": demo})
        serve(make_backend(demo, writer.event), isolate_stdin(), writer)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    try:
        writer.fh.close()
    except OSError:
        pass


if __name__ == "__main__":
    main()
