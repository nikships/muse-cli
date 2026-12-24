import { Bridge, BridgeError } from "./bridge"
import { sortTasks } from "./format"
import type { Approval, ApprovalOption, Chat, Events, Message, Task, TaskRun } from "./protocol"
import { Store, VIEWS, mergeMessages, type DetailBody, type Overlay, type Quote, type State, type Toast, type View } from "./store"

const HISTORY = 60

export function approvalExpired(a: Approval, now = Date.now()) {
  return a.expires_at_ms !== null && a.expires_at_ms > 0 && a.expires_at_ms <= now
}

export function sameApprovalOption(a: ApprovalOption, b: ApprovalOption) {
  return a.kind === b.kind && (a.scope ?? null) === (b.scope ?? null)
}

function sameApproval(a: Approval, b: Approval) {
  return a.id === b.id && a.revision === b.revision && a.session_id === b.session_id &&
    a.title === b.title && a.action === b.action && a.summary === b.summary && a.expires_at_ms === b.expires_at_ms &&
    a.details.length === b.details.length &&
    a.details.every((d, i) => d.label === b.details[i]?.label && d.value === b.details[i]?.value) &&
    a.options.length === b.options.length &&
    a.options.every((o, i) => sameApprovalOption(o, b.options[i]!) && o.label === b.options[i]!.label)
}

export class Controller {
  private toastId = 1
  private unsubs: (() => void)[] = []
  private recordingId: string | null = null
  private dictationTimer?: ReturnType<typeof setTimeout>
  private voiceAttempt: string | null = null
  onQuit: () => void = () => {}

  constructor(
    public bridge: Bridge,
    public store: Store,
  ) {
    this.wire()
  }

  get s(): State {
    return this.store.get()
  }

  private wire() {
    const b = this.bridge
    this.unsubs.push(
      b.on("ready", (d) => this.store.set({ version: d.version, demo: d.demo })),
      b.on("connection", (d) => {
        const was = this.s.connection
        this.store.set({ connection: d.state, connectionDetail: d.detail ?? "" })
        if (this.s.phase !== "ready") return
        if (d.state === "offline" && was !== "offline") this.toast("Lost the connection. Reconnecting…", "error")
        if (d.state === "online" && was === "offline") this.toast("Back online", "success")
        if (d.state === "auth_needed") this.askLogin()
      }),
      b.on("message", (d) => {
        if (!this.isActive(d.session_id)) return
        this.receive(d.message)
      }),
      b.on("draft", (d) => {
        if (!this.isActive(d.session_id)) return
        this.store.set({ draft: d.message, thinkingSince: null })
      }),
      b.on("thinking", (d) => {
        if (!this.isActive(d.session_id)) return
        this.store.set({ thinkingSince: d.since_ms || Date.now(), awaiting: true })
      }),
      b.on("idle", (d) => {
        if (!this.isActive(d.session_id)) return
        const hadDraft = this.s.draft
        this.store.set({ awaiting: false, thinkingSince: null, draft: null })
        if (!d.replied && !hadDraft) this.toast("No reply yet. Your Muse may answer later; it will show up here.", "info")
      }),
      b.on("dictation", (d) => {
        if (d.recording_id !== this.recordingId) return
        if (d.state === "installing") {
          this.toast("Installing voice support for dictation…", "info")
          return
        }
        if (d.state === "recording") {
          if (this.s.dictation === "starting") this.store.set({ dictation: "recording" })
          return
        }
        if (d.state === "partial") {
          this.store.set({ dictationPartial: d.text })
          return
        }
        this.resetDictation()
        if (d.state === "error") {
          if (d.kind === "auth") this.askLogin()
          this.toast(d.message, "error")
          return
        }
        const text = d.text.trim()
        if (!text) {
          this.toast("Didn't catch any speech.", "info")
          return
        }
        this.store.set({ dictationDraft: text })
        if (this.s.view !== "chat") this.toast("Transcript ready in Chat.", "info")
      }),
      b.on("unread", (d: any) => {
        const n = countUnread(d)
        if (n === null) return
        const changed = n !== this.s.unread
        this.store.set({ unread: n })
        // A reply in a side chat you aren't viewing only shows up as this count; refresh the list's badges.
        if (changed && this.s.phase === "ready") this.refreshSessions()
      }),
      b.on("approvals", (d) => {
        const pending = Array.isArray(d.pending) ? d.pending : []
        // Pop the picker for a new request, but don't fight someone who closed it.
        this.applyApprovals(pending, true)
      }),
      b.on("voice_call", (d) => this.onVoiceCall(d)),
      b.on("log", (d) => this.toast(d.text, d.level === "error" ? "error" : "info")),
      b.on("exit", () => {
        this.resetDictation()
        this.store.set({ phase: "fatal", phaseDetail: "The muse-cli bridge stopped. See ~/.config/muse-cli/tui.log." })
      }),
    )
  }

