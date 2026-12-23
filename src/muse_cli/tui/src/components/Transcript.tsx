import { TextAttributes, type ScrollBoxRenderable } from "@opentui/core"
import { forwardRef, memo, useEffect, useMemo, useRef, useState } from "react"
import { useApp, useRenderBlock, useS, useSyntaxStyle, useTick } from "../context"
import { bytes, clock, dayLabel, fileName, host, quotePreview, truncate } from "../format"
import type { Card, Choice, FileRef, Message } from "../protocol"
import type { Pending } from "../store"
import { gradientAt, gradientWave, theme } from "../theme"
import { GradientText, spinner } from "./common"

const FILE_BADGE: Record<string, string> = { image: "IMG", video: "VID", audio: "AUD", document: "DOC", link: "URL" }

function FileChips(props: { files: FileRef[]; hasText: boolean }) {
  const { ctl } = useApp()
  if (!props.files?.length) return null
  return (
    <box flexDirection="column" gap={1} paddingLeft={2} marginTop={props.hasText ? 1 : 0}>
      {props.files.map((f) => {
        const kind = (f.kind ?? "file").replace(/s$/, "")
        const label = f.label || fileName(f.path)
        const badge = ` ${FILE_BADGE[kind] ?? "FILE"} `
        const size = f.byte_len ? `${bytes(f.byte_len)}  ·  ` : ""
        return (
          <box
            key={f.path}
            flexDirection="row"
            gap={1}
            onMouseDown={() => ctl.download(f.path, f.byte_len)}
          >
            <text fg={theme.textSoft} bg={theme.card} flexShrink={0} selectable={false}>
              {badge}
            </text>
            <box flexDirection="column" minWidth={0} flexShrink={1}>
              <text fg={theme.text} selectable={false} wrapMode="word">{label}</text>
              <text fg={theme.textMuted} selectable={false} wrapMode="word">
                {size}<span fg={theme.link}>↓ Download</span>
              </text>
            </box>
          </box>
        )
      })}
    </box>
  )
}

const CARD_ICON: Record<string, string> = {
  external_link: "↗",
  internal_link_action_card: "⚙",
  space_build_completed: "✦",
  browser_task: "◎",
}

const STATUS: Record<string, [string, string]> = {
  completed: ["✓ done", theme.green],
  failed: ["✕ failed", theme.red],
  stopped: ["■ stopped", theme.textMuted],
}

function WidgetCard(props: { card: Card; flush?: boolean }) {
  const { ctl } = useApp()
  const c = props.card
  const [label, color] = c.status ? (STATUS[c.status] ?? [`● ${c.status}`, theme.yellow]) : ["", theme.textMuted]
  const where = c.url ? host(c.url) : c.kind === "internal_link_action_card" ? "Finish this in the Muse app" : null
  return (
    <box flexDirection="row" paddingLeft={2} marginTop={props.flush ? 0 : 1}>
      <box
        border
        borderStyle="rounded"
        borderColor={theme.divider}
        paddingX={1}
        flexDirection="column"
        flexShrink={1}
        onMouseDown={c.url ? () => ctl.openUrl(c.url!) : undefined}
      >
        <text selectable={false} wrapMode="word">
          <span fg={c.kind === "browser_task" ? theme.purple : theme.link}>{`${CARD_ICON[c.kind] ?? "▤"} `}</span>
          <span fg="#FFFFFF">{c.title}</span>
          {label ? <span fg={color}>{`  ${label}`}</span> : null}
        </text>
        {c.subtitle ? (
          <text fg={theme.textMuted} wrapMode="word">
            {truncate(c.subtitle, 240)}
          </text>
        ) : null}
        {where ? (
          <text fg={c.url ? theme.link : theme.textFaint} selectable={false}>
            {c.url ? `${where}  ↗` : where}
          </text>
        ) : null}
      </box>
    </box>
  )
}
function Choices(props: { choices?: Choice[] }) {
  const { ctl } = useApp()
  const [picked, setPicked] = useState<Record<string, string>>({})
  if (!props.choices?.length) return null
  return (
    <>
      {props.choices.map((c) => {
        const chosen = c.selected ?? picked[c.id] ?? null
        return (
          <box key={c.id} flexDirection="row" flexWrap="wrap" gap={1} paddingLeft={2} marginTop={1}>
            {c.options.map((o, i) => {
              const mine = chosen === o
              return (
                <box
                  key={i}
                  border
                  borderStyle="rounded"
                  borderColor={mine ? theme.metaBlue : theme.divider}
                  backgroundColor={mine ? theme.card : undefined}
                  paddingX={1}
                  onMouseDown={
                    chosen
                      ? undefined
                      : () => {
                          setPicked((p) => ({ ...p, [c.id]: o }))
                          ctl.send(o)
                        }
                  }
                >
                  <text selectable={false}>
                    <span fg={mine ? theme.link : chosen ? theme.textFaint : gradientAt(i / Math.max(1, c.options.length))}>{mine ? "✓ " : "↳ "}</span>
                    <span fg={mine ? "#FFFFFF" : chosen ? theme.textFaint : theme.text}>{o}</span>
                  </text>
                </box>
              )
            })}
          </box>
        )
      })}
    </>
  )
}

