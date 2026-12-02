import { createCliRenderer } from "@opentui/core"
import { createRoot } from "@opentui/react"
import { App } from "./app"
import { Bridge, spawnPythonBridge, type Transport } from "./bridge"
import { AppContext } from "./context"
import { Controller } from "./controller"
import { Store } from "./store"
import { theme } from "./theme"

const demo = process.env.MUSE_CLI_DEMO === "1"

let transport: Transport
if (process.env.MUSE_CLI_TUI_FAKE === "1") {
  const { createFakeTransport } = await import("../test/fake")
  transport = createFakeTransport()
} else {
  transport = spawnPythonBridge(demo)
}

const bridge = new Bridge(transport)
const store = new Store()
const ctl = new Controller(bridge, store)

let exitCode = 0
const renderer = await createCliRenderer({
  exitOnCtrlC: false,
  backgroundColor: theme.bg,
  useMouse: true,
  targetFps: 60,
  onDestroy: () => {
    bridge.close()
    setTimeout(() => process.exit(exitCode), 30)
  },
})
renderer.setTerminalTitle("muse")

const latest = process.env.MUSE_CLI_UPDATE_AVAILABLE

ctl.onQuit = () => {
  if (renderer.isDestroyed) return
  // An empty title hands the tab name back to the shell.
  renderer.setTerminalTitle("")
  renderer.destroy()
}

createRoot(renderer).render(
  <AppContext.Provider value={{ ctl, store }}>
    {latest ? (
      <box width="100%" height="100%" flexDirection="column" backgroundColor={theme.bg}>
        <box flexGrow={1} minHeight={0}>
          <App />
        </box>
        <text fg={theme.yellow} flexShrink={0} width="100%" wrapMode="word">
          {`Update ${latest} available · run muse-cli update after quitting`}
        </text>
      </box>
    ) : <App />}
  </AppContext.Provider>,
)

void ctl.boot()
