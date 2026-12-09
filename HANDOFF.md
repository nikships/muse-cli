# Handoff: muse-cli parallax website (work in progress)

This branch is a raw dump of the whole Replit workspace at the moment work stopped. It is not organized. This file explains what everything is, what is finished and verified, and exactly what is left to do.

The full task brief is in `.local/tasks/task-2.md`. Read it first. The build method is the workspace skill in `.local/custom_skills/nano-banana-parallax/` (`SKILL.md`, `references/prompt-recipes.md`, `scripts/layer_pipeline.mjs`, `scripts/qa_capture.mjs`). Follow that skill in full.

## 0. How this branch was made (read before using it)

- The branch commits sit on top of the workspace's local `main` (`08aae31 Add Replit configuration file`, on top of `65a8e24 Release v0.3.25`). The GitHub `main` has moved on since then (`66f275b`). When you build the real site, rebase or cherry-pick the site changes onto current `main`. Do not merge this dump branch as is.
- Gitignored paths were force-added: `work/`, `node_modules/`, `.cache/`, `.pythonlibs/`, `.local/`, `.agents/`, `uv.lock`.
- **Files over GitHub's 100 MB limit were split into 95 MB parts** named `<file>.part00`, `<file>.part01`, and so on. Reassemble them with:

  ```bash
  for f in work/bun/bin/bun work/fonts/Cascadia.zip work/fonts/iosevka.zip \
           .cache/ms-playwright/chromium-1255/chrome-linux64/chrome \
           .cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell; do
    [ -e "$f.part00" ] && cat "$f".part* > "$f" && chmod +x "$f" && rm "$f".part*
  done
  ```

  (`chmod +x` is harmless on the zips.)
- **Left out on purpose, for safety only:**
  - `.cache/replit/`. It holds Replit environment dumps that contain secrets.
  - `.local/state/`. It holds Replit sandbox runtime memory snapshots.
  - `.local/skills/`, `.local/secondary_skills/`, `.local/integration_skills/`. These are Replit platform skill files, not project work.

  A secret scan of everything else found no keys or tokens.
- `GEMINI_API_KEY` is never stored in any file. Provide it as an environment variable when you run generation scripts.

## 1. Ground rules (from the brief; do not break)

- No model-drawn UI or terminal text. Every product UI on the site is either a genuine TUI capture (the asciicast below) or Anthropic's official Claude Code footage with its window pixels left unchanged.
- Jolly stays on-model. Every generation that contains Jolly passes the reference plus approved poses as `--ref`. Reject drift in colour, proportions or face.
- Keep raw generations, intermediate videos and QA captures in `work/` (gitignored). Only the final static bundle goes in `site/`.
- Skill copy and UI rules:
  - no eyebrows or kickers, and no numbering
  - no scroll cues
  - no em or en dashes
  - no pure `#000`/`#fff`
  - no div-drawn product mockups
  - no "quiet"/"quietly"/"unhurried"/"whisper"/"honest"-style filler
- Keep the route count **457** (AGENTS.md expects it).
- Out of scope:
  - CLI, TUI, skill, README and docs changes
  - Firebase deploy
  - a live Claude Code session
  - translations and analytics
- `firebase.json` must keep serving `site/` unchanged.

## 2. Environment setup (what was needed in Replit)

- Node 22. Skill deps: `cd .local/custom_skills/nano-banana-parallax/scripts && npm install && npx playwright install chromium`. This branch already includes `node_modules` and the Chromium build under `.cache/ms-playwright`. Reassemble the split Chromium binaries first, and set `PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright` if needed.
- Chromium needs system libraries: glib, nss, nspr, dbus, atk, at-spi2-*, cups, libdrm, expat, libxkbcommon, xorg.*, mesa, pango, cairo, alsa-lib, udev and **libgbm**. Without libgbm, Chromium fails to launch with no error. On Replit these are in `.replit` `[nix] packages`.
- Bun 1.4.5 is at `work/bun/bin/bun`; reassemble it first. The TUI needs Bun 1.3.14 or newer, and the Nix Bun is too old. The TUI deps are already installed in `src/muse_cli/tui/node_modules`.
- Python tools were run with `uv run --with pillow --with numpy python ...`. ffmpeg and ImageMagick 7 (`magick`) are used throughout. For `magick montage`, pass `-label ''`.
- Gemini:
  - Images: `layer_pipeline.mjs generate` (model `gemini-nano-banana-3`). Run at most 2 4K generations at a time; each takes about 40 to 60 s.
  - Video edit: `gemini-omni-1.2-flash` through the Interactions API. You **must** construct the client with `new GoogleGenAI({ apiKey, apiVersion: "v1beta" })`, or the call fails with "model not found".
