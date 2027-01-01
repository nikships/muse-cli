"""muse-cli: CLI for your personal muse.ai agent. No browser needed after cookie export.

One-time setup:
  1. Log in at https://muse.ai/ in Chrome, Brave, Arc or Edge.
  2. muse-cli auth export   # saves session cookies locally (chmod 600)
On Linux/Windows `auth export` needs agent-browser and Chrome remote debugging
instead; it prints those steps when something is missing.

Then: muse-cli status | muse-cli threads | muse-cli history | muse-cli send "hello" | ...
"""
import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone
import shutil
import stat
import sys
import tempfile
import time
import urllib.parse

from curl_cffi import CurlError

from . import __version__, browsers
from .gateway import (Gateway, AuthError, GatewayError, RETRYABLE_UPGRADE_STATUS,
                      error_text, fetch_access_token, fetch_hatch_token, fetch_session_info,
                      is_timeout, load_cookies)
from .update import cmd_update, finish_update_check, start_update_check

CONFIG_DIR = os.path.expanduser("~/.config/muse-cli")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
COOKIES_FILE = os.path.join(CONFIG_DIR, "cookies.txt")
TOKENS_FILE = os.path.join(CONFIG_DIR, "tokens.json")
TOKEN_TTL = 15 * 60  # seconds a cached gateway token is tried before refetching


def load_config():
    import secrets
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8-sig") as fh:
                cfg = json.load(fh)
        except ValueError:
            cfg = None
        if not isinstance(cfg, dict):
            raise AuthError(f"{CONFIG_FILE} is damaged; correct it, or delete it to start with default settings")
    changed = False
    cfg.setdefault("cookies_file", COOKIES_FILE)
    if "vm_id" not in cfg and os.environ.get("MUSE_VM_ID"):
        cfg["vm_id"] = os.environ["MUSE_VM_ID"]
    if "node_id" not in cfg:
        if os.environ.get("MUSE_NODE_ID"):
            cfg["node_id"] = os.environ["MUSE_NODE_ID"]
        else:
            cfg["node_id"] = secrets.token_hex(8)
            changed = True
    if changed:
        _write_atomic(CONFIG_FILE, json.dumps(cfg, indent=2).encode())
    return cfg


def connect(cfg):
    if not os.path.exists(cfg["cookies_file"]):
        raise AuthError(
            f"no cookies at {cfg['cookies_file']}. Run `muse-cli auth export` "
            "after logging in at https://muse.ai/ in your browser, "
            "and follow the setup steps it prints.")
    cookies = load_cookies(cfg["cookies_file"])
    if not cookies.strip():
        raise AuthError(f"cookies file {cfg['cookies_file']} is empty; run `muse-cli auth export`")
    # Three HTTPS round trips (session, auth/check, hatch/token) are most of a
    # connect, about 2.3 s of 2.8 s, and their answers outlive one command.
    # A stale cached token is refused fast (403 on the WebSocket upgrade).
    # A timeout or a server outage won't be fixed by fetching fresh tokens.
    cached = _cached_tokens(cookies)
    if cached and cfg.get("vm_id") in (None, cached["vm_id"]):
        try:
            return Gateway(cookies, **cached)
        except TimeoutError:
            raise
        except GatewayError as e:
            # 429: the tokens are fine, and connecting again only adds to the count.
            if e.status in (429, *RETRYABLE_UPGRADE_STATUS):
                raise
        except Exception:
            pass
        _drop_tokens()
    vm_id = cfg.get("vm_id") or fetch_session_info(cookies)["vm_id"]
    access_token = fetch_access_token(cookies)
    hatch_token = fetch_hatch_token(cookies, access_token, vm_id)
    gw = Gateway(cookies, vm_id=vm_id, access_token=access_token, hatch_token=hatch_token)
    _save_tokens(cookies, {"vm_id": vm_id, "access_token": access_token, "hatch_token": hatch_token})
    return gw


def _token_key(cookies):
    return hashlib.sha256(cookies.encode()).hexdigest()


def _cached_tokens(cookies):
    """Tokens from an earlier run with the same cookies, if young enough."""
    try:
        with open(TOKENS_FILE) as fh:
            d = json.load(fh)
        if d["key"] == _token_key(cookies) and 0 <= time.time() - d["at"] < TOKEN_TTL:
            return {k: str(d[k]) for k in ("vm_id", "access_token", "hatch_token")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_tokens(cookies, tokens):
    # Same protection as cookies.txt: the tokens are a short-lived login.
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = TOKENS_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        # The mode above only applies when the tmp file is created. A tmp
        # file left behind by a crashed run keeps its old mode, so enforce
        # it on the open descriptor too.
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w") as fh:
            json.dump(dict(tokens, key=_token_key(cookies), at=time.time()), fh)
        os.replace(tmp, TOKENS_FILE)
    except OSError:
        pass


def _drop_tokens():
    try:
        os.remove(TOKENS_FILE)
    except OSError:
        pass


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _parse_browser_doc(stdout):
    """agent-browser prints a JSON envelope, sometimes after a warning line."""
    text = (stdout or "").strip()
    if not text:
        return None
    blobs = [text]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line not in blobs:
            blobs.append(line)
    for blob in blobs:
        try:
            doc = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


def _interpret_browser(returncode, stdout, stderr, require_json):
    """Turn one agent-browser invocation into data, or raise RuntimeError.

    `tab <id>` confirms success with a human line (`✓ Title` plus the URL)
    and exit 0. That is not a failure. A real failure is `success: false`
    or a non-zero exit.
    """
    doc = _parse_browser_doc(stdout) or _parse_browser_doc(stderr)
    if isinstance(doc, dict) and doc.get("success") is False:
        raise RuntimeError(str(doc.get("error") or "unknown error")[:400])
    if isinstance(doc, dict):
        data = doc.get("data")
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"items": data}
        if "cookies" in doc or "tabs" in doc:
            return doc
        return data if isinstance(data, dict) else (doc if doc.get("success") else {})
    text = (stderr or stdout or "").strip()
    if returncode == 0 and not require_json:
        return {}
    raise RuntimeError(text[:400] or f"exit {returncode}")


def _browser_run(argv, require_json=True):
    """Run agent-browser and return the JSON envelope's data.

    On failure the tool prints {"success": false, "error": ...}. Some versions
    exit 0 anyway, some exit non-zero; trust the envelope when it is there.
    """
    import subprocess
    # npm installs agent-browser on Windows as a .cmd shim, which
    # CreateProcess cannot find by bare name (it ignores PATHEXT).
    exe = shutil.which(argv[0])
    if exe:
        argv = [exe, *argv[1:]]
    r = subprocess.run(argv, capture_output=True, text=True)
    return _interpret_browser(r.returncode, r.stdout, r.stderr, require_json)


def _export_error_kind(err):
    e = (err or "").lower()
    if "daemon already running" in e:
        return "daemon"
    if ("no running chrome" in e or "remote-debugging" in e
            or "auto-launch failed" in e or "auto-connect" in e):
        return "debug"
    if err == "no muse.ai tab open in Chrome":
        return "tab"
    # A page title from agent-browser means Chrome already answered.
    if "https://muse.ai" in e or e.startswith("✓") or e.startswith("connected to chrome"):
        return "connected"
    return "other"


def _print_hand_copy():
    print("Copy the login by hand instead:", file=sys.stderr)
    print("  1. In Chrome, open https://muse.ai/ and log in.", file=sys.stderr)
    print("  2. DevTools (F12) → Application → Cookies → https://muse.ai", file=sys.stderr)
    print("  3. Write one line to ~/.config/muse-cli/cookies.txt", file=sys.stderr)
    print("       hatch_sess=VALUE; other_name=other_value", file=sys.stderr)
    print("     hatch_sess is required. Separate cookies with '; '.", file=sys.stderr)
    print("  4. chmod 600 ~/.config/muse-cli/cookies.txt", file=sys.stderr)
    print("  5. muse-cli status", file=sys.stderr)


