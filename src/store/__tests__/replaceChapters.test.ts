/**
 * Changes to the whole chapter list that must reach the server as such:
 * "Replace all chapters" (importAllDocuments → one POST with replaceAll,
 * documentSync.startChapterReplace) and deleting the only chapter (the
 * fallback chapter that takes its place).
 *
 * The local list changes first; what is checked here is what the server is
 * sent, that a failed request is retried by the next save without losing
 * the local list, and that neither the tab's own echo nor a resync brings
 * the old chapters back or duplicates the new ones.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { clearPendingSave, setIsInitialized } from '../syncRuntime'
import { CLIENT_ID, abandonChapterReplace, chapterReplacePending, needsTextSync, recordServerCopy, serverCopies } from '../documentSync'
import { applyBookEvent } from '../bookEvents'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const T1 = '2026-11-02T08:00:00Z'
const T2 = '2026-11-02T08:00:01Z'
const NOW = new Date(T1)

const BOOK = '/api/books/book-1'
const isBookPut = (c: ApiCall) => c.method === 'PUT' && c.url === BOOK
const isDocPut = (c: ApiCall) => c.method === 'PUT' && c.url.startsWith(`${BOOK}/documents/`) && !c.url.endsWith('/reorder')
const isReplace = (c: ApiCall) => c.method === 'POST' && c.url === `${BOOK}/documents` && c.body?.replaceAll === true
const isCreate = (c: ApiCall) => c.method === 'POST' && c.url === `${BOOK}/documents` && !c.body?.replaceAll

/** A server that accepts everything, giving each chapter save the next revision. */
const acceptingServer = (call: ApiCall): Response | undefined => {
  if (isBookPut(call)) return json({ success: true, updatedAt: T1 })
  if (isDocPut(call)) {
    const base = typeof call.body?.baseRevision === 'number' ? call.body.baseRevision : 0
    return json({ success: true, revision: base + 1, updatedAt: T2 })
  }
  if (call.method === 'POST' && call.url === `${BOOK}/documents`) {
    const docs = (call.body?.documents ?? []) as Array<{ id: string }>
    return json({ success: true, ids: docs.map(d => d.id), updatedAt: T2, revision: 1 })
  }
  return undefined
}

const IMPORTED = [{ title: 'Chapter 1', content: '<p>one</p>' }, { title: 'Chapter 2', content: '<p>two</p>' }]
const NEW_IDS = [`doc-${NOW.getTime()}-0`, `doc-${NOW.getTime()}-1`]
const ids = () => useAppStore.getState().documents.map(d => d.id)
const OLD_VERSION = { id: 'ver-1', documentId: 'a', bookId: 'book-1', timestamp: T1, title: 'snapshot', content: '<p>a</p>' }

/** Run timers and detached requests until nothing more is pending. */
const quiesce = async () => {
  for (let i = 0; i < 4; i++) {
    await vi.advanceTimersByTimeAsync(15_000)
    await settle()
  }
}

/** A signed-in store holding book-1, whose chapters the server already has; auto-save running. */
function openBook(documents = [chapter('a', { revision: 1 }), chapter('b', { revision: 1 })]) {
  setIsInitialized(false)
  serverCopies.clear()
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-1',
    bookTitle: 'Book A',
    documents,
    activeDocumentId: documents[0].id,
    versions: [OLD_VERSION],
    messages: [],
    serverSaveStatus: 'saved',
    lastSeenServerUpdatedAt: null,
    syncNotice: null,
    isStreaming: false
  })
  for (const d of documents) recordServerCopy(d.id, d)
  setIsInitialized(true)
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.setSystemTime(NOW)
  vi.spyOn(console, 'error').mockImplementation(() => {})
  window.localStorage.clear()
  memoryIndexedDb()
  abandonChapterReplace()
  openBook()
})