- Agent memory notes are in `.agents/memory/` (toolchain quirks).

## 3. Map of the workspace

| Path | What it is |
| --- | --- |
| `.local/tasks/task-2.md` | Full task brief and acceptance criteria |
| `.local/custom_skills/nano-banana-parallax/` | The skill to follow, plus its scripts and `node_modules` |
| `work/plan.md` | **Shot, Sightline & Continuity Plan + Style Anchor** (written, follow or refine it) |
| `work/jolly.txt` | Canonical Jolly character text; paste it into every Jolly prompt |
| `work/ref/jolly_ref.jpg` | The user's Jolly reference image (source of truth) |
| `work/pose/approved/` | **Approved Jolly refs**: `ref.jpg` (the user reference), `front.jpg`, `threeq.jpg`, `seated.jpg`, `typing.jpg`. Pass these as `--ref` |
| `work/pose/*_a.png`, `*_b.png`, `pair1.jpg`, `trio1.jpg` | Raw pose generations and review sheets; the approved ones were copied into `approved/` |
| `work/gen/` | **4K layer generations for the 6 scenes** (see section 5). `*_raw.png` are untouched model outputs, `*.log` are generation logs, and `*_prev.jpg`/`*_comp.jpg`/`s12c.jpg`/`s34c.jpg`/`s56c.jpg` are review composites |
| `work/cc/` | Claude Code + Jolly clip work (see section 4) |
| `work/tui/` | Genuine TUI recording harness and outputs (see section 6) |
| `work/fonts/` | Font sources (`ios/`, `casc/`, TTFs, zips), coverage checker `cov.py`, and **final subset fonts in `work/fonts/out/`** |
| `work/bun/` | Bun 1.4.5 binary (split, reassemble) |
| `work/qa/` | Empty; intended for QA captures |
| `site/` | The OLD landing page (`index.html`, `hero.webp`, `muse-cli.mp4`, `muse-cli-poster.jpg`, `demo-agent.png`) plus the new `site/assets/js/castplayer.js`. The old files must be replaced or removed |
| `.gitignore` | Adds `/work/` (keep this change) |
| `.replit` | Adds Nix libs for Chromium, Node 22 and a temporary port 8790 entry (drop the port entry) |

## 4. Claude Code + Jolly clip: DONE, needs a poster and placement

- Source: `work/cc/demo.gif`, Anthropic's official demo (https://github.com/anthropics/claude-code/raw/main/demo.gif, v2.0.0, 1552x992, 10 fps, 42.4 s).
- `work/cc/src_720.mp4` (1280x720, 24 fps, 10.0 s):
  - gif 0 to 10 s, scaled to 931x595
  - placed at (349,62) on a blurred wallpaper-extension canvas (`bg_canvas.png`)
- Omni edit script: `work/cc/omni.mjs`.
  - First turn: `--video src_720.mp4 --refs <jolly refs> --prompt ...`
  - Follow-up turns: `--prev <interaction id> --prompt "... Keep everything else the same."`
  - Request: `response_format {type:"video", resolution:"720p", aspect_ratio:"16:9", delivery:"uri", duration}` with `store:true`.
