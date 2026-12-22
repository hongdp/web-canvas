/**
 * Pure pieces of the chat streaming pipeline. The tab runs the incremental
 * tag splitter (`splitStreamingResponse`: a run bubble's live text, see
 * chat/serverRunEvents), the bubble notices and the selection lookup
 * (`relocateResumedSelection`, `clampSelectionRange`). The splitter and the
 * notices are mirrored by scripts/wc_text/stream_handlers.py, which also holds
 * the server loop's own notes and completion warnings. Nothing here reads the
 * store; the editor and the hook's refs come in as arguments.
 */
import { stripDocStatus, chapterAttribute, newChapterAttribute } from '../../utils/text'

/**
 * Bubble text between "the turn started" and the first token. Shared so the
 * chat panel can recognise the wait and show it as such, rather than showing a
 * spinner that looks identical to a stalled connection.
 */
export const ASSISTANT_PLACEHOLDER = 'Thinking...'

/** Written over a placeholder once the server confirms no job can fill it. */
export const INTERRUPTED_NOTICE =
  '⚠️ Interrupted before the model replied (the page reloaded). Send again to retry.'

/**
 * Written when a rejoin could not even attach. Deliberately not "Stopped":
 * nobody stopped anything, and the job is very likely still generating.
 */
export const RECONNECT_FAILED_NOTICE =
  '⚠️ Could not reconnect to this generation — it may still be running on the server. Reload the page to try again.'

/**
 * A bubble that never received its reply: still the placeholder, or a notice
 * this client wrote in its place. Notices count because they are verdicts
 * reached without the server's say (or before it could be asked) — if a job
 * for the bubble turns up after all, the reply must still be able to land.
 * A user's "Stopped" is NOT here: that turn was ended on purpose.
 */
export const isUnfinishedBubble = (content: string): boolean =>
  content === ASSISTANT_PLACEHOLDER || content === INTERRUPTED_NOTICE || content === RECONNECT_FAILED_NOTICE

/** How much of the model's thinking to keep on screen. */
export const REASONING_TAIL_CHARS = 240
/** Minimum gap between reasoning repaints — deltas arrive far faster. */
export const REASONING_PAINT_MS = 250

/** How a partially-streamed response splits into chat text vs. document markup. */
export interface StreamingSplit {
  /** Conversational text destined for the chat bubble. */
  chatText: string
  /** Body of a (possibly still-open) <canvas> block; empty when absent. */
  canvasText: string
  /**
   * The chapter the canvas's `chapter="…"` attribute names. The live preview
   * is routed by it: another chapter's text must never paint over the one
   * that is open (spec D2).
   */
  canvasChapter?: string
  /** The title the canvas's `new_chapter="…"` attribute creates: the preview creates it. */
  canvasNewChapter?: string
  /** Body of a (possibly still-open) <selection_replace> block; empty when absent. */
  selectionReplaceText: string
  isSelectionEdit: boolean
}

/**
 * Locate a passage by its TEXT in a live ProseMirror document.
 *
 * Used when a reload destroyed the selection range: `<edit>` blocks have
 * always relocated themselves by content, and a selection rewrite can do the
 * same instead of being dropped.
 *
 * It walks the real node tree rather than doing string arithmetic on HTML. A
 * plain-text index is NOT a ProseMirror position — every block boundary adds
 * one — so an offset computed from a string lands further off with each
 * preceding paragraph, which is worse than not relocating at all.
 *
 * Returns null when the passage is missing or ambiguous: rewriting the wrong
 * paragraph is a worse outcome than reporting the selection gone.
 */
export interface TextNodeSpan {
  text: string
  from: number
}

/**
 * The selection arrives as an HTML fragment — Editor.tsx serialises the
 * ProseMirror slice, so one paragraph is `<p>text</p>` and two are
 * `<p>a</p><p>b</p>`. The haystack here is the document flattened to text with
 * no tags and no separators between blocks, so the needle has to be reduced
 * the same way or it can never match. It never did: relocation returned null
 * for EVERY resumed selection, single-block ones included.
 *
 * Block tags collapse to nothing rather than to a space, which is what makes a
 * multi-block selection line up with the concatenated text spans.
 */
export function selectionNeedleFromHtml(selectedText: string): string {
  if (!selectedText || selectedText.indexOf('<') === -1) return (selectedText || '').trim()
  const doc = document.implementation.createHTMLDocument('')
  const div = doc.createElement('div')
  // Inert document: no browsing context, so embedded <img src="data:..."> in a
  // selection is never fetched or decoded (same reason as in Editor.tsx).
  div.innerHTML = selectedText
  return (div.textContent || '').trim()
}

export function findTextRangeInSpans(spans: TextNodeSpan[], selectedText: string): { from: number; to: number } | null {
  const needle = selectionNeedleFromHtml(selectedText)
  if (!needle) return null

  // One flat string, with a map back to document positions per character.
  let flat = ''
  const positions: number[] = []
  for (const span of spans) {
    for (let i = 0; i < span.text.length; i++) {
      flat += span.text[i]
      positions.push(span.from + i)
    }
  }

  const first = flat.indexOf(needle)
  if (first === -1) return null
  if (flat.indexOf(needle, first + 1) !== -1) return null   // ambiguous

  const from = positions[first]
  const lastChar = positions[first + needle.length - 1]
  return { from, to: lastChar + 1 }
}

/** Collect the text nodes of a ProseMirror doc with their positions. */
export function collectTextSpans(doc: {
  descendants: (fn: (node: { isText?: boolean; text?: string }, pos: number) => void) => void
}): TextNodeSpan[] {
  const spans: TextNodeSpan[] = []
  doc.descendants((node, pos) => {
    if (node.isText && node.text) spans.push({ text: node.text, from: pos })
  })
  return spans
}

