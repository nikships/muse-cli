import { TextAttributes, type ScrollBoxRenderable } from "@opentui/core"
import { useEffect, useMemo, useRef, type ReactNode } from "react"
import { useApp, useS, useSyntaxStyle, useTick } from "../context"
import { bytes, cadence, clock, dayLabel, fileName, oneLine, parseDate, plural, truncate, truncateTitle, when, width, zone } from "../format"
import type { ChatFile, FeedUnit, Goal, Idea, MailThread, Task, TaskRun } from "../protocol"
import { VIEWS, type State, type View } from "../store"
import { gradientAt, theme } from "../theme"
import { GradientText, spinner, statusColor } from "./common"

export type PanelItem =
  | { kind: "feed"; v: FeedUnit }
  | { kind: "goal"; v: Goal }
  | { kind: "idea"; v: Idea; section: string; first: boolean }
  | { kind: "task"; v: Task }
  | { kind: "run"; v: TaskRun; first: boolean; task: string }
  | { kind: "thread"; v: MailThread }
  | { kind: "file"; v: ChatFile }

export function panelItems(s: State, view: View): PanelItem[] {
  switch (view) {
    case "feed":
      return (s.feed.data ?? []).map((v) => ({ kind: "feed", v }))
    case "goals":
      return (s.goals.data ?? []).map((v) => ({ kind: "goal", v }))
    case "ideas": {
      const out: PanelItem[] = []
      let last = ""
      for (const v of s.ideas.data ?? []) {
        const section = v.section || "Ideas"
        out.push({ kind: "idea", v, section, first: section !== last })
        last = section
      }
      return out
    }
    case "tasks": {
      const tasks = sortTasks(s.tasks.data?.tasks ?? [])
      const names = new Map(tasks.map((t) => [t.id, taskName(t)]))
      return [
        ...tasks.map((v) => ({ kind: "task" as const, v })),
        ...(s.tasks.data?.runs ?? []).map((v, i) => ({ kind: "run" as const, v, first: i === 0, task: names.get(v.job_id) ?? "" })),
      ]
    }
    case "mail":
      return (s.mail.data?.threads ?? []).map((v) => ({ kind: "thread", v }))
    case "files":
      return (s.files.data ?? []).map((v) => ({ kind: "file", v }))
    default:
      return []
  }
}

export function taskName(t: Task): string {
  return t.title || (t.mode === "heartbeat" ? "Heartbeat check-in" : "Untitled task")
}

// Running tasks first, soonest next; then paused ones in server order.
export function sortTasks(tasks: Task[]): Task[] {
  const next = (t: Task) => (t.enabled === false ? Infinity : parseDate(t.next_run) ?? Number.MAX_SAFE_INTEGER)
  return tasks
    .map((t, i) => ({ t, i }))
    .sort((a, b) => next(a.t) - next(b.t) || a.i - b.i)
    .map((x) => x.t)
}

function taskState(t: Task, now = Date.now()): string {
  if (t.enabled !== false) return t.next_run ? `Next: ${when(t.next_run, now)}` : "on"
  const once = t.schedule?.startsWith("runonce@") ? parseDate(t.schedule.slice(8)) : null
  return once !== null && once < now ? "done" : "paused"
}

// Run summaries are free text, except the odd raw JSON result.
const OK = new Set(["succeeded", "completed", "success", "ok"])

export function scheduleLine(t: Task): string {
  const tz = t.schedule?.startsWith("interval@") ? "" : zone(t.timezone)
  return [cadence(t.schedule), tz && `(${tz})`].filter(Boolean).join(" ")
}

export function runDetail(r: TaskRun): string {
  const rows = [`**When** · ${when(r.scheduled) || "unknown"}`, `**Outcome** · ${runOutcome(r).label}`]
  if (r.trigger) rows.push(`**Trigger** · ${r.trigger.replace(/_/g, " ")}`)
  const body = r.error ? `**Error**\n\n${r.error}` : r.summary ? r.summary : "_No summary._"
  return [rows.join("\n\n"), body].join("\n\n")
}

