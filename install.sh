#!/usr/bin/env bash
# muse-cli installer: the CLI (from PyPI, via uv), the agent skill, and Bun for
# the full-screen app. Installs whatever is missing and checks each step.
# macOS, Linux, WSL, and Git Bash on Windows (which hands off to install.ps1):
#   curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | bash
# Windows PowerShell:
#   irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
set -u

REPO_URL="${MUSE_CLI_REPO:-https://github.com/nikships/muse-cli.git}"
RAW_URL="${MUSE_CLI_RAW:-https://raw.githubusercontent.com/nikships/muse-cli/main}"
SKILL_DIR="${MUSE_CLI_SKILLS:-$HOME/.agents/skills}"
BIN_NAME="muse-cli"   # 'muse' clashes with Muse Code, don't use it
LEGACY_BIN="${MUSE_CLI_BIN:-$HOME/bin}/$BIN_NAME"
# Keep in sync with MIN_BUN in src/muse_cli/tui.py.
MIN_BUN="1.3.14"

ORIG_PATH="$PATH"

fail() { echo "install failed: $1" >&2; exit 1; }

case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*)
    # uv and Bun need their native Windows installers, so run install.ps1.
    command -v powershell.exe >/dev/null || fail "powershell.exe not found"
    # Piped through curl, BASH_SOURCE is empty: never pick up ./install.ps1.
    src="${BASH_SOURCE[0]:-}"
    tmp=""
    if [ -n "$src" ] && [ -f "$(dirname "$src")/install.ps1" ]; then
      ps1="$(dirname "$src")/install.ps1"
    else
      tmp="$(mktemp -d)" || fail "could not create a temporary directory"
      ps1="$tmp/install.ps1"
      curl -fsSL "$RAW_URL/install.ps1" -o "$ps1" || { rm -rf "$tmp"; fail "could not download install.ps1"; }
    fi
    echo "Windows detected; running install.ps1 in PowerShell"
    # This shell's stdin is the curl pipe, so the app cannot open from here.
    MUSE_CLI_NO_LAUNCH=1 powershell.exe -NoProfile -ExecutionPolicy Bypass \
      -File "$(cygpath -w "$ps1" 2>/dev/null || echo "$ps1")"
    code=$?
    [ -n "$tmp" ] && rm -rf "$tmp"
    exit "$code"
    ;;
esac

command -v curl >/dev/null || fail "curl not found; install curl with your package manager and rerun"

# A shell opened before uv was installed may not have ~/.local/bin yet.
command -v uv >/dev/null || [ ! -x "$HOME/.local/bin/uv" ] || export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null; then
  echo "installing uv"
  curl -fsSL https://astral.sh/uv/install.sh | sh || fail "uv install failed"
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null || fail "uv not found after install"
echo "uv: $(uv --version 2>/dev/null)"

echo "installing $BIN_NAME with uv"
# Voice calls need compiled audio packages, which not every machine has a build of.
if ! uv tool install --upgrade "muse-cli[voice]"; then
  echo "could not install voice call support, installing $BIN_NAME without it"
  if ! uv tool install --upgrade muse-cli; then
    echo "PyPI install failed, installing from $REPO_URL"
    uv tool install --upgrade "git+$REPO_URL" || fail "uv tool install failed"
  fi
fi

BIN_DIR="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
# uv prints the bin dir with a literal ".." inside; normalize it so the PATH
# check below compares real paths.
[ -d "$BIN_DIR" ] && BIN_DIR="$(cd "$BIN_DIR" && pwd)"
MUSE="$BIN_DIR/$BIN_NAME"
version="$("$MUSE" --version 2>/dev/null)" || fail "$MUSE does not run"
echo "$BIN_NAME: $version"

# Older installers wrote a launcher into ~/bin that runs a git checkout's
# cli.py; it would shadow the new command and break once the checkout updates.
if [ -f "$LEGACY_BIN" ] && grep -q "cli.py" "$LEGACY_BIN" 2>/dev/null; then
  rm -f "$LEGACY_BIN"
  echo "removed old launcher at $LEGACY_BIN"
fi

# The wheel bundles the skill that matches this version; download it only
# when that copy is missing.
if ! MUSE_CLI_SKILLS="$SKILL_DIR" "$MUSE" update --skill 2>/dev/null; then
  mkdir -p "$SKILL_DIR/muse-cli"
  curl -fsSL "$RAW_URL/skills/muse-cli/SKILL.md" -o "$SKILL_DIR/muse-cli/SKILL.md" \
    || fail "skill download failed"
fi
echo "skill: $SKILL_DIR/muse-cli"

bun_ok() {
  v="$("$1" --version 2>/dev/null)" || return 1
  printf '%s\n%s\n' "$MIN_BUN" "${v%%[-+]*}" | sort -t. -k1,1n -k2,2n -k3,3n -C
}
find_bun() {
  command -v bun 2>/dev/null && return
  [ -x "$HOME/.bun/bin/bun" ] && echo "$HOME/.bun/bin/bun"
}
bun_ready=""
if [ "${MUSE_CLI_NO_BUN:-}" = 1 ]; then
  echo "bun: skipped (MUSE_CLI_NO_BUN=1); $BIN_NAME opens the plain chat"
