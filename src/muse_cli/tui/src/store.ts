import { useSyncExternalStore } from "react"
import type {
  Approval,
  Chat,
  ChatFile,
  ConnectionState,
  FeedUnit,
  Goal,
  Idea,
  MailMessage,
  MailThread,
  Message,
  Session,
  Task,
  TaskRun,
} from "./protocol"

export type View = "chat" | "feed" | "goals" | "ideas" | "tasks" | "mail" | "files"

export const VIEWS: { id: View; label: string; icon: string; hint: string }[] = [
  { id: "chat", label: "Chat", icon: "▱", hint: "Talk with your Muse" },
  { id: "feed", label: "Feed", icon: "≡", hint: "Your daily editions" },
  { id: "goals", label: "Goals", icon: "◎", hint: "What you're working toward" },
  { id: "ideas", label: "Ideas", icon: "✦", hint: "Things your Muse can do" },
  { id: "tasks", label: "Tasks", icon: "◷", hint: "Reminders and recurring jobs" },
  { id: "mail", label: "Mail", icon: "@", hint: "Muse Mail inbox" },
  { id: "files", label: "Files", icon: "▤", hint: "Images and files in this chat" },
]

// `off`: the account doesn't have this feature, so retrying won't help.
export type Loadable<T> = { status: "idle" | "loading" | "ready" | "error"; data?: T; error?: string; off?: boolean; at?: number }

export type Toast = { id: number; text: string; level: "info" | "success" | "error"; at: number }
export type DetailBody = string | { task: Task; runs: TaskRun[] }

export type Overlay =
  | null
  | { kind: "palette"; query: string }
  | { kind: "help" }
  | { kind: "copy" }
  | { kind: "prompt"; title: string; placeholder: string; initial: string; action: "new_chat" | "rename"; target?: string }
  | { kind: "confirm"; title: string; body: string; confirm: string; danger?: boolean; run: () => void }
  | { kind: "detail"; title: string; subtitle?: string; body: DetailBody; loading?: boolean }
  | { kind: "quote" }
  | { kind: "approvals" }

export type BootPhase = "starting" | "connecting" | "auth" | "ready" | "fatal"

export type Pending = { key: string; text: string; at_ms: number; failed?: boolean; reply_to?: string | null }
export type DictationState = "idle" | "starting" | "recording" | "stopping"

/** A message the next send replies to; its preview text comes from `messages`. */
export type Quote = { id: string; role: "user" | "assistant" }

export type VoiceCallState = "idle" | "connecting" | "installing" | "active" | "ending"

export type State = {
  phase: BootPhase
  phaseDetail: string
  version: string
  demo: boolean
  connection: ConnectionState
  connectionDetail: string
  vmId: string
  identity: any
  chat: Chat
  sessions: Loadable<Session[]>
  messages: Message[]
  historyLoading: boolean
  draft: Message | null
  thinkingSince: number | null
  awaiting: boolean
  pending: Pending[]
  dictation: DictationState
  /** The latest non-final transcript while the user is speaking. */
  dictationPartial: string
  /** Final text waiting for the message box, which only exists in Chat. */
  dictationDraft: string | null
  /** The message the next send will quote, shown above the message box. */
  quote: Quote | null
  /** A voice call with Muse; the bridge owns the media session. */
  voiceCall: VoiceCallState
  view: View
  focus: "composer" | "sidebar" | "list"
  /** null shows the rail in wide chats only; Ctrl+B pins it open or shut. */
  sidebarOpen: boolean | null
  /** The full conversation picker, shown only while it has focus. */
  sidebarPeek: boolean
  sidebarIndex: number
  overlay: Overlay
  toasts: Toast[]
  unread: number
  approvals: Approval[]
  feed: Loadable<FeedUnit[]>
  goals: Loadable<Goal[]>
  ideas: Loadable<Idea[]>
  tasks: Loadable<{ tasks: Task[]; runs: TaskRun[] }>
  mail: Loadable<{ mailbox: any; threads: MailThread[] }>
  mailThread: Loadable<MailMessage[]> & { id?: string }
  files: Loadable<ChatFile[]>
  selected: Record<View, number>
  loginBusy: boolean
}

// Below SIDEBAR_AUTO columns the chat list hides unless asked for; below SIDEBAR_MIN it never fits.
export const SIDEBAR_AUTO = 144
export const SIDEBAR_MIN = 60

export function sidebarVisible(s: Pick<State, "sidebarOpen" | "sidebarPeek" | "view">, width: number): boolean {
  if (width < SIDEBAR_MIN) return false
  return s.sidebarPeek || (s.sidebarOpen ?? (s.view === "chat" && width >= SIDEBAR_AUTO))
}

export function initialState(): State {
  return {
    phase: "starting",
    phaseDetail: "Starting up",
    version: "",
    demo: false,
    connection: "connecting",
    connectionDetail: "",
    vmId: "",
    identity: null,
    chat: { session_id: null, title: "main chat" },
    sessions: { status: "idle" },
    messages: [],
    historyLoading: false,
    draft: null,
    thinkingSince: null,
    awaiting: false,
    pending: [],
    dictation: "idle",
    dictationPartial: "",
    dictationDraft: null,
    quote: null,
    voiceCall: "idle",
    view: "chat",
    focus: "composer",
    sidebarOpen: null,
    sidebarPeek: false,
    sidebarIndex: 0,
    overlay: null,
    toasts: [],
    unread: 0,
    approvals: [],
    feed: { status: "idle" },
    goals: { status: "idle" },
    ideas: { status: "idle" },
    tasks: { status: "idle" },
    mail: { status: "idle" },
    mailThread: { status: "idle" },
    files: { status: "idle" },
    selected: { chat: 0, feed: 0, goals: 0, ideas: 0, tasks: 0, mail: 0, files: 0 },
    loginBusy: false,
  }
}

export class Store {
  private state: State
  private listeners = new Set<() => void>()

  constructor(state: State = initialState()) {
    this.state = state
  }

  get = (): State => this.state

  set = (patch: Partial<State> | ((s: State) => Partial<State>)) => {
    const next = typeof patch === "function" ? patch(this.state) : patch
    this.state = { ...this.state, ...next }
    for (const l of this.listeners) l()
  }

  subscribe = (l: () => void) => {
    this.listeners.add(l)
    return () => this.listeners.delete(l)
  }
}

export function useStore<T>(store: Store, select: (s: State) => T): T {
  return useSyncExternalStore(store.subscribe, () => select(store.get()))
}

// Insert or replace by seq, keep seq order. A widget that changes (a browser
// task finishing) comes back with a new seq but the same card id; keep the latest.
export function mergeMessages(list: Message[], incoming: Message[]): Message[] {
  if (!incoming.length) return list
  const bySeq = new Map(list.map((m) => [m.seq, m]))
  for (const m of incoming) bySeq.set(m.seq, m)
  const sorted = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
  const latest = new Map<string, number>()
  for (const m of sorted) if (m.card?.id) latest.set(m.card.id, m.seq)
  return latest.size ? sorted.filter((m) => !m.card?.id || latest.get(m.card.id) === m.seq) : sorted
}
