/**
 * Start-up (serverSync.initializeStoreFromServer): the local cache first, so
 * the app can draw at once, then the session and the account's book from the
 * server. Which book opens is covered in initialBookChoice.test.ts; this is
 * the rest of the two halves.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore, initializeStoreFromServer } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import { clearPendingSave, getIsInitialized, setIsInitialized } from '../syncRuntime'
import { needsTextSync, serverCopies } from '../documentSync'
import { DEFAULT_CONFIGS, MOCK_DOCUMENTS } from '../defaults'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'
const STAMP = '2026-11-02T08:00:00Z'

const SESSION = { loggedIn: true, username: 'alice', csrfToken: 'fresh', lastActiveBookId: 'book-a' }

const bookA = (extra: Record<string, unknown> = {}) => ({
  bookTitle: 'Book A',
  updatedAt: STAMP,
  activeDocumentId: 'a2',
  documents: [
    { id: 'a1', title: 'Chapter 1', createdAt: T, updatedAt: T, revision: 3, pinned: true },
    { id: 'a2', title: 'Chapter 2', createdAt: T, updatedAt: T, revision: 5 }
  ],
  versions: [],
  messages: [{ id: 'ma', role: 'user', content: 'a question', timestamp: T }],
  ...extra
})

/** A signed-in server holding book-a. `book` overrides what GET /api/books/book-a answers. */
const server = (book: unknown = bookA(), session: unknown = SESSION) => (call: ApiCall): Response | undefined => {
  if (call.url === '/api/auth/session') return json(session)
  if (call.url === '/api/books' && call.method === 'GET') return json([{ id: 'book-a', title: 'Book A', updatedAt: STAMP }])
  if (call.url === '/api/books/book-a' && call.method === 'GET') return json(book)
  if (call.url === '/api/books/book-a/documents/a2' && call.method === 'GET') return json({ content: '<p>one<br>two<br>three</p>', revision: 5 })
  return undefined
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.spyOn(console, 'log').mockImplementation(() => {})
  vi.spyOn(console, 'info').mockImplementation(() => {})
  window.localStorage.clear()
  serverCopies.clear()
  setIsInitialized(false)
  useAppStore.setState({
    user: null,
    csrfToken: null,
    activeBookId: 'default',
    bookTitle: 'Untitled Book',
    availableBooks: [],
    documents: MOCK_DOCUMENTS,
    activeDocumentId: 'doc-1',
    versions: [],
    messages: [],
    providerConfigs: { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: 'local-key', model: 'local-model' } },
    activeProvider: 'gemini',
    theme: 'dark',
    debugMode: false,
    isStoreInitialized: false,
    serverSaveStatus: 'local-only',
    lastSeenServerUpdatedAt: null,
    syncNotice: null
  })
})