/**
 * Recover the range of a selection whose page died mid-turn.
 *
 * A resumed job carries the selected TEXT, not positions — ProseMirror
 * positions do not survive the editor that produced them. Relocating it
 * against the live document is what lets a rejoined selection rewrite preview
 * and settle where the user actually selected. No-ops once relocated, and
 * whenever there was no resumed selection to begin with.
 *
 * Module-level, taking the refs as arguments, deliberately: a useCallback here
 * would capture them and destabilise the streaming callbacks, whose identity
 * has to stay fixed (see the timeout note in CLAUDE.md — an unstable callback
 * in effect deps is how the test runner wedges). Its one caller is the
 * selection preview in useChatLLM (`previewSelection`), which calls it on
 * every preview event: without it, after a refresh `selectionRange` stayed
 * null and the live preview was skipped for the whole turn.
 */
export function relocateResumedSelection(
  editor: { state: { doc: Parameters<typeof collectTextSpans>[0] } },
  refs: {
    pendingSelectionText: { current: string | null }
    selectionRange: { current: { from: number; to: number } | null }
    selectionEnd: { current: number | null }
  }
): void {
  const pending = refs.pendingSelectionText.current
  if (!pending) return
  const relocated = findTextRangeInSpans(collectTextSpans(editor.state.doc), pending)
  // A FAILED lookup must not consume the pending text. On a reload the editor
  // mounts before the server sync fills it, so the first chunks search an
  // empty document — and when this cleared `pending` regardless, the final
  // apply had nothing left to relocate with either, losing the diff as well
  // as the preview. Leave it set and let a later chunk (or the apply) retry.
  if (!relocated) return
  refs.pendingSelectionText.current = null
  refs.selectionRange.current = relocated
  refs.selectionEnd.current = relocated.to
}

export function clampSelectionRange(
  from: number,
  to: number,
  docSize: number
): { from: number; to: number } | null {
  if (!Number.isFinite(from) || !Number.isFinite(to) || docSize < 0) return null
  if (from < 0 || from > docSize) return null
  return { from, to: Math.min(Math.max(to, from), docSize) }
}

/**
 * Split the accumulated raw stream into conversational text and document
 * markup. Called on every chunk with the FULL text so far — it must tolerate
 * tags that have opened but not yet closed.
 */
// Where document markup begins in text that is otherwise chat. Hidden while
// streaming; the final parse applies it or reports it, and never shows it.
const MARKUP_START_RE = /<edits?\b|<{5,}\s*SEARCH|<canvas\b|<selection_replace>/i
const chatPart = (text: string): string => {
  const at = text.search(MARKUP_START_RE)
  return (at === -1 ? text : text.slice(0, at)).trim()
}

export function splitStreamingResponse(raw: string): StreamingSplit {
  let chatText: string
  let canvasText = ''
  let canvasChapter: string | undefined
  let canvasNewChapter: string | undefined
  let selectionReplaceText = ''
  let isSelectionEdit = false

  const canvasEnd = '</canvas>'
  const selectionStart = '<selection_replace>'
  const selectionEndTag = '</selection_replace>'

  // The opening tag may carry a chapter attribute; it counts once its `>`
  // has arrived. Until then chatPart below keeps the half-tag out of the bubble.
  const canvasOpen = /<canvas\b[^>]*>/i.exec(raw)
  const canvasIdx = canvasOpen ? canvasOpen.index : -1
  const selectionIdx = raw.indexOf(selectionStart)
  // First sign of an <edit> block (open tag or a SEARCH conflict marker).
  const editMatchIdx = raw.search(/<edit\b|<{5,}\s*SEARCH/i)

  if (selectionIdx !== -1) {
    isSelectionEdit = true
    chatText = chatPart(raw.substring(0, selectionIdx))
    const rest = raw.substring(selectionIdx + selectionStart.length)
    const endIdx = rest.indexOf(selectionEndTag)
    if (endIdx !== -1) {
      selectionReplaceText = rest.substring(0, endIdx)
      chatText += '\n\n' + chatPart(rest.substring(endIdx + selectionEndTag.length))
    } else {
      selectionReplaceText = rest
    }
  } else if (editMatchIdx !== -1 && (canvasIdx === -1 || editMatchIdx < canvasIdx)) {
    // Edit blocks are applied on completion; during streaming just hide
    // the noisy SEARCH/REPLACE markup and show the surrounding chat.
    chatText = raw.substring(0, editMatchIdx).trim()
  } else if (canvasIdx !== -1) {
    chatText = raw.substring(0, canvasIdx).trim()
    canvasChapter = chapterAttribute((canvasOpen as RegExpExecArray)[0])
    canvasNewChapter = newChapterAttribute((canvasOpen as RegExpExecArray)[0])
    const rest = raw.substring(canvasIdx + (canvasOpen as RegExpExecArray)[0].length)
    const endIdx = rest.indexOf(canvasEnd)
    if (endIdx !== -1) {
      canvasText = rest.substring(0, endIdx)
      chatText += '\n\n' + chatPart(rest.substring(endIdx + canvasEnd.length))
    } else {
      canvasText = rest
    }
  } else {
    // A tag still arriving (`<canvas chap`) is markup, not chat.
    chatText = MARKUP_START_RE.test(raw) ? chatPart(raw) : raw
  }

  return { chatText: stripDocStatus(chatText), canvasText, canvasChapter, canvasNewChapter, selectionReplaceText, isSelectionEdit }
}
