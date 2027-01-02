<div align="center">

# muse-cli

Talk to your personal muse.ai AI agent from the terminal.

[简体中文](README.zh.md)

[![PyPI](https://img.shields.io/pypi/v/muse-cli?style=for-the-badge)](https://pypi.org/project/muse-cli/)
[![Python](https://img.shields.io/pypi/pyversions/muse-cli?style=for-the-badge)](https://pypi.org/project/muse-cli/)
[![Downloads](https://img.shields.io/pepy/dt/muse-cli?style=for-the-badge)](https://pepy.tech/project/muse-cli)
[![License: MIT](https://img.shields.io/github/license/nikships/muse-cli?style=for-the-badge)](https://github.com/nikships/muse-cli/blob/main/LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/nikships/muse-cli?style=for-the-badge)](https://github.com/nikships/muse-cli/stargazers)
[![Website](https://img.shields.io/badge/website-live-3fb950?style=for-the-badge)](https://muse-cli-web.web.app)

</div>

[![The muse-cli website: Jolly, the Muse mascot, in front of the muse-cli title and the install command](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/website.webp)](https://muse-cli-web.web.app)

## Quick Start

One command installs everything and opens Muse. You don't need Python or
anything else installed first.

**macOS, Linux, WSL:**

```bash
curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | bash
```

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
```

From `cmd.exe`, run
`powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex"`.
In Git Bash, the `curl` command works too. It hands off to the PowerShell
installer.

![The muse-cli full-screen app in demo mode](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/tui.png)

The installer checks for each piece, installs only what is missing, and
prints what it found:

- [uv](https://docs.astral.sh/uv/), which also fetches a Python 3.10+ when
  your system has none
- the `muse-cli` command, from PyPI, with voice call support where your
  platform has builds of it
- the agent skill, at `~/.agents/skills/muse-cli`
- [Bun](https://bun.sh) 1.3.14 or later, for the full-screen app (on Linux,
  the Bun installer needs `unzip`)

Then it opens Muse in the same terminal. If it's your first time, follow the
sign-in prompt there. Run it again at any time to repair or upgrade an install.

To install without opening the app, replace `| bash` with
`| MUSE_CLI_NO_LAUNCH=1 bash`, or in PowerShell run
`$env:MUSE_CLI_NO_LAUNCH = '1'` first. CI and installs without a terminal skip
the launch automatically. Set `MUSE_CLI_NO_BUN=1` the same way to skip Bun; bare
`muse-cli` then opens the plain chat.

Already use Python tools? Install the package directly:

```bash
uv tool install muse-cli      # or: pipx install muse-cli   /   pip install muse-cli
```

The command is `muse-cli`. The name `muse` belongs to Muse Code on many machines.

Upgrade with `muse-cli update`. It also refreshes the agent skill if you installed one (the skill ships inside the package, so it always matches the CLI). `muse-cli update --skill` refreshes or installs just the skill, with no package upgrade, which is handy after `pip` or `pipx` installs. In a terminal it checks PyPI once a day and shows newer releases in the full-screen app and on stderr. It does not upgrade itself. Set `MUSE_NO_UPDATE_CHECK=1` to silence the notice. The check stays quiet when output is piped or `CI` is set. Remove with `uv tool uninstall muse-cli`.

If you installed with uv, pipx, or pip instead, follow [Log in once](#log-in-once)
before running commands that talk to Muse.

## What is this?

A command-line client for your personal muse.ai AI agent: chat from the terminal, automate it with scripts, and manage side chats, feed, goals, ideas, and sessions without opening a browser. It speaks the app's own gateway protocol directly: HTTPS auth, then an encrypted Noise-XX WebSocket to your personal VM.

- **A full-screen app:** `muse-cli` opens a chat app built on [OpenTUI](https://github.com/anomalyco/opentui), with your chats, feed, goals, ideas, tasks, mail and files a keystroke away.
- **Chat from the shell:** send a message and get the agent's reply back as JSON.
- **Script it:** every command prints JSON, so it pipes into `jq`, cron jobs, and other AI agents.
- **Full coverage:** named commands for the common tasks, plus a `raw` escape hatch for all 457 gateway methods.
- **Agent-ready:** ships an agent skill so coding agents can drive your muse.ai agent for you.

## Agents driving agents

Prompt a coding agent, it activates the muse-cli skill and runs read-only
commands for you. Live session below: a Droid worker runs `muse-cli status`
and `muse-cli goals`, then reports back.

![Droid agent using muse-cli to check status and goals](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/demo-agent.png)

## Log in once

muse-cli borrows the login you already have in your browser, saves those
cookies to `~/.config/muse-cli/cookies.txt` (mode `600`, only your user can
read it), and after that talks to muse.ai directly. Access tokens are reused
for up to 15 minutes (`tokens.json`, mode `600`), so commands start fast. When a command later says the cookies expired, repeat
this section.

If the full-screen app can't connect, press **R** to retry or **L** to read your browser login again. A gateway 502, 503, or 504 is retried automatically and does not mean you were signed out.

### Easiest, on any system: Firefox

1. Log in at https://muse.ai/ in Firefox.
2. Run:

```bash
muse-cli auth export
muse-cli status
```

Firefox keeps cookies unencrypted, so nothing else is needed: no Node.js, no
debugging port, no keychain prompt, and Firefox can stay open. Success looks
like `saved 10 muse.ai cookies to ... (from firefox (abc123.default-release))`.
Every Firefox profile is checked and the newest login wins. Container tabs and
private windows are not read. Force this route with `--browser firefox`.

### On a Mac (Chrome, Brave, Arc, Edge or Chromium)

1. Log in at https://muse.ai/ in your browser.
2. Run:

```bash
muse-cli auth export
muse-cli status
```

macOS asks once whether `security` may use the browser's **Safe Storage** key
(that key decrypts the browser's cookie file). Click **Allow**, or **Always
Allow** to skip the prompt next time. No Node.js and no debugging port are
needed, and the browser can be closed.

Success looks like this (the count varies):

```
saved 9 muse.ai cookies to /Users/you/.config/muse-cli/cookies.txt (from chrome (Default))
```

It reads every profile of every supported browser and uses the one that is
logged in to muse.ai. Pick one with `--browser chrome|brave|arc|edge|chromium`.
Unreadable profiles are skipped if another profile has a usable login.
Only cookies valid for `muse.ai` are exported, not subdomain-only cookies.
Expired cookies are ignored, and an empty or expired `hatch_sess` never
replaces your saved login. If the cookie database keeps changing during the
read, close the browser and retry.
If nothing is logged in, the command says so and leaves the cookies file on
disk as it was. `muse-cli status` then prints JSON with your VM id, how many
chats you have, the unread count, and your identity. That means install and
login both worked.

### Chrome on Linux or Windows, or Safari: agent-browser or by hand

Direct reading of Chromium browsers is macOS-only (Windows Chrome uses
app-bound encryption), and Safari is not supported. If no supported browser
login is found, or you run `muse-cli auth export --browser agent-browser`, the
exporter tries a running Google Chrome through [agent-browser](https://github.com/vercel-labs/agent-browser).
For a Safari-only login, use Safari's Web Inspector to find the muse.ai cookies
and save them as shown under [Copy cookies by hand](#copy-cookies-by-hand).
Do the steps in order. Each one checks itself before you continue.

#### 1. Install the cookie reader

That package comes from npm, so you need Node.js first.

```bash
node --version    # if this fails, install Node.js LTS from https://nodejs.org
                  # and open a new terminal
npm i -g agent-browser
agent-browser --version
```

`npm i -g` needs permission to write to npm's global bin directory. If it
errors with `EACCES`, pick one and use it from then on: configure an
[npm prefix you own](https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally),
or run the install with the same rights you use for other global npm tools.
Then check `command -v agent-browser` prints a path.

#### 2. Let Chrome share cookies

Open **Google Chrome**, the same profile you use for muse.ai. Paste this in
the address bar:

```
chrome://inspect/#remote-debugging
```

Turn on remote debugging. The checkbox reads **Allow remote debugging for
this browser instance**. Leave Chrome open.

Turn this on while Chrome is already open and muse.ai is loaded. The export
can see that window only after the switch is on. The page is in Chrome 144
and newer.

Stay in this window. Starting a second Chrome with
`--remote-debugging-port` opens a different profile, and that profile does
not have your muse.ai login.

#### 3. Be logged in, on a muse.ai tab

In that same Chrome window, open https://muse.ai/ and log in. Leave the tab
open. The exporter reads whichever tab is active, so the muse.ai tab has to
be the one in front when you run the next command.

#### 4. Save the login

```bash
muse-cli auth export --browser agent-browser
```

Chrome may ask to allow the debugging connection. Click **Allow**. If the
command already failed, run it again after you click Allow. Then run
`muse-cli status` to check the connection.

The command prints the fix on the failure itself. These are the ones it
recognizes:

| What it says | What to do |
| --- | --- |
| No running Chrome / remote debugging | The switch in step 2 is off. Turn it on in the Chrome you already have open, then run the command again. |
| No muse.ai tab | Step 3. Open https://muse.ai/ in that same window and leave the tab open. |
| No `hatch_sess` | The tab is open and you are logged out. Log in, then export again. The cookies file already on disk is left as it was. |
| `agent-browser` is not installed | Step 1. `node --version`, then `npm i -g agent-browser`, then a new terminal. |
| Daemon already running | A previous attempt is stuck. `agent-browser close`, then `muse-cli auth export --browser agent-browser`. |

### Copy cookies by hand

Use this when you don't have Node, or you don't want remote debugging on.

1. In Chrome, open https://muse.ai/ and log in.
2. Open DevTools (F12, or Ctrl+Shift+I) → **Application** → **Cookies** → `https://muse.ai`.
3. Copy the cookies onto one line. `hatch_sess` has to be there. Separate cookies with `; ` (semicolon, space). A Netscape cookie jar (what curl writes) and a JSON object such as `{"hatch_sess": "..."}` also work. From a cookie jar, muse-cli reads only the `muse.ai` rows.

```bash
mkdir -p ~/.config/muse-cli
printf '%s\n' 'hatch_sess=the-value-from-devtools; other_cookie=other_value' > ~/.config/muse-cli/cookies.txt
chmod 600 ~/.config/muse-cli/cookies.txt
muse-cli status
```

## Usage

```bash
muse-cli                                          # full-screen app on a terminal with Bun, else the plain chat
muse-cli tui                                      # the full-screen app (`--demo`: made-up data, no account)
muse-cli chat                                     # plain line-by-line chat
muse-cli acp                                      # ACP v1 stdio server (`--demo`: made-up data, no account; `MUSE_ACP_SETTLE` sets settle seconds, default 3)
muse-cli auth export --browser auto               # import the browser login (Firefox anywhere, Chromium on macOS)
muse-cli threads                                  # main chat + side chats
muse-cli history --limit 5                        # recent messages
muse-cli history --thread <session-id> --limit 5  # one side chat
muse-cli send "summarize my unread" --wait 120    # send + wait for the reply
muse-cli send "compare these" --attach chart.png --attach data.csv
muse-cli watch --timeout 60                       # tail live agent events
muse-cli files --limit 20                         # images/videos in recent messages
muse-cli download <seq|message-id|sandbox://...> -o ./out   # save agent-made files
muse-cli history --limit 3 --download ./out       # save files from these messages
muse-cli send "make a cat video" --wait 300 --download ./out   # waits for the chat to go quiet (15 s), at most --wait
muse-cli watch --thread <session-id>              # tail one side chat

muse-cli search "flight" --limit 10               # search messages across chats (--thread for one chat)
muse-cli delete-turn <message-id>                 # delete a turn (--thread for a side chat)
muse-cli delete-message <message-id>              # delete one message (when enabled on the VM)
muse-cli unread                                   # unread counts
muse-cli activity --limit 20                      # recent agent activity
muse-cli feed --limit 5
muse-cli feed-status                              # also: feed-prompt
muse-cli feed-react <unit-id> love                # or like, dislike
muse-cli goals                                    # one goal: muse-cli goal <id>; actions: goal-actions <id>
muse-cli ideas                                    # one idea: muse-cli idea <id>
muse-cli idea-exec <idea-id>                      # agent acts on the idea

muse-cli tasks                                    # scheduled tasks (reminders, recurring jobs)
muse-cli task-runs --job <task-id> --limit 5      # recent runs, all tasks without --job
muse-cli task-run <task-id>                       # run a scheduled task now
muse-cli task-pause <task-id>                     # pause a recurring task; resume with task-resume <id>
muse-cli task-delete <task-id>                    # delete a scheduled task

muse-cli connectors --connected                   # integrations (--search Q, or one: connector <id>)
muse-cli connector-webhooks <id>                  # webhook sources (--account <account-id>)
muse-cli connector-reconnect <id>                 # reconnect URL (--account <account-id>)

muse-cli spaces                                   # list your Muse Spaces
muse-cli space-rename <slug> "new name"           # rename a Space
muse-cli space-side-chat <slug-or-id>             # get/set linked side chat (--set <id> | --clear)
muse-cli space-share <slug>                       # share status (--settings, --review)
muse-cli space-export <slug> -o ./out/            # download a Space as standalone HTML (trailing / creates dir)
muse-cli space-template publish <slug>            # also: withdraw <slug>, tables <slug>, card <link>

muse-cli voices --gender F --accent British       # voice catalog; also --search, --tone
muse-cli voice                                    # the agent's current voice
muse-cli email                                    # Muse Mail: mailbox + threads (--cursor for more)
muse-cli email-thread <thread-id>                 # messages in a thread; also email-message <id>
muse-cli email-attachment <message-id> 0 -o ./out # save attachment number 0
muse-cli peers                                    # Trusted Network status and connected agents
muse-cli peers-suggestions --search "name"        # also: peers-inbox, peers-accept, peers-connect, peers-confirm, peers-invite-link
muse-cli nodes                                    # paired devices; rename with node-rename <id> "name"
muse-cli travelers                                # saved traveler profiles
muse-cli avatar                                   # avatar assets (--videos for avatar videos)
muse-cli export-data -o ./out                     # download all your agent's data as a ZIP

muse-cli session-start --title "trip planning"    # new side chat
muse-cli session-rename <id> "new title"
muse-cli session-archive <id>                     # also: pin, unpin, unarchive, delete
muse-cli seen <thread-id>
muse-cli wake
muse-cli raw <method> --body '{}'                 # escape hatch: any of 457 gateway methods (--param, --query, -o)
```

`send --attach FILE` uploads a local file with your message. Repeat the flag
to send several files in order. Use nonempty regular files totaling less
than 10 MiB before encoding. The agent receives each file's name and contents.
Local directories stay private. A path in the message text stays plain text.
You can combine `--attach` with `--thread`, `--wait`, and `--download`.

### The full-screen app

On a terminal, `muse-cli` opens a full-screen app built on
[OpenTUI](https://github.com/anomalyco/opentui). It needs
[Bun](https://bun.sh) 1.3.14 or later; `muse-cli tui` offers to install it.
The first run copies the app to `~/.cache/muse-cli/tui` and installs its
dependencies, which takes a few seconds once per release.

- Replies stream in as they arrive, with Markdown, code blocks and attachments.
  Click Download in a reply, or press Enter on a file in the Files tab, to
  save it to `~/Downloads/muse`.
- `Tab` focuses the chat list. When it isn't docked, it opens over the current
  view without rewrapping it. `Ctrl+B` pins or hides the list; `Ctrl+N` starts
  a side chat.
- `Ctrl+K` jumps to any chat, space or action. `Alt+1` to `Alt+7` open Chat,
  Feed, Goals, Ideas, Tasks, Mail and Files. Type `/` for commands, `F1` for
  every shortcut.
- `Ctrl+C` clears the message box, and quits when it is empty.
- `Ctrl+R` opens the quote picker, as does **Quote a message…** in the command
  palette. If you selected text within one message, `Ctrl+R` quotes that message
  directly. A preview sits above the message box (`Esc` cancels), and the sent
  reply shows the quoted message above its bubble.
- Drag over message text to copy it: the selection goes to the clipboard when
  you let go. `Cmd+C` and `Ctrl+Shift+C` copy it again where the terminal
  passes those keys on, and so does `Ctrl+Shift+Insert`. With nothing
  selected, these shortcuts open a message picker, as does `Ctrl+K` →
  **Copy a message…**. A local session writes the system clipboard directly.
  Over SSH, copying needs OSC 52 clipboard-write support in your outer
  terminal. In tmux, enable `set -g allow-passthrough on` in `~/.tmux.conf`.
- `Ctrl+T` (or clicking **Call Muse** in the status bar) starts and hangs up a
  voice call to Muse over ICE-TCP. Starting needs the chat view open with no
  overlay; hanging up works anywhere. The command palette has both too. Run
  `MUSE_CLI_VOICE_COSMOS=0 muse-cli tui` for a local WebRTC loopback to check the
  audio path. The WebRTC stack requires Python 3.11+. The one-line installers
  include it. On any other install, the first call installs it (the status bar
  shows **Installing voice…**) and then connects. To install it yourself, use
  `pip install 'muse-cli[voice]'`, `uv tool install --upgrade 'muse-cli[voice]'`,
  or `pipx install --force 'muse-cli[voice]'`.
  On macOS, calls use the default microphone and speaker directly, with echo
  cancellation built in, so laptop speakers work. Allow microphone access for
  your terminal. Windows takes the same path but is untested. On Linux with
  `arecord` and `aplay`, Cosmos opens temporary PulseAudio echo-cancel devices
  for each call and falls back to the regular devices; without those tools it
  needs PortAudio (`libportaudio2`). Setup errors go to `~/.config/muse-cli/tui.log`.
- Pending approvals open a picker and show an action summary above the message
  box. In the picker, use `PgUp`/`PgDn` to scroll the request details,
  `←`/`→` to choose an option, and `Enter` to send it. Use `Esc` to close
  and `F2` to reopen. If the request changes, review it and choose again.
  Expired requests clear even while offline, and options must fit on screen
  before you can send a decision.
- In `muse-cli acp`, pending approvals route through `session/request_permission`
  (simple 2-option requests or clients without `elicitation.form`) or
  `elicitation/create` (`oneOf`, preserving scopes and revisions), and fresh
  quick-reply choice widgets use `elicitation/create` when supported. Approvals
  naming a specific thread appear only when that chat is loaded. Cancelling
  or starting a new prompt invalidates outstanding forms for that chat. Waiting
  turns pause the no-reply timeout while an approval is pending and return
  JSON-RPC timeout error `-32003` instead of `end_turn` if no reply arrives.
- Press `Ctrl+G` (or click the 🎙 in the message box) to dictate, and press it
  or click again to stop. It also cancels while the mic is starting or while
  you wait for the final transcript, and the command palette offers both.
  Microphone audio is sent to Voyager for transcription. Partial text appears
  above the box, and the final text lands in the box for you to edit before
  sending.
- Dictation opens the microphone the way a call does: on macOS and Windows,
  the default input device through PortAudio, from the same `voice` extra
  (installed on first use when missing). Allow microphone access for your
  terminal in System Settings → Privacy & Security → Microphone; without it
  macOS records silence, and the app says so. Linux uses `arecord`
  (alsa-utils) when it is there, and PortAudio otherwise.

`muse-cli tui --demo` runs it on made-up data and never contacts muse.ai.
Set `MUSE_CLI_UI=plain` to make bare `muse-cli` open the plain chat instead.
Without Bun, or when stdin or stdout is not a terminal, `muse-cli` opens the
plain chat. Problems are logged to `~/.config/muse-cli/tui.log`.

### The plain chat

`muse-cli chat` prints plain text, one message per line, so it works well
with screen readers. It resumes the conversation you used last; type `/help`
inside it for `/chats`, `/open N`, `/main`, `/new`, `/history`, and `/login`.
Any command above can also be run with a leading slash (`/status`, `/goals`,
`/files`, etc.) with `<TAB>` auto-completion.

Every other command prints JSON. Your VM is auto-discovered from your session, and a
random device id is generated on first run.

Some features are rolled out per account. When yours does not have one, the
command exits with a gateway error that names it, for example
`email_not_enabled` for Muse Mail. `peers` reports when the Trusted Network is
turned off instead of failing. `export-data` streams the ZIP to disk (the
server picks the file name), so a large agent does not need the memory.

Pipe it into other tools:

```bash
muse-cli send "what's on my calendar today?" | jq -r .reply.text
```

## How it works

![how muse-cli connects](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/how-it-works.webp)

![muse-cli connection flow](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/flow.webp)

See [docs/PROTOCOL.md](https://github.com/nikships/muse-cli/blob/main/docs/PROTOCOL.md)
for the full protocol notes, including the method table and the server quirks
found during reverse engineering.

## Documentation

| Resource | Description |
|----------|-------------|
| [skills/muse-cli/SKILL.md](https://github.com/nikships/muse-cli/blob/main/skills/muse-cli/SKILL.md) | Agent skill: install check, auth setup, command reference |
| [docs/PROTOCOL.md](https://github.com/nikships/muse-cli/blob/main/docs/PROTOCOL.md) | Gateway protocol reference: auth chain, Noise transport, framing, method quirks |
| [routes.json](https://github.com/nikships/muse-cli/blob/main/src/muse_cli/routes.json) | All 457 gateway methods with paths and services |
| `muse-cli raw --help` | Escape hatch for calling any gateway method directly |

## Development

Droid Office uses `.droid-office.json` to install Python and TUI dependencies
with uv and Bun in each new worktree without copying local files.

```bash
git clone https://github.com/nikships/muse-cli.git
cd muse-cli
uv run muse-cli --help
uv run python -m unittest discover -s tests   # unit tests (no network)
cd src/muse_cli/tui && bun install && bun test && bunx tsc --noEmit   # app tests
MUSE_CLI_TUI_DIR=$PWD uv run muse-cli tui --demo   # run the app from the checkout
```

```
muse-cli/
assets/              README artwork (generated with Muse Image) and app screenshots
docs/PROTOCOL.md     protocol reference for re-derivation
docs/TUI.md          the full-screen app and its bridge protocol
scripts/             release version bump (used by CI), route table extractor
site/                landing page (Firebase Hosting)
skills/muse-cli/     agent skill
src/muse_cli/
  cli.py             argument parsing, commands and local chat attachments
  chat.py            plain interactive chat (`muse-cli chat`)
  tui.py             launches the full-screen app (finds Bun, caches the app)
  tui/               the full-screen app: TypeScript on OpenTUI and Bun
  bridge.py          JSON-lines bridge the app talks to muse.ai through
  acp.py             ACP v1 JSON-RPC 2.0 server over stdio (`muse-cli acp`)
  dictation.py       microphone capture and the Voyager ASR WebSocket
  demo.py            made-up data for `muse-cli tui --demo` and `muse-cli acp --demo`
  browsers.py        reads the muse.ai login from Firefox, or Chromium browsers on macOS
  gateway.py         gateway client (auth, Noise transport, subscriptions)
  voice_call.py      voice call signaling: media endpoint, ULLC JOIN, call lifecycle
  media.py           WebRTC audio for calls (optional `voice` extra)
  devices.py         sound card for calls: PortAudio, playout buffer, echo cancellation
  ice_tcp.py         ICE-TCP media transport for Cosmos calls
  audio.py           microphone capture for voice calls
  extras.py          installs the `voice` extra on the first call
  update.py          daily update notice and `muse-cli update`
  skill.py           installs and refreshes the bundled agent skill
  routes.json        457 gateway methods extracted from the web client
  desc0.bin          protobuf descriptors for the wire framing
  desc1.bin
tests/               unit tests (no network)
install.sh           one-line installer for macOS and Linux (uv, CLI, skill, Bun)
install.ps1          the same installer for Windows PowerShell
pyproject.toml
```

See [AGENTS.md](https://github.com/nikships/muse-cli/blob/main/AGENTS.md) for
release flow and contributor notes. Merging to `main` publishes a release,
unless the push only changes the READMEs, `assets/`, or the website.

## Setup notes

- Login is the [Log in once](#log-in-once) section above. Cookies live at
  `~/.config/muse-cli/cookies.txt` (mode 600). Access and gateway tokens are
  cached in `tokens.json` (mode 600) for 15 minutes and refetched when refused.
- On every system, `auth export` reads Firefox's `cookies.sqlite`, which holds
  plain values. On macOS it first decrypts the muse.ai cookies from Chromium
  browsers' cookie files, using the browser's Safe Storage key from your login
  keychain. Without either login it reads Google Chrome through
  [agent-browser](https://github.com/vercel-labs/agent-browser), which needs
  Chrome open with remote debugging on (`chrome://inspect/#remote-debugging`)
  and a logged-in muse.ai tab in front.
- Respect muse.ai's terms and rate limits. Internal APIs are unversioned and
  can change; if calls fail, re-derive from a fresh app bundle.

## Contributing

Issues and PRs welcome. If the protocol drifts, the most useful contribution
is a note of which method broke and the new server error text.

<a href="https://github.com/nikships/muse-cli/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=nikships/muse-cli" />
</a>

## License

MIT. See [LICENSE](https://github.com/nikships/muse-cli/blob/main/LICENSE).

---

<div align="center">

[![Star History Chart](https://api.star-history.com/svg?repos=nikships/muse-cli&type=Date)](https://star-history.com/#nikships/muse-cli&Date)

</div>
