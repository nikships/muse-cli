import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { createClipboard, createRendererClipboardAdapter, type HostClipboardService } from "@opentui/core"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { setClipboard } from "../src/clipboard"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import type { Approval, FileRef } from "../src/protocol"
import { Store } from "../src/store"
import { createFakeTransport, type FakeOptions } from "./fake"

let setup: Awaited<ReturnType<typeof testRender>> | null = null

// Stands in for the system clipboard so tests never overwrite the real one.
function fakeHost(written?: string[]): HostClipboardService {
  return {
    maxWriteBytes: 1 << 20,
    read: async () => ({ status: "unsupported" }),
    writeText: async (text) => {
      if (!written) return { status: "unsupported" }
      written.push(text)
      return { status: "written" }
    },
    clear: async () => ({ status: "unsupported" }),
    dispose: async () => {},
  }
}

function approval(overrides: Partial<Approval> = {}): Approval {
  return {
    id: "ap-1", session_id: null, title: "Review this action", action: "Post a comment",
    summary: "Muse wants to post a comment.",
    details: [{ label: "Destination", value: "issue 1" }],
    expires_at_ms: null, revision: 1,
    options: [
      { kind: "allow_once", label: "Allow once" },
      { kind: "allow_always_scoped", label: "Always allow", scope: "site" },
      { kind: "deny", label: "Deny" },
    ],
    ...overrides,
  }
}

afterEach(() => {
  setup?.renderer.destroy()
  setup = null
})

async function mount(width = 120, height = 36, opts: FakeOptions = {}, renderOpts: { kittyKeyboard?: boolean } = {}, host = fakeHost()) {
  const store = new Store()
  const fake = createFakeTransport({ streamMs: 2, ...opts })
  const ctl = new Controller(new Bridge(fake), store)
  let quit = false
  ctl.onQuit = () => (quit = true)
  setup = await testRender(
    <AppContext.Provider value={{ ctl, store }}>
      <App />
    </AppContext.Provider>,
    { width, height, exitOnCtrlC: false, ...renderOpts },
  )
  setClipboard(setup.renderer, createClipboard({ host, terminal: createRendererClipboardAdapter(setup.renderer) }))
  // Store updates arrive from bridge callbacks, outside act(); real frames are what we assert on.
  ;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = false
  await ctl.boot()
  // Markdown and bridge replies settle over several ticks, so poll real frames.
  const frame = async (pred: (f: string) => boolean, ms = 3000) => {
    const start = Date.now()
    let last = ""
    while (Date.now() - start < ms) {
      await setup!.renderOnce()
      last = setup!.captureCharFrame()
      if (pred(last)) return last
      await Bun.sleep(10)
    }
    throw new Error(`frame never matched:\n${last}`)
  }
  return { store, ctl, fake, setup: setup!, frame, quit: () => quit }
}

