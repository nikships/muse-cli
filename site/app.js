import { CastPlayer } from "./assets/js/castplayer.js"

const qs = new URLSearchParams(location.search)
const SHOT = qs.get("screenshot") === "1"
const RM = qs.get("reducedMotion") === "1" || matchMedia("(prefers-reduced-motion: reduce)").matches
const FINE = matchMedia("(pointer: fine)").matches && !matchMedia("(pointer: coarse)").matches
const TUI_POSTER_T = 17.8

// Scroll timeline. Each wipe hides the swap behind an opaque spine (c = spine
// centre, hw = half width, both as fractions of the 16:9 plane).
const WIPES = [
  { id: "t1", s: 0.12, e: 0.18, from: 1, to: 2, kind: "x", c: 0.5, hw: 0.082 },
  { id: "t2", s: 0.3, e: 0.36, from: 2, to: 3, kind: "x", c: 0.5, hw: 0.088 },
  { id: "t3", s: 0.5, e: 0.56, from: 3, to: 4, kind: "x", c: 0.5, hw: 0.13 },
  { id: "t4", s: 0.7, e: 0.76, from: 4, to: 5, kind: "y", c: 0.496, hw: 0.088 },
  { id: "t5", s: 0.86, e: 0.92, from: 5, to: 6, kind: "doors" },
]
const AXIS = { 1: "x", 2: "x", 3: "x", 4: "x", 5: "y", 6: "y" }
const REST = { 1: [0, 0.11], 2: [0.19, 0.29], 3: [0.37, 0.49], 4: [0.57, 0.69], 5: [0.77, 0.85], 6: [0.93, 1] }
const SPEED = { scene: 0.024, pocket: 0.034, mid: 0.05, near: 0.09 }
const POINTER = { scene: 5, pocket: 0, mid: -9, near: -20 }
// On portrait screens only a narrow slice of the 16:9 plane shows, so each
// scene pans toward its subject (fraction of plane width).
const PORTRAIT_FOCUS = { 1: 0.5, 2: 0.63, 3: 0.5, 4: 0.66, 5: 0.6, 6: 0.5 }

const $ = (s, el = document) => el.querySelector(s)
const $$ = (s, el = document) => [...el.querySelectorAll(s)]
const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v))
const lerp = (a, b, t) => a + (b - a) * t
const ease = (t) => 0.5 - 0.5 * Math.cos(Math.PI * clamp(t))
const smooth = (a, b, v) => { const t = clamp((v - a) / (b - a)); return t * t * (3 - 2 * t) }

const stage = $("#stage")
const corner = $("#corner")
const scenes = {}
for (const el of $$(".scene")) {
  const n = Number(el.dataset.scene)
  scenes[n] = {
    el,
    n,
    planes: $$(".plane", el).map((p) => ({ el: p, kind: p.dataset.plane, anchor: (p.dataset.anchor || "").split(" ") })),
    copies: $$("[data-copy]", el),
    title: $(".cover-title", el),
  }
}
const wipeEls = Object.fromEntries($$(".wipe").map((w) => [w.dataset.wipe, w]))

let vw = 0, vh = 0, fw = 0, fh = 0, fl = 0, ft = 0
function measure() {
  vw = stage.clientWidth
  vh = stage.clientHeight
  fw = Math.max(vw, (vh * 16) / 9) * 1.12
  fh = fw * 0.5625
  fl = (vw - fw) / 2
  ft = (vh - fh) / 2
  document.documentElement.style.setProperty("--fw", `${fw}px`)
  document.documentElement.style.setProperty("--fh", `${fh}px`)
}

function maxScroll() {
  return Math.max(1, document.documentElement.scrollHeight - innerHeight)
}

// Which scenes are on screen at p, and the clip for an incoming scene.
function sceneWindow(n) {
  const into = WIPES.find((w) => w.to === n)
  const out = WIPES.find((w) => w.from === n)
  return { into, out, start: into ? into.s : 0, end: out ? out.e : 1 }
}

function swapPoint(w) {
  return w.kind === "doors" || RM ? (w.s + w.e) / 2 : w.s
}