  private isActive(sessionId: string | null | undefined) {
    return (sessionId ?? null) === (this.s.chat.session_id ?? null)
  }

  private receive(m: Message) {
    this.store.set((s) => {
      let pending = s.pending
      if (m.role === "user") {
        const i = pending.findIndex((p) =>
          p.text.trim() === m.text.trim() && (p.reply_to || null) === (m.reply_to || null))
        if (i >= 0) pending = pending.filter((_, j) => j !== i)
      }
      const replyLanded = m.role === "assistant" && !m.push && !m.widget && !m.commentary
      const draft = s.draft && (s.draft.seq === m.seq || s.draft.id === m.id || replyLanded) ? null : s.draft
      return {
        messages: mergeMessages(s.messages, [m]),
        pending,
        draft,
        thinkingSince: replyLanded ? null : s.thinkingSince,
        // The bridge keeps listening a little longer for follow-ups, but the reply is here.
        awaiting: replyLanded ? false : s.awaiting,
      }
    })
  }

  toast(text: string, level: Toast["level"] = "info") {
    const id = this.toastId++
    this.store.set((s) => ({ toasts: [...s.toasts.slice(-3), { id, text, level, at: Date.now() }] }))
    setTimeout(() => this.store.set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) })), level === "error" ? 6000 : 3500)
  }

  async boot() {
    this.store.set({ phase: "connecting", phaseDetail: "Signing in to muse.ai" })
    try {
      const res = await this.bridge.request("connect", {}, 90_000)
      this.store.set({ vmId: res.vm_id ?? "", identity: res.identity ?? null, phaseDetail: "Opening your chat" })
      await this.openChat(res.chat, { quiet: true })
      this.store.set({ phase: "ready", connection: "online" })
      this.refreshSessions()
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "auth") {
        this.store.set({ phase: "auth", phaseDetail: e.message })
      } else {
        this.store.set({ phase: "fatal", phaseDetail: errText(e) })
      }
    }
  }

  async login() {
    if (this.s.loginBusy) return
    this.store.set({ loginBusy: true, phaseDetail: "Reading your muse.ai login from the browser…" })
    try {
      const res = await this.bridge.request("login", {}, 180_000)
      if (res.ok) {
        this.toast("Signed in", "success")
        this.store.set({ loginBusy: false, overlay: null })
        if (this.s.phase !== "ready") await this.boot()
      } else {
        const last = res.log.trim().split("\n").filter(Boolean).slice(0, 3).join(" ")
        this.store.set({ loginBusy: false, phaseDetail: last || "Could not read a muse.ai login." })
        this.toast("Sign-in failed. Log in at muse.ai in your browser, then try again.", "error")
      }
    } catch (e) {
      this.store.set({ loginBusy: false, phaseDetail: errText(e) })
    }
  }

  askLogin() {
    this.setOverlay({
      kind: "confirm",
      title: "Your muse.ai login expired",
      body: "Read a fresh login from your browser now? Log in at muse.ai first if you signed out there.",
      confirm: "Sign in",
      run: () => this.login(),
    })
  }

  async refreshSessions() {
    this.store.set((s) => ({ sessions: { ...s.sessions, status: s.sessions.data ? "ready" : "loading" } }))
    try {
      const res = await this.bridge.request("sessions", { archived: false })
      const idx = res.sessions.findIndex((x) => (x.session_id ?? null) === (this.s.chat.session_id ?? null))
      this.store.set((s) => ({
        sessions: { status: "ready", data: res.sessions, at: Date.now() },
        sidebarIndex: s.focus === "sidebar" ? Math.min(s.sidebarIndex, Math.max(0, res.sessions.length - 1)) : Math.max(0, idx),
      }))
    } catch (e) {
      this.store.set((s) => ({ sessions: { ...s.sessions, status: "error", error: errText(e) } }))
    }
  }

  async openChat(chat: Chat, opts: { quiet?: boolean } = {}) {
    if (!chat.session_id) chat = { session_id: null, title: "main chat" }
    const same = (chat.session_id ?? null) === (this.s.chat.session_id ?? null) && this.s.messages.length > 0
    this.store.set({
      chat,
      historyLoading: !same,
      messages: same ? this.s.messages : [],
      draft: null,
      thinkingSince: null,
      awaiting: false,
      pending: [],
      quote: null,
      files: { status: "idle" },
      view: "chat",
      focus: "composer",
    })
    try {
      const res = await this.bridge.request("open", { session_id: chat.session_id, title: chat.title, limit: HISTORY })
      if ((this.s.chat.session_id ?? null) !== (res.chat.session_id ?? null)) return
      this.store.set((s) => ({ chat: res.chat, messages: mergeMessages(s.messages, res.messages), historyLoading: false }))
      const idx = (this.s.sessions.data ?? []).findIndex((x) => (x.session_id ?? null) === (res.chat.session_id ?? null))
      if (idx >= 0) this.store.set({ sidebarIndex: idx })
      if (!opts.quiet) this.markSeen(res.chat.session_id)
    } catch (e) {
      this.store.set({ historyLoading: false })
      if (e instanceof BridgeError && e.kind === "not_found" && chat.session_id) {
        this.toast(`"${chat.title}" was deleted. Back to your main chat.`, "error")
        await this.openChat({ session_id: null, title: "main chat" })
        this.refreshSessions()
        return
      }
      if (opts.quiet) throw e
      this.toast(errText(e), "error")
    }
  }

  private markSeen(sessionId: string | null) {
    this.store.set((s) => ({
      sessions: s.sessions.data
        ? { ...s.sessions, data: s.sessions.data.map((x) => ((x.session_id ?? null) === (sessionId ?? null) ? { ...x, unread: 0 } : x)) }
        : s.sessions,
    }))
  }

  async loadOlder() {
    const first = this.s.messages[0]
    if (!first || this.s.historyLoading) return
    this.store.set({ historyLoading: true })
    try {
      const res = await this.bridge.request("history", { limit: HISTORY, before_seq: first.seq })
      this.store.set((s) => ({ messages: mergeMessages(s.messages, res.messages), historyLoading: false }))
      if (!res.messages.length) this.toast("That's the beginning of this chat.")
    } catch (e) {
      this.store.set({ historyLoading: false })
      this.toast(errText(e), "error")
    }
  }

  async startVoiceCall() {
    if (this.s.voiceCall !== "idle") return
    const attempt = `v${Date.now()}`
    this.voiceAttempt = attempt
    this.store.set({ voiceCall: "connecting" })
    try {
      await this.bridge.request("voice_call_start", { attempt_id: attempt }, 60_000)
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "timeout") {
        if (this.voiceAttempt === attempt) void this.stopVoiceCall()
      } else {
        this.endVoiceCall(attempt)
      }
      if (e instanceof BridgeError && e.kind === "auth") this.askLogin()
      this.toast(errText(e), "error")
    }
  }

  async stopVoiceCall() {
    if (this.s.voiceCall === "idle" || this.s.voiceCall === "ending") return
    const attempt = this.voiceAttempt
    if (!attempt) return
    const before = this.s.voiceCall
    this.store.set({ voiceCall: "ending" })
    try {
      const r = await this.bridge.request("voice_call_stop", { attempt_id: attempt }, 15_000)
      // The call may have ended on its own while the request was in flight.
      if (!r.stopping) this.endVoiceCall(attempt)
    } catch (e) {
      if (this.voiceAttempt !== attempt) return
      if (e instanceof BridgeError && e.kind === "bad_request") {
        this.endVoiceCall(attempt)
        return
      }
      // Keep the attempt: the call may still be running, and only it can stop it.
      if (this.store.get().voiceCall === "ending") this.store.set({ voiceCall: before })
      this.toast(errText(e), "error")
    }
  }

  private endVoiceCall(attempt: string | null) {
    if (attempt !== this.voiceAttempt) return
    this.voiceAttempt = null
    this.store.set({ voiceCall: "idle" })
  }

  private onVoiceCall(d: Events["voice_call"]) {
    if (d.attempt_id !== this.voiceAttempt) return
    if (d.state === "connecting" || d.state === "installing" || d.state === "active") {
      // A hang-up already in flight wins: don't flip back to "On call".
      if (this.s.voiceCall !== "ending") this.store.set({ voiceCall: d.state })
      return
    }
    this.endVoiceCall(d.attempt_id)
    if (d.state === "error") {
      if (d.kind === "auth") this.askLogin()
      this.toast(d.message || "The call failed.", "error")
    } else if (d.state === "ended" && d.reason && d.reason !== "hung up") this.toast(`Call ended: ${d.reason}.`, "info")
  }

  /** Send a message; `replyTo` names the message it quotes, if any. */
  send(raw: string, replyTo: string | null = null) {
    return this.sendMessage(raw, replyTo, false)
  }

  sendComposer(raw: string) {
    return this.sendMessage(raw, this.s.quote?.id ?? null, true)
  }

  private async sendMessage(raw: string, replyTo: string | null, fromComposer: boolean) {
    const text = raw.replace(/\s+$/, "")
    if (!text.trim()) return
    if (text.startsWith("/") && this.runSlash(text)) return
    const key = `p${Date.now()}${Math.random()}`
    this.store.set((s) => ({
      ...(fromComposer ? { quote: null } : {}),
      pending: [...s.pending, { key, text, at_ms: Date.now(), reply_to: replyTo }],
      thinkingSince: Date.now(),
      awaiting: true,
    }))
    try {
      await this.bridge.request("send", replyTo ? { text, in_reply_to: replyTo } : { text })
    } catch (e) {
      this.store.set((s) => ({
        pending: s.pending.map((p) => (p.key === key ? { ...p, failed: true } : p)),
        thinkingSince: null,
        awaiting: false,
      }))
      if (e instanceof BridgeError && e.kind === "auth") this.askLogin()
      else if (e instanceof BridgeError && e.kind === "not_found") {
        this.toast("This chat was deleted. Back to your main chat.", "error")
        await this.openChat({ session_id: null, title: "main chat" })
      } else this.toast(`Not sent: ${errText(e)}`, "error")
    }
  }

  /** The mic button and Ctrl+G: start in Chat, or stop and cancel from anywhere. */
  toggleDictation() {
    if (this.s.dictation !== "idle") return void this.stopDictation()
    if (this.s.view === "chat") void this.startDictation()
  }

  async startDictation() {
    if (this.s.dictation !== "idle") return
    const id = this.recordingId = crypto.randomUUID()
    this.store.set({ dictation: "starting", dictationPartial: "" })
    try {
      await this.bridge.request("dictation_start", { recording_id: id }, 15_000)
    } catch (e) {
      if (this.recordingId !== id) return
      this.cancelDictation(id)
      this.toast(errText(e), "error")
    }
  }

  async stopDictation() {
    const id = this.recordingId
    if (!id) return
    if (this.s.dictation !== "recording") return this.cancelDictation(id)
    this.store.set({ dictation: "stopping" })
    try {
      await this.bridge.request("dictation_stop", { recording_id: id }, 15_000)
      if (this.recordingId !== id) return
      this.dictationTimer = setTimeout(() => {
        this.cancelDictation(id)
        this.toast("No transcript came back. Try again.", "error")
      }, 35_000)
    } catch (e) {
      if (this.recordingId !== id) return
      this.cancelDictation(id)
      this.toast(errText(e), "error")
    }
  }

  private resetDictation() {
    clearTimeout(this.dictationTimer)
    this.recordingId = null
    this.store.set({ dictation: "idle", dictationPartial: "" })
  }

  private cancelDictation(id: string) {
    this.resetDictation()
    void this.bridge.request("dictation_stop", { recording_id: id, cancel: true }, 15_000).catch(() => {})
  }

  private applyApprovals(pending: Approval[], autoOpen = false) {
    this.store.set((s) => {
      const previous = new Map(s.approvals.map((a) => [a.id, a]))
      const now = Date.now()
      // Keep identity across identical refreshes. A changed card is a new review snapshot.
      const approvals = pending.filter((a) => !approvalExpired(a, now)).map((a) => {
        const old = previous.get(a.id)
        return old && sameApproval(old, a) ? old : a
      })
      const next: Partial<State> = { approvals }
      if (s.overlay?.kind === "approvals" && approvals.length === 0) next.overlay = null
      else if (autoOpen && !s.overlay && approvals.some((a) => !previous.has(a.id))) next.overlay = { kind: "approvals" }
      return next
    })
  }

  async refreshApprovals() {
    try {
      const res = await this.bridge.request("approvals", {})
      this.applyApprovals(Array.isArray(res.pending) ? res.pending : [])
    } catch (e) {
      this.toast(`Could not refresh approvals: ${errText(e)}`, "error")
    }
  }

  async decideApproval(a: Approval, option: ApprovalOption) {
    const latest = this.s.approvals.find((x) => x.id === a.id)
    if (!latest || approvalExpired(latest)) {
      this.toast("That approval is no longer waiting.", "info")
      return
    }
    if (latest !== a || !latest.options.some((o) => sameApprovalOption(o, option))) {
      this.toast("That approval changed. Review it again.", "info")
      return
    }
    try {
      await this.bridge.request("approval_decide", {
        id: a.id, decision: option.kind, revision: a.revision,
        ...(option.scope ? { scope: option.scope } : {}),
      })
      this.applyApprovals(this.s.approvals.filter((x) => x !== a))
      this.toast(option.kind.startsWith("allow") ? "Approved" : "Denied", "success")
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "not_found") this.toast("That approval is no longer waiting.", "info")
      else this.toast(`Could not answer the approval: ${errText(e)}`, "error")
    }
  }

  retry(key: string) {
    const p = this.s.pending.find((x) => x.key === key)
    if (!p) return
    this.store.set((s) => ({ pending: s.pending.filter((x) => x.key !== key) }))
    this.send(p.text, p.reply_to ?? null)
  }

  /** Open the message picker to quote one message with the next reply. */
  quoteMessage() {
    this.setOverlay({ kind: "quote" })
  }

  /** Arm a quote for the next message; Esc clears it. */
  setQuote(q: Quote | null) {
    if (q) this.store.set({ quote: q, overlay: null, focus: "composer", sidebarPeek: false })
    else this.store.set({ quote: null })
  }

  /** Quote the whole message a selection came from; `seq` names its row. */
  quoteSelection(seq: number): boolean {
    const m = this.s.messages.find((x) => x.seq === seq)
    if (!m?.id) return false
    this.setQuote({ id: m.id, role: m.role })
    return true
  }

  // Slash commands typed in the composer. Returns true when handled.
  runSlash(line: string): boolean {
    const [cmd, ...rest] = line.slice(1).split(/\s+/)
    const arg = rest.join(" ").trim()
    const c = (cmd ?? "").toLowerCase()
    const view = VIEWS.find((v) => v.id === c || v.label.toLowerCase() === c || (c === "email" && v.id === "mail"))
    if (view) {
      this.go(view.id)
      return true
    }
    switch (c) {
      case "new":
        if (arg) this.newChat(arg)
        else this.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" })
        return true
      case "main":
        this.openChat({ session_id: null, title: "main chat" })
        return true
      case "chats":
        this.store.set({ sidebarPeek: true, focus: "sidebar" })
        return true
      case "rename":
        if (!this.s.chat.session_id) {
          this.toast("The main chat can't be renamed.")
          return true
        }
        if (arg) this.sessionOp("rename", this.s.chat.session_id, arg)
        else this.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: this.s.chat.title, action: "rename" })
        return true
      case "login":
        this.login()
        return true
      case "help":
      case "?":
        this.setOverlay({ kind: "help" })
        return true
      case "quit":
      case "exit":
        this.onQuit()
        return true
      case "history":
        this.loadOlder()
        return true
    }
    return false
  }

  async newChat(title?: string) {
    try {
      const res = await this.bridge.request("new_chat", { title: title || undefined })
      this.toast(`Started "${res.chat.title}"`, "success")
      await this.openChat(res.chat)
      this.refreshSessions()
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  // The chat list never shows archived chats, so an archive is only undoable right away.
  private archived: { sid: string; until: number } | null = null

  canUndo() {
    return !!this.archived && Date.now() < this.archived.until
  }

  async undoArchive() {
    if (!this.canUndo()) return
    const sid = this.archived!.sid
    this.archived = null
    await this.sessionOp("unarchive", sid)
  }

  async sessionOp(op: "rename" | "pin" | "unpin" | "archive" | "unarchive" | "delete", sessionId: string, title?: string) {
    try {
      await this.bridge.request("session_op", { op, session_id: sessionId, title })
      const verb = { rename: "Renamed", pin: "Pinned", unpin: "Unpinned", archive: "Archived", unarchive: "Restored", delete: "Deleted" }[op]
      if (op === "archive") {
        this.archived = { sid: sessionId, until: Date.now() + 10_000 }
        this.toast("Archived. Press Ctrl+Z to undo.", "success")
      } else this.toast(verb, "success")
      if ((op === "delete" || op === "archive") && sessionId === this.s.chat.session_id) {
        await this.openChat({ session_id: null, title: "main chat" })
      } else if (op === "rename" && sessionId === this.s.chat.session_id && title) {
        this.store.set((s) => ({ chat: { ...s.chat, title } }))
      }
      this.refreshSessions()
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  setOverlay(overlay: Overlay) {
    this.store.set({ overlay })
  }

  go(view: View) {
    this.store.set({ view, focus: view === "chat" ? "composer" : "list", overlay: null })
    if (view !== "chat") this.loadView(view)
  }

  async loadView(view: View, force = false) {
    const key = view as Exclude<View, "chat">
    if (view === "chat") return
    const cur = this.s[key] as any
    if (!force && cur.status === "ready" && cur.at && Date.now() - cur.at < 60_000) return
    this.store.set({ [key]: { ...cur, status: "loading" } } as any)
    try {
      let data: any
      if (view === "feed") data = (await this.bridge.request("feed", { limit: 50 })).units
      else if (view === "goals") data = (await this.bridge.request("goals", {})).goals
      else if (view === "ideas") data = (await this.bridge.request("ideas", {})).ideas
      else if (view === "tasks") {
        const [t, r] = await Promise.all([this.bridge.request("tasks", {}), this.bridge.request("task_runs", { limit: 10 })])
        data = { tasks: t.tasks, runs: r.runs }
      } else if (view === "mail") {
        const m = await this.bridge.request("email", {})
        data = { mailbox: m.mailbox, threads: m.threads }
      } else if (view === "files") data = (await this.bridge.request("files", { limit: 200 })).files
      this.store.set((s) => {
        const patch: Partial<State> = { [key]: { status: "ready", data, at: Date.now() } } as any
        if (view === "tasks" && s.tasks.data) {
          const oldTasks = sortTasks(s.tasks.data.tasks)
          const oldRuns = s.tasks.data.runs
          const curIdx = Math.min(s.selected.tasks, oldTasks.length + oldRuns.length - 1)
          const newTasks = sortTasks<Task>(data.tasks)
          const newRuns: TaskRun[] = data.runs
          let nextIdx = -1
          if (curIdx >= 0 && curIdx < oldTasks.length) {
            const id = oldTasks[curIdx]?.id
            if (id) nextIdx = newTasks.findIndex((t) => t.id === id)
          } else if (curIdx >= oldTasks.length) {
            const runId = oldRuns[curIdx - oldTasks.length]?.run_id
            if (runId) {
              const ri = newRuns.findIndex((r) => r.run_id === runId)
              if (ri >= 0) nextIdx = newTasks.length + ri
            }
          }
          if (nextIdx >= 0 && nextIdx !== s.selected.tasks) patch.selected = { ...s.selected, tasks: nextIdx }
        }
        return patch
      })
    } catch (e) {
      const off = e instanceof BridgeError && (e.code?.endsWith("_not_enabled") === true || (view === "mail" && e.code === "emailMailboxNotFound"))
      this.store.set({ [key]: { ...cur, status: "error", error: errText(e), off } } as any)
      if (e instanceof BridgeError && e.kind === "auth") this.askLogin()
    }
  }

  async showDetail(title: string, subtitle: string | undefined, load: () => Promise<DetailBody>) {
    this.setOverlay({ kind: "detail", title, subtitle, body: "", loading: true })
    // The overlay object itself is the ticket: a newer detail or a close replaces it.
    const mine = this.s.overlay
    try {
      const body = await load()
      if (this.s.overlay === mine) this.setOverlay({ kind: "detail", title, subtitle, body, loading: false })
    } catch (e) {
      if (this.s.overlay === mine) this.setOverlay({ kind: "detail", title, subtitle, body: `**Couldn't load this.** ${errText(e)}` })
    }
  }

  async react(unit: string, reaction: "like" | "love" | "dislike") {
    const prev = this.s.feed.data?.find((u) => u.id === unit)?.reaction ?? null
    const mark = (r: string | null) =>
      this.store.set((s) => ({
        feed: s.feed.data ? { ...s.feed, data: s.feed.data.map((u) => (u.id === unit ? { ...u, reaction: r } : u)) } : s.feed,
      }))
    mark(reaction)
    try {
      await this.bridge.request("feed_react", { unit, reaction })
      this.toast(reaction === "love" ? "Loved it ♥" : reaction === "like" ? "Liked" : "Got it, less like this", "success")
    } catch (e) {
      mark(prev)
      this.toast(errText(e), "error")
    }
  }

  async runIdea(id: string, title: string) {
    try {
      await this.bridge.request("idea_exec", { id })
      this.toast(`Your Muse is on it: ${title}`, "success")
      this.go("chat")
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  async toggleTask(task: Task) {
    if (task.pausable === false) {
      this.toast("This task can't be paused or resumed.")
      return
    }
    const pause = task.enabled !== false
    const label = task.title || task.id
    try {
      await this.bridge.request(pause ? "task_pause" : "task_resume", { id: task.id })
      this.toast(pause ? `Paused ${label}` : `Resumed ${label}`, "success")
      await this.loadView("tasks", true)
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  openUrl(url: string) {
    if (!/^https?:\/\//.test(url)) return
    // Not `cmd /c start`: cmd runs whatever follows an & in the link.
    const cmd = process.platform === "darwin" ? ["open", url] : process.platform === "win32" ? ["rundll32", "url.dll,FileProtocolHandler", url] : ["xdg-open", url]
    try {
      Bun.spawn(cmd, { stdin: "ignore", stdout: "ignore", stderr: "ignore" })
      this.toast("Opened in your browser")
    } catch {
      this.toast(`Couldn't open a browser: ${url}`, "error")
    }
  }

  async download(path: string, byte_len?: number) {
    this.toast("Downloading…")
    try {
      const res = await this.bridge.request("download", { path, byte_len }, 300_000)
      const row = res.rows[0]
      if (!row) return
      if (row.error) this.toast(`Download failed: ${row.error}`, "error")
      else if (row.skipped) this.toast(`Already saved: ${row.file}`)
      else this.toast(`Saved ${row.file}`, "success")
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  async openMailThread(id: string) {
    this.store.set({ mailThread: { status: "loading", id } })
    try {
      const res = await this.bridge.request("email_thread", { id })
      this.store.set({ mailThread: { status: "ready", id, data: res.messages, at: Date.now() } })
    } catch (e) {
      this.store.set({ mailThread: { status: "error", id, error: errText(e) } })
    }
  }

  dispose() {
    clearTimeout(this.dictationTimer)
    for (const u of this.unsubs) u()
  }
}

export function errText(e: unknown): string {
  if (e instanceof Error) return e.message
  return String(e)
}

export function countUnread(d: any): number | null {
  if (typeof d === "number") return d
  if (!d || typeof d !== "object") return null
  for (const k of ["total", "unread", "count", "unread_count"]) if (typeof d[k] === "number") return d[k]
  if (typeof d.counts === "object" && d.counts) {
    return Object.values(d.counts).reduce((a: number, v) => a + (typeof v === "number" ? v : 0), 0)
  }
  return null
}
