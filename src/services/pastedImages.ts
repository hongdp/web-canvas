/**
 * The app's half of an editor paste's image import (utils/pastedImages.ts;
 * components/pastedImageImport.ts `PastedImageImport`; the server half is
 * scripts/server_web.py `paste_images`): remote addresses in, data URLs out,
 * and how a landed import reaches a chapter whose editor is gone.
 */
import { useAppStore, isEditLocked } from '../store/useAppStore'
import { replaceImageSrcs, IMPORT_RETRY_MS } from '../utils/pastedImages'
import { chapterGone, chapterImports, chapterSettled, isChapterMounted, type ImportLanding } from '../components/pastedImageImport'
import { onChapterAdopted } from '../store/documentSync'

/**
 * Addresses per request: a long paste goes in batches of this many, one after another (the server
 * takes up to 12, MAX_PASTE_IMAGES, so a tab from before this size was chosen still works).
 */
export const PASTE_IMAGE_BATCH = 6
/**
 * Images a batch could not have yet — the server answered 429 (no place or slot in time), or marked
 * them `retry` (still queued at its deadline) — are sent again, backing off, for up to this long in
 * all: a user's later paste may queue behind their earlier one for a while.
 */
export const PASTE_BUSY_TOTAL_MS = 180000
const BUSY_BACKOFF_MS = 2000
const BUSY_BACKOFF_CAP_MS = 15000
/** A run that ended this recently may still have a write on its way to this tab. */
export const RUN_SETTLE_WINDOW_MS = 30000

let lastRunEndedAt = 0
useAppStore.subscribe((state, prev) => {
  if (prev.isStreaming && !state.isStreaming) lastRunEndedAt = Date.now()
  // A chapter synced with none of its imported web addresses left in it — its swaps are saved — no
  // longer needs its import map (the editor extension forgets it once nothing else does). An adopted
  // server copy that brought a web address back is synced too, but not settled: the adopt listener
  // below puts the swaps back first.
  if (state.documents !== prev.documents) {
    const before = new Map(prev.documents.map((d) => [d.id, d.unsynced]))
    for (const d of state.documents) {
      if (!before.get(d.id) || d.unsynced) continue
      const imports = chapterImports(d.id)
      if (!imports || replaceImageSrcs(d.content, imports) === d.content) chapterSettled(d.id)
    }
    const now = new Set(state.documents.map((d) => d.id))
    for (const d of prev.documents) if (!now.has(d.id)) chapterGone(d.id)
  }
})

// A server copy adopted for a chapter no editor shows (a 409 resolved, another tab's write): its
// image swaps go back in. A mounted editor re-applies them itself (its content is set from outside).
/** Chapters with a reapplyAfterAdopt under way: a run's write events adopt again and again. */
const reapplying = new Set<string>()

onChapterAdopted((id) => {
  if (!chapterImports(id)?.size || isChapterMounted(id) || reapplying.has(id)) return
  reapplying.add(id)
  void reapplyAfterAdopt(id).finally(() => reapplying.delete(id))
})

/** Puts a chapter's swaps back into its adopted copy, through the same gate as a landing: not while
 *  a run writes it, and only once its revision here has caught up; the chapter is read again then. */
export async function reapplyAfterAdopt(documentId: string): Promise<void> {
  for (;;) {
    if (isEditLocked(useAppStore.getState(), documentId)) {
      await pause(IMPORT_RETRY_MS)
      continue
    }
    await waitForRunWrites(documentId)
    if (!isEditLocked(useAppStore.getState(), documentId)) break
  }
  const imports = chapterImports(documentId)
  if (imports?.size && !isChapterMounted(documentId)) applyImportedImagesToStore(documentId, imports)
}

const pause = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms))

/**
 * Import requests in flight across every paste in this tab. Each one may wait on the server for a
 * place or a slot, and the browser has ~6 HTTP/1.1 connections per host: unbounded, a few quick
 * pastes would stall the chapter saves and run posts behind them.
 */
export const MAX_IMPORT_REQUESTS_IN_FLIGHT = 2
let importsInFlight = 0
const importWaiters: Array<() => void> = []

async function importSlot(): Promise<() => void> {
  if (importsInFlight >= MAX_IMPORT_REQUESTS_IN_FLIGHT) await new Promise<void>((resolve) => importWaiters.push(resolve))
  else importsInFlight += 1
  return () => {
    const next = importWaiters.shift()
    if (next) next()   // the slot passes straight to the next waiter
    else importsInFlight -= 1
  }
}

/**
 * How long to wait before sending again: doubling from 2 s with each attempt, never shorter than
 * the server's Retry-After (seconds), capped at 15 s.
 */
function busyDelay(res: Response | null, attempt: number): number {
  const header = Number.parseFloat(res?.headers.get('Retry-After') || '')
  const backoff = BUSY_BACKOFF_MS * 2 ** attempt
  return Math.min(Math.max(backoff, Number.isFinite(header) && header >= 0 ? header * 1000 : 0), BUSY_BACKOFF_CAP_MS)
}

export interface PastedImageResult {
  src: string
  dataUrl?: string
  error?: string
  /** The server never got to this image (still queued at its deadline): send it again. */
  retry?: boolean
}

const jsonHeaders = () => ({ 'Content-Type': 'application/json', 'X-CSRF-Token': useAppStore.getState().csrfToken || '' })