function runNote(r: TaskRun): string {
  const s = oneLine(r.error || r.summary || "")
  return /^[[{]/.test(s) ? "" : s
}

export function runOutcome(r: TaskRun) {
  const note = runNote(r)
  const status = r.status?.toLowerCase() ?? ""
  if (r.error || status === "failed") return { label: "Failed", mark: "!", color: theme.red, note }
  if (status === "skipped" || (OK.has(status) && /^skipped\b/i.test(note))) {
    return { label: "Skipped", mark: "–", color: theme.textMuted, note: note.replace(/^skipped[ :.-]+/i, "") }
  }
  if (OK.has(status)) return { label: "Completed", mark: "✓", color: theme.green, note }
  const label = status ? status[0]!.toUpperCase() + status.slice(1).replace(/_/g, " ") : "Unknown"
  return { label, mark: "·", color: statusColor(status), note }
}

function OutcomeLabel({ outcome, columns, selected }: { outcome: ReturnType<typeof runOutcome>; columns?: number; selected?: boolean }) {
  return (
    <text width={columns} flexShrink={0} fg={theme.textSoft} attributes={selected ? TextAttributes.BOLD : 0} wrapMode="none">
      <span fg={outcome.color}>{`${outcome.mark} `}</span>{truncate(outcome.label, (columns ?? 14) - 3)}
    </text>
  )
}

export function runPreview(note: string) {
  if (/^heartbeat because HEARTBEAT\.md has no instructions\b/i.test(note)) return "No heartbeat instructions"
  if (/^tieroffslot:\s*[1-9]\d*\b/i.test(note)) return "Outside scheduled cadence"
  if (/^duplicatescheduledoccurrence:\s*[1-9]\d*\b/i.test(note)) return "Duplicate scheduled run"
  if (/^feed pulse run admitted:/i.test(note)) return "Feed run accepted"
  const site = /^paused because site:([\w.-]+) needs an action\b/i.exec(note)
  if (site) return `Needs action on ${site[1]}`
  return note
}

export function TaskHistory({ task, runs, columns }: { task: Task; runs: TaskRun[]; columns: number }) {
  const stacked = columns < 54
  const times = runs.map((r) => when(r.scheduled) || "Unknown")
  const timeWidth = Math.min(23, Math.max(7, ...times.map(width)) + 2)
  const outcomeWidth = 14
  const groups: { start: number; end: number; outcome: ReturnType<typeof runOutcome> }[] = []
  runs.forEach((r, i) => {
    const outcome = runOutcome(r)
    const last = groups.at(-1)
    if (last?.outcome.label === outcome.label && last.outcome.note === outcome.note) last.end = i + 1
    else groups.push({ start: i, end: i + 1, outcome })
  })
  const shared = runs.length > 1 && groups.length === 1 ? groups[0]!.outcome : null
  const latest = groups[0]?.outcome
  const state = task.enabled !== false && task.next_run ? ["Next run", when(task.next_run)] : ["Status", taskState(task)]
  const meta = [["Schedule", scheduleLine(task) || "Not set"], state]
  if (task.mode && task.mode !== "task") meta.push(["Kind", task.mode])
  const days: { day: string; times: string[] }[] = []
  if (shared) {
    const now = Date.now()
    for (const run of runs) {
      const raw = run.scheduled
      const ms = parseDate(raw)
      const day = ms === null ? "Date unknown" : dayLabel(ms, now)
      const time = ms === null ? raw || "Unknown" : /\d{2}:\d{2}/.test(raw ?? "") ? clock(ms) : "Time unknown"
      const last = days.at(-1)
      if (last?.day === day) last.times.push(time)
      else days.push({ day, times: [time] })
    }
  }
  return (
    <box flexDirection="column">
      {latest ? (
        <box flexDirection="column" border={["left"]} borderColor={latest.color} paddingX={1} marginBottom={1}>
          <text fg={latest.color} attributes={TextAttributes.BOLD}>
            {shared ? `${latest.label} · all ${runs.length} runs` : `Latest run · ${latest.label}`}
          </text>
          {shared?.note ? <text fg={theme.textSoft} wrapMode="word">{shared.note}</text> : null}
        </box>
      ) : null}
      <box flexDirection="row" flexWrap="wrap" columnGap={3}>
        {meta.map(([label, value]) => <text key={label} fg={theme.textSoft} wrapMode="word"><span fg={theme.text} attributes={TextAttributes.BOLD}>{`${label}: `}</span>{value}</text>)}
      </box>
      <text fg={theme.text} attributes={TextAttributes.BOLD} marginTop={1} marginBottom={1}>
        {`${shared ? "Run times" : "Recent runs"} · ${runs.length}`}
        {shared ? <span fg={theme.textFaint} attributes={0}>{"  ·  Newest first"}</span> : null}
      </text>
      {days.map(({ day, times }, i) => {
        const cell = Math.min(columns, Math.max(...times.map(width)) + 2)
        const perRow = Math.max(1, Math.min(5, Math.floor(columns / cell)))
        const grid = Math.ceil(times.length / Math.ceil(times.length / perRow))
        return (
          <box key={`${day}-${i}`} flexDirection="column" marginBottom={1}>
            <text fg={theme.textMuted} attributes={TextAttributes.BOLD}>{day}</text>
            <box flexDirection="row" flexWrap="wrap" width={grid * cell}>
              {times.map((time, j) => (
                <text key={j} fg={theme.textSoft} flexShrink={0} width={cell} wrapMode="none">{truncate(time, cell - 2)}</text>
              ))}
            </box>
          </box>
        )
      })}
      {!shared && runs.length > 0 && !stacked ? (
        <box flexDirection="row" border={["bottom"]} borderColor={theme.divider}>
          <text fg={theme.textFaint} width={timeWidth}>Time</text>
          <text fg={theme.textFaint} width={outcomeWidth}>Outcome</text>
          <text fg={theme.textFaint}>Details</text>
        </box>
      ) : null}
      {!shared && groups.map(({ start, end, outcome }) => (
        <box key={runs[start]!.run_id} flexDirection={stacked ? "column" : "row"} marginTop={start > 0 && stacked ? 1 : 0}>
          <box flexDirection="column" flexShrink={0}>
            {times.slice(start, end).map((time, i) => (
              <box key={runs[start + i]!.run_id} flexDirection="row">
                <text fg={theme.textSoft} width={timeWidth} wrapMode="none">{truncate(time, timeWidth - 1)}</text>
                <OutcomeLabel outcome={outcome} columns={outcomeWidth} />
              </box>
            ))}
          </box>
          <box flexDirection="column" flexGrow={1} flexShrink={1} minWidth={0}
            {...(end - start > 1 ? { border: ["left"] as const, borderColor: theme.divider, paddingLeft: 1 } : {})}>
            {end - start > 1 ? <text fg={theme.textSoft} attributes={TextAttributes.BOLD}>{`Shared details · ${end - start} runs`}</text> : null}
            <text fg={theme.textMuted} wrapMode="word">{outcome.note || "—"}</text>
          </box>
        </box>
      ))}
      {!runs.length ? <text fg={theme.textMuted}>No runs yet.</text> : null}
    </box>
  )
}

// Panel width from which Mail shows the open thread beside the list.
export const MAIL_SPLIT = 80

export const PANEL_HINTS: Record<Exclude<View, "chat">, [string, string][]> = {
  feed: [["↵", "Read"], ["l", "Like"], ["h", "Love"], ["d", "See less"]],
  goals: [["↵", "Details"]],
  ideas: [["↵", "Details"], ["x", "Ask Muse"]],
  tasks: [["↵", "Details"]],
  mail: [["↵", "Open thread"], ["Esc", "Close"]],
  files: [["↵", "Download"]],
}

const OFF_HINT: Partial<Record<Exclude<View, "chat">, string>> = {
  mail: "Your Muse doesn't have its own inbox yet.",
}

const EMPTY: Record<Exclude<View, "chat">, string> = {
  feed: "Your feed is empty. Your Muse writes new editions through the day.",
  goals: "No goals yet. Tell your Muse what you're working toward.",
  ideas: "No idea cards right now.",
  tasks: "No scheduled tasks. Ask your Muse to remind you of something.",
  mail: "No Muse Mail yet.",
  files: "No files in this chat yet. Ask your Muse to make an image.",
}

function Card(props: { selected: boolean; id: string; children: ReactNode; onClick?: () => void; accent?: string; dense?: boolean }) {
  return (
    <box
      id={props.id}
      border={["left"]}
      borderColor={props.selected ? (props.accent ?? theme.metaBlue) : theme.bg}
      backgroundColor={props.selected ? theme.selection : undefined}
      paddingX={1}
      flexDirection="column"
      marginBottom={props.dense ? 0 : 1}
      onMouseDown={props.onClick}
      flexShrink={0}
    >
      {props.children}
    </box>
  )
}

function SectionTitle(props: { text: string; count?: number }) {
  const table = props.count !== undefined
  return (
    <box height={1} marginTop={1} flexShrink={0} flexDirection="row" paddingLeft={table ? 2 : 0} gap={2} alignItems="center">
      <text fg={table ? theme.text : theme.textMuted} attributes={TextAttributes.BOLD} selectable={false}>
        {props.text}
      </text>
      {table ? <text fg={theme.metadata} selectable={false}>{String(props.count)}</text> : null}
    </box>
  )
}

function Row(props: { item: PanelItem; i: number; selected: boolean; width: number; timeWidth: number; sectionCount?: number }) {
  const { ctl } = useApp()
  const { item, i, selected } = props
  const id = `row-${i}`
  const w = Math.max(20, props.width - 6)
  const select = () => ctl.store.set((s) => ({ selected: { ...s.selected, [s.view]: i } }))
  switch (item.kind) {
    case "feed": {
      const u = item.v
      const r = u.reaction === "love" ? "♥ loved" : u.reaction === "like" ? "▲ liked" : u.reaction === "dislike" ? "▼ less" : ""
      return (
        <Card id={id} selected={selected} onClick={select}>
          <text fg="#FFFFFF" attributes={TextAttributes.BOLD} wrapMode="word">
            {`${u.emoji ? `${u.emoji} ` : ""}${u.title || "Untitled"}`}
          </text>
          {u.summary ? (
            <text fg={theme.textSoft} wrapMode="word">
              {selected ? oneLine(u.summary) : truncate(oneLine(u.summary), w * 2 - 4)}
            </text>
          ) : null}
          <box flexDirection="row">
            <text fg={theme.textFaint}>{feedMeta(u)}</text>
            <box flexGrow={1} />
            <text fg={u.reaction === "love" ? theme.pink : theme.link}>{r}</text>
          </box>
        </Card>
      )
    }
    case "goal": {
      const g = item.v
      return (
        <Card id={id} selected={selected} onClick={select}>
          <box flexDirection="row">
            <text fg={statusColor(g.status)}>{"● "}</text>
            <text fg="#FFFFFF" attributes={TextAttributes.BOLD} wrapMode="word" flexShrink={1}>
              {g.title}
            </text>
            <box flexGrow={1} />
            <text fg={statusColor(g.status)}>{(g.status ?? "").replace(/_/g, " ")}</text>
          </box>
          {g.subtitle ? (
            <text fg={theme.textSoft} wrapMode="word">
              {g.subtitle}
            </text>
          ) : null}
        </Card>
      )
    }
    case "idea": {
      const v = item.v
      return (
        <box flexDirection="column" flexShrink={0}>
          {item.first ? <SectionTitle text={item.section} /> : null}
          <Card id={id} selected={selected} onClick={select} accent={theme.purple}>
            <text wrapMode="word">
              <span fg={gradientAt((i % 6) / 6)}>{"✦ "}</span>
              <span fg="#FFFFFF">{v.title}</span>
            </text>
            {v.summary ? (
              <text fg={theme.textSoft} wrapMode="word">
                {selected ? oneLine(v.summary) : truncate(oneLine(v.summary), w * 2 - 4)}
              </text>
            ) : null}
          </Card>
        </box>
      )
    }
    case "task": {
      const t = item.v
      const enabled = t.enabled !== false
      const state = enabled ? "Enabled" : taskState(t) === "done" ? "Done" : "Paused"
      const next = enabled && t.next_run ? when(t.next_run) : ""
      const columns = w >= 82
      const stateWidth = 10
      const nextWidth = Math.max(20, Math.floor(w * 0.20))
      const nextLabel = truncate(next || "—", nextWidth - 2)
      const scheduleWidth = Math.min(44, Math.floor(w * 0.35))
      const titleWidth = w - (columns ? stateWidth + nextWidth + scheduleWidth : state.length + 2)
      return (
        <box flexDirection="column" flexShrink={0}>
          {i === 0 ? <SectionTitle text="Scheduled" count={props.sectionCount} /> : null}
          {i === 0 && columns ? (
            <box flexDirection="row" height={2} border={["bottom"]} borderColor={theme.divider} paddingLeft={2} paddingRight={1}>
              <text fg={theme.textSoft} flexGrow={1}>Task</text>
              <text fg={theme.textSoft} width={scheduleWidth}>Cadence</text>
              <text fg={theme.textSoft} width={nextWidth}>{"Next run".padStart(nextWidth - 2)}</text>
              <text fg={theme.textSoft} width={stateWidth}>State</text>
            </box>
          ) : null}
          <Card id={id} selected={selected} onClick={select} dense={columns}>
            <box flexDirection="row">
              <text fg={enabled ? theme.text : theme.textSoft} attributes={selected ? TextAttributes.BOLD : 0} flexGrow={1} flexShrink={1} wrapMode="none">
                {truncate(taskName(t), titleWidth - 2)}
              </text>
              {columns ? <text fg={theme.textFaint} width={scheduleWidth} flexShrink={0} wrapMode="none">{truncate(scheduleLine(t) || "—", scheduleWidth - 2)}</text> : null}
              {columns ? <text fg={theme.textSoft} width={nextWidth} flexShrink={0} wrapMode="none">{nextLabel.padStart(nextWidth - 2 + nextLabel.length - width(nextLabel))}</text> : null}
              <text fg={state === "Paused" ? theme.yellow : theme.textMuted} flexShrink={0} width={columns ? stateWidth : undefined} wrapMode="none">
                {columns ? state : `  ${state}`}
              </text>
            </box>
            {!columns && (t.schedule || next) ? <text fg={theme.textFaint} wrapMode="word">{[scheduleLine(t), next && `Next: ${next}`].filter(Boolean).join(" · ")}</text> : null}
          </Card>
        </box>
      )
    }
    case "run": {
      const r = item.v
      const outcome = runOutcome(r)
      const detailed = w >= 72
      const time = when(r.scheduled) || "—"
      const note = outcome.note ? runPreview(outcome.note) : ""
      const dateWidth = props.timeWidth
      const taskWidth = Math.min(45, Math.floor(w * 0.35))
      const outcomeWidth = 14
      return (
        <box flexDirection="column" flexShrink={0}>
          {item.first ? <SectionTitle text="Recent runs" count={props.sectionCount} /> : null}
          {item.first && detailed ? (
            <box flexDirection="row" paddingLeft={2} height={2} border={["bottom"]} borderColor={theme.divider}>
              <text width={dateWidth} fg={theme.textSoft}>Time</text>
              <text width={taskWidth} fg={theme.textSoft}>Task</text>
              <text width={outcomeWidth} fg={theme.textSoft}>Outcome</text>
              <text fg={theme.textSoft}>Summary</text>
            </box>
          ) : null}
          <Card id={id} selected={selected} onClick={select} dense>
            <box flexDirection="row" gap={detailed ? 0 : 1}>
              {detailed ? <text fg={theme.textMuted} width={dateWidth} flexShrink={0}>{truncate(time, dateWidth - 2)}</text> : null}
              <text fg={theme.text} width={detailed ? taskWidth : undefined} flexGrow={detailed ? 0 : 1} flexShrink={detailed ? 0 : 1} wrapMode={detailed ? "none" : "word"}>
                {detailed ? truncate(item.task || "Untitled task", taskWidth - 2) : item.task || "Untitled task"}
              </text>
              <OutcomeLabel outcome={outcome} columns={detailed ? outcomeWidth : undefined} selected={selected} />
              {detailed && note ? <text flexShrink={1} fg={theme.textMuted} wrapMode="none">{truncateTitle(note, w - dateWidth - taskWidth - outcomeWidth)}</text> : null}
            </box>
            {!detailed ? <text fg={theme.textMuted} wrapMode="word">{note ? `${time}  ·  ${note}` : time}</text> : null}
          </Card>
        </box>
      )
    }
    case "thread": {
      const t = item.v
      const date = when(t.last_date, Date.now(), true)
      return (
        <Card id={id} selected={selected} onClick={() => (select(), ctl.openMailThread(t.id))}>
          <box flexDirection="row">
            <text fg="#FFFFFF" attributes={TextAttributes.BOLD} flexShrink={1}>
              {truncate(t.subject || "(no subject)", w - date.length - 6)}
            </text>
            <box flexGrow={1} />
            <text fg={theme.textFaint}>{date}</text>
          </box>
          <text fg={theme.textMuted}>{truncate(`${t.last_from ?? ""}${t.messages ? `  ·  ${plural(t.messages, "message")}` : ""}`, w)}</text>
          {t.preview ? <text fg={theme.textSoft}>{truncate(oneLine(t.preview), w)}</text> : null}
        </Card>
      )
    }
    case "file": {
      const f = item.v
      const kind = (f.kind ?? "file").replace(/s$/, "")
      const name = f.label || fileName(f.path)
      const size = bytes(f.byte_len)
      const compact = w < 56
      return (
        <Card id={id} selected={selected} onClick={() => (select(), ctl.download(f.path))} dense={!compact}>
          <box flexDirection="row" gap={1}>
            <text fg={theme.link} flexShrink={0}>{kind === "image" ? "▣" : kind === "video" ? "▶" : "▤"}</text>
            <text fg={theme.text} attributes={selected ? TextAttributes.BOLD : 0} flexGrow={1} flexShrink={1} wrapMode={compact ? "word" : "none"}>
              {compact ? name : truncate(name, w - 24)}
            </text>
            {!compact ? <text fg={theme.textMuted} width={18} flexShrink={0}>{`${truncate(kind, 8).padEnd(8)} ${size.padStart(8)}`}</text> : null}
          </box>
          {compact ? <text fg={theme.textMuted} paddingLeft={2}>{size ? `${kind}  ·  ${size}` : kind}</text> : null}
        </Card>
      )
    }
  }
}

function MailThreadPane() {
  const t = useS((s) => s.mailThread)
  const tick = useTick(80, t.status === "loading")
  const style = useSyntaxStyle()
  if (t.status === "idle") {
    return (
      <box flexGrow={1} alignItems="center" justifyContent="center">
        <text fg={theme.textFaint}>Select a thread and press ↵</text>
      </box>
    )
  }
  if (t.status === "loading") return <text fg={theme.textMuted}>{`${spinner(tick)} opening thread`}</text>
  if (t.status === "error") return <text fg={theme.red}>{t.error}</text>
  return (
    <scrollbox flexGrow={1} flexBasis={0} minHeight={0}>
      {(t.data ?? []).map((m) => (
        <box key={m.id} flexDirection="column" marginBottom={1} border={["left"]} borderColor={m.direction === "outbound" ? theme.metaBlue : theme.divider} paddingLeft={1}>
          <text fg="#FFFFFF" attributes={TextAttributes.BOLD}>
            {m.subject || "(no subject)"}
          </text>
          <text fg={theme.textMuted}>{`${m.from ?? ""}  ·  ${when(m.date)}`}</text>
          <markdown content={(m.text || "").slice(0, 6000)} syntaxStyle={style} conceal fg={theme.textSoft} />
          {m.attachments?.length ? (
            <text fg={theme.link}>{m.attachments.map((a) => `⎘ ${a.filename ?? `attachment ${a.index}`}`).join("   ")}</text>
          ) : null}
        </box>
      ))}
    </scrollbox>
  )
}

export function Panel(props: { view: Exclude<View, "chat">; width: number }) {
  const { view } = props
  const { store } = useApp()
  const state = useS((s) => s[view])
  const focused = useS((s) => s.focus === "list" && !s.overlay)
  const items = useMemo(() => panelItems(store.get(), view), [state, view])
  const stored = useS((s) => s.selected[view])
  const tick = useTick(80, state.status === "loading")
  const scroll = useRef<ScrollBoxRenderable>(null)
  const meta = VIEWS.find((v) => v.id === view)!
  const mailbox = useS((s) => s.mail.data?.mailbox)
  const split = view === "mail" && props.width >= MAIL_SPLIT
  const count = items.length
  const index = Math.min(stored, Math.max(0, count - 1))
  const timeWidth = Math.min(23, Math.max(7, ...items.map((it) => it.kind === "run" ? width(when(it.v.scheduled)) : 0)) + 2)
  const scheduled = view === "tasks" ? items.filter((it) => it.kind === "task").length : 0
  const position = !count ? "" : view !== "tasks" ? `${index + 1} of ${count}` : index < scheduled
    ? `Task ${index + 1} of ${scheduled}`
    : `Run ${index - scheduled + 1} of ${count - scheduled}`

  useEffect(() => {
    scroll.current?.scrollChildIntoView(`row-${index}`)
  }, [index, items.length, view])

  const listWidth = split ? Math.floor(props.width * 0.48) : props.width
  const sub =
    view === "mail" && mailbox
      ? String(mailbox.address ?? mailbox.email ?? mailbox.email_address ?? "")
      : meta.hint

  return (
    <box flexDirection="column" flexGrow={1} paddingX={2} paddingTop={1} backgroundColor={theme.bg}>
      <box flexDirection="row" height={1} flexShrink={0}>
        <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={0}>{meta.label}</text>
        {props.width >= 52 ? <text fg={theme.textMuted} marginLeft={2} wrapMode="none" flexShrink={1}>{truncate(sub, props.width - 26)}</text> : null}
        <box flexGrow={1} />
        <text fg={theme.textFaint} flexShrink={0}>
          {state.status === "loading" ? `${spinner(tick)} refreshing` : position}
        </text>
      </box>
      <box height={1} flexShrink={0} />
      {state.status === "error" && state.off ? (
        <box flexGrow={1} alignItems="center" justifyContent="center" flexDirection="column" gap={1}>
          <text fg={theme.textSoft}>{`${meta.icon}  ${meta.label} isn't turned on for this account`}</text>
          <text fg={theme.textMuted} wrapMode="word">{OFF_HINT[view] ?? state.error}</text>
        </box>
      ) : state.status === "error" ? (
        <box border borderStyle="rounded" borderColor={theme.red} padding={1} flexShrink={0}>
          <text fg={theme.text} wrapMode="word">
            {`Couldn't load ${meta.label.toLowerCase()}: ${state.error}  ·  press r to retry`}
          </text>
        </box>
      ) : null}
      {state.status === "loading" && !count ? (
        <text fg={theme.textMuted}>{`${spinner(tick)} loading ${meta.label.toLowerCase()}…`}</text>
      ) : null}
      {state.status === "ready" && !count ? (
        <box flexGrow={1} alignItems="center" justifyContent="center">
          <text fg={theme.textMuted}>{EMPTY[view]}</text>
        </box>
      ) : null}
      <box flexDirection="row" flexGrow={state.off ? 0 : 1} gap={2} minHeight={0} visible={!state.off}>
        <scrollbox ref={scroll} width={split ? listWidth : undefined} flexGrow={split ? 0 : 1} flexBasis={split ? undefined : 0} minHeight={0} verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.bg } }}>
          {items.map((it, i) => (
            <Row key={`${it.kind}-${(it.v as any).id ?? (it.v as any).run_id ?? (it.v as any).path ?? i}`} item={it} i={i} selected={focused && i === index} width={listWidth} timeWidth={timeWidth} sectionCount={it.kind === "task" ? scheduled : it.kind === "run" ? count - scheduled : undefined} />
          ))}
        </scrollbox>
        {split ? (
          <box flexGrow={1} flexDirection="column" minHeight={0}>
            <MailThreadPane />
          </box>
        ) : null}
      </box>
    </box>
  )
}

