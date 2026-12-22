import { useEffect, useLayoutEffect, useRef, type RefObject } from 'react'

/**
 * How the chat list should move to its newest message.
 *
 * Problem: on a phone the chat opened at its FIRST message after a reload.
 * Root Cause: in the portrait layout the message list is `display: none`
 * while the chat dock is collapsed, which is how every page load starts. The
 * history arrives while it is hidden, so the scroll to the end does nothing,
 * and opening the dock later changed no message, so nothing scrolled: the list
 * appeared with `scrollTop` 0.
 * Fix: scroll when the list becomes visible as well as when the messages
 * change, and jump (no animation) whenever there is no earlier position to
 * animate from — the list just appeared, or the history just loaded.
 *
 * Problem: while the agent wrote, the chat could not be scrolled — every
 * streamed delta pulled the list back to the end.
 * Root Cause: each change of `messages` (one per delta) re-pinned the list
 * and scrolled it, whatever the reader had done since.
 * Fix: a change only FOLLOWS (with a jump, see `chatScrollBehavior`) the end while the reader is there (`pinned`).
 * Only the list appearing, the history loading, or the user sending a message
 * moves a reader who scrolled up (`force`). And a scroll event unpins only
 * when the list moved UP, even within the slack: our own smooth scroll still under way, or content
 * that grew under it, reads as "far from the end" too and must not unpin.
 */
export type ChatScrollState = {
  count: number
  shown: boolean
  /** The new messages include one the user sent. */
  userSent?: boolean
  /** The list was replaced, not appended to (another book's history). */
  replaced?: boolean
}

export type ChatScrollAction = { behavior: 'instant' | 'smooth'; force: boolean }

export function chatScrollBehavior(
  prev: ChatScrollState | null,
  next: ChatScrollState,
): ChatScrollAction | null {
  if (!next.shown || next.count === 0) return null
  if (!prev || !prev.shown || prev.count === 0) return { behavior: 'instant', force: true }
  // The list was replaced, not appended to (another book's history): a load.
  if (next.replaced) return { behavior: 'instant', force: true }
  if (next.userSent) return { behavior: 'smooth', force: true }
  // Following a stream jumps: a smooth scroll restarted on every delta is
  // always under way, and it swallows the reader's wheel (measured in Chromium
  // at 20–30 ms per delta), so they could never scroll up.
  return { behavior: 'instant', force: false }
}

/** Scrolls the list itself, never the page around it. */
export function scrollChatToBottom(el: HTMLElement, behavior: 'instant' | 'smooth'): void {
  if (behavior === 'instant') el.scrollTop = el.scrollHeight
  else el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
}

/** Distance from the end, in px, that still counts as "at the newest message". */
const PINNED_SLACK = 48

type RoleCarrier = { role?: unknown } | string | null | undefined

const isUserMessage = (m: RoleCarrier) =>
  typeof m === 'object' && m !== null && m.role === 'user'

/** A message's id when it has one, else the message itself. */
const messageKey = (m: RoleCarrier): unknown =>
  typeof m === 'object' && m !== null && 'id' in m ? (m as { id: unknown }).id : m

/**
 * Wires the above to the list: `shown` is false only where the CSS hides the
 * list (the collapsed portrait dock). A picture that decodes after the jump
 * makes the list taller, so a `load` inside it jumps again — only while the
 * reader is still at the end, never pulling them back from older messages.
 */
export function useChatAutoScroll(
  ref: RefObject<HTMLElement | null>,
  messages: readonly RoleCarrier[],
  shown: boolean,
): void {
  const last = useRef<ChatScrollState | null>(null)
  const lastKey = useRef<unknown>(undefined)
  const pinned = useRef(true)
  useLayoutEffect(() => {
    const prevCount = last.current?.count ?? 0
    const userSent = messages.length > prevCount && messages.slice(prevCount).some(isUserMessage)
    // An append keeps the old last message where it was. Not the FIRST message:
    // every book starts with the same welcome message id.
    const replaced = prevCount > 0
      && (messages.length < prevCount || messageKey(messages[prevCount - 1]) !== lastKey.current)
    lastKey.current = messageKey(messages[messages.length - 1])
    const next = { count: messages.length, shown, userSent, replaced }
    const action = chatScrollBehavior(last.current, next)
    last.current = next
    if (!action || !ref.current) return
    if (action.force) pinned.current = true
    if (pinned.current) scrollChatToBottom(ref.current, action.behavior)
  }, [ref, messages, shown])
  useEffect(() => {
    const el = ref.current
    if (!el) return
    let lastTop = el.scrollTop
    const onScroll = () => {
      const top = el.scrollTop
      const dist = el.scrollHeight - top - el.clientHeight
      // Up first: a trackpad or a finger moves 10–30 px a frame, inside the
      // slack, and re-pinning there let the next delta pull them back (measured).
      if (top < lastTop && dist > 1) pinned.current = false  // only the reader moves the list up
      else if (dist <= PINNED_SLACK) pinned.current = true
      lastTop = top
    }
    const onLoad = () => {
      if (pinned.current) scrollChatToBottom(el, 'instant')
    }
    el.addEventListener('scroll', onScroll)
    el.addEventListener('load', onLoad, true)  // `load` does not bubble; capture sees each <img>
    return () => {
      el.removeEventListener('scroll', onScroll)
      el.removeEventListener('load', onLoad, true)
    }
  }, [ref])
}
