import { TextAttributes } from "@opentui/core"
import { useApp, useS, useTick } from "../context"
import { VIEWS } from "../store"
import { theme } from "../theme"
import { GradientText } from "./common"

export function Header(props: { width: number; divider: boolean }) {
  const { ctl } = useApp()
  const view = useS((s) => s.view)
  const conn = useS((s) => s.connection)
  const unread = useS((s) => s.unread)
  const demo = useS((s) => s.demo)
  const busy = useS((s) => s.awaiting)
  const tick = useTick(90, busy)
  const compact = props.width < 80
  const minimal = props.width < 54

  const connLabel = { online: "online", connecting: "connecting", offline: "offline", auth_needed: "sign in" }[conn]
  const connColor = { online: theme.green, connecting: theme.yellow, offline: theme.red, auth_needed: theme.yellow }[conn]
  const labels = props.width >= 62 + connLabel.length + (unread > 0 ? 6 : 0) + (demo ? 5 : 0)

  return (
    <box height={props.divider ? 2 : 1} width="100%" flexDirection="row" alignItems="center" backgroundColor={theme.surface} paddingX={2} flexShrink={0} border={props.divider ? ["bottom"] : []} borderColor={theme.divider}>
      <box flexDirection="row" flexShrink={0} marginRight={compact ? 1 : 3}>
        {busy ? <GradientText text="◆" bold phase={tick / 30} wave /> : <text fg={theme.link}>◆</text>}
        <text fg={theme.text} attributes={TextAttributes.BOLD}>{" muse"}</text>
      </box>
      <box flexDirection="row" flexGrow={1} minWidth={0} gap={compact ? 0 : 1} overflow="hidden">
        {VIEWS.map((v) => {
          const on = v.id === view
          if (minimal && !on) return null
          const label = !labels && !on ? v.icon : v.label
          return (
            <box key={v.id} onMouseDown={() => ctl.go(v.id)} flexShrink={0} backgroundColor={on ? theme.selection : undefined}>
              <text fg={on ? theme.link : theme.textMuted} attributes={on ? TextAttributes.BOLD : 0} selectable={false}>
                {` ${label} `}
              </text>
            </box>
          )
        })}
      </box>
      <box flexDirection="row" flexShrink={0} gap={1}>
        {demo ? <text fg={theme.yellow}>demo</text> : null}
        {unread > 0 ? (
          <text>
            <span fg={theme.link} bg={theme.selection}>{` ${unread > 99 ? "99+" : unread} `}</span>
          </text>
        ) : null}
        <text selectable={false}>
          <span fg={connColor}>●</span>
          {!minimal || conn !== "online" ? <span fg={theme.textMuted}>{` ${connLabel}`}</span> : null}
        </text>
      </box>
    </box>
  )
}
