/**
 * Chapter sync against the server's revisions (docs/features/
 * backend_authority.md phase 1).
 *
 * The server owns each chapter's revision. A local chapter remembers the
 * revision its text is based on (`CanvasDocument.revision`) and whether it
 * holds an edit the server has not confirmed (`unsynced`, persisted with the
 * chapter so a reload cannot drop it). A save names its base revision; if
 * another tab or device wrote first the server refuses it, and the local
 * text is kept in version history while the server's copy takes its place —
 * shown, never silently merged.
 */
import type { CanvasDocument } from '../types/document'
import type { ServerDocumentMeta } from './types'
import { useAppStore } from './useAppStore'
import { saveDocumentsToIndexedDB } from './persistence'
import { withAutoSavePaused } from './syncRuntime'

/** This tab's id, sent with its writes; the server echoes it in their events. */
export const CLIENT_ID: string =
  typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `c-${Date.now()}-${Math.random().toString(36).slice(2)}`

export const CLIENT_ID_HEADER = 'X-Client-Id'

/** What a chapter looked like when the server last confirmed it. */
export type ServerCopy = Pick<CanvasDocument, 'title' | 'content'>

/**
 * This page's record of the server's copy of each loaded chapter.
 *
 * A save sends a chapter only when it differs from this (or is flagged
 * unsynced). Recording it when content LOADS — not only after a save —
 * matters: an unchanged chapter re-sent after a reload would bump its
 * revision and turn another tab's next save into a conflict.
 */
export const serverCopies = new Map<string, ServerCopy>()

export const recordServerCopy = (id: string, copy: ServerCopy) => {
  serverCopies.set(id, { title: copy.title, content: copy.content })
}

/** Does this chapter's text or title still need to reach the server? */
export const needsTextSync = (doc: CanvasDocument): boolean => {
  if (doc.unsynced) return true
  const prev = serverCopies.get(doc.id)
  return !prev || prev.title !== doc.title || prev.content !== doc.content
}

/** A chapter as the book's list names it: metadata only, its text loaded on demand. */
export const stubFromServerMeta = (meta: ServerDocumentMeta): CanvasDocument => ({
  id: meta.id,
  title: meta.title,
  content: '',
  contentLoaded: false,
  createdAt: meta.createdAt,
  updatedAt: meta.updatedAt,
  ...(typeof meta.revision === 'number' ? { revision: meta.revision } : {}),
  ...(meta.pinned ? { pinned: true } : {}),
})

/** The body that creates a chapter on the server (a book's POST, `POST …/documents`). */
export const newChapterBody = (doc: CanvasDocument) => ({
  id: doc.id,
  title: doc.title,
  content: doc.content,
  createdAt: doc.createdAt,
  updatedAt: doc.updatedAt
})

/**
 * Problem: every chapter save was followed, 3 s later, by a second save of
 *   the book — its whole chat history and settings again — that carried
 *   nothing new; so was every chapter adopted from a run or another tab.
 * Root cause: the save's own bookkeeping (the new revision, `unsynced`
 *   cleared) replaces `documents`, and the auto-save subscription takes any
 *   new `documents` for an edit.
 * Fix: a write that only records what the server already holds is `quiet` —
 *   made with the auto-save paused, so it moves the subscription's baseline
 *   and schedules nothing. An edit typed while the request was in flight
 *   scheduled its own save when it was typed, and the chapter stays unsynced.
 *   A write the server still has something to learn from is NOT quiet: a
 *   chapter the server had to create is appended there, and the save this
 *   schedules is what sends its place in the book (`documentOrder`).
 */
const writeDocs = (update: (doc: CanvasDocument) => CanvasDocument | null, options?: { quiet?: boolean }) => {
  const write = () => useAppStore.setState(s => ({
    documents: s.documents.map(d => update(d) ?? d)
  }))
  if (options?.quiet) withAutoSavePaused(write)
  else write()
  saveDocumentsToIndexedDB(useAppStore.getState().documents, true)
}

