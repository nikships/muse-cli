# Task #2: Rebuild muse-cli parallax website

# Rebuild muse-cli Parallax Website

## What & Why
Replace the plain landing page in `site/` with a cinematic, scroll-driven 4K parallax site. Build it with the workspace skill at `.local/custom_skills/nano-banana-parallax/SKILL.md` and follow that skill in full: scene planning, 3 depth planes, transitions, QA, and its things-to-avoid list. Muse's mascot, Jolly, is the star of the site. The site sells the two surfaces of muse-cli: the bundled agent skill, which lets a coding agent like Claude Code drive your Muse, and the full-screen terminal app (TUI). The two calls to action are the one-line installer and the GitHub repo. The user wants this far more polished than a normal landing page. Nothing shown on the site may be a guess, including the Claude Code UI, the TUI, and Jolly.

## Facts to build on (verified; do not invent beyond these)
- **Muse:** Meta's personal AI agent, launched September 8, 2026. It runs on its own Muse Secure VM and is powered by Meta's Muse Spark model. It works on goals in the background, suggests ideas, and keeps a feed, side chats, tasks and Mail. It asks for approval before sensitive actions like sending email or buying something.
- **Jolly ("Jollybot"):** the Muse mascot, designed by Alex Cornell. It is a cream, fuzzy plush figure:
  - a fur hood frames a smooth peach face
  - two small black bead eyes, a tiny curved smile and soft rosy cheeks
  - a rounded pear-shaped body, short stubby arms at its sides and two stubby feet
  - no ears, no visible teeth, no clothing unless a scene calls for a prop
  - In the Muse app, a Jolly animation tapping at a keyboard shows that Muse is working.
  - The user's reference image is the source of truth: https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcTMlZ1eHtum31A4su9WTHgqU5O3jjW6U76ia1BgkAbVfw&s=10
  - The lavender Jolly with headphones in the current `site/hero.webp` is off-model. Do not reuse it.
- **muse-cli:** an unofficial, open-source (MIT) Python client.
  - It uses the user's existing browser login. `auth export` reads Firefox on any system, and Chrome, Brave, Arc, Edge or Chromium on macOS. Cookies are saved with mode 600 and tokens are reused for up to 15 minutes.
  - It connects over HTTPS auth, then an encrypted Noise-XX WebSocket to the user's personal VM.
  - Every command except the interactive ones prints JSON. `raw` reaches all 457 gateway methods.
  - The command is `muse-cli`.
- **Agent skill:** the installer copies the skill to `~/.agents/skills/muse-cli`. Coding agents then run commands like `muse-cli status`, `muse-cli goals` and `muse-cli send "…" --wait 120`, and read the JSON replies.
- **TUI:** built on OpenTUI and Bun 1.3.14 or newer.
  - Views: Chat, Feed, Goals, Ideas, Tasks, Mail and Files.
  - Keys: Ctrl+K jumps anywhere, `/` opens commands, Ctrl+N starts a side chat, F2 opens the approvals picker.
  - Replies stream in as Markdown.
  - `muse-cli tui --demo` runs on made-up data with no account.
- **Installer CTA:** `curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | bash`. Repo: https://github.com/nikships/muse-cli. Alternatives: `uv tool install muse-cli`, `pipx install muse-cli`, `pip install muse-cli`.

## Ground rules
- **No model-drawn UI.** Image and video models must never draw terminal text or app UI. Every product UI on the site is one of two things:
  - a genuine capture of the current TUI
  - Anthropic's official Claude Code footage, with the Claude Code window pixels left unchanged
- **Jolly stays on-model.** Every generated image or video that includes Jolly passes the user's reference, plus approved pose sheets, as reference inputs. Reject any output that drifts in colour, proportions or face.
- **Keys stay out of files.** Read `GEMINI_API_KEY` only from the workspace secrets. Never write it to a file, a commit or `site/`.
- **Work files stay out of the site.** Keep raw generations, intermediate videos and QA captures in a gitignored work folder outside `site/`. Only the final static bundle lives in `site/`.
- **Follow the skill's copy and UI rules.** That means:
  - no eyebrows or kickers, and no numbering
  - no scroll cues
  - no em or en dashes
  - no pure `#000`/`#fff`
  - no fake div-drawn product mockups
  - no "quiet"-style filler words

