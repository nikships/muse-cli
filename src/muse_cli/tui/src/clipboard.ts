import type { CliRenderer } from "@opentui/core"

// OSC 52 goes through the terminal, so the clipboard also works over SSH and tmux.
// shortcut: OSC 52 is fire-and-forget — a terminal or tmux may ignore it or cap
// the payload, so a true only means the sequence was written. Add a host-clipboard
// fallback if users report empty or truncated pastes.
export function copyText(renderer: CliRenderer, text: string): boolean {
  if (!text) return false
  try {
    return renderer.copyToClipboardOSC52(text)
  } catch {
    return false
  }
}
