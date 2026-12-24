import { describe, expect, test } from "bun:test"
import { Bridge, BridgeError, type Transport } from "../src/bridge"
import { Controller, countUnread } from "../src/controller"
import { ago, cadence, clock, fileName, fuzzyScore, parseDate, plural, truncate, truncateTitle, when, zone } from "../src/format"
import { goalDetail, ideaDetail, runOutcome, runPreview, sortTasks, taskName } from "../src/components/Panels"
import { recallList } from "../src/components/Composer"
import { Store, mergeMessages } from "../src/store"
import { createFakeTransport } from "./fake"

function pipe() {
  const lines: ((l: string) => void)[] = []
  const closes: ((c: number | null) => void)[] = []
  const sent: string[] = []
  const t: Transport = {
    send: (l) => sent.push(l),
    onLine: (cb) => lines.push(cb),
    onClose: (cb) => closes.push(cb),
    close: () => {},
  }
  return { t, sent, push: (o: unknown) => lines.forEach((cb) => cb(JSON.stringify(o))), end: (c: number) => closes.forEach((cb) => cb(c)) }
}

const until = async (pred: () => boolean, ms = 2000) => {
  const start = Date.now()
  while (!pred()) {
    if (Date.now() - start > ms) throw new Error("timed out")
    await Bun.sleep(5)
  }
}

describe("Bridge", () => {
  test("matches responses to requests by id", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const a = b.request("ping")
    const c = b.request("sessions", { archived: false })
    const [ra, rc] = p.sent.map((l) => JSON.parse(l))
    expect(ra.method).toBe("ping")
    expect(rc.params).toEqual({ archived: false })
    p.push({ id: rc.id, result: { sessions: [] } })
    p.push({ id: ra.id, result: { pong: true } })
    expect(await a).toEqual({ pong: true })
    expect(await c).toEqual({ sessions: [] })
  })

  test("turns error responses into BridgeError with kind and status", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const r = b.request("open", { session_id: "x", title: "x" })
    p.push({ id: JSON.parse(p.sent[0]!).id, error: { kind: "not_found", message: "session not found", status: 404 } })
    const e = await r.catch((x) => x)
    expect(e).toBeInstanceOf(BridgeError)
    expect(e.kind).toBe("not_found")
    expect(e.status).toBe(404)
  })

  test("delivers events and ignores junk lines", () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const seen: any[] = []
    b.on("connection", (d) => seen.push(d))
    p.push({ event: "connection", data: { state: "online" } })
    for (const cb of [] as any[]) cb()
    ;(p as any).push("not json")
    expect(seen).toEqual([{ state: "online" }])
  })

  test("rejects pending requests when the bridge exits", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    let exit: any
    b.on("exit", (d) => (exit = d))
    const r = b.request("connect")
    p.end(1)
    const e = await r.catch((x) => x)
    expect(e.kind).toBe("bridge")
    expect(exit).toEqual({ code: 1, reason: "crashed" })
    expect((await b.request("ping").catch((x) => x)).kind).toBe("bridge")
  })

  test("times out a request that never answers", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const e = await b.request("ping", {}, 20).catch((x) => x)
    expect(e.kind).toBe("timeout")
  })
})

