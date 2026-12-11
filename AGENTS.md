# AGENTS.md

## Project overview

`muse-cli` is a Python command-line client for a personal muse.ai AI agent. It
chats with the agent, tails its events, downloads files it makes, and manages
side chats, feed, goals, ideas, and sessions. It speaks muse.ai's own gateway
protocol directly: HTTPS auth with browser cookies, then an encrypted
Noise-XX WebSocket to the user's personal VM, carrying protobuf envelopes.

- Published on PyPI as `muse-cli`. The command is `muse-cli` (never `muse`,
  which clashes with Muse Code).
- Python 3.10+. Runtime dependencies: `curl_cffi`, `noiseprotocol`,
  `protobuf`. Build backend: hatchling.
- The gateway API is unversioned and reverse engineered. Read
  `docs/PROTOCOL.md` before touching `gateway.py`, and do not guess at crypto
  or framing.

## Repository map

- `src/muse_cli/cli.py`: argparse setup (`main()`), every `cmd_*` command,
  config loading, `auth export` (direct Firefox read anywhere, Chromium on macOS,
  `agent-browser` elsewhere), and `auth login`'s command and cookie save
  (`_save_jar`, shared with export).
- `src/muse_cli/browsers.py`: direct read of the muse.ai login from Firefox (any OS) or
  Chromium browsers on macOS (`auth export`), no network.
- `src/muse_cli/login.py`: `auth login`, the guided muse.ai login in a fresh
  headless browser driven through agent-browser, for machines with no desktop
  browser.
- `src/muse_cli/gateway.py`: `Gateway` client (tokens, Noise transport,
  request/subscribe/download), `AuthError`, `GatewayError`, `load_cookies`.
