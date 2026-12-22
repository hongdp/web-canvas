/**
 * The book list and its create / delete actions (slices/booksSlice).
 *
 * Creating a book is optimistic: the store, the localStorage pointers and the
 * local cache hold the new book before any request leaves, and a failed save
 * marks the status without taking the book away again.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import { getIsInitialized, schedulePendingSave, setIsInitialized } from '../syncRuntime'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const NOW = new Date('2026-11-02T08:00:00Z')
const OTHER_BOOK = { id: 'book-a', title: 'Book A', updatedAt: '2026-11-01T00:00:00Z' }
/** The chapter every new book starts with (the app's own default text). */
const FIRST_CHAPTER = { id: 'doc-1', title: 'Chapter 1: Welcome' }

let idb: ReturnType<typeof memoryIndexedDb>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.setSystemTime(NOW)
  vi.spyOn(console, 'error').mockImplementation(() => {})
  window.localStorage.clear()
  idb = memoryIndexedDb()
  setIsInitialized(true)
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-a',
    bookTitle: 'Book A',
    availableBooks: [OTHER_BOOK],
    isLoadingBooks: false,
    documents: [chapter('a'), chapter('b')],
    activeDocumentId: 'b',
    versions: [{ id: 'ver-1', documentId: 'a', bookId: 'book-a', timestamp: '2026-11-01T00:00:00Z', title: 'snapshot', content: '<p>a</p>' }],
    messages: [{ id: 'm1', role: 'user', content: 'hello', timestamp: '2026-11-01T00:00:00Z' }],
    serverSaveStatus: 'saved'
  })
})

afterEach(() => {
  setIsInitialized(false)
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('fetchAvailableBooks', () => {
  it('lists the account’s books', async () => {
    const calls = stubApi(() => json([OTHER_BOOK, { id: 'book-b', title: 'Book B', updatedAt: '2026-11-02T00:00:00Z' }]))
    await useAppStore.getState().fetchAvailableBooks()
    expect(requestLines(calls)).toEqual(['GET /api/books'])
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a', 'book-b'])
    expect(useAppStore.getState().isLoadingBooks).toBe(false)
  })

  it('shows as loading while the request is out', async () => {
    let release: (res: Response) => void = () => {}
    stubApi(() => new Promise<Response>(resolve => { release = resolve }))
    const pending = useAppStore.getState().fetchAvailableBooks()
    expect(useAppStore.getState().isLoadingBooks).toBe(true)
    release(json([]))
    await pending
    expect(useAppStore.getState().isLoadingBooks).toBe(false)
  })

  it('asks nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => json([]))
    await useAppStore.getState().fetchAvailableBooks()
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().availableBooks).toEqual([OTHER_BOOK])
  })

  it('keeps the list it has when the server refuses or cannot be reached', async () => {
    stubApi(() => json({ error: 'nope' }, 500))
    await useAppStore.getState().fetchAvailableBooks()
    expect(useAppStore.getState().availableBooks).toEqual([OTHER_BOOK])

    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    await useAppStore.getState().fetchAvailableBooks()
    expect(useAppStore.getState().availableBooks).toEqual([OTHER_BOOK])
    expect(useAppStore.getState().isLoadingBooks).toBe(false)
  })
})

