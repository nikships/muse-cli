"""Tell an interactive user when a newer muse-cli is on PyPI.

Same shape as `gh` and `uv`: look at most once a day, never on a pipe or in
CI, never fail the command, and print the upgrade command instead of
replacing the install. uv tools do not upgrade themselves.
"""
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.request

from . import __version__
from .skill import skill_path

CHECK_INTERVAL = 24 * 60 * 60
FAIL_BACKOFF = 60 * 60
STATE_FILE = os.path.expanduser("~/.config/muse-cli/update.json")
PYPI_URL = "https://pypi.org/pypi/muse-cli/json"


def version_key(value):
    """Stable x.y.z as a tuple. Pre-releases and junk compare as absent."""
    text = str(value).strip().lstrip("v").split("+", 1)[0]
    if not text or any(c.isalpha() for c in text):
        return None
    try:
        return tuple(int(part) for part in text.split("."))
    except ValueError:
        return None


def is_newer(latest, current):
    new, old = version_key(latest), version_key(current)
    return bool(new and old and new > old)


def upgrade_argv():
    """The upgrade command for this install. uv tool, pipx, or pip."""
    prefix = os.path.realpath(sys.prefix)
    sep = os.sep
    if f"{sep}uv{sep}tools{sep}" in prefix:
        return ["uv", "tool", "upgrade", "muse-cli"]
    if f"{sep}pipx{sep}" in prefix:
        return ["pipx", "upgrade", "muse-cli"]
    return [sys.executable, "-m", "pip", "install", "-U", "muse-cli"]


def uv_requirement():
    """What this uv tool was installed as, with its extras and version limit.

    None when it came from git, a folder or a file instead of an index.
    """
    try:
        with open(os.path.join(sys.prefix, "uv-receipt.toml"), encoding="utf-8") as fh:
            row = re.search(r'\{ *name = "muse-cli"([^}]*)\}', fh.read())
    except OSError:
        row = None
    if row is None:
        return "muse-cli"
    fields = dict(re.findall(r'([\w-]+) = (\[[^\]]*\]|"[^"]*")', row[1]))
    if set(fields) - {"extras", "specifier"}:
        return None
    extras = ",".join(re.findall(r'"([^"]*)"', fields.get("extras", "")))
    return "muse-cli" + (f"[{extras}]" if extras else "") + fields.get("specifier", "").strip('"')


def upgrade_command():
    return " ".join(upgrade_argv())


def _should_check():
    if os.environ.get("MUSE_NO_UPDATE_CHECK"):
        return False
    if os.environ.get("MUSE_CLI_NO_UPDATE_CHECK", "").strip().lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("CI"):
        return False
    try:
        return sys.stdout.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _load_state():
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(data):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _fetch_latest():
    req = urllib.request.Request(
        PYPI_URL,
        headers={"Accept": "application/json", "User-Agent": f"muse-cli/{__version__}"},
    )
    with urllib.request.urlopen(req, timeout=2) as resp:
        payload = json.loads(resp.read().decode())
    return str(payload["info"]["version"])


def start_update_check():
    """Begin a check, or return a cached result. None when the notice is off."""
    if not _should_check():
        return None
    state = _load_state()
    latest = state.get("latest") or ""
    checked = float(state.get("checked_at") or 0)
    if latest and time.time() - checked < CHECK_INTERVAL:
        return {"latest": latest}
    holder = {"latest": None, "thread": None}

    def work():
        try:
            found = _fetch_latest()
            holder["latest"] = found
            _save_state({"checked_at": time.time(), "latest": found})
        except Exception:
            # Offline or PyPI blip: try again in an hour, keep any known version.
            holder["latest"] = latest or None
            _save_state({
                "checked_at": time.time() - CHECK_INTERVAL + FAIL_BACKOFF,
                "latest": latest,
            })

    thread = threading.Thread(target=work, daemon=True)
    holder["thread"] = thread
    thread.start()
    return holder


def available_update(holder, timeout=1.5):
    if not holder:
        return None
    thread = holder.get("thread")
    if thread is not None:
        thread.join(timeout=timeout)
    latest = holder.get("latest")
    return latest if is_newer(latest, __version__) else None


def finish_update_check(holder):
    """Print the notice on stderr once the check has had a moment to finish."""
    latest = available_update(holder)
    if latest is None:
        return
    print(
        f"\nA new release of muse-cli is available: {__version__} → {latest}\n"
        f"To upgrade, run: {upgrade_command()}\n",
        file=sys.stderr,
    )


def sync_skill_cmd():
    """Install or refresh the agent skill. Returns an exit code."""
    from .skill import sync_skill
    try:
        status, path = sync_skill(create=True)
    except OSError as e:
        print(f"could not write the skill: {e}", file=sys.stderr)
        return 1
    messages = {
        "updated": f"skill updated: {path}",
        "installed": f"skill installed: {path}",
        "current": f"skill already up to date: {path}",
        "no-source": "this install has no bundled skill; run install.sh to fetch it",
    }
    print(messages[status], file=sys.stderr)
    return 1 if status == "no-source" else 0


def cmd_update(args):
    if args.skill:
        raise SystemExit(sync_skill_cmd())
    argv = upgrade_argv()
    if argv[0] != sys.executable and shutil.which(argv[0]) is None:
        print(f"{argv[0]} is not on PATH.", file=sys.stderr)
        print(f"To upgrade, run: {upgrade_command()}", file=sys.stderr)
        sys.exit(1)
    requirement = uv_requirement() if os.name == "nt" and argv[0] == "uv" else None
    if requirement:
        # `uv tool upgrade` also replaces muse-cli.exe, which Windows locks
        # while this command runs, and fails after upgrading the package.
        argv = ["uv", "pip", "install", "--python", sys.executable, "--upgrade", requirement]
    print(f"running: {' '.join(argv)}", file=sys.stderr)
    import subprocess
    code = subprocess.call(argv)
    if code == 0 and os.path.exists(skill_path()):
        # The upgrade replaced this package on disk, so refresh the skill from
        # a new interpreter that loads the new version's bundled copy.
        refreshed = subprocess.call([sys.executable, "-m", "muse_cli", "update", "--skill"])
        if refreshed != 0:
            print("skill not refreshed; run `muse-cli update --skill`", file=sys.stderr)
    raise SystemExit(code)