// Reveals streamed text at a pace that catches up with the backlog, so a
// reply that arrives in bursts still reads like smooth typing.
function useTypewriter(target: string, active: boolean): string {
  const [shown, setShown] = useState(active ? "" : target)
  const ref = useRef(shown)
  useEffect(() => {
    if (!active) {
      ref.current = target
      setShown(target)
      return
    }
    if (!target.startsWith(ref.current)) {
      ref.current = target.slice(0, Math.min(ref.current.length, target.length))
    }
    const id = setInterval(() => {
      const cur = ref.current
      if (cur.length >= target.length) return
      const backlog = target.length - cur.length
      const step = Math.max(2, Math.ceil(backlog / 8))
      ref.current = target.slice(0, cur.length + step)
      setShown(ref.current)
    }, 33)
    return () => clearInterval(id)
  }, [target, active])
  return shown
}

// A reply's target, shown above its bubble. `who` is the quoted speaker.
type Quoted = { who: string; text: string }

function QuotedPreview({ q }: { q: Quoted }) {
  return (
    <box flexDirection="row" height={1} paddingLeft={2}>
      <text fg={theme.metaBlue} flexShrink={0} selectable={false}>▏</text>
      <text fg={theme.textMuted} wrapMode="none" flexShrink={1} selectable={false}>
        {` ${q.who}: ${q.text}`}
      </text>
    </box>
  )
}

// cont: a widget right after another assistant message joins it instead of
// starting a new "◆ Muse" block.
const AssistantMessage = memo(function AssistantMessage(props: { m: Message; streaming?: boolean; id?: string; cont?: boolean; quote?: Quoted | null }) {
  const style = useSyntaxStyle()
  const renderBlock = useRenderBlock()
  const { m } = props
  const text = useTypewriter(m.text, !!props.streaming)
  const tick = useTick(80, !!props.streaming)
  return (
    <box id={props.id} flexDirection="column" marginBottom={1} marginTop={props.cont ? -1 : 0} paddingRight={2}>
      {props.quote ? <QuotedPreview q={props.quote} /> : null}
      {props.cont ? null : (
        <box flexDirection="row" height={1}>
          {props.streaming ? <GradientText text="◆ Muse" bold phase={tick / 25} wave /> : <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false}>◆ Muse</text>}
          <text fg={theme.metadata} selectable={false}>
            {`  ·  ${clock(m.at_ms)}`}
            {m.push ? "  · update" : ""}
          </text>
        </box>
      )}
      {text ? (
        <box paddingLeft={2}>
          <markdown content={text} syntaxStyle={style} renderBlock={renderBlock} conceal streaming={!!props.streaming} fg={theme.text} />
        </box>
      ) : null}
      <FileChips files={m.files} hasText={!!text || !!props.cont} />
      {m.card ? <WidgetCard card={m.card} flush={!text && !props.cont && !m.files?.length} /> : null}
      {props.streaming ? null : <Choices choices={m.choices} />}
    </box>
  )
})

