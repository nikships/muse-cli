## Summary

<!-- Describe what this PR changes and why. Link any related issues (e.g. Fixes #123). -->

## End-to-End Proof (Required for New Features)

<!-- New features must include real end-to-end proof showing the feature working as a user will experience it (not just unit tests or mocked data). Video/recording (GIF, MP4, asciinema) is strongly preferred; screenshots or terminal captures are acceptable when video isn't practical. -->

- [ ] Attached video/recording (preferred) or visual proof of the feature working end-to-end
- [ ] Tested against a real Muse AI account (or explained why live testing does not apply)

<!-- Drag and drop your video, GIF, or screenshots here -->

## Tests Run

- [ ] `uv run python -m unittest discover -s tests -v`
- [ ] `cd src/muse_cli/tui && bun test && bunx tsc --noEmit` (if TUI changed)
- [ ] `uv run muse-cli --version`, `--help`, `chat --help`, `tui --help` (if CLI/packaging changed)

## Checklist

- [ ] Docs updated (`README.md`, `docs/TUI.md`, `docs/PROTOCOL.md`, `skills/muse-cli/SKILL.md` as applicable)
- [ ] No unrelated files or formatting changes included