def _print_chrome_debug_steps():
    print("Turn on remote debugging so muse-cli can read the muse.ai cookies.", file=sys.stderr)
    print("Do this in the Chrome window where you already use muse.ai:", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Open chrome://inspect/#remote-debugging", file=sys.stderr)
    print("  2. Turn on remote debugging", file=sys.stderr)
    print('     ("Allow remote debugging for this browser instance").', file=sys.stderr)
    print("  3. Open https://muse.ai/ and log in. Leave that tab open.", file=sys.stderr)
    print("  4. Run `muse-cli auth export` again.", file=sys.stderr)
    print("     If Chrome asks to allow the connection, click Allow.", file=sys.stderr)
    print("     If this command already failed, run it again after Allow.", file=sys.stderr)
    print(file=sys.stderr)
    print("Stay in that same window. A second Chrome started with", file=sys.stderr)
    print("--remote-debugging-port is another profile and has no muse.ai login.", file=sys.stderr)
    print(file=sys.stderr)
    print("Success looks like:", file=sys.stderr)
    print(f"  saved N muse.ai cookies to {COOKIES_FILE}", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _print_need_agent_browser():
    print("agent-browser is not installed, so muse-cli cannot read Chrome's cookies.", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Install Node.js LTS if `node --version` fails: https://nodejs.org", file=sys.stderr)
    print("  2. Open a new terminal, then:", file=sys.stderr)
    print("       npm i -g agent-browser", file=sys.stderr)
    print("       agent-browser --version", file=sys.stderr)
    print("  3. Run `muse-cli auth export` again and follow the Chrome steps it prints.", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _print_export_failure(err):
    kind = _export_error_kind(err)
    print("cookie export failed.", file=sys.stderr)
    if kind == "daemon":
        print("agent-browser is still running from an earlier attempt. Close it, then retry:", file=sys.stderr)
        print("  agent-browser close", file=sys.stderr)
        print("  muse-cli auth export", file=sys.stderr)
        print(file=sys.stderr)
        _print_chrome_debug_steps()
        return
    if kind == "debug":
        _print_chrome_debug_steps()
        return
    if kind == "tab":
        print("Chrome is connected, but no muse.ai tab is open.", file=sys.stderr)
        print("Open https://muse.ai/, log in, leave that tab open, and run", file=sys.stderr)
        print("`muse-cli auth export` again.", file=sys.stderr)
        return
    if kind == "connected":
        print("Chrome is connected and the muse.ai tab is open.", file=sys.stderr)
        print("Remote debugging is already on. The cookie read did not come back.", file=sys.stderr)
        print("Run `muse-cli auth export` again. If Chrome asks, click Allow.", file=sys.stderr)
        print(file=sys.stderr)
        _print_hand_copy()
        return
    print(err, file=sys.stderr)
    print(file=sys.stderr)
    print("Check both of these, then run `muse-cli auth export` again:", file=sys.stderr)
    print("  - chrome://inspect/#remote-debugging has remote debugging on", file=sys.stderr)
    print("  - https://muse.ai/ is open in that same Chrome and you are logged in", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _browser_cookies():
    """Read muse.ai cookies from the user's Chrome via agent-browser.

    Auto-connect attaches to the real profile. A fresh browser has no login,
    so this never falls back to launching one.
    """
    base = ["agent-browser", "--headed", "--auto-connect"]
    last_err = "unknown error"
    for attempt in range(3):
        try:
            # Cookies follow the active tab: focus a muse.ai tab first,
            # else the export comes back empty even when logged in.
            data = _browser_run(base + ["tab", "list", "--json"])
            tabs = data.get("tabs", []) if isinstance(data, dict) else []
            muse_tabs = [t for t in tabs
                         if isinstance(t, dict) and "muse.ai" in (t.get("url") or "")
                         and (t.get("id") or t.get("tabId"))]
            if not muse_tabs:
                return None, "no muse.ai tab open in Chrome"
            tab_id = (muse_tabs[0].get("id") or muse_tabs[0].get("tabId")
                      or muse_tabs[0].get("targetId"))
            # Switching tabs prints a human confirmation unless --json is set.
            # Exit 0 is success either way; the cookies read is the next call.
            _browser_run(base + ["tab", tab_id, "--json"], require_json=False)
            data = _browser_run(base + ["cookies", "get", "--json"])
            raw = []
            if isinstance(data, list):
                raw = data
            elif isinstance(data, dict):
                for key in ("cookies", "items"):
                    if isinstance(data.get(key), list):
                        raw = data[key]
                        break
            jar = [c for c in raw if isinstance(c, dict) and "muse.ai" in (c.get("domain") or c.get("url") or "")]
            return jar, None
        except RuntimeError as e:
            last_err = str(e)
            # Missing debug port and a stuck daemon will not change on retry.
            if _export_error_kind(last_err) in ("debug", "daemon") or attempt == 2:
                return None, last_err
            time.sleep(2)
    return None, last_err


def _print_need_browser_login(err):
    print(f"Could not read a muse.ai login from your browser: {err}", file=sys.stderr)
    print(file=sys.stderr)
    if browsers.supported():
        print("Log in at https://muse.ai/ in Firefox, Chrome, Brave, Arc or Edge, then run", file=sys.stderr)
        print("`muse-cli auth export` again. macOS may ask to let `security` use", file=sys.stderr)
        print("the browser's Safe Storage key; click Allow.", file=sys.stderr)
    else:
        print("Log in at https://muse.ai/ in Firefox, then run `muse-cli auth export` again.",
              file=sys.stderr)
        print("Firefox can stay open, and nothing else needs installing.", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy()


def _parse_iso_ts(value):
    """Parse an ISO-8601 date or timestamp into a UTC epoch float, or None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _cookie_file_mode_ok(path):
    """Return True if cookie file has no group/other permissions on POSIX (or on Windows)."""
    if os.name == "nt":
        return True
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return False
    return (mode & 0o077) == 0


def cmd_auth_status(_args):
    """Read-only structured auth/cookie diagnostic; never prints cookie plaintext."""
    cfg = load_config()
    cookies_file = cfg["cookies_file"]
    remediation = "Run `muse-cli auth export` after logging in at https://muse.ai/."

    if not os.path.exists(cookies_file):
        out({
            "ok": False,
            "status": "cookie_missing",
            "cookie_file_exists": False,
            "cookie_file_mode_ok": False,
            "http_status": None,
            "remediation": remediation,
        })
        sys.exit(2)

    mode_ok = _cookie_file_mode_ok(cookies_file)
    if not mode_ok:
        out({
            "ok": False,
            "status": "cookie_permissions_insecure",
            "cookie_file_exists": True,
            "cookie_file_mode_ok": False,
            "http_status": None,
            "remediation": f"Restrict permissions with `chmod 600 {cookies_file}`.",
        })
        sys.exit(2)

    try:
        cookies = load_cookies(cookies_file)
    except OSError:
        out({
            "ok": False,
            "status": "cookie_missing",
            "cookie_file_exists": True,
            "cookie_file_mode_ok": mode_ok,
            "http_status": None,
            "remediation": remediation,
        })
        sys.exit(2)

    if not cookies.strip():
        out({
            "ok": False,
            "status": "cookie_missing",
            "cookie_file_exists": True,
            "cookie_file_mode_ok": mode_ok,
            "http_status": None,
            "remediation": remediation,
        })
        sys.exit(2)

    try:
        fetch_session_info(cookies)
    except AuthError as e:
        msg = str(e)
        http_status = 401 if "401" in msg else (403 if "403" in msg else None)
        status = "gateway_401" if (http_status == 401 and "expired" not in msg.lower()) else "cookie_expired"
        out({
            "ok": False,
            "status": status,
            "cookie_file_exists": True,
            "cookie_file_mode_ok": mode_ok,
            "http_status": http_status,
            "remediation": remediation,
        })
        sys.exit(2)
    except Exception as e:
        out({
            "ok": False,
            "status": "network_error",
            "cookie_file_exists": True,
            "cookie_file_mode_ok": mode_ok,
            "http_status": getattr(e, "status", None),
            "remediation": "Check network connectivity to https://muse.ai/ and retry.",
        })
        sys.exit(3)

    out({
        "ok": True,
        "status": "ok",
        "cookie_file_exists": True,
        "cookie_file_mode_ok": mode_ok,
        "http_status": 200,
        "remediation": None,
    })
    sys.exit(0)


def cmd_auth_export(args):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    choice = getattr(args, "browser", None) or "auto"
    jar, source = None, "Chrome"
    if choice != "agent-browser":
        print("Reading muse.ai cookies from your browser...", file=sys.stderr)
        try:
            jar, source = browsers.read_cookies(choice)
        except browsers.BrowserCookieError as e:
            if choice != "auto":
                print(f"cookie export failed: {e}", file=sys.stderr)
                sys.exit(1)
            if shutil.which("agent-browser") is None:
                _print_need_browser_login(e)
                sys.exit(1)
            print(f"({e}; trying agent-browser)", file=sys.stderr)
    if jar is None:
        if shutil.which("agent-browser") is None:
            _print_need_agent_browser()
            sys.exit(1)
        print("Reading muse.ai cookies from Chrome...", file=sys.stderr)
        jar, err = _browser_cookies()
        if jar is None:
            _print_export_failure(err)
            sys.exit(1)
    # Never clobber a working login with an empty or logged-out jar.
    now = time.time()
    if not any(c["name"] == "hatch_sess" and c.get("value")
               and (float(c.get("expires") or 0) <= 0 or float(c["expires"]) > now)
               for c in jar):
        print(f"{source} answered, but the cookies do not include a valid hatch_sess "
              "(non-empty and unexpired).", file=sys.stderr)
        print("That cookie is set only after you log in at https://muse.ai/.", file=sys.stderr)
        print("Log in, leave the muse.ai tab open, and run `muse-cli auth export` again.",
              file=sys.stderr)
        print(f"Left {COOKIES_FILE} unchanged.", file=sys.stderr)
        sys.exit(1)
    lines = ["# Netscape HTTP Cookie File"]
    for c in jar:
        dom = c["domain"]
        lines.append("\t".join([
            dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path", "/"),
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires", 0) or 0)), c["name"], c["value"],
        ]))
    # Write first and swap after, so a full disk never costs the saved login.
    # _write_atomic creates the file at 0600: it is never readable by others.
    new = COOKIES_FILE + ".new"
    _write_atomic(new, ("\n".join(lines) + "\n").encode())
    if os.path.exists(COOKIES_FILE):
        os.replace(COOKIES_FILE, COOKIES_FILE + ".bak")
    os.replace(new, COOKIES_FILE)
    print(f"saved {len(jar)} muse.ai cookies to {COOKIES_FILE}"
          + (f" (from {source})" if source != "Chrome" else ""))


def cmd_status(_args):
    gw = connect(load_config())
    try:
        sess = gw.call_json("sessions.list")
        unread = gw.call_json("chat.unread_count")
        ident = gw.call_json("identity")
        out({"vm_id": gw.vm_id, "sessions": len(sess.get("sessions", [])),
             "unread": unread, "identity": ident})
    finally:
        gw.close()


def cmd_threads(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("sessions.list")
        rows = [{
            "session_id": s.get("session_id"),
            "title": s.get("title"),
            "thread": s.get("is_thread"),
            "pinned": s.get("pinned"),
            "archived": s.get("archived"),
            "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime((s.get("updated_at_ms") or 0) / 1000)),
        } for s in d.get("sessions", [])]
        if args.archived is False:
            rows = [r for r in rows if not r["archived"]]
        out(rows)
    finally:
        gw.close()


def fmt_event(e):
    p = e.get("payload", {}) if isinstance(e.get("payload"), dict) else {}
    role = p.get("role") or e.get("event_name")
    text = p.get("display_text") or p.get("content") or ""
    return {"seq": e.get("seq"), "role": role,
            "message_id": p.get("message_id") or e.get("message_id"),
            "text": text}


def cmd_history(args):
    gw = connect(load_config())
    try:
        params = {"limit": args.limit}
        if args.thread:
            params["session_id"] = args.thread
        d = gw.call_json("chat.history", body=params)
        events = d.get("chat_events", [])
        if args.download:
            res = []
            for e in events:
                for r in event_resources(e):
                    if r["path"] not in [x["path"] for x in res]:
                        res.append(r)
            d["downloads"] = save_resources(gw, res, args.download)
            if not args.raw:
                rows = [fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
                        or (e.get("payload", {}) or {}).get("content")]
                out({"messages": rows, "downloads": d["downloads"]})
                return
        if args.raw:
            out(d)
            return
        out([fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
             or (e.get("payload", {}) or {}).get("content")])
    finally:
        gw.close()


# -- files the agent produced -------------------------------------------------
# Assistant messages carry media as payload.data.{videos,images,...}[]
# entries ({path: "sandbox://workspace/...", mime, byte_len, variants:
# {original: "https://<vm>.metaaivm.com/media/raw/..."}}), and as
# sandbox:// links in fallback_text.
_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")


def event_resources(ev):
    """List the downloadable files referenced by one history event."""
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    found = {}

    def add(item, kind):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original")
        if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        if item.get("missing"):
            return
        r = found.setdefault(path, {"path": path})
        r.setdefault("kind", kind)
        for k in ("mime", "byte_len", "label", "variants"):
            if item.get(k) is not None:
                r[k] = item[k]

    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                add(item, key.rstrip("s"))
        elif isinstance(val, dict) and val.get("path"):
            add(val, key)
    for src in (ev.get("resources"), p.get("resources")):
        for item in src or []:
            add(item, "resource")
    for text in (p.get("fallback_text"), data.get("fallback_text"),
                 p.get("display_text"), p.get("content")):
        if isinstance(text, str):
            for m in _SANDBOX_RE.findall(text):
                add(m, "link")
    return list(found.values())


def _local_name(path, directory):
    name = os.path.basename(urllib.parse.unquote(path.split("?", 1)[0]).rstrip("/"))
    # Windows refuses these characters, and "a:b" there writes a hidden stream.
    name = re.sub(r'[<>:"\\|?*\x00-\x1f]', "_", name)
    if os.name == "nt":
        name = name.rstrip(". ")
    if name in ("", ".", ".."):
        name = "download"
    return os.path.join(directory, name)


def _holds(path, data):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) != len(data):
            return False
        with open(path, "rb") as fh:
            return fh.read() == data
    except OSError:  # locked, or being replaced: not known to be the same
        return False


def _free_name(dest, data, overwrite=False, taken=()):
    """dest, or "name (2).ext" when that name belongs to a different file.

    Also returns whether the file there already holds data.
    """
    stem, ext = os.path.splitext(dest)
    n = 1
    while True:
        if os.path.normcase(dest) not in taken:
            if overwrite or not os.path.lexists(dest):
                return dest, False
            if _holds(dest, data):
                return dest, True
        n += 1
        dest = f"{stem} ({n}){ext}"


def _save_free(dest, data, overwrite=False, taken=()):
    """Write data to _free_name's choice; return that and whether it was there already."""
    while True:
        free, saved = _free_name(dest, data, overwrite, taken)
        if saved:
            return free, True
        try:
            _write_atomic(free, data, new=not overwrite)
            return free, False
        except FileExistsError:
            # Another command took the name just now: choose again.
            if overwrite or not os.path.lexists(free):
                raise


def save_resources(gw, resources, directory, overwrite=False):
    """Download each resource into directory; return one result row each."""
    os.makedirs(directory, exist_ok=True)
    rows, taken = [], set()
    for r in resources:
        row = {"path": r["path"]}
        rows.append(row)
        try:
            # The gateway gives no checksum, so only the bytes show whether a saved file is this one.
            data = gw.download_file(r)
            dest, saved = _save_free(_local_name(r["path"], directory), data, overwrite, taken)
            taken.add(os.path.normcase(dest))
            row["file"] = os.path.abspath(dest)
        except (GatewayError, OSError, ValueError, CurlError) as e:  # OSError includes TimeoutError
            row["error"] = error_text(e)
            if isinstance(e, CurlError):
                row["disconnected"] = True
            continue
        row["bytes"] = len(data)
        if saved:
            row["skipped"] = "exists"
        if r.get("byte_len") and r["byte_len"] != len(data):
            row["warning"] = f"expected {r['byte_len']} bytes"
    return rows


def _history_events(gw, thread, limit):
    params = {"limit": limit}
    if thread:
        params["session_id"] = thread
    return gw.call_json("chat.history", body=params).get("chat_events", [])


def file_rows(events):
    rows = []
    for ev in events:
        p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
        for r in event_resources(ev):
            rows.append({"seq": ev.get("seq"),
                         "message_id": p.get("message_id") or ev.get("message_id"), **r})
    return rows


def cmd_files(args):
    gw = connect(load_config())
    try:
        out(file_rows(_history_events(gw, args.thread, args.limit)))
    finally:
        gw.close()


def cmd_download(args):
    gw = connect(load_config())
    try:
        ref = args.ref
        if ref.startswith("sandbox://") or "/media/raw/" in ref:
            resources = [{"path": ref}]
        else:
            # A message id or history seq: collect that message's files.
            resources = []
            for ev in _history_events(gw, args.thread, args.limit):
                p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
                ids = {str(ev.get("seq")), str(p.get("message_id") or ""),
                       str(ev.get("message_id") or ""), str(p.get("id") or "")}
                if ref in ids:
                    for r in event_resources(ev):
                        if r["path"] not in [x["path"] for x in resources]:
                            resources.append(r)
            if not resources:
                print(f"no files found for '{ref}' in the last {args.limit} messages"
                      + (f" of thread {args.thread}" if args.thread else " of the main chat")
                      + " (try --thread / --limit)", file=sys.stderr)
                sys.exit(1)
        rows = save_resources(gw, resources, args.output, overwrite=args.force)
        out(rows)
        if any("error" in r for r in rows):
            sys.exit(3)
    finally:
        gw.close()


def reply_relation(ev, payload):
    """Return the quoted message ID and whether the event references itself."""
    target = ev.get("reply_to_message_id") or payload.get("reply_to_message_id") or None
    mid = payload.get("message_id") or ev.get("message_id")
    # Proactive pushes point at themselves; a quote names another message.
    if target and target == mid:
        return None, True
    return target, False


def is_commentary(ev):
    """True for what the agent says before it starts working ("Let me look")."""
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
    return meta.get("message_kind") == "commentary"


def is_finished(p):
    """True once an assistant message's payload holds its final text."""
    # A message still being written has no status yet (and display_text_ready
    # is already true), so its text is cut short; wait for "completed". A
    # completed one with product cards can still read "product" where its links
    # go; display_text_ready is false until they are filled in, moments later.
    return bool(p.get("status")) and p.get("display_text_ready") is not False


def is_reply(ev, baseline, commentary=False):
    """True for a genuine assistant reply (not a proactive push, nor commentary unless asked)."""
    if ev.get("event_name") != "message.assistant":
        return False
    if (ev.get("seq") or 0) <= baseline:
        return False
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    _, self_reference = reply_relation(ev, p)
    if self_reference or (is_commentary(ev) and not commentary):
        return False
    if not (p.get("display_text") or p.get("content")):
        return False
    return is_finished(p)


# How often a waiting send re-reads history. A history read is one small
# unary call; at 4 s a finished reply sat unshown for up to 4 s.
POLL = 1

# With --download, how long the thread must stay quiet after the reply before
# send collects files. Generated media arrives as separate events well after
# the text (an image took ~20 s), so a short fixed sleep missed it.
SETTLE = 15


def reconnect(gw, cfg):
    """A new connection in place of a dead one, or the old one while offline."""
    gw.close()
    try:
        return connect(cfg)
    except AuthError:
        raise
    except Exception:
        return gw  # still offline: the next read fails and tries again


def cmd_send(args):
    cfg = load_config()
    gw = connect(cfg)
    try:
        params = {"items": [{"type": "text", "text": args.text}],
                  "node_id": cfg["node_id"], "capabilities": {}}
        if args.thread:
            params["session_id"] = args.thread
        # chat.history without session_id reads the main chat; with it, the
        # thread. Either way the scope matches where the reply will land.
        scope = {"session_id": args.thread} if args.thread else {}
        h = gw.call_json("chat.history", body={"limit": 1, **scope})
        baseline = max((e.get("seq") or 0 for e in h.get("chat_events", [])), default=0)
        stream_sid = gw._open("chat.stream", body=params)
        if not args.wait:
            out({"sent": True, "stream": stream_sid,
                 "note": "fire-and-forget; check `muse-cli history` for the reply"})
            return

        # The reply is picked up by polling history, not by watching the
        # live stream: threaded replies never arrive as live events, live
        # chat events use delta.* shapes (not message.*), and only the
        # history shape carries the reply_to discriminator that tells
        # genuine replies apart from proactive pushes. Sequential unary
        # calls also mean a single frame consumer: no Noise races, ever.
        reply, deadline = None, time.time() + args.wait
        while time.time() < deadline and reply is None:
            try:
                h = gw.call_json("chat.history", body={"limit": 10, **scope})
            except GatewayError:
                time.sleep(POLL)
                continue
            except Exception:
                # The connection dropped. The message is already sent, so
                # failing here would make the caller send it twice.
                time.sleep(POLL)
                try:
                    gw = reconnect(gw, cfg)
                except AuthError:
                    # Still an auth error, but not one that means "not sent".
                    # Point back at the chat the message went to: plain
                    # `history` reads the main chat, so a side-chat send must
                    # name its own thread or the check misses the message.
                    hint = (f"`muse-cli history --thread {args.thread}`" if args.thread
                            else "`muse-cli history`")
                    out({"sent": True, "stream": stream_sid,
                         "note": "the login ran out while waiting for the reply; log in again and "
                                 f"check {hint} before sending this again"})
                    raise
                continue
            evs = sorted(h.get("chat_events", []), key=lambda e: e.get("seq", 0))
            for ev in evs:
                if is_reply(ev, baseline):
                    reply = fmt_event(ev)
                    break
            if reply is None:
                time.sleep(POLL)
        result = {"sent": True, "stream": stream_sid}
        if reply and args.download:
            # Media often lands as separate presentation events after the
            # text reply; wait for the thread to go quiet, then save every
            # file newer than the baseline.
            last_seq, quiet_since, settled = reply["seq"] or 0, time.time(), False
            while time.time() < deadline:
                if time.time() - quiet_since >= SETTLE:
                    settled = True
                    break
                time.sleep(POLL)
                try:
                    h = gw.call_json("chat.history", body={"limit": 20, **scope})
                except AuthError:
                    break
                except GatewayError:
                    continue
                except Exception:
                    try:
                        gw = reconnect(gw, cfg)
                    except AuthError:
                        break
                    continue
                seq = max([e.get("seq") or 0 for e in h.get("chat_events", [])] or [0])
                if seq > last_seq:
                    last_seq, quiet_since = seq, time.time()
            if not settled:
                result["download_note"] = ("stopped waiting before the thread went quiet; "
                                           "files may be missing, check `muse-cli history --download`")
            try:
                h = gw.call_json("chat.history", body={"limit": 20, **scope})
                res = []
                for ev in h.get("chat_events", []):
                    if (ev.get("seq") or 0) > baseline:
                        for r in event_resources(ev):
                            if r["path"] not in [x["path"] for x in res]:
                                res.append(r)
                result["downloads"] = save_resources(gw, res, args.download)
            except Exception as e:  # never lose the reply over its files
                result["download_error"] = error_text(e)
        if reply:
            result["reply"] = reply
        else:
            result["note"] = f"no assistant reply within {args.wait}s; check `muse-cli history`"
        out(result)
    finally:
        gw.close()


def _print_watch_row(line, show_all):
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return
    et = ev.get("event", ev.get("type"))
    if et in ("agent.status",) and not show_all:
        return
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    row = {"event": et, "seq": ev.get("seq")}
    for k in ("display_text", "content", "text", "activity_text", "status"):
        if p.get(k):
            row[k] = str(p[k])[:300]
    print(json.dumps(row, ensure_ascii=False), flush=True)


def cmd_watch(args):
    gw = connect(load_config())
    try:
        # Subscribe the way the web client does: capabilities as a list, and
        # a thread's own session id when watching a side chat.
        body = {"capabilities": ["chat_cancel", "delta_stream"]}
        if args.thread:
            body["session_id"] = args.thread
        # Rows print as each event arrives, not after the stream ends.
        gw.subscribe_raw("chat.subscribe", body=body, max_records=args.n,
                         idle_timeout=args.timeout, overall_timeout=args.timeout,
                         on_record=lambda line: _print_watch_row(line, args.all))
    finally:
        gw.close()


def feed_units(d):
    for day in d.get("days", []):
        for ed in day.get("editions", []):
            for u in ed.get("units", []):
                yield day, ed, u


def feed_row(day, ed, u):
    return {"id": u.get("unit_id"), "title": u.get("title"),
            "date": day.get("local_date"), "edition": ed.get("kind")}


def _feed_export_item(day, ed, u):
    known = {"unit_id", "title", "created_at", "updated_at", "summary", "subtitle"}
    created = u.get("created_at") or day.get("local_date")
    updated = u.get("updated_at") or created
    extra = {k: v for k, v in u.items() if k not in known}
    return {
        "id": u.get("unit_id"),
        "kind": ed.get("kind"),
        "title": u.get("title"),
        "created_at": created,
        "updated_at": updated,
        "summary": u.get("summary") or u.get("subtitle"),
        "raw_extra": extra,
    }


def cmd_feed(args):
    if getattr(args, "action", None) == "export":
        since_raw = getattr(args, "since", None)
        since_ts = None
        if since_raw is not None:
            since_ts = _parse_iso_ts(since_raw)
            if since_ts is None:
                print(f"invalid --since timestamp: {since_raw!r}", file=sys.stderr)
                sys.exit(2)
        gw = connect(load_config())
        try:
            d = gw.call_json("feed.list", query={"limit": args.limit} if args.limit else None)
            items = []
            for day, ed, u in feed_units(d):
                item = _feed_export_item(day, ed, u)
                if since_ts is not None:
                    item_ts = _parse_iso_ts(item["updated_at"]) or _parse_iso_ts(item["created_at"])
                    if item_ts is None or item_ts < since_ts:
                        continue
                items.append(item)
            if args.limit:
                items = items[:args.limit]
            out({"schema_version": "1.0", "since": since_raw, "items": items})
        finally:
            gw.close()
        return
    gw = connect(load_config())
    try:
        d = gw.call_json("feed.list", query={"limit": args.limit} if args.limit else None)
        if args.raw:
            out(d); return
        rows = [feed_row(day, ed, u) for day, ed, u in feed_units(d)]
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_feed_status(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.status"))
    finally:
        gw.close()


def cmd_feed_react(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.unit.reaction", path_params={"unit_id": args.unit},
                         body={"reaction": args.reaction}))
    finally:
        gw.close()


def cmd_feed_prompt(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.prompt.get"))
    finally:
        gw.close()


def goal_row(g):
    return {"id": g.get("id") or g.get("goal_id"), "title": g.get("title"),
            "status": g.get("status"), "subtitle": g.get("subtitle") or g.get("summary")}


def cmd_goals(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("goals.list")
        rows = [goal_row(g) for g in d.get("goals", [])]
        if getattr(args, "action", None) == "list" or getattr(args, "json_out", False):
            out({"schema_version": "1.0", "goals": rows})
            return
        out(rows)
    finally:
        gw.close()


def cmd_goal(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("goals.get", path_params={"id": args.id}))
    finally:
        gw.close()


def idea_cards(d):
    for s in d.get("sections", []):
        for c in s.get("cards", s.get("ideas", [])):
            yield s, c


def idea_row(s, c):
    return {"id": c.get("id") or c.get("ideaCardId"),
            "title": c.get("title"), "section": s.get("title")}


def cmd_ideas(_args):
    gw = connect(load_config())
    try:
        d = gw.call_json("api.idea-cards.list")
        out([idea_row(s, c) for s, c in idea_cards(d)])
    finally:
        gw.close()


def cmd_idea(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("api.idea-cards.detail", path_params={"ideaCardId": args.id}))
    finally:
        gw.close()


def cmd_idea_exec(args):
    gw = connect(load_config())
    try:
        body = {"ideaCardId": args.id, "mode": "full"}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("api.idea-cards.execute", path_params={"ideaCardId": args.id}, body=body))
    finally:
        gw.close()


def _when(ts):
    """Local 'YYYY-MM-DD HH:MM' for a unix time in seconds or milliseconds."""
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    if ts > 1e11:
        ts = ts / 1000
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def task_row(s):
    return {"id": s.get("id"), "title": s.get("title"), "mode": s.get("mode"),
            "enabled": s.get("enabled"), "pausable": bool(s.get("pausable")),
            "schedule": s.get("schedule_key"),
            "next_run": _when(s.get("next_run_at_utc")), "timezone": s.get("timezone")}


def task_run_row(r):
    return {"run_id": r.get("run_id"), "job_id": r.get("job_id"), "status": r.get("status"),
            "trigger": r.get("trigger_reason"), "scheduled": _when(r.get("scheduled_for_utc")),
            "summary": r.get("result_summary"), "error": r.get("error_text")}


def cmd_tasks(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("tasks.list")
        if args.raw:
            out(d); return
        out([task_row(s) for s in d.get("schedules", [])])
    finally:
        gw.close()


def cmd_task_runs(args):
    gw = connect(load_config())
    try:
        body = {"limit": args.limit}
        if args.job:
            body["job_id"] = args.job
        d = gw.call_json("tasks.runs", body=body)
        if args.raw:
            out(d); return
        out([task_run_row(r) for r in d.get("runs", [])])
    finally:
        gw.close()


def cmd_task_run(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.run", path_params={"job_id": args.id}, body={"job_id": args.id}))
    finally:
        gw.close()


def cmd_voices(args):
    gw = connect(load_config())
    try:
        query = {"source": "library", "limit": args.limit, "offset": args.offset}
        if args.search:
            query["query"] = args.search
        for key in ("gender", "accent", "tone"):
            if getattr(args, key):
                query[key] = [getattr(args, key)]
        d = gw.call_json("voice.catalog", query=query)
        if args.raw:
            out(d); return
        out({"total": d.get("total"), "offset": d.get("offset"), "current": d.get("current"),
             "voices": [{"id": v.get("id"), "name": v.get("name"),
                         "description": v.get("description"), "selected": v.get("is_selected")}
                        for v in d.get("voices", [])]})
    finally:
        gw.close()


def cmd_voice(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("voice.active_voice"))
    finally:
        gw.close()


def _email_message(m):
    who = m.get("header_from")
    if m.get("header_from_name") and who:
        who = f"{m['header_from_name']} <{who}>"
    return {"id": m.get("id"), "thread_id": m.get("thread_id"), "direction": m.get("direction"),
            "from": who, "to": m.get("header_to"), "cc": m.get("header_cc"),
            "subject": m.get("subject"), "date": _when(m.get("created_at")),
            "text": m.get("text_body") or m.get("extracted_text") or m.get("preview") or "",
            "authentication": (m.get("sender_authentication") or {}).get("verdict"),
            "attachments": [{"index": a.get("index", i), "filename": a.get("filename"),
                             "mime": a.get("mime_type"), "size": a.get("size")}
                            for i, a in enumerate(m.get("attachments") or [])
                            if isinstance(a, dict)]}


def email_thread_row(t):
    last = t.get("last_message") or {}
    return {"id": t.get("id"), "subject": t.get("subject"),
            "messages": t.get("message_count"), "participants": t.get("participants"),
            "last_from": last.get("header_from"), "last_date": _when(last.get("created_at")),
            "preview": last.get("preview")}


def cmd_email(args):
    gw = connect(load_config())
    try:
        mailbox = gw.call_json("email.mailbox.get")
        d = gw.call_json("email.threads.list", body={"cursor": args.cursor} if args.cursor else {})
        if args.raw:
            out({"mailbox": mailbox, "threads": d}); return
        rows = [email_thread_row(t) for t in d.get("data", [])]
        out({"mailbox": mailbox, "threads": rows,
             "next_cursor": ((d.get("paging") or {}).get("cursors") or {}).get("after")})
    finally:
        gw.close()


def cmd_email_thread(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.threads.get", path_params={"thread_id": args.id})
        if args.raw:
            out(d); return
        out([_email_message(m) for m in d.get("messages", []) if isinstance(m, dict)])
    finally:
        gw.close()


def cmd_email_message(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.messages.get", path_params={"message_id": args.id})
        out(d if args.raw else _email_message(d.get("message", d)))
    finally:
        gw.close()


def cmd_email_attachment(args):
    import base64
    gw = connect(load_config())
    try:
        d = gw.call_json("email.attachment.get",
                         path_params={"message_id": args.message, "index": args.index})
    finally:
        gw.close()
    if not d.get("content_base64"):
        raise GatewayError(-1, "attachment response carried no content")
    meta = d.get("metadata") or {}
    name = meta.get("filename") or d.get("filename") or f"attachment-{args.index}"
    data = base64.b64decode(d["content_base64"])
    dest, saved = _save_free(_local_name(name, args.output), data, args.force)
    if saved:
        out({"file": os.path.abspath(dest), "skipped": "exists"}); return
    out({"file": os.path.abspath(dest), "bytes": len(data),
         "mime": meta.get("mime_type") or d.get("mime_type")})


def cmd_peers(args):
    gw = connect(load_config())
    try:
        st = gw.call_json("peers.status")
        if args.raw:
            out(st); return
        res = {"muse_id": (st.get("identity") or {}).get("muse_id"),
               "supported": st.get("supported"), "availability": st.get("availability"),
               "features": sorted(k for k, v in (st.get("features") or {}).items() if v)}
        if st.get("availability") == "disabled":
            res["note"] = "Trusted Network (peer connections) is turned off for this agent"
        else:
            try:
                res["peers"] = gw.call_json("peers.list", body={"limit": args.limit})
            except GatewayError as e:
                res["peers_error"] = str(e)
        out(res)
    finally:
        gw.close()


_FILENAME_RE = re.compile(r"filename\*?\s*=\s*(?:UTF-8'[^']*')?\"?([^\";]+)", re.I)


def _export_name(headers):
    m = _FILENAME_RE.search(headers.get("content-disposition", ""))
    name = os.path.basename(urllib.parse.unquote(m.group(1)).strip()) if m else ""
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(". ") or "Agent Data.zip"
    return name if name.lower().endswith(".zip") else name + ".zip"


def cmd_export_data(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if not to_dir and os.path.exists(target) and not args.force:
        print(f"{target} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    directory = target if to_dir else (os.path.dirname(target) or ".")
    os.makedirs(directory, exist_ok=True)
    show = sys.stderr.isatty()
    last = [0.0]

    def progress(n):
        if show and time.time() - last[0] > 0.5:
            last[0] = time.time()
            print(f"\rdownloaded {n / 1e6:.1f} MB", end="", file=sys.stderr, flush=True)

    print("Preparing your data export; large agents can take a few minutes...", file=sys.stderr)
    gw = connect(load_config())
    part = None
    try:
        try:
            fd, part = tempfile.mkstemp(prefix=".muse-cli-", suffix=".part", dir=directory)
            with os.fdopen(fd, "wb") as fh:
                headers = gw.request_to(fh, "dyi.export", timeout=args.timeout, on_progress=progress)
        finally:
            gw.close()
            if show:
                print(file=sys.stderr)
        size = os.path.getsize(part)
        ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        expected = headers.get("content-length")
        if ctype != "application/zip" or (expected and expected.isdigit() and int(expected) != size):
            raise GatewayError(-1, f"data export was not a complete ZIP (content-type {ctype!r}, "
                                   f"{size} of {expected or '?'} bytes)")
        dest = os.path.join(directory, _export_name(headers)) if to_dir else target
        if args.force:
            os.replace(part, dest)
        else:
            stem, ext = os.path.splitext(dest)
            stem = f"{stem} {time.strftime('%Y%m%d-%H%M%S')}"
            n = 1
            while True:
                try:
                    _move_new(part, dest)
                    break
                except FileExistsError:
                    dest = stem + (f" ({n})" if n > 1 else "") + ext
                    n += 1
    except BaseException:
        if part and os.path.exists(part):
            os.remove(part)
        raise
    out({"file": os.path.abspath(dest), "bytes": size})

def cmd_unread(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.unread_count"))
    finally:
        gw.close()


def cmd_seen(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.mark_seen", path_params={"thread_id": args.thread}))
    finally:
        gw.close()


def start_session(gw, title=None):
    res = gw.call_json("session.start",
                       body={"method": "/api/session/start",
                             "params": {"origin": "fresh", "lifecycle": "persistent"}})
    # The server ignores a title on start, so name the chat afterwards.
    sid = res.get("session_id") or res.get("id")
    if title and sid:
        # The chat already exists, so a failed rename must not hide its id.
        try:
            gw.call_json("session.rename", body={"session_id": sid, "title": title})
            res["title"] = title
        except (GatewayError, TimeoutError) as e:
            res["title_error"] = str(e)
            print(f"could not set the chat title: {e}", file=sys.stderr)
    return res


def cmd_session_start(args):
    gw = connect(load_config())
    try:
        out(start_session(gw, args.title))
    finally:
        gw.close()


def session_op(gw, kind, session_id, title=None):
    if kind == "rename":
        body = {"session_id": session_id, "title": title}
    else:
        body = {"method": f"/api/session/{kind}", "session_id": session_id}
    return gw.call_json(f"session.{kind}", body=body)


def cmd_session_op(kind):
    def run(args):
        gw = connect(load_config())
        try:
            out(session_op(gw, kind, args.id, getattr(args, "title", None)))
        finally:
            gw.close()
    return run


def cmd_wake(_args):
    cfg = load_config()
    from .gateway import fetch_access_token, fetch_session_info, wake_vm
    cookies = load_cookies(cfg["cookies_file"])
    at = fetch_access_token(cookies)
    vm_id = cfg.get("vm_id") or fetch_session_info(cookies)["vm_id"]
    status, body = wake_vm(cookies, at, vm_id)
    out({"status": status, "body": body})


def _plain_text(s):
    return s.replace("\u2068", "").replace("\u2069", "").strip() if isinstance(s, str) else s


def search_hit_row(h):
    ev = h.get("chat_event") if isinstance(h.get("chat_event"), dict) else {}
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    sess = h.get("session") if isinstance(h.get("session"), dict) else {}
    return {
        "seq": ev.get("seq"),
        "message_id": p.get("message_id") or ev.get("message_id"),
        "role": p.get("role") or ev.get("role") or ev.get("event_name"),
        "session_id": ev.get("session_id") or sess.get("session_id"),
        "thread": ev.get("is_thread"),
        "at": _when(ev.get("occurred_at_ms") or ev.get("display_text_updated_at_ms")),
        "snippet": h.get("snippet"),
        "text": ev.get("display_text") or p.get("display_text") or p.get("content") or "",
    }


def cmd_search(args):
    gw = connect(load_config())
    try:
        query = {"query": args.query, "limit": args.limit}
        if args.thread:
            query["session_id"] = args.thread
        d = gw.call_json("chat.search", query=query)
        if args.raw:
            out(d); return
        out({"has_more": bool(d.get("has_more")),
             "hits": [search_hit_row(h) for h in d.get("hits", []) if isinstance(h, dict)]})
    finally:
        gw.close()


def cmd_delete_message(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_message", body=body))
    finally:
        gw.close()


def cmd_delete_turn(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_turn", body=body))
    finally:
        gw.close()


def activity_rows(d):
    rows = []
    for day in d.get("days", []):
        date = day.get("date")
        for a in day.get("activities", []):
            rows.append({
                "date": date,
                "timestamp": a.get("timestamp"),
                "type": a.get("type"),
                "title": _plain_text(a.get("title")),
                "status": a.get("status"),
                "message_id": a.get("message_id"),
                "subtitle": _plain_text(a.get("subtitle")),
                "task_label": a.get("task_label"),
            })
    return rows


def cmd_activity(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("activity.list")
        if args.raw:
            out(d); return
        rows = activity_rows(d)
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_goal_actions(args):
    gw = connect(load_config())
    try:
        query = {"limit": args.limit} if args.limit else None
        out(gw.call_json("activity.goal_actions", path_params={"goal_id": args.id}, query=query))
    finally:
        gw.close()


def cmd_task_pause(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.pause", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_resume(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.resume", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_delete(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.delete", path_params={"job_id": args.id}))
    finally:
        gw.close()


def connector_row(c):
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "state": c.get("state"),
        "needs_reauth": bool(c.get("needs_reauth")),
        "supports_multiple_accounts": bool(c.get("supports_multiple_accounts")),
        "is_custom": bool(c.get("is_custom")),
        "description": c.get("description"),
    }


def cmd_connectors(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.list")
        if args.raw:
            out(d); return
        rows = [connector_row(c) for c in d.get("connectors", []) if isinstance(c, dict)]
        if args.connected:
            rows = [r for r in rows if r["state"] == "connected"]
        if args.search:
            q = args.search.lower()
            rows = [r for r in rows if q in (r["id"] or "").lower()
                    or q in (r["name"] or "").lower()
                    or q in (r["description"] or "").lower()]
        out(rows)
    finally:
        gw.close()


def cmd_connector(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.get", path_params={"id": args.id})
        if args.raw:
            out(d); return
        res = connector_row(d)
        res["management_kind"] = d.get("management_kind")
        if d.get("supports_multiple_accounts"):
            try:
                acc = gw.call_json("connectors.accounts", path_params={"id": args.id})
                res["accounts"] = acc.get("accounts", acc) if isinstance(acc, dict) else acc
            except GatewayError as e:
                res["accounts_error"] = str(e)
        out(res)
    finally:
        gw.close()


def cmd_connector_webhooks(args):
    gw = connect(load_config())
    try:
        query = {"account_id": args.account} if args.account else None
        out(gw.call_json("connectors.webhooks", path_params={"id": args.id}, query=query))
    finally:
        gw.close()


def cmd_connector_reconnect(args):
    gw = connect(load_config())
    try:
        body = {"session_id": args.thread} if args.thread else {}
        if args.account:
            res = gw.call_json("connectors.accounts_reconnect",
                               path_params={"id": args.id, "account_id": args.account},
                               body=body)
        else:
            res = gw.call_json("connectors.reconnect", path_params={"id": args.id}, body=body)
        out(res)
    finally:
        gw.close()


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _resolve_space_id(gw, space):
    if _UUID_RE.match(space):
        return space
    d = gw.call_json("spaces.list")
    for s in d.get("spaces", []):
        if isinstance(s, dict) and space in (s.get("slug"), s.get("space_id")):
            if s.get("space_id"):
                return s["space_id"]
    raise GatewayError(404, f"space not found: {space}")


def space_row(s):
    return {
        "slug": s.get("slug"),
        "space_id": s.get("space_id"),
        "name": s.get("name"),
        "runtime": s.get("runtime"),
        "status": s.get("construction_status"),
        "shared": bool(s.get("is_shared")),
        "published": s.get("is_current_build_published"),
        "updated": _when(s.get("updated_at_ms")),
    }


def cmd_spaces(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("spaces.list")
        if args.raw:
            out(d); return
        out([space_row(s) for s in d.get("spaces", []) if isinstance(s, dict)])
    finally:
        gw.close()


def cmd_space_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("spaces.rename", body={"slug": args.slug, "name": args.name}))
    finally:
        gw.close()


def cmd_space_side_chat(args):
    gw = connect(load_config())
    try:
        space_id = _resolve_space_id(gw, args.space)
        if args.set is not None or args.clear:
            side_chat_id = None if args.clear else args.set
            # Server rejects space_id inside the PUT body; send only side_chat_id.
            out(gw.call_json("spaces.side_chat.set", path_params={"space_id": space_id},
                             body={"side_chat_id": side_chat_id}))
            return
        out(gw.call_json("spaces.side_chat.get", path_params={"space_id": space_id}))
    finally:
        gw.close()


def cmd_space_share(args):
    gw = connect(load_config())
    try:
        if args.settings:
            method = "spaces.share.settings"
        elif args.review:
            method = "spaces.share.review"
        else:
            method = "spaces.share.status"
        out(gw.call_json(method, path_params={"slug": args.slug}))
    finally:
        gw.close()


def _move_new(tmp, dest):
    """Move tmp to dest, or raise FileExistsError when something is there."""
    # Creating dest first claims the name: os.replace alone overwrites on every system.
    os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        os.replace(tmp, dest)
    except BaseException:
        os.unlink(dest)
        raise


def _write_atomic(dest, data, new=False):
    """Write dest in one step. With new, raise FileExistsError instead of overwriting."""
    parent = os.path.dirname(os.path.abspath(dest)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".muse-cli-", suffix=".part", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        (_move_new if new else os.replace)(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_space_export(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if to_dir:
        dest = _local_name(f"{args.slug}.html", target)
    else:
        dest = target
    if os.path.exists(dest) and not args.force:
        print(f"{dest} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    gw = connect(load_config())
    try:
        data = gw.request("spaces.export_html", path_params={"slug": args.slug})
    finally:
        gw.close()
    _write_atomic(dest, data, new=not args.force)
    out({"slug": args.slug, "file": os.path.abspath(dest), "bytes": len(data)})


def cmd_space_template(args):
    body = {}
    if getattr(args, "body", None):
        try:
            body = json.loads(args.body)
        except json.JSONDecodeError as e:
            print(f"invalid --body JSON: {e}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(body, dict):
            print("invalid --body JSON: expected an object", file=sys.stderr)
            sys.exit(2)
    gw = connect(load_config())
    try:
        if args.op == "publish":
            if args.confirmation_token:
                body["confirmation_token"] = args.confirmation_token
            out(gw.call_json("spaces.share.template.publish",
                             path_params={"slug": args.slug}, body=body))
        elif args.op == "withdraw":
            out(gw.call_json("spaces.share.template.withdraw", path_params={"slug": args.slug}))
        elif args.op == "tables":
            # Uses the route's own requestTimeoutMs (110 s) when --timeout is omitted.
            out(gw.call_json("spaces.share.template.tables",
                             path_params={"slug": args.slug}, body={}, timeout=args.timeout))
        elif args.op == "card":
            out(gw.call_json("spaces.templates.card", body={"link": args.link}))
    finally:
        gw.close()


def cmd_peers_suggestions(args):
    gw = connect(load_config())
    try:
        if args.search:
            body = {"query": args.search, "purpose": args.purpose or "add_connection"}
            out(gw.call_json("peers.suggestions.search", body=body))
        else:
            query = {"purpose": args.purpose} if args.purpose else None
            out(gw.call_json("peers.suggestions", query=query))
    finally:
        gw.close()


def cmd_peers_inbox(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.list"))
    finally:
        gw.close()


def cmd_peers_accept(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.acceptById", path_params={"delivery_id": args.delivery_id}))
    finally:
        gw.close()


def cmd_peers_connect(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.connections.connect",
                         path_params={"connection_id": args.connection_id}))
    finally:
        gw.close()


def cmd_peers_confirm(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.requests.confirm",
                         path_params={"relationship_generation_id": args.id}))
    finally:
        gw.close()


def cmd_peers_invite_link(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.invites.link", path_params={"invite_id": args.invite_id}))
    finally:
        gw.close()


def node_row(n):
    caps = n.get("capabilities") if isinstance(n.get("capabilities"), dict) else {}
    return {
        "node_id": n.get("node_id"),
        "name": n.get("display_name"),
        "platform": n.get("platform"),
        "model": n.get("model_id") or n.get("device_family"),
        "state": n.get("connection_state"),
        "online": bool(n.get("online")),
        "last_seen": n.get("last_seen_at"),
        "can_rename": bool(caps.get("can_rename")),
        "can_disconnect": bool(caps.get("can_disconnect")),
    }


def cmd_nodes(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("node.list", body={})
        if args.raw:
            out(d); return
        out([node_row(n) for n in d.get("nodes", []) if isinstance(n, dict)])
    finally:
        gw.close()


def cmd_node_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("node.rename", body={"node_id": args.id, "name": args.name}))
    finally:
        gw.close()


def cmd_travelers(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("travelers.list"))
    finally:
        gw.close()


def cmd_avatar(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("avatar.videos" if args.videos else "avatar.assets"))
    finally:
        gw.close()

def cmd_raw(args):
    from .gateway import ROUTES
    if args.method not in ROUTES:
        print(f"unknown method '{args.method}' (see routes.json for the {len(ROUTES)} known methods)",
              file=sys.stderr)
        sys.exit(2)
    try:
        body = json.loads(args.body) if args.body else None
    except json.JSONDecodeError as e:
        print(f"invalid --body JSON: {e}", file=sys.stderr)
        sys.exit(2)
    pp = {}
    for kv in (args.param or []):
        if "=" not in kv:
            print(f"bad --param '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        pp[k] = v
    qp = {}
    for kv in (getattr(args, "query", None) or []):
        if "=" not in kv:
            print(f"bad --query '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        if k in qp:
            qp[k] = qp[k] + [v] if isinstance(qp[k], list) else [qp[k], v]
        else:
            qp[k] = v
    gw = connect(load_config())
    try:
        try:
            data = gw.request(args.method, path_params=pp or None, body=body,
                              query=qp or None, timeout=args.timeout)
        except ValueError as e:
            print(f"bad arguments: {e} (pass --param k=v)", file=sys.stderr)
            sys.exit(2)
        output = getattr(args, "output", None)
        if output:
            _write_atomic(output, data)
            out({"file": os.path.abspath(output), "bytes": len(data)})
            return
        try:
            out(json.loads(data) if data else {})
        except json.JSONDecodeError:
            print(data.decode("utf-8", "replace"))
    finally:
        gw.close()


def _chat(args):
    from .chat import cmd_chat
    cmd_chat(args)


def cmd_tui(args):
    from . import tui
    demo = getattr(args, "demo", False) or os.environ.get("MUSE_CLI_DEMO") == "1"
    code = tui.launch(args, demo=demo, bun=getattr(args, "bun", None),
                      ask=getattr(args, "ask", True))
    if code:
        sys.exit(code)


def cmd_acp(args):
    from . import acp
    acp.main_cmd(args)


def build_parser():
    ap = argparse.ArgumentParser(prog="muse-cli", description="CLI for your personal muse.ai agent")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("auth", help="auth helpers"); a = p.add_subparsers(dest="op", required=True)
    export_help = (
        "Copy your muse.ai login out of your browser into\n"
        "~/.config/muse-cli/cookies.txt (mode 600).\n"
        "\n"
        "Easiest on every system: log in at https://muse.ai/ in Firefox, then run\n"
        "this command. Nothing else needs installing, and Firefox can stay open.\n"
        "\n"
        "On macOS it also reads Chrome, Brave, Arc, Edge or Chromium directly\n"
        "(tried before Firefox). macOS asks once to let `security` use the\n"
        "browser's Safe Storage key; click Allow. No Node.js or debugging port\n"
        "is needed, and the browser can be closed.\n"
        "Unreadable profiles are skipped if another has a usable login.\n"
        "Subdomain-only cookies are not exported.\n"
        "Empty or expired login cookies never replace a saved login.\n"
        "\n"
        "Without a Firefox login (and on macOS no Chromium one), or with\n"
        "--browser agent-browser, it reads Google Chrome through\n"
        "agent-browser. Chrome shares those cookies only after remote debugging is on.\n"
        "In the Chrome window you already use for muse.ai:\n"
        "\n"
        "  1. Open chrome://inspect/#remote-debugging\n"
        "  2. Turn on remote debugging\n"
        '     ("Allow remote debugging for this browser instance")\n'
        "  3. Open https://muse.ai/ and log in. Leave that tab open.\n"
        "  4. Run this command. If Chrome asks to allow the connection,\n"
        "     click Allow, then run it again if it failed before the click.\n"
        "\n"
        "That route requires agent-browser: npm i -g agent-browser\n"
        "(install Node.js LTS from https://nodejs.org first if npm is missing).\n"
        "\n"
        "Stay in that same Chrome. Starting another Chrome with\n"
        "--remote-debugging-port uses a different profile and has no muse.ai login."
    )
    p = a.add_parser(
        "export",
        help="copy the muse.ai login out of your browser",
        description=export_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--browser", default="auto",
                   choices=["auto", "firefox", *browsers.BROWSERS, "agent-browser"],
                   help="where to read the login (default: auto = Chromium browsers "
                        "on macOS, then Firefox, then agent-browser)")
    p.set_defaults(fn=cmd_auth_export)
    p = a.add_parser("status", help="check local cookie file and session validity")
    p.add_argument("--json", dest="json_out", action="store_true",
                   help="emit structured JSON diagnostics (default)")
    p.set_defaults(fn=cmd_auth_status)

    sub.add_parser("chat", help="plain line-by-line chat (the default with no command "
                   "when the full-screen app can't run)").set_defaults(fn=_chat)
    p = sub.add_parser("tui", help="full-screen app (OpenTUI); `chat` is the plain version",
                       description="Full-screen app built on OpenTUI. Needs Bun 1.3.14 or later "
                                   "(offers to install it). Bare `muse-cli` opens it on a terminal "
                                   "when Bun is there; set MUSE_CLI_UI=plain to keep the plain chat. "
                                   "If it cannot connect, press R to retry or L to read your browser login.")
    p.add_argument("--demo", action="store_true",
                   help="made-up data for screenshots; never touches muse.ai")
    p.set_defaults(fn=cmd_tui)
    p = sub.add_parser("acp", help="ACP v1 JSON-RPC 2.0 server over stdio",
                       description="Standard Agent Client Protocol (ACP) v1 server over "
                                   "newline-delimited JSON-RPC 2.0 stdio for clients such as "
                                   "Zed, JetBrains, or other ACP hosts. Set MUSE_ACP_SETTLE "
                                   "to configure the settle window in seconds (default 3).")
    p.add_argument("--demo", action="store_true",
                   help="made-up data, no network")
    p.set_defaults(fn=cmd_acp)
    sub.add_parser("status", help="VM, session count, unread, identity").set_defaults(fn=cmd_status)
    p = sub.add_parser("threads", help="list chats and side chats")
    p.add_argument("--all", dest="archived", action="store_true", help="include archived")
    p.set_defaults(fn=cmd_threads)
    p = sub.add_parser("history", help="read chat messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--raw", action="store_true")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="also save files (images/videos) from these messages into DIR")
    p.set_defaults(fn=cmd_history)
    p = sub.add_parser("send", help="send the agent a message")
    p.add_argument("text"); p.add_argument("--thread", default=None)
    p.add_argument("--wait", type=int, default=90, help="seconds to wait for reply (0 = don't)")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="save files the reply produced into DIR (needs --wait); waits until the "
                        "chat is quiet for 15 s, at most --wait")
    p.set_defaults(fn=cmd_send)
    p = sub.add_parser("files", help="list files (images/videos) in recent messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_files)
    p = sub.add_parser("download", help="download a file the agent produced")
    p.add_argument("ref", help="sandbox:// path, media URL, message id, or history seq")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("--thread", default=None, help="side chat to search for a message id/seq")
    p.add_argument("--limit", type=int, default=50, help="messages to search for a message id/seq")
    p.add_argument("-f", "--force", action="store_true", help="overwrite existing files")
    p.set_defaults(fn=cmd_download)
    p = sub.add_parser("watch", help="tail live agent events")
    p.add_argument("--timeout", type=int, default=60); p.add_argument("--n", type=int, default=50)
    p.add_argument("--all", action="store_true"); p.add_argument("--thread", default=None)
    p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("feed", help="list feed units")
    p.add_argument("action", nargs="?", choices=["export"], default=None,
                   help="optional sub-action: export (stable read-only JSON envelope)")
    p.add_argument("--since", default=None,
                   help="ISO-8601 date/timestamp lower bound (used with `feed export`)")
    p.add_argument("--limit", type=int, default=None); p.add_argument("--raw", action="store_true")
    p.add_argument("--json", dest="json_out", action="store_true",
                   help="emit JSON output")
    p.set_defaults(fn=cmd_feed)
    sub.add_parser("feed-status", help="feed refresh status").set_defaults(fn=cmd_feed_status)
    p = sub.add_parser("feed-react", help="react to a feed unit")
    p.add_argument("unit"); p.add_argument("reaction", nargs="?", default="love",
                   choices=["like", "love", "dislike"], help="default: love")
    p.set_defaults(fn=cmd_feed_react)
    sub.add_parser("feed-prompt", help="show feed prompt").set_defaults(fn=cmd_feed_prompt)
    p = sub.add_parser("goals", help="list goals")
    p.add_argument("action", nargs="?", choices=["list"], default=None,
                   help="optional sub-action: list (stable read-only JSON envelope)")
    p.add_argument("--json", dest="json_out", action="store_true",
                   help="emit stable versioned JSON envelope")
    p.set_defaults(fn=cmd_goals)
    p = sub.add_parser("goal", help="show one goal"); p.add_argument("id"); p.set_defaults(fn=cmd_goal)
    sub.add_parser("ideas", help="list idea cards").set_defaults(fn=cmd_ideas)
    p = sub.add_parser("idea", help="show one idea"); p.add_argument("id"); p.set_defaults(fn=cmd_idea)
    p = sub.add_parser("idea-exec", help="execute an idea (agent acts on it)")
    p.add_argument("id")
    p.add_argument("--thread", default=None,
                   help="side chat to run it in (the server may ignore this and use the main chat)")
    p.set_defaults(fn=cmd_idea_exec)
    p = sub.add_parser("tasks", help="list scheduled tasks (reminders, recurring jobs)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_tasks)
    p = sub.add_parser("task-runs", help="recent runs of scheduled tasks")
    p.add_argument("--job", default=None, help="only runs of this task id")
    p.add_argument("--limit", type=int, default=10); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_task_runs)
    p = sub.add_parser("task-run", help="run a scheduled task now (agent does the work)")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_run)
    p = sub.add_parser("voices", help="browse the voice catalog")
    p.add_argument("--search", default=None, help="free-text search (name, accent, tone)")
    p.add_argument("--gender", default=None, choices=["F", "M", "N"])
    p.add_argument("--accent", default=None, help="e.g. American, British, Indian")
    p.add_argument("--tone", default=None, help="e.g. Warm, Friendly, Calm")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--offset", type=int, default=0)
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_voices)
    sub.add_parser("voice", help="show the agent's current voice").set_defaults(fn=cmd_voice)
    p = sub.add_parser("email", help="the agent's Muse Mail inbox: mailbox and threads")
    p.add_argument("--cursor", default=None, help="next_cursor from a previous page")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_email)
    p = sub.add_parser("email-thread", help="read one Muse Mail thread")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_thread)
    p = sub.add_parser("email-message", help="read one Muse Mail message")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_message)
    p = sub.add_parser("email-attachment", help="save a Muse Mail attachment")
    p.add_argument("message", help="message id"); p.add_argument("index", type=int,
                   help="attachment index from email-thread / email-message")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_email_attachment)
    p = sub.add_parser("peers", help="Trusted Network status and connected Muse agents")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_peers)
    p = sub.add_parser("export-data", help="download all your agent's data as a ZIP")
    p.add_argument("-o", "--output", default=".",
                   help="directory (file name comes from the server) or .zip path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the web app's limit, 65 minutes)")
    p.set_defaults(fn=cmd_export_data)
    sub.add_parser("unread", help="unread counts").set_defaults(fn=cmd_unread)
    p = sub.add_parser("seen", help="mark a thread seen"); p.add_argument("thread")
    p.set_defaults(fn=cmd_seen)
    p = sub.add_parser("session-start", help="start a new side chat")
    p.add_argument("--title", default=None); p.set_defaults(fn=cmd_session_start)
    for kind, help_text in [("rename", "rename a session"), ("pin", "pin a session"),
                            ("unpin", "unpin a session"), ("archive", "archive a session"),
                            ("unarchive", "unarchive a session"), ("delete", "delete a session")]:
        p = sub.add_parser(f"session-{kind}", help=help_text)
        p.add_argument("id")
        if kind == "rename":
            p.add_argument("title")
        p.set_defaults(fn=cmd_session_op(kind))
    sub.add_parser("wake", help="request a VM wake").set_defaults(fn=cmd_wake)
    p = sub.add_parser("update", help="upgrade this install and its agent skill to the latest release")
    p.add_argument("--skill", action="store_true",
                   help="only install or refresh the agent skill (no package upgrade)")
    p.set_defaults(fn=cmd_update)
    p = sub.add_parser("search", help="search messages across chats")
    p.add_argument("query", help="search query")
    p.add_argument("--thread", default=None, help="limit search to one side chat")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_search)
    p = sub.add_parser("delete-message", help="delete one message from a chat")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_message)
    p = sub.add_parser("delete-turn", help="delete a conversation turn by message id")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_turn)
    p = sub.add_parser("activity", help="list recent agent activity")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_activity)
    p = sub.add_parser("goal-actions", help="list recorded activity actions for a goal")
    p.add_argument("id", help="goal id from `goals`")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(fn=cmd_goal_actions)
    p = sub.add_parser("task-pause", help="pause a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_pause)
    p = sub.add_parser("task-resume", help="resume a paused scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_resume)
    p = sub.add_parser("task-delete", help="delete a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_delete)
    p = sub.add_parser("connectors", help="list integrations and connection states")
    p.add_argument("--connected", action="store_true", help="only connected integrations")
    p.add_argument("--search", default=None, help="filter by id, name, or description")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connectors)
    p = sub.add_parser("connector", help="show one connector (and its accounts if multi-account)")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connector)
    p = sub.add_parser("connector-webhooks", help="show webhook sources for a connector")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.set_defaults(fn=cmd_connector_webhooks)
    p = sub.add_parser("connector-reconnect", help="get a reconnect URL for a connector or account")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.add_argument("--thread", default=None, help="optional chat session id")
    p.set_defaults(fn=cmd_connector_reconnect)
    p = sub.add_parser("spaces", help="list your Muse Spaces")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_spaces)
    p = sub.add_parser("space-rename", help="rename a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_space_rename)
    p = sub.add_parser("space-side-chat", help="get or set the side chat linked to a Space")
    p.add_argument("space", help="space UUID or slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--set", metavar="SESSION_ID", default=None, help="link this side chat id")
    g.add_argument("--clear", action="store_true", help="unlink the side chat")
    p.set_defaults(fn=cmd_space_side_chat)
    p = sub.add_parser("space-share", help="show sharing status, settings, or safety review for a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--settings", action="store_true", help="show share settings and disclosure")
    g.add_argument("--review", action="store_true", help="show safety review")
    p.set_defaults(fn=cmd_space_share)
    p = sub.add_parser("space-export", help="download a Space as standalone HTML")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("-o", "--output", default=".", help="directory (end with / to create) or .html file path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_space_export)
    p = sub.add_parser("space-template", help="publish, withdraw, inspect tables, or preview card for Space templates")
    st = p.add_subparsers(dest="op", required=True)
    sp = st.add_parser("publish", help="publish a Space as a template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--confirmation-token", default=None, help="optional confirmation token")
    sp.add_argument("--body", default=None, help="extra JSON object body fields")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("withdraw", help="unpublish a shared Space template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("tables", help="prepare or inspect tables for a Space template (110 s default timeout)")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--timeout", type=int, default=None, help="seconds to wait (default: 110)")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("card", help="preview a template gallery card from its link")
    sp.add_argument("link", help="template share URL")
    sp.set_defaults(fn=cmd_space_template)
    p = sub.add_parser("peers-suggestions", help="list or search Trusted Network peer suggestions")
    p.add_argument("--purpose", default=None, help="optional suggestion purpose (default: add_connection on search)")
    p.add_argument("--search", default=None, help="search people by query")
    p.set_defaults(fn=cmd_peers_suggestions)
    sub.add_parser("peers-inbox", help="list pending Trusted Network invitations").set_defaults(fn=cmd_peers_inbox)
    p = sub.add_parser("peers-accept", help="accept a Trusted Network inbox invitation by delivery id")
    p.add_argument("delivery_id", help="delivery id from `peers-inbox`")
    p.set_defaults(fn=cmd_peers_accept)
    p = sub.add_parser("peers-connect", help="connect with a peer connection id")
    p.add_argument("connection_id", help="connection id")
    p.set_defaults(fn=cmd_peers_connect)
    p = sub.add_parser("peers-confirm", help="confirm a pending peer relationship request")
    p.add_argument("id", help="relationship_generation_id")
    p.set_defaults(fn=cmd_peers_confirm)
    p = sub.add_parser("peers-invite-link", help="fetch the share link for a peer invite")
    p.add_argument("invite_id", help="invite id")
    p.set_defaults(fn=cmd_peers_invite_link)
    p = sub.add_parser("nodes", help="list paired devices (nodes)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_nodes)
    p = sub.add_parser("node-rename", help="rename a paired device (node)")
    p.add_argument("id", help="node id from `nodes`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_node_rename)
    sub.add_parser("travelers", help="list saved traveler profiles").set_defaults(fn=cmd_travelers)
    p = sub.add_parser("avatar", help="show the agent's avatar assets or videos")
    p.add_argument("--videos", action="store_true", help="list avatar videos instead of assets")
    p.set_defaults(fn=cmd_avatar)
    p = sub.add_parser("raw", help="call any gateway method (escape hatch)")
    p.add_argument("method"); p.add_argument("--body", default=None)
    p.add_argument("--param", action="append", default=[], help="path param k=v (repeatable)")
    p.add_argument("--query", action="append", default=[], help="query param k=v (repeatable)")
    p.add_argument("-o", "--output", default=None, help="save raw response bytes to FILE")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the method's own limit, else 30)")
    p.set_defaults(fn=cmd_raw)
    return ap


def _utf8_pipes():
    """Pipes and files get UTF-8. Windows defaults to a code page without emoji."""
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            # A lone surrogate from a cut-off emoji becomes its JSON escape.
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def main(argv=None):
    _utf8_pipes()
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd is None:
        from . import tui
        bun = tui.should_open()
        if bun:
            args.cmd, args.fn, args.bun, args.ask = "tui", cmd_tui, bun, False
        else:
            args.cmd, args.fn = "chat", _chat
    # A piped command prints JSON. The notice stays off unless both streams
    # are a terminal; `update` is already upgrading and `acp` owns stdio.
    notice = None if args.cmd in ("update", "acp") else start_update_check()
    if args.cmd == "tui":
        args.update_check = notice
    try:
        try:
            args.fn(args)
            # Flush here: with a block-buffered pipe, a closed reader only
            # surfaces at flush time, which would otherwise be after this handler.
            sys.stdout.flush()
        except AuthError as e:
            print(f"auth error: {e}", file=sys.stderr)
            sys.exit(2)
        except GatewayError as e:
            print(f"gateway error: {e}", file=sys.stderr)
            sys.exit(3)
        except TimeoutError as e:
            print(f"timeout: {e}", file=sys.stderr)
            sys.exit(4)
        except CurlError as e:  # also WebSocketError and every RequestException
            timeout = is_timeout(e)
            print(f"{'timeout' if timeout else 'network error'}: {error_text(e)}", file=sys.stderr)
            sys.exit(4 if timeout else 3)
        except BrokenPipeError:
            # The reader (`head`, `jq -e`) closed early. Point stdout at devnull
            # so the interpreter's exit-time flush does not raise again.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            sys.exit(141)
        except OSError as e:  # a full disk, a folder without write access
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            sys.exit(130)
    finally:
        finish_update_check(notice)


if __name__ == "__main__":
    main()
