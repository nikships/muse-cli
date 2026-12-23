import { TextAttributes, type Renderable, type ScrollBoxRenderable, type Selection } from "@opentui/core"
import { useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef } from "react"
import { copyText } from "./clipboard"
import { useApp, useS } from "./context"
import { plural, truncate } from "./format"
import { SIDEBAR_MIN, VIEWS, sidebarVisible, type View } from "./store"
import { theme } from "./theme"
import { Kbd } from "./components/common"
import { Composer, type ComposerHandle } from "./components/Composer"
import { Header } from "./components/Header"
import { ApprovalBar, Approvals, Confirm, CopyMode, Detail, Help, Palette, Prompt, QuoteMode, Toasts } from "./components/Overlays"
import { MAIL_SPLIT, PANEL_HINTS, Panel, feedDetail, feedMeta, goalDetail, ideaDetail, panelItems, runDetail, taskName } from "./components/Panels"
import { SIDEBAR_WIDTH, Sidebar } from "./components/Sidebar"
import { Splash } from "./components/Splash"
import { Transcript } from "./components/Transcript"

function StatusBar(props: { width: number; inlineSend: boolean; aligned: boolean }) {
  const { ctl } = useApp()
  const focus = useS((s) => s.focus)
  const view = useS((s) => s.view)
  const awaiting = useS((s) => s.awaiting)
  const approvals = useS((s) => s.approvals.length)
  const call = useS((s) => s.voiceCall)
  const off = useS((s) => s.view !== "chat" && s[s.view].off === true)
  const composing = view === "chat" && focus === "composer"
  const showSend = composing && !props.inlineSend
  const panel = view !== "chat" && focus === "list" && !off ? PANEL_HINTS[view] : null
  const tiny = props.width < (showSend ? 72 : 54)
  const compactBar = props.width < 80 || props.aligned
  return (
    <box height={compactBar ? 1 : 2} flexDirection="row" alignItems="center" backgroundColor={theme.bg} paddingX={2} border={compactBar ? [] : ["top"]} borderColor={compactBar ? undefined : theme.divider} flexShrink={0} gap={tiny ? 1 : 2}>
      {showSend ? awaiting ? <text fg={theme.link}>Replying…</text> : <Kbd k="↵" label="Send" dim /> : null}
      {composing && props.width >= 60 ? <Kbd k="/" label="Commands" dim /> : null}
      {composing && props.width >= (props.aligned ? 85 : 96) ? <Kbd k="Shift+↵" label="New line" dim /> : null}
      {composing && props.width >= 60 ? <Kbd k="Ctrl+R" label="Quote" dim /> : null}
      {panel && props.width >= 80 ? <Kbd k="↑↓" label="Move" dim /> : null}
      {panel && props.width >= (view === "files" ? 38 : 56) ? (props.width >= 128 ? panel : panel.slice(0, 1)).map(([key, label]) => <Kbd key={key} k={key} label={label} dim />) : null}
      {panel && props.width >= 70 ? <Kbd k="r" label="Refresh" dim /> : null}
      <box flexGrow={1} />
      {call !== "idle" ? (
        <box flexDirection="row" flexShrink={0} gap={tiny ? 1 : 2} onMouseDown={call !== "ending" ? () => void ctl.stopVoiceCall() : undefined}>
          <text fg={call === "active" ? theme.green : theme.yellow} flexShrink={0} selectable={false}>
            📞 {call === "connecting" ? "Connecting…" : call === "installing" ? "Installing voice…" : call === "ending" ? "Hanging up…" : "On call"}
          </text>
          {call !== "ending" ? <Kbd k="Ctrl+T" label={tiny ? "" : "Hang up"} dim /> : null}
        </box>
      ) : view === "chat" ? (
        <box flexDirection="row" flexShrink={0} gap={1} onMouseDown={() => void ctl.startVoiceCall()}>
          <text fg={theme.link} flexShrink={0} selectable={false} wrapMode="none">{tiny ? "📞" : "📞 Call Muse"}</text>
          <Kbd k="Ctrl+T" dim />
        </box>
      ) : null}
      {approvals ? <Kbd k="F2" label={tiny ? "" : plural(approvals, "approval")} dim /> : null}
      <Kbd k="Ctrl+K" label={tiny || (panel && props.width < 70) ? "Palette" : "Command palette"} dim />
      {props.width >= SIDEBAR_MIN ? <Kbd k="Tab" label={focus === "sidebar" ? "Back" : "Chats"} dim /> : null}
      <Kbd k="F1" label={tiny ? "" : "Help"} dim />
    </box>
  )
}