/**
 * A save landed: the server now holds `sent` at `revision`. The chapter is
 * synced unless it changed again while the request was in flight — then it
 * stays unsynced, now based on the revision just written.
 *
 * `quiet`: the server learns nothing from a follow-up save (see writeDocs).
 */
export const markSaved = (id: string, sent: ServerCopy, revision: number | undefined, options?: { quiet?: boolean }) => {
  recordServerCopy(id, sent)
  writeDocs(d => {
    if (d.id !== id) return null
    const unchanged = d.content === sent.content && d.title === sent.title
    return { ...d, ...(revision !== undefined ? { revision } : {}), unsynced: unchanged ? false : d.unsynced }
  }, options)
}

/** Called after a server copy of a chapter is adopted (services/pastedImages re-applies image swaps). */
const adoptListeners = new Set<(id: string) => void>()

export function onChapterAdopted(listener: (id: string) => void): () => void {
  adoptListeners.add(listener)
  return () => { adoptListeners.delete(listener) }
}

/**
 * The server's copy of a chapter, adopted as synced (it never marks the
 * chapter unsynced). Quiet: there is nothing in it to send back.
 */
export const adoptServerChapter = (id: string, server: { title?: string; content: string; revision?: number }) => {
  writeDocs(d => d.id !== id ? null : {
    ...d,
    content: server.content,
    ...(server.title !== undefined ? { title: server.title } : {}),
    ...(server.revision !== undefined ? { revision: server.revision } : {}),
    contentLoaded: true,
    unsynced: false
  }, { quiet: true })
  const doc = useAppStore.getState().documents.find(d => d.id === id)
  if (doc) recordServerCopy(id, doc)
  adoptListeners.forEach((listener) => listener(id))
}

/**
 * The server refused a save: another write landed first (409). Keep the
 * local text as a version, take the server's copy, and say so.
 */
export const resolveConflict = (doc: CanvasDocument, server: { title?: string; content: string; revision: number }) => {
  const s = useAppStore.getState()
  const local = s.documents.find(d => d.id === doc.id) ?? doc
  // Both copies say the same thing: nothing was lost, nothing to tell.
  if (local.content === server.content && (server.title === undefined || local.title === server.title)) {
    adoptServerChapter(doc.id, server)
    return
  }
  s.createVersionSnapshot(`Your unsynced edit of "${doc.title}", kept when another copy was saved first`, doc.id)
  adoptServerChapter(doc.id, server)
  useAppStore.getState().setSyncNotice({ kind: 'conflict', documentTitle: doc.title })
}

/**
 * The book's chapters as the server lists them, keeping each local chapter
 * that holds an unsynced edit — its text, title and base revision — instead
 * of replacing it with an empty stub.
 *
 * Problem: every load rebuilt the list from server metadata with
 *   `content: ''`, so an edit typed in the last seconds before a tab closed
 *   (the server save is debounced; IndexedDB had it) was overwritten on the
 *   next load and lost.
 * Fix: an unsynced chapter survives the load and is saved with its base
 *   revision; if another copy was saved meanwhile, that is a conflict and
 *   the edit goes to version history rather than nowhere. A chapter only
 *   this device holds (created while the server was unreachable) is kept.
 */
export const mergeServerChapters = (serverDocs: CanvasDocument[], localDocs: CanvasDocument[]): CanvasDocument[] => {
  const localById = new Map(localDocs.map(d => [d.id, d]))
  const merged = serverDocs.map(doc => {
    const local = localById.get(doc.id)
    if (!local?.unsynced || local.contentLoaded === false) return doc
    return { ...doc, title: local.title, content: local.content, contentLoaded: true, unsynced: true, revision: local.revision ?? doc.revision }
  })
  const serverIds = new Set(serverDocs.map(d => d.id))
  const onlyHere = localDocs.filter(d => d.unsynced && d.contentLoaded !== false && !serverIds.has(d.id))
  return [...merged, ...onlyHere]
}