- `src/muse_cli/chat.py`: the plain interactive REPL (`muse-cli chat`, and
  bare `muse-cli` when the full-screen app can't run).
- `src/muse_cli/tui.py`: launcher for the full-screen app (`muse-cli tui`,
  bare `muse-cli` on a terminal with Bun). Copies `src/muse_cli/tui` to
  `~/.cache/muse-cli/tui/<hash>`, runs `bun install`, then the app.
- `src/muse_cli/tui/`: the full-screen app, TypeScript on OpenTUI (React) and
  Bun. It is the one non-Python part, and talks to muse.ai only through
  `src/muse_cli/bridge.py`, a JSON-lines process over pipes. `demo.py` is the
  made-up backend for `--demo`. Read `docs/TUI.md` before changing the
  protocol.
- `src/muse_cli/bridge.py`: the TUI's backend process: one JSON-lines request
  per method (`METHODS`), emitting `chat`, `approvals`, `dictation` and
  `voice_call` events. It also polls approvals and owns the dictation and
  call sessions.
- `src/muse_cli/audio.py`: recorder command lines (`arecord`, or `ffmpeg`
  with ALSA/AVFoundation), starting and terminating one. Shared by dictation
  and the Linux call path, so keep one implementation.
- `src/muse_cli/dictation.py`: `Ctrl+G` dictation: Voyager token, the ASR
  WebSocket, 16 kHz mono PCM in 80 ms frames, and the final transcript. It
  opens the microphone like a call: `arecord` with the ALSA tools on Linux,
  otherwise PortAudio (`devices.Input`) resampled from 48 kHz.
- `src/muse_cli/media.py`: WebRTC audio for calls on aiortc
  (`Call`, `Session`, `Loopback`, `Echo`), ALSA and PortAudio device paths,
  and `attach()`, which produces this side's offer.
- `src/muse_cli/voice_call.py`: Cosmos call signaling: media endpoint, the
  ULLC JOIN payload (hand-written Thrift), `voice.end_call`, and the
  `VoiceCall` worker behind the TUI.
- `src/muse_cli/ice_tcp.py`: ICE-TCP candidates and RFC 4571 framing for the
  Cosmos media path, patched onto aiortc's transport.
- `src/muse_cli/extras.py`: installs the `voice` extra into the running
  environment (pip, or uv for a uv tool) the first time a call needs it. The
  installers already ask for `muse-cli[voice]` and fall back to the base
  package.
- `src/muse_cli/update.py`: daily PyPI update notice and `muse-cli update`,
  which also refreshes an installed skill.
- `src/muse_cli/skill.py`: copies the bundled `SKILL.md` to
  `~/.agents/skills/muse-cli` (`MUSE_CLI_SKILLS` overrides the root). The wheel
  carries `skills/muse-cli/SKILL.md` as `muse_cli/SKILL.md` via
  `force-include` in `pyproject.toml`, so keep that mapping.
- `src/muse_cli/routes.json`, `desc0.bin`, `desc1.bin`: the 457 gateway
  methods and the protobuf descriptors for the framing. Generated data, so do
  not hand-edit.
- `src/muse_cli/__init__.py`: holds `__version__`, the only place the version
  lives. `pyproject.toml` reads it.
- `tests/`: `unittest` tests, no network needed.
- `scripts/bump_version.py`: release version bump used by CI.
- `scripts/extract_routes.py`: regenerates `routes.json`, `desc0.bin` and
  `desc1.bin` from the live web bundle (needs a working login). Run it instead
  of editing those files.
- `skills/muse-cli/SKILL.md`: the agent skill that `install.sh` copies to
  `~/.agents/skills/muse-cli`.
- `install.sh` and `install.ps1`: one-line installers (curl | bash, and
  PowerShell irm | iex). Each installs uv, the CLI with `uv tool`, the skill,
  and Bun when missing. `install.sh` hands off to `install.ps1` in Git Bash.
  Keep `install.ps1` ASCII and free of `exit` (it runs inside the user's
  session under `iex`), and keep both minimum Bun versions equal to
  `MIN_BUN` in `tui.py` (`tests/test_installers.py` checks). The `installer`
  CI job runs both on Linux, macOS, and Windows.
- `site/`, `firebase.json`, `.firebaserc`: static landing page for Firebase
  Hosting project `muse-cli-web`. No workflow deploys it.

## Setup and run

- Run from a checkout: `uv run muse-cli --help`
- `uv run` writes a `uv.lock`. It is gitignored because the repo does not
  track one, so do not force-add it.
- Real commands need a logged-in cookie file at
  `~/.config/muse-cli/cookies.txt`. Without it they exit with an
  `auth error`. Use unit tests and `--help` for checks that must not touch the
  user's account.
- State lives in `~/.config/muse-cli/` (`config.json`, `cookies.txt`, `tokens.json`,
  `chat.json`, `chat_history`, `update.json`).
- Environment variables: `MUSE_VM_ID` (skip VM discovery), `MUSE_NODE_ID`
  (fixed device id), `MUSE_NO_UPDATE_CHECK=1` (silence the update notice),
  `MUSE_CLI_SKILLS` (skills root used by `update`, same as `install.sh`),
  `MUSE_CLI_UI=plain` (bare `muse-cli` opens the plain chat),
  `MUSE_CLI_TUI_DIR` (run the app from this directory instead of the cache),
  `MUSE_CLI_DEMO=1` (same as `tui --demo`). The installers also read
  `MUSE_CLI_NO_LAUNCH=1` (do not open the app) and `MUSE_CLI_NO_BUN=1`
  (skip Bun).

## Testing

- All tests: `uv run python -m unittest discover -s tests -v`
- One file: `uv run python -m unittest tests.test_media -v`
- One test:
  `uv run python -m unittest tests.test_chat.DeletedSideChatRecoveryTest.test_is_not_found -v`
- Tests use `unittest` and `unittest.mock` and never call muse.ai. Keep it
  that way: mock `Gateway` and the network.
- `tests/test_release.py` builds throwaway git repos, so it needs `git` on PATH.
- The app has its own tests (`bun:test`, against an in-memory fake bridge):
  `cd src/muse_cli/tui && bun install && bun test && bunx tsc --noEmit`.
  Try it by hand with `MUSE_CLI_TUI_DIR=$PWD/src/muse_cli/tui uv run muse-cli tui --demo`.
- No linter, formatter, or type checker is configured. Do not add one in an
  unrelated change.
- Add or update a test for each behavior change.
- After touching argument parsing or packaging, also run
  `uv run muse-cli --version`, `--help`, `chat --help`, and `tui --help`. CI
  smoke-tests the built wheel with the same commands.

## Code style

- Match the surrounding code: plain, standard-library-first Python, no type
  annotations, comments only where the reason is not obvious.
- Commands live in `cli.py` as `cmd_<name>(args)` and are registered in
  `main()`. They print JSON through `out()`. The interactive chat is the
  exception: it prints plain text, one message per line, for screen readers.
- Keep stdout for machine-readable output and stderr for notices and errors.
  Users pipe the output into `jq` and other agents.
- Exit codes come from `main()`: `2` for `AuthError` or bad arguments, `3` for
  `GatewayError`, `4` for `TimeoutError`, `130` for Ctrl-C, and `141` when the
  reader of a pipe closes early (both exit without a traceback). Raise those
  exceptions instead of calling `sys.exit` from deep helpers.
- Keep exactly one consumer of the WebSocket at a time. Concurrent
  `_read_frame` calls corrupt the Noise decrypt state.
- `send` polls `chat.history` for the reply instead of using the live stream.
  This is deliberate. See PROTOCOL.md before changing it.
- New data files must live inside `src/muse_cli` so hatchling packages them.

## Keep docs in sync

When a command, flag, or behavior changes, update all that apply in the same
change:

- `README.md` (Usage section and the Development tree)
- `skills/muse-cli/SKILL.md` (command list and gotchas)
- the `--help` text in `cli.py`
- `docs/PROTOCOL.md`, if you learn a new server quirk
- the route count (457) in the README, skill, and `site/index.html`, if
  `routes.json` changes

## Pull requests and releases

- Branch from `main` and open a PR against `main`. Never push to `main`
  directly unless the user asks. Never commit or push without the user's
  authorization.
- Before opening a PR, run the full unit tests and the `--help` checks above.
  PR CI (`publish.yml`) installs, runs the tests, builds, runs
  `twine check --strict`, and smoke-tests the wheel. It never publishes.
- Write PR descriptions to a temp file and pass it with `gh --body-file`.
- Every push to `main` automatically bumps the patch version, tags it,
  publishes to PyPI, and creates a GitHub release. So merging a PR is
  releasing it. Do not bump `__version__` or tag a routine release by hand.
- The exception is a push that only touches the READMEs, `assets/`, or the
  website (`site/`, `firebase.json`, `.firebaserc`): `paths-ignore` in
  `publish.yml` skips the workflow, so nothing is released. The PyPI page
  shows `README.md` as of the last release, so a README-only change reaches
  PyPI with the next code release. Keep that list in step with
  `tests/test_release.py`.
- For an explicit major or minor release, agree on the version with the user
  first. Never force-push to get around a failed release push; rerun the
  failed workflow instead.
- After a release, check `https://pypi.org/pypi/muse-cli/json` and install the
  exact version in an isolated `uv` environment to verify `muse-cli --version`.
- Do not rename `publish.yml` or the GitHub environment `pypi` without the
  user's say-so. PyPI's trusted publisher is tied to both names.

## Security

- Cookies (`hatch_sess` and friends) are the user's login. They persist in
  `~/.config/muse-cli/cookies.txt` with mode 600. Never print, log, or commit
  them. Access and gateway tokens are cached in `tokens.json` (mode 600, keyed
  by a hash of the cookies) for 15 minutes, and refetched when refused.
- `auth export` must never overwrite a working cookie file with one that lacks
  `hatch_sess`. On macOS it decrypts the muse.ai rows of the user's own
  browser cookie database (`browsers.py`); elsewhere it reads the user's own
  Chrome through `agent-browser --auto-connect`. Never fall back to a fresh
  browser, which has no login. Read only muse.ai rows, never log or print
  cookie values, and never keep a copy of a browser's cookie database around.
- `auth login` is a separate, explicit command for a fresh login, not a
  fallback of export. It runs agent-browser in its own session with an empty
  `--config`, no `AGENT_BROWSER_*` env and `--restore-save never`, so no real
  profile is used and no copy of the login is saved outside `cookies.txt`.
  Typed values go through `agent-browser batch` on stdin, never argv, and its
  errors are not echoed because they repeat the batch. agent-browser runs in
  its own process session (so the terminal's Ctrl-C reaches muse-cli, which
  closes the browser, not the daemon) with a 60 s limit per call. It saves
  through `_save_jar`, like export.
- `.gitignore` covers `cookies.txt`, `agent-cookies.json`, `config.json`, `tokens.json`, and
  `*.har`. HAR captures hold live credentials, so never commit one.
- Commands that write (`send`, `feed-react`, `idea-exec`, session ops, `raw`
  POSTs) act as the user inside their agent. Do not run them against a real
  account to try things out unless the user asked, and never loop them.

## Troubleshooting

- `auth error: no cookies at ...`: run `muse-cli auth export` and follow the
  steps it prints (on macOS, log in in a supported browser; elsewhere, enable
  Chrome remote debugging with a logged-in muse.ai tab in front). With no
  desktop browser, `muse-cli auth login` logs in from the terminal. The README
  also covers copying cookies by hand.
- `/api/session` returns `status: unavailable` while the VM restarts. Retry, or
  run `MUSE_VM_ID=<id> muse-cli wake`.
- Many calls failing at once usually means the protocol drifted. Re-derive from
  a fresh web bundle and record new quirks in `docs/PROTOCOL.md`.
- A stderr line `A new release of muse-cli is available` is an upgrade notice,
  not a failure.
