import { createClipboard, createHostClipboard, createRendererClipboardAdapter, type CliRenderer, type ClipboardService } from "@opentui/core"

const services = new WeakMap<CliRenderer, ClipboardService>()

function service(renderer: CliRenderer): ClipboardService {
  let s = services.get(renderer)
  if (!s) {
    const created = createClipboard({ host: createHostClipboard(), terminal: createRendererClipboardAdapter(renderer) })
    renderer.once("destroy", () => void created.dispose())
    services.set(renderer, created)
    s = created
  }
  return s
}

export function setClipboard(renderer: CliRenderer, clipboard: ClipboardService) {
  services.set(renderer, clipboard)
}

// A local session writes the system clipboard directly, so copying works even
// where the terminal ignores OSC 52. OSC 52 is still sent, and is the only path
// over SSH (OpenTUI skips the host clipboard for a remote session); it needs
// clipboard-write support in the outer terminal and `set -g allow-passthrough on`
// in tmux, and the terminal never confirms it.
export async function copyText(renderer: CliRenderer, text: string): Promise<boolean> {
  if (!text) return false
  try {
    const res = await service(renderer).writeText(text, { destination: "all-available" })
    return res.host.status === "written" || res.terminal.status === "attempted"
  } catch {
    return false
  }
}
