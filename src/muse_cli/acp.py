"""Agent Client Protocol (ACP) v1 JSON-RPC 2.0 server over NDJSON stdio.

Exposes the user's personal muse.ai agent to ACP clients (such as
Zed, JetBrains, or other ACP hosts). Uses one unary Gateway consumer on
the main event loop plus an isolated background chat.subscribe Gateway for
live status, token deltas, and approvals; session/prompt never blocks so
session/cancel, multi-session polling, and out-of-turn updates run concurrently.
"""
import codecs
import datetime
import json
import math
import os
import queue
import stat
import sys
import threading
import time
import urllib.parse
import urllib.request

from curl_cffi import CurlError

from . import __version__, bridge, chat, cli
from .gateway import AuthError, GatewayError, error_text, is_timeout

PROTOCOL_VERSION = 1
MAIN_SESSION_ID = "main"
STATIC_MODEL_OPTION = [{
    "id": "model",
    "name": "Model",
    "category": "model",
    "type": "select",
    "currentValue": "muse/muse",
    "options": [{"value": "muse/muse", "name": "Muse"}],
}]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
AUTH_ERROR = -32001
GATEWAY_ERROR = -32002
TIMEOUT_ERROR = -32003

DEFAULT_SETTLE = 3.0
MAX_SETTLE = 86400.0
WAIT = chat.WAIT
MAX_WAIT = 1800.0
STREAM_DEBOUNCE = 0.5
SEND_POLL = 1.0
IDLE_POLL = 8.0
APPROVAL_POLL = bridge.APPROVAL_POLL
HISTORY_LIMIT = 40
MAX_HISTORY_PAGES = 25
POLL_LIMIT = 20
MAX_INLINE_BYTES = 65536
MAX_DIR_ENTRIES = 100
MAX_POLL_FAILURES = 3
MAX_PENDING = 64
EMPTY_IDLE_TTL = 15.0
BACKOFF_MAX = bridge.BACKOFF_MAX
_TRANSIENT_NET = (CurlError, OSError)
_UNSET = object()


class BadParams(Exception):
    pass


def _parse_settle():
    raw = os.environ.get("MUSE_ACP_SETTLE")
    if raw is None or not raw.strip():
        return DEFAULT_SETTLE
    try:
        val = float(raw)
        return val if math.isfinite(val) and 0 <= val <= MAX_SETTLE else DEFAULT_SETTLE
    except ValueError:
        return DEFAULT_SETTLE


def _reject_json_constant(val):
    raise ValueError(f"invalid JSON constant: {val}")


def _iso_ms(ms):
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or not math.isfinite(ms) or ms <= 0:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"
    except (OSError, OverflowError, ValueError):
        return None


def _gw_sid(acp_id):
    return None if acp_id == MAIN_SESSION_ID else acp_id


def _display_text_ready(ev):
    return bridge._payload(ev).get("display_text_ready") is not False


def _is_final_message(m, ev):
    return m["final"] and (m["role"] != "assistant" or _display_text_ready(ev))


def _is_pending_assistant(ev):
    return ev.get("event_name") == "message.assistant" and (
        not _display_text_ready(ev) or not bridge._payload(ev).get("status")
    )


def _req_str(params, key):
    val = params.get(key)
    if not isinstance(val, str) or not val:
        raise BadParams(f"'{key}' must be a non-empty string")
    return val


def _norm_abs_cwd(val):
    if not isinstance(val, str) or not val or "\x00" in val or not os.path.isabs(val):
        return None
    return os.path.normpath(val)


def _opt_abs_cwd(params, key="cwd"):
    val = params.get(key)
    if val is None:
        return None
    norm = _norm_abs_cwd(val)
    if norm is None:
        raise BadParams(f"'{key}' must be an absolute path string")
    return norm


def _cwd_key(path):
    return os.path.normcase(path)


class _InFlightTurn:
    def __init__(self, rpc_id, baseline, deadline, hard_deadline=None):
        self.rpc_id = rpc_id
        self.baseline = baseline
        self.deadline = deadline
        self.hard_deadline = deadline if hard_deadline is None else hard_deadline
        self.last_reply_seq = 0
        self.delta_done_seq = 0
        self.task_completed = False

    def set_deadline(self, target):
        self.deadline = min(self.hard_deadline, target)

    def extend_deadline(self, target):
        self.deadline = min(self.hard_deadline, max(self.deadline, target))


class _SessionState:
    def __init__(self, acp_id, gw_sid):
        self.acp_id = acp_id
        self.gw_sid = gw_sid
        # Maps pending assistant seq -> last observed poll text snapshot.
        self.pending = {}
        self.draft_texts = {}
        self.stream_poll_drafts = {}
        self.delta_msg_ids = {}
        self.delta_texts = {}
        self.delta_seqs = {}
        self.text_sealed = set()
        self.floor = 0
        self.primed = False
        self.poll_failures = 0
        self.last_activity = None
        self.last_subagent_count = 0
        self.turn = None
        self.next_poll = 0.0

    def max_seq(self):
        return max([self.floor, *self.pending])

    def _drop_pending(self, seq):
        self.pending.pop(seq, None)
        self.draft_texts.pop(seq, None)
        self.stream_poll_drafts.pop(seq, None)
        self.delta_msg_ids.pop(seq, None)
        self.delta_texts.pop(seq, None)
        self.delta_seqs.pop(seq, None)
        self.text_sealed.discard(seq)

    def _cap_pending(self):
        while len(self.pending) > MAX_PENDING:
            self._drop_pending(min(self.pending))

    def prime(self, events):
        self.primed = True
        for ev in events:
            seq = bridge._num(ev.get("seq")) or 0
            self.floor = max(self.floor, seq)
            if _is_pending_assistant(ev):
                m = bridge.to_message(ev)
                self.pending[seq] = m["text"] if m is not None else ""
            else:
                self._drop_pending(seq)
        self._cap_pending()


def _resolve_resource_link(uri):
    if not isinstance(uri, str) or not uri:
        raise BadParams("attached resource_link is missing a URI")
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme != "file" or (parsed.netloc and parsed.netloc.lower() != "localhost"):
        raise BadParams(f"unsupported resource_link URI (only file:// is supported in v1): {uri}")
    if parsed.path.startswith("//"):
        raise BadParams(f"unsupported resource_link URI (remote/UNC paths are not supported in v1): {uri}")
    try:
        path = urllib.request.url2pathname(parsed.path)
    except (OSError, ValueError) as e:
        raise BadParams(f"invalid resource_link URI '{uri}': {e}") from None
    if not path or not os.path.isabs(path):
        raise BadParams(f"attached resource_link must be an absolute file:// URI: {uri}")
    if "\x00" in path:
        raise BadParams(f"invalid resource_link path containing NUL byte: {uri}")
    try:
        st = os.stat(path)
        if stat.S_ISDIR(st.st_mode):
            entries = sorted(os.listdir(path))
            shown = entries[:MAX_DIR_ENTRIES]
            body = "\n".join(shown)
            if len(entries) > len(shown):
                body += f"\n... (truncated: showing {len(shown)} of {len(entries)} entries)"
            return f'<attached_directory path="{path}">\n{body}\n</attached_directory>'
        if not stat.S_ISREG(st.st_mode):
            raise BadParams(f"cannot attach non-regular file '{path}'")
        # O_NONBLOCK prevents hanging the single-threaded loop if swapped to a FIFO.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise BadParams(f"cannot attach non-regular file '{path}'")
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_INLINE_BYTES + 1)
    except BadParams:
        raise
    except (OSError, ValueError) as e:
        raise BadParams(f"could not read attached path '{path}': {getattr(e, 'strerror', None) or e}") from None
    truncated = len(raw) > MAX_INLINE_BYTES
    if truncated:
        raw = raw[:MAX_INLINE_BYTES]
    if b"\x00" in raw:
        raise BadParams(f"cannot attach binary file '{path}': binary/image upload is not supported in v1.")
    try:
        if truncated:
            text = codecs.getincrementaldecoder("utf-8")("strict").decode(raw, final=False)
        else:
            text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BadParams(f"cannot attach binary or non-UTF-8 file '{path}': binary/image upload is not supported in v1.") from None
    if truncated:
        text += f"\n... (truncated at {MAX_INLINE_BYTES // 1024} KB)"
    return f'<attached_file path="{path}">\n{text}\n</attached_file>'


