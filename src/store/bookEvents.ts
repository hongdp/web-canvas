/**
 * Live chapter changes from the server (docs/features/backend_authority.md
 * §2.2): one EventSource per open book.
 *
 * Another tab's or device's save arrives as it happens, instead of on the
 * next window focus — which reloaded the whole book. This tab ignores the
 * echo of its own writes (they carry its client id).
 *
 * A chapter with an unsynced edit here is never overwritten by an event:
 * its next save names its base revision, and the server turns the clash
 * into a conflict, kept in version history (documentSync), not a silent loss.
 */
import type { CanvasDocument } from '../types/document'
import type { ServerDocumentMeta } from './types'
import { useAppStore } from './useAppStore'
import { saveDocumentsToIndexedDB } from './persistence'
import { CLIENT_ID, adoptServerChapter, chapterReplaceEpoch, chapterReplacePending, mergeServerChapters, stubFromServerMeta } from './documentSync'
import { withAutoSavePaused } from './syncRuntime'
import { normalizeBrParagraphs } from '../utils/convert'
import { emitRunCatchUp, emitRunEvent } from './runEvents'
import type { ServerRunEvent } from '../services/serverRuns'

export interface BookEvent {
  id: number
  type: 'document' | 'documents' | 'run' | 'attachments'
  kind: 'updated' | 'deleted' | 'created' | 'replaced' | 'reordered'
  documentId?: string
  documentIds?: string[]
  revision?: number
  /** A chapter's new title, when the write changed it (rename_chapter, the header input). */
  title?: string
  clientId?: string | null
}

export interface BookEventDeps {
  bookId: string
  fetchFn?: typeof fetch
}

const docOf = (id: string) => useAppStore.getState().documents.find(d => d.id === id)

/** How long one read of a resync (the book, or one chapter) may take. */
export const RESYNC_READ_TIMEOUT_MS = 30_000

/**
 * GET `url` as JSON, or null when the server refuses it; rejects when the
 * read takes longer than RESYNC_READ_TIMEOUT_MS.
 *
 * Problem: resyncs of a book share one pass (resyncBook), so a pass whose GET
 *   never settled — a half-open connection after a phone slept or changed
 *   networks — held every later resync of that book, the reconnect catch-up
 *   and a run's `open` event included, until the request finally failed.
 * Fix: each read is aborted after a time limit; the pass rejects, and the
 *   pass asked for meanwhile runs. A timer of our own rather than
 *   AbortSignal.timeout, which test clocks cannot advance.
 */
async function readJson(deps: BookEventDeps, url: string): Promise<unknown> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), RESYNC_READ_TIMEOUT_MS)
  try {
    const res = await (deps.fetchFn ?? fetch)(url, { signal: controller.signal })
    if (!res.ok) return null
    return await res.json()
  } finally {
    clearTimeout(timer)
  }
}

/** Fetch a chapter and adopt it, unless it holds an unsynced edit by then. */
async function refetchChapter(id: string, deps: BookEventDeps): Promise<void> {
  const data = await readJson(deps, `/api/books/${deps.bookId}/documents/${id}`) as { title?: string; content?: unknown; revision?: unknown } | null
  if (!data) return
  // The user may have typed while the request was in flight.
  const now = docOf(id)
  if (!now || now.unsynced || typeof data.content !== 'string') return
  adoptServerChapter(id, {
    title: data.title,
    content: normalizeBrParagraphs(data.content),
    ...(typeof data.revision === 'number' ? { revision: data.revision } : {})
  })
}

/** One pass of resyncBook: fetch the book, apply its list, refetch what moved. */
async function resyncBookOnce(deps: BookEventDeps): Promise<void> {
  const epoch = chapterReplaceEpoch(deps.bookId)
  const server = await readJson(deps, `/api/books/${deps.bookId}`) as { documents?: unknown } | null
  if (!Array.isArray(server?.documents) || useAppStore.getState().activeBookId !== deps.bookId) return
  // This tab replaced the chapter list after the read began, or the server
  // does not hold the replacement yet: the list read is the one replaced.
  if (chapterReplacePending(deps.bookId) || chapterReplaceEpoch(deps.bookId) !== epoch) return
  const local = useAppStore.getState().documents
  const localById = new Map(local.map(d => [d.id, d]))
  const stale: string[] = []
  const listed: CanvasDocument[] = server.documents.map((m: ServerDocumentMeta) => {
    const mine = localById.get(m.id)
    if (!mine) return stubFromServerMeta(m)
    // The pin is metadata the server owns: another tab's change arrives here.
    const withPin = Boolean(m.pinned) === Boolean(mine.pinned) ? mine : { ...mine, pinned: Boolean(m.pinned) }
    if (typeof m.revision === 'number' && !mine.unsynced && mine.revision !== m.revision) {
      if (mine.contentLoaded === false) return { ...withPin, title: m.title, revision: m.revision }
      stale.push(m.id)
    }
    return withPin
  })
  const documents = mergeServerChapters(listed, local)
  const activeGone = !documents.some(d => d.id === useAppStore.getState().activeDocumentId)
  // With the auto-save running: a changed `activeDocumentId` is this tab's
  // own, and the save this schedules sends it.
  useAppStore.setState({
    documents,
    ...(activeGone && documents[0] ? { activeDocumentId: documents[0].id } : {})
  })
  saveDocumentsToIndexedDB(documents, true)
  await Promise.all(stale.map(id => refetchChapter(id, deps)))
}