function ChatHeading(props: { width: number; inset: number; top: number; docked: boolean }) {
  const { store } = useApp()
  const chat = useS((s) => s.chat)
  const showPicker = !props.docked && props.width - props.inset * 2 >= 83
  return (
    <box flexDirection="column" flexShrink={0} paddingX={props.inset} paddingTop={props.top}>
      <box flexDirection="row" flexShrink={0} height={2} border={["bottom"]} borderColor={theme.divider}>
        <text paddingLeft={2} fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
          {truncate(chat.session_id ? chat.title : "Main chat", props.width - props.inset * 2 - (showPicker ? 16 : 2))}
        </text>
        {showPicker ? (
          <>
            <box flexGrow={1} />
            <box paddingRight={2} onMouseDown={() => store.set({ sidebarPeek: true, focus: "sidebar" })}>
              <text fg={theme.link} selectable={false}>Switch chat</text>
            </box>
          </>
        ) : null}
      </box>
    </box>
  )
}

function Overlay() {
  const overlay = useS((s) => s.overlay)
  if (!overlay) return null
  switch (overlay.kind) {
    case "palette":
      return <Palette query={overlay.query} />
    case "help":
      return <Help />
    case "copy":
      return <CopyMode />
    case "prompt":
      return <Prompt {...overlay} />
    case "confirm":
      return <Confirm {...overlay} />
    case "detail":
      return <Detail {...overlay} />
    case "quote":
      return <QuoteMode />
    case "approvals":
      return <Approvals />
  }
}