describe('createNewBook', () => {
  const newId = `book-${NOW.getTime()}`

  it('shows the new book before the server has answered', () => {
    // The POST never resolves in this test: nothing below waits for it.
    const calls = stubApi(() => new Promise<Response>(() => {}))

    void useAppStore.getState().createNewBook('Book B')

    const s = useAppStore.getState()
    expect(s.activeBookId).toBe(newId)
    expect(s.bookTitle).toBe('Book B')
    expect(s.availableBooks).toEqual([{ id: newId, title: 'Book B', updatedAt: NOW.toISOString() }, OTHER_BOOK])
    expect(s.documents).toHaveLength(1)
    expect(s.documents[0]).toMatchObject({ ...FIRST_CHAPTER, contentLoaded: true })
    expect(s.documents[0].content).toContain('<h1>Getting Started</h1>')
    expect(s.activeDocumentId).toBe('doc-1')
    expect(s.versions).toEqual([])
    expect(s.messages).toHaveLength(1)
    expect(s.messages[0]).toMatchObject({ id: 'welcome', role: 'assistant' })
    expect(s.messages[0].content).toContain('"Book B"')
    expect(s.serverSaveStatus).toBe('saving')
    // The request is already on its way.
    expect(requestLines(calls)).toEqual(['POST /api/books'])
  })

  it('moves the local pointers and the local cache to the new book', () => {
    stubApi(() => new Promise<Response>(() => {}))
    void useAppStore.getState().createNewBook('Book B')
    expect(ls.getItem('web_canvas_active_book_id')).toBe(newId)
    expect(ls.getItem('web_canvas_book_title')).toBe('Book B')
    expect(ls.getItem('web_canvas_active_document_id')).toBe('doc-1')
    expect(idb.records.get('web_canvas_doc:doc-1')).toMatchObject(FIRST_CHAPTER)
    expect(idb.records.get('web_canvas_versions')).toEqual([])
  })

  it('posts the whole book, settings included, and ends saved', async () => {
    const calls = stubApi(call => call.method === 'GET' ? json([{ id: newId, title: 'Book B', updatedAt: 'server-stamp' }, OTHER_BOOK]) : json({ success: true }))
    const before = useAppStore.getState()

    await useAppStore.getState().createNewBook('Book B')
    await settle()

    const post = calls.find(c => c.method === 'POST') as ApiCall
    expect(post.url).toBe('/api/books')
    expect(post.headers['X-CSRF-Token']).toBe('tok')
    expect(Object.keys(post.body ?? {})).toEqual([
      'id', 'title', 'documents', 'activeDocumentId', 'activeProvider', 'providerConfigs',
      'customSystemPrompts', 'activeSystemPromptId', 'theme', 'messages', 'debugMode'
    ])
    expect(post.body).toMatchObject({
      id: newId,
      title: 'Book B',
      activeDocumentId: 'doc-1',
      activeProvider: before.activeProvider,
      activeSystemPromptId: before.activeSystemPromptId,
      theme: before.theme,
      debugMode: before.debugMode
    })
    expect(post.body?.providerConfigs).toEqual(JSON.parse(JSON.stringify(before.providerConfigs)))
    expect(post.body?.customSystemPrompts).toEqual(before.customSystemPrompts)
    const sentDocs = post.body?.documents as Array<Record<string, unknown>>
    expect(sentDocs).toHaveLength(1)
    expect(Object.keys(sentDocs[0])).toEqual(['id', 'title', 'content', 'createdAt', 'updatedAt'])
    expect(sentDocs[0]).toMatchObject(FIRST_CHAPTER)
    // The new book's chat, not the previous book's.
    expect((post.body?.messages as Array<{ id: string }>).map(m => m.id)).toEqual(['welcome'])

    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    // The list is then the server's.
    expect(requestLines(calls)).toEqual(['POST /api/books', 'GET /api/books'])
    expect(useAppStore.getState().availableBooks[0]).toEqual({ id: newId, title: 'Book B', updatedAt: 'server-stamp' })
  })

  it('names the book "New Book" when no title is given', async () => {
    stubApi(() => undefined)
    await useAppStore.getState().createNewBook()
    expect(useAppStore.getState().bookTitle).toBe('New Book')
  })

  it('keeps the book and marks the save failed when the server refuses it', async () => {
    const calls = stubApi(call => call.method === 'POST' ? json({ error: 'no' }, 500) : json([OTHER_BOOK]))

    await useAppStore.getState().createNewBook('Book B')
    await settle()

    const s = useAppStore.getState()
    expect(s.serverSaveStatus).toBe('failed')
    expect(s.activeBookId).toBe(newId)
    expect(s.bookTitle).toBe('Book B')
    expect(s.documents.map(d => d.id)).toEqual(['doc-1'])
    expect(ls.getItem('web_canvas_active_book_id')).toBe(newId)
    // Current behavior: the list is still refreshed from the server after a
    // refused save, so the book that is open is no longer in the list.
    expect(requestLines(calls)).toEqual(['POST /api/books', 'GET /api/books'])
    expect(s.availableBooks).toEqual([OTHER_BOOK])
  })

  it('keeps the book, and its place in the list, when the server cannot be reached', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))

    await useAppStore.getState().createNewBook('Book B')
    await settle()

    const s = useAppStore.getState()
    expect(s.serverSaveStatus).toBe('failed')
    expect(s.activeBookId).toBe(newId)
    expect(s.availableBooks.map(b => b.id)).toEqual([newId, 'book-a'])
  })

  it('stays local when nobody is signed in', async () => {
    useAppStore.setState({ user: null, serverSaveStatus: 'local-only' })
    const calls = stubApi(() => undefined)

    await useAppStore.getState().createNewBook('Book B')
    await settle()

    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().activeBookId).toBe(newId)
    expect(useAppStore.getState().serverSaveStatus).toBe('local-only')
  })

  it('cancels a save still pending for the previous book', async () => {
    stubApi(() => undefined)
    const pendingSave = vi.fn()
    schedulePendingSave(pendingSave, 3000)

    await useAppStore.getState().createNewBook('Book B')
    await vi.advanceTimersByTimeAsync(15_000)

    expect(pendingSave).not.toHaveBeenCalled()
  })

  it('does not schedule an auto-save for the swap itself, and leaves auto-save on', async () => {
    const calls = stubApi(call => call.method === 'GET' ? json([]) : json({ success: true }))

    await useAppStore.getState().createNewBook('Book B')
    await settle()
    await vi.advanceTimersByTimeAsync(15_000)
    await settle()

    // The create POST carried everything: no book or chapter PUT follows.
    expect(calls.filter(c => c.method === 'PUT')).toHaveLength(0)
    expect(getIsInitialized()).toBe(true)
  })

  it('leaves auto-save off when it was off', async () => {
    setIsInitialized(false)
    stubApi(() => undefined)
    await useAppStore.getState().createNewBook('Book B')
    expect(getIsInitialized()).toBe(false)
  })
})

