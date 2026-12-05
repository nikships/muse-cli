import { TextAttributes, type BoxRenderable, type InputRenderable } from "@opentui/core"
import { useKeyboard, useTerminalDimensions } from "@opentui/react"
import { useMemo, useRef, useState, type ReactNode } from "react"
import type { Controller } from "../controller"
import { useApp, useRenderBlock, useS, useSyntaxStyle, useTick } from "../context"
import { clock, firstLine, fuzzyScore, truncate, width } from "../format"
import { SIDEBAR_MIN, VIEWS, sidebarVisible, type DetailBody, type State } from "../store"
import { theme } from "../theme"
import { Kbd, spinner } from "./common"
import { TaskHistory } from "./Panels"

type Cmd = { id: string; group: string; icon?: string; label: string; hint?: string; run: () => void }

export function paletteCommands(ctl: Controller, s: State, width = 120): Cmd[] {
  const shown = sidebarVisible(s, width)
  const cmds: Cmd[] = []
  VIEWS.forEach((v, i) => cmds.push({ id: `go-${v.id}`, group: "Go to", icon: v.icon, label: v.label, hint: `Alt+${i + 1}`, run: () => ctl.go(v.id) }))
  const sid = s.chat.session_id
  cmds.push(
    { id: "new", group: "Actions", label: "New chat", hint: "Ctrl+N", run: () => ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" }) },
    { id: "main", group: "Actions", label: "Back to main chat", run: () => ctl.openChat({ session_id: null, title: "main chat" }) },
  )
  if (width >= SIDEBAR_MIN) {
    cmds.push({ id: "browse-chats", group: "Actions", label: "Browse all chats", run: () => ctl.store.set({ sidebarPeek: true, focus: "sidebar" }) })
  }
  if (s.view === "chat") {
    cmds.push({ id: "quote", group: "Actions", label: "Quote a message…", hint: "Ctrl+R", run: () => ctl.quoteMessage() })
  }
  if (sid) {
    const cur = s.sessions.data?.find((x) => x.session_id === sid)
    cmds.push(
      { id: "rename", group: "Actions", label: "Rename this chat", run: () => ctl.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: s.chat.title, action: "rename" }) },
      { id: "pin", group: "Actions", label: cur?.pinned ? "Unpin this chat" : "Pin this chat", run: () => ctl.sessionOp(cur?.pinned ? "unpin" : "pin", sid) },
      {
        id: "archive",
        group: "Actions",
        label: "Archive this chat",
        run: () => ctl.setOverlay({ kind: "confirm", title: "Archive this chat?", body: `“${s.chat.title}” moves out of your list. Ctrl+Z right after brings it back; later, restore it on muse.ai.`, confirm: "Archive", run: () => ctl.sessionOp("archive", sid) }),
      },
      {
        id: "delete",
        group: "Actions",
        label: "Delete this chat",
        run: () => ctl.setOverlay({ kind: "confirm", title: "Delete this chat?", body: `“${s.chat.title}” and its messages are deleted for good.`, confirm: "Delete", danger: true, run: () => ctl.sessionOp("delete", sid) }),
      },
    )
  }
  cmds.push(
    { id: "older", group: "Actions", label: "Load older messages", run: () => (ctl.go("chat"), ctl.loadOlder()) },
    { id: "sidebar", group: "Actions", label: shown ? "Hide the chat list" : "Show the chat list", hint: "Ctrl+B", run: () => ctl.store.set({ sidebarOpen: !shown, sidebarPeek: false }) },
    { id: "refresh", group: "Actions", label: "Refresh chats", run: () => ctl.refreshSessions() },
    { id: "login", group: "Actions", label: "Sign in again from the browser", run: () => ctl.login() },
    { id: "help", group: "Actions", label: "Keys and commands", hint: "F1", run: () => ctl.setOverlay({ kind: "help" }) },
    { id: "quit", group: "Actions", label: "Quit", hint: "Ctrl+Q", run: () => ctl.onQuit() },
  )
  for (const x of s.sessions.data ?? []) {
    const main = !x.session_id
    cmds.push({
      id: `chat-${x.session_id ?? "main"}`,
      group: "Chats",
      icon: main ? "⌂" : x.pinned ? "★" : "▱",
      label: main ? "Main chat" : x.title || "Untitled chat",
      hint: x.unread ? `${x.unread} new` : undefined,
      run: () => ctl.openChat({ session_id: x.session_id, title: x.title }),
    })
  }
  return cmds
}