- Turns:
  - `t1.mp4` added an on-model cream Jolly standing left of the window. Interaction id `v1_ChZ2TDRZYV9md0FzNlYwUEVQME1mUkFREhZ2TDRZYV9md0FzNlYwUEVQME1mUkFR`.
  - `t2.mp4` ("Blend the blurry wallpaper bands into one smooth, seamless wallpaper gradient. Keep everything else the same.") gave a smooth orange-to-violet wallpaper with the same on-model Jolly. Interaction id `v1_ChZ2TDRZYV9md0FzNlYwUEVQME1mUkFREhdONzhZYTdEcUdQbVQwUEVQbzZxcm1RZw`. **t2 is the one used.**
  - Contact sheets: `cs_t1.jpg`, `cs_t2.jpg`.
- Omni did alter window pixels slightly (`windiff.py`: about 0.4% of window pixels off by more than 40 levels). So `composite.py` builds the final clip like this:
  - t2 is upscaled to 1920x1080 for the background and Jolly.
  - Inside the Claude Code window (gif rect x44..1504, y50..951, radius about 11, anti-aliased mask in `window_mask.npy`), every pixel is pasted back from the original gif frame for the same timestamp.
  - The loop is seamless: a 12-frame smoothstep crossfade on the background only. The window hard-cuts to its first frame, just like the original gif.
- **Final outputs:**
  - `work/cc/claude-code-jolly.mp4`: H.264, CRF 20, faststart, muted, 846 KB.
  - `work/cc/claude-code-jolly.webm`: VP9, CRF 34, muted, 282 KB.
  - Both are 1920x1080, 24 fps, 228 frames (9.5 s).
- Verified with `verify_window.py`: the window region matches the original gif frames (mean abs diff about 1.4 to 1.5, which is codec noise only). Sample frames: `final_f9.png` and `final_crop.png`.
- **TODO:**
  - Extract a poster, for example `ffmpeg -ss 9 -i claude-code-jolly.mp4 -frames:v 1 -q:v 3 poster.jpg`, then convert to WebP.
  - Copy the video and poster into `site/assets/media/`.
  - Add a small caption crediting the footage, for example "Claude Code footage: Anthropic's official demo".

## 5. 4K scene layers: plates generated, layers raw, NOT yet cleaned/exported

The Style Anchor and per-scene geometry are in `work/plan.md`. The camera tracks right along a late-night desk (S1 to S4), tilts down under the desk (S5), and then reaches the window at dawn (S6).

| Scene | z-scene (opaque) | z-mid (RGBA) | z-near (RGBA) | Review notes / fixes needed |
| --- | --- | --- | --- | --- |
| S1 Cover | `s1_scene_raw_b.png` **(use this; `s1_scene_raw.png` is rejected, it has a cloth on the desk)**. Dark wall, lamp bokeh left, monitor glow right, desk lower third | `s1_mid_raw.png`: on-model Jolly standing, centred, head top about 20% and feet about 93% | `s1_near_raw.png`: blank keycaps lower-right | See S1 fixes below |
| S2 Meet your Muse | `s2_scene_raw.png`: walnut desk from slightly above under a warm lamp, felt books, succulent and blocks at right; left side calm for copy | `s2_mid_raw.png`: on-model Jolly typing on a tiny blank-keycap keyboard, right-centre | `s2_near_raw.png`: felt and brass lamp shade, top-right | See S2 fixes below |
| S3 Agent skill | `s3_scene_raw.png`: bare desk, dark wall, cool glow right | `s3_mid_raw.png`: speckled cream mug, bottom-right, overlaps the media panel's bottom-right corner | `s3_near_raw.png`: felt leaves, top-right, overlap the panel's top-right corner | Good. Blur the leaves slightly |
| S4 TUI | `s4_scene_raw.png`: bare desk, cool glow left, warm glow far right | `s4_mid_raw.png`: on-model Jolly lying on its tummy, bottom-right, head toward the left | `s4_near_raw.png`: three pencils, bottom-left, overlap the TUI panel's bottom-left corner | See S4 fixes below |
| S5 JSON & privacy | `s5_scene_raw.png`: under the desk, felt floor, glowing cable bokeh upper-right, calm dark left | `s5_mid_raw.png`: on-model Jolly hugging a sealed envelope, walking on a glowing braided cable | `s5_near_raw.png`: glowing cable loop, top-right | See S5 fixes below |
| S6 Finale | `s6_scene_raw.png`: dawn sky through a window over the desk, rooftops low, desk bottom fifth. A light plate, so use dark ink | `s6_mid_raw.png`: on-model Jolly waving from a closed logo-free laptop, bottom-right | `s6_near_raw.png`: sheer linen curtain, left border | Good |

