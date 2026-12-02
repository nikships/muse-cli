import { TextAttributes, type ScrollBoxRenderable } from "@opentui/core"
import { useEffect, useRef } from "react"
import { useApp, useNow, useS, useTick } from "../context"
import { ago, truncate, truncateTitle, width } from "../format"
import { theme } from "../theme"
import { Kbd, spinner } from "./common"

export const SIDEBAR_WIDTH = 32

export function Sidebar({ width: columns = SIDEBAR_WIDTH, picker = false }: { width?: number; picker?: boolean }) {
  const { ctl } = useApp()
  const sessions = useS((s) => s.sessions)
  const chat = useS((s) => s.chat)
  const view = useS((s) => s.view)
  const focus = useS((s) => s.focus)
  const index = useS((s) => s.sidebarIndex)
  const now = useNow()
  const loading = sessions.status === "loading" && !sessions.data
  const tick = useTick(80, loading)
  const scroll = useRef<ScrollBoxRenderable>(null)
  const focused = focus === "sidebar"
  const list = sessions.data ?? []
  const contentWidth = columns - (picker ? 2 : 1)
  const rows = list.map((s) => {
    const main = !s.is_thread && !s.session_id
    const title = main ? "Main chat" : s.title || "Untitled chat"
    const unread = s.unread > 99 ? "99+" : s.unread > 0 ? String(s.unread) : ""
    const activity = picker ? ago(s.updated_at_ms, now) : ""
    const group = picker || main ? "" : s.pinned ? "PINNED" : now - s.updated_at_ms < 7 * 86_400_000 ? "PAST 7 DAYS" : "EARLIER"
    return { s, main, title, unread, activity, group }
  })
  const dateLabel = "Active"
  const dateWidth = Math.max(dateLabel.length, ...rows.map(({ activity }) => width(activity)))
  const unreadLabel = "Unread"
  const unreadWidth = unreadLabel.length
  const metadataGap = picker ? 3 : 0
  const titleInset = picker ? 4 : 3
  const titleWidths = rows.map(({ unread }) => contentWidth - titleInset - (picker ? 3 + unreadWidth + metadataGap + dateWidth : unread ? 4 + width(unread) : 2))
  const titles = rows.map(({ title }, i) => truncate(title, titleWidths[i]!))
  const labels = new Map<string, number>()
  for (const label of titles) labels.set(label, (labels.get(label) ?? 0) + 1)
  useEffect(() => {
    const sb = scroll.current
    if (sb && list[index]) sb.scrollChildIntoView(`side-${index}`)
  }, [index, list.length, focused, columns])

  return (
    <box
      width={columns}
      flexShrink={0}
      flexDirection="column"
      backgroundColor={theme.bg}
      {...(picker ? { paddingX: 1 } : { border: ["right"] as const, borderColor: focused ? theme.metaBlue : theme.divider })}
    >
      <box flexDirection="row" paddingLeft={titleInset} paddingRight={1} paddingTop={1} height={2} flexShrink={0}>
        <text fg={theme.text} attributes={TextAttributes.BOLD} selectable={false}>
          Chats
        </text>
        <box flexGrow={1} />
        <box onMouseDown={() => ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" })}>
          <text fg={theme.link} selectable={false}>
            + New chat
          </text>
        </box>
      </box>
      {loading ? (
        <text fg={theme.textMuted} paddingX={1}>
          {`${spinner(tick)} loading chats`}
        </text>
      ) : null}
      {sessions.status === "error" && !sessions.data ? (
        <text fg={theme.red} paddingX={1} wrapMode="word">
          {sessions.error ?? "Couldn't load chats"}
        </text>
      ) : null}
      {rows.length ? (
        <box flexDirection="row" flexShrink={0} height={2} paddingLeft={titleInset} paddingRight={1} border={["bottom"]} borderColor={theme.divider}>
          {picker ? <text fg={theme.textFaint} flexGrow={1}>Conversation</text> : (
            <box flexGrow={1} onMouseDown={() => ctl.store.set({ sidebarPeek: true, focus: "sidebar" })}>
              <text fg={theme.link} selectable={false}>Browse all ›</text>
            </box>
          )}
          <text fg={theme.textFaint} width={unreadWidth} marginRight={metadataGap}>{unreadLabel}</text>
          {picker ? <text fg={theme.textFaint} width={dateWidth}>{dateLabel.padStart(dateWidth)}</text> : null}
        </box>
      ) : null}
      <scrollbox ref={scroll} flexGrow={1} flexBasis={0} minHeight={0} scrollbarOptions={{ visible: false }}>
        {rows.flatMap(({ s, main, title, unread, activity, group }, i) => {
          const active = view === "chat" && (s.session_id ?? null) === (chat.session_id ?? null)
          const selected = focused && i === index
          const icon = main ? "⌂" : s.pinned ? "★" : " "
          const iconColor = s.pinned ? theme.yellow : theme.textMuted
          const label = titles[i]!
          const titleWidth = titleWidths[i]!
          const titleColor = active || selected || s.unread ? theme.text : focused ? theme.textSoft : theme.textMuted
          const bold = active || selected ? TextAttributes.BOLD : 0
          return [
            group && group !== rows[i - 1]?.group ? (
              <text key={`group-${group}`} fg={theme.textFaint} attributes={TextAttributes.BOLD} marginTop={1} paddingLeft={titleInset} height={1} flexShrink={0} selectable={false}>{group}</text>
            ) : null,
            <box
              key={s.session_id ?? "main"}
              id={`side-${i}`}
              flexDirection="row"
              flexShrink={0}
              height={1}
              backgroundColor={selected ? theme.selection : active ? theme.card : undefined}
              {...(picker ? {} : { border: ["left"] as const, borderStyle: "heavy" as const, borderColor: active ? theme.link : selected ? theme.metaBlue : theme.bg })}
              onMouseDown={() => {
                ctl.store.set({ sidebarIndex: i })
                ctl.openChat({ session_id: s.session_id, title: s.title })
              }}
            >
              <text width={titleInset - (picker ? 0 : 1)} flexShrink={0} selectable={false} wrapMode="none">
                {picker ? <span fg={theme.link}>{active ? "▌" : " "}</span> : null}
                {picker ? <span fg={theme.metaBlue} attributes={TextAttributes.BOLD}>{selected ? "›" : " "}</span> : null}
                <span fg={!picker && selected ? theme.metaBlue : iconColor}>{`${!picker && selected ? "›" : icon} `}</span>
              </text>
              <text fg={titleColor} attributes={bold} selectable={false} wrapMode="none" maxWidth={titleWidth}>
                {label !== title && labels.get(label)! > 1 ? truncateTitle(title, titleWidth, true) : label}
              </text>
              <box flexGrow={1} minWidth={picker ? 2 : unread ? 3 : 1} />
              {picker || unread ? (
                <text fg={theme.link} attributes={TextAttributes.BOLD} width={picker ? unreadWidth : undefined} marginRight={picker ? metadataGap : 1} flexShrink={0} selectable={false}>
                  {picker ? unread.padStart(unreadWidth) : unread}
                </text>
              ) : null}
              {picker ? (
                <text fg={theme.metadata} width={dateWidth} selectable={false} flexShrink={0} marginRight={1}>
                  {activity.padStart(dateWidth + activity.length - width(activity))}
                </text>
              ) : null}
            </box>,
          ]
        })}
      </scrollbox>
      {focused ? (
        <box flexShrink={0} paddingX={2} paddingTop={1} paddingBottom={picker ? 0 : 1} flexDirection="row" gap={2}>
          <Kbd k="↑↓" label="Move" dim />
          <Kbd k="↵" label="Open" dim />
          <Kbd k="Esc" label="Back" dim />
          {picker ? (
            <>
              <box flexGrow={1} />
              <Kbd k="Ctrl+K" label="Palette" dim />
              <Kbd k="F1" label="Help" dim />
            </>
          ) : null}
        </box>
      ) : null}
    </box>
  )
}