describe("App", () => {
  test("shows the chat list, transcript and composer", async () => {
    const { frame } = await mount(144)
    const f = await frame((x) => x.includes("Pick up the sourdough starter") && x.includes("Trip to Lisbon"))
    expect(f).toMatch(/Chats +\+ New/)
    expect(f).toContain("Message your Muse")
    expect(f).toContain("online")
  })

  test("typing and Enter sends, and the reply renders", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("ping")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("You said ping"))
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("ping")
  })

  test("Ctrl+K opens the palette and Esc closes it", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    expect(store.get().overlay?.kind).toBe("palette")
    s.mockInput.pressEscape()
    await frame(() => store.get().overlay === null)
  })

  test("Tab moves into the chat list and Enter opens a chat", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await s.renderOnce()
    expect(store.get().focus).toBe("sidebar")
    s.mockInput.pressArrow("down")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Sintra, easily"))
    expect(store.get().chat.session_id).toBe("s-lisbon")
  })

  test("the feed panel lists units and reacts with l", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/feed")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Your morning edition"))
    await s.mockInput.typeText("l")
    await frame((x) => x.includes("liked"))
    expect(fake.sent.find((r) => r.method === "feed_react")?.params).toEqual({ unit: "u1", reaction: "like" })
    expect(store.get().view).toBe("feed")
  })

  test("renaming from the chat list stays in the list and keeps the open chat", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await frame(() => store.get().focus === "sidebar")
    s.mockInput.pressArrow("down")
    s.mockInput.pressKey("r")
    await frame((x) => x.includes("Rename chat"))
    for (let i = 0; i < "Trip to Lisbon".length; i++) s.mockInput.pressBackspace()
    await s.mockInput.typeText("Porto instead")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Porto instead") && !x.includes("Rename chat"))
    expect(store.get().focus).toBe("sidebar")
    expect(store.get().chat.session_id).toBeNull()
  })

  test("a feature the account lacks shows a calm notice, not a retry", async () => {
    const { setup: s, frame } = await mount(120, 36, { mailOff: true })
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/mail")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("isn't turned on for this account"))
    expect(f).toContain("doesn't have its own inbox yet")
    expect(f).not.toContain("press r to retry")
    expect(f).not.toContain("Select a thread")
  })

  test("Tab completes a slash command and keeps focus in the message box", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/ren")
    await frame((x) => x.includes("Rename this chat"))
    s.mockInput.pressTab()
    await s.renderOnce()
    expect(store.get().focus).toBe("composer")
    await s.mockInput.typeText("pr")
    const f = await frame((x) => x.includes("/rename pr"))
    expect(f).not.toContain("Rename chat")
    expect(store.get().focus).toBe("composer")
  })

  test("a narrow terminal hides the chat list", async () => {
    const { frame } = await mount(60, 24)
    const f = await frame((x) => x.includes("Message your Muse"))
    expect(f).not.toContain("Trip to Lisbon")
  })

  test("an 80-column terminal hides the chat list until Tab peeks at it", async () => {
    const { setup: s, frame, store } = await mount(80, 24)
    await frame((x) => x.includes("Message your Muse"))
    expect(s.captureCharFrame()).not.toContain("Trip to Lisbon")
    s.mockInput.pressTab()
    await frame((x) => x.includes("Trip to Lisbon"))
    expect(store.get().focus).toBe("sidebar")
    s.mockInput.pressTab()
    await frame((x) => !x.includes("Trip to Lisbon"))
    s.mockInput.pressKey("b", { ctrl: true })
    await frame((x) => x.includes("Trip to Lisbon"))
    expect(store.get().sidebarOpen).toBe(true)
  })

  test("the sign-in screen appears without a login", async () => {
    const { frame } = await mount(100, 30, { authFails: true })
    const f = await frame((x) => x.includes("signed in"))
    expect(f).toContain("sign in from browser")
  })

  test("Ctrl+G records and Ctrl+G again puts the transcript in the box without sending it", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    expect(store.get().dictation).toBe("recording")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictation).toBe("idle")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("clicking the mic starts dictation, and clicking it again stops it", async () => {
    const { setup: s, frame, store, fake } = await mount()
    const at = (f: string, text: string) => {
      const lines = f.split("\n")
      const y = lines.findIndex((l) => l.includes(text))
      return [lines[y]!.indexOf(text) + 1, y] as const
    }
    const idle = await frame((x) => x.includes("🎙 Ctrl+G"))
    await s.mockMouse.click(...at(idle, "🎙"))
    const rec = await frame((x) => x.includes("🎙 REC Ctrl+G"))
    expect(store.get().dictation).toBe("recording")
    await s.mockMouse.click(...at(rec, "🎙"))
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictation).toBe("idle")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("dictation inserts at the cursor without duplicating the surrounding draft", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    await s.mockInput.typeText("abcdef")
    for (let i = 0; i < 3; i++) s.mockInput.pressArrow("left")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("abc Hello from dictation. def"))
    s.mockInput.pressEnter()
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("abc Hello from dictation. def")
  })

  test("a transcript survives leaving Chat while recording", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("2", { meta: true })
    await frame((x) => x.includes("Your morning edition"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Transcript ready in Chat."))
    s.mockInput.pressKey("1", { meta: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("Ctrl+G stops dictation even with an overlay open", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("dictation")
    await frame((x) => x.includes("Stop dictation"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame(() => store.get().dictation === "idle")
    s.mockInput.pressEscape()
    await frame((x) => x.includes("Hello from dictation."))
  })

  test("the palette offers dictation", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("dictate")
    await frame((x) => x.includes("Dictate a message"))
    s.mockInput.pressEnter()
    await frame(() => store.get().dictation === "recording")
  })

  test("dictation shows partial text while the user is speaking", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Streaming words"))
    expect(store.get().dictationPartial).toBe("Streaming words")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictationPartial).toBe("")
  })

  test("a dictation failure explains what is missing", async () => {
    const { setup: s, frame } = await mount(120, 36, { dictationFails: true })
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    const f = await frame((x) => x.includes("No microphone recorder found"))
    expect(f).toContain("arecord")
    expect(s.captureCharFrame()).toContain("🎙 Ctrl+G")
  })

  test("Ctrl+C clears a draft first, then quits", async () => {
    const { setup: s, frame, quit } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("half a thought")
    await frame((x) => x.includes("half a thought"))
    s.mockInput.pressCtrlC()
    await frame((x) => !x.includes("half a thought"))
    expect(quit()).toBe(false)
    s.mockInput.pressCtrlC()
    expect(quit()).toBe(true)
  })

  test("Ctrl+R quotes a message and the reply sends in_reply_to", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    expect(store.get().overlay?.kind).toBe("quote")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    const target = store.get().quote!
    expect(target.role).toBe("assistant")
    expect(target.id).toBe("assistant-13")
    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
    const sent = fake.sent.find((r) => r.method === "send")
    expect(sent?.params?.text).toBe("which one?")
    expect(sent?.params?.in_reply_to).toBe("assistant-13")
  })

  test("a reply shows its quoted message above the bubble", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Muse: Sure, here's a draft") && x.includes("which one?"))
    expect(f).toContain("You")
  })

  test.each([144, 80])("picking a quote from the sidebar returns to the composer at %i cols", async (width) => {
    const { setup: s, frame, store, fake } = await mount(width)
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressTab()
    await frame(() => store.get().focus === "sidebar")
    expect(store.get().sidebarPeek).toBe(width < 144)
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame(() => store.get().overlay === null)
    expect(store.get().focus).toBe("composer")
    expect(store.get().sidebarPeek).toBe(false)
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("back to composing")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r) => r.method === "send"))
    expect(fake.sent.find((r) => r.method === "send")?.params)
      .toEqual({ text: "back to composing", in_reply_to: "assistant-13" })
  })

  test("an echo with the same text but a different quote leaves the failed send", async () => {
    const { ctl, frame, store } = await mount(120, 36, { failFirstSend: true })
    await ctl.send("same text", "assistant-11")
    const failed = store.get().pending[0]!
    expect(failed.failed).toBe(true)
    await ctl.send("same text", "assistant-13")
    await frame(() => store.get().messages.some((m) => m.role === "user" && m.reply_to === "assistant-13"))
    expect(store.get().pending).toEqual([failed])
  })

  test("quick replies and retries don't consume a quote armed in the composer", async () => {
    const { setup: s, ctl, fake, frame, store } = await mount(120, 36, { failFirstSend: true })
    await ctl.send("retry me", "assistant-11")
    const failed = store.get().pending[0]!
    expect(failed.failed).toBe(true)
    ctl.setQuote({ id: "assistant-13", role: "assistant" })
    await frame((x) => x.includes("Replying to Muse"))
    await ctl.send("quick reply")
    expect(store.get().quote?.id).toBe("assistant-13")
    ctl.retry(failed.key)
    expect(store.get().quote?.id).toBe("assistant-13")
    await s.mockInput.typeText("composed reply")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.filter((r) => r.method === "send").length === 4)
    expect(store.get().quote).toBeNull()
    expect(fake.sent.filter((r) => r.method === "send").slice(1).map((r) => r.params)).toEqual([
      { text: "quick reply" },
      { text: "retry me", in_reply_to: "assistant-11" },
      { text: "composed reply", in_reply_to: "assistant-13" },
    ])
  })

  const quoteFiles: [string, FileRef][] = [
    ["Seat map PDF", { path: "sandbox://workspace/seats.pdf", label: "Seat map PDF" }],
    ["photo one.jpg", { path: "sandbox://workspace/photo%20one.jpg" }],
  ]
  test.each(quoteFiles)("quotes attachment-only messages as %s", async (label, file) => {
    const { setup: s, fake, frame, store } = await mount()
    fake.emitEvent("message", { session_id: null, message: {
      id: "assistant-file", seq: 14, role: "assistant", text: "", at_ms: Date.now(),
      final: true, push: false, files: [file],
    } })
    await frame(() => store.get().messages.some((m) => m.id === "assistant-file"))
    s.mockInput.pressKey("r", { ctrl: true })
    const picker = await frame((x) => x.includes("Quote a message"))
    expect(picker).toMatch(new RegExp("› Muse +" + label.replace(".", "\\.")))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse: " + label))
    await s.mockInput.typeText("about that file")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Muse: " + label) && x.includes("about that file"))
    expect(fake.sent.find((r) => r.method === "send")?.params.in_reply_to).toBe("assistant-file")
  })

  test("the quote picker only lists the open chat's messages", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await s.renderOnce()
    s.mockInput.pressArrow("down")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Sintra, easily"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    const f = s.captureCharFrame()
    expect(f).toContain("Sintra")
    expect(f).not.toContain("sourdough starter")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    expect(store.get().chat.session_id).toBe("s-lisbon")
  })

  test("Ctrl+R quotes the message a drag selection started in", async () => {
    const { setup: s, frame, store } = await mount()
    const f = await frame((x) => x.includes("10:00 design review"))
    const lines = f.split("\n")
    const y = lines.findIndex((l) => l.includes("10:00 design review"))
    const x = lines[y]!.indexOf("10:00 design review")
    // The row renders "10:00" for the source's "**10:00**", so the selection
    // text alone can't be matched against the message; its row has to name it.
    await s.mockMouse.drag(x, y, x + 18, y, 0)
    await s.renderOnce()
    expect(s.renderer.getSelection()?.getSelectedText()).toContain("10:00 design review")
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Replying to Muse"))
    const quote = store.get().quote!
    expect(quote.id).toBe("assistant-11")
    expect(quote.role).toBe("assistant")
    // The preview names the whole message, not just the selected line.
    const preview = await frame((x) => x.includes("Morning! Three things:"))
    expect(preview).toContain("Replying to Muse: Morning! Three things:")
  })

  test("Ctrl+R opens the picker for a bottom-up drag across messages", async () => {
    const { setup: s, frame, store } = await mount()
    const f = await frame((x) => x.includes("10:00 design review") && x.includes("Sure, here's a draft"))
    const lines = f.split("\n")
    const top = lines.findIndex((l) => l.includes("10:00 design review"))
    const bottom = lines.findIndex((l) => l.includes("Sure, here's a draft"))
    await s.mockMouse.drag(lines[bottom]!.indexOf("Sure, here's a draft") + 18, bottom,
      lines[top]!.indexOf("10:00 design review"), top, 0)
    await s.renderOnce()
    const selected = s.renderer.getSelection()?.getSelectedText()
    expect(selected).toContain("10:00 design review")
    expect(selected).toContain("Sure, here's")
    s.mockInput.pressKey("r", { ctrl: true })
    expect(store.get().overlay?.kind).toBe("quote")
    expect(store.get().quote).toBeNull()
    expect(s.renderer.getSelection()?.getSelectedText()).toBe(selected)
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    expect(store.get().quote?.id).toBe("assistant-13")
    expect(s.renderer.getSelection()).toBeNull()
  })

  test("Esc cancels a pending quote before sending", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
    await s.mockInput.typeText("plain reply")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("plain reply"))
    const sent = fake.sent.find((r) => r.method === "send")
    expect(sent?.params?.in_reply_to).toBeUndefined()
  })

  test("Esc cancels a quote even while the slash menu is open", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("/")
    await frame((x) => x.includes("/new"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
  })

  test("Ctrl+Shift+Insert opens the copy picker and Enter copies the latest message", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    expect(store.get().overlay?.kind).toBe("copy")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied Muse's reply"))
    expect(copied).toContain("Sure, here's a draft")
    expect(store.get().overlay).toBeNull()
  })

  test("Ctrl+Shift+Insert copies a dragged selection with OSC 52", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await s.renderOnce()
    expect(s.renderer.getSelection()?.getSelectedText()).toContain("sourdough")
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copied selection"))
    expect(copied).toContain("sourdough")
    expect(store.get().overlay).toBeNull()
    expect(s.renderer.getSelection()).toBeNull()
  })

  test("releasing a drag copies the selection and keeps it highlighted", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    const copied: string[] = []
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied.push(text)
      return true
    }
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await frame((x) => x.includes("Copied selection"))
    expect(copied).toHaveLength(1)
    expect(copied[0]).toContain("sourdough")
    expect(s.renderer.getSelection()?.getSelectedText()).toBe(copied[0])
  })

  test("a plain click copies nothing", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    let calls = 0
    ;(s.renderer as any).copyToClipboardOSC52 = () => (calls++, true)
    await s.mockMouse.click(20, 9)
    await s.renderOnce()
    await Bun.sleep(30)
    await s.renderOnce()
    expect(calls).toBe(0)
    expect(s.captureCharFrame()).not.toContain("Copied")
  })

  test("Cmd+C copies the dragged selection when the terminal forwards it", async () => {
    const { setup: s, frame, store, quit } = await mount(120, 36, {}, { kittyKeyboard: true })
    await frame((x) => x.includes("sourdough starter"))
    const copied: string[] = []
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => (copied.push(text), true)
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await frame((x) => x.includes("Copied selection"))
    const selected = s.renderer.getSelection()!.getSelectedText()
    s.mockInput.pressKey("c", { super: true })
    await frame(() => copied.length === 2)
    expect(copied).toEqual([selected, selected])
    expect(store.get().overlay).toBeNull()
    expect(quit()).toBe(false)
  })

  test("Ctrl+Shift+C copies instead of clearing or quitting", async () => {
    const { setup: s, frame, quit } = await mount(120, 36, {}, { kittyKeyboard: true })
    await frame((x) => x.includes("sourdough starter"))
    const copied: string[] = []
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => (copied.push(text), true)
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await frame((x) => x.includes("Copied selection"))
    s.mockInput.pressKey("c", { ctrl: true, shift: true })
    await frame(() => copied.length === 2)
    expect(copied[1]).toContain("sourdough")
    expect(quit()).toBe(false)
  })

  test("a local session copies through the system clipboard without OSC 52", async () => {
    const written: string[] = []
    const { setup: s, frame } = await mount(120, 36, {}, {}, fakeHost(written))
    await frame((x) => x.includes("sourdough starter"))
    ;(s.renderer as any).copyToClipboardOSC52 = () => false
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await frame((x) => x.includes("Copied selection"))
    expect(written).toHaveLength(1)
    expect(written[0]).toContain("sourdough")
  })

  test("the copy picker follows the newest message when history loads late", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    const msgs = store.get().messages
    const latest = msgs[msgs.length - 1]!
    store.set({ messages: [] })
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    store.set({ messages: msgs })
    await frame((x) => x.includes("Sure, here's a draft"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied Muse's reply"))
    expect(copied).toBe(latest.text)
  })

  test("the copy picker keeps the selected message when an older page arrives", async () => {
    const { setup: s, frame, store, ctl, fake } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    const [older, ...recent] = store.get().messages
    const intended = recent.at(-2)!
    store.set({ messages: recent })
    let copied = ""
    s.renderer.copyToClipboardOSC52 = (text) => {
      copied = text
      return true
    }

    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressArrow("up")
    await frame((x) => x.includes("› You  Can you draft a quick note to Maya?"))
    await ctl.loadOlder()
    expect(fake.sent.find((r) => r.method === "history")?.params.before_seq).toBe(recent[0]!.seq)
    expect(store.get().messages[0]).toEqual(older)
    await frame((x) => x.includes("You  Morning! What's on today?"))

    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied "))
    expect(copied).toBe(intended.text)
  })

  test("the palette opens the copy picker", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    s.mockInput.typeText("copy")
    await frame((x) => x.includes("Copy a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copy text"))
    expect(store.get().overlay?.kind).toBe("copy")
  })

  test("a terminal without OSC 52 reports the copy failure", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    ;(s.renderer as any).copyToClipboardOSC52 = () => false
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("can't set the clipboard"))
  })

  test("the quote and copy palette actions can be used before sending the same reply", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    let copied = ""
    s.renderer.copyToClipboardOSC52 = (text) => {
      copied = text
      return true
    }

    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("quote")
    await frame((x) => x.includes("Quote a message…"))
    s.mockInput.pressEnter()
    await frame(() => store.get().overlay?.kind === "quote")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))

    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("copy")
    await frame((x) => x.includes("Copy a message…"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressArrow("up")
    await frame((x) => x.includes("› You  Can you draft a quick note to Maya?"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied your message") && x.includes("Replying to Muse"))
    expect(copied).toBe("Can you draft a quick note to Maya?")
    expect(store.get().quote?.id).toBe("assistant-13")

    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r) => r.method === "send"))
    expect(fake.sent.find((r) => r.method === "send")?.params)
      .toEqual({ text: "which one?", in_reply_to: "assistant-13" })
  })

  test("a pending approval opens the picker with every server option", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    fake.setApprovals([{
      id: "ap-1", session_id: "s-lisbon",
      title: "Allow Muse to perform this action on your GitHub account?",
      action: "Post a GitHub issue comment",
      summary: "Muse wants to add an eyes reaction to issue 1 in the example-org/example-repo repository.",
      details: [
        { label: "Action", value: "Post a GitHub issue comment" },
        { label: "Account", value: "example-account" },
        { label: "Repository owner", value: "example-org" },
        { label: "Repository", value: "example-repo" },
        { label: "Issue", value: "1" },
        { label: "Reaction", value: "eyes" },
      ],
      expires_at_ms: Date.now() + 300000, revision: 4,
      options: [{ kind: "allow_once", label: "Allow" }, { kind: "deny", label: "Deny" }],
    }])
    await frame((x) => x.includes("Approvals"))
    await frame((x) => x.includes("Post a GitHub issue comment"))
    await frame((x) => x.includes("Repository owner") && x.includes("example-org") && x.includes("Reaction"))
    expect(store.get().overlay?.kind).toBe("approvals")
    // No option is chosen until an arrow key is pressed.
    s.mockInput.pressEnter()
    await Bun.sleep(20)
    expect(fake.sent.some((r: any) => r.method === "approval_decide")).toBe(false)
    s.mockInput.pressArrow("left")
    await Bun.sleep(20)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Denied"))
    expect(store.get().approvals).toHaveLength(0)
    expect(store.get().overlay).toBeNull()
    const call = fake.sent.find((r: any) => r.method === "approval_decide")
    expect(call?.params).toEqual({ id: "ap-1", decision: "deny", revision: 4 })
  })

  const approvalChanges: [string, (a: Approval) => Approval, (frame: string) => boolean][] = [
    ["reordered options on a new revision",
      (a) => ({ ...a, revision: 2, options: [a.options[0]!, a.options[2]!, a.options[1]!] }),
      (x) => /Deny[\s\S]+Always allow/.test(x)],
    ["a changed scope on the same revision",
      (a) => ({ ...a, options: a.options.map((o) => o.scope ? { ...o, scope: "account" } : o) }),
      (x) => x.includes("Always allow (account)")],
    ["changed details on the same revision",
      (a) => ({ ...a, details: [{ label: "Destination", value: "issue 2" }] }), (x) => x.includes("issue 2")],
  ]

  test.each(approvalChanges)("refresh with %s requires choosing again", async (scenario, change, updated) => {
    const { setup: s, frame, fake } = await mount()
    const original = approval()
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    if (scenario.includes("scope")) {
      s.mockInput.pressArrow("left")
      await frame((x) => x.includes("‹ Always allow (site) ›"))
    }

    fake.setApprovals([change(original)])
    await frame(updated)
    s.mockInput.pressEnter()
    await s.renderOnce()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])

    s.mockInput.pressArrow("right")
    await frame((x) => x.includes("‹ Allow once ›"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Approved"))
    expect(fake.sent.find((r) => r.method === "approval_decide")?.params)
      .toEqual({ id: original.id, decision: "allow_once", revision: change(original).revision })
  })

  test("controller rejects a stale snapshot even before the overlay repaints", async () => {
    const { ctl, store, fake, frame } = await mount()
    const original = approval()
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    const reviewed = store.get().approvals[0]!
    const refreshed = new Promise<void>((resolve) => {
      const off = ctl.bridge.on("approvals", () => { off(); resolve() })
    })
    fake.setApprovals([{ ...original, details: [{ label: "Destination", value: "issue 2" }] }])
    await refreshed
    await ctl.decideApproval(reviewed, reviewed.options[2]!)
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
  })

  test("an 80x24 approval keeps options visible while tall details scroll", async () => {
    const { setup: s, frame, fake } = await mount(80, 24)
    fake.setApprovals([approval({
      summary: "This is a long explanation. ".repeat(10),
      details: Array.from({ length: 35 }, (_, i) => ({ label: `Parameter ${i + 1}`, value: `value ${i + 1}` })),
    })])
    await frame((x) => ["Review this action", "Allow once", "Always allow", "Deny"].every((label) => x.includes(label)))
    s.mockInput.pressKey("END")
    await frame((x) => x.includes("Parameter 35") && x.includes("Always allow"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Denied"))
    expect(fake.sent.find((r) => r.method === "approval_decide")?.params.decision).toBe("deny")
  })

  test("resizing until choices do not fit blocks a previously visible selection", async () => {
    const { setup: s, frame, fake } = await mount(80, 24)
    fake.setApprovals([approval()])
    await frame((x) => x.includes("Review this action"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    s.renderer.resize(80, 12)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Resize to show"))
    s.mockInput.pressArrow("left")
    s.mockInput.pressEnter()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
    s.renderer.resize(80, 24)
    await frame((x) => x.includes("Always allow"))
    s.mockInput.pressEnter()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
  })

  test("an approval deadline blocks Enter before the bridge clears the row", async () => {
    const { setup: s, frame, ctl, store, fake } = await mount()
    const original = approval({ expires_at_ms: Date.now() + 60_000 })
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    const reviewed = store.get().approvals[0]!
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    const dateNow = Date.now
    try {
      Date.now = () => original.expires_at_ms!
      s.mockInput.pressEnter()
      expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
      await ctl.decideApproval(reviewed, reviewed.options[2]!)
      expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
    } finally {
      Date.now = dateNow
    }
  })

  test("Ctrl+T starts a voice call, and Ctrl+T again hangs up", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    expect(store.get().voiceCall).toBe("active")
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)

    // An event for another attempt is not this call's business.
    fake.emitEvent("voice_call", { attempt_id: "v0", state: "ended", reason: "hung up" })
    await s.renderOnce()
    expect(store.get().voiceCall).toBe("active")

    s.mockInput.pressKey("t", { ctrl: true })
    // A late "active" must not pull the UI back from hanging up.
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "active" })
    await s.renderOnce()
    expect(store.get().voiceCall).toBe("ending")
    expect(s.captureCharFrame()).not.toContain("Hang up")
    await frame((x) => x.includes("Call Muse"))
    expect(store.get().voiceCall).toBe("idle")
    expect(fake.sent.filter((r) => r.method === "voice_call_stop")).toHaveLength(1)
  })

  test("a call that can't start says why", async () => {
    const { setup: s, frame, store } = await mount(120, 36, { voiceCallFails: true })
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("No microphone recorder found"))
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a rejected hang-up returns the call to idle", async () => {
    const { setup: s, frame, store } = await mount(120, 36, { voiceStopStale: true })
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("Call Muse"))
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a call failure reported as an event shows a toast", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "error", message: "The call was interrupted: boom" })
    await frame((x) => x.includes("The call was interrupted: boom"))
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a call failure that lost its login asks to sign in", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "error", message: "Login expired", kind: "auth" })
    await frame((x) => x.includes("Your muse.ai login expired"))
    expect(store.get().overlay?.kind).toBe("confirm")
    expect(store.get().voiceCall).toBe("idle")
  })

  test("clicking Call Muse starts a call, and clicking Hang up ends it", async () => {
    const { setup: s, frame, store, fake } = await mount()
    const at = (f: string, text: string) => {
      const lines = f.split("\n")
      const y = lines.findIndex((l) => l.includes(text))
      return [lines[y]!.indexOf(text) + 1, y] as const
    }
    const idle = await frame((x) => x.includes("Call Muse"))
    await s.mockMouse.click(...at(idle, "Call Muse"))
    const active = await frame((x) => x.includes("On call"))
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)
    await s.mockMouse.click(...at(active, "Hang up"))
    await frame((x) => x.includes("Call Muse"))
    expect(store.get().voiceCall).toBe("idle")
    expect(fake.sent.filter((r) => r.method === "voice_call_stop")).toHaveLength(1)
  })

  test("the palette offers Call Muse, then Hang up during a call", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Call Muse"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("call muse")
    await frame((x) => x.includes("Ctrl+T") && x.includes("Call Muse"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("On call"))
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("hang up")
    await frame((x) => x.includes("Hang up") && store.get().overlay?.kind === "palette")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Call Muse"))
    expect(store.get().voiceCall).toBe("idle")
  })
})
