---
name: Parallax site build toolchain quirks
description: Environment quirks hit while building the muse-cli parallax site (Playwright, Bun PTY, TUI capture, fonts).
---

- Playwright Chromium in this repl needs Nix system libs (glib, nss, nspr, dbus, atk, at-spi2-*, cups, libdrm, expat, libxkbcommon, xorg.*, mesa, libgbm, pango, cairo, alsa-lib, udev). Missing `libgbm` alone gives a silent launch failure; check with `ldd ... | grep "not found"`.
  **Why:** browsers were installed but would not launch until these were added.
- The Nix bun module is too old for the TUI (needs >= 1.3.14). A newer Bun was installed locally under the gitignored work folder.
- Genuine TUI capture method: spawn `muse-cli tui --demo` in a Bun PTY (`Bun.spawn(cmd, { terminal: { cols, rows, data } })`), bridge it over a WebSocket to xterm.js in Playwright Chromium (xterm.js answers the TUI's terminal queries), and record asciicast v2. Replaying the cast in xterm.js reproduces the live screenshots pixel for pixel (only the focused cursor differs).
  **How to apply:** to refresh the site's TUI recording, re-run that harness rather than hand-editing the cast.
- Font coverage for TUI glyphs (braille spinner, arrows, geometric shapes): Iosevka Term covers all but two rare glyphs; JetBrains Mono, Fira Code, Cascadia and Source Code Pro miss 10-26. Use Iosevka Term for anything that renders TUI output.
- Type the first keystrokes into the TUI only after ~5 s; earlier input is dropped while the demo boots.
