// Plays an asciicast v2 text recording inside xterm.js, the same terminal
// emulator the recording was captured in, so every frame is real TUI output.
// Text stays crisp at any size because the font size is refit on resize.

const TERM_THEME = {
  background: "#11141C",
  foreground: "#E8ECF5",
  cursor: "#E8ECF5",
  cursorAccent: "#11141C",
}

export class CastPlayer {
  constructor(host, { src, fontFamily, hold = 2.6, onReady } = {}) {
    this.host = host
    this.src = src
    this.fontFamily = fontFamily
    this.hold = hold
    this.onReady = onReady
    this.events = []
    this.duration = 0
    this.idx = 0
    this.playhead = 0
    this.playing = false
    this.raf = 0
    this.last = 0
    this.ready = false
  }

  async load() {
    const res = await fetch(this.src)
    if (!res.ok) throw new Error(`cast ${res.status}`)
    const lines = (await res.text()).trim().split("\n")
    const header = JSON.parse(lines[0])
    this.cols = header.width
    this.rows = header.height
    for (let i = 1; i < lines.length; i++) {
      const e = JSON.parse(lines[i])
      if (e[1] === "o") this.events.push([e[0], e[2]])
    }
    this.duration = this.events.length ? this.events[this.events.length - 1][0] : 0

    const wrap = document.createElement("div")
    wrap.className = "cast-term"
    wrap.setAttribute("aria-hidden", "true")
    this.host.appendChild(wrap)
    this.wrap = wrap

    const term = new window.Terminal({
      cols: this.cols,
      rows: this.rows,
      fontFamily: this.fontFamily,
      fontSize: 20,
      lineHeight: 1,
      letterSpacing: 0,
      scrollback: 0,
      cursorBlink: false,
      disableStdin: true,
      allowProposedApi: true,
      theme: TERM_THEME,
    })
    if (window.Unicode11Addon) {
      term.loadAddon(new window.Unicode11Addon.Unicode11Addon())
      term.unicode.activeVersion = "11"
    }
    term.open(wrap)
    if (term.textarea) {
      term.textarea.tabIndex = -1
      term.textarea.setAttribute("aria-hidden", "true")
    }
    this.term = term
    this.fit()
    this.ro = new ResizeObserver(() => this.fit())
    this.ro.observe(this.host)
    this.ready = true
    this.onReady?.(this)
    return this
  }

  fit() {
    if (!this.term) return
    const box = this.host.getBoundingClientRect()
    if (box.width < 2 || box.height < 2) return
    const screen = this.wrap.querySelector(".xterm-screen")
    if (!screen) return
    const base = this.term.options.fontSize
    const r = screen.getBoundingClientRect()
    if (!r.width || !r.height) return
    let fs = base * Math.min(box.width / r.width, box.height / r.height)
    fs = Math.max(3, Math.floor(fs * 100) / 100)
    if (Math.abs(fs - base) > 0.01) this.term.options.fontSize = fs
    const r2 = screen.getBoundingClientRect()
    this.wrap.style.setProperty("--cast-x", `${Math.max(0, (box.width - r2.width) / 2)}px`)
    this.wrap.style.setProperty("--cast-y", `${Math.max(0, (box.height - r2.height) / 2)}px`)
  }

  // Write every event up to time t at once (used for posters and QA).
  seek(t) {
    return new Promise((resolve) => {
      this.term.reset()
      this.idx = 0
      let chunk = ""
      while (this.idx < this.events.length && this.events[this.idx][0] <= t) {
        chunk += this.events[this.idx][1]
        this.idx++
      }
      this.playhead = t
      this.term.write(chunk, resolve)
    })
  }

  tick = (now) => {
    if (!this.playing) return
    const dt = Math.min(0.25, (now - this.last) / 1000)
    this.last = now
    this.playhead += dt
    let chunk = ""
    while (this.idx < this.events.length && this.events[this.idx][0] <= this.playhead) {
      chunk += this.events[this.idx][1]
      this.idx++
    }
    if (chunk) this.term.write(chunk)
    if (this.playhead > this.duration + this.hold) {
      this.term.reset()
      this.idx = 0
      this.playhead = 0
    }
    this.raf = requestAnimationFrame(this.tick)
  }

  play() {
    if (!this.ready || this.playing) return
    this.playing = true
    this.last = performance.now()
    this.raf = requestAnimationFrame(this.tick)
  }

  pause() {
    this.playing = false
    cancelAnimationFrame(this.raf)
  }
}
