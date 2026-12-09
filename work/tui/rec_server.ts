// Records `muse-cli tui --demo` running inside xterm.js (a real terminal
// emulator) in Chromium. The PTY lives here; the browser page is the terminal.
// Output is saved as an asciicast v2 text recording.
const REPO = "/home/runner/workspace"
const PORT = Number(process.env.PORT || 8790)
const OUT = process.env.CAST_OUT || `${REPO}/work/tui/tour.cast`
const here = import.meta.dir

const files: Record<string, [string, string]> = {
  "/": [`${here}/term.html`, "text/html"],
  "/xterm.js": [`${here}/node_modules/@xterm/xterm/lib/xterm.js`, "text/javascript"],
  "/xterm.css": [`${here}/node_modules/@xterm/xterm/css/xterm.css`, "text/css"],
  "/unicode11.js": [`${here}/node_modules/@xterm/addon-unicode11/lib/addon-unicode11.js`, "text/javascript"],
  "/iosevka-term-regular.woff2": [`${REPO}/work/fonts/out/iosevka-term-regular.woff2`, "font/woff2"],
  "/iosevka-term-bold.woff2": [`${REPO}/work/fonts/out/iosevka-term-bold.woff2`, "font/woff2"],
}

type Rec = { t0: number; wall: number; events: [number, "o", string][]; cols: number; rows: number }
let rec: Rec | null = null
let proc: ReturnType<typeof Bun.spawn> | null = null

function saveCast() {
  if (!rec) return
  const header = {
    version: 2,
    width: rec.cols,
    height: rec.rows,
    timestamp: Math.floor(rec.wall / 1000),
    title: "muse-cli tui --demo",
    env: { TERM: "xterm-256color", SHELL: "/bin/bash" },
  }
  const lines = [JSON.stringify(header), ...rec.events.map((e) => JSON.stringify([Number(e[0].toFixed(4)), e[1], e[2]]))]
  Bun.write(OUT, lines.join("\n") + "\n")
  console.log(`saved ${rec.events.length} events -> ${OUT}`)
}

Bun.serve({
  port: PORT,
  fetch(req, server) {
    const url = new URL(req.url)
    if (url.pathname === "/pty") {
      const cols = Number(url.searchParams.get("cols") || 128)
      const rows = Number(url.searchParams.get("rows") || 36)
      if (server.upgrade(req, { data: { cols, rows } })) return
      return new Response("upgrade failed", { status: 400 })
    }
    if (url.pathname === "/t0") return Response.json({ elapsed: rec ? (performance.now() - rec.t0) / 1000 : null })
    const f = files[url.pathname]
    if (f) return new Response(Bun.file(f[0]), { headers: { "content-type": f[1] } })
    return new Response("not found", { status: 404 })
  },
  websocket: {
    open(ws) {
      const { cols, rows } = ws.data as { cols: number; rows: number }
      const decoder = new TextDecoder("utf-8")
      rec = { t0: performance.now(), wall: Date.now(), events: [], cols, rows }
      const r = rec
      proc = Bun.spawn(["uv", "run", "--quiet", "muse-cli", "tui", "--demo"], {
        cwd: REPO,
        env: {
          ...process.env,
          TERM: "xterm-256color",
          COLORTERM: "truecolor",
          LANG: "en_US.UTF-8",
          TZ: "America/New_York",
          MUSE_CLI_TUI_DIR: `${REPO}/src/muse_cli/tui`,
          MUSE_NO_UPDATE_CHECK: "1",
          PATH: `${REPO}/work/bun/bin:${process.env.PATH}`,
          HOME: process.env.REC_HOME || process.env.HOME,
        },
        terminal: {
          cols,
          rows,
          data(_t, d) {
            const s = decoder.decode(d, { stream: true })
            if (!s) return
            r.events.push([(performance.now() - r.t0) / 1000, "o", s])
            ws.send(s)
          },
        },
      })
    },
    message(ws, msg) {
      const s = typeof msg === "string" ? msg : new TextDecoder().decode(msg)
      if (s.startsWith("\u0000CTL:")) {
        const cmd = s.slice(5)
        if (cmd === "stop") {
          saveCast()
          try { proc?.kill() } catch {}
          ws.send("\u0000CTL:saved")
        }
        return
      }
      ;(proc as any)?.terminal?.write(s)
    },
    close() {
      try { proc?.kill() } catch {}
    },
  },
})
console.log(`recorder on http://localhost:${PORT}`)
