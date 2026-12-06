import type { CliRenderer } from "@opentui/core"

// OSC 52 needs clipboard-write support in the outer terminal and
// `set -g allow-passthrough on` in tmux. True only means OpenTUI wrote the
// sequence; there is no confirmation that the terminal updated its clipboard.
export function copyText(renderer: CliRenderer, text: string): boolean {
  if (!text) return false
  try {
    return renderer.copyToClipboardOSC52(text)
  } catch {
    return false
  }
}
