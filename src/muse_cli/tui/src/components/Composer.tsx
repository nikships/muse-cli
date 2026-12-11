import { TextAttributes, type TextareaRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react"
import { useApp, useS, useTick } from "../context"
import { fuzzyScore, quotePreview, truncate } from "../format"
import { theme } from "../theme"

export const SLASH = [
  { cmd: "/new", args: "[title]", desc: "Start a new side chat" },
  { cmd: "/main", args: "", desc: "Back to your main chat" },
  { cmd: "/chats", args: "", desc: "Browse your chats" },
  { cmd: "/rename", args: "[title]", desc: "Rename this chat" },
  { cmd: "/feed", args: "", desc: "Your daily feed" },
  { cmd: "/goals", args: "", desc: "Your goals" },
  { cmd: "/ideas", args: "", desc: "Idea cards" },
  { cmd: "/tasks", args: "", desc: "Scheduled tasks" },
  { cmd: "/mail", args: "", desc: "Muse Mail inbox" },
  { cmd: "/files", args: "", desc: "Files in this chat" },
  { cmd: "/history", args: "", desc: "Load older messages" },
  { cmd: "/login", args: "", desc: "Sign in again from your browser" },
  { cmd: "/help", args: "", desc: "Keys and commands" },
  { cmd: "/quit", args: "", desc: "Leave muse-cli" },
]

export function recallList(inChat: string[], sent: string[]): string[] {
  const out: string[] = []
  for (const s of [...inChat, ...sent]) {
    if (!s.trim()) continue
    const i = out.indexOf(s)
    if (i >= 0) out.splice(i, 1)
    out.push(s)
  }
  return out.slice(-100)
}

export type ComposerHandle = { clear(): boolean; insert(text: string): void; insertDictation(text: string): void; isEmpty(): boolean; menuOpen(): boolean }

const KEYS = [
  { name: "return", action: "submit" as const },
  { name: "kpenter", action: "submit" as const },
  { name: "return", shift: true, action: "newline" as const },
  { name: "return", meta: true, action: "newline" as const },
  { name: "j", ctrl: true, action: "newline" as const },
]

export const Composer = forwardRef<ComposerHandle, { focused: boolean; width: number; inset: number; compact: boolean; inlineSend: boolean }>(function Composer(props, ref) {
  const { ctl } = useApp()
  const messages = useS((s) => s.messages)
  const awaiting = useS((s) => s.awaiting)
  const dictation = useS((s) => s.dictation)
  const dictationPartial = useS((s) => s.dictationPartial)
  const tick = useTick(500, dictation === "recording")
  const quote = useS((s) => s.quote)
  // The quoted message may not be in the loaded page; then only the speaker shows.
  const quoted = useMemo(() => (quote ? quotePreview(messages.find((m) => m.id === quote.id)) : ""), [quote, messages])
  const ta = useRef<TextareaRenderable>(null)
  const [text, setText] = useState("")
  const [lines, setLines] = useState(1)
  const [pick, setPick] = useState(0)
  const sent = useRef<string[]>([])
  const recall = useRef(-1)
  const width = props.width - props.inset * 2
  const surface = props.focused ? theme.card : theme.surface

  const slashQuery = /^\/\S*$/.test(text) ? text : null
  const matches = useMemo(() => {
    if (slashQuery === null) return []
    const q = slashQuery.slice(1)
    return SLASH.map((c) => ({ c, s: q ? fuzzyScore(q, c.cmd.slice(1)) : 0 }))
      .filter((x) => x.s >= 0)
      .sort((a, b) => b.s - a.s)
      .map((x) => x.c)
  }, [slashQuery])
  const menuOpen = props.focused && matches.length > 0 && !(matches.length === 1 && matches[0]!.cmd === text)
  const start = Math.max(0, Math.min(pick - 4, matches.length - 8))
  const ready = !!text.trim()
  const busy = dictation === "starting" || dictation === "stopping"
  const mic = dictation === "recording" ? "🎙 REC Ctrl+G" : busy ? "🎙 … Ctrl+G" : props.focused ? "🎙 Ctrl+G" : "🎙"
  const micColor = dictation === "recording" ? (tick % 2 ? theme.red : theme.pink) : dictation === "idle" ? theme.textFaint : theme.yellow
  const liveWidth = Math.max(8, width - 6)
  const live = dictation !== "idle" ? truncate(dictationPartial, liveWidth, true) : ""

  useImperativeHandle(ref, () => ({
    clear() {
      const t = ta.current
      if (!t || !t.plainText) return false
      t.setText("")
      sync()
      return true
    },
    insert(s: string) {
      ta.current?.insertText(s)
    },
    insertDictation(s: string) {
      const t = ta.current
      if (!t) return
      const at = t.editBuffer.cellOffsetToStringIndex(t.cursorOffset)
      const draft = t.plainText
      const spaceBefore = at > 0 && !/\s/.test(draft.charAt(at - 1)) ? " " : ""
      const spaceAfter = at < draft.length && !/\s/.test(draft.charAt(at)) ? " " : ""
      t.insertText(spaceBefore + s + spaceAfter)
      sync()
    },
    isEmpty() {
      return !ta.current?.plainText
    },
    menuOpen() {
      return menuOpen
    },
  }))

  function sync() {
    const t = ta.current
    if (!t) return
    setText(t.plainText)
    // virtualLineCount stops at the visible height; the total counts wrapped lines too.
    setLines(Math.max(1, Math.min(8, t.editorView.getTotalVirtualLineCount() || t.lineCount || 1)))
    setPick(0)
  }

  // Rewrap after a resize (or the chat list opening), once the new width is laid out.
  useEffect(() => {
    const id = setTimeout(() => {
      const t = ta.current
      if (t) setLines(Math.max(1, Math.min(8, t.editorView.getTotalVirtualLineCount() || t.lineCount || 1)))
    }, 16)
    return () => clearTimeout(id)
  }, [width])

  function setValue(v: string) {
    const t = ta.current
    if (!t) return
    t.setText(v)
    t.gotoBufferEnd()
    sync()
    // Wrapped line counts are only right after the next layout pass.
    setTimeout(sync, 16)
  }

  function submit() {
    const t = ta.current
    if (!t) return
    let value = t.plainText
    if (menuOpen) {
      const c = matches[Math.min(pick, matches.length - 1)]!
      if (c.args) {
        setValue(c.cmd + " ")
        return
      }
      value = c.cmd
    }
    if (!value.trim()) return
    t.setText("")
    sync()
    sent.current = [...sent.current.slice(-99), value]
    recall.current = -1
    ctl.sendComposer(value)
  }

  useKeyboard((key) => {
    if (!props.focused) return
    // Esc drops an armed quote, whether or not the command menu is open.
    if (key.name === "escape" && quote) {
      ctl.setQuote(null)
      key.preventDefault()
      return
    }
    if (menuOpen) {
      if (key.name === "up" || (key.ctrl && key.name === "p")) {
        setPick((p) => (p - 1 + matches.length) % matches.length)
        key.preventDefault()
      } else if (key.name === "down" || (key.ctrl && key.name === "n")) {
        setPick((p) => (p + 1) % matches.length)
        key.preventDefault()
      } else if (key.name === "tab") {
        const c = matches[Math.min(pick, matches.length - 1)]!
        setValue(c.cmd + (c.args ? " " : ""))
        key.preventDefault()
      }
      return
    }
    // Shell-style recall of what you sent, only from an empty or recalled box.
    // Your messages already in this chat count too, so a fresh start can recall them.
    const t = ta.current
    if (!t) return
    const hist = recallList(messages.filter((m) => m.role === "user").map((m) => m.text), sent.current)
    if (key.name === "up" && hist.length && (!t.plainText || recall.current >= 0) && t.logicalCursor.row === 0) {
      recall.current = recall.current < 0 ? hist.length - 1 : Math.max(0, recall.current - 1)
      setValue(hist[recall.current]!)
      key.preventDefault()
    } else if (key.name === "down" && recall.current >= 0 && t.logicalCursor.row === t.lineCount - 1) {
      recall.current += 1
      if (recall.current >= hist.length) {
        recall.current = -1
        setValue("")
      } else setValue(hist[recall.current]!)
      key.preventDefault()
    }
  })

  return (
    <box flexDirection="column" flexShrink={0} marginX={props.inset} marginTop={props.compact ? 1 : 0} marginBottom={1}>
      {quote ? (
        <box
          flexDirection="row"
          height={1}
          flexShrink={0}
          backgroundColor={theme.raised}
          border={["left"]}
          borderColor={theme.metaBlue}
          paddingX={1}
          gap={1}
        >
          <text fg={theme.textMuted} wrapMode="none" flexShrink={1} selectable={false}>
            {`Replying to ${quote.role === "user" ? "yourself" : "Muse"}${quoted ? `: ${truncate(quoted, Math.max(8, width - 22))}` : ""}`}
          </text>
          <box flexGrow={1} />
          <box flexShrink={0} onMouseDown={() => ctl.setQuote(null)}>
            <text fg={theme.textFaint} selectable={false}>✕ Esc</text>
          </box>
        </box>
      ) : null}
      {menuOpen ? (
        <box
          flexDirection="column"
          marginBottom={1}
          border={["left"]}
          borderColor={theme.divider}
          backgroundColor={theme.surface}
          paddingX={1}
        >
          {matches.slice(start, start + 8).map((c, i) => {
            const on = start + i === Math.min(pick, matches.length - 1)
            return (
              <box key={c.cmd} flexDirection="row" height={1} paddingX={1} gap={1} backgroundColor={on ? theme.selection : undefined} onMouseDown={() => setValue(c.cmd + (c.args ? " " : ""))}>
                <text selectable={false}>
                  <span fg={on ? "#FFFFFF" : theme.link}>{c.cmd}</span>
                  <span fg={theme.textFaint}>{c.args ? ` ${c.args}` : ""}</span>
                </text>
                <box flexGrow={1} />
                <text fg={on ? theme.text : theme.textMuted} selectable={false}>
                  {truncate(c.desc, width - 25)}
                </text>
              </box>
            )
          })}
        </box>
      ) : null}
      <box
        flexDirection="column"
        backgroundColor={surface}
        border={["left"]}
        borderStyle={props.focused ? "heavy" : "single"}
        borderColor={props.focused ? theme.metaBlue : theme.divider}
        paddingY={props.compact ? 0 : 1}
        paddingLeft={1}
        paddingRight={2}
      >
        {live ? (
          <box flexDirection="row" paddingX={1} flexShrink={0}>
            <text fg={theme.metaBlue} selectable={false}>▍ {live}</text>
          </box>
        ) : null}
        <box flexDirection="row" height={lines} flexShrink={0} gap={1}>
          <textarea
            ref={ta}
            focused={props.focused}
            placeholder={props.focused ? " Message your Muse" : "Message your Muse"}
            placeholderColor={props.focused ? theme.textSoft : theme.textFaint}
            textColor={theme.text}
            focusedTextColor="#FFFFFF"
            backgroundColor={surface}
            focusedBackgroundColor={surface}
            cursorColor={props.compact ? theme.link : theme.text}
            cursorStyle={{ style: props.compact ? "line" : "block", blinking: false }}
            selectionBg={theme.selection}
            wrapMode="word"
            keyBindings={KEYS}
            onSubmit={submit}
            onContentChange={sync}
            flexGrow={1}
          />
          <box flexShrink={0} flexDirection="row" gap={1} alignItems="center">
            <box flexShrink={0} onMouseDown={() => ctl.toggleDictation()}>
              <text fg={micColor} attributes={dictation === "recording" ? TextAttributes.BOLD : 0} selectable={false}>
                {mic}
              </text>
            </box>
            {props.inlineSend && props.focused ? (
              <box onMouseDown={ready && !awaiting ? submit : undefined}>
                {awaiting ? <text fg={theme.link}>Replying…</text> : (
                  <text fg={ready ? theme.link : theme.textFaint} attributes={ready ? TextAttributes.BOLD : 0} selectable={false}>↵ Send</text>
                )}
              </box>
            ) : null}
          </box>
        </box>
      </box>
    </box>
  )
})