def _perm_kind(kind):
    k = (kind or "").lower()
    if k in ("allow_once", "allow"):
        return "allow_once"
    if k in ("allow_always", "allow_always_scoped"):
        return "allow_always"
    if k in ("deny", "deny_once", "reject", "reject_once"):
        return "reject_once"
    if k in ("deny_always", "reject_always"):
        return "reject_always"
    return "allow_once" if "allow" in k else "reject_once"


def _pos_int(val):
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _non_neg_int(val):
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _close_quiet(gw):
    if gw is not None:
        try:
            gw.close()
        except Exception:
            pass


def _strip_placeholders(text, m):
    if m.get("choices"):
        text = bridge._WIDGET_RE.sub("", text)
    if m.get("files"):
        text = bridge._UPLOAD_RE.sub("", text)
    return text


def _separate_rewrite(prev, full, out_text):
    if out_text and prev.strip() and out_text == full and not prev.endswith("\n\n"):
        return ("\n" if prev.endswith("\n") else "\n\n") + out_text
    return out_text


def _delta_tail(prev, full):
    if not full:
        return ""
    if not prev:
        return full
    if full.startswith(prev):
        return full[len(prev):]
    if prev.endswith(full):
        return ""
    prev_l = prev.lstrip()
    full_l = full.lstrip()
    if prev_l and full_l.startswith(prev_l):
        return full_l[len(prev_l):]
    prev_s = prev_l.rstrip()
    full_s = full_l.rstrip()
    if not full_s:
        return ""
    if not prev_s:
        return full
    if full_s == prev_s or prev_s.endswith(full_s):
        return ""
    return full


def _extract_delta_done_text(payload, match_id):
    tr = payload.get("transcript")
    if not isinstance(tr, dict):
        return ""
    msgs = tr.get("messages")
    if not isinstance(msgs, list):
        return ""
    for msg in reversed(msgs):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        if match_id and msg.get("id") and msg.get("id") != match_id:
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                b.get("text") for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            ]
            if parts:
                return "".join(parts)
    return ""


def _approval_message(row, include_details=False):
    parts = [row["title"]]
    summary = row.get("summary")
    if summary and summary != row["title"]:
        parts.append(summary)
    elif row.get("action") and row["action"] != row["title"]:
        parts.append(row["action"])
    if include_details:
        for detail in row.get("details") or []:
            if isinstance(detail, dict):
                label, value = detail.get("label"), detail.get("value")
                if label and value:
                    parts.append(f"{label}: {value}")
    return "\n".join(parts)


class _StreamWorker:
    def __init__(self, acp_id, gw_sid, gen, cfg_fn, connect_fn, emit_fn):
        self.acp_id = acp_id
        self.gw_sid = gw_sid
        self.gen = gen
        self.cfg_fn = cfg_fn
        self.connect_fn = connect_fn
        self.emit_fn = emit_fn
        self.stop_ev = threading.Event()
        self._gw_lock = threading.Lock()
        self._gw = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_ev.set()
        with self._gw_lock:
            gw, self._gw = self._gw, None
        _close_quiet(gw)

    def _run(self):
        backoff = 0
        body = {"capabilities": ["chat_cancel", "delta_stream"]}
        if self.gw_sid:
            body["session_id"] = self.gw_sid
        while not self.stop_ev.is_set():
            gw = None
            try:
                gw = self.connect_fn(self.cfg_fn())
                with self._gw_lock:
                    if self.stop_ev.is_set():
                        _close_quiet(gw)
                        return
                    self._gw = gw
                self.emit_fn(("connected", self.acp_id, self.gen, None))

                def on_record(raw):
                    nonlocal backoff
                    if self.stop_ev.is_set():
                        return
                    backoff = 0
                    try:
                        data = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        return
                    if isinstance(data, dict):
                        self.emit_fn(("event", self.acp_id, self.gen, data))

                gw.subscribe_raw(
                    "chat.subscribe",
                    body=body,
                    max_records=100000,
                    idle_timeout=600,
                    overall_timeout=3600,
                    on_record=on_record,
                )
            except AuthError as e:
                if not self.stop_ev.is_set():
                    self.emit_fn(("auth_error", self.acp_id, self.gen, e))
                return
            except Exception as e:
                if self.stop_ev.is_set():
                    return
                print(f"stream error ({self.acp_id}): {error_text(e)}", file=sys.stderr)
            finally:
                with self._gw_lock:
                    if self._gw is gw:
                        self._gw = None
                _close_quiet(gw)
            if self.stop_ev.is_set():
                return
            backoff = min(BACKOFF_MAX, backoff * 2 or 2)
            self.emit_fn(("error", self.acp_id, self.gen, backoff))
            self.stop_ev.wait(backoff)


class _ChatStream:
    """Dedicated background chat.subscribe consumer pushing into a Queue."""

    def __init__(self, cfg_fn, connect_fn):
        self.cfg_fn = cfg_fn
        self.connect_fn = connect_fn
        self.q = queue.Queue()
        self._lock = threading.Lock()
        self._worker = None
        self._target = _UNSET
        self._gen = 0
        self._closed = False
        self._auth_failed = False
        self.connected = False
        self._wake_fn = None
        self._wake_pending = False

    def set_wake(self, fn):
        with self._lock:
            self._wake_fn = fn

    def _enqueue(self, item):
        self.q.put(item)
        wake = None
        with self._lock:
            if self._wake_fn is not None and not self._wake_pending:
                self._wake_pending = True
                wake = self._wake_fn
        if wake is not None:
            try:
                wake()
            except Exception:
                pass

    def drain(self):
        with self._lock:
            self._wake_pending = False
        items = []
        while True:
            try:
                items.append(self.q.get_nowait())
            except queue.Empty:
                return items

    def has_target(self):
        with self._lock:
            return self._target is not _UNSET

    def is_watching(self, acp_id):
        with self._lock:
            return self.connected and self._target == acp_id

    def watch(self, acp_id):
        with self._lock:
            if self._closed or self._auth_failed:
                return
            if self._target == acp_id:
                return
            self._target = acp_id
            self._gen += 1
            gen = self._gen
            old, self._worker = self._worker, None
            self.connected = False
        if old is not None:
            old.stop()
        if acp_id is None:
            return
        with self._lock:
            if self._closed or self._auth_failed or gen != self._gen:
                return
            worker = _StreamWorker(acp_id, _gw_sid(acp_id), gen, self.cfg_fn, self.connect_fn, self._enqueue)
            self._worker = worker
            worker.start()

    def stop(self):
        old = None
        with self._lock:
            self._target = _UNSET
            self._gen += 1
            self.connected = False
            old, self._worker = self._worker, None
        if old is not None:
            old.stop()

    def reset_auth(self):
        with self._lock:
            self._auth_failed = False

    def mark_auth_failed(self):
        with self._lock:
            self._auth_failed = True
            self.connected = False

    def is_current(self, gen):
        with self._lock:
            return gen == self._gen

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._target = _UNSET
            self._gen += 1
            self.connected = False
            old, self._worker = self._worker, None
        if old is not None:
            old.stop()
            old.thread.join(timeout=1.5)


