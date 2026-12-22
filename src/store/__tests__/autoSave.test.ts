/**
 * Saving the open book: syncToServer's requests (slices/booksSlice) and the
 * debounced auto-save that calls it (the subscription in useAppStore).
 *
 * What a save must send and the state it must end in; and that a save's own
 * bookkeeping, or text that came from the server, is not taken for an edit
 * (one edit is one save of the book and one of the chapter).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { clearPendingSave, setIsInitialized } from '../syncRuntime'
import { CLIENT_ID, recordServerCopy, serverCopies } from '../documentSync'
import { applyBookEvent } from '../bookEvents'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const T1 = '2026-11-02T08:00:00Z'
const T2 = '2026-11-02T08:00:01Z'

const BOOK = '/api/books/book-1'
const isBookPut = (c: ApiCall) => c.method === 'PUT' && c.url === BOOK
const isDocPut = (c: ApiCall) => c.method === 'PUT' && c.url.startsWith(`${BOOK}/documents/`) && !c.url.endsWith('/reorder')

/** A server that accepts everything, giving each chapter save the next revision. */
const acceptingServer = (call: ApiCall): Response | undefined => {
  if (isBookPut(call)) return json({ success: true, updatedAt: T1 })
  if (isDocPut(call)) {
    const base = typeof call.body?.baseRevision === 'number' ? call.body.baseRevision : 0
    return json({ success: true, revision: base + 1, updatedAt: T2 })
  }
  return undefined
}

/** Seed a signed-in store holding one book whose chapters the server already has. */
function openBook(documents = [chapter('a', { revision: 1 }), chapter('b', { revision: 1 })]) {
  // Seeded with auto-save off, so the seeding itself is not taken for an edit.
  setIsInitialized(false)
  serverCopies.clear()
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-1',
    bookTitle: 'Book A',
    documents,
    activeDocumentId: documents[0].id,
    versions: [],
    messages: [{ id: 'm1', role: 'user', content: 'hello', timestamp: T1 }],
    serverSaveStatus: 'saved',
    lastSeenServerUpdatedAt: null,
    syncNotice: null,
    isStreaming: false
  })
  for (const d of documents) if (!d.unsynced && d.contentLoaded !== false) recordServerCopy(d.id, d)
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.setSystemTime(new Date(T1))
  vi.spyOn(console, 'error').mockImplementation(() => {})
  window.localStorage.clear()
  memoryIndexedDb()
  openBook()
})