/** The resync under way for a book, and whether another was asked for meanwhile. */
interface RunningResync {
  promise: Promise<void>
  again: boolean
  /** The latest request's deps: the pass that follows uses them. */
  deps: BookEventDeps
}
const runningResyncs = new Map<string, RunningResync>()

/**
 * Bring the book in line with the server: its chapter list and order, and
 * any loaded chapter whose revision moved. Used for structural events and
 * after a reconnect, when events may have been missed.
 *
 * Problem: every structural event fetched the whole book (chapters,
 *   versions, settings, the chat) on its own, so a run that created or
 *   moved N chapters cost N overlapping GETs, applied in the order they
 *   happened to arrive — an older answer landing last left a stale list.
 * Fix: one pass per book at a time. A request made while a pass runs joins
 *   it and asks for one more pass after it, which sees everything the
 *   server did up to then; all of them resolve when that pass is done.
 */
export function resyncBook(deps: BookEventDeps): Promise<void> {
  const running = runningResyncs.get(deps.bookId)
  if (running) {
    running.again = true
    running.deps = deps
    return running.promise
  }
  const entry: RunningResync = { promise: Promise.resolve(), again: false, deps }
  runningResyncs.set(deps.bookId, entry)
  entry.promise = (async () => {
    try {
      for (;;) {
        entry.again = false
        try {
          await resyncBookOnce(entry.deps)
        } catch (e) {
          // A pass was asked for after this one: its outcome is the one that counts.
          if (!entry.again) throw e
        }
        if (!entry.again) return
      }
    } finally {
      runningResyncs.delete(deps.bookId)
    }
  })()
  return entry.promise
}

/** Apply one event. Exported for tests. */
export async function applyBookEvent(event: BookEvent, deps: BookEventDeps): Promise<void> {
  // A server-side run's events go to the chat hook (store/runEvents); the
  // document events its writes raise arrive beside them and are applied here.
  if (event.type === 'run') {
    emitRunEvent(event as unknown as ServerRunEvent)
    return
  }
  if (event.clientId === CLIENT_ID) return
  // An attachment a run saved (web_save): reload the sidebar's list.
  if (event.type === 'attachments') {
    await useAppStore.getState().loadAttachments(deps.bookId)
    return
  }
  if (event.type === 'document' && event.kind === 'updated' && event.documentId) {
    const doc = docOf(event.documentId)
    if (!doc) return resyncBook(deps)
    if (doc.unsynced) return
    if (doc.revision !== undefined && event.revision !== undefined && doc.revision >= event.revision) return
    if (doc.contentLoaded === false) {
      // Not loaded here: its text loads fresh when opened. Keep the revision
      // current — and the title, which the sidebar shows now.
      // Problem: a run renamed 17 chapters; the tab had loaded none of them,
      //   so the sidebar kept every old title until the book was reloaded
      //   (opening a chapter loads its text, not its title) (2026-11-25).
      const title = typeof event.title === 'string' ? { title: event.title } : {}
      // The server's own revision and title: nothing to save back.
      withAutoSavePaused(() => useAppStore.setState(s => ({ documents: s.documents.map(d => d.id === doc.id ? { ...d, revision: event.revision, ...title } : d) })))
      return
    }
    return refetchChapter(doc.id, deps)
  }
  // Deleted, created, replaced, reordered: the list itself changed.
  return resyncBook(deps)
}

/**
 * Subscribe to the book's events; returns the unsubscribe. A no-op where
 * EventSource does not exist (tests, very old browsers): the focus-time
 * check still catches up.
 */
export function connectBookEvents(bookId: string): () => void {
  if (typeof EventSource === 'undefined') return () => {}
  const deps: BookEventDeps = { bookId }
  let source: EventSource
  let dropped = false
  let closed = false
  const open = () => {
    source = new EventSource(`/api/books/${bookId}/events`)
    source.onmessage = (message) => {
      try {
        void applyBookEvent(JSON.parse(message.data) as BookEvent, deps)
      } catch (e) {
        console.error('[bookEvents] bad event', e)
      }
    }
    source.onerror = () => { dropped = true }
    // EventSource reconnects on its own; what was published meanwhile is lost,
    // so catch up once it is back: the chapters here, the runs in the chat hook.
    source.onopen = () => {
      if (!dropped) return
      dropped = false
      void resyncBook(deps)
      emitRunCatchUp()
    }
  }
  open()
  /*
   * Problem: a phone suspends the stream while the page is in the
   *   background; a run that finished meanwhile never reached the tab, whose
   *   bubble kept "working" (2026-10-10).
   * Root cause: the suspended stream does not always raise an error, and an
   *   EventSource that gave up (CLOSED) never reconnects by itself.
   * Fix: back in the foreground, reopen a closed stream and ask the runs to
   *   catch up either way (one GET of the book's runs).
   */
  let timer: ReturnType<typeof setTimeout> | null = null
  const onVisible = () => {
    if (closed || typeof document === 'undefined' || document.visibilityState !== 'visible') return
    if (timer !== null) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = null
      if (closed) return
      if (source.readyState === EventSource.CLOSED) {
        open()
        void resyncBook(deps)
      }
      emitRunCatchUp()
    }, 300)
  }
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisible)
  if (typeof window !== 'undefined') window.addEventListener('focus', onVisible)
  return () => {
    closed = true
    if (timer !== null) clearTimeout(timer)
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisible)
    if (typeof window !== 'undefined') window.removeEventListener('focus', onVisible)
    source.close()
  }
}