export function App() {
  const { ctl, store } = useApp()
  const phase = useS((s) => s.phase)
  const view = useS((s) => s.view)
  const focus = useS((s) => s.focus)
  const overlay = useS((s) => s.overlay)
  const dictationDraft = useS((s) => s.dictationDraft)
  const sidebarOpen = useS((s) => s.sidebarOpen)
  const sidebarPeek = useS((s) => s.sidebarPeek)
  const dims = useTerminalDimensions()
  const renderer = useRenderer()
  const transcript = useRef<ScrollBoxRenderable>(null)
  const composer = useRef<ComposerHandle>(null)
  const docked = sidebarVisible({ sidebarOpen, sidebarPeek: false, view }, dims.width)
  const peek = sidebarPeek && dims.width >= SIDEBAR_MIN
  const showSidebar = docked || peek
  const sidebarWidth = dims.width >= 124 ? 39 : SIDEBAR_WIDTH
  const mainWidth = dims.width - (docked ? sidebarWidth : 0)
  const chatInset = Math.max(2, Math.ceil((mainWidth - 88) / 2))
  const chatWidth = mainWidth - chatInset * 2
  const compact = dims.height <= 30
  const inlineSend = chatWidth >= 46
  const alignedFooter = view === "chat" && !peek && chatWidth >= 85

  useEffect(() => {
    if (!showSidebar && focus === "sidebar") store.set({ focus: view === "chat" ? "composer" : "list" })
    if (sidebarPeek && focus !== "sidebar") store.set({ sidebarPeek: false })
  }, [showSidebar, focus, view, sidebarPeek])

  useEffect(() => {
    if (!dictationDraft || view !== "chat") return
    composer.current?.insertDictation(dictationDraft)
    store.set({ dictationDraft: null })
  }, [dictationDraft, view, store])

  function copySelection(): boolean {
    const selected = renderer.getSelection()?.getSelectedText() ?? ""
    if (!selected.trim()) return false
    void copyText(renderer, selected).then((ok) => ctl.toast(ok ? "Copied selection" : "This terminal can't set the clipboard", ok ? "success" : "error"))
    return true
  }

  // With mouse reporting on, the terminal never sees the drag, so its own Cmd+C
  // and right-click Copy find nothing selected. Copy as soon as the drag ends.
  useEffect(() => {
    const onSelection = () => void copySelection()
    renderer.on("selection", onSelection)
    return () => void renderer.off("selection", onSelection)
  }, [renderer])

  // Selection order is visual, not drag order. Only infer a target within one message.
  function selectedMessage(sel: Selection | null): number | null {
    let selected: number | null = null
    for (const r of sel?.selectedRenderables ?? []) {
      for (let n: Renderable | null = r; n; n = n.parent) {
        if (n.id.startsWith("msg-")) {
          const seq = Number(n.id.slice(4))
          if (!Number.isFinite(seq) || (selected !== null && selected !== seq)) return null
          selected = seq
          break
        }
      }
    }
    return selected
  }

  async function pageUp() {
    const sb = transcript.current
    if (!sb) return
    if (sb.scrollTop <= 0) {
      // Pin the oldest message in place while the older page lands above it. React
      // commits the new rows a frame or two after the store changes, so hold the
      // anchor briefly rather than releasing it on the next layout.
      const first = sb.content.getChildren().find((c) => c.id.startsWith("msg-"))
      const release = first ? sb.anchor(first) : null
      await ctl.loadOlder()
      if (release) setTimeout(() => sb.isDestroyed || sb.afterLayout(release), 250)
    } else sb.scrollBy(-Math.max(3, Math.floor(sb.viewport.height * 0.8)))
  }

  function panelAction(name: string): boolean {
    const s = store.get()
    const v = s.view as Exclude<View, "chat">
    const items = panelItems(s, v)
    const it = items[Math.min(s.selected[v], items.length - 1)]
    if (name === "r") {
      ctl.loadView(v, true)
      return true
    }
    if (!it) return false
    if (name === "return" || name === "space") {
      switch (it.kind) {
        case "feed":
          ctl.showDetail(`${it.v.emoji ? `${it.v.emoji} ` : ""}${it.v.title}`, feedMeta(it.v), async () => feedDetail(it.v))
          return true
        case "goal":
          ctl.showDetail(it.v.title, it.v.status, async () => goalDetail(await ctl.bridge.request("goal", { id: it.v.id })) || it.v.subtitle || "")
          return true
        case "idea":
          ctl.showDetail(it.v.title, `${it.section}  ·  press x in the list to have your Muse do it`, async () => ideaDetail(await ctl.bridge.request("idea", { id: it.v.id })) || it.v.summary || "")
          return true
        case "task":
          ctl.showDetail(taskName(it.v), undefined, async () => {
            const res = await ctl.bridge.request("task_runs", { job: it.v.id, limit: 10 })
            return { task: it.v, runs: res.runs ?? [] }
          })
          return true
        case "run":
          ctl.showDetail(it.task || "Task run", undefined, async () => runDetail(it.v))
          return true
        case "thread":
          if (mainWidth - 4 >= MAIL_SPLIT) ctl.openMailThread(it.v.id)
          else
            ctl.showDetail(it.v.subject || "(no subject)", it.v.last_from, async () => {
              const res = await ctl.bridge.request("email_thread", { id: it.v.id })
              return (res.messages ?? []).map((m) => `**${m.from ?? ""}** · ${m.date ?? ""}\n\n${m.text ?? ""}`).join("\n\n---\n\n")
            })
          return true
        case "file":
          ctl.download(it.v.path, it.v.byte_len)
          return true
      }
    }
    if (it.kind === "feed" && (name === "l" || name === "h" || name === "d")) {
      ctl.react(it.v.id, name === "l" ? "like" : name === "h" ? "love" : "dislike")
      return true
    }
    if (it.kind === "idea" && name === "x") {
      ctl.setOverlay({
        kind: "confirm",
        title: "Ask your Muse to do this?",
        body: `“${it.v.title}” runs in your main chat. Your Muse will act on it right away.`,
        confirm: "Do it",
        run: () => ctl.runIdea(it.v.id, it.v.title),
      })
      return true
    }
    if (it.kind === "task" && name === "p") {
      ctl.toggleTask(it.v)
      return true
    }
    return false
  }

  function sidebarKey(name: string, shift: boolean): boolean {
    const s = store.get()
    const list = s.sessions.data ?? []
    const cur = list[s.sidebarIndex]
    const move = (d: number) => store.set({ sidebarIndex: Math.max(0, Math.min(list.length - 1, s.sidebarIndex + d)) })
    if (name === "up" || name === "k") return move(-1), true
    if (name === "down" || name === "j") return move(1), true
    if (name === "home") return store.set({ sidebarIndex: 0 }), true
    if (name === "end") return store.set({ sidebarIndex: list.length - 1 }), true
    if (name === "pageup") return move(-10), true
    if (name === "pagedown") return move(10), true
    if (name === "n") return ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" }), true
    if (!cur) return false
    if (name === "return" || name === "space" || name === "right" || name === "l") {
      ctl.openChat({ session_id: cur.session_id, title: cur.title })
      return true
    }
    const sid = cur.session_id
    if (!sid) {
      if (["r", "p", "a", "delete", "backspace"].includes(name)) ctl.toast("Your main chat stays put: it can't be renamed, pinned or removed.")
      return ["r", "p", "a", "delete", "backspace"].includes(name)
    }
    if (name === "r") {
      ctl.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: cur.title, action: "rename", target: sid })
      return true
    }
    if (name === "p") return ctl.sessionOp(cur.pinned ? "unpin" : "pin", sid), true
    if (name === "a")
      return (
        ctl.setOverlay({ kind: "confirm", title: "Archive this chat?", body: `“${cur.title}” moves out of your list. Ctrl+Z right after brings it back; later, restore it on muse.ai.`, confirm: "Archive", run: () => ctl.sessionOp("archive", sid) }),
        true
      )
    if (name === "delete" || (name === "backspace" && shift) || name === "x")
      return (
        ctl.setOverlay({ kind: "confirm", title: "Delete this chat?", body: `“${cur.title}” and its messages are deleted for good.`, confirm: "Delete", danger: true, run: () => ctl.sessionOp("delete", sid) }),
        true
      )
    return false
  }

  function listKey(name: string): boolean {
    const s = store.get()
    const v = s.view as Exclude<View, "chat">
    const n = panelItems(s, v).length
    // Data can shrink under a stored index (a refresh, a delete).
    const cur = Math.min(s.selected[v], Math.max(0, n - 1))
    const set = (i: number) => store.set({ selected: { ...s.selected, [v]: Math.max(0, Math.min(n - 1, i)) } })
    if (name === "up" || name === "k") return set(cur - 1), true
    if (name === "down" || name === "j") return set(cur + 1), true
    if (name === "home" || name === "g") return set(0), true
    if (name === "end") return set(n - 1), true
    if (name === "pageup") return set(cur - 5), true
    if (name === "pagedown") return set(cur + 5), true
    return panelAction(name)
  }

  useKeyboard((key) => {
    if (key.defaultPrevented || key.eventType === "release") return
    const s = store.get()
    const name = key.name
    const done = () => key.preventDefault()
    if (key.ctrl && name === "q") return done(), ctl.onQuit()
    if (s.phase !== "ready") {
      if (key.ctrl && name === "c") return done(), ctl.onQuit()
      return
    }
    // Cmd+C only arrives where the terminal forwards it (kitty keyboard protocol). Some
    // terminals reserve plain Ctrl+Insert for their own copy, so Shift is optional there.
    const copyKey = (key.super && name === "c") || (key.ctrl && key.shift && name === "c") || (key.ctrl && name === "insert")
    if (copyKey && !s.overlay) {
      done()
      const copied = copySelection()
      if (name === "insert") renderer.clearSelection()
      if (!copied) ctl.setOverlay({ kind: "copy" })
      return
    }
    if (key.ctrl && name === "c") {
      done()
      if (s.overlay) return ctl.setOverlay(null)
      if (composer.current?.clear()) return
      return ctl.onQuit()
    }
    // Ctrl+G stops or cancels dictation even with an overlay open; starting needs the message box.
    if (key.ctrl && name === "g") {
      if (s.dictation !== "idle") return done(), ctl.toggleDictation()
      if (!s.overlay && s.view === "chat" && s.focus === "composer") return done(), ctl.toggleDictation()
    }
    // Ctrl+T hangs up even with an overlay open; starting needs the chat view and no overlay.
    if (key.ctrl && name === "t") {
      if (s.voiceCall !== "idle") return done(), void ctl.stopVoiceCall()
      if (!s.overlay && s.view === "chat") return done(), void ctl.startVoiceCall()
    }
    if (s.overlay) {
      if (name === "escape") {
        done()
        ctl.setOverlay(null)
      } else if (s.overlay.kind === "help" && (name === "q" || name === "f1" || name === "?")) {
        done()
        ctl.setOverlay(null)
      }
      return
    }
    if (key.ctrl && (name === "k" || name === "p")) return done(), ctl.setOverlay({ kind: "palette", query: "" })
    if (key.ctrl && name === "n") return done(), ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" })
    if (key.ctrl && name === "b") return done(), store.set({ sidebarOpen: !docked, sidebarPeek: false })
    if (key.ctrl && name === "z" && ctl.canUndo()) return done(), void ctl.undoArchive()
    if (key.ctrl && name === "r" && s.view === "chat") {
      done()
      const sel = renderer.getSelection()
      const seq = sel?.getSelectedText().trim() ? selectedMessage(sel) : null
      if (seq === null || !ctl.quoteSelection(seq)) return ctl.quoteMessage()
      renderer.clearSelection()
      return
    }
    if (name === "f1") return done(), ctl.setOverlay({ kind: "help" })
    if (name === "f2" && s.approvals.length) return done(), ctl.setOverlay({ kind: "approvals" })
    const digit = /^[1-7]$/.test(name) ? Number(name) : 0
    if (digit && (key.meta || key.option || s.focus !== "composer")) return done(), ctl.go(VIEWS[digit - 1]!.id)
    // Tab completes a slash command; the composer handles that itself.
    if (name === "tab" && s.focus === "composer" && composer.current?.menuOpen()) return
    if (name === "tab" && !key.ctrl) {
      done()
      if (s.focus === "sidebar") return store.set({ focus: s.view === "chat" ? "composer" : "list" })
      if (showSidebar) return store.set({ focus: "sidebar" })
      if (dims.width >= SIDEBAR_MIN) return store.set({ sidebarPeek: true, focus: "sidebar" })
      return
    }
    if (s.focus === "sidebar") {
      if (name === "escape") return done(), store.set({ focus: s.view === "chat" ? "composer" : "list" })
      if (sidebarKey(name, key.shift)) return done()
      return
    }
    if (s.view === "chat") {
      if (name === "pageup") return done(), void pageUp()
      if (name === "pagedown") {
        done()
        const sb = transcript.current
        if (sb) sb.scrollBy(Math.max(3, Math.floor(sb.viewport.height * 0.8)))
        return
      }
      if (key.ctrl && name === "end") return done(), transcript.current?.scrollTo(Infinity)
      return
    }
    if (s.focus === "list") {
      if (name === "escape") {
        done()
        if (s.view === "mail" && s.mailThread.status !== "idle") return store.set({ mailThread: { status: "idle" } })
        return ctl.go("chat")
      }
      if (name === "?" || (key.shift && name === "/")) return done(), ctl.setOverlay({ kind: "help" })
      if (listKey(name)) return done()
    }
  })

  if (phase !== "ready") return <Splash />

  return (
    <box width="100%" height="100%" flexDirection="column" backgroundColor={theme.bg}>
      <box flexDirection="column" flexGrow={1} minHeight={0}>
        <box opacity={overlay ? 0.44 : 1} flexShrink={0}><Header width={dims.width} divider={!compact || view !== "chat"} /></box>
        <box flexDirection="row" flexGrow={1} minHeight={0} opacity={overlay ? 0.14 : 1}>
          {docked ? (peek ? <box width={sidebarWidth} flexShrink={0} /> : <Sidebar width={sidebarWidth} />) : null}
          <box flexDirection="column" flexGrow={1} minWidth={0}>
            {view === "chat" ? (
              <>
                <ChatHeading width={mainWidth} inset={chatInset} top={docked ? 2 : dims.height >= 24 ? 1 : 0} docked={docked} />
                <Transcript ref={transcript} inset={chatInset} compact={compact} />
                <ApprovalBar width={chatWidth} inset={chatInset} />
                <Composer ref={composer} width={mainWidth} inset={chatInset} compact={compact} inlineSend={inlineSend} focused={focus === "composer" && !overlay} />
              </>
            ) : (
              <Panel view={view} width={mainWidth - 4} />
            )}
          </box>
          {peek ? (
            <box position="absolute" left={0} top={0} width="100%" height="100%" flexDirection="row" justifyContent="center" backgroundColor={theme.bg} zIndex={10}>
              <Sidebar width={Math.min(dims.width, 92)} picker />
            </box>
          ) : null}
        </box>
        {!peek ? (
          <box opacity={overlay ? 0 : 1} flexShrink={0} marginLeft={alignedFooter ? dims.width - mainWidth + chatInset : 0} marginRight={alignedFooter ? chatInset : 0}>
            <StatusBar width={alignedFooter ? chatWidth : dims.width} inlineSend={inlineSend} aligned={alignedFooter} />
          </box>
        ) : null}
      </box>
      <Toasts />
      <Overlay />
    </box>
  )
}
