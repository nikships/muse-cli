"""`muse-cli auth login`: log in to muse.ai from a terminal.

For machines with no desktop browser (a server over SSH, a phone's terminal
app). It drives a fresh headless Chromium through agent-browser, asks only
for what the current muse.ai login screen asks (email or phone number, then
the code it sends), fills it in and presses that screen's own button. It
returns the muse.ai cookie jar once `hatch_sess` is set; `cli._save_jar`
writes it.

Typed values reach the browser through `agent-browser batch` on stdin, never
on a command line, so they do not show up in `ps`.
"""
import getpass
import json
import re
import sys
import time

SESSION = "muse-cli-login"
ORIGIN = "https://muse.ai/"
DOMAINS = ("muse.ai", ".muse.ai")  # what gateway.load_cookies reads
POLL = 3
DEADLINE = 15 * 60

ITEM = re.compile(r'^\s*- (\w+) "(.*?)" \[(.*?)\]')
REF = re.compile(r"\bref=(e\d+)")
TEXT = re.compile(r'^\s*- (?:StaticText|alert) "(.*?)"')
SUBMIT = re.compile(r"^(continue|next|log ?in|sign ?in|submit|confirm|verify|done)$", re.I)
SECRET = re.compile(r"password|passcode", re.I)
NOISE = re.compile(r"download apps|learn more|guided tour|see how muse", re.I)
ERROR = re.compile(r"incorrect|invalid|wrong|try again|couldn't|could not|doesn't match|expired", re.I)


class LoginError(Exception):
    pass


def _say(msg, end="\n"):
    print(msg, file=sys.stderr, end=end, flush=True)


def _ask(prompt):
    # input(prompt) would write the prompt to stdout, which may be redirected.
    _say(prompt, end="")
    return input()


def _items(snapshot):
    """(kind, name, ref) for each element of `snapshot -i`, in page order."""
    items = []
    for line in snapshot.splitlines():
        m = ITEM.match(line)
        ref = m and REF.search(m.group(3))
        if ref:
            items.append((m.group(1), m.group(2), ref.group(1)))
    return items


def muse_jar(run):
    data = run(["cookies", "get"])
    cookies = data.get("cookies") or data.get("items") or []
    return [c for c in cookies if isinstance(c, dict) and c.get("domain") in DOMAINS]


def _logged_in(jar):
    return any(c.get("name") == "hatch_sess" and c.get("value") for c in jar)


def _click(run, ref):
    try:
        run(["click", f"@{ref}"])
    except RuntimeError:
        # muse.ai's Continue button sits under its own label span, which
        # agent-browser refuses to click through. Enter on it submits.
        run(["focus", f"@{ref}"])
        run(["press", "Enter"])


def _fill(run, values):
    try:
        run(["batch", "--bail"], stdin=json.dumps([["fill", f"@{ref}", v] for ref, v in values]),
            require_json=False)
    except RuntimeError:
        # The error echoes the batch, typed values included: never show it.
        raise RuntimeError("could not fill in the form") from None


def _step(run, ask, secret, say):
    """Handle one screen. False when it had nothing to type or pick."""
    items = _items(run(["snapshot", "-i"]).get("snapshot") or "")
    full = run(["snapshot"]).get("snapshot") or ""
    if "captcha" in full.lower():
        raise LoginError("muse.ai asked for a captcha, which a terminal cannot show.")
    boxes = [(i, n, r) for i, (k, n, r) in enumerate(items) if k in ("textbox", "searchbox")]
    choices = [(n, r) for k, n, r in items if k in ("button", "link", "checkbox") and not NOISE.search(n)]
    if not boxes and not choices:
        return False
    first = boxes[0][0] if boxes else len(items)
    heads = [n for k, n, _ in items[:first] if k == "heading"]
    say("")
    if heads:
        say(heads[-1] if boxes else heads[0])
    for line in full.splitlines():
        m = TEXT.match(line)
        if m and ERROR.search(m.group(1)):
            say(f"  ! {m.group(1)}")
    if boxes:
        values = [(r, secret(f"{n}: ") if SECRET.search(n) else ask(f"{n}: ")) for _, n, r in boxes]
        _fill(run, values)
        submit = next((r for k, n, r in items[boxes[-1][0]:]
                       if k == "button" and SUBMIT.match(n.strip())), None)
        if submit:
            _click(run, submit)
        else:
            run(["press", "Enter"])
        return True
    for i, (name, _) in enumerate(choices, 1):
        say(f"  {i}. {name}")
    pick = ask("Pick a number (Enter to look again): ").strip()
    if pick.isdigit() and 1 <= int(pick) <= len(choices):
        _click(run, choices[int(pick) - 1][1])
    return True


def login(run, ask=_ask, secret=getpass.getpass, say=_say, sleep=time.sleep,
          clock=time.monotonic, deadline=DEADLINE):
    """Walk the muse.ai login and return its cookie jar.

    `run(args, stdin=None, require_json=True)` runs one agent-browser command
    in the login session and returns the envelope's data, or raises
    RuntimeError. Raises LoginError, TimeoutError, or EOFError (Ctrl-D).
    """
    try:
        run(["close"])  # a session left over from an interrupted run
    except RuntimeError:
        pass
    try:
        run(["open", ORIGIN])
    except RuntimeError as e:
        raise LoginError(f"could not start the browser: {e}\n"
                         "If agent-browser has never downloaded one, run "
                         "`agent-browser install` (on Linux add --with-deps).") from None
    say("Log in to muse.ai. Answer what each screen asks; Ctrl-C stops.")
    end = clock() + deadline
    empty = 0
    try:
        while True:
            sleep(POLL)
            try:
                # Cookies first: an answer typed after the deadline still logs in.
                jar = muse_jar(run)
                if _logged_in(jar):
                    return jar
                if clock() > end:
                    raise TimeoutError(f"no muse.ai login after {deadline // 60} minutes")
                empty = 0 if _step(run, ask, secret, say) else empty + 1
                if empty >= 2:
                    # Headless, muse.ai's landing page sometimes renders and
                    # then goes blank a few seconds later; opening it again fixes it.
                    say("The page is empty; opening muse.ai again.")
                    run(["open", ORIGIN])
                    empty = 0
            except RuntimeError as e:
                say(f"browser error, looking again: {(str(e).splitlines() or ['?'])[0]}")
                if clock() > end:
                    raise TimeoutError(f"no muse.ai login after {deadline // 60} minutes") from None
    finally:
        try:
            run(["close"])
        except RuntimeError:
            pass