## Story and look (starting storyboard; refine after seeing the plates)
**Style anchor direction:** a cinematic macro photograph of a plush-toy-scale world on a late-night desk, built from the following:
- Textures: cream mohair and felt.
- Lighting: a warm tungsten desk-lamp key light against a cool monitor glow, shallow depth of field and gentle film grain.
- Glow colours: the TUI's Meta gradient (blue, violet, pink in `theme.ts`) may appear as light. Do not use it as flat graphics.

**Type:** a warm but confident display sans paired with a monospace that covers box-drawing and geometric symbols. Self-host both as OFL fonts.

The site has 6 scenes. Each has 3 planes, and the camera moves one way through each scene.

1. **Cover:**
   - Planes: a dim desk with monitor and lamp bokeh, a giant "muse-cli" title, Jolly standing on the desk with its body overlapping the bottom of the letters, and out-of-focus keycaps bleeding off a lower corner.
   - Copy: a short tagline, the copyable install command and a GitHub button.
2. **Meet your Muse:**
   - Visual: Jolly tapping a tiny keyboard under a warm lamp. This is the real "Muse is working" motif from the app.
   - Copy: what Muse is, and that muse-cli is an unofficial open-source way to reach it from any shell.
3. **The agent skill:**
   - Visual: the edited Claude Code + Jolly clip plays in a framed media panel in the scene's calm side, with desk props overlapping its edges for depth.
   - Copy: real commands from the skill and a small credit line for the Claude Code footage.
4. **The TUI:**
   - Visual: the genuine TUI recording plays in a terminal panel, and Jolly lounges nearby facing it.
   - Copy: the views, the keyboard shortcuts and `muse-cli tui --demo`.
5. **JSON and privacy:**
   - Visual: Jolly carrying a small sealed envelope along a glowing cable.
   - Copy: piping into `jq`, the 457 methods, and that the login stays local and the connection is encrypted to your own VM.
6. **Finale:**
   - Visual: early dawn at the window, Jolly waving from a closed laptop.
   - CTAs: a large copyable one-line installer, a GitHub button and the alternative install methods.
   - Footer: MIT, by nikships, and a note that the project is unofficial and not affiliated with Meta or Anthropic.

## Done looks like
- The first viewport is a full-bleed 4K cover. A monumental "muse-cli" title is partly tucked behind an on-model Jolly, and there is no top chrome. Scrolling reveals only a wordmark top-left and Install and GitHub buttons top-right.
- Six scenes, each with real 3-plane depth and subtle pointer parallax, connect through clean one-way transitions with no flashes or ghosting.
- The agent-skill scene plays a looping clip of Anthropic's official Claude Code demo with Jolly added beside the window. The Claude Code window matches the source frame for frame, and a caption credits the footage.
- The TUI scene plays a genuine recording of today's `muse-cli tui --demo`, crisp at any size, with a poster frame.
- The install command copies to the clipboard with clear feedback, the GitHub links open the repo, and the Install button opens a native dialog with the alternative install methods.
- Pixel-contrast QA passes at 1440x900 and 1366x768. The site also reads well at 390x844 and with reduced motion, and all controls work by keyboard.
- A Replit preview workflow serves the site. `site/` stays a self-contained static bundle that Firebase can deploy as-is, with new OG/Twitter tags, a social image and a favicon.

## Out of scope
- Changes to the CLI, TUI, agent skill, README files or protocol docs.
- Deploying to Firebase or adding a deploy workflow.
- Recording a live Claude Code session, or showing a Claude Code session that runs muse-cli.
- Translations of the site and analytics.