class Server:
    """Single-threaded ACP JSON-RPC actor with one unary Gateway and optional chat.subscribe worker."""

    send_poll = SEND_POLL
    idle_poll = IDLE_POLL
    approval_poll = APPROVAL_POLL
    wait = WAIT

    def __init__(self, send, clock=time.monotonic, connect=None, cfg=None, settle=None,
                 cwd_file=None, stream_connect=None, stream_debounce=STREAM_DEBOUNCE, max_wait=MAX_WAIT):
        self.send = send
        self.clock = clock
        self.connect_fn = connect or cli.connect
        self.cfg = cfg
        self.settle = _parse_settle() if settle is None else settle
        self.cwd_file = cwd_file
        self.stream_debounce = stream_debounce
        self.max_wait = max_wait
        self._stream = _ChatStream(self.config, stream_connect) if stream_connect is not None else None
        self._stream_switch_at = None
        self._gw = None
        self._auth_err_seq = 0
        self._idle_drop_at = None
        self.reconnect_at = None
        self.backoff = 0
        self.supports_elicitation_form = False
        self._next_client_req_id = 1
        self._pending_client_reqs = {}
        self._next_approvals = 0.0
        self._approval_failures = 0
        self._approval_rows = {}
        self._pending_approvals = {}
        self._resolved_approvals = {}
        self._prompted_choices = set()
        self._last_session_id = None
        self.sessions = {}
        self.titles = {MAIN_SESSION_ID: "main chat"}
        self._cwds = self._load_cwds()
        self._handlers = {
            "initialize": self.h_initialize,
            "session/list": self.h_session_list,
            "session/new": self.h_session_new,
            "session/load": self.h_session_load,
            "session/delete": self.h_session_delete,
            "session/prompt": self.h_session_prompt,
            "session/cancel": self.h_session_cancel,
        }

    def config(self):
        if self.cfg is None:
            self.cfg = cli.load_config()
        return self.cfg

    def gw(self):
        if self._gw is None:
            self._gw = self.connect_fn(self.config())
            was_backed_off = self.reconnect_at is not None or self.backoff > 0
            self._clear_reconnect()
            if was_backed_off:
                now = self.clock()
                for st in self.sessions.values():
                    st.next_poll = now
            self._next_approvals = self.clock() + min(2.0, self.approval_poll)
            self._approval_failures = 0
            self._sync_idle_drop()
            if self._stream is not None:
                self._stream.reset_auth()
                if self.sessions:
                    self._request_stream_sync(immediate=True)
        return self._gw

    def _clear_reconnect(self):
        self.backoff = 0
        self.reconnect_at = None

    def _schedule_reconnect(self):
        if not self.sessions:
            self._clear_reconnect()
            return
        self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
        self.reconnect_at = self.clock() + self.backoff

    def _ensure_reconnect(self):
        if self._gw is None and self.sessions and self.reconnect_at is None:
            self._schedule_reconnect()

    def _sync_idle_drop(self):
        if self.sessions:
            self._idle_drop_at = None
            return
        self._clear_reconnect()
        self._idle_drop_at = self.clock() + EMPTY_IDLE_TTL if self._gw is not None else None

    def _stop_stream(self):
        self._stream_switch_at = None
        if self._stream is not None:
            self._stream.stop()

    def drop_gw(self):
        self._idle_drop_at = None
        _close_quiet(self._gw)
        self._gw = None
        if not self.sessions:
            self._stop_stream()

    def _call_retry(self, fn):
        for attempt in range(2):
            gw = self.gw()
            try:
                return fn(gw)
            except _TRANSIENT_NET as exc:
                if is_timeout(exc):
                    raise
                self.drop_gw()
                if attempt == 1:
                    raise

    def close(self):
        if self._stream is not None:
            self._stream.close()
        self.drop_gw()

    def _set_wake(self, fn):
        if self._stream is not None:
            self._stream.set_wake(fn)

    def _desired_stream_session(self):
        if not self.sessions:
            return None
        if self._last_session_id in self.sessions and self.sessions[self._last_session_id].turn is not None:
            return self._last_session_id
        for acp_id, st in self.sessions.items():
            if st.turn is not None:
                return acp_id
        if self._last_session_id in self.sessions:
            return self._last_session_id
        return next(iter(self.sessions))

    def _request_stream_sync(self, immediate=False):
        if self._stream is None:
            return
        target = self._desired_stream_session()
        if target is None:
            self._stream_switch_at = None
            return
        if immediate or not self._stream.has_target():
            self._stream_switch_at = None
            self._stream.watch(target)
        else:
            self._stream_switch_at = self.clock() + self.stream_debounce

    def _stream_active_for(self, acp_id):
        return self._stream is not None and self._stream.is_watching(acp_id)

    def _resolve_stream_session(self, acp_id, payload):
        is_thread = payload.get("is_thread")
        if is_thread is False:
            return self.sessions.get(MAIN_SESSION_ID)
        target = payload.get("session_id")
        if isinstance(target, str) and target:
            if target in self.sessions:
                return self.sessions[target]
            if is_thread is True:
                return None
        return self.sessions.get(acp_id)

    def _maybe_fast_settle(self, st):
        if (
            st.turn is not None
            and st.turn.task_completed
            and st.turn.last_reply_seq > st.turn.baseline
            and st.turn.delta_done_seq >= st.turn.last_reply_seq
            and st.floor >= st.turn.delta_done_seq
            and not any(s > st.turn.baseline for s in st.pending)
            and not any(s > st.turn.baseline for s in st.stream_poll_drafts)
        ):
            self._finish_turn(st, stop_reason="end_turn")

    def _handle_stream_event(self, acp_id, data):
        ev_type = data.get("event")
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return
        if ev_type == "approvals.snapshot":
            self._next_approvals = self.clock() + self._approval_interval()
            self._update_approvals(bridge.normalize_approvals(
                payload, int(time.time() * 1000), loaded_threads=self.sessions))
            return
        st = self._resolve_stream_session(acp_id, payload)
        if ev_type == "service.notice":
            if st is None or st.turn is None:
                st = next((s for s in self.sessions.values() if s.turn is not None), None)
            if st is None or st.turn is None:
                return
            message = str(payload.get("message") or "").strip()
            if not message:
                return
            code = payload.get("code")
            label = f"Service notice ({code}): {message}" if code is not None else f"Service notice: {message}"
            self._emit_chunk(st.acp_id, "agent_thought_chunk", f"notice-{st.turn.baseline}", f"- {label}\n")
            self._extend_inactivity(st)
            return
        if st is None:
            return
        if ev_type == "agent.status":
            if st.turn is None:
                return
            code = str(payload.get("activity_code") or "").strip().lower()
            if code != "working":
                return
            st.turn.task_completed = False
            text = str(payload.get("activity_text") or "").strip()
            if not text or text.lower() == f"is {code}":
                return
            if text == st.last_activity:
                return
            st.last_activity = text
            msg_id = payload.get("message_id") or f"status-{st.turn.baseline}"
            self._emit_chunk(st.acp_id, "agent_thought_chunk", msg_id, f"- {text}\n")
            self._extend_inactivity(st)
            return
        if ev_type == "task.status":
            count = payload.get("active_subagent_count")
            if _non_neg_int(count):
                if count > 0 and count != st.last_subagent_count:
                    st.last_subagent_count = count
                    if st.turn is not None:
                        self._emit_chunk(
                            st.acp_id,
                            "agent_thought_chunk",
                            f"status-{st.turn.baseline}",
                            f"- Active subagents: {count}\n",
                        )
                        self._extend_inactivity(st)
                elif count == 0:
                    st.last_subagent_count = 0
            if st.turn is not None:
                status = str(payload.get("status") or "").strip().lower()
                if status in ("pending_init", "running"):
                    st.turn.task_completed = False
                    self._extend_inactivity(st)
                elif status == "completed":
                    st.turn.task_completed = True
                    self._maybe_fast_settle(st)
            return
        if ev_type == "delta.message_start":
            seq = payload.get("message_seq")
            if _pos_int(seq) and (seq > st.floor or seq in st.pending):
                if seq in st.text_sealed:
                    return
                mid = payload.get("message_id")
                if isinstance(mid, str) and mid:
                    st.delta_msg_ids[seq] = mid
                st.pending.setdefault(seq, "")
                st.delta_texts[seq] = ""
                st.delta_seqs.pop(seq, None)
                st._cap_pending()
                st.last_activity = None
                if st.turn is not None:
                    st.turn.task_completed = False
                    if st.turn.last_reply_seq != 0 and seq > st.turn.last_reply_seq:
                        st.turn.extend_deadline(self.clock() + self.settle)
                self._extend_inactivity(st)
            return
        if ev_type == "delta.text_append":
            seq = payload.get("message_seq")
            text = payload.get("text")
            if _pos_int(seq) and isinstance(text, str) and text and (seq > st.floor or seq in st.pending):
                if seq in st.text_sealed:
                    return
                mid = payload.get("message_id") or st.delta_msg_ids.get(seq) or f"assistant-{seq}"
                st.delta_msg_ids[seq] = mid
                st.pending.setdefault(seq, "")
                dseq = payload.get("seq")
                if _pos_int(dseq):
                    prev_dseq = st.delta_seqs.get(seq)
                    if prev_dseq is not None:
                        if dseq == prev_dseq and st.delta_texts.get(seq, "").endswith(text):
                            self._extend_inactivity(st)
                            return
                        if dseq < prev_dseq:
                            st.delta_texts[seq] = ""
                    st.delta_seqs[seq] = dseq
                buf = st.delta_texts.get(seq, "") + text
                st.delta_texts[seq] = buf
                prev = st.draft_texts.get(seq, "")
                delta = ""
                if not prev or buf.startswith(prev):
                    delta = buf[len(prev):]
                    st.draft_texts[seq] = buf
                st._cap_pending()
                if delta:
                    self._emit_chunk(st.acp_id, "agent_message_chunk", mid, delta)
                if st.turn is not None and st.turn.last_reply_seq != 0 and seq > st.turn.last_reply_seq:
                    st.turn.extend_deadline(self.clock() + self.settle)
                self._extend_inactivity(st)
            return
        if ev_type == "delta.message_done":
            seq = payload.get("message_seq")
            if not _pos_int(seq):
                return
            match_id = payload.get("message_id") or st.delta_msg_ids.get(seq)
            mid = match_id or f"assistant-{seq}"
            if (seq > st.floor or seq in st.pending or seq in st.stream_poll_drafts) and seq not in st.text_sealed:
                prev = st.draft_texts.get(seq, "")
                full = _extract_delta_done_text(payload, match_id)
                if full:
                    out_text = _separate_rewrite(prev, full, _delta_tail(prev, full))
                    st.draft_texts[seq] = full
                    st.delta_texts[seq] = full
                    if out_text:
                        self._emit_chunk(st.acp_id, "agent_message_chunk", mid, out_text)
                    # Keep seq pending until chat.history confirms so choices are never dropped.
                    st.pending.setdefault(seq, "")
                    st.text_sealed.add(seq)
                    st._cap_pending()
            if st.turn is not None and seq > st.turn.baseline:
                st.turn.delta_done_seq = max(st.turn.delta_done_seq, seq)
                self._maybe_fast_settle(st)

    def _extend_inactivity(self, st):
        if st.turn is None or st.turn.last_reply_seq != 0:
            return
        st.turn.extend_deadline(self.clock() + self.wait)

    def _drain_stream(self):
        if self._stream is None:
            return
        for kind, acp_id, gen, payload in self._stream.drain():
            if not self._stream.is_current(gen):
                continue
            if kind == "connected":
                self._stream.connected = True
            elif kind == "error":
                self._stream.connected = False
            elif kind == "auth_error":
                self._stream.mark_auth_failed()
                self._handle_auth_error(payload, self.sessions.get(acp_id))
                return
            elif kind == "event":
                self._handle_stream_event(acp_id, payload)

    def reply(self, rpc_id, result):
        self.send({"jsonrpc": "2.0", "id": rpc_id, "result": result})

    def error(self, rpc_id, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": rpc_id, "error": err})

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def _send_client_request(self, method, params, on_response, session_id=None):
        req_id = f"muse-{self._next_client_req_id}"
        self._next_client_req_id += 1
        self._pending_client_reqs[req_id] = {
            "on_response": on_response,
            "session_id": session_id,
        }
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return req_id

    def _handle_client_response(self, rpc_id, msg):
        if not isinstance(rpc_id, str):
            return
        entry = self._pending_client_reqs.pop(rpc_id, None)
        if entry is None:
            return
        try:
            entry["on_response"](msg.get("result"), msg.get("error"))
        except Exception as exc:
            print(f"client response {rpc_id} error: {type(exc).__name__}: {exc}", file=sys.stderr)

    def _error_response(self, rpc_id, exc, schedule_reconnect=True):
        if isinstance(exc, BadParams):
            self.error(rpc_id, INVALID_PARAMS, str(exc))
            return
        if isinstance(exc, AuthError):
            self.drop_gw()
            self._clear_reconnect()
            self._fail_all_turns(exc, schedule_reconnect=False)
            self.error(rpc_id, AUTH_ERROR, f"auth error: {exc} (run `muse-cli auth export`)")
            return
        if isinstance(exc, GatewayError):
            code, msg = bridge.server_reason(exc)
            detail = msg or str(exc)
            data = {"status": exc.status}
            if code:
                data["code"] = code
            self.error(rpc_id, GATEWAY_ERROR, detail, data=data)
            return
        if isinstance(exc, TimeoutError):
            if schedule_reconnect:
                self._ensure_reconnect()
            self.error(rpc_id, TIMEOUT_ERROR, str(exc))
            return
        if isinstance(exc, _TRANSIENT_NET):
            self.drop_gw()
            if schedule_reconnect:
                self._schedule_reconnect()
            code = TIMEOUT_ERROR if is_timeout(exc) else GATEWAY_ERROR
            self.error(rpc_id, code, error_text(exc))
            return
        self.drop_gw()
        self._fail_all_turns(exc, schedule_reconnect=False)
        self.error(rpc_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    def handle_line(self, raw):
        try:
            msg = json.loads(raw, parse_constant=_reject_json_constant)
        except ValueError as e:
            self.error(None, PARSE_ERROR, f"Parse error: {e}")
            return
        if not isinstance(msg, dict):
            self.error(None, INVALID_REQUEST, "Invalid Request: expected object")
            return
        has_id = "id" in msg
        rpc_id = msg.get("id")
        if has_id and "method" not in msg and ("result" in msg or "error" in msg):
            self._handle_client_response(rpc_id, msg)
            return
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if has_id:
                self.error(rpc_id, INVALID_REQUEST, "Invalid Request: missing method")
            return
        params = msg.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if has_id:
                self.error(rpc_id, INVALID_PARAMS, "Invalid params: expected object")
            return
        handler = self._handlers.get(method)
        if handler is None:
            if has_id:
                self.error(rpc_id, METHOD_NOT_FOUND, f"Method not found: {method}")
            return
        try:
            result = handler(params, rpc_id if has_id else None)
        except Exception as exc:
            if has_id:
                self._error_response(rpc_id, exc)
            else:
                print(f"notification {method} error: {type(exc).__name__}: {error_text(exc)}", file=sys.stderr)
            return
        if has_id and result is not _DEFERRED:
            self.reply(rpc_id, result)

    def h_initialize(self, params, rpc_id):
        # Never connect to the Gateway during initialize: auth expiry must not
        # look like a startup crash to ACP clients.
        caps = params.get("clientCapabilities")
        elic = caps.get("elicitation") if isinstance(caps, dict) else None
        self.supports_elicitation_form = isinstance(elic, dict) and isinstance(elic.get("form"), dict)
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentInfo": {
                "name": "muse",
                "title": "Muse",
                "version": __version__,
            },
            "agentCapabilities": {
                "loadSession": True,
                "sessionCapabilities": {
                    "list": {},
                    "delete": {},
                },
                "promptCapabilities": {
                    "image": False,
                    "audio": False,
                    "embeddedContext": False,
                },
            },
        }

    def _ensure_session(self, acp_id):
        st = self.sessions.get(acp_id)
        if st is None:
            st = _SessionState(acp_id, _gw_sid(acp_id))
            self.sessions[acp_id] = st
        self._last_session_id = acp_id
        self._sync_idle_drop()
        return st

    def _load_cwds(self):
        if not self.cwd_file or not os.path.exists(self.cwd_file):
            return {}
        try:
            with open(self.cwd_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as e:
            print(f"warning: could not read {self.cwd_file}: {e}", file=sys.stderr)
            return {}
        if not isinstance(data, dict):
            print(f"warning: expected JSON object in {self.cwd_file}", file=sys.stderr)
            return {}
        out = {}
        for k, v in data.items():
            norm = _norm_abs_cwd(v)
            if isinstance(k, str) and k and norm is not None:
                out[k] = norm
        return out

    def _save_cwds(self):
        if not self.cwd_file:
            return
        try:
            cli._write_atomic(
                self.cwd_file,
                json.dumps(self._cwds, indent=2, sort_keys=True).encode("utf-8"),
            )
        except OSError as e:
            print(f"warning: could not write {self.cwd_file}: {e}", file=sys.stderr)

    def _drop_cwd(self, acp_id):
        if self._cwds.pop(acp_id, None) is not None:
            self._save_cwds()

    def h_session_list(self, params, rpc_id):
        filter_cwd = _opt_abs_cwd(params)
        filter_key = _cwd_key(filter_cwd) if filter_cwd is not None else None
        fallback_cwd = os.getcwd()
        try:
            d = self._call_retry(lambda gw: gw.call_json("sessions.list"))
        finally:
            self._sync_idle_drop()
        rows = [bridge.to_session(s) for s in d.get("sessions", []) if not s.get("archived")]
        out = []
        for r in bridge.sort_sessions(rows):
            acp_id = MAIN_SESSION_ID if r["session_id"] is None else r["session_id"]
            title = "main chat" if r["session_id"] is None else r["title"]
            bound_cwd = self._cwds.get(acp_id)
            if filter_key is not None:
                if bound_cwd is None or _cwd_key(bound_cwd) != filter_key:
                    continue
                entry_cwd = bound_cwd
            else:
                entry_cwd = bound_cwd if bound_cwd is not None else fallback_cwd
            self.titles[acp_id] = title
            entry = {
                "sessionId": acp_id,
                "cwd": entry_cwd,
                "title": title,
            }
            updated = _iso_ms(r.get("updated_at_ms"))
            if updated is not None:
                entry["updatedAt"] = updated
            out.append(entry)
        return {"sessions": out}

    def h_session_new(self, params, rpc_id):
        cwd = _opt_abs_cwd(params)
        d = cli.start_session(self.gw(), None)
        sid = d.get("session_id") or d.get("id") if isinstance(d, dict) else None
        if not isinstance(sid, str) or not sid:
            raise GatewayError(-1, "session.start returned no session id")
        self._ensure_session(sid)
        if cwd is not None:
            self._cwds[sid] = cwd
            self._save_cwds()
        self._last_session_id = sid
        if isinstance(d.get("title"), str) and d.get("title"):
            self.titles[sid] = d["title"]
        self._request_stream_sync(immediate=False)
        return {"sessionId": sid, "configOptions": STATIC_MODEL_OPTION}

    def _update(self, acp_id, update):
        self.notify("session/update", {"sessionId": acp_id, "update": update})

    def _emit_chunk(self, acp_id, kind, message_id, text):
        if not text:
            return
        self._update(acp_id, {
            "sessionUpdate": kind,
            "messageId": message_id,
            "content": {"type": "text", "text": text},
        })

    def _history_page(self, gw_sid, limit, gw=None, before_seq=None):
        body = {"limit": limit}
        if gw_sid:
            body["session_id"] = gw_sid
        if before_seq is not None:
            body["before_seq"] = before_seq
        d = (gw or self.gw()).call_json("chat.history", body=body)
        raw = d.get("chat_events")
        return (raw if isinstance(raw, list) else []), bool(d.get("has_more"))

    def _full_history(self, gw_sid):
        by_seq = {}
        no_seq = {}
        before_seq = None
        for _ in range(MAX_HISTORY_PAGES):
            page, has_more = self._call_retry(
                lambda gw, _b=before_seq: self._history_page(gw_sid, HISTORY_LIMIT, gw=gw, before_seq=_b)
            )
            if not page:
                break
            seqs = []
            for ev in page:
                if not isinstance(ev, dict):
                    continue
                seq = bridge._num(ev.get("seq"))
                if seq is not None and seq > 0:
                    # Keep the newest snapshot when overlapping pages share a seq.
                    by_seq.setdefault(seq, ev)
                    seqs.append(seq)
                else:
                    mid = ev.get("message_id")
                    key = mid if isinstance(mid, str) and mid else json.dumps(ev, sort_keys=True)
                    no_seq.setdefault(key, ev)
            if not has_more or not seqs:
                break
            oldest = min(seqs)
            if before_seq is not None and oldest >= before_seq:
                break
            before_seq = oldest
        return sorted([*by_seq.values(), *no_seq.values()], key=lambda e: bridge._num(e.get("seq")) or 0)

    def _msg_id(self, m):
        return m.get("id") or f"{m['role']}-{m.get('seq') or 0}"

    def _chunk_kind(self, m):
        if m["role"] == "user":
            return "user_message_chunk"
        if m.get("commentary"):
            return "agent_thought_chunk"
        return "agent_message_chunk"

    def _finish_turn(self, st, stop_reason=None, exc=None, schedule_reconnect=True):
        if st is None or st.turn is None:
            return False
        turn, st.turn = st.turn, None
        st.next_poll = self.clock() + self.idle_poll
        if exc is not None:
            self._error_response(turn.rpc_id, exc, schedule_reconnect=schedule_reconnect)
        else:
            self.reply(turn.rpc_id, {"stopReason": stop_reason})
        if self._stream is not None and self.sessions and not isinstance(exc, AuthError):
            self._request_stream_sync(immediate=False)
        return True

    def _fail_all_turns(self, exc, schedule_reconnect=True):
        failed = False
        for other in list(self.sessions.values()):
            if self._finish_turn(other, exc=exc, schedule_reconnect=schedule_reconnect):
                failed = True
        return failed

    def _handle_auth_error(self, exc, st=None):
        self.drop_gw()
        self._clear_reconnect()
        if self._stream is not None:
            self._stream.mark_auth_failed()
            self._stream.stop()
        st_had_turn = st is not None and st.turn is not None
        idle_st = next((s for s in self.sessions.values() if s.turn is None), None)
        self._fail_all_turns(exc, schedule_reconnect=False)
        if st is not None:
            if not st_had_turn:
                self._emit_auth_error(st, exc)
        elif idle_st is not None:
            self._emit_auth_error(idle_st, exc)
        elif not self.sessions:
            self._emit_auth_error(None, exc)

    def _chat_stream_body(self, gw_sid, text):
        body = {
            "items": [{"type": "text", "text": text}],
            "node_id": self.config()["node_id"],
            "capabilities": {},
        }
        if gw_sid:
            body["session_id"] = gw_sid
        return body

    def _oneof_elicitation_params(self, acp_id, message, field_key, title, one_of):
        return {
            "sessionId": acp_id,
            "mode": "form",
            "message": message,
            "requestedSchema": {
                "type": "object",
                "properties": {
                    field_key: {
                        "type": "string",
                        "title": title,
                        "oneOf": one_of,
                    }
                },
                "required": [field_key],
            },
        }

    def _bump_turn_deadline(self, st, seq, m, ev, now, final):
        if st.turn is None or seq <= st.turn.baseline:
            return
        if m.get("commentary"):
            if seq <= st.turn.last_reply_seq:
                return
            if final:
                st.turn.set_deadline(now + self.wait)
            else:
                st.turn.extend_deadline(now + self.wait)
        elif not final or cli.is_reply(ev, st.turn.baseline):
            if final:
                st.turn.last_reply_seq = max(st.turn.last_reply_seq, seq)
                st.turn.set_deadline(now + self.settle)
                self._maybe_fast_settle(st)
            else:
                st.turn.extend_deadline(now + self.settle)

    def _forget_session(self, acp_id, stop_reason=None, exc=None):
        self._finish_turn(self.sessions.pop(acp_id, None), stop_reason=stop_reason, exc=exc)
        self.titles.pop(acp_id, None)
        self._drop_cwd(acp_id)
        if self._last_session_id == acp_id:
            self._last_session_id = None
        for aid, row in list(self._approval_rows.items()):
            if row.get("session_id") == acp_id:
                self._approval_rows.pop(aid, None)
                self._resolved_approvals.pop(aid, None)
                self._clear_approval_req(aid)
        self._clear_session_requests(acp_id)
        self._prompted_choices = {k for k in self._prompted_choices if k[0] != acp_id}
        self._sync_idle_drop()
        if self._stream is not None:
            if not self.sessions:
                self._stop_stream()
            else:
                self._request_stream_sync(immediate=False)

    def _clear_session_requests(self, acp_id):
        for aid, pending in list(self._pending_approvals.items()):
            if pending["target"] == acp_id:
                self._clear_approval_req(aid)
        for req_id, entry in list(self._pending_client_reqs.items()):
            if entry.get("session_id") == acp_id:
                self._pending_client_reqs.pop(req_id, None)

    def h_session_load(self, params, rpc_id):
        acp_id = _req_str(params, "sessionId")
        gw_sid = _gw_sid(acp_id)
        events = self._full_history(gw_sid)
        old = self.sessions.get(acp_id)
        st = _SessionState(acp_id, gw_sid)
        st.prime(events)
        if old is not None:
            final_seqs = {ev.get("seq") or 0 for ev in events if not _is_pending_assistant(ev)}
            for seq, seen in old.pending.items():
                if seq not in final_seqs:
                    st.pending.setdefault(seq, seen)
                    if seq in old.draft_texts:
                        st.draft_texts[seq] = old.draft_texts[seq]
                    if seq in old.delta_msg_ids:
                        st.delta_msg_ids[seq] = old.delta_msg_ids[seq]
                    if seq in old.delta_texts:
                        st.delta_texts[seq] = old.delta_texts[seq]
                    if seq in old.delta_seqs:
                        st.delta_seqs[seq] = old.delta_seqs[seq]
                    if seq in old.text_sealed:
                        st.text_sealed.add(seq)
            for seq, seen in old.stream_poll_drafts.items():
                if seq not in final_seqs:
                    st.stream_poll_drafts.setdefault(seq, seen)
            st._cap_pending()
        now = self.clock()
        if old is not None and old.turn is not None:
            # Preserve an active turn and monotonic floor across session/load.
            st.floor = max(st.floor, old.floor)
            st.turn = old.turn
            st.last_activity = old.last_activity
            st.last_subagent_count = old.last_subagent_count
            for ev in events:
                seq = ev.get("seq") or 0
                if seq > st.turn.baseline and _display_text_ready(ev) and cli.is_reply(ev, st.turn.baseline):
                    st.turn.last_reply_seq = max(st.turn.last_reply_seq, seq)
                    st.turn.deadline = min(st.turn.deadline, now + self.settle)
            st.next_poll = now + self.send_poll
        else:
            st.next_poll = now + self.idle_poll
        self.sessions[acp_id] = st
        self._last_session_id = acp_id
        self._sync_idle_drop()
        self._request_stream_sync(immediate=False)
        title = self.titles.get(acp_id)
        if title:
            self._update(acp_id, {"sessionUpdate": "session_info_update", "title": title})
        for ev in events:
            m = bridge.to_message(ev)
            if m is None or not m["text"] or not _is_final_message(m, ev):
                continue
            self._emit_chunk(acp_id, self._chunk_kind(m), self._msg_id(m), m["text"])
        return {"configOptions": STATIC_MODEL_OPTION}

    def h_session_delete(self, params, rpc_id):
        acp_id = _req_str(params, "sessionId")
        if acp_id == MAIN_SESSION_ID:
            raise BadParams("cannot delete the main chat")
        cli.session_op(self.gw(), "delete", acp_id)
        self._forget_session(acp_id, stop_reason="cancelled")
        return {}

    def _baseline(self, gw_sid, known_max):
        evs, _ = self._call_retry(lambda gw: self._history_page(gw_sid, 1, gw=gw))
        return max([e.get("seq") or 0 for e in evs] or [known_max])

    def _resolve_prompt_text(self, blocks):
        parts = []
        for block in blocks:
            if not isinstance(block, dict):
                raise BadParams("each prompt entry must be a content block object")
            btype = block.get("type")
            if btype == "text":
                t = block.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif btype == "resource_link":
                parts.append(_resolve_resource_link(block.get("uri")))
            else:
                raise BadParams(f"unsupported content block type {btype!r} in v1")
        return "\n\n".join(parts)

    def h_session_prompt(self, params, rpc_id):
        if rpc_id is None:
            print("ignoring session/prompt notification without id", file=sys.stderr)
            return _DEFERRED
        acp_id = _req_str(params, "sessionId")
        prompt = params.get("prompt")
        if not isinstance(prompt, list):
            raise BadParams("'prompt' must be a list of content blocks")
        text = self._resolve_prompt_text(prompt)
        if not text.strip():
            raise BadParams("prompt must contain text or a readable resource_link")
        existing = self.sessions.get(acp_id)
        gw_sid = _gw_sid(acp_id)
        known_max = existing.max_seq() if existing is not None else 0
        baseline = self._baseline(gw_sid, known_max)
        body = self._chat_stream_body(gw_sid, text)
        self.gw()._open("chat.stream", body=body)
        # Mutate session state only after chat.stream succeeds so errors leave
        # any existing turn and floor untouched.
        st = self._ensure_session(acp_id)
        # A form can outlive end_turn while the user considers a quick reply.
        self._clear_session_requests(acp_id)
        self._finish_turn(st, stop_reason="cancelled")
        st.floor = max(st.floor, baseline)
        st.primed = True
        st.poll_failures = 0
        now = self.clock()
        st.turn = _InFlightTurn(rpc_id, baseline, now + self.wait, hard_deadline=now + self.max_wait)
        st.last_activity = None
        st.last_subagent_count = 0
        st.next_poll = now + self.send_poll
        self._request_stream_sync(immediate=True)
        return _DEFERRED

    def h_session_cancel(self, params, rpc_id):
        acp_id = params.get("sessionId")
        if not isinstance(acp_id, str) or not acp_id:
            return None
        st = self.sessions.get(acp_id)
        self._clear_session_requests(acp_id)
        if not self._finish_turn(st, stop_reason="cancelled"):
            return None
        if self._gw is not None:
            try:
                body = {"session_id": st.gw_sid} if st.gw_sid else {}
                self._gw.call_json("chat.cancel", body=body)
            except Exception:
                # Best-effort only: chat.cancel payload varies across VMs and
                # must never block or undo local cancellation.
                pass
        return None

    def _apply_events(self, st, events, now):
        for ev in sorted(events, key=lambda e: bridge._num(e.get("seq")) or 0):
            ev_seq = bridge._num(ev.get("seq")) or 0
            m = bridge.to_message(ev)
            if m is None:
                if (ev_seq in st.pending or ev_seq in st.stream_poll_drafts) and not _is_pending_assistant(ev):
                    st._drop_pending(ev_seq)
                    st.floor = max(st.floor, ev_seq)
                continue
            seq = m["seq"] or 0
            fresh = seq > st.floor or seq in st.pending or seq in st.stream_poll_drafts
            if not fresh:
                continue
            if _is_final_message(m, ev):
                st.floor = max(st.floor, seq)
                prev = st.draft_texts.get(seq, "")
                sealed = seq in st.text_sealed
                mid = st.delta_msg_ids.get(seq) or self._msg_id(m)
                st._drop_pending(seq)
                if m["role"] == "assistant" and m["text"]:
                    norm_prev = _strip_placeholders(prev, m)
                    out_text = _delta_tail(norm_prev, m["text"])
                    if out_text and (not sealed or out_text.strip()):
                        out_text = _separate_rewrite(prev, m["text"], out_text)
                        self._emit_chunk(st.acp_id, self._chunk_kind(m), mid, out_text)
                if m["role"] == "assistant" and m.get("choices"):
                    self._prompt_choices(st, seq, m)
                self._bump_turn_deadline(st, seq, m, ev, now, final=True)
            elif m["role"] == "assistant":
                # Buffer mutable poll drafts and display_text_ready=False text until
                # final because ACP agent_message_chunk updates are append-only.
                if seq in st.text_sealed:
                    continue
                cur = m["text"]
                if not m.get("commentary") and self._stream_active_for(st.acp_id):
                    if seq not in st.stream_poll_drafts or cur != st.stream_poll_drafts[seq]:
                        st.stream_poll_drafts[seq] = cur
                        while len(st.stream_poll_drafts) > MAX_PENDING:
                            st.stream_poll_drafts.pop(min(st.stream_poll_drafts), None)
                        self._bump_turn_deadline(st, seq, m, ev, now, final=False)
                    continue
                st.stream_poll_drafts.pop(seq, None)
                if seq not in st.pending or cur != st.pending[seq]:
                    st.pending[seq] = cur
                    self._bump_turn_deadline(st, seq, m, ev, now, final=False)
                st._cap_pending()

    def _prompt_choices(self, st, seq, m):
        if not self.supports_elicitation_form:
            return
        acp_id = st.acp_id
        for idx, c in enumerate(m.get("choices") or []):
            opts = list(dict.fromkeys(o for o in (c.get("options") or []) if isinstance(o, str)))
            if not opts or c.get("selected"):
                continue
            wid = c.get("id")
            key = (acp_id, wid if isinstance(wid, str) and wid else f"seq-{seq}-{idx}")
            if key in self._prompted_choices:
                continue
            self._prompted_choices.add(key)
            allowed = set(opts)

            def on_response(result, error, _acp_id=acp_id, _allowed=allowed):
                if error or not isinstance(result, dict) or result.get("action") != "accept":
                    return
                content = result.get("content")
                picked = content.get("choice") if isinstance(content, dict) else None
                if not isinstance(picked, str) or picked not in _allowed:
                    return
                cur = self.sessions.get(_acp_id)
                if cur is None:
                    return
                body = self._chat_stream_body(cur.gw_sid, picked)
                try:
                    self.gw()._open("chat.stream", body=body)
                except AuthError as e:
                    self._handle_auth_error(e, cur)
                except Exception as e:
                    print(f"choice reply error ({_acp_id}): {type(e).__name__}: {error_text(e)}", file=sys.stderr)
                else:
                    cur.next_poll = self.clock() + self.send_poll

            prompt_text = m["text"].strip() if m.get("text") else ""
            if not prompt_text or len(prompt_text) > 200:
                prompt_text = "Choose an option"
            self._send_client_request(
                "elicitation/create",
                self._oneof_elicitation_params(
                    acp_id,
                    prompt_text,
                    "choice",
                    "Options",
                    [{"const": o, "title": o} for o in opts],
                ),
                on_response,
                session_id=acp_id,
            )

    def _emit_auth_error(self, st, exc):
        self._auth_err_seq += 1
        msg = f"auth error: {exc} (run `muse-cli auth export`)"
        print(msg, file=sys.stderr)
        if st is not None:
            self._emit_chunk(st.acp_id, "agent_message_chunk", f"auth-error-{self._auth_err_seq}", msg)

    def _reconnect(self):
        try:
            self.gw()
        except AuthError as e:
            self.drop_gw()
            self._clear_reconnect()
            first = next(iter(self.sessions.values()), None)
            had_turn = any(s.turn is not None for s in self.sessions.values())
            self._fail_all_turns(e, schedule_reconnect=False)
            if not had_turn:
                self._emit_auth_error(first, e)
        except Exception as e:
            self.drop_gw()
            self._schedule_reconnect()
            print(f"reconnect error (retry in {self.backoff}s): {error_text(e)}", file=sys.stderr)

    def _record_poll_failure(self, st, exc, label):
        st.poll_failures += 1
        print(f"poll error ({st.acp_id}, {st.poll_failures}/{MAX_POLL_FAILURES}): {label}", file=sys.stderr)
        if self._gw is None or st.poll_failures >= MAX_POLL_FAILURES:
            st.poll_failures = 0
            self.drop_gw()
            self._fail_all_turns(exc, schedule_reconnect=False)
            self._schedule_reconnect()

    def _poll_session(self, st):
        try:
            events, _ = self._call_retry(lambda gw: self._history_page(st.gw_sid, POLL_LIMIT, gw=gw))
        except AuthError as e:
            self._handle_auth_error(e, st)
            return
        except GatewayError as e:
            if st.gw_sid and chat.is_not_found(e):
                self._forget_session(st.acp_id, exc=e)
                return
            self._record_poll_failure(st, e, str(e))
            return
        except Exception as e:
            self._record_poll_failure(st, e, f"{type(e).__name__}: {error_text(e)}")
            return
        else:
            st.poll_failures = 0
            self._apply_events(st, events, self.clock())
        finally:
            if st.acp_id in self.sessions:
                st.next_poll = self.clock() + (self.send_poll if st.turn else self.idle_poll)

    def _route_approval_session(self, row):
        sid = row.get("session_id")
        if sid and sid in self.sessions:
            return sid
        if self._last_session_id in self.sessions and self.sessions[self._last_session_id].turn is not None:
            return self._last_session_id
        for acp_id, st in self.sessions.items():
            if st.turn is not None:
                return acp_id
        if self._last_session_id in self.sessions:
            return self._last_session_id
        if MAIN_SESSION_ID in self.sessions:
            return MAIN_SESSION_ID
        if self.sessions:
            return next(iter(self.sessions))
        return None

    def _has_pending_approval(self, acp_id):
        for aid, pending in self._pending_approvals.items():
            if pending["target"] == acp_id and aid in self._approval_rows:
                return True
        return False

    def _refresh_turn_wait(self, acp_id):
        st = self.sessions.get(acp_id)
        if st is not None and st.turn is not None and st.turn.last_reply_seq == 0:
            st.turn.extend_deadline(self.clock() + self.wait)

    def _clear_approval_req(self, aid):
        pending = self._pending_approvals.pop(aid, None)
        if pending is None:
            return None
        self._pending_client_reqs.pop(pending["req_id"], None)
        return pending["target"]

    def _expire_approvals(self):
        now_ms = int(time.time() * 1000)
        for aid, row in list(self._approval_rows.items()):
            if bridge.approval_expired(row.get("expires_at_ms"), now_ms):
                self._approval_rows.pop(aid, None)
                self._resolved_approvals.pop(aid, None)
                target = self._clear_approval_req(aid)
                if target:
                    self._refresh_turn_wait(target)

    def _update_approvals(self, rows):
        incoming = {r["id"]: r for r in rows}
        for aid in list(self._pending_approvals):
            row = incoming.get(aid)
            if row is None or self._pending_approvals[aid]["row"] != row:
                target = self._clear_approval_req(aid)
                if target:
                    self._refresh_turn_wait(target)
        for aid in list(self._resolved_approvals):
            row = incoming.get(aid)
            if row is None or self._resolved_approvals[aid] != row:
                self._resolved_approvals.pop(aid, None)
        self._approval_rows = incoming
        for row in rows:
            aid = row["id"]
            if not row["options"] or aid in self._pending_approvals or self._resolved_approvals.get(aid) == row:
                continue
            target = self._route_approval_session(row)
            if target is not None:
                self._prompt_approval(target, row)

    def _prompt_approval(self, acp_id, row):
        aid = row["id"]
        opts = row["options"]
        kinds = [_perm_kind(o["kind"]) for o in opts]
        has_scope = any(o.get("scope") for o in opts)
        dup_kinds = len(set(kinds)) != len(kinds)
        use_form = self.supports_elicitation_form and (len(opts) > 2 or has_scope or dup_kinds)
        option_map = {}
        one_of = []
        perm_options = []
        for opt, pkind in zip(opts, kinds):
            scope = opt.get("scope")
            opt_key = f"{opt['kind']}:{scope}" if scope else opt["kind"]
            option_map[opt_key] = opt
            choice = {"const": opt_key, "title": opt["label"]}
            if scope:
                choice["description"] = f"Scope: {scope}"
            one_of.append(choice)
            perm_options.append({"optionId": opt_key, "name": opt["label"], "kind": pkind})

        message = _approval_message(row, include_details=use_form)

        def on_response(result, error):
            target = self._clear_approval_req(aid)
            if target:
                self._refresh_turn_wait(target)
            if error or not isinstance(result, dict):
                self._resolved_approvals[aid] = row
                return
            if use_form:
                if result.get("action") != "accept":
                    self._resolved_approvals[aid] = row
                    return
                content = result.get("content")
                selected_key = content.get("decision") if isinstance(content, dict) else None
            else:
                outcome = result.get("outcome")
                if not isinstance(outcome, dict) or outcome.get("outcome") != "selected":
                    self._resolved_approvals[aid] = row
                    return
                selected_key = outcome.get("optionId")
            opt = option_map.get(selected_key) if isinstance(selected_key, str) else None
            if opt is None:
                self._resolved_approvals[aid] = row
                return
            if self._decide_approval(aid, row, opt, target or acp_id):
                self._resolved_approvals[aid] = row
            else:
                self._resolved_approvals.pop(aid, None)

        if use_form:
            req_id = self._send_client_request(
                "elicitation/create",
                self._oneof_elicitation_params(
                    acp_id,
                    message,
                    "decision",
                    row.get("action") or "Decision",
                    one_of,
                ),
                on_response,
                session_id=acp_id,
            )
        else:
            raw_input = {"action": row.get("action") or row["title"]}
            if row.get("summary"):
                raw_input["summary"] = row["summary"]
            if row.get("details"):
                raw_input["details"] = row["details"]
            req_id = self._send_client_request(
                "session/request_permission",
                {
                    "sessionId": acp_id,
                    "toolCall": {
                        "toolCallId": f"approval-{aid}",
                        "title": message,
                        "kind": "execute",
                        "rawInput": raw_input,
                    },
                    "options": perm_options,
                },
                on_response,
                session_id=acp_id,
            )
        self._pending_approvals[aid] = {"req_id": req_id, "row": row, "target": acp_id}

    def _decide_approval(self, aid, expected_row, opt, acp_id):
        self._expire_approvals()
        cur = self._approval_rows.get(aid)
        if cur is None or cur != expected_row:
            return True
        decision = opt["kind"]
        scope = opt.get("scope")
        body = bridge.approval_decide_body(aid, decision, cur.get("revision"), scope)
        try:
            self._call_retry(lambda gw: gw.call_json("egress.approval.decide", path_params={"approval_id": aid}, body=body))
            return True
        except AuthError as e:
            self._handle_auth_error(e, self.sessions.get(acp_id))
            return False
        except Exception as e:
            print(f"approval decide error ({aid}): {type(e).__name__}: {error_text(e)}", file=sys.stderr)
            self._ensure_reconnect()
            return False

    def _approval_interval(self):
        if self._stream is not None and self._stream.connected:
            return max(self.approval_poll * 6, 30.0)
        return self.approval_poll

    def _poll_approvals(self):
        self._next_approvals = self.clock() + self._approval_interval()
        try:
            d = self.gw().call_json("egress.approvals", body={}, timeout=5)
        except AuthError as e:
            self._handle_auth_error(e)
            return
        except Exception:
            # Sentinel may be absent for an account; keep chat online and retry.
            self._approval_failures += 1
            self._next_approvals = self.clock() + min(
                BACKOFF_MAX, self.approval_poll * 2 ** min(self._approval_failures, 4)
            )
            return
        self._approval_failures = 0
        self._update_approvals(bridge.normalize_approvals(
            d, int(time.time() * 1000), loaded_threads=self.sessions))

    def next_wake(self):
        now = self.clock()
        times = [now + 1.0]
        if self.reconnect_at is not None:
            times.append(self.reconnect_at)
        elif self._gw is not None:
            if self._idle_drop_at is not None:
                times.append(self._idle_drop_at)
            if self.sessions:
                times.append(self._next_approvals)
            for st in self.sessions.values():
                times.append(st.next_poll)
        for st in self.sessions.values():
            if st.turn is not None:
                times.append(st.turn.deadline)
        if self._stream is not None and self._stream_switch_at is not None:
            times.append(self._stream_switch_at)
        return min(times)

    def _expire_turns(self, now):
        for st in list(self.sessions.values()):
            if st.turn is not None and now >= st.turn.deadline:
                if st.turn.last_reply_seq == 0:
                    if self._has_pending_approval(st.acp_id):
                        st.turn.deadline = now + self.wait
                    else:
                        self._finish_turn(
                            st,
                            exc=TimeoutError(f"timed out after {self.wait:g}s waiting for reply"),
                            schedule_reconnect=False,
                        )
                else:
                    self._finish_turn(st, stop_reason="end_turn")

    def tick(self):
        self._drain_stream()
        self._expire_approvals()
        now = self.clock()
        if self._stream is not None and self._stream_switch_at is not None and now >= self._stream_switch_at:
            self._stream_switch_at = None
            target = self._desired_stream_session()
            if target is not None:
                self._stream.watch(target)
        if self.reconnect_at is not None:
            if not self.sessions:
                self._sync_idle_drop()
                return
            if now >= self.reconnect_at:
                self._reconnect()
                now = self.clock()
        if self._gw is not None:
            if not self.sessions:
                if self._idle_drop_at is not None and now >= self._idle_drop_at:
                    self.drop_gw()
                return
            self._idle_drop_at = None
            if now >= self._next_approvals:
                self._poll_approvals()
                now = self.clock()
            for st in list(self.sessions.values()):
                if self._gw is None:
                    break
                if st.acp_id not in self.sessions:
                    continue
                if now >= st.next_poll:
                    self._poll_session(st)
                    now = self.clock()
        self._expire_turns(self.clock())
        self._expire_approvals()


_DEFERRED = object()


def serve(server, fd):
    """Read NDJSON JSON-RPC messages from fd until EOF."""
    q = queue.Queue()

    def reader():
        # os.read avoids daemon-thread exit deadlocks on buffered sys.stdin.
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
    server._set_wake(lambda: q.put(""))
    try:
        while True:
            timeout = min(1.0, max(0.01, server.next_wake() - server.clock()))
            try:
                raw = q.get(timeout=timeout)
            except queue.Empty:
                raw = ""
            if raw is None:
                break
            if raw:
                server.handle_line(raw)
            server.tick()
    finally:
        server.close()


def make_server(send, demo=False, clock=time.monotonic, settle=None):
    if demo:
        from .demo import DemoGateway, World
        try:
            speed = float(os.environ.get("MUSE_CLI_DEMO_SPEED") or 1)
        except ValueError:
            speed = 1.0
        speed = speed if math.isfinite(speed) and speed > 0 else 1.0
        speed = max(0.1, speed)
        world = World(clock, speed)
        srv = Server(
            send,
            clock=clock,
            connect=lambda cfg: DemoGateway(world),
            cfg={"node_id": "demo-node", "cookies_file": ""},
            settle=settle,
        )
        srv.send_poll = 0.08 / speed
        srv.idle_poll = 2.0 / speed
        return srv
    return Server(
        send,
        clock=clock,
        settle=settle,
        cwd_file=os.path.join(cli.CONFIG_DIR, "acp-cwds.json"),
        stream_connect=cli.connect,
    )


def main_cmd(args):
    demo = getattr(args, "demo", False) or os.environ.get("MUSE_CLI_DEMO") == "1"
    writer = bridge.Writer(bridge.isolate_stdout())
    server = make_server(writer.send, demo=demo)
    try:
        serve(server, bridge.isolate_stdin())
    finally:
        try:
            writer.fh.close()
        except OSError:
            pass