const UserMessage = memo(function UserMessage(props: { text: string; at_ms: number; state?: "sending" | "failed"; onRetry?: () => void; id?: string; files?: FileRef[]; quote?: Quoted | null }) {
  const failed = props.state === "failed"
  return (
    <box id={props.id} flexDirection="column" marginBottom={1} backgroundColor={failed ? "#40232D" : theme.surface} paddingRight={1} onMouseDown={props.onRetry}>
      {props.quote ? <QuotedPreview q={props.quote} /> : null}
      <text fg={failed ? theme.red : props.state ? theme.textSoft : theme.metadata} selectable={false} paddingLeft={2}>
        <span fg={theme.text} attributes={TextAttributes.BOLD}>You</span>
        {failed ? "  ·  Not sent · click to retry" : props.state === "sending" ? "  ·  Sending…" : `  ·  ${clock(props.at_ms)}`}
      </text>
      {props.text ? <text fg={theme.text} wrapMode="word" paddingLeft={2}>{props.text}</text> : null}
      {props.files?.length ? <FileChips files={props.files} hasText={!!props.text} /> : null}
    </box>
  )
})

function Thinking(props: { since: number }) {
  const tick = useTick(70)
  const secs = Math.max(0, Math.floor((Date.now() - props.since) / 1000))
  const t = tick / 28
  const word = "Muse is thinking"
  return (
    <box flexDirection="row" height={1} marginBottom={1}>
      <text selectable={false}>
        <span fg={gradientWave(t)}>{spinner(tick)}</span>
        <span> </span>
        {[...word].map((ch, i) => (
          <span key={i} fg={gradientWave(t - i * 0.035)}>
            {ch}
          </span>
        ))}
        <span fg={theme.textFaint}>{secs >= 3 ? `  ${secs}s` : ""}</span>
      </text>
    </box>
  )
}

function DaySep(props: { label: string }) {
  return (
    <box flexDirection="row" height={1} marginBottom={1} paddingLeft={2} alignItems="center" gap={2}>
      <text fg={theme.metadata} selectable={false} flexShrink={0}>{props.label}</text>
      <box flexGrow={1} height={1} border={["bottom"]} borderColor={theme.divider} />
    </box>
  )
}

const SUGGESTIONS = [
  "What's on my plate today?",
  "What did I miss while I was away?",
  "Help me plan the week ahead",
  "Give me three ideas for this weekend",
]

function Welcome(props: { title: string; main: boolean }) {
  const { ctl } = useApp()
  return (
    <box flexDirection="column" alignItems="center" paddingTop={2} gap={1}>
      <GradientText text={props.main ? "Hi, I'm your Muse." : `“${props.title}”`} bold />
      <text fg={theme.textMuted}>{props.main ? "Ask me anything, or try one of these:" : "A fresh side chat. Try one of these:"}</text>
      <box flexDirection="column" gap={0} marginTop={1}>
        {SUGGESTIONS.map((s, i) => (
          <box key={s} onMouseDown={() => ctl.send(s)} paddingX={2} border borderStyle="rounded" borderColor={theme.divider}>
            <text selectable={false}>
              <span fg={gradientAt(i / SUGGESTIONS.length)}>{"✦ "}</span>
              <span fg={theme.text}>{s}</span>
            </text>
          </box>
        ))}
      </box>
    </box>
  )
}

function Skeleton() {
  const tick = useTick(60)
  const rows = [46, 70, 58, 0, 30, 64, 52]
  return (
    <box flexDirection="column" paddingTop={1} gap={0}>
      {rows.map((w, i) =>
        w === 0 ? (
          <box key={i} height={1} />
        ) : (
          <text key={i} selectable={false}>
            {[...Array(Math.floor(w / 2))].map((_, j) => (
              <span key={j} fg={gradientWave(tick / 50 - j * 0.02 - i * 0.05, [theme.card, theme.raised, theme.card])}>
                ▀▀
              </span>
            ))}
          </text>
        ),
      )}
    </box>
  )
}