// A readable markdown rendering of an arbitrary server object.
export function feedMeta(u: FeedUnit): string {
  return [when(u.date, Date.now(), true), u.edition, u.category, u.source && `via ${u.source}`].filter(Boolean).join(" · ")
}

export function feedDetail(u: FeedUnit): string {
  return join([u.kicker && `_${u.kicker}_`, u.summary || "_No summary._", u.why && `**Why you're seeing this** · ${oneLine(u.why)}`])
}

const words = (s?: string | null) => (s ? s.replace(/_/g, " ") : "")
const line = (label: string, v?: string | null) => (v ? `**${label}** · ${v}` : "")
const join = (parts: (string | false | null | undefined)[]) => parts.filter(Boolean).join("\n\n")

// goals.get answers {goal, updates, associations, briefings}; anything else falls back to a dump.
export function goalDetail(d: any): string {
  const g = d?.goal
  if (!g || typeof g !== "object") return toMarkdown(d)
  const updates = (Array.isArray(d.updates) ? d.updates : []).slice(0, 8).map((u: any) => {
    const date = when(u.effective_at || u.created_at, Date.now(), true)
    const text = oneLine(u.summary || u.description || "")
    return `- ${date ? `**${date}** · ` : ""}${u.title || ""}${text && text !== u.title ? ` — ${text}` : ""}`
  })
  const links = (Array.isArray(d.associations) ? d.associations : [])
    .map((a: any) => {
      let title: string = a?.details?.title || ""
      // A task link's title can be its file name ("…@2026-10-23T10:39:00.md"); its id reads better.
      if ((/\.md$|@\d{4}-/.test(title) || !title) && a?.details?.id) {
        const id = String(a.details.id).replace(/[-_]+/g, " ").trim()
        title = id.charAt(0).toUpperCase() + id.slice(1)
      }
      if (!title) return ""
      const kind = a.association_type === "cron" ? "Task" : a.association_type === "space" ? "Space" : words(a.association_type)
      return `- ${kind ? `${kind[0]!.toUpperCase()}${kind.slice(1)}: ` : ""}${title}`
    })
    .filter(Boolean)
  return join([
    [line("Status", [words(g.status), words(g.momentum_status || g.momentum)].filter(Boolean).join(" · ")), line("Last activity", when(g.last_activity_at || g.updated_at, Date.now(), true)), line("Started", when(g.created_at, Date.now(), true))].filter(Boolean).join("\n"),
    g.summary && `_${oneLine(g.summary)}_`,
    g.description && g.description !== g.summary && g.description,
    updates.length > 0 && `### Updates\n\n${updates.join("\n")}`,
    links.length > 0 && `### Linked\n\n${links.join("\n")}`,
  ])
}