function isVisible(n, p) {
  const { into, out } = sceneWindow(n)
  if (into && p < swapPoint(into)) return false
  if (out) {
    const hideAt = out.kind === "doors" || RM ? (out.s + out.e) / 2 : out.e
    if (p >= hideAt) return false
  }
  return true
}

let pointer = { x: 0, y: 0, tx: 0, ty: 0 }

function render(p) {
  const mx = (fw - vw) / 2 - 1
  const my = (fh - vh) / 2 - 1
  const px = FINE && !RM ? pointer.x : 0
  const py = FINE && !RM ? pointer.y : 0

  for (const n in scenes) {
    const sc = scenes[n]
    const on = isVisible(Number(n), p)
    sc.el.classList.toggle("is-on", on)
    if (!on) {
      sc.el.style.clipPath = ""
      for (const c of sc.copies) c.inert = true
      continue
    }
    const { start, end, into } = sceneWindow(Number(n))
    const u = clamp((p - start) / Math.max(0.001, end - start))
    const axis = AXIS[n]
    const portrait = vw / vh < 0.8
    const focus = portrait ? (0.5 - PORTRAIT_FOCUS[n]) * fw : 0
    for (const pl of sc.planes) {
      const k = RM ? 0 : SPEED[pl.kind] ?? 0
      const d = -(u - 0.5) * k * (axis === "x" ? fw : fh)
      let tx = axis === "x" ? d : 0
      let ty = axis === "y" ? d : 0
      const pw = POINTER[pl.kind] ?? 0
      tx += px * pw
      ty += py * pw * 0.6
      if (pl.kind !== "pocket") tx += focus
      const a = pl.anchor
      if (pl.kind === "scene") {
        tx = clamp(tx, -mx, mx)
        ty = clamp(ty, -my, my)
      } else {
        if (a.includes("right")) tx = Math.max(tx, -mx)
        if (a.includes("left")) tx = Math.min(tx, mx)
        if (a.includes("bottom")) ty = Math.max(ty, -my)
        if (a.includes("top")) ty = Math.min(ty, my)
      }
      pl.el.style.transform = `translate3d(${tx.toFixed(2)}px, ${ty.toFixed(2)}px, 0)`
    }

    // Incoming scene is clipped to the far side of the moving spine.
    let clip = ""
    if (into && !RM && into.kind !== "doors" && p < into.e) {
      const t = ease((p - into.s) / (into.e - into.s))
      if (into.kind === "x") {
        const X = lerp(vw + into.hw * fw + 4, -into.hw * fw - 4, t)
        clip = `inset(0 0 0 ${Math.max(0, X).toFixed(1)}px)`
      } else {
        const Y = lerp(vh + into.hw * fh + 4, -into.hw * fh - 4, t)
        clip = `inset(${Math.max(0, Y).toFixed(1)}px 0 0 0)`
      }
    }
    sc.el.style.clipPath = clip

    const [r0, r1] = REST[n]
    const f = 0.02
    const fadeIn = n === "1" ? 1 : smooth(r0 - f, r0, p)
    const fadeOut = n === "6" ? 1 : 1 - smooth(r1, r1 + f, p)
    const alpha = Math.min(fadeIn, fadeOut)
    for (const c of sc.copies) {
      c.style.opacity = alpha.toFixed(3)
      c.style.visibility = alpha < 0.02 ? "hidden" : "visible"
      c.style.transform = RM ? "" : `translate3d(0, ${((1 - alpha) * 14).toFixed(1)}px, 0)`
      c.inert = alpha < 0.5
    }
    if (sc.title) {
      const o = 1 - smooth(0.012, 0.085, p)
      sc.title.style.opacity = o.toFixed(3)
      sc.title.style.visibility = o < 0.01 ? "hidden" : "visible"
      if (!RM) sc.title.style.transform = `translate3d(0, ${(-smooth(0, 0.12, p) * 0.07 * fh).toFixed(1)}px, 0)`
    }
  }

  for (const w of WIPES) {
    if (w.kind === "doors") {
      const L = wipeEls.t5l, R = wipeEls.t5r
      const t = (p - w.s) / (w.e - w.s)
      const on = !RM && t > 0 && t < 1
      L.classList.toggle("is-on", on)
      R.classList.toggle("is-on", on)
      if (!on) continue
      const k = t < 0.42 ? ease(t / 0.42) : t > 0.58 ? 1 - ease((t - 0.58) / 0.42) : 1
      const off = vw / 2 + 12
      L.style.transform = `translate3d(${lerp(-off, 6, k).toFixed(1)}px, 0, 0)`
      R.style.transform = `translate3d(${lerp(off, -6, k).toFixed(1)}px, 0, 0)`
      continue
    }
    const el = wipeEls[w.id]
    const t = (p - w.s) / (w.e - w.s)
    const on = !RM && t > 0 && t < 1
    el.classList.toggle("is-on", on)
    if (!on) continue
    const e = ease(t)
    if (w.kind === "x") {
      const X = lerp(vw + w.hw * fw + 4, -w.hw * fw - 4, e)
      el.style.transform = `translate3d(${(X - (fl + w.c * fw)).toFixed(1)}px, 0, 0)`
    } else {
      const Y = lerp(vh + w.hw * fh + 4, -w.hw * fh - 4, e)
      el.style.transform = `translate3d(0, ${(Y - (ft + w.c * fh)).toFixed(1)}px, 0)`
    }
  }

  const headerOn = p > 0.012
  corner.classList.toggle("is-on", headerOn)
  corner.inert = !headerOn
  document.body.dataset.tone = isVisible(6, p) ? "light" : "dark"
  media(p)
}

