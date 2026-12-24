## Summary

<!-- Describe what this PR changes and why. Link any related issues (e.g. Fixes #123). -->

## End-to-End Proof (Required for All User-Facing Changes)

<!-- Prefer a video (GIF, MP4, asciinema) or screenshots. If visual proof isn't practical, paste the commands and relevant terminal output or logs. Unit tests or mocked data alone aren't enough. -->

- [ ] Included end-to-end proof of each user-facing change as a user experiences it
- [ ] For bug fixes, showed the same steps **before** (reproduce the bug) and **after** (confirm the fix)
- [ ] Tested against a real Muse AI account (or explained why live testing does not apply)

<!-- Attach or paste proof here. For each bug fix, label the evidence “Before” and “After”. -->

## Tests Run

- [ ] `uv run python -m unittest discover -s tests -v`
- [ ] `cd src/muse_cli/tui && bun test && bunx tsc --noEmit` (if TUI changed)
- [ ] `uv run muse-cli --version`, `--help`, `chat --help`, `tui --help` (if CLI/packaging changed)

## Checklist

- [ ] Docs updated (`README.md`, `docs/TUI.md`, `docs/PROTOCOL.md`, `skills/muse-cli/SKILL.md` as applicable)
- [ ] No unrelated files or formatting changes included
