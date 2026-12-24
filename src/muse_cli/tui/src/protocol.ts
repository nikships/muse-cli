export type Chat = { session_id: string | null; title: string }

export type Session = {
  session_id: string | null
  title: string
  is_thread: boolean
  pinned: boolean
  archived: boolean
  updated_at_ms: number
  unread: number
}

export type FileRef = {
  path: string
  kind?: string
  mime?: string
  label?: string
  byte_len?: number
}

/** Quick replies the agent offered; `selected` is the one already picked, if any. */
export type Choice = { id: string; options: string[]; selected: string | null }

/** A link, browser task or other widget the agent showed, drawn as a small card. */
export type Card = {
  id: string | null
  kind: string
  title: string
  subtitle: string | null
  url: string | null
  status: string | null
}

export type Message = {
  seq: number
  id: string
  role: "user" | "assistant"
  text: string
  at_ms: number
  final: boolean
  push: boolean
  /** Said before the work ("Let me look"); the answer is still to come. */
  commentary?: boolean
  /** The id of the message this one replies to, when the server reports one. */
  reply_to?: string | null
  files: FileRef[]
  choices?: Choice[]
  card?: Card | null
  /** An image, file or card the agent added after its text, not a reply of its own. */
  widget?: boolean
}

export type ConnectionState = "connecting" | "online" | "offline" | "auth_needed"

export type ErrorKind = "auth" | "not_found" | "gateway" | "timeout" | "bad_request" | "internal" | "bridge"

export type BridgeErrorShape = { kind: ErrorKind; message: string; status?: number; code?: string }

export type FeedUnit = {
  id: string
  title: string
  date?: string
  edition?: string
  summary?: string
  reaction?: string | null
  emoji?: string | null
  kicker?: string | null
  category?: string | null
  source?: string | null
  why?: string | null
}

export type Goal = { id: string; title: string; status?: string; subtitle?: string }
export type Idea = { id: string; title: string; section?: string; summary?: string }
export type Task = {
  id: string
  title: string
  mode?: string
  enabled?: boolean
  pausable?: boolean
  schedule?: string
  next_run?: string | null
  timezone?: string
}
export type TaskRun = {
  run_id: string
  job_id: string
  status?: string
  trigger?: string
  scheduled?: string | null
  summary?: string | null
  error?: string | null
}
export type MailThread = {
  id: string
  subject?: string
  messages?: number
  participants?: unknown
  last_from?: string
  last_date?: string | null
  preview?: string
}
export type MailMessage = {
  id: string
  thread_id?: string
  direction?: string
  from?: string
  to?: unknown
  subject?: string
  date?: string | null
  text?: string
  attachments?: { index: number; filename?: string; mime?: string; size?: number }[]
}
export type ChatFile = FileRef & { seq?: number; message_id?: string }

/** One decision the server offers; `kind` is what goes back to it. */
export type ApprovalOption = { kind: string; label: string; scope?: string | null }
export type ApprovalDetail = { label: string; value: string }

/** A pending approval from the sentinel service (what the agent wants to do). */
export type Approval = {
  id: string
  session_id: string | null
  title: string
  action: string
  summary: string
  details: ApprovalDetail[]
  expires_at_ms: number | null
  revision: number | null
  options: ApprovalOption[]
}

export type Events = {
  ready: { version: string; demo: boolean }
  connection: { state: ConnectionState; detail?: string }
  message: { session_id: string | null; message: Message }
  draft: { session_id: string | null; message: Message }
  thinking: { session_id: string | null; since_ms: number }
  idle: { session_id: string | null; replied: boolean }
  unread: unknown
  approvals: { pending: Approval[] }
  dictation: { recording_id: string } & (
    | { state: "installing" }
    | { state: "recording" }
    | { state: "partial" | "done"; text: string }
    | { state: "error"; message: string; kind: "auth" | "dictation" }
  )
  voice_call: { attempt_id: string } & (
    | { state: "connecting" | "installing" | "active" }
    | { state: "ended"; reason: string }
    | { state: "error"; message: string; kind?: "auth" }
  )
  log: { level: string; text: string }
  exit: { code: number | null; reason: string }
}

export type Methods = {
  connect: [{}, { vm_id?: string; chat: Chat; identity?: any }]
  login: [{}, { ok: boolean; log: string }]
  sessions: [{ archived?: boolean }, { sessions: Session[] }]
  open: [{ session_id: string | null; title: string; limit?: number }, { chat: Chat; messages: Message[] }]
  history: [{ limit?: number; before_seq?: number }, { messages: Message[] }]
  send: [{ text: string; in_reply_to?: string }, { sent: boolean; baseline: number }]
  new_chat: [{ title?: string }, { chat: Chat }]
  session_op: [{ op: string; session_id: string; title?: string }, any]
  status: [{}, { vm_id?: string; sessions?: number; unread?: any; identity?: any }]
  feed: [{ limit?: number }, { units: FeedUnit[] }]
  feed_react: [{ unit: string; reaction: string }, any]
  goals: [{}, { goals: Goal[] }]
  goal: [{ id: string }, any]
  ideas: [{}, { ideas: Idea[] }]
  idea: [{ id: string }, any]
  idea_exec: [{ id: string }, any]
  tasks: [{}, { tasks: Task[] }]
  task_runs: [{ job?: string; limit?: number }, { runs: TaskRun[] }]
  task_pause: [{ id: string }, any]
  task_resume: [{ id: string }, any]
  email: [{}, { mailbox?: any; threads: MailThread[] }]
  email_thread: [{ id: string }, { messages: MailMessage[] }]
  files: [{ limit?: number }, { files: ChatFile[] }]
  download: [{ path: string; byte_len?: number; dir?: string }, { rows: { path: string; file?: string; bytes?: number; error?: string; skipped?: string }[] }]
  approvals: [{}, { pending: Approval[] }]
  approval_decide: [{ id: string; decision: string; revision?: number | null; scope?: string | null }, { ok: boolean }]
  dictation_start: [{ recording_id: string }, { starting: boolean }]
  dictation_stop: [{ recording_id: string; cancel?: boolean }, { stopping: boolean }]
  voice_call_start: [{ attempt_id: string }, null]
  voice_call_stop: [{ attempt_id: string }, { stopping: boolean }]
  ping: [{}, { pong: boolean }]
  shutdown: [{}, {}]
}