Fixes for S1:
- Blur the keycaps; they render sharp, so apply a real defocus to the RGBA layer.
- In CSS, tuck the keycaps outward (+tx, +ty).
- Shift Jolly down about 7% so its hood overlaps only the bottom of the giant title. The title band is about y 12% to 34%, and the readable letters must stay clear.
- Add a soft contact shadow under the feet.
- Lightly grade Jolly toward warm on the left and cool on the right, about 10 to 15% darker, so it sits in the dim scene.

Fixes for S2:
- Push the lamp shade up and right so it does not cover Jolly's hood.
- Add contact shadows under Jolly and the keyboard.
- Apply a warm grade.

Fixes for S4:
- Jolly faces the camera more than the panel. Acceptable, but if you want it to face left (toward the TUI), reroll once with the same refs.
- Blur the pencils.
- Add a contact shadow.

Fixes for S5:
- The cable loop renders sharp and large, so blur it and tuck it outward.
- Check that the mid cable's bottom edge bleeds off the frame cleanly.

Remaining layer steps:
1. For each plate: `layer_pipeline.mjs export-base --src work/gen/sN_scene_raw.png --out site/assets/layers/sN-scene-3840.webp`.
2. For each RGBA layer:
   - `clean-rgba --src ... --bleed R,G,B --out site/assets/layers/sN-{mid,near}-3840.webp`, then `inspect-alpha`.
   - Apply the blur, shadow and grade fixes above in the work folder before export.
3. Make 1920-wide variants of every layer (for example `magick in.webp -resize 1920x -quality 82 out-1920.webp`, keeping alpha). Serve them with `srcset` or `<picture>`.
4. **Transition wipe layers are NOT generated yet** (plan in `work/plan.md`). Each needs `--background transparent` and an opaque spine:
   - T1 to T3: a full-height vertical solid spine moving right to left across the frame, such as a brass desk-lamp stem or a dark monitor-arm pole. One cutout can be reused, mirrored or recoloured, and the incoming scene is `clip-path`-masked behind its spine.
   - T4: a full-width horizontal desk front-edge slab, moving bottom to top, for the tilt down under the desk.
   - T5: a pair of linen curtains that close across the frame, swap scenes behind the seam, then part off the flanks. Use `clean-rgba --split-left/--split-right`.
5. Reroll anything where Jolly drifts off-model, the model drew text or UI, or a copy pocket is blocked.

## 6. Genuine TUI recording: DONE and verified

- Harness:
  - `work/tui/rec_server.ts` spawns `muse-cli tui --demo` in a Bun PTY (`Bun.spawn(cmd, { terminal: { cols, rows, data } })`) and bridges it over a WebSocket to xterm.js 5.5 + the unicode11 addon in Playwright Chromium (`term.html`).
  - It runs at 144x36 with TZ America/New_York.
  - `tour.mjs` drives a scripted tour of about 38 s. Wait about 5 s before typing; earlier keys are dropped.
- Tour content:
  1. Splash with the gradient MUSE logo.
  2. Type "Any ideas for dinner tonight?" and watch the reply stream in.
  3. Ctrl+K palette, "goa", jump to Goals.
  4. Feed (moved down), Ideas, Tasks, then Mail with an open thread.
  5. Back to Chat.