describe("Controller", () => {
  test("a timed-out call start keeps its attempt when the first stop also times out", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    const starting = ctl.startVoiceCall()
    const start = JSON.parse(p.sent[0]!)
    p.push({ id: start.id, error: { kind: "timeout", message: "start timed out" } })
    await starting
    const stop = JSON.parse(p.sent[1]!)
    expect(stop.method).toBe("voice_call_stop")
    expect(stop.params).toEqual(start.params)
    p.push({ id: stop.id, error: { kind: "timeout", message: "stop timed out" } })
    await until(() => store.get().voiceCall === "connecting")

    const stopping = ctl.stopVoiceCall()
    const retry = JSON.parse(p.sent[2]!)
    expect(retry.method).toBe("voice_call_stop")
    expect(retry.params).toEqual(start.params)
    p.push({ id: retry.id, result: { stopping: false } })
    await stopping
    expect(store.get().voiceCall).toBe("idle")
  })

  test("boots into the last chat with its history", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport()), store)
    await ctl.boot()
    const s = store.get()
    expect(s.phase).toBe("ready")
    expect(s.demo).toBe(true)
    expect(s.messages.map((m) => m.seq)).toEqual([10, 11, 12, 13])
    await until(() => store.get().sessions.status === "ready")
    expect(store.get().sessions.data!.length).toBe(3)
  })

  test("auth failure shows the sign-in screen, login recovers", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport({ authFails: true })), store)
    await ctl.boot()
    expect(store.get().phase).toBe("auth")
    await ctl.login()
    expect(store.get().phase).toBe("ready")
  })

  test("openUrl hands only web links to the system opener", () => {
    const ctl = new Controller(new Bridge(createFakeTransport()), new Store())
    const calls: string[][] = []
    const real = Bun.spawn
    ;(Bun as any).spawn = (cmd: string[]) => {
      calls.push(cmd)
      return {} as any
    }
    try {
      ctl.openUrl("https://example.com/x")
      ctl.openUrl("file:///etc/passwd")
      ctl.openUrl("javascript:alert(1)")
    } finally {
      ;(Bun as any).spawn = real
    }
    expect(calls.length).toBe(1)
    expect(calls[0]!.at(-1)).toBe("https://example.com/x")
    // cmd.exe would run whatever follows an & in the link.
    expect(calls[0]![0]).not.toBe("cmd")
  })

  test("send shows a pending bubble, streams a draft, then lands the reply once", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport({ streamMs: 5 })), store)
    await ctl.boot()
    const p = ctl.send("hello")
    expect(store.get().pending.map((x) => x.text)).toEqual(["hello"])
    expect(store.get().thinkingSince).not.toBeNull()
    await p
    let sawDraft = false
    await until(() => {
      if (store.get().draft) sawDraft = true
      return !store.get().awaiting
    })
    const s = store.get()
    expect(sawDraft).toBe(true)
    expect(s.pending).toEqual([])
    expect(s.draft).toBeNull()
    const tail = s.messages.slice(-2)
    expect(tail.map((m) => m.role)).toEqual(["user", "assistant"])
    expect(new Set(s.messages.map((m) => m.seq)).size).toBe(s.messages.length)
  })

  test("the reply landing ends the replying state before the bridge goes idle", async () => {
    const p = pipe()
    const store = new Store()
    new Controller(new Bridge(p.t), store)
    p.push({ event: "thinking", data: { session_id: null, since_ms: 1 } })
    expect(store.get().awaiting).toBe(true)
    p.push({ event: "message", data: { session_id: null, message: { seq: 2, id: "b", role: "assistant", text: "x", at_ms: 1, final: true, push: true, files: [] } } })
    expect(store.get().awaiting).toBe(true)
    p.push({ event: "message", data: { session_id: null, message: { seq: 2.2, id: "k", role: "assistant", text: "Let me look", at_ms: 1, final: true, push: false, commentary: true, files: [] } } })
    expect(store.get().awaiting).toBe(true)
    const card = { id: "bt", kind: "browser_task", title: "Book", subtitle: null, url: null, status: null }
    p.push({ event: "message", data: { session_id: null, message: { seq: 2.5, id: "w", role: "assistant", text: "", at_ms: 1, final: true, push: false, files: [], card, widget: true } } })
    expect(store.get().awaiting).toBe(true)
    expect(store.get().thinkingSince).not.toBeNull()
    p.push({ event: "message", data: { session_id: null, message: { seq: 3, id: "c", role: "assistant", text: "y", at_ms: 1, final: true, push: false, files: [] } } })
    expect(store.get().awaiting).toBe(false)
    expect(store.get().thinkingSince).toBeNull()
  })

  test("a new unread count refreshes the chat list badges", async () => {
    const store = new Store()
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().sessions.status === "ready")
    const lists = () => fake.sent.filter((r) => r.method === "sessions").length
    const before = lists()
    fake.emitEvent("unread", { unread_count: 5 })
    await until(() => lists() > before)
    fake.emitEvent("unread", { unread_count: 5 })
    await Bun.sleep(30)
    expect(lists()).toBe(before + 1)
  })

  test("an archive can be undone right away", async () => {
    const store = new Store()
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    expect(ctl.canUndo()).toBe(false)
    await ctl.sessionOp("archive", "s-bread")
    expect(ctl.canUndo()).toBe(true)
    await ctl.undoArchive()
    expect(ctl.canUndo()).toBe(false)
    const ops = fake.sent.filter((r) => r.method === "session_op").map((r) => r.params.op)
    expect(ops).toEqual(["archive", "unarchive"])
  })

  test("events for another chat are ignored", async () => {
    const p = pipe()
    const store = new Store()
    new Controller(new Bridge(p.t), store)
    p.push({ event: "message", data: { session_id: "other", message: { seq: 1, id: "a", role: "assistant", text: "x", at_ms: 1, final: true, push: false, files: [] } } })
    expect(store.get().messages).toEqual([])
  })

  test("a slow detail never overwrites a newer one with the same title", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(pipe().t), store)
    let release = () => {}
    const slow = ctl.showDetail("Same", undefined, () => new Promise<string>((r) => (release = () => r("old"))))
    await ctl.showDetail("Same", undefined, async () => "new")
    release()
    await slow
    expect((store.get().overlay as any).body).toBe("new")
  })

  test("a failed reaction puts the old one back", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    store.set({ feed: { status: "ready", data: [{ id: "u1", title: "t", reaction: "love" }] } })
    const done = ctl.react("u1", "dislike")
    expect(store.get().feed.data![0]!.reaction).toBe("dislike")
    const req = JSON.parse(p.sent.at(-1)!)
    p.push({ id: req.id, error: { kind: "gateway", message: "nope" } })
    await done
    expect(store.get().feed.data![0]!.reaction).toBe("love")
  })

  test("opening a deleted chat falls back to the main chat", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport()), store)
    await ctl.boot()
    await ctl.openChat({ session_id: "gone", title: "Gone" })
    expect(store.get().chat.session_id).toBeNull()
    expect(store.get().toasts.some((t) => t.text.includes("deleted"))).toBe(true)
  })

  test("slash commands switch views and never reach the agent", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await ctl.send("/goals")
    expect(store.get().view).toBe("goals")
    await until(() => store.get().goals.status === "ready")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
    await ctl.send("/new Weekend plans")
    await until(() => store.get().chat.title === "Weekend plans")
    expect(store.get().chat.session_id).toMatch(/^s-/)
  })

  test("an unknown slash line is sent as a normal message", async () => {
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), new Store())
    await ctl.boot()
    await ctl.send("/shrug at this")
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("/shrug at this")
  })

  test("toggleTask pauses or resumes pausable tasks and skips fixed ones", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    await ctl.toggleTask({ id: "once", title: "One-off", enabled: true, pausable: false })
    expect(p.sent.length).toBe(0)
    expect(store.get().toasts.some((t) => t.text.includes("can't be paused"))).toBe(true)

    const t1 = { id: "t1", title: "Briefing", enabled: true, pausable: true, next_run: "2026-12-04T08:00:00Z" }
    const t2 = { id: "t2", title: "Plants", enabled: true, pausable: true, next_run: "2026-12-04T09:00:00Z" }
    store.set({ tasks: { status: "ready", data: { tasks: [t1, t2], runs: [] } }, selected: { ...store.get().selected, tasks: 0 } })

    const pauseDone = ctl.toggleTask(t1)
    const pauseReq = JSON.parse(p.sent.at(-1)!)
    expect(pauseReq.method).toBe("task_pause")
    expect(pauseReq.params).toEqual({ id: "t1" })
    p.push({ id: pauseReq.id, result: { job_id: "t1", enabled: false, changed: true } })
    await until(() => p.sent.length >= 3)
    const tasksReq1 = JSON.parse(p.sent[1]!)
    const runsReq1 = JSON.parse(p.sent[2]!)
    const t1Paused = { ...t1, enabled: false }
    p.push({ id: tasksReq1.id, result: { tasks: [t1Paused, t2] } })
    p.push({ id: runsReq1.id, result: { runs: [] } })
    await pauseDone
    // Pausing moves t1 after enabled tasks; selection should follow t1 to index 1.
    expect(store.get().selected.tasks).toBe(1)

    // Pressing p again resumes the same selected task and follows it back to index 0.
    const selectedAfterPause = sortTasks(store.get().tasks.data!.tasks)[store.get().selected.tasks]!
    expect(selectedAfterPause.id).toBe("t1")
    const resumeDone = ctl.toggleTask(selectedAfterPause)
    const resumeReq = JSON.parse(p.sent.at(-1)!)
    expect(resumeReq.method).toBe("task_resume")
    expect(resumeReq.params).toEqual({ id: "t1" })
    p.push({ id: resumeReq.id, result: { job_id: "t1", enabled: true, changed: true } })
    await until(() => p.sent.length >= 6)
    const tasksReq2 = JSON.parse(p.sent[4]!)
    const runsReq2 = JSON.parse(p.sent[5]!)
    p.push({ id: tasksReq2.id, result: { tasks: [t1, t2] } })
    p.push({ id: runsReq2.id, result: { runs: [] } })
    await resumeDone
    expect(store.get().selected.tasks).toBe(0)

    // Moving from t1 to t2 while t1's pause is in flight keeps t2 selected after re-sort.
    const t3 = { id: "t3", title: "Digest", enabled: true, pausable: true, next_run: "2026-12-04T10:00:00Z" }
    store.set({ tasks: { status: "ready", data: { tasks: [t1, t2, t3], runs: [] } }, selected: { ...store.get().selected, tasks: 0 } })
    const inFlight = ctl.toggleTask(t1)
    const pauseReq2 = JSON.parse(p.sent.at(-1)!)
    store.set((s) => ({ selected: { ...s.selected, tasks: 1 } })) // user moves to t2 before response arrives
    p.push({ id: pauseReq2.id, result: { job_id: "t1", enabled: false, changed: true } })
    await until(() => p.sent.length >= 9)
    const tasksReq3 = JSON.parse(p.sent[7]!)
    const runsReq3 = JSON.parse(p.sent[8]!)
    p.push({ id: tasksReq3.id, result: { tasks: [t1Paused, t2, t3] } })
    p.push({ id: runsReq3.id, result: { runs: [] } })
    await inFlight
    // After re-sort [t2, t3, t1Paused], selection must remap to index 0 (t2), not stay at 1 (t3).
    expect(store.get().selected.tasks).toBe(0)
    expect(sortTasks(store.get().tasks.data!.tasks)[store.get().selected.tasks]!.id).toBe("t2")
  })
})