type Row =
  | { kind: "day"; key: string; label: string }
  | { kind: "msg"; key: string; m: Message; cont?: boolean }
  | { kind: "pending"; key: string; p: Pending }

function buildRows(messages: Message[], pending: Pending[]): Row[] {
  const rows: Row[] = []
  let lastDay = ""
  const push = (at: number) => {
    const label = at ? dayLabel(at) : ""
    if (label && label !== lastDay) {
      rows.push({ kind: "day", key: `day-${label}-${at}`, label })
      lastDay = label
    }
  }
  for (const m of messages) {
    push(m.at_ms)
    const prev = rows[rows.length - 1]
    const cont = !!m.widget && m.role === "assistant" && prev?.kind === "msg" && prev.m.role === "assistant"
    rows.push({ kind: "msg", key: `m${m.seq}`, m, cont })
  }
  for (const p of pending) {
    push(p.at_ms)
    rows.push({ kind: "pending", key: p.key, p })
  }
  return rows
}

export const Transcript = forwardRef<ScrollBoxRenderable, { inset: number; compact: boolean }>(function Transcript({ inset, compact }, ref) {
  const { ctl } = useApp()
  const messages = useS((s) => s.messages)
  const pending = useS((s) => s.pending)
  const draft = useS((s) => s.draft)
  const thinking = useS((s) => s.thinkingSince)
  const loading = useS((s) => s.historyLoading)
  const chat = useS((s) => s.chat)
  const rows = useMemo(() => buildRows(messages, pending), [messages, pending])
  // A reply names its target by id; the target may be outside the loaded page.
  // Built once per message list so the same object is passed on every render.
  const quoted = useMemo(() => {
    const byId = new Map<string, Quoted>()
    for (const m of messages) {
      const line = quotePreview(m)
      if (line) byId.set(m.id, { who: m.role === "user" ? "You" : "Muse", text: truncate(line, 70) })
    }
    return byId
  }, [messages])
  const empty = !loading && rows.length === 0 && !draft && !thinking

  return (
    <scrollbox
      ref={ref}
      flexGrow={1}
      flexBasis={0}
      minHeight={0}
      stickyScroll
      stickyStart="bottom"
      paddingX={inset}
      verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.bg } }}
      contentOptions={{ paddingTop: compact ? 0 : 1, layoutMode: "list" }}
    >
      {loading && rows.length === 0 ? <Skeleton /> : null}
      {messages.length >= 40 ? (
        <box flexDirection="row" justifyContent="center" height={1} marginBottom={1} onMouseDown={() => ctl.loadOlder()}>
          <text fg={theme.textFaint} selectable={false}>
            {loading ? "loading older messages…" : "↑ PgUp at the top for older messages"}
          </text>
        </box>
      ) : null}
      {empty ? <Welcome title={chat.title} main={!chat.session_id} /> : null}
      {rows.map((r) =>
        r.kind === "day" ? (
          <DaySep key={r.key} label={r.label} />
        ) : r.kind === "msg" ? (
          r.m.role === "user" ? (
            <UserMessage key={r.key} id={`msg-${r.m.seq}`} text={r.m.text} at_ms={r.m.at_ms} files={r.m.files} quote={r.m.reply_to ? quoted.get(r.m.reply_to) : null} />
          ) : (
            <AssistantMessage key={r.key} id={`msg-${r.m.seq}`} m={r.m} cont={r.cont} quote={r.m.reply_to ? quoted.get(r.m.reply_to) : null} />
          )
        ) : (
          <UserMessage
            key={r.key}
            text={r.p.text}
            at_ms={r.p.at_ms}
            state={r.p.failed ? "failed" : "sending"}
            onRetry={r.p.failed ? () => ctl.retry(r.p.key) : undefined}
            quote={r.p.reply_to ? quoted.get(r.p.reply_to) : null}
          />
        ),
      )}
      {draft ? <AssistantMessage key={`draft-${draft.id}`} m={draft} streaming /> : null}
      {thinking && !draft ? <Thinking since={thinking} /> : null}
    </scrollbox>
  )
})