/**
 * "Replace all chapters" on the server: one request carrying the book's
 * whole chapter list with `replaceAll` (the server deletes the chapters it
 * held, keeps their versions, and publishes a `replaced` event).
 *
 * Problem: the replacement only swapped the local list. The next save PUT
 *   each new chapter, got 404 and appended it, so the replaced chapters
 *   stayed on the server and came back on the next load or resync.
 * Fix: the local list is replaced first (importAllDocuments), its chapters
 *   flagged unsynced, then this request sends it. Until the server holds it
 *   the replacement is PENDING for the book: a save sends it again before
 *   anything else (syncToServer) and sends no chapter on its own, and a
 *   resync does not bring the old list back (bookEvents). A book swap or
 *   reload forgets it: the chapters are then ordinary unsynced ones, kept
 *   beside the server's and saved by the normal path.
 */
interface PendingReplace {
  bookId: string
  /** The request under way, if any. */
  inFlight: Promise<boolean> | null
}
let pendingReplace: PendingReplace | null = null
/**
 * Per book, how many replacements this tab started: a read or a save of that
 * book begun before the latest one is out of date. Per book, not one counter:
 * a replacement in another book must not make this book's save drop its
 * chapters (a save goes on after its book is swapped out, and nothing would
 * send them again).
 */
const replaceEpochs = new Map<string, number>()

/** Is a replacement of this book's chapters still to reach the server? */
export const chapterReplacePending = (bookId: string): boolean => pendingReplace?.bookId === bookId

/** Counts the replacements of this book started in this tab (bookEvents.resyncBookOnce, syncToServer). */
export const chapterReplaceEpoch = (bookId: string): number => replaceEpochs.get(bookId) ?? 0

/** Forget a pending replacement: another book, or this one as the server holds it, was loaded. */
export const abandonChapterReplace = () => { pendingReplace = null }

/**
 * Is this replacement still the one to send, for the book that is open?
 *
 * Problem: a replacement chained behind an earlier one (a second import
 *   while the first request was out) read the store's chapters only when it
 *   finally ran. If the writer had opened or created another book by then,
 *   that book's chapters were POSTed with replaceAll to the old book: the
 *   server deleted the old book's chapters and kept the other book's. A
 *   request already out when the book changed then marked the open book's
 *   chapters saved (an id like `doc-1` is shared) and adopted the old book's
 *   stamp as the open book's.
 * Root cause: abandoning a replacement (a book swap or reload) cleared
 *   `pendingReplace` but neither cancelled the queued request nor told the
 *   response handler; nothing checked which book was open.
 * Fix: a replacement is sent only while it is the live pending one and its
 *   book is the open one, and its answer is applied only under the same
 *   test. One that is no longer wanted resolves true — nothing is left to
 *   send for it — and marks nothing saved.
 */
const isLive = (pending: PendingReplace): boolean =>
  pendingReplace === pending && (useAppStore.getState().activeBookId || 'default') === pending.bookId

/**
 * POST the book's loaded chapters as its whole list. True once the server
 * holds them, has no such book, or the replacement is no longer wanted (see
 * isLive: then nothing is sent, or its answer is not applied). Only a live
 * replacement that landed marks chapters saved.
 */
async function postReplace(pending: PendingReplace): Promise<boolean> {
  if (!isLive(pending)) return true
  const { bookId } = pending
  const s = useAppStore.getState()
  const docs = s.documents.filter(d => d.contentLoaded !== false)
  const sent: ServerCopy[] = docs.map(d => ({ title: d.title, content: d.content }))
  try {
    const res = await fetch(`/api/books/${bookId}/documents`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': s.csrfToken || '', [CLIENT_ID_HEADER]: CLIENT_ID },
      body: JSON.stringify({ documents: docs.map(newChapterBody), replaceAll: true })
    })
    // Abandoned while out: whatever the server answered is not this tab's to apply.
    if (!isLive(pending)) return true
    // No such book on the server: the save that creates it sends every chapter.
    if (res.status === 404) return true
    if (!res.ok) return false
    let body: { updatedAt?: string; revision?: number } | null = null
    try { body = await res.json() } catch { /* older server: no body */ }
    if (!isLive(pending)) return true
    useAppStore.getState().adoptServerUpdatedAt(body?.updatedAt)
    // Created: each chapter is at the revision the server gave it. Quiet: the
    // server holds the list and its order. A chapter edited meanwhile stays
    // unsynced, based on that revision; one removed meanwhile is not recorded.
    const present = new Set(useAppStore.getState().documents.map(d => d.id))
    docs.forEach((d, i) => {
      if (present.has(d.id)) markSaved(d.id, sent[i], typeof body?.revision === 'number' ? body.revision : 1, { quiet: true })
    })
    return true
  } catch (e) {
    if (!isLive(pending)) return true
    console.error('Failed to replace the chapters on the server', e)
    return false
  }
}