/** One POST of a batch: its final results, the srcs to send again, and the response (for Retry-After). */
async function postBatch(batch: string[], fetchFn: typeof fetch): Promise<{ final: PastedImageResult[]; again: string[]; error: string; res: Response | null }> {
  const done = await importSlot()
  try {
    const res = await fetchFn('/api/web/paste-images', { method: 'POST', headers: jsonHeaders(), body: JSON.stringify({ srcs: batch }) })
    const body = await res.json().catch(() => ({})) as { images?: PastedImageResult[]; detail?: unknown }
    const error = typeof body.detail === 'string' ? body.detail : `importing the pasted images failed (${res.status})`
    if (res.status === 429) return { final: [], again: batch, error, res }
    if (!res.ok || !Array.isArray(body.images)) return { final: batch.map((src) => ({ src, error })), again: [], error, res }
    const again = body.images.filter((r) => r.retry).map((r) => r.src)
    return { final: body.images.filter((r) => !r.retry), again, error: 'could not be imported', res }
  } catch (err) {
    const error = err instanceof Error ? err.message : String(err)
    return { final: batch.map((src) => ({ src, error })), again: [], error, res: null }
  } finally {
    done()
  }
}

/**
 * Each src's data URL, or its error; `onBatch` gets each batch's results as
 * they come back (images sent again come back in a later call). A batch that
 * fails as a whole reports its error on every src in it.
 */
export async function importPastedImages(
  srcs: string[],
  onBatch?: (results: PastedImageResult[]) => void,
  fetchFn: typeof fetch = fetch
): Promise<PastedImageResult[]> {
  const out: PastedImageResult[] = []
  const deliver = (results: PastedImageResult[]) => {
    if (!results.length) return
    out.push(...results)
    onBatch?.(results)
  }
  for (let i = 0; i < srcs.length; i += PASTE_IMAGE_BATCH) {
    let pending = srcs.slice(i, i + PASTE_IMAGE_BATCH)
    const giveUpAt = Date.now() + PASTE_BUSY_TOTAL_MS
    for (let attempt = 0; pending.length; attempt++) {
      const { final, again, error, res } = await postBatch(pending, fetchFn)
      deliver(final)
      if (!again.length) break
      const wait = busyDelay(res, attempt)
      if (Date.now() + wait > giveUpAt) {
        deliver(again.map((src) => ({ src, error })))
        break
      }
      await pause(wait)
      pending = again
    }
  }
  return out
}

/**
 * Resolves once this tab's copy of a chapter has reached the server's
 * revision (at once when it already has; without asking the server when no
 * run is active and none ended in the last RUN_SETTLE_WINDOW_MS) — a run's write event may still be
 * on the way, and a swap saved before it lands would be a 409. Gives up
 * after `maxMs` (a lost event): the save path's conflict handling covers
 * that.
 */
export async function waitForRunWrites(
  documentId: string,
  fetchFn: typeof fetch = fetch,
  pollMs = 250,
  maxMs = 20000
): Promise<void> {
  // No run active and none ended recently: no write can be on its way. While a run is active the
  // check runs for every chapter — a tool may write one that was never locked — and it asks for
  // the revision alone (the chapter's own GET carries its whole text, data URLs included).
  const state = useAppStore.getState()
  if (!state.isStreaming && Date.now() - lastRunEndedAt > RUN_SETTLE_WINDOW_MS) return
  // Batches landing together share one wait per chapter.
  const pending = revisionWaits.get(documentId)
  if (pending) return pending
  const wait = waitForServerRevision(documentId, fetchFn, pollMs, maxMs).finally(() => revisionWaits.delete(documentId))
  revisionWaits.set(documentId, wait)
  return wait
}

const revisionWaits = new Map<string, Promise<void>>()

/** Forget when a run last ended and any revision waits (tests). */
export function resetPastedImageServiceState(): void {
  lastRunEndedAt = 0
  revisionWaits.clear()
  reapplying.clear()
}

async function waitForServerRevision(documentId: string, fetchFn: typeof fetch, pollMs: number, maxMs: number): Promise<void> {
  const bookId = useAppStore.getState().activeBookId
  let target: number | undefined
  try {
    const res = await fetchFn(`/api/books/${encodeURIComponent(bookId)}/documents/${encodeURIComponent(documentId)}/revision`)
    if (res.ok) target = ((await res.json()) as { revision?: number }).revision
  } catch {
    return
  }
  if (typeof target !== 'number') return
  const deadline = Date.now() + maxMs
  while (Date.now() < deadline) {
    const doc = useAppStore.getState().documents.find((d) => d.id === documentId)
    if (!doc || (doc.revision ?? 0) >= target) return
    await new Promise<void>((resolve) => window.setTimeout(resolve, pollMs))
  }
}

/**
 * A landed import for a chapter with no mounted editor: its stored HTML gets
 * the data URLs (a string edit of exactly those src attributes), saved by
 * updateDocument. A chapter that is not in the store (another book is open)
 * is left alone.
 */
export function applyImportedImagesToStore(documentId: string, bySrc: ReadonlyMap<string, string>): boolean {
  const state = useAppStore.getState()
  const doc = state.documents.find((d) => d.id === documentId)
  if (!doc) return false
  const html = replaceImageSrcs(doc.content, bySrc)
  if (html === doc.content) return false
  state.updateDocument(documentId, { content: html })
  return true
}

/** The store and server behind `PastedImageImport`'s landing. */
export const pastedImageLanding: ImportLanding = {
  isLocked: (documentId) => isEditLocked(useAppStore.getState(), documentId),
  waitForRunWrites: (documentId) => waitForRunWrites(documentId),
  applyToStore: applyImportedImagesToStore
}