// Media plays only while its scene is on screen and the visitor has not paused it.
const video = $("#cc-video")
const userPaused = { cc: RM, tui: RM }
let player = null
let playerLoading = false

function setToggle(name, playing) {
  const b = $(`.media-toggle[data-media="${name}"]`)
  b.textContent = playing ? "Pause" : "Play"
  b.setAttribute("aria-pressed", String(!playing))
  b.setAttribute("aria-label", `${playing ? "Pause" : "Play"} the ${name === "cc" ? "Claude Code clip" : "terminal recording"}`)
}

async function loadPlayer() {
  if (player || playerLoading || SHOT || !window.Terminal) return
  playerLoading = true
  try {
    await document.fonts.load('20px "Iosevka Term"')
    const host = $("#tui-host")
    const pl = new CastPlayer(host, { src: "assets/media/tui-demo.cast", fontFamily: '"Iosevka Term", monospace' })
    await pl.load()
    await pl.seek(TUI_POSTER_T)
    player = pl
    host.closest(".panel").classList.add("is-live")
    media(cur)
  } catch (err) {
    console.warn("terminal recording unavailable", err)
  }
}

function media(p) {
  const ccOn = isVisible(3, p) && !userPaused.cc && !SHOT
  if (ccOn && video.paused) {
    if (video.preload === "none") { video.preload = "auto"; video.load() }
    video.play().catch(() => {})
  } else if (!ccOn && !video.paused) video.pause()
  setToggle("cc", !video.paused || ccOn)

  if (p > 0.3) loadPlayer()
  const tuiOn = isVisible(4, p) && !userPaused.tui
  if (player) {
    if (tuiOn && !player.playing) player.play()
    else if (!tuiOn && player.playing) player.pause()
  }
  setToggle("tui", Boolean(player ? player.playing : tuiOn))
}

for (const b of $$(".media-toggle")) {
  b.addEventListener("click", () => {
    const name = b.dataset.media
    const playing = name === "cc" ? !video.paused : Boolean(player?.playing)
    userPaused[name] = playing
    if (name === "cc" && !playing && video.preload === "none") { video.preload = "auto"; video.load() }
    if (name === "tui" && !player) loadPlayer()
    media(cur)
  })
}

