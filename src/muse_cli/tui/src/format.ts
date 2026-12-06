import type { Message } from "./protocol"

const graphemes = new Intl.Segmenter()

export function width(s: string): number {
  return Bun.stringWidth(s)
}

// Cut to at most n display cells, with an ellipsis on the clipped side.
export function truncate(s: string, n: number, keepEnd = false): string {
  if (n <= 0) return ""
  if (keepEnd) {
    const segments = graphemes.segment(s)
    let start = s.length
    let ellipsisStart = start
    let cells = 0
    while (start > 0) {
      const { segment, index } = segments.containing(start - 1)!
      cells += width(segment)
      if (cells > n) return "…" + s.slice(ellipsisStart)
      start = index
      if (cells < n) ellipsisStart = start
    }
    return s
  }
  if (width(s) <= n) return s
  let out = ""
  for (const ch of s) {
    if (width(out + ch) > n - 1) break
    out += ch
  }
  return out + "…"
}

/** The visible slice around `sel` for a scrolling list. */
export function windowOf<T>(list: T[], sel: number, max: number): { start: number; view: T[] } {
  const start = Math.max(0, Math.min(sel - Math.floor(max / 2), list.length - max))
  return { start, view: list.slice(start, start + max) }
}

export function truncateTitle(s: string, n: number, keepEnd = false): string {
  if (width(s) <= n) return s
  const words = s.split(/\s+/)
  if (keepEnd && words.length > 1) {
    let tail = words.pop()!
    while (words.length > 1 && width(`${words.at(-1)} ${tail}`) <= n / 2) tail = `${words.pop()} ${tail}`
    if (width(tail) < n / 2 + 1) return `${truncateTitle(words.join(" "), n - width(tail) - 2).replace(/…$/, "")}… ${tail}`
  }
  const clipped = truncate(s, n)
  const prefix = clipped.slice(0, -1)
  if (/\s/.test(s[prefix.length] ?? "")) return `${prefix.trimEnd()}…`
  return prefix.replace(/\s+\S*$/, "").trimEnd() + "…"
}

export function padEnd(s: string, n: number): string {
  const w = width(s)
  return w >= n ? s : s + " ".repeat(n - w)
}

/** The first line with visible text, trimmed; "" when there is none. */
export function firstLine(s: string): string {
  let at = 0
  while (at <= s.length) {
    const nl = s.indexOf("\n", at)
    const end = nl < 0 ? s.length : nl
    const line = s.slice(at, end).trim()
    if (line) return line
    if (nl < 0) break
    at = nl + 1
  }
  return ""
}

export function quotePreview(m?: Message): string {
  if (!m) return ""
  const file = m.files[0]
  return firstLine(m.text) || (file ? firstLine(file.label ?? "") || fileName(file.path) : "")
}