- Live reference screenshots are in `work/tui/ref/*.png`, with timestamps in `work/tui/ref/marks.json`.
- **Final cast: `work/tui/tui-demo.cast`** (asciicast v2, timestamps shifted, 329 KB, about 27 KB gzipped). `tour.cast` is the raw recording.
- `verify.mjs` plus `play.html` replay the cast through `site/assets/js/castplayer.js` and compare against the live screenshots. The pixel diff is 0 to 0.02%; only the cursor differs. Replay captures are in `work/tui/play/`.
- `site/assets/js/castplayer.js` is written. It provides a `CastPlayer` class with `load`, `fit` (refits the font size to the host box), `seek`, `play`/`pause`, and a loop with a hold. It uses globals `window.Terminal` and `window.Unicode11Addon`.
- **TODO for the site:**
  - Copy `work/tui/node_modules/@xterm/xterm/lib/xterm.js`, `@xterm/xterm/css/xterm.css` and `@xterm/addon-unicode11/lib/addon-unicode11.js` into `site/assets/vendor/`. They are MIT; include the license.
  - Copy `tui-demo.cast` into `site/assets/media/`.
  - Poster: use the replay capture at reply_done (`work/tui/play/reply_done.png`, about 17.8 s). Show it before load and in reduced motion. Start playback from that point.
  - Panel CSS:
    - `.cast-term { pointer-events: none }` so the TUI's mouse mode cannot swallow page scroll
    - hide the `.xterm-viewport` scrollbar
    - position via the `--cast-x`/`--cast-y` custom properties the player sets
  - Add a visible play/pause button for both media panels.
  - Reduced motion: show posters only, with no autoplay.
- Fonts:
  - Iosevka Term covers all TUI glyphs except ⚠ and ⎘.
  - JetBrains Mono, Fira Code, Cascadia and Source Code Pro miss 10 to 26 glyphs (checked with `work/fonts/cov.py`).

## 7. Fonts: subset, ready to copy

- `work/fonts/out/iosevka-term-regular.woff2` and `iosevka-term-bold.woff2`: the monospace for code, commands and the TUI player.
- `work/fonts/out/bricolage-grotesque.woff2`: the display and body sans, a variable font (opsz, wdth, wght).
- Both families are OFL. Copy them into `site/assets/fonts/` with an `OFL.txt` license file, and self-host them with `@font-face` and `font-display: swap`.

## 8. Site build: NOT started (only castplayer.js exists)

Replace `site/` with a static bundle: `index.html`, `styles.css`, `app.js`, and `assets/` (layers, media, fonts, vendor, js).

Required parts, per the skill and the brief:
- **Fixed stage:**
  - a `position: fixed; inset: 0` stage over a tall scroll spacer
  - one shared 16:9 cover-sized container with 6 to 10% overscan holding every layer
  - layers stacked z-scene < DOM pocket (cover title or media panel) < z-mid < z-near
  - distinct scroll speeds per plane, plus subtle opposing fine-pointer parallax (off on `pointer: coarse` and reduced motion)
- **Cover (p = 0):**
  - no top chrome
  - a monumental "muse-cli" title (Bricolage, about `clamp(3.5rem, min(11vw, 18dvh), 11rem)` or larger) sandwiched between z-scene and z-mid, with Jolly overlapping the bottom of the letters
  - a short tagline, a copyable install command and a GitHub button in the lower-left
- **Header:** once scrolling starts, show only a wordmark top-left (it scrolls to the top) and **Install** and **GitHub** buttons top-right. Hide it with `inert` or `visibility: hidden` at p = 0.
- **Install dialog:** the Install button opens a native `<dialog>` with the alternative methods `uv tool install muse-cli`, `pipx install muse-cli` and `pip install muse-cli`, each copyable.
- **Copy to clipboard:** `navigator.clipboard.writeText` with a textarea fallback, and visible feedback ("Copied") in an `aria-live` region. The installer text is:
  `curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | bash`
- **GitHub links:** https://github.com/nikships/muse-cli (`rel="noopener"`).
- **Media panels:**
  - S3: the Claude Code clip (`<video muted loop playsinline autoplay poster>`, WebM then MP4), with the credit caption.
  - S4: the TUI `CastPlayer`.
  - Both live inside the 16:9 layer geometry so z-mid and z-near props overlap their edges. On portrait mobile, move them to a viewport-relative slot above the copy.
  - Play or pause the media only while its scene is active.
