import type { ChatMessage } from '../types/chat'

/**
 * Whether a run of this chat is running: it keeps the review mode it started
 * with, so the chat input's switch is held. A PAUSED run does not hold it (a
 * resume or an answer carries the switch's value), and neither does a QUEUED
 * one: it keeps the reviewEdits its request was queued with, and one left
 * behind a Stop must not hold the switch while nothing runs.
 */
export function runInFlight(messages: ReadonlyArray<Pick<ChatMessage, 'agent'>>, isStreaming: boolean): boolean {
  return isStreaming || messages.some(m => {
    const status = m.agent?.run?.status
    return status === 'running'
  })
}

/**
 * The review mode of the run that holds the switch, when the server reported
 * it: a queued run keeps the mode it was sent with, so when it starts the held
 * switch shows that mode — not the tab's — and says truly how it writes.
 */
export function runningReviewMode(messages: ReadonlyArray<Pick<ChatMessage, 'agent'>>): boolean | undefined {
  const running = messages.find(m => m.agent?.run?.status === 'running')
  return running?.agent?.run?.reviewEdits
}