// api.idea-cards.detail answers {card: {...}}.
export function ideaDetail(d: any): string {
  const c = d?.card
  if (!c || typeof c !== "object") return toMarkdown(d)
  const content = c.content ?? {}
  const items = (Array.isArray(c.items) ? c.items : [])
    .map((x: any) => {
      const t = x?.content?.title || x?.title
      const s = oneLine(x?.content?.summary || x?.summary || "")
      return t ? `- **${t}**${s ? ` — ${s}` : ""}` : ""
    })
    .filter(Boolean)
  const badge = c.presentation?.display_badge?.text
  return join([
    [c.primaryLabel, badge].filter(Boolean).join(" · ") && `_${[c.primaryLabel, badge].filter(Boolean).join(" · ")}_`,
    c.summary || content.summary,
    line("What your Muse would do", content.buildSummary),
    line("Before it can", c.prerequisiteNotes),
    items.length > 0 && `### Includes\n\n${items.join("\n")}`,
  ])
}

export function toMarkdown(o: any, depth = 0): string {
  if (o == null) return ""
  if (typeof o !== "object") return String(o)
  if (Array.isArray(o)) {
    return o
      .map((x) => {
        if (x && typeof x === "object") {
          const label = x.title || x.name || x.text || x.label || x.description
          const rest = toMarkdown(omit(x, ["title", "name", "text", "label"]), depth + 1)
          return `- ${label ? `**${oneLine(String(label))}**` : ""}${rest ? `\n${indent(rest)}` : ""}`
        }
        return `- ${x}`
      })
      .join("\n")
  }
  const lines: string[] = []
  for (const [k, v] of Object.entries(o)) {
    if (v == null || v === "" || (Array.isArray(v) && !v.length)) continue
    if (/(^id$|_id$|Id$|_ms$|_utc$|^seq$|^etag$|^version$)/.test(k) && depth > 0) continue
    if (/(^id$|_id$|Id$)/.test(k)) continue
    const label = k.replace(/[_-]+/g, " ").replace(/([a-z])([A-Z])/g, "$1 $2")
    const name = label.charAt(0).toUpperCase() + label.slice(1)
    if (typeof v === "object") {
      const inner = toMarkdown(v, depth + 1)
      if (inner) lines.push(depth === 0 ? `### ${name}\n${inner}` : `**${name}:**\n${inner}`)
    } else if (typeof v === "string" && v.length > 80) {
      lines.push(depth === 0 ? `### ${name}\n${v}` : `**${name}:** ${v}`)
    } else {
      lines.push(`**${name}:** ${v}`)
    }
  }
  return lines.join(depth === 0 ? "\n\n" : "\n")
}

function omit(o: any, keys: string[]) {
  const c = { ...o }
  for (const k of keys) delete c[k]
  return c
}

function indent(s: string) {
  return s
    .split("\n")
    .map((l) => "  " + l)
    .join("\n")
}