- **Transitions:** strictly one-way. Keep both plates at opacity 1 and clip the incoming scene inside the wipe spine. Activate it only inside its wipe window, with no pre-activation. Cull layers once fully occluded, keeping at most 6 active 4K textures. Omit `decoding="async"` on layer `<img>` and warm-decode offscreen layers after boot.
- **QA hooks in app.js:**
  - `?p=<0..1>` jumps to that scroll position.
  - `?screenshot=1`: no smoothing; hide `#stage-loader` immediately once the visible images and `document.fonts.ready` resolve; wait 2 rAF ticks; set `document.body.id = "screenshot-ready"`.
  - `?reducedMotion=1`.
- **Accessibility:** every control is keyboard reachable, with focus-visible styles. The cast terminal's textarea is `tabIndex=-1`; `castplayer.js` already does this.
- **Meta tags:** a new title and description, OG/Twitter tags (`summary_large_image`), a 1200x630 social image (crop a composite of S1), and a favicon (SVG or PNG from a Jolly face crop).
- Remove the old files: `site/hero.webp` (an off-model lavender Jolly, never reuse it), `site/muse-cli.mp4`, `site/muse-cli-poster.jpg` and `site/demo-agent.png`.
- **Meta gradient:** use it only as light (glows and bokeh), never as flat fills. Colours: #0064E0, #0082FB, #5B5BFF, #A033FF, #D63CC8, #FF5C87 (from `src/muse_cli/tui/src/theme.ts`).

## 9. Copy: NOT written

Use only facts from `.local/tasks/task-2.md` ("Facts to build on"), `README.md` and `skills/muse-cli/SKILL.md`. Each beat gets a 4 to 8 word headline plus 1 or 2 warm, direct sentences. The scene beats are listed in `work/plan.md` and in the brief.

Facts each scene needs:
- **S2:** Muse is Meta's personal AI agent. It launched September 8, 2026, runs on its own Muse Secure VM and uses the Muse Spark model. muse-cli is an unofficial open-source (MIT) way to reach it from any shell.
- **S3:** the installer copies the skill to `~/.agents/skills/muse-cli`. Agents run `muse-cli status`, `muse-cli goals` and `muse-cli send "…" --wait 120`, then read the JSON.
- **S4:**
  - views: Chat, Feed, Goals, Ideas, Tasks, Mail, Files
  - keys: Ctrl+K jumps anywhere, `/` opens commands, Ctrl+N starts a side chat, F2 opens approvals
  - replies stream in as Markdown
  - `muse-cli tui --demo` needs no account
  - requires Bun 1.3.14 or newer
- **S5:**
  - every non-interactive command prints JSON (pipe it into `jq`)
  - `raw` reaches all 457 gateway methods
  - the login stays local: `auth export` reads the browser login, and cookies are saved with mode 600
  - the connection is HTTPS auth, then an encrypted Noise-XX WebSocket to your own VM
- **Footer:** MIT, by nikships. Unofficial, not affiliated with Meta or Anthropic.

## 10. QA and delivery: NOT done

1. Serve and capture:
   - Start the server: `python3 -m http.server 8124 --directory site`.
   - Then run `node .local/custom_skills/nano-banana-parallax/scripts/qa_capture.mjs --url http://localhost:8124 --out-dir work/qa --chapters "<rest stops>" --transitions "<s:e,...>" --cover-allow-busy-bg`.
2. Fix every contrast failure at 1440x900 and 1366x768.
3. Review by eye:
   - 390x844, `?reducedMotion=1` and every transition seam (start-0.001, start, 25%, 50%, 95%)
   - each composite against its raw plate
4. Check that the cover loads fast and the total page weight is sensible.
5. Replit preview: a workflow that serves `site/` on port 5000 (webview), for example `python3 -m http.server 5000 --directory site --bind 0.0.0.0`. Remove the temporary `[[ports]] 8790` entry from `.replit`.
6. Confirm that `site/` contains no keys, work files or QA captures, and that `firebase.json` is unchanged.