afterEach(() => {
  clearPendingSave()
  setIsInitialized(false)
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('the local half', () => {
  const signedOut = () => stubApi(call => call.url === '/api/auth/session' ? json({ loggedIn: false, csrfToken: 'anon' }) : undefined)

  it('loads the cached chapters and versions and marks the store ready', async () => {
    const cached = chapter('cached', { content: '<p>from the cache</p>' })
    const snapshot = { id: 'ver-1', documentId: 'cached', bookId: 'book-a', timestamp: T, title: 'snapshot', content: '<p>older</p>' }
    memoryIndexedDb({
      web_canvas_documents: { version: 4, ids: ['cached'] },
      'web_canvas_doc:cached': cached,
      web_canvas_versions: [snapshot]
    })
    ls.setItem('web_canvas_indexeddb_migrated', 'true')
    signedOut()

    await initializeStoreFromServer()

    const s = useAppStore.getState()
    expect(s.documents).toEqual([cached])
    expect(s.versions).toEqual([snapshot])
    expect(s.isStoreInitialized).toBe(true)
    expect(getIsInitialized()).toBe(true)
  })

  it('starts from the sample chapters when the cache is empty', async () => {
    memoryIndexedDb()
    signedOut()
    await initializeStoreFromServer()
    expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
    expect(useAppStore.getState().versions).toEqual([])
    expect(useAppStore.getState().isStoreInitialized).toBe(true)
  })

  it('does not wait for the server: the store is ready while the session request is still out', async () => {
    memoryIndexedDb()
    const calls = stubApi(() => new Promise<Response>(() => {}))
    await initializeStoreFromServer()
    expect(useAppStore.getState().isStoreInitialized).toBe(true)
    expect(requestLines(calls)).toEqual(['GET /api/auth/session'])
  })

  it('moves documents and versions an old build kept in localStorage into IndexedDB, once', async () => {
    const idb = memoryIndexedDb()
    const legacyDoc = chapter('legacy', { content: '<p>kept in localStorage</p>' })
    const legacyVersion = { id: 'ver-old', documentId: 'legacy', timestamp: T, title: 'snapshot', content: '<p>older</p>' }
    ls.setItem('web_canvas_documents', JSON.stringify([legacyDoc]))
    ls.setItem('web_canvas_versions', JSON.stringify([legacyVersion]))
    signedOut()

    await initializeStoreFromServer()

    expect(ls.getItem('web_canvas_documents')).toBeNull()
    expect(ls.getItem('web_canvas_versions')).toBeNull()
    expect(ls.getItem('web_canvas_indexeddb_migrated')).toBe('true')
    expect(useAppStore.getState().documents).toEqual([legacyDoc])
    expect(useAppStore.getState().versions).toEqual([legacyVersion])
    // Rewritten in the current layout: one record per chapter and an index.
    expect(idb.records.get('web_canvas_doc:legacy')).toEqual(legacyDoc)
    expect(idb.records.get('web_canvas_documents')).toEqual({ version: 4, ids: ['legacy'] })
    expect(idb.records.get('web_canvas_versions')).toEqual([legacyVersion])
  })

  it('leaves localStorage alone once that move is recorded as done', async () => {
    memoryIndexedDb()
    ls.setItem('web_canvas_indexeddb_migrated', 'true')
    ls.setItem('web_canvas_documents', JSON.stringify([chapter('stale')]))
    signedOut()

    await initializeStoreFromServer()

    expect(ls.getItem('web_canvas_documents')).not.toBeNull()
    expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
  })

  it('forgets settings whose feature is gone', async () => {
    memoryIndexedDb()
    ls.setItem('web_canvas_whole_book_mode', 'true')
    signedOut()
    await initializeStoreFromServer()
    expect(ls.getItem('web_canvas_whole_book_mode')).toBeNull()
  })

  it('runs once: a second plain call does nothing, a forced one syncs without re-reading the cache', async () => {
    const idb = memoryIndexedDb({ web_canvas_documents: { version: 4, ids: ['cached'] }, 'web_canvas_doc:cached': chapter('cached') })
    const calls = signedOut()
    await initializeStoreFromServer()
    await settle()
    expect(requestLines(calls)).toEqual(['GET /api/auth/session'])

    // What the cache holds now is not what the store holds.
    idb.records.set('web_canvas_doc:cached', chapter('cached', { content: '<p>changed underneath</p>' }))
    await initializeStoreFromServer()
    await settle()
    expect(requestLines(calls)).toEqual(['GET /api/auth/session'])

    await initializeStoreFromServer(true)
    expect(requestLines(calls)).toEqual(['GET /api/auth/session', 'GET /api/auth/session'])
    expect(useAppStore.getState().documents[0].content).toBe('<p>cached</p>')
  })
})

describe('the server half', () => {
  beforeEach(() => {
    memoryIndexedDb()
    // The local half is done.
    setIsInitialized(true)
  })

  const quiesce = async () => {
    for (let i = 0; i < 3; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      await settle()
    }
  }

  it('signed out: takes the token and asks for nothing else', async () => {
    useAppStore.setState({ user: { username: 'alice' } })
    const calls = stubApi(call => call.url === '/api/auth/session' ? json({ loggedIn: false, csrfToken: 'anon' }) : undefined)

    await initializeStoreFromServer(true)

    expect(requestLines(calls)).toEqual(['GET /api/auth/session'])
    expect(useAppStore.getState().user).toBeNull()
    expect(useAppStore.getState().csrfToken).toBe('anon')
    expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
  })

  it('an unanswered session check leaves the store as it was', async () => {
    const calls = stubApi(() => json({ error: 'no' }, 500))
    await initializeStoreFromServer(true)
    expect(requestLines(calls)).toEqual(['GET /api/auth/session'])
    expect(useAppStore.getState().user).toBeNull()
    expect(useAppStore.getState().csrfToken).toBeNull()
    expect(useAppStore.getState().activeBookId).toBe('default')
  })

  it('signed in: opens the book as stubs, loads the open chapter, then lists the books', async () => {
    const calls = stubApi(server())

    await initializeStoreFromServer(true)

    expect(requestLines(calls)).toEqual([
      'GET /api/auth/session', 'GET /api/books/book-a', 'GET /api/books/book-a/documents/a2', 'GET /api/books'
    ])
    const s = useAppStore.getState()
    expect(s.user).toEqual({ username: 'alice' })
    expect(s.csrfToken).toBe('fresh')
    expect(s.activeBookId).toBe('book-a')
    expect(s.bookTitle).toBe('Book A')
    expect(s.activeDocumentId).toBe('a2')
    expect(s.documents.map(d => d.id)).toEqual(['a1', 'a2'])
    expect(s.documents[0]).toMatchObject({
      id: 'a1', title: 'Chapter 1', content: '', contentLoaded: false, createdAt: T, updatedAt: T, revision: 3, pinned: true
    })
    expect(s.documents[1]).toMatchObject({
      id: 'a2', title: 'Chapter 2', content: '<p>one</p><p>two</p><p>three</p>', contentLoaded: true, revision: 5
    })
    expect(s.documents[1].pinned).toBeUndefined()
    expect(s.messages.map(m => m.id)).toEqual(['ma'])
    expect(s.availableBooks.map(b => b.id)).toEqual(['book-a'])
    expect(s.lastSeenServerUpdatedAt).toBe(STAMP)
    expect(ls.getItem('web_canvas_active_book_id')).toBe('book-a')
    expect(ls.getItem('web_canvas_book_title')).toBe('Book A')
    expect(ls.getItem('web_canvas_active_document_id')).toBe('a2')
  })

  it('does not send the loaded chapter back, and settles as saved', async () => {
    const calls = stubApi(server())

    await initializeStoreFromServer(true)
    expect(needsTextSync(useAppStore.getState().documents[1])).toBe(false)
    await quiesce()

    expect(calls.filter(c => c.url.includes('/documents/') && c.method !== 'GET')).toHaveLength(0)
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    expect(useAppStore.getState().documents[1]).toMatchObject({ content: '<p>one</p><p>two</p><p>three</p>', revision: 5 })
  })

  it('loads no chapter summary the server still lists, and sends nothing back for it', async () => {
    const book = bookA()
    book.documents = book.documents.map(d => ({ ...d, summary: 'S', summaryContentHash: 'h' }))
    const calls = stubApi(server(book))

    await initializeStoreFromServer(true)
    await quiesce()

    for (const d of useAppStore.getState().documents) {
      expect(d.summary).toBeUndefined()
      expect(d.summaryContentHash).toBeUndefined()
    }
    expect(calls.filter(c => c.url.includes('/documents/') && c.method !== 'GET')).toHaveLength(0)
  })

  it('applies the settings the book remembers and keeps them locally', async () => {
    stubApi(server(bookA({
      activeProvider: 'grok',
      providerConfigs: { grok: { ...DEFAULT_CONFIGS.grok, apiKey: '', model: 'server-model' } },
      customSystemPrompts: [{ id: 'prompt-theirs', name: 'theirs', content: 'the book’s preset' }],
      activeSystemPromptId: 'prompt-theirs',
      theme: 'light',
      debugMode: true
    })))

    await initializeStoreFromServer(true)

    const s = useAppStore.getState()
    expect(s.activeProvider).toBe('grok')
    expect(s.providerConfigs.grok).toMatchObject({ apiKey: 'local-key', model: 'server-model' })
    expect(s.providerConfigs.gemini).toEqual(DEFAULT_CONFIGS.gemini)
    expect(s.customSystemPrompts).toEqual([{ id: 'prompt-theirs', name: 'theirs', content: 'the book’s preset' }])
    expect(s.activeSystemPromptId).toBe('prompt-theirs')
    expect(s.theme).toBe('light')
    expect(s.debugMode).toBe(true)
    expect(ls.getItem('web_canvas_active_provider')).toBe('grok')
    expect(ls.getItem('web_canvas_theme')).toBe('light')
    expect(ls.getItem('web_canvas_debug_mode')).toBe('true')
    expect(JSON.parse(ls.getItem('web_canvas_providers_backup') ?? 'null')).toMatchObject({
      version: 2, data: { grok: { apiKey: 'local-key', model: 'server-model' } }
    })
    expect(JSON.parse(ls.getItem('web_canvas_system_prompts_backup') ?? 'null')).toEqual({
      version: 1, prompts: s.customSystemPrompts, activePromptId: 'prompt-theirs'
    })
  })

  it('merges the version list with this browser’s and uploads what the server lacks', async () => {
    ls.setItem('web_canvas_active_book_id', 'book-a')
    const localOnly = { id: 'ver-local', documentId: 'a1', bookId: 'book-a', timestamp: '2026-10-08T00:00:00Z', title: 'snapshot', content: '<p>only here</p>' }
    const both = { id: 'ver-both', documentId: 'a1', bookId: 'book-a', timestamp: '2026-10-07T00:00:00Z', title: 'snapshot', content: '<p>held here too</p>' }
    const otherBook = { id: 'ver-other', documentId: 'x', bookId: 'book-x', timestamp: '2026-10-05T00:00:00Z', title: 'snapshot', content: '<p>another book</p>' }
    useAppStore.setState({ activeBookId: 'book-a', versions: [localOnly, both, otherBook] })
    const calls = stubApi(server(bookA({
      versions: [
        { id: 'ver-both', documentId: 'a1', title: 'snapshot', timestamp: '2026-10-07T00:00:00Z' },
        { id: 'ver-server', documentId: 'a2', title: 'snapshot', timestamp: '2026-10-09T00:00:00Z' }
      ]
    })))

    await initializeStoreFromServer(true)
    await settle()

    // Newest first; the server's rows are metadata, this browser's keep their text.
    expect(useAppStore.getState().versions).toEqual([
      { id: 'ver-server', documentId: 'a2', bookId: 'book-a', title: 'snapshot', timestamp: '2026-10-09T00:00:00Z', content: '' },
      localOnly,
      both,
      otherBook
    ])
    const uploads = calls.filter(c => c.method === 'POST' && c.url === '/api/books/book-a/versions')
    expect(uploads.map(c => c.body)).toEqual([
      { id: 'ver-local', documentId: 'a1', title: 'snapshot', timestamp: '2026-10-08T00:00:00Z', content: '<p>only here</p>' }
    ])
    expect(uploads[0].headers['X-CSRF-Token']).toBe('fresh')
  })

  it('leaves the chapters alone when the book’s answer lists none', async () => {
    const book: Record<string, unknown> = bookA()
    delete book.documents
    delete book.activeDocumentId
    stubApi(server(book))
    await initializeStoreFromServer(true)
    expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
    expect(useAppStore.getState().bookTitle).toBe('Book A')
  })

  describe('a book the server holds nothing for', () => {
    it('is created from what this browser has', async () => {
      const docs = [chapter('a'), chapter('b', { content: '', contentLoaded: false })]
      useAppStore.setState({ documents: docs, activeDocumentId: 'a', bookTitle: 'Book A', messages: [{ id: 'm1', role: 'user', content: 'hello', timestamp: T }] })
      const calls = stubApi(server({}))
      const before = useAppStore.getState()

      await initializeStoreFromServer(true)

      expect(requestLines(calls)).toEqual(['GET /api/auth/session', 'GET /api/books/book-a', 'POST /api/books', 'GET /api/books'])
      const post = calls[2]
      expect(post.headers).toMatchObject({ 'Content-Type': 'application/json', 'X-CSRF-Token': 'fresh' })
      expect(Object.keys(post.body ?? {})).toEqual([
        'id', 'title', 'documents', 'activeDocumentId', 'activeProvider', 'providerConfigs',
        'customSystemPrompts', 'activeSystemPromptId', 'theme', 'messages', 'debugMode'
      ])
      expect(post.body).toMatchObject({
        id: 'book-a', title: 'Book A', activeDocumentId: 'a', activeProvider: before.activeProvider,
        activeSystemPromptId: before.activeSystemPromptId, theme: before.theme, debugMode: before.debugMode,
        messages: [{ id: 'm1' }]
      })
      // Current behavior: every chapter in the store is sent, loaded or not.
      const sent = post.body?.documents as Array<Record<string, unknown>>
      expect(sent.map(d => d.id)).toEqual(['a', 'b'])
      expect(Object.keys(sent[0])).toEqual(['id', 'title', 'content', 'createdAt', 'updatedAt'])
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
      expect(useAppStore.getState().documents).toBe(docs)
    })

    it('is marked failed when the creation is refused', async () => {
      stubApi(call => call.method === 'POST' ? json({ error: 'no' }, 500) : server({})(call))
      await initializeStoreFromServer(true)
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
    })
  })

  describe('when the book cannot be loaded', () => {
    it('a refusal marks the save failed and still lists the books', async () => {
      const calls = stubApi(call => call.url === '/api/books/book-a' ? json({ error: 'no' }, 500) : server()(call))
      await initializeStoreFromServer(true)
      expect(requestLines(calls)).toEqual(['GET /api/auth/session', 'GET /api/books/book-a', 'GET /api/books'])
      const s = useAppStore.getState()
      expect(s.serverSaveStatus).toBe('failed')
      expect(s.documents).toBe(MOCK_DOCUMENTS)
      expect(s.availableBooks.map(b => b.id)).toEqual(['book-a'])
      // The pointer already names the book the account was last in.
      expect(s.activeBookId).toBe('book-a')
    })

    it('an unreachable server marks the save failed and still asks for the list', async () => {
      const lines: string[] = []
      vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        lines.push(String(url))
        if (url === '/api/auth/session') return json(SESSION)
        throw new Error('offline')
      }))
      await initializeStoreFromServer(true)
      expect(lines).toEqual(['/api/auth/session', '/api/books/book-a', '/api/books'])
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
    })

    it('a chapter text that cannot be fetched stays a stub; the book is open', async () => {
      stubApi(call => call.url.includes('/documents/') ? json({ error: 'no' }, 500) : server()(call))
      await initializeStoreFromServer(true)
      const s = useAppStore.getState()
      expect(s.activeBookId).toBe('book-a')
      expect(s.documents[1]).toMatchObject({ id: 'a2', content: '', contentLoaded: false })
      expect(s.availableBooks.map(b => b.id)).toEqual(['book-a'])
    })
  })
})