export function oneLine(s: string): string {
  return s
    .replace(/[`*_#>]+/g, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/\s+/g, " ")
    .trim()
}

export function host(url: string): string {
  try {
    return new URL(url).host.replace(/^www\./, "")
  } catch {
    return url
  }
}

export function clock(ms: number): string {
  if (!ms) return ""
  const d = new Date(ms)
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
}

export function dayLabel(ms: number, now = Date.now()): string {
  const d = new Date(ms)
  const today = new Date(now)
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((start(today) - start(d)) / 86_400_000)
  if (diff === 0) return "Today"
  if (diff === 1) return "Yesterday"
  if (diff < 7) return d.toLocaleDateString([], { weekday: "long" })
  return d.toLocaleDateString([], { month: "short", day: "numeric", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" })
}

export function ago(ms: number, now = Date.now()): string {
  if (!ms) return ""
  const s = Math.max(0, Math.round((now - ms) / 1000))
  if (s < 45) return "now"
  const m = Math.round(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.round(m / 60)
  if (h < 24) return `${h}h`
  const d = Math.round(h / 24)
  if (d < 7) return `${d}d`
  const w = Math.round(d / 7)
  if (w < 5) return `${w}w`
  return new Date(ms).toLocaleDateString([], { month: "short", day: "numeric" })
}

// Server dates arrive as "2026-11-08 12:09" (local) or ISO. Unknown shapes pass through.
export function parseDate(s?: string | null): number | null {
  if (!s) return null
  const m = /^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?)(.*))?$/.exec(s.trim())
  if (!m) return null
  const ms = new Date(`${m[1]}T${m[2] ?? "00:00"}${m[3] ?? ""}`).getTime()
  return Number.isNaN(ms) ? null : ms
}

// "9:00 AM" today, "Tomorrow 9:00 AM", "Nov 9, 9:00 AM"; short drops the time off today.
export function when(s?: string | null, now = Date.now(), short = false): string {
  const ms = parseDate(s)
  if (ms === null) return s ?? ""
  const d = new Date(ms)
  const today = new Date(now)
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((start(d) - start(today)) / 86_400_000)
  const time = /\d{2}:\d{2}/.test(s!) ? clock(ms) : ""
  if (diff === 0) return time || "Today"
  const name =
    diff === 1 ? "Tomorrow"
    : diff === -1 ? "Yesterday"
    : d.toLocaleDateString([], { month: "short", day: "numeric", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" })
  return short || !time ? name : `${name}, ${time}`
}

const UNIT: Record<string, string> = { s: "second", m: "minute", h: "hour", d: "day", w: "week" }

function wallClock(hms: string): string {
  const m = /^(\d{1,2}):(\d{2})/.exec(hms)
  return m ? clock(new Date(2000, 0, 1, +m[1]!, +m[2]!).getTime()) : ""
}

// Task schedule keys: "interval@6h", "daily@08:39:00", "runonce@2026-10-15T10:00:00".
export function cadence(key?: string | null, now = Date.now()): string {
  if (!key) return ""
  const at = key.indexOf("@")
  const kind = at < 0 ? key : key.slice(0, at)
  const arg = at < 0 ? "" : key.slice(at + 1)
  if (kind === "interval") {
    const m = /^(\d+)([smhdw])$/.exec(arg)
    if (m && UNIT[m[2]!]) return +m[1]! === 1 ? `Every ${UNIT[m[2]!]}` : `Every ${m[1]} ${UNIT[m[2]!]}s`
  }
  if (kind === "daily" && wallClock(arg)) return `Daily at ${wallClock(arg)}`
  if (kind === "runonce") {
    const d = when(arg, now)
    return d && d !== arg ? `Once, ${d}` : "Once"
  }
  return key
}

// "New York time" when a task runs on another clock than this machine's.
export function zone(tz?: string | null): string {
  if (!tz || tz === "UTC") return ""
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone
  if (tz === local) return ""
  return `${(tz.split("/").pop() ?? tz).replace(/_/g, " ")} time`
}

export function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`
}

export function bytes(n?: number): string {
  if (!n && n !== 0) return ""
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

export function fileName(path: string): string {
  let clean = path.split("?")[0] ?? path
  try {
    clean = decodeURIComponent(clean)
  } catch {
    // A stray % is not an escape; show the path as it is.
  }
  clean = clean.replace(/\/+$/, "")
  return clean.slice(clean.lastIndexOf("/") + 1) || "file"
}

// Subsequence match with bonuses for word starts and adjacency. -1 = no match.
export function fuzzyScore(query: string, target: string): number {
  const q = query.toLowerCase().trim()
  if (!q) return 0
  const t = target.toLowerCase()
  if (t.includes(q)) return 1000 - t.indexOf(q) * 2 - t.length * 0.1
  let score = 0
  let ti = 0
  let prev = -2
  for (const ch of q) {
    if (ch === " ") continue
    const found = t.indexOf(ch, ti)
    if (found < 0) return -1
    score += found === prev + 1 ? 8 : 1
    if (found === 0 || /[\s\-_/]/.test(t[found - 1] ?? "")) score += 6
    prev = found
    ti = found + 1
  }
  return score - t.length * 0.05
}

// Running tasks first, soonest next; then paused ones in server order.
export function sortTasks<T extends { enabled?: boolean; next_run?: string | null }>(tasks: T[]): T[] {
  const next = (t: T) => (t.enabled === false ? Infinity : parseDate(t.next_run) ?? Number.MAX_SAFE_INTEGER)
  return tasks
    .map((t, i) => ({ t, i }))
    .sort((a, b) => next(a.t) - next(b.t) || a.i - b.i)
    .map((x) => x.t)
}
