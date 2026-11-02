import { htmlToPlainText } from './convert'

/**
 * A chapter's title and its leading <h1>, as pure decision functions.
 *
 * The rule (2026-11-01): a chapter's title IS its leading <h1>
 * whenever the reviewed content has one; a title of its own is kept only
 * where there is no leading <h1>.
 * - The title follows the heading of the content that results from an edit,
 *   read as REVIEWED (reviewedH1Text: pending additions left out, pending
 *   deletions still read). Accept, Reject, Undo and accepting one hunk need
 *   no cases of their own: a heading still under review is not the heading
 *   yet, so the title follows when the change is accepted, Reject leaves the
 *   old heading (and so the old title), and Undo follows the content back.
 * - The title changes only when the reviewed heading itself changed in the
 *   edit. Typing in the body never touches it, and a book whose title
 *   differs from its heading (from before this rule; nothing is migrated)
 *   keeps that title until its heading next changes.
 * - Renaming (the header input, the agent's rename_chapter) rewrites the
 *   leading <h1> (contentWithRenamedHeading). While that heading carries a
 *   change under review (headingUnderReview) a rename is refused: resolve the
 *   heading change first.
 * - Two chapters may share a title.
 *
 * Mirrored by wc_text/title_sync.py (parity-tested).
 *
 * Perf contract (do not "simplify" back to DOM parsing): this runs on every
 * editor update. A heading is matched by bounded regexes over the first 4KB
 * (its text is parsed, at most 2000 chars); leading blocks that are all pending
 * addition are skipped by regex only — at most 8, however long (a picture's
 * data URL) — never parsed as a DOM. No innerHTML, which materializes <img>
 * elements and re-decoded hundreds of base64 images per keystroke on large
 * imports (see the original fix in App.tsx).
 */
const LEADING_H1 = /^\s*<h1[^>]*>([\s\S]{0,2000}?)<\/h1>/i

/** Plain text of a leading <h1>, or null if the content has none. */
export function leadingH1Text(html: string): string | null {
  const match = LEADING_H1.exec(html.slice(0, 4096))
  if (!match) return null
  const text = htmlToPlainText(match[1]).trim()
  return text || null
}

/**
 * Plain text of a leading <h1> as the user has accepted it: pending diff
 * additions (<ins>) left out, pending deletions (<del>) still read — the
 * chapter's rejected reading.
 *
 * Problem: an assistant write that inserted a chapter heading arrives as
 *   `<h1><ins>第二章 …</ins></h1>`. leadingH1Text reads that as the new
 *   heading, so on Accept the heading looked "untouched" (same text before
 *   and after) and the chapter list never took the new title.
 * Fix: decide on the reviewed text. Every leading block that is all pending
 *   addition (the inserted <h1>, an epigraph inserted with it) is skipped,
 *   so the heading they were inserted above is read.
 */
const BLOCK_OPEN = /^\s*<([a-z][a-z0-9]*)\b[^>]*>/i
const LEADING_DIFF_THEN_H1 = /^\s*(?:<(ins|del)\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]{0,2000}?<\/\1>\s*)+<h1\b/i
// Pending review markup is an <ins>/<del> carrying data-diff-id (what diffHtml
// writes and the review banner counts); a plain <ins>/<del> pasted or typed in
// is ordinary text styling, never a change under review.
const INS_SPAN = /<ins\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]*?<\/ins>/gi
const DEL_SPAN = /<del\b[^>]*\bdata-diff-id\b[^>]*>([\s\S]*?)<\/del>/gi
const PENDING_INS = /<ins\b[^>]*\bdata-diff-id\b/i

/** The rejected reading of a fragment: pending additions out, pending deletions read as text. */
const rejectedReading = (html: string) => html.replace(INS_SPAN, '').replace(DEL_SPAN, '$1')

/**
 * A block's content is all pending addition: a pending <ins> in it, and nothing
 * left (no text, no picture) without it. Regexes only — no DOM parse — since a
 * leading block can be long and this runs on every editor update.
 */