afterEach(() => {
  clearPendingSave()
  setIsInitialized(false)
  abandonChapterReplace()
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('Replace all chapters', () => {
  it('sends the whole new list in one request, and nothing per chapter after it', async () => {
    const calls = stubApi(acceptingServer)

    useAppStore.getState().importAllDocuments(IMPORTED)

    // Local first: the list is replaced at once, as edits the server has not seen.
    expect(ids()).toEqual(NEW_IDS)
    expect(useAppStore.getState().documents.every(d => d.unsynced)).toBe(true)

    await settle()
    expect(requestLines(calls)).toEqual([`POST ${BOOK}/documents`])
    expect(calls[0].headers).toMatchObject({ 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID })
    expect(calls[0].body).toEqual({
      replaceAll: true,
      documents: [
        { id: NEW_IDS[0], title: 'Chapter 1', content: '<p>one</p>', createdAt: NOW.toISOString(), updatedAt: NOW.toISOString() },
        { id: NEW_IDS[1], title: 'Chapter 2', content: '<p>two</p>', createdAt: NOW.toISOString(), updatedAt: NOW.toISOString() }
      ]
    })

    // The server holds them now, at the revision it gave them.
    for (const d of useAppStore.getState().documents) {
      expect(d).toMatchObject({ revision: 1, unsynced: false })
      expect(needsTextSync(d)).toBe(false)
    }
    // The replaced chapters' server copies are gone.
    expect(serverCopies.has('a')).toBe(false)
    expect(serverCopies.has('b')).toBe(false)
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(T2)

    await quiesce()
    // The import's own save: the book (its new order and open chapter), no chapter text again.
    expect(calls.filter(isReplace)).toHaveLength(1)
    expect(calls.filter(isDocPut)).toHaveLength(0)
    expect(calls.filter(isCreate)).toHaveLength(0)
    const bookPuts = calls.filter(isBookPut)
    expect(bookPuts).toHaveLength(1)
    expect(bookPuts[0].body).toMatchObject({ documentOrder: NEW_IDS, activeDocumentId: NEW_IDS[0] })
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('keeps the version history of the replaced chapters', async () => {
    stubApi(acceptingServer)
    useAppStore.getState().importAllDocuments(IMPORTED)
    await quiesce()
    expect(useAppStore.getState().versions).toEqual([OLD_VERSION])
  })

  it('sends a chapter edited while the request was out, based on the revision it got', async () => {
    let release: () => void = () => {}
    const calls = stubApi(call => isReplace(call)
      ? new Promise<Response>(resolve => { release = () => resolve(acceptingServer(call)!) })
      : acceptingServer(call))

    useAppStore.getState().importAllDocuments(IMPORTED)
    await settle()
    expect(requestLines(calls)).toEqual([`POST ${BOOK}/documents`])
    useAppStore.getState().updateDocument(NEW_IDS[1], { content: '<p>two, edited</p>' })
    // The save the edit scheduled waits for the replacement: no chapter PUT ahead of it.
    await vi.advanceTimersByTimeAsync(3_000)
    await settle()
    expect(requestLines(calls)).toEqual([`POST ${BOOK}/documents`])

    release()
    await quiesce()
    const docPuts = calls.filter(isDocPut)
    expect(docPuts.map(c => c.url)).toEqual([`${BOOK}/documents/${NEW_IDS[1]}`])
    expect(docPuts[0].body).toMatchObject({ content: '<p>two, edited</p>', baseRevision: 1 })
    expect(calls.filter(isCreate)).toHaveLength(0)
    expect(useAppStore.getState().documents[1]).toMatchObject({ revision: 2, unsynced: false })
  })

  describe('and the events that follow it', () => {
    it('ignores its own echo: no read, no duplicate chapter', async () => {
      stubApi(acceptingServer)
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      const fetchFn = vi.fn(async () => json({ documents: [] })) as unknown as typeof fetch

      await applyBookEvent({ id: 1, type: 'documents', kind: 'replaced', documentIds: NEW_IDS, clientId: CLIENT_ID }, { bookId: 'book-1', fetchFn })

      expect(fetchFn).not.toHaveBeenCalled()
      expect(ids()).toEqual(NEW_IDS)
    })

    it('a resync after it lands lists each new chapter once', async () => {
      stubApi(acceptingServer)
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      const fetchFn = vi.fn(async () => json({
        documents: NEW_IDS.map(id => ({ id, title: 'x', createdAt: T1, updatedAt: T1, revision: 1 }))
      })) as unknown as typeof fetch

      await applyBookEvent({ id: 2, type: 'documents', kind: 'reordered', clientId: 'other-tab' }, { bookId: 'book-1', fetchFn })

      expect(ids()).toEqual(NEW_IDS)
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>one</p>', contentLoaded: true })
    })

    it('a resync whose read began before it does not bring the old list back', async () => {
      stubApi(acceptingServer)
      let answer: () => void = () => {}
      const fetchFn = vi.fn(() => new Promise<Response>(resolve => {
        answer = () => resolve(json({ documents: [{ id: 'a', title: 'Ch a', createdAt: T1, updatedAt: T1, revision: 1 }, { id: 'b', title: 'Ch b', createdAt: T1, updatedAt: T1, revision: 1 }] }))
      })) as unknown as typeof fetch

      const resync = applyBookEvent({ id: 3, type: 'documents', kind: 'created', clientId: 'other-tab' }, { bookId: 'book-1', fetchFn })
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      answer()
      await resync

      expect(ids()).toEqual(NEW_IDS)
    })
  })

  describe('when the request fails', () => {
    it('keeps the new list, is marked failed, and sends no chapter on its own', async () => {
      const calls = stubApi(call => isReplace(call) ? json({ error: 'unavailable' }, 503) : acceptingServer(call))

      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(ids()).toEqual(NEW_IDS)
      expect(useAppStore.getState().documents.every(d => d.unsynced)).toBe(true)

      await quiesce()
      // The save the import scheduled tried the replacement again, and stopped there:
      // a chapter PUT would 404 and append to the list being replaced.
      expect(calls.filter(isReplace)).toHaveLength(2)
      expect(calls.filter(c => isDocPut(c) || isCreate(c) || isBookPut(c))).toHaveLength(0)
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(ids()).toEqual(NEW_IDS)
    })

    it('a resync meanwhile does not bring the old chapters back', async () => {
      stubApi(call => isReplace(call) ? json({ error: 'unavailable' }, 503) : acceptingServer(call))
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      const fetchFn = vi.fn(async () => json({ documents: [{ id: 'a', title: 'Ch a', createdAt: T1, updatedAt: T1, revision: 1 }] })) as unknown as typeof fetch

      await applyBookEvent({ id: 4, type: 'documents', kind: 'created', clientId: 'other-tab' }, { bookId: 'book-1', fetchFn })

      expect(ids()).toEqual(NEW_IDS)
    })

    it('the next save sends the replacement again, with the list as it is then, and finishes the job', async () => {
      let refuse = true
      const calls = stubApi(call => isReplace(call) && refuse ? json({ error: 'unavailable' }, 503) : acceptingServer(call))

      useAppStore.getState().importAllDocuments(IMPORTED)
      await quiesce()
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')

      // Back online; the user edits a chapter, which schedules a save.
      refuse = false
      useAppStore.getState().updateDocument(NEW_IDS[0], { content: '<p>one, edited</p>' })
      await quiesce()

      const replaces = calls.filter(isReplace)
      expect(replaces).toHaveLength(3)
      expect(replaces[2].body?.documents).toMatchObject([
        { id: NEW_IDS[0], content: '<p>one, edited</p>' },
        { id: NEW_IDS[1], content: '<p>two</p>' }
      ])
      // Nothing per chapter: the replacement carried the edit.
      expect(calls.filter(c => isDocPut(c) || isCreate(c))).toHaveLength(0)
      expect(calls.filter(isBookPut).at(-1)?.body).toMatchObject({ documentOrder: NEW_IDS })
      const s = useAppStore.getState()
      expect(s.serverSaveStatus).toBe('saved')
      expect(s.documents).toHaveLength(2)
      for (const d of s.documents) expect(d).toMatchObject({ revision: 1, unsynced: false })
    })

    it('is forgotten at sign-out: the next account’s save does not send it', async () => {
      stubApi(call => isReplace(call) ? json({ error: 'unavailable' }, 503) : acceptingServer(call) ?? json({ success: true }))
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      expect(chapterReplacePending('book-1')).toBe(true)

      await useAppStore.getState().logout()

      expect(chapterReplacePending('book-1')).toBe(false)
    })

    it('is forgotten once the book is loaded again: the new chapters are saved beside the server’s', async () => {
      let refuse = true
      const calls = stubApi(call => {
        if (isReplace(call) && refuse) return json({ error: 'unavailable' }, 503)
        if (call.method === 'GET' && call.url === BOOK) {
          return json({ bookTitle: 'Book A', documents: [{ id: 'a', title: 'Ch a', createdAt: T1, updatedAt: T1, revision: 1 }], versions: [], messages: [] })
        }
        if (isDocPut(call) && NEW_IDS.some(id => call.url.endsWith(id))) return json({ error: 'not found' }, 404)
        if (call.method === 'GET') return json({ content: '<p>a</p>', revision: 1 })
        return acceptingServer(call)
      })

      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      await useAppStore.getState().switchBook('book-1')
      expect(ids()).toEqual(['a', ...NEW_IDS])

      refuse = false
      const before = calls.length
      await useAppStore.getState().syncToServer()
      await quiesce()
      const after = calls.slice(before)
      // Never a replacement sent over a list this tab has not got whole.
      expect(after.filter(isReplace)).toHaveLength(0)
      expect(after.filter(isCreate).map(c => (c.body?.documents as Array<{ id: string }>)[0].id).sort()).toEqual([...NEW_IDS].sort())
    })
  })

  describe('when the book changes while it is out', () => {
    /** Any request about book-1 itself or its chapters (a new book's id also starts with "book-1"). */
    const aboutBook1 = (c: ApiCall) => c.url === BOOK || c.url.startsWith(`${BOOK}/`)
    const sentIds = (c: ApiCall) => ((c.body?.documents ?? []) as Array<{ id: string }>).map(d => d.id)

    /** Hold every replaceAll request until the test releases it, oldest first. */
    function holdReplacements(answer: (call: ApiCall) => Response = call => acceptingServer(call)!) {
      const held: Array<() => void> = []
      const calls = stubApi(call => {
        if (call.method === 'POST' && call.body?.replaceAll === true) {
          return new Promise<Response>(resolve => { held.push(() => resolve(answer(call))) })
        }
        if (call.method === 'GET' && call.url === '/api/books') return json([])
        return acceptingServer(call)
      })
      return { calls, releaseNext: () => held.shift()?.() }
    }

    it('a replacement queued behind another is never sent once a new book is created', async () => {
      const { calls, releaseNext } = holdReplacements()
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      // A second import while the first request is out queues behind it.
      vi.setSystemTime(new Date(NOW.getTime() + 1000))
      useAppStore.getState().importAllDocuments([{ title: 'Chapter 3', content: '<p>three</p>' }])
      await settle()

      await useAppStore.getState().createNewBook('Book B')
      releaseNext()
      await quiesce()
      releaseNext()
      await quiesce()

      const replaces = calls.filter(c => c.method === 'POST' && c.body?.replaceAll === true)
      expect(replaces.map(c => c.url)).toEqual([`${BOOK}/documents`])
      expect(sentIds(replaces[0])).toEqual(NEW_IDS)
      expect(calls.filter(aboutBook1).some(c => sentIds(c).includes('doc-1') || c.url.endsWith('/doc-1'))).toBe(false)
      // The new book's own chapter is as it was made: never marked saved by book-1's answer.
      const [doc] = useAppStore.getState().documents
      expect(doc.id).toBe('doc-1')
      expect(doc.revision).toBeUndefined()
      expect(doc.unsynced).toBeUndefined()
      expect(serverCopies.has('doc-1')).toBe(false)
    })

    it('its answer, arriving after a new book is created, is not applied to that book', async () => {
      const { releaseNext } = holdReplacements()
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      await useAppStore.getState().createNewBook('Book B')
      await settle()
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')

      releaseNext()
      await quiesce()
      // book-1's stamp is not the new book's.
      expect(useAppStore.getState().lastSeenServerUpdatedAt).toBeNull()
      expect(serverCopies.has(NEW_IDS[0])).toBe(false)
    })

    it('its failure, arriving after a new book is created, does not mark that book failed', async () => {
      const { releaseNext } = holdReplacements(() => json({ error: 'unavailable' }, 503))
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      await useAppStore.getState().createNewBook('Book B')
      await settle()

      releaseNext()
      await quiesce()
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('a save waiting on it sends the old book nothing of a book created meanwhile', async () => {
      const { calls, releaseNext } = holdReplacements()
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      const save = useAppStore.getState().syncToServer()
      await settle()

      await useAppStore.getState().createNewBook('Book B')
      releaseNext()
      await save
      await quiesce()

      // book-1 got its replacement and nothing else: not the new book's
      // title, chat or chapter order, nor its chapter.
      expect(calls.filter(aboutBook1).map(c => `${c.method} ${c.url}`)).toEqual([`POST ${BOOK}/documents`])
      expect(calls.some(c => aboutBook1(c) && c.body?.bookTitle === 'Book B')).toBe(false)
      expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['doc-1'])
      expect(useAppStore.getState().documents[0].revision).toBeUndefined()
    })
  })

  describe('while a save is already out', () => {
    /** A server holding a chapter list that replaceAll, create and PUT act on as the API does. */
    function chapterServer(hold: (call: ApiCall) => boolean) {
      const server = { ids: ['a', 'b'] }
      const held: Array<() => void> = []
      const answer = (call: ApiCall): Response => {
        if (isReplace(call)) server.ids = ((call.body?.documents ?? []) as Array<{ id: string }>).map(d => d.id)
        else if (isCreate(call)) server.ids.push(...((call.body?.documents ?? []) as Array<{ id: string }>).map(d => d.id))
        else if (isDocPut(call) && !server.ids.includes(call.url.split('/').pop()!)) return json({ error: 'not found' }, 404)
        return acceptingServer(call) ?? json({ success: true })
      }
      const calls = stubApi(call => {
        if (hold(call)) return new Promise<Response>(resolve => { held.push(() => resolve(answer(call))) })
        return answer(call)
      })
      return { server, calls, releaseNext: () => held.shift()?.() }
    }

    it('one whose book PUT is out when the chapters are replaced does not bring the old ones back', async () => {
      let first = true
      const { server, calls, releaseNext } = chapterServer(call => {
        if (!isBookPut(call) || !first) return false
        first = false
        return true
      })

      const save = useAppStore.getState().syncToServer()
      await settle()
      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`])
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      releaseNext()
      await save
      await quiesce()

      expect(server.ids).toEqual(NEW_IDS)
      expect(calls.filter(c => isDocPut(c) || isCreate(c))).toHaveLength(0)
      expect(ids()).toEqual(NEW_IDS)
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
      expect(calls.filter(isBookPut).at(-1)?.body).toMatchObject({ documentOrder: NEW_IDS })

      // A later edit still saves.
      useAppStore.getState().updateDocument(NEW_IDS[0], { content: '<p>one, edited</p>' })
      await quiesce()
      const docPuts = calls.filter(isDocPut)
      expect(docPuts.map(c => c.url)).toEqual([`${BOOK}/documents/${NEW_IDS[0]}`])
      expect(docPuts[0].body).toMatchObject({ content: '<p>one, edited</p>', baseRevision: 1 })
      expect(server.ids).toEqual(NEW_IDS)
      expect(useAppStore.getState().documents[0]).toMatchObject({ revision: 2, unsynced: false })
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('one creating chapters the server lacks creates no more of them once the chapters are replaced', async () => {
      // `c` and `d` exist only here: each is PUT, gets 404 and is created in turn.
      openBook([chapter('a', { revision: 1 }), chapter('c', { unsynced: true }), chapter('d', { unsynced: true })])
      const { calls, releaseNext } = chapterServer(isCreate)

      const save = useAppStore.getState().syncToServer()
      await settle()
      expect(calls.filter(isCreate).map(c => (c.body?.documents as Array<{ id: string }>)[0].id)).toEqual(['c'])
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      releaseNext()
      await save
      await quiesce()

      // The create that was out when the chapters were replaced is the last one.
      expect(calls.filter(isCreate).map(c => (c.body?.documents as Array<{ id: string }>)[0].id)).toEqual(['c'])
      expect(ids()).toEqual(NEW_IDS)
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('one for a book left meanwhile still sends its chapters when the new book has its chapters replaced', async () => {
      useAppStore.getState().updateDocument('a', { content: '<p>a, edited</p>' })
      clearPendingSave()
      let first = true
      const held: Array<() => void> = []
      const calls = stubApi(call => {
        if (isBookPut(call) && first) {
          first = false
          return new Promise<Response>(resolve => { held.push(() => resolve(acceptingServer(call)!)) })
        }
        if (call.method === 'GET' && call.url === '/api/books') return json([])
        return acceptingServer(call) ?? json({ success: true, revision: 1, updatedAt: T2 })
      })

      const save = useAppStore.getState().syncToServer()
      await settle()
      await useAppStore.getState().createNewBook('Book B')
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      held.shift()?.()
      await save
      await quiesce()

      // The replacement was the new book's: book-1's edit is not dropped.
      const editOfA = calls.filter(c => c.method === 'PUT' && c.url === `${BOOK}/documents/a`)
      expect(editOfA.map(c => c.body?.content)).toEqual(['<p>a, edited</p>'])
      expect(calls.some(isReplace)).toBe(false)
    })

    it('one waiting on a replacement also waits for another queued behind it', async () => {
      const { server, calls, releaseNext } = chapterServer(isReplace)
      useAppStore.getState().importAllDocuments(IMPORTED)
      await settle()
      const save = useAppStore.getState().syncToServer()
      vi.setSystemTime(new Date(NOW.getTime() + 1000))
      useAppStore.getState().importAllDocuments([{ title: 'Chapter 3', content: '<p>three</p>' }])
      const third = `doc-${NOW.getTime() + 1000}-0`
      await settle()

      releaseNext()
      await settle()
      // The second replacement is out; the save sends nothing of its own yet.
      expect(calls.filter(c => isDocPut(c) || isCreate(c) || isBookPut(c))).toHaveLength(0)
      releaseNext()
      await save
      await quiesce()

      expect(server.ids).toEqual([third])
      expect(calls.filter(c => isDocPut(c) || isCreate(c))).toHaveLength(0)
      expect(ids()).toEqual([third])
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })
  })

  it('stays local, and flags nothing, when nobody is signed in', async () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(acceptingServer)

    useAppStore.getState().importAllDocuments(IMPORTED)
    await quiesce()

    expect(ids()).toEqual(NEW_IDS)
    expect(useAppStore.getState().documents.every(d => d.unsynced === undefined)).toBe(true)
    expect(calls).toHaveLength(0)
  })
})

describe('Deleting the only chapter', () => {
  beforeEach(() => {
    openBook([chapter('only', { revision: 1 })])
  })

  it('names this tab on the DELETE, and puts a fallback chapter in its place that the server is sent', async () => {
    const calls = stubApi(call => {
      if (isDocPut(call)) return json({ error: 'not found' }, 404)
      return acceptingServer(call)
    })

    useAppStore.getState().deleteDocument('only')

    expect(calls[0]).toMatchObject({ method: 'DELETE', url: `${BOOK}/documents/only`, headers: { 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID } })
    const fallbackId = `doc-${NOW.getTime()}`
    expect(ids()).toEqual([fallbackId])
    expect(useAppStore.getState().documents[0]).toMatchObject({ unsynced: true, contentLoaded: true })

    // The server's event for this DELETE is this tab's own.
    const fetchFn = vi.fn(async () => json({ documents: [] })) as unknown as typeof fetch
    await applyBookEvent({ id: 1, type: 'document', kind: 'deleted', documentId: 'only', clientId: CLIENT_ID }, { bookId: 'book-1', fetchFn })
    expect(fetchFn).not.toHaveBeenCalled()
    expect(ids()).toEqual([fallbackId])

    // The save the deletion scheduled creates it on the server.
    await quiesce()
    const created = calls.filter(isCreate)
    expect(created).toHaveLength(1)
    expect(created[0].body?.documents).toMatchObject([{ id: fallbackId, title: 'Chapter 1: Welcome' }])
    expect(useAppStore.getState().documents).toHaveLength(1)
    expect(useAppStore.getState().documents[0]).toMatchObject({ id: fallbackId, revision: 1, unsynced: false })
  })

  it('keeps the fallback through a resync that lists no chapter', async () => {
    stubApi(acceptingServer)
    useAppStore.getState().deleteDocument('only')
    const fetchFn = vi.fn(async () => json({ documents: [] })) as unknown as typeof fetch

    await applyBookEvent({ id: 1, type: 'document', kind: 'deleted', documentId: 'only', clientId: 'other-tab' }, { bookId: 'book-1', fetchFn })

    expect(fetchFn).toHaveBeenCalledTimes(1)
    expect(ids()).toEqual([`doc-${NOW.getTime()}`])
  })
})