// Copy to clipboard with visible and announced feedback.
const live = $("#live")
const toast = $("#toast")
let toastTimer = 0
async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    const ta = document.createElement("textarea")
    ta.value = text
    ta.setAttribute("readonly", "")
    ta.style.cssText = "position:fixed;opacity:0;pointer-events:none"
    document.body.appendChild(ta)
    ta.select()
    document.execCommand("copy")
    ta.remove()
  }
  live.textContent = ""
  requestAnimationFrame(() => { live.textContent = `Copied: ${text}` })
  toast.classList.add("is-on")
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => toast.classList.remove("is-on"), 1600)
  if (btn && btn.classList.contains("copy-btn")) {
    btn.textContent = "Copied"
    btn.classList.add("is-done")
    setTimeout(() => { btn.textContent = "Copy"; btn.classList.remove("is-done") }, 1600)
  }
}
for (const b of $$(".copy-btn")) b.addEventListener("click", () => copyText(b.closest("[data-cmd]").dataset.cmd, b))
for (const b of $$("[data-copy-text]")) b.addEventListener("click", () => copyText(b.dataset.copyText, b))

for (const b of $$("[data-open]")) {
  b.addEventListener("click", () => document.getElementById(b.dataset.open).showModal())
}
for (const d of $$("dialog")) {
  d.addEventListener("click", (e) => { if (e.target === d) d.close() })
}

function jumpTo(p, focusSel) {
  const y = p * maxScroll()
  window.scrollTo({ top: y, behavior: RM ? "auto" : "smooth" })
  if (focusSel) {
    const done = () => { const el = $(focusSel); if (el) el.focus({ preventScroll: true }) }
    setTimeout(done, RM ? 50 : 900)
  }
}
$(".wordmark").addEventListener("click", (e) => { e.preventDefault(); jumpTo(0) })
$(".skip").addEventListener("click", (e) => { e.preventDefault(); jumpTo(0.985, "#finale-copy .copy-btn") })

// Scroll + pointer loop.
let cur = 0
let target = 0
let last = performance.now()
function readTarget() { target = clamp(window.scrollY / maxScroll()) }

function frame(now) {
  const dt = Math.min(0.1, (now - last) / 1000)
  last = now
  readTarget()
  if (SHOT || RM) cur = target
  else cur += (target - cur) * (1 - Math.pow(1 - 0.16, dt * 60))
  if (Math.abs(target - cur) < 0.00002) cur = target
  pointer.x += (pointer.tx - pointer.x) * (1 - Math.pow(1 - 0.08, dt * 60))
  pointer.y += (pointer.ty - pointer.y) * (1 - Math.pow(1 - 0.08, dt * 60))
  render(cur)
  requestAnimationFrame(frame)
}

if (FINE && !RM) {
  addEventListener("pointermove", (e) => {
    pointer.tx = (e.clientX / innerWidth) * 2 - 1
    pointer.ty = (e.clientY / innerHeight) * 2 - 1
  }, { passive: true })
}
addEventListener("resize", () => { measure(); render(cur) })

function imgReady(img, timeout = 10000) {
  if (img.complete && img.naturalWidth > 0) return Promise.resolve()
  return new Promise((res) => {
    const done = () => res()
    img.addEventListener("load", done, { once: true })
    img.addEventListener("error", done, { once: true })
    setTimeout(done, timeout)
  })
}

async function boot() {
  measure()
  if ("scrollRestoration" in history) history.scrollRestoration = qs.has("p") ? "manual" : "auto"
  const qp = qs.get("p")
  if (qp !== null) {
    const v = clamp(Number(qp) || 0)
    window.scrollTo(0, v * maxScroll())
    target = cur = v
  } else {
    readTarget()
    cur = target
  }
  render(cur)

  const loader = $("#stage-loader")
  const visibleImgs = $$("img").filter((img) => {
    const s = img.closest(".scene, .wipe")
    return s && s.classList.contains("is-on")
  })
  await Promise.all(visibleImgs.map((i) => imgReady(i)))
  if (SHOT) {
    loader.style.display = "none"
    await document.fonts.ready
    render(cur)
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))
    document.body.id = "screenshot-ready"
  } else {
    loader.classList.add("is-done")
  }
  requestAnimationFrame(frame)

  // Warm-decode the remaining layers so later scenes never flash blank.
  const rest = $$("img").filter((i) => !visibleImgs.includes(i))
  const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 200))
  idle(() => { for (const img of rest) imgReady(img).then(() => img.decode?.().catch(() => {})) })
}

boot()