// The one place a modal's width is clamped, so rows can size their text by it.
function modalWidth(width: number, dims: { width: number }): number {
  return Math.min(width, dims.width - 4)
}

// Both list pickers show a centred window of at most 12 rows.
function listWindow<T>(list: T[], sel: number, dims: { height: number }): { sel: number; start: number; view: T[] } {
  const max = Math.max(1, Math.min(12, dims.height - Math.floor(dims.height * 0.12) - 12))
  const at = Math.max(0, Math.min(sel, list.length - 1))
  const start = Math.max(0, Math.min(at - Math.floor(max / 2), list.length - max))
  return { sel: at, start, view: list.slice(start, start + max) }
}

// ↑↓ / Ctrl+P Ctrl+N move, Enter picks; Esc is handled by the app.
function useListKeys(length: number, sel: number, move: (i: number) => void, pick: (i: number) => void) {
  useKeyboard((key) => {
    if (key.name === "up" || (key.ctrl && key.name === "p")) {
      move(Math.max(0, sel - 1))
      key.preventDefault()
    } else if (key.name === "down" || (key.ctrl && key.name === "n")) {
      move(Math.max(0, Math.min(length - 1, sel + 1)))
      key.preventDefault()
    } else if (key.name === "return") {
      key.preventDefault()
      pick(sel)
    }
  })
}

function Modal(props: { width: number; title?: string; children: ReactNode; borderColor?: string; top?: number }) {
  const dims = useTerminalDimensions()
  const w = modalWidth(props.width, dims)
  return (
    <box position="absolute" left={0} top={0} width="100%" height="100%" alignItems="center" zIndex={50}>
      <box height={props.top ?? Math.max(1, Math.floor(dims.height * 0.12))} />
      <box
        width={w}
        border
        borderStyle="rounded"
        borderColor={props.borderColor ?? theme.divider}
        backgroundColor={theme.card}
        flexDirection="column"
        paddingX={2}
      >
        {props.title ? (
          <box height={2} paddingTop={1} flexShrink={0}>
            <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
              {truncate(props.title, w - 6)}
            </text>
          </box>
        ) : null}
        {props.children}
      </box>
    </box>
  )
}