else
  bun="$(find_bun)"
  if [ -n "$bun" ] && ! bun_ok "$bun"; then
    echo "upgrading Bun to $MIN_BUN or later for the full-screen app"
    "$bun" upgrade >/dev/null 2>&1 || true
  elif [ -z "$bun" ]; then
    if [ "$(uname -s)" != Darwin ] && ! command -v unzip >/dev/null; then
      echo "bun: not installed, because the Bun installer needs unzip."
      echo "     Install unzip with your package manager, then rerun this installer."
    else
      echo "installing Bun for the full-screen app"
      curl -fsSL https://bun.sh/install | bash >/dev/null 2>&1 || true
      bun="$(find_bun)"
    fi
  fi
  if [ -n "$bun" ] && bun_ok "$bun"; then
    bun_ready=1
    echo "bun: $("$bun" --version) ($bun)"
  elif [ -n "$bun" ]; then
    echo "bun: $("$bun" --version 2>/dev/null) is older than $MIN_BUN; $BIN_NAME opens the plain chat"
    echo "     until you run 'bun upgrade'."
  elif command -v unzip >/dev/null || [ "$(uname -s)" = Darwin ]; then
    echo "bun: install failed; $BIN_NAME opens the plain chat. Retry with:"
    echo "     curl -fsSL https://bun.sh/install | bash"
  fi
fi

case ":$ORIG_PATH:" in
  *":$BIN_DIR:"*) ;;
  *) uv tool update-shell >/dev/null 2>&1 || true
     echo "NOTE: open a new terminal to get $BIN_DIR on your PATH, or use $MUSE" ;;
esac

# The pipe owns stdin. Reopen stdout's terminal device for Bun's keyboard input;
# Bun on macOS cannot watch the generic /dev/tty alias with kqueue.
if [ -t 1 ] && [ -z "${CI:-}" ] && [ "${MUSE_CLI_NO_LAUNCH:-}" != 1 ] &&
    { tty_path="$(tty <&3)"; } 3>&1 && { exec 3<"$tty_path"; } 2>/dev/null; then
  echo "Opening $BIN_NAME..."
  # Without a usable Bun, `tui` would offer to install it again.
  if [ "${MUSE_CLI_UI:-}" = plain ] || [ -z "$bun_ready" ]; then
    exec "$MUSE" chat <&3 3<&-
  fi
  exec "$MUSE" tui <&3 3<&-
fi

echo
echo "muse-cli is installed. Log in once before any other command."
echo "Easiest on any system: log in at https://muse.ai/ in Firefox, then run"
echo "  $BIN_NAME auth export && $BIN_NAME status"
echo
if [ "$(uname -s)" = "Darwin" ]; then
  echo "On a Mac, log in at https://muse.ai/ in Chrome, Brave, Arc or Edge, then:"
  echo "  1. $BIN_NAME auth export"
  echo "     macOS asks once to let \`security\` use the browser's Safe Storage key."
  echo "     Click Allow. No Node.js or debugging port is needed."
  echo "     Success looks like:"
  echo "       saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt (from chrome (Default))"
  echo "  2. $BIN_NAME status"
  echo
  echo "Using Safari, or the export does not work? Copy cookies by hand:"
  echo "    DevTools (F12) → Application → Cookies → https://muse.ai"
  echo "    One line in ~/.config/muse-cli/cookies.txt (hatch_sess is required):"
  echo "      hatch_sess=VALUE; other_name=other_value"
  echo "    chmod 600 ~/.config/muse-cli/cookies.txt"
  echo "    $BIN_NAME status"
else
  echo "Using Chrome instead? Chrome shares its cookies after you turn on remote debugging"
  echo "in the window where you are logged in to muse.ai."
  echo
  if command -v agent-browser >/dev/null 2>&1; then
    ab_ver="$(agent-browser --version 2>/dev/null || echo found)"
    echo "agent-browser: already installed ($ab_ver)"
  else
    echo "agent-browser: not installed. auth export needs it to read Chrome."
    if command -v npm >/dev/null 2>&1; then
      echo "  npm is available. Run:"
      echo "    npm i -g agent-browser"
      echo "    agent-browser --version"
    else
      echo "  Node.js is not on PATH (no npm)."
      echo "    1. Install Node.js LTS from https://nodejs.org"
      echo "    2. Open a new terminal"
      echo "    3. npm i -g agent-browser"
      echo "    4. agent-browser --version"
    fi
    echo "  If npm says EACCES, it cannot write to its global bin directory."
    echo "  Use an npm prefix you own, or the same rights you use for other global npm tools."
  fi
  echo
  echo "Then, in the Google Chrome window you already use for muse.ai:"
  echo "  1. Paste this in the address bar and open it:"
  echo "       chrome://inspect/#remote-debugging"
  echo "     Turn on remote debugging"
  echo "     (\"Allow remote debugging for this browser instance\")."
  echo "     Needs Chrome 144 or newer. Leave Chrome open."
  echo "  2. Open https://muse.ai/ in that same window and log in."
  echo "     Leave that tab in front. The export reads the active tab."
  echo "  3. $BIN_NAME auth export"
  echo "     If Chrome asks to allow the connection, click Allow."
  echo "     If the command failed before that click, run it again."
  echo "     Success looks like:"
  echo "       saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt"
  echo "  4. $BIN_NAME status"
  echo
  echo "Stay in that Chrome. A second Chrome started with --remote-debugging-port"
  echo "is a different profile and does not have your muse.ai login."
  echo
  echo "The export command prints this same fix when it fails. Two other cases:"
  echo "  - \"daemon already running\": agent-browser close && $BIN_NAME auth export"
  echo "  - no Node, or you do not want remote debugging on: copy cookies by hand"
  echo "    DevTools (F12) → Application → Cookies → https://muse.ai"
  echo "    One line in ~/.config/muse-cli/cookies.txt (hatch_sess is required):"
  echo "      hatch_sess=VALUE; other_name=other_value"
  echo "    chmod 600 ~/.config/muse-cli/cookies.txt"
  echo "    $BIN_NAME status"
fi
echo
echo "Full write-up: https://github.com/nikships/muse-cli#log-in-once"
echo
echo "Updates: in a terminal, $BIN_NAME notices a newer PyPI release once a day."
echo "Upgrade with: $BIN_NAME update"