afterEach(() => {
  clearPendingSave()
  setIsInitialized(false)
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('syncToServer', () => {
  it('sends nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null, serverSaveStatus: 'local-only' })
    const calls = stubApi(acceptingServer)
    await useAppStore.getState().syncToServer()
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().serverSaveStatus).toBe('local-only')
  })

  it('puts the book’s settings, chat and chapter order', async () => {
    useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1 })] })
    const calls = stubApi(acceptingServer)
    const s = useAppStore.getState()

    await s.syncToServer()

    const put = calls[0]
    expect(put).toMatchObject({ method: 'PUT', url: BOOK, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok' } })
    expect(Object.keys(put.body ?? {})).toEqual([
      'bookTitle', 'activeDocumentId', 'activeProvider', 'providerConfigs', 'customSystemPrompts',
      'activeSystemPromptId', 'theme', 'messages', 'debugMode', 'documentOrder'
    ])
    expect(put.body).toMatchObject({
      bookTitle: 'Book A',
      activeDocumentId: 'a',
      activeProvider: s.activeProvider,
      activeSystemPromptId: s.activeSystemPromptId,
      theme: s.theme,
      debugMode: s.debugMode,
      messages: [{ id: 'm1', role: 'user', content: 'hello' }],
      // Every chapter's place, loaded here or not.
      documentOrder: ['a', 'b']
    })
    expect(put.body?.providerConfigs).toEqual(JSON.parse(JSON.stringify(s.providerConfigs)))
    expect(put.body?.customSystemPrompts).toEqual(s.customSystemPrompts)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(T1)
  })

  it('sends no chapter the server already holds, and never one whose text is not loaded', async () => {
    useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('c', { content: '', contentLoaded: false, revision: 1 })] })
    const calls = stubApi(acceptingServer)
    await useAppStore.getState().syncToServer()
    expect(requestLines(calls)).toEqual([`PUT ${BOOK}`])
  })

  it('sends an edited chapter after the book, and ends with it synced', async () => {
    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    const calls = stubApi(acceptingServer)

    await useAppStore.getState().syncToServer()

    expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, `PUT ${BOOK}/documents/a`])
    expect(calls[1].headers).toMatchObject({ 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID })
    expect(calls[1].body).toMatchObject({ title: 'Ch a', content: '<p>edited</p>', baseRevision: 1 })
    const s = useAppStore.getState()
    expect(s.documents[0]).toMatchObject({ content: '<p>edited</p>', revision: 2, unsynced: false })
    expect(s.serverSaveStatus).toBe('saved')
    // The newest of the stamps the save's responses carried.
    expect(s.lastSeenServerUpdatedAt).toBe(T2)
  })

  it('saves to the book named "default" when no book id is set', async () => {
    useAppStore.setState({ activeBookId: '' })
    const calls = stubApi(() => json({ success: true }))
    await useAppStore.getState().syncToServer()
    expect(calls[0]).toMatchObject({ method: 'PUT', url: '/api/books/default' })
  })

  describe('a book the server does not have yet (404)', () => {
    it('is created whole, with only the chapters loaded here', async () => {
      useAppStore.setState({
        documents: [chapter('a', { content: '<p>edited</p>', unsynced: true }), chapter('c', { content: '', contentLoaded: false })]
      })
      const calls = stubApi(call => isBookPut(call) ? json({ error: 'not found' }, 404) : undefined)
      const s = useAppStore.getState()

      await s.syncToServer()

      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, 'POST /api/books'])
      const post = calls[1]
      expect(post.headers).toMatchObject({ 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok' })
      expect(Object.keys(post.body ?? {})).toEqual([
        'id', 'title', 'documents', 'activeDocumentId', 'activeProvider', 'providerConfigs',
        'customSystemPrompts', 'activeSystemPromptId', 'theme', 'messages', 'debugMode'
      ])
      expect(post.body).toMatchObject({ id: 'book-1', title: 'Book A', activeDocumentId: 'a', theme: s.theme, messages: [{ id: 'm1' }] })
      const sent = post.body?.documents as Array<Record<string, unknown>>
      expect(sent).toHaveLength(1)
      expect(Object.keys(sent[0])).toEqual(['id', 'title', 'content', 'createdAt', 'updatedAt'])
      expect(sent[0]).toMatchObject({ id: 'a', content: '<p>edited</p>' })
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('is marked failed when the creation is refused', async () => {
      const calls = stubApi(call => isBookPut(call) ? json({}, 404) : json({ error: 'no' }, 500))
      await useAppStore.getState().syncToServer()
      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, 'POST /api/books'])
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
    })
  })

  it('a chapter the server does not have yet (404) is created, and counts as saved at the revision it got', async () => {
    useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('new', { unsynced: true })] })
    const calls = stubApi(call => {
      if (isDocPut(call)) return json({ error: 'not found' }, 404)
      if (call.method === 'POST' && call.url === `${BOOK}/documents`) return json({ success: true, revision: 1, updatedAt: T2 })
      return acceptingServer(call)
    })

    await useAppStore.getState().syncToServer()

    expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, `PUT ${BOOK}/documents/new`, `POST ${BOOK}/documents`])
    const post = calls[2]
    expect(post.headers).toMatchObject({ 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID })
    const sent = post.body?.documents as Array<Record<string, unknown>>
    expect(sent).toHaveLength(1)
    expect(Object.keys(sent[0])).toEqual(['id', 'title', 'content', 'createdAt', 'updatedAt'])
    expect(sent[0]).toMatchObject({ id: 'new', title: 'Ch new', content: '<p>new</p>' })
    const s = useAppStore.getState()
    expect(s.documents[1]).toMatchObject({ id: 'new', revision: 1, unsynced: false })
    expect(s.serverSaveStatus).toBe('saved')
    expect(s.lastSeenServerUpdatedAt).toBe(T2)
  })

  describe('when the session is gone (401)', () => {
    it('signs the tab out, says so, and sends nothing else', async () => {
      const alert = vi.fn()
      const reload = vi.fn()
      vi.stubGlobal('alert', alert)
      vi.stubGlobal('location', { reload })
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      const calls = stubApi(call => isBookPut(call) ? json({ error: 'unauthorized' }, 401) : undefined)

      await useAppStore.getState().syncToServer()

      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`])
      expect(alert).toHaveBeenCalledTimes(1)
      expect(reload).toHaveBeenCalledTimes(1)
      expect(useAppStore.getState().user).toBeNull()
      expect(useAppStore.getState().serverSaveStatus).toBe('local-only')
      // The edit is still here, still marked as not saved.
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>edited</p>', unsynced: true })
    })
  })

  describe('when a request fails', () => {
    it('a refused book save is marked failed; the edited chapter is still sent and counts as saved', async () => {
      // Current behavior: the chapter saves do not wait on the book save's outcome.
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      const calls = stubApi(call => isBookPut(call) ? json({ error: 'no' }, 500) : acceptingServer(call))

      await useAppStore.getState().syncToServer()

      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, `PUT ${BOOK}/documents/a`])
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(useAppStore.getState().documents[0]).toMatchObject({ revision: 2, unsynced: false })
    })

    it('an unreachable server is marked failed and the edit stays unsynced', async () => {
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))

      await useAppStore.getState().syncToServer()

      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>edited</p>', unsynced: true, revision: 1 })
    })

    it('a chapter save that could not be sent leaves that chapter unsynced; the book save stands', async () => {
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (String(url).includes('/documents/')) throw new Error('connection reset')
        return json({ success: true, updatedAt: T1 })
      }))

      await useAppStore.getState().syncToServer()

      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
      expect(useAppStore.getState().documents[0]).toMatchObject({ unsynced: true, revision: 1 })
    })

    it('a refused chapter save (not a conflict, not a 404) leaves that chapter unsynced', async () => {
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      const calls = stubApi(call => isDocPut(call) ? json({ error: 'no' }, 500) : acceptingServer(call))

      await useAppStore.getState().syncToServer()

      expect(requestLines(calls)).toEqual([`PUT ${BOOK}`, `PUT ${BOOK}/documents/a`])
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>edited</p>', unsynced: true, revision: 1 })
      expect(useAppStore.getState().versions).toEqual([])
    })
  })
})

describe('auto-save', () => {
  /** Run timers and detached requests until nothing more is pending. */
  const quiesce = async () => {
    for (let i = 0; i < 4; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      await settle()
    }
  }

  beforeEach(() => {
    setIsInitialized(true)
  })

  it('waits for a pause in the editing, then saves the edited chapter once', async () => {
    const calls = stubApi(acceptingServer)

    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    expect(useAppStore.getState().serverSaveStatus).toBe('saving')
    await vi.advanceTimersByTimeAsync(2_999)
    expect(calls).toHaveLength(0)

    await vi.advanceTimersByTimeAsync(1)
    await settle()
    expect(requestLines(calls).slice(0, 2)).toEqual([`PUT ${BOOK}`, `PUT ${BOOK}/documents/a`])

    await quiesce()
    // The chapter's text went out once; chapter b, untouched, never did.
    const docPuts = calls.filter(isDocPut)
    expect(docPuts).toHaveLength(1)
    expect(docPuts[0].body).toMatchObject({ title: 'Ch a', content: '<p>edited</p>', baseRevision: 1 })
    // And the book once: recording the save (the new revision, the chapter
    // synced) is not an edit, so no second save follows it.
    expect(calls.filter(isBookPut)).toHaveLength(1)
    expect(calls).toHaveLength(2)
    const s = useAppStore.getState()
    expect(s.documents[0]).toMatchObject({ content: '<p>edited</p>', revision: 2, unsynced: false })
    expect(s.serverSaveStatus).toBe('saved')
    expect(s.lastSeenServerUpdatedAt).toBe(T2)
  })

  it('gathers a burst of edits into one save of the latest text', async () => {
    const calls = stubApi(acceptingServer)

    for (const text of ['<p>e</p>', '<p>ed</p>', '<p>edi</p>', '<p>edit</p>']) {
      useAppStore.getState().updateDocument('a', { content: text })
      await vi.advanceTimersByTimeAsync(500)
    }
    expect(calls).toHaveLength(0)
    await quiesce()

    const docPuts = calls.filter(isDocPut)
    expect(docPuts).toHaveLength(1)
    expect(docPuts[0].body).toMatchObject({ content: '<p>edit</p>', baseRevision: 1 })
    expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>edit</p>', revision: 2, unsynced: false })
  })

  it('still sends an edit typed while the chapter’s save was in flight, based on the revision just written', async () => {
    let releaseFirst: (res: Response) => void = () => {}
    let docPutCount = 0
    const calls = stubApi(call => {
      if (!isDocPut(call)) return acceptingServer(call)
      docPutCount += 1
      if (docPutCount === 1) return new Promise<Response>(resolve => { releaseFirst = resolve })
      return acceptingServer(call)
    })

    useAppStore.getState().updateDocument('a', { content: '<p>first</p>' })
    await vi.advanceTimersByTimeAsync(3_000)
    await settle()
    expect(calls.filter(isDocPut)).toHaveLength(1)

    // Typed while the request is out.
    useAppStore.getState().updateDocument('a', { content: '<p>first, then more</p>' })
    releaseFirst(json({ success: true, revision: 2, updatedAt: T2 }))
    await settle()
    // The save that landed did not carry this text: the chapter is still unsynced.
    expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>first, then more</p>', revision: 2, unsynced: true })

    await quiesce()
    const docPuts = calls.filter(isDocPut)
    expect(docPuts).toHaveLength(2)
    expect(docPuts[1].body).toMatchObject({ content: '<p>first, then more</p>', baseRevision: 2 })
    expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>first, then more</p>', revision: 3, unsynced: false })
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    // Two edits, two saves: one of the book and one of the chapter each.
    expect(calls.filter(isBookPut)).toHaveLength(2)
    expect(calls).toHaveLength(4)
  })

  it('still saves a chat message added while a chapter’s save was in flight', async () => {
    let release: (res: Response) => void = () => {}
    let held = false
    const calls = stubApi(call => {
      if (!isDocPut(call) || held) return acceptingServer(call)
      held = true
      return new Promise<Response>(resolve => { release = resolve })
    })

    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    await vi.advanceTimersByTimeAsync(3_000)
    await settle()
    expect(calls.filter(isDocPut)).toHaveLength(1)

    // Said while the request is out; the save landing must not swallow it.
    useAppStore.getState().addMessage({ id: 'm2', role: 'user', content: 'a question', timestamp: T1 })
    release(json({ success: true, revision: 2, updatedAt: T2 }))
    await quiesce()

    const bookPuts = calls.filter(isBookPut)
    expect(bookPuts).toHaveLength(2)
    expect(bookPuts[0].body).toMatchObject({ messages: [{ id: 'm1' }] })
    expect(bookPuts[1].body).toMatchObject({ messages: [{ id: 'm1' }, { id: 'm2' }] })
    expect(calls.filter(isDocPut)).toHaveLength(1)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('re-sends the book once when its PUT failed but a chapter save in the same save landed', async () => {
    let bookPuts = 0
    const calls = stubApi(call => {
      if (isBookPut(call) && ++bookPuts === 1) return json({ error: 'unavailable' }, 503)
      return acceptingServer(call)
    })

    useAppStore.getState().setBookTitle('Renamed')
    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    await quiesce()

    const puts = calls.filter(isBookPut)
    expect(puts.map(c => c.body?.bookTitle)).toEqual(['Renamed', 'Renamed'])
    // The chapter went out once; the retry carries the book alone.
    expect(calls.filter(isDocPut)).toHaveLength(1)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('tells the server where a chapter it had to create belongs', async () => {
    // The create appends on the server; the order has to follow once the
    // server knows the chapter.
    useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('new', { unsynced: true }), chapter('b', { revision: 1 })] })
    clearPendingSave()
    const calls = stubApi(call => {
      if (isDocPut(call) && call.url.endsWith('/new') && !calls.some(c => c.method === 'POST')) return json({ error: 'not found' }, 404)
      if (call.method === 'POST' && call.url === `${BOOK}/documents`) return json({ success: true, revision: 1, updatedAt: T2 })
      return acceptingServer(call)
    })

    await useAppStore.getState().syncToServer()
    await quiesce()

    const created = calls.findIndex(c => c.method === 'POST' && c.url === `${BOOK}/documents`)
    expect(created).toBeGreaterThan(-1)
    const orderSentAfter = calls.slice(created + 1)
      .map(c => (c.body?.documentOrder ?? c.body?.documentIds) as string[] | undefined)
      .filter((order): order is string[] => Array.isArray(order))
    expect(orderSentAfter.length).toBeGreaterThan(0)
    expect(orderSentAfter.at(-1)).toEqual(['a', 'new', 'b'])
    expect(useAppStore.getState().documents[1]).toMatchObject({ id: 'new', revision: 1, unsynced: false })
  })

  describe('is not triggered by what came from the server', () => {
    it('another tab’s copy of a loaded chapter, adopted here', async () => {
      const calls = stubApi(call => call.method === 'GET' && call.url === `${BOOK}/documents/a`
        ? json({ id: 'a', title: 'Ch a', content: '<p>from the other tab</p>', revision: 2 })
        : acceptingServer(call))

      await applyBookEvent({ id: 1, type: 'document', kind: 'updated', documentId: 'a', revision: 2, clientId: 'other-tab' }, { bookId: 'book-1' })
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>from the other tab</p>', revision: 2, unsynced: false })
      await quiesce()

      expect(requestLines(calls)).toEqual([`GET ${BOOK}/documents/a`])
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('a new revision and title of a chapter whose text is not loaded here', async () => {
      useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1 })] })
      clearPendingSave()
      useAppStore.setState({ serverSaveStatus: 'saved' })
      const calls = stubApi(acceptingServer)

      await applyBookEvent({ id: 1, type: 'document', kind: 'updated', documentId: 'b', revision: 2, title: 'Chapter 2', clientId: 'other-tab' }, { bookId: 'book-1' })
      expect(useAppStore.getState().documents[1]).toMatchObject({ title: 'Chapter 2', revision: 2, contentLoaded: false })
      await quiesce()

      expect(calls).toHaveLength(0)
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('a chapter’s text, loaded on demand', async () => {
      useAppStore.setState({ documents: [chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1 })] })
      clearPendingSave()
      useAppStore.setState({ serverSaveStatus: 'saved' })
      const calls = stubApi(call => call.method === 'GET' && call.url === `${BOOK}/documents/b`
        ? json({ id: 'b', title: 'Ch b', content: '<p>b</p>', revision: 1 })
        : acceptingServer(call))

      await useAppStore.getState().ensureDocumentContents(['b'])
      expect(useAppStore.getState().documents[1]).toMatchObject({ content: '<p>b</p>', contentLoaded: true })
      await quiesce()

      expect(requestLines(calls)).toEqual([`GET ${BOOK}/documents/b`])
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    })

    it('but an edit made right after one of them still is', async () => {
      const calls = stubApi(call => call.method === 'GET' && call.url === `${BOOK}/documents/a`
        ? json({ id: 'a', title: 'Ch a', content: '<p>from the other tab</p>', revision: 2 })
        : acceptingServer(call))

      await applyBookEvent({ id: 1, type: 'document', kind: 'updated', documentId: 'a', revision: 2, clientId: 'other-tab' }, { bookId: 'book-1' })
      useAppStore.getState().updateDocument('a', { content: '<p>from the other tab, and more</p>' })
      await quiesce()

      const docPuts = calls.filter(isDocPut)
      expect(docPuts).toHaveLength(1)
      expect(docPuts[0].body).toMatchObject({ content: '<p>from the other tab, and more</p>', baseRevision: 2 })
      expect(calls.filter(isBookPut)).toHaveLength(1)
    })
  })

  it('saves a settings or chat change with the book, without re-sending any chapter', async () => {
    const calls = stubApi(acceptingServer)

    useAppStore.getState().setBookTitle('Book B')
    useAppStore.getState().addMessage({ id: 'm2', role: 'user', content: 'a question', timestamp: T1 })
    expect(useAppStore.getState().serverSaveStatus).toBe('saving')
    await quiesce()

    expect(calls.length).toBeGreaterThan(0)
    expect(calls.every(isBookPut)).toBe(true)
    expect(calls.at(-1)?.body).toMatchObject({ bookTitle: 'Book B', messages: [{ id: 'm1' }, { id: 'm2' }] })
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  // Each of these, changed alone, is a reason to save the book.
  it.each<[string, () => Partial<ReturnType<typeof useAppStore.getState>>]>([
    ['documents', () => ({ documents: [...useAppStore.getState().documents] })],
    ['versions', () => ({ versions: [{ id: 'ver-1', documentId: 'a', bookId: 'book-1', timestamp: T1, title: 'snapshot', content: '<p>a</p>' }] })],
    ['bookTitle', () => ({ bookTitle: 'Book B' })],
    ['activeDocumentId', () => ({ activeDocumentId: 'b' })],
    ['activeProvider', () => ({ activeProvider: useAppStore.getState().activeProvider === 'grok' ? 'gemini' : 'grok' })],
    ['providerConfigs', () => ({ providerConfigs: { ...useAppStore.getState().providerConfigs } })],
    ['customSystemPrompts', () => ({ customSystemPrompts: [...useAppStore.getState().customSystemPrompts] })],
    ['activeSystemPromptId', () => ({ activeSystemPromptId: 'prompt-other' })],
    ['theme', () => ({ theme: useAppStore.getState().theme === 'dark' ? 'light' : 'dark' })],
    ['messages', () => ({ messages: [...useAppStore.getState().messages] })],
    ['debugMode', () => ({ debugMode: !useAppStore.getState().debugMode })]
  ])('is triggered by a change of %s alone', async (_key, change) => {
    const calls = stubApi(acceptingServer)

    useAppStore.setState(change())
    expect(useAppStore.getState().serverSaveStatus).toBe('saving')
    await vi.advanceTimersByTimeAsync(2_999)
    expect(calls).toHaveLength(0)
    await quiesce()

    expect(calls.some(isBookPut)).toBe(true)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('is not triggered by state that is not part of the book', async () => {
    const calls = stubApi(acceptingServer)

    useAppStore.setState({ isStreaming: true })
    useAppStore.setState({ isStreaming: false, availableBooks: [{ id: 'book-1', title: 'Book A', updatedAt: T1 }] })
    useAppStore.getState().adoptServerUpdatedAt(T2)
    await quiesce()

    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('does not run for a signed-out store, which shows as local', async () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(acceptingServer)

    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    await quiesce()

    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().serverSaveStatus).toBe('local-only')
  })

  it('does not run while it is switched off, and does not catch up on what changed meanwhile', async () => {
    setIsInitialized(false)
    const calls = stubApi(acceptingServer)

    useAppStore.getState().setBookTitle('Book B')
    setIsInitialized(true)
    // A change that is not part of the book does not bring the earlier one along.
    useAppStore.setState({ isStreaming: true })
    await quiesce()

    expect(calls).toHaveLength(0)
  })
})