export function Palette(props: { query: string }) {
  const { ctl } = useApp()
  const sessions = useS((x) => x.sessions)
  const chat = useS((x) => x.chat)
  const sidebarOpen = useS((x) => x.sidebarOpen)
  const space = useS((x) => x.view)
  const [q, setQ] = useState(props.query)
  const [idx, setIdx] = useState(0)
  const dims = useTerminalDimensions()
  const all = useMemo(() => paletteCommands(ctl, ctl.store.get(), dims.width), [ctl, sessions, chat, sidebarOpen, space, dims.width])
  const list = useMemo(() => {
    if (!q.trim()) return all
    return all
      .map((c) => ({ c, score: fuzzyScore(q, c.label + " " + c.group) }))
      .filter((x) => x.score >= 0)
      .sort((a, b) => b.score - a.score)
      .map((x) => x.c)
  }, [q, all])
  const { sel, start, view } = listWindow(list, idx, dims)
  useListKeys(list.length, sel, setIdx, (i) => {
    ctl.setOverlay(null)
    list[i]?.run()
  })

  const w = modalWidth(62, dims)
  return (
    <Modal width={62} title="Command palette">
      <box flexDirection="row" height={1} paddingX={1} backgroundColor={theme.bg}>
        <text fg={theme.link} flexShrink={0}>{"Search  "}</text>
        <input
          focused
          value={props.query}
          placeholder=" Chats, spaces and actions"
          placeholderColor={theme.textFaint}
          textColor="#FFFFFF"
          focusedTextColor="#FFFFFF"
          backgroundColor={theme.bg}
          focusedBackgroundColor={theme.bg}
          cursorColor={theme.text}
          cursorStyle={{ style: "block", blinking: false }}
          onInput={(v) => {
            setQ(v)
            setIdx(0)
          }}
          flexGrow={1}
        />
      </box>
      <box height={1} />
      {view.map((c, i) => {
        const on = start + i === sel
        const prev = start + i > 0 ? list[start + i - 1] : undefined
        const header = !q.trim() && c.group !== prev?.group
        const hint = c.hint ?? (q.trim() ? c.group : "")
        return (
          <box key={c.id} flexDirection="column">
            {header ? (
              <text fg={theme.textMuted} attributes={TextAttributes.BOLD}>
                {c.group.toUpperCase()}
              </text>
            ) : null}
            <box
              flexDirection="row"
              height={1}
              backgroundColor={on ? theme.selection : undefined}
              onMouseDown={() => {
                ctl.setOverlay(null)
                c.run()
              }}
            >
              <text fg={theme.link} flexShrink={0}>{on ? "› " : "  "}</text>
              {c.icon ? <text fg={theme.textMuted} flexShrink={0}>{`${c.icon} `}</text> : null}
              <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none">
                {truncate(c.label, w - 12 - width(hint))}
              </text>
              <box flexGrow={1} />
              <text fg={on ? theme.textSoft : theme.textFaint} flexShrink={0}>{hint}</text>
              <text>{" "}</text>
            </box>
          </box>
        )
      })}
      {!list.length ? <text fg={theme.textMuted}>Nothing matches. Try another word.</text> : null}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Kbd k="↑↓" label="Move" dim />
        {list.length ? <Kbd k="↵" label={list[sel]?.group === "Actions" ? "Run" : "Open"} dim /> : null}
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

// Picks a message to quote with the next reply; Enter arms the quote and
// returns to the composer, Esc cancels.
export function QuoteMode() {
  const { ctl } = useApp()
  const messages = useS((s) => s.messages)
  // Only what a row shows: the picker never needs the full message bodies.
  const items = useMemo(
    () => messages
      .filter((m) => m.text.trim())
      .map((m) => ({ seq: m.seq, id: m.id, role: m.role, at_ms: m.at_ms, first: firstLine(m.text) })),
    [messages],
  )
  // Follow the newest message until the user moves the picker.
  const [picked, setPicked] = useState<number | null>(null)
  const dims = useTerminalDimensions()
  const { sel, start, view } = listWindow(items, picked ?? items.length - 1, dims)

  const quote = (m: (typeof items)[number]) => {
    ctl.setQuote({ id: m.id, role: m.role })
  }
  useListKeys(items.length, sel, setPicked, (i) => {
    const m = items[i]
    if (m) quote(m)
  })

  const w = modalWidth(78, dims)
  return (
    <Modal width={78} title="Quote a message">
      <text fg={theme.textMuted} selectable={false}>Pick a message to quote with your next reply.</text>
      <box height={1} />
      {view.map((m, i) => {
        const on = start + i === sel
        return (
          <box
            key={m.seq}
            flexDirection="row"
            height={1}
            backgroundColor={on ? theme.selection : undefined}
            onMouseDown={() => quote(m)}
          >
            <text fg={theme.link} flexShrink={0} selectable={false}>{on ? "› " : "  "}</text>
            <text fg={theme.textMuted} flexShrink={0} selectable={false}>{m.role === "user" ? "You  " : "Muse "}</text>
            <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none" flexShrink={1} selectable={false}>
              {truncate(m.first, Math.max(1, w - 26))}
            </text>
            <box flexGrow={1} />
            <text fg={theme.textFaint} flexShrink={0} selectable={false}>{clock(m.at_ms)}</text>
            <text>{" "}</text>
          </box>
        )
      })}
      {!items.length ? <text fg={theme.textMuted}>No messages to quote yet.</text> : null}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Kbd k="↑↓" label="Move" dim />
        <Kbd k="↵" label="Quote" dim />
        <box flexGrow={1} />
        <Kbd k="Esc" label="Cancel" dim />
      </box>
    </Modal>
  )
}

export function Prompt(props: { title: string; placeholder: string; initial: string; action: "new_chat" | "rename"; target?: string }) {
  const { ctl } = useApp()
  const chat = useS((s) => s.chat)
  const ref = useRef<InputRenderable>(null)
  const submit = (v: string) => {
    ctl.setOverlay(null)
    const target = props.target ?? chat.session_id
    if (props.action === "new_chat") ctl.newChat(v.trim())
    else if (props.action === "rename" && target && v.trim() && v.trim() !== props.initial) ctl.sessionOp("rename", target, v.trim())
  }
  return (
    <Modal width={60} title={props.title}>
      <box height={1} />
      <box border borderStyle="rounded" borderColor={theme.metaBlue} backgroundColor={theme.raised} paddingX={1} height={3}>
        <input
          ref={ref}
          focused
          value={props.initial}
          placeholder={props.placeholder}
          placeholderColor={theme.textMuted}
          textColor="#FFFFFF"
          focusedTextColor="#FFFFFF"
          backgroundColor={theme.raised}
          focusedBackgroundColor={theme.raised}
          cursorColor={theme.metaBlue}
          onSubmit={(v) => submit(String(v ?? ref.current?.value ?? ""))}
        />
      </box>
      <box flexDirection="row" gap={2} marginBottom={0}>
        <Kbd k="↵" label={props.action === "new_chat" ? "start chat" : "save"} dim />
        <Kbd k="esc" label="cancel" dim />
        {props.action === "new_chat" ? <text fg={theme.textFaint}>a title is optional</text> : null}
      </box>
    </Modal>
  )
}

export function Confirm(props: { title: string; body: string; confirm: string; danger?: boolean; run: () => void }) {
  const { ctl } = useApp()
  useKeyboard((key) => {
    if (key.name === "return" || key.name === "y") {
      key.preventDefault()
      ctl.setOverlay(null)
      props.run()
    } else if (key.name === "n") {
      ctl.setOverlay(null)
    }
  })
  const color = props.danger ? theme.red : theme.metaBlue
  return (
    <Modal width={58} title={props.title} borderColor={color} top={8}>
      <box height={1} />
      <text fg={theme.text} wrapMode="word">
        {props.body}
      </text>
      <box height={1} />
      <box flexDirection="row" gap={2}>
        <box onMouseDown={() => (ctl.setOverlay(null), props.run())}>
          <text>
            <span fg={theme.bg} bg={color}>{` ↵ ${props.confirm} `}</span>
          </text>
        </box>
        <box onMouseDown={() => ctl.setOverlay(null)}>
          <text>
            <span fg={theme.text} bg={theme.raised}>{" esc Cancel "}</span>
          </text>
        </box>
      </box>
    </Modal>
  )
}

export function Detail(props: { title: string; subtitle?: string; body: DetailBody; loading?: boolean }) {
  const style = useSyntaxStyle()
  const renderBlock = useRenderBlock()
  const dims = useTerminalDimensions()
  const tick = useTick(80, !!props.loading)
  const content = useRef<BoxRenderable>(null)
  const [rows, setRows] = useState(0)
  const maxRows = Math.max(3, dims.height - 11 - Number(!!props.subtitle))
  const scrollable = rows === 0 || rows > maxRows
  const columns = 84
  return (
    <Modal width={columns} title={props.title} top={2}>
      {props.subtitle ? <text fg={theme.textMuted}>{props.subtitle}</text> : null}
      <box height={1} />
      <scrollbox height={props.loading ? 1 : Math.max(1, Math.min(maxRows, rows || maxRows))} focused verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.hover, backgroundColor: theme.card } }}>
        {props.loading ? (
          <text fg={theme.textMuted}>{`${spinner(tick)} loading…`}</text>
        ) : (
          <box ref={content} flexDirection="column" flexShrink={0} onSizeChange={() => { if (content.current) setRows(content.current.height) }}>
            {typeof props.body === "string" ? (
              <markdown content={props.body || "_Nothing more to show._"} syntaxStyle={style} renderBlock={renderBlock} conceal fg={theme.text} />
            ) : <TaskHistory {...props.body} columns={Math.min(columns, dims.width - 4) - 7} />}
          </box>
        )}
      </scrollbox>
      <box flexDirection="row" gap={2} marginTop={1} marginBottom={1}>
        {!props.loading && scrollable ? <Kbd k="↑↓" label="Scroll" dim /> : null}
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

const HELP: [string, [string, string][]][] = [
  [
    "Everywhere",
    [
      ["Ctrl+K", "command palette: chats, spaces, actions"],
      ["Alt+1…7", "Chat, Feed, Goals, Ideas, Tasks, Mail, Files"],
      ["Tab", "switch between the chat list and the main pane"],
      ["Ctrl+N", "new side chat"],
      ["Ctrl+B", "show or hide the chat list"],
      ["F1", "this help"],
      ["Ctrl+C", "clear the message box, or quit when it's empty"],
    ],
  ],
  [
    "Chat",
    [
      ["↵", "send"],
      ["Shift+↵  Ctrl+J", "new line"],
      ["/", "commands: /new /rename /feed /login …"],
      ["Ctrl+R", "quote a message with your next reply"],
      ["↑ in an empty box", "bring back what you sent"],
      ["PgUp PgDn", "scroll; PgUp at the top loads older messages"],
      ["click a file", "download it to ~/Downloads/muse"],
    ],
  ],
  [
    "Chat list",
    [
      ["↑↓ ↵", "move, open"],
      ["n  r  p", "new, rename, pin or unpin"],
      ["a  Del", "archive, delete"],
      ["Ctrl+Z", "undo an archive, right after"],
    ],
  ],
  [
    "Panels",
    [
      ["↑↓ ↵  r", "move, open details, refresh"],
      ["l  h  d", "Feed: like, love, see less"],
      ["x", "Ideas: ask your Muse to do it"],
      ["p", "Tasks: pause or resume a pausable task"],
    ],
  ],
]

export function Help() {
  const version = useS((s) => s.version)
  const dims = useTerminalDimensions()
  const compact = dims.width < 58
  return (
    <Modal width={74} title="Keyboard shortcuts" top={2}>
      <scrollbox height={Math.max(3, Math.min(compact ? 30 : 24, dims.height - 10))} focused marginTop={1} verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.hover, backgroundColor: theme.card } }}>
        {HELP.map(([group, rows]) => (
          <box key={group} flexDirection="column" marginBottom={1}>
            <text fg={theme.link} attributes={TextAttributes.BOLD}>{group}</text>
            {rows.map(([k, d]) => (
              <box key={k} flexDirection="row" flexShrink={0}>
                <text fg={theme.text} width={compact ? 15 : 20} flexShrink={0} wrapMode="word">{k}</text>
                <text fg={theme.textSoft} flexShrink={1} wrapMode="word">{d}</text>
              </box>
            ))}
          </box>
        ))}
        <text fg={theme.textFaint} wrapMode="word">{`muse-cli ${version} · Plain mode: muse-cli chat`}</text>
      </scrollbox>
      <box flexDirection="row" marginTop={1}>
        <Kbd k="↑↓" label="Scroll" dim />
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

export function Toasts() {
  const toasts = useS((s) => s.toasts)
  if (!toasts.length) return null
  return (
    <box position="absolute" right={3} bottom={6} flexDirection="column" alignItems="flex-end" zIndex={60} gap={0}>
      {toasts.map((t) => {
        const color = t.level === "error" ? theme.red : t.level === "success" ? theme.green : theme.metaBlue
        const icon = t.level === "error" ? "✕" : t.level === "success" ? "✓" : "i"
        return (
          <box key={t.id} border={["left"]} borderColor={color} backgroundColor={theme.raised} paddingX={1} maxWidth={60}>
            <text wrapMode="word">
              <span fg={color}>{`${icon} `}</span>
              <span fg={theme.text}>{t.text}</span>
            </text>
          </box>
        )
      })}
    </box>
  )
}