describe("helpers", () => {
  test("when() reads server dates as local and says them like a person", () => {
    const now = new Date(2026, 10, 8, 15, 0).getTime()
    expect(parseDate("2026-11-08 12:09")).toBe(new Date(2026, 10, 8, 12, 9).getTime())
    expect(parseDate("2026-11-08")).toBe(new Date(2026, 10, 8).getTime())
    expect(parseDate("soon")).toBeNull()
    expect(when("2026-11-08 12:09", now)).toBe(clock(new Date(2026, 10, 8, 12, 9).getTime()))
    expect(when("2026-11-09 09:00", now)).toBe(`Tomorrow, ${clock(new Date(2026, 10, 9, 9).getTime())}`)
    expect(when("2026-11-07 18:20", now, true)).toBe("Yesterday")
    expect(when("2026-10-02", now)).toBe(new Date(2026, 9, 2).toLocaleDateString([], { month: "short", day: "numeric" }))
    expect(when("every Monday", now)).toBe("every Monday")
    expect(plural(1, "message")).toBe("1 message")
    expect(plural(3, "message")).toBe("3 messages")
    expect(fileName("sandbox://workspace/100%25%20done.png")).toBe("100% done.png")
    expect(fileName("sandbox://workspace/100% done.png")).toBe("100% done.png")
  })

  test("task schedules read like a person wrote them", () => {
    const now = new Date(2026, 10, 8, 14, 0).getTime()
    expect(cadence("interval@6h")).toBe("Every 6 hours")
    expect(cadence("interval@1d")).toBe("Every day")
    expect(cadence("interval@15m")).toBe("Every 15 minutes")
    expect(cadence("daily@08:39:00")).toBe(`Daily at ${clock(new Date(2026, 0, 1, 8, 39).getTime())}`)
    expect(cadence("runonce@2026-11-09T09:00:00", now)).toBe(`Once, Tomorrow, ${clock(new Date(2026, 10, 9, 9, 0).getTime())}`)
    expect(cadence("weekly@sun")).toBe("weekly@sun")
    expect(zone("UTC")).toBe("")
    expect(zone(Intl.DateTimeFormat().resolvedOptions().timeZone)).toBe("")
    expect(zone("Antarctica/South_Pole")).toBe("South Pole time")
  })

  test("tasks sort by next run, paused last, and get a name", () => {
    const t = (id: string, enabled: boolean, next_run: string | null) => ({ id, title: id, enabled, next_run, schedule: "interval@1h" })
    const sorted = sortTasks([t("off", false, null), t("later", true, "2026-11-09 09:00"), t("soon", true, "2026-11-08 15:00")])
    expect(sorted.map((x) => x.id)).toEqual(["soon", "later", "off"])
    expect(taskName({ id: "heartbeat", title: "", mode: "heartbeat" })).toBe("Heartbeat check-in")
    expect(runOutcome({ run_id: "r", job_id: "x", status: "succeeded", summary: '{"results":[]}' })).toMatchObject({ label: "Completed", note: "" })
    expect(runOutcome({ run_id: "f", job_id: "x", status: "completed", error: "Couldn't read a | b" })).toMatchObject({ label: "Failed", note: "Couldn't read a | b" })
    expect(runOutcome({ run_id: "s", job_id: "x", status: "succeeded", summary: "Skipped: nothing to do" })).toMatchObject({ label: "Skipped", note: "nothing to do" })
  })

  test("task summaries shorten known diagnostics without reclassifying unrelated notes", () => {
    expect(runPreview("heartbeat because HEARTBEAT.md has no instructions; no heartbeat inference was started.")).toBe("No heartbeat instructions")
    expect(runPreview("duplicatescheduledoccurrence: 1, runinprogress: 0")).toBe("Duplicate scheduled run")
    expect(runPreview("duplicatescheduledoccurrence: 0, runinprogress: 1")).toBe("duplicatescheduledoccurrence: 0, runinprogress: 1")
  })

  test("goal and idea details read as prose, not field dumps", () => {
    const g = goalDetail({
      goal: { goal_id: "g1", slug: "run", title: "Run", status: "active", momentum_status: "on_track", summary: "Week 6", sort_order: 0 },
      updates: [{ update_id: "u1", title: "Ran a 10k", summary: "Felt good", effective_at: "2026-11-01T09:00:00Z" }],
      associations: [
        { association_type: "cron", details: { title: "Long run reminder" } },
        { association_type: "cron", details: { id: "tempo-run-check", title: "tempo-run-check__daily@2026-10-23T10:39:00.md" } },
      ],
    })
    expect(g).toContain("- Task: Tempo run check")
    expect(g).toContain("**Status** · active · on track")
    expect(g).toContain("Ran a 10k — Felt good")
    expect(g).toContain("- Task: Long run reminder")
    expect(g).not.toMatch(/slug|sort|goal_id|g1/)
    const i = ideaDetail({ card: { ideaCardId: "i1", title: "Picnic", summary: "Find a park", primaryLabel: "Fun", buildStatus: "not_started", content: { buildSummary: "Checks the weather" }, items: [{ content: { title: "Weather", summary: "Sunny?" } }] } })
    expect(i).toContain("_Fun_")
    expect(i).toContain("**What your Muse would do** · Checks the weather")
    expect(i).toContain("- **Weather** — Sunny?")
    expect(i).not.toMatch(/not_started|i1/)
    expect(goalDetail({ title: "flat" })).toContain("flat")
  })

  test("mergeMessages dedupes by seq and keeps order", () => {
    const m = (seq: number, text = "") => ({ seq, id: String(seq), role: "user" as const, text, at_ms: 0, final: true, push: false, files: [] })
    expect(mergeMessages([m(3), m(1)], [m(2), m(3, "new")]).map((x) => [x.seq, x.text])).toEqual([
      [1, ""],
      [2, ""],
      [3, "new"],
    ])
    const w = (seq: number, id: string) => ({ ...m(seq), role: "assistant" as const, widget: true, card: { id, kind: "browser_task", title: "Book", subtitle: null, url: null, status: null } })
    expect(mergeMessages([w(4, "a"), m(5), w(6, "b")], [w(7, "a")]).map((x) => x.seq)).toEqual([5, 6, 7])
    expect(mergeMessages([w(7, "a")], [w(4, "a"), m(1)]).map((x) => x.seq)).toEqual([1, 7])
  })

  test("Up recalls this chat's messages, then what you sent, newest last and once each", () => {
    expect(recallList(["hi", "", "plan my week", "hi"], ["plan my week", "thanks"])).toEqual(["hi", "plan my week", "thanks"])
    expect(recallList([], [])).toEqual([])
  })

  test("truncate respects display width", () => {
    expect(truncate("hello world", 8)).toBe("hello w…")
    expect(truncate("日本語のテキスト", 7)).toBe("日本語…")
    expect(truncate("short", 10)).toBe("short")
    expect(truncateTitle("Daily planning for Friday", 16)).toBe("Daily planning…")
    expect(truncateTitle("Daily planning for Friday", 16, true)).toBe("Daily… Friday")
    expect(truncateTitle("Daily planning for 日本", 16, true)).toBe("Daily… for 日本")
  })

  test("dictation partials clip by grapheme and terminal display width", () => {
    const partial = "开头👩‍💻好e\u0301"
    const clipped = truncate(partial, 6, true)
    expect(clipped).toBe("…👩‍💻好e\u0301")
    expect(Bun.stringWidth(clipped)).toBe(6)
    expect(truncate(partial, 5, true)).toBe("…好e\u0301")
    expect(truncate(partial, 1, true)).toBe("…")
  })

  test("fuzzyScore prefers substrings and rejects non-matches", () => {
    expect(fuzzyScore("lis", "Trip to Lisbon")).toBeGreaterThan(fuzzyScore("lis", "Hide the chat list") - 1000)
    expect(fuzzyScore("xyz", "Trip to Lisbon")).toBe(-1)
    expect(fuzzyScore("ttl", "Trip to Lisbon")).toBeGreaterThan(0)
  })

  test("ago and countUnread", () => {
    const now = 1_000_000_000
    expect(ago(now - 10_000, now)).toBe("now")
    expect(ago(now - 5 * 60_000, now)).toBe("5m")
    expect(ago(now - 3 * 3_600_000, now)).toBe("3h")
    expect(countUnread({ total: 4 })).toBe(4)
    expect(countUnread({ counts: { a: 1, b: 2 } })).toBe(3)
    expect(countUnread("x")).toBeNull()
  })
})