## Steps
1. **Secrets and toolchain:** Get `GEMINI_API_KEY` through the workspace secrets flow; the user shared it in chat, so they will paste it into the form. Install the skill's asset pipeline and Playwright Chromium on Node 22 or newer, and create a gitignored work folder outside `site/`.
2. **Lock Jolly's look:** Download the user's reference image and write a precise character description. Generate a small approved pose sheet with Nano Banana using the reference: front, three-quarter, seated, and typing at a tiny keyboard. Reroll anything off-model.
3. **Capture the real TUI:**
   - Upgrade Bun to 1.3.14 or newer and run the checkout's `muse-cli tui --demo` inside a real terminal emulator at a fixed size.
   - Record a scripted 30 to 45 second tour as a text recording for crisp in-page playback: a streaming reply in Chat, a few views, and the Ctrl+K palette.
   - Check the recording against a screenshot of the same app in that terminal.
4. **Make the Claude Code + Jolly clip:**
   - Source: Anthropic's official Claude Code demo, https://github.com/anthropics/claude-code/raw/main/demo.gif (v2.0.0, 42 s).
   - Prepare the source: trim the strongest segment of 10 seconds or less, and set it on a 16:9 720p canvas that leaves open wallpaper beside the window without touching the window pixels.
   - Edit with `gemini-omni-1.2-flash` through the Interactions API: upload the clip via the Files API and pass the Jolly references.
   - Refine turn by turn with `previous_interaction_id`. Use short prompts that end with "Keep everything else the same", and review frame contact sheets after each turn.
   - Reference: https://ai.google.dev/gemini-api/docs/omni
5. **Protect the Claude Code pixels and encode:**
   - Compare the window region of the final clip against the source frames. If anything changed, composite the original window pixels back so only Jolly and the background are generated.
   - If editing uploaded video is blocked for the account's region, generate Jolly-only footage with Omni and composite it beside the untouched original instead.
   - Export a muted, seamlessly looping web video with a poster frame.
6. **Plan the frame:** Write the skill's Shot, Sightline & Continuity Plan and Style Anchor for the six scenes. Decide where the two media panels sit in the layer stack so foreground props can overlap their edges.
7. **Generate the 4K layers:**
   - For each scene, generate and inspect `z-scene` first.
   - Then generate the `z-mid` and `z-near` RGBA layers, passing the scene plate as a reference, and add the Jolly references wherever Jolly appears.
   - Export 3840 and 1920 WebP variants.
   - Reroll anything where Jolly drifts off-model, the model drew text or UI, or a copy pocket is blocked.
8. **Build the site:**
   - Replace the contents of `site/` with the new static bundle: the fixed stage, the parallax and transitions, the corner header, native dialogs, the copy-to-clipboard installer, both media panels and responsive image sources.
   - Include self-hosted fonts, the meta, OG and Twitter tags, a new social image and favicon, and the skill's QA hooks.
   - Remove old assets the new site does not use, including the old promo video and hero.
9. **Write the copy:** Write warm, direct headlines and short body copy from the facts above and the README and skill file only. Keep the route count (457) as AGENTS.md expects.
10. **QA and polish:**
    - Run the skill's capture and contrast QA across viewports and transition boundaries, and fix every failure.
    - Review each composite against its raw plate.
    - Check mobile, reduced motion, keyboard navigation, and that the cover loads fast with a sensible total page weight.
11. **Preview and clean delivery:** Add a workflow that serves `site/` for preview. Confirm that no keys, work files or QA captures ship in `site/`, and that `firebase.json` still serves it unchanged.

## Relevant files
- `.local/custom_skills/nano-banana-parallax/SKILL.md`
- `.local/custom_skills/nano-banana-parallax/references/prompt-recipes.md`
- `.local/custom_skills/nano-banana-parallax/scripts/layer_pipeline.mjs`
- `.local/custom_skills/nano-banana-parallax/scripts/qa_capture.mjs`
- `.local/custom_skills/nano-banana-parallax/scripts/package.json`
- `site/index.html`
- `README.md`
- `skills/muse-cli/SKILL.md`
- `install.sh`
- `docs/TUI.md`
- `src/muse_cli/tui.py`
- `src/muse_cli/demo.py`
- `src/muse_cli/tui/package.json`
- `src/muse_cli/tui/src/theme.ts`
- `src/muse_cli/tui/src/components/Splash.tsx`
- `src/muse_cli/tui/src/components/Header.tsx`
- `assets/tui.png`
- `firebase.json`
- `.gitignore`
- `AGENTS.md`