describe('deleteBook', () => {
  beforeEach(() => {
    useAppStore.setState({ availableBooks: [OTHER_BOOK, { id: 'book-b', title: 'Book B', updatedAt: '2026-11-02T00:00:00Z' }] })
  })

  it('removes the book from the list at once, deletes it on the server and re-reads the list', async () => {
    let release: (res: Response) => void = () => {}
    const calls = stubApi(call => call.method === 'DELETE'
      ? new Promise<Response>(resolve => { release = resolve })
      : json([OTHER_BOOK]))

    const pending = useAppStore.getState().deleteBook('book-b')
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a'])
    expect(calls[0]).toMatchObject({ method: 'DELETE', url: '/api/books/book-b', headers: { 'X-CSRF-Token': 'tok' } })

    release(json({ success: true }))
    await pending
    expect(requestLines(calls)).toEqual(['DELETE /api/books/book-b', 'GET /api/books'])
    expect(useAppStore.getState().availableBooks).toEqual([OTHER_BOOK])
  })

  it('refuses the book that is open', async () => {
    const alert = vi.fn()
    vi.stubGlobal('alert', alert)
    const calls = stubApi(() => undefined)

    await useAppStore.getState().deleteBook('book-a')

    expect(alert).toHaveBeenCalledTimes(1)
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a', 'book-b'])
  })

  it('does nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    await useAppStore.getState().deleteBook('book-b')
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a', 'book-b'])
  })

  it('puts the list back from the server when the request could not be sent', async () => {
    const lines: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      lines.push(`${init?.method ?? 'GET'} ${url}`)
      if (init?.method === 'DELETE') throw new Error('offline')
      return json([OTHER_BOOK, { id: 'book-b', title: 'Book B', updatedAt: '2026-11-02T00:00:00Z' }])
    }))

    await useAppStore.getState().deleteBook('book-b')

    expect(lines).toEqual(['DELETE /api/books/book-b', 'GET /api/books'])
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a', 'book-b'])
  })

  it('leaves the book out of the list when the server refuses the deletion', async () => {
    // Current behavior: only a network failure re-reads the list; after a
    // refusal the book stays hidden until the list is next loaded.
    const calls = stubApi(call => call.method === 'DELETE' ? json({ error: 'no' }, 500) : json([]))
    await useAppStore.getState().deleteBook('book-b')
    expect(requestLines(calls)).toEqual(['DELETE /api/books/book-b'])
    expect(useAppStore.getState().availableBooks.map(b => b.id)).toEqual(['book-a'])
  })
})