/** Send a pending replacement, after `after` (an earlier one still under way). */
function sendReplace(pending: PendingReplace, after: Promise<unknown> = Promise.resolve()): Promise<boolean> {
  if (pending.inFlight) return pending.inFlight
  const request = after.then(() => postReplace(pending)).then(ok => {
    pending.inFlight = null
    if (ok && pendingReplace === pending) pendingReplace = null
    return ok
  })
  pending.inFlight = request
  return request
}

/**
 * Start replacing the book's chapters on the server with the local list.
 * Resolves false when the request failed; the replacement then stays pending.
 */
export const startChapterReplace = (bookId: string): Promise<boolean> => {
  // A replacement still under way goes first: the server must end on this one.
  const previous = pendingReplace?.inFlight ?? undefined
  const pending: PendingReplace = { bookId, inFlight: null }
  pendingReplace = pending
  replaceEpochs.set(bookId, chapterReplaceEpoch(bookId) + 1)
  return sendReplace(pending, previous)
}

/**
 * Send this book's pending replacement, if it has one. True when nothing is
 * left pending for the book.
 *
 * Problem: a save waiting on one replacement went on as soon as it landed,
 *   although a second import had queued another behind it: its chapters
 *   were PUT (404) and appended while that replacement was still out.
 * Fix: wait for replacements until none is pending for the book — one
 *   started while waiting is waited for too.
 */
export const flushChapterReplace = async (bookId: string): Promise<boolean> => {
  while (pendingReplace?.bookId === bookId) {
    const pending = pendingReplace
    if (!(await sendReplace(pending))) return false
    // Landed (sendReplace forgot it) or superseded: look again.
    if (pendingReplace === pending) return true
  }
  return true
}

/**
 * Save the unsynced chapters of a book that is NOT the one being opened.
 *
 * The local cache holds the book this device last had open; the account may
 * have moved to another book on another device since, and startup opens
 * that one. Merging the cache into it would put one book's chapters in
 * another, and replacing the cache would lose them — so they go to their
 * own book first. One that lost the race is kept in that book's version
 * history, as a conflict in the open book is.
 */
export async function saveOtherBookEdits(bookId: string, docs: CanvasDocument[], fetchFn: typeof fetch = fetch): Promise<void> {
  const csrf = useAppStore.getState().csrfToken || ''
  const headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf, [CLIENT_ID_HEADER]: CLIENT_ID }
  const base = `/api/books/${encodeURIComponent(bookId)}`
  await Promise.all(docs.filter(d => d.unsynced && d.contentLoaded !== false).map(async d => {
    try {
      const res = await fetchFn(`${base}/documents/${d.id}`, {
        method: 'PUT',
        headers,
        body: JSON.stringify({ title: d.title, content: d.content, ...(d.revision !== undefined ? { baseRevision: d.revision } : {}) })
      })
      if (res.status === 404) {
        await fetchFn(`${base}/documents`, {
          method: 'POST',
          headers,
          body: JSON.stringify({ documents: [newChapterBody(d)] })
        })
      } else if (res.status === 409) {
        await fetchFn(`${base}/versions`, {
          method: 'POST',
          headers,
          body: JSON.stringify({
            id: `ver-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
            documentId: d.id,
            title: `Your unsynced edit of "${d.title}", kept when another copy was saved first`,
            timestamp: new Date().toISOString(),
            content: d.content
          })
        })
      }
    } catch (e) {
      console.error(`[documentSync] Could not save ${d.id} to book ${bookId}`, e)
    }
  }))
}