function allPending(inner: string): boolean {
  if (!PENDING_INS.test(inner)) return false
  const rest = rejectedReading(inner)
  return !/<img\b/i.test(rest) && rest.replace(/<[^>]*>/g, '').replace(/&nbsp;|&#160;/gi, '').trim() === ''
}

export function reviewedH1Text(html: string): string | null {
  let rest = html
  for (let i = 0; i < 8; i++) {
    const h1 = LEADING_H1.exec(rest.slice(0, 4096))
    if (h1) {
      const text = htmlToPlainText(rejectedReading(h1[1])).trim()
      if (text) return text
      if (!PENDING_INS.test(h1[1])) return null
      rest = rest.slice(h1[0].length)
      continue
    }
    // Any other leading block that is all pending addition (an epigraph or a
    // picture inserted with the heading) is not there yet either: read past it.
    // Bounded by a block count, not bytes: an inserted picture's data URL can
    // be far longer than any byte window.
    const open = BLOCK_OPEN.exec(rest.slice(0, 1024))
    if (!open || !PENDING_INS.test(rest.slice(open[0].length, open[0].length + 256))) return null
    const close = new RegExp(`</${open[1]}\\s*>`, 'i').exec(rest.slice(open[0].length))
    if (!close) return null
    const end = open[0].length + close.index
    if (!allPending(rest.slice(open[0].length, end))) return null
    rest = rest.slice(end + close[0].length)
  }
  return null
}

/**
 * Whether the leading heading carries a change still under review (renaming
 * waits for it): its text differs between the two readings, or the leading
 * <h1> holds diff markup at all — the same test contentWithRenamedHeading
 * refuses on, so a rename is never half-done (title changed, heading not).
 */
export function headingUnderReview(html: string): boolean {
  // Review markup directly ahead of the heading: a heading replaced by one with
  // other attributes leaves the old text as a bare <del> before the new <h1>.
  // Only when an <h1> follows — a headingless chapter's deleted first paragraph
  // is not a heading change.
  if (LEADING_DIFF_THEN_H1.test(html.slice(0, 4096))) return true
  const match = LEADING_H1.exec(html.slice(0, 4096))
  if (match && /data-diff/i.test(match[0])) return true
  return leadingH1Text(html) !== reviewedH1Text(html)
}

/**
 * The title the edited document should adopt, or null to leave it alone.
 *
 * @param prevContent the document's content before this edit
 * @param nextContent the editor's new HTML
 * @param currentTitle the chapter's current title
 */
export function titleFollowingHeading(
  prevContent: string,
  nextContent: string,
  currentTitle: string | undefined
): string | null {
  const nextH1 = reviewedH1Text(nextContent)
  if (!nextH1) return null                                 // no heading: a title is never cleared
  if (nextH1 === currentTitle) return null                 // already in sync
  if (nextH1 === reviewedH1Text(prevContent)) return null  // the heading did not change in this edit
  return nextH1
}

/** Minimal escaping for text placed inside an <h1> element. */
function escapeHtmlText(text: string): string {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

/**
 * The reverse linkage: content with its leading <h1> rewritten to the new
 * title, or null when there is nothing to rewrite — no leading h1 (a rename
 * must not restructure the document by inserting one), heading already says
 * this, empty title, or the heading carries pending diff markup (rewriting
 * would silently destroy spans the user is still reviewing).
 *
 * Called on COMMIT of the title input (blur / Enter), not per keystroke: a
 * content update re-parses the whole document in the editor, which a very
 * large import cannot afford per key.
 */
export function contentWithRenamedHeading(content: string, newTitle: string): string | null {
  const title = newTitle.trim()
  if (!title) return null
  const match = LEADING_H1.exec(content.slice(0, 4096))
  if (!match) return null
  if (match[0].includes('data-diff')) return null
  if (htmlToPlainText(match[1]).trim() === title) return null
  // Rebuilt from its parts: a string replace of the old text corrupted an empty
  // heading (it matched at the open tag) and a title holding $& or $1.
  const open = /<h1[^>]*>/i.exec(match[0])!
  const rewritten = match[0].slice(0, open.index + open[0].length) + escapeHtmlText(title) + '</h1>'
  return rewritten + content.slice(match[0].length)
}

/**
 * The header input's commit (blur): the content its rename leads to, and
 * whether to keep a version first — or null when nothing is to be written.
 * Only a title that actually changed during this focus rewrites the heading:
 * focusing and leaving must not migrate a chapter whose title differs from its
 * <h1>. A heading that read something other than the old title is kept as a
 * version before it is overwritten (the server's rename_chapter does the same).
 * UI only: not part of the Python mirror.
 */
export function headerRenameCommit(content: string, titleAtFocus: string | null, title: string): { content: string; keepVersion: boolean } | null {
  if (titleAtFocus === null || titleAtFocus === title) return null
  const renamed = contentWithRenamedHeading(content, title)
  if (renamed === null) return null
  return { content: renamed, keepVersion: leadingH1Text(content) !== titleAtFocus }
}
