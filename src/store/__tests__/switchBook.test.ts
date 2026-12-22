/**
 * Opening another book, or reloading the open one (booksSlice.switchBook).
 *
 * The book arrives as metadata: chapter stubs, the version list, the chat and
 * the settings the book remembers; only the open chapter's text is fetched.
 * What the previous book still owed the server is saved before it is left.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import { clearPendingSave, getIsInitialized, schedulePendingSave, setIsInitialized } from '../syncRuntime'
import { CLIENT_ID, needsTextSync, serverCopies } from '../documentSync'
import { DEFAULT_CONFIGS } from '../defaults'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'
const STAMP = '2026-11-02T08:00:00Z'

const mine = { id: 'prompt-mine', name: 'mine', content: 'my own preset' }

/** Book B as the server returns it: metadata only. */
const bookB = (extra: Record<string, unknown> = {}) => ({
  bookTitle: 'Book B',
  updatedAt: STAMP,
  activeDocumentId: 'b2',
  documents: [
    { id: 'b1', title: 'Chapter 1', createdAt: T, updatedAt: T, revision: 3, pinned: true },
    { id: 'b2', title: 'Chapter 2', createdAt: T, updatedAt: T, revision: 5 }
  ],
  versions: [{ id: 'ver-b', documentId: 'b1', title: 'snapshot', timestamp: T }],
  messages: [{ id: 'mb', role: 'user', content: 'a question', timestamp: T }],
  ...extra
})

const serveBookB = (book: Record<string, unknown> = bookB()) => (call: ApiCall): Response | undefined => {
  if (call.method !== 'GET') return json({ success: true, revision: 2, updatedAt: STAMP })
  if (call.url === '/api/books/book-b') return json(book)
  if (call.url === '/api/books/book-b/documents/b2') return json({ content: '<p>one<br>two<br>three</p>', revision: 5 })
  return undefined
}

let idb: ReturnType<typeof memoryIndexedDb>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.spyOn(console, 'error').mockImplementation(() => {})
  window.localStorage.clear()
  serverCopies.clear()
  idb = memoryIndexedDb()
  setIsInitialized(false)
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-a',
    bookTitle: 'Book A',
    documents: [chapter('a', { revision: 1 })],
    activeDocumentId: 'a',
    versions: [{ id: 'ver-a', documentId: 'a', bookId: 'book-a', timestamp: T, title: 'snapshot', content: '<p>a</p>' }],
    messages: [{ id: 'ma', role: 'user', content: 'hello', timestamp: T }],
    providerConfigs: { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: 'local-key', model: 'local-model' } },
    activeProvider: 'gemini',
    customSystemPrompts: [mine],
    activeSystemPromptId: 'prompt-mine',
    theme: 'dark',
    debugMode: false,
    serverSaveStatus: 'saved',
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

describe('switchBook', () => {
  it('does nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(serveBookB())
    await useAppStore.getState().switchBook('book-b')
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().activeBookId).toBe('book-a')
  })

  it('opens the book as chapter stubs and loads only the open chapter’s text', async () => {
    const calls = stubApi(serveBookB())

    await useAppStore.getState().switchBook('book-b')

    expect(requestLines(calls)).toEqual(['GET /api/books/book-b', 'GET /api/books/book-b/documents/b2'])
    const s = useAppStore.getState()
    expect(s.activeBookId).toBe('book-b')
    expect(s.bookTitle).toBe('Book B')
    expect(s.activeDocumentId).toBe('b2')
    expect(s.documents.map(d => d.id)).toEqual(['b1', 'b2'])
    expect(s.documents[0]).toMatchObject({
      id: 'b1', title: 'Chapter 1', content: '', contentLoaded: false, createdAt: T, updatedAt: T, revision: 3, pinned: true
    })
    // The open chapter: its text, split into paragraphs on the way in, at the server's revision.
    expect(s.documents[1]).toMatchObject({
      id: 'b2', title: 'Chapter 2', content: '<p>one</p><p>two</p><p>three</p>', contentLoaded: true, revision: 5
    })
    expect(s.documents[1].pinned).toBeUndefined()
    expect(s.documents[1].unsynced).toBeFalsy()
    expect(s.messages.map(m => m.id)).toEqual(['mb'])
    expect(s.serverSaveStatus).toBe('saved')
    expect(s.lastSeenServerUpdatedAt).toBe(STAMP)
  })

  it('replaces the version list with the book’s own, as metadata', async () => {
    stubApi(serveBookB())
    await useAppStore.getState().switchBook('book-b')
    expect(useAppStore.getState().versions).toEqual([{ id: 'ver-b', documentId: 'b1', title: 'snapshot', timestamp: T, content: '' }])
    expect(idb.records.get('web_canvas_versions')).toEqual(useAppStore.getState().versions)
  })

  it('moves the local pointers and the local cache to the book', async () => {
    stubApi(serveBookB())
    await useAppStore.getState().switchBook('book-b')
    expect(ls.getItem('web_canvas_active_book_id')).toBe('book-b')
    expect(ls.getItem('web_canvas_book_title')).toBe('Book B')
    expect(ls.getItem('web_canvas_active_document_id')).toBe('b2')
    expect(idb.records.get('web_canvas_doc:b1')).toMatchObject({ id: 'b1', contentLoaded: false })
    expect(idb.records.get('web_canvas_doc:b2')).toMatchObject({ id: 'b2', content: '<p>one</p><p>two</p><p>three</p>', contentLoaded: true })
  })

  it('does not send the loaded chapter back', async () => {
    setIsInitialized(true)
    const calls = stubApi(serveBookB())

    await useAppStore.getState().switchBook('book-b')
    expect(needsTextSync(useAppStore.getState().documents[1])).toBe(false)
    for (let i = 0; i < 3; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      await settle()
    }

    expect(calls.filter(c => c.url.includes('/documents/') && c.method !== 'GET')).toHaveLength(0)
    // Nothing is written to the book that was left.
    expect(calls.some(c => c.url.startsWith('/api/books/book-a'))).toBe(false)
    expect(useAppStore.getState().documents[1]).toMatchObject({ content: '<p>one</p><p>two</p><p>three</p>', revision: 5 })
    expect(getIsInitialized()).toBe(true)
  })

  it('leaves auto-save off when it was off', async () => {
    stubApi(serveBookB())
    await useAppStore.getState().switchBook('book-b')
    expect(getIsInitialized()).toBe(false)
  })

  // The server records an account's last active book on a book write only
  // (never on the GET), so a new device opens the book this save names.
  it('is followed by one save of the opened book, with nothing of the book that was left', async () => {
    setIsInitialized(true)
    const calls = stubApi(serveBookB())

    await useAppStore.getState().switchBook('book-b')
    for (let i = 0; i < 3; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      await settle()
    }

    const writes = calls.filter(c => c.method !== 'GET')
    expect(requestLines(writes)).toEqual(['PUT /api/books/book-b'])
    expect(writes[0].body).toMatchObject({ bookTitle: 'Book B', activeDocumentId: 'b2', messages: [{ id: 'mb' }], documentOrder: ['b1', 'b2'] })
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
  })

  it('the swap itself is not taken for an edit: it is the loaded chapter that schedules that save', async () => {
    // Current behavior: with the open chapter's text unavailable, nothing is
    // written until the first change in the opened book.
    setIsInitialized(true)
    const calls = stubApi(call => call.url.includes('/documents/') ? json({ error: 'no' }, 500) : serveBookB()(call))

    await useAppStore.getState().switchBook('book-b')
    for (let i = 0; i < 3; i++) {
      await vi.advanceTimersByTimeAsync(15_000)
      await settle()
    }

    expect(useAppStore.getState().activeBookId).toBe('book-b')
    expect(calls.filter(c => c.method !== 'GET')).toHaveLength(0)
  })

  it('cancels a save still pending for the book being left', async () => {
    stubApi(serveBookB())
    const pendingSave = vi.fn()
    schedulePendingSave(pendingSave, 3000)
    await useAppStore.getState().switchBook('book-b')
    await vi.advanceTimersByTimeAsync(15_000)
    expect(pendingSave).not.toHaveBeenCalled()
  })

  describe('the settings a book remembers', () => {
    it('are applied to the store and kept locally', async () => {
      stubApi(serveBookB(bookB({
        activeProvider: 'grok',
        providerConfigs: { grok: { ...DEFAULT_CONFIGS.grok, apiKey: '', model: 'server-model' } },
        customSystemPrompts: [{ id: 'prompt-theirs', name: 'theirs', content: 'the book’s preset' }],
        activeSystemPromptId: 'prompt-theirs',
        theme: 'light',
        debugMode: true
      })))

      await useAppStore.getState().switchBook('book-b')

      const s = useAppStore.getState()
      expect(s.activeProvider).toBe('grok')
      // The server's fields over this browser's, which keeps its own key when the server sends none.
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

    it('stay as they are when the book carries none', async () => {
      stubApi(serveBookB())
      const before = useAppStore.getState()

      await useAppStore.getState().switchBook('book-b')

      const s = useAppStore.getState()
      expect(s.activeProvider).toBe('gemini')
      expect(s.providerConfigs).toBe(before.providerConfigs)
      expect(s.customSystemPrompts).toBe(before.customSystemPrompts)
      expect(s.activeSystemPromptId).toBe('prompt-mine')
      expect(s.theme).toBe('dark')
      expect(s.debugMode).toBe(false)
      expect(ls.getItem('web_canvas_theme')).toBeNull()
      expect(ls.getItem('web_canvas_providers_backup')).toBeNull()
    })

    it('record a false debug flag too', async () => {
      useAppStore.setState({ debugMode: true })
      stubApi(serveBookB(bookB({ debugMode: false })))
      await useAppStore.getState().switchBook('book-b')
      expect(useAppStore.getState().debugMode).toBe(false)
      expect(ls.getItem('web_canvas_debug_mode')).toBe('false')
    })
  })

  describe('with an edit the server has not seen', () => {
    beforeEach(() => {
      useAppStore.setState({ documents: [chapter('a', { content: '<p>typed just now</p>', unsynced: true, revision: 1 })] })
    })

    it('saves it to its own book before leaving', async () => {
      const calls = stubApi(serveBookB())

      await useAppStore.getState().switchBook('book-b')

      const lines = requestLines(calls)
      const saved = lines.indexOf('PUT /api/books/book-a/documents/a')
      expect(saved).toBeGreaterThan(-1)
      expect(saved).toBeLessThan(lines.indexOf('GET /api/books/book-b'))
      expect(calls[saved].body).toMatchObject({ content: '<p>typed just now</p>', baseRevision: 1 })
      expect(calls[saved].headers['X-Client-Id']).toBe(CLIENT_ID)
      // The other book's chapters are not carried along.
      expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['b1', 'b2'])
    })

    it('drops it from the store when its save failed and another book opens', async () => {
      // Current behavior: the switch goes ahead whether or not the save landed.
      const calls = stubApi(call => call.method === 'PUT' && call.url.includes('/documents/') ? json({ error: 'no' }, 500) : serveBookB()(call))
      await useAppStore.getState().switchBook('book-b')
      expect(requestLines(calls)).toContain('PUT /api/books/book-a/documents/a')
      expect(useAppStore.getState().activeBookId).toBe('book-b')
      expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['b1', 'b2'])
    })

    it('keeps it when the same book is reloaded and its save did not land', async () => {
      const calls = stubApi(call => {
        if (call.method === 'PUT' && call.url.includes('/documents/')) return json({ error: 'no' }, 500)
        if (call.method === 'GET' && call.url === '/api/books/book-a') {
          return json({
            bookTitle: 'Book A', updatedAt: STAMP, activeDocumentId: 'a',
            documents: [{ id: 'a', title: 'Ch a', createdAt: T, updatedAt: T, revision: 4 }, { id: 'a2', title: 'Chapter 2', createdAt: T, updatedAt: T, revision: 1 }],
            versions: [], messages: []
          })
        }
        return json({ success: true, updatedAt: STAMP })
      })

      await useAppStore.getState().switchBook('book-a')

      const s = useAppStore.getState()
      expect(s.documents.map(d => d.id)).toEqual(['a', 'a2'])
      // Its text, and the revision the edit was based on, so its next save can conflict.
      expect(s.documents[0]).toMatchObject({ content: '<p>typed just now</p>', contentLoaded: true, unsynced: true, revision: 1 })
      expect(s.documents[1]).toMatchObject({ content: '', contentLoaded: false, revision: 1 })
      // The server's copy is not fetched over it.
      expect(requestLines(calls)).not.toContain('GET /api/books/book-a/documents/a')
    })
  })

  describe('when the book cannot be loaded', () => {
    const untouched = () => {
      const s = useAppStore.getState()
      expect(s.activeBookId).toBe('book-a')
      expect(s.bookTitle).toBe('Book A')
      expect(s.documents.map(d => d.id)).toEqual(['a'])
      expect(s.versions.map(v => v.id)).toEqual(['ver-a'])
      expect(ls.getItem('web_canvas_active_book_id')).toBeNull()
    }

    it('a refusal leaves the open book as it is, marked failed', async () => {
      stubApi(() => json({ error: 'no' }, 500))
      await useAppStore.getState().switchBook('book-b')
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      untouched()
    })

    it('an unreachable server leaves the open book as it is, marked failed', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
      await useAppStore.getState().switchBook('book-b')
      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      untouched()
    })

    it('an empty answer leaves the open book as it is, marked saved', async () => {
      // Current behavior: `{}` is treated as "nothing to apply", not as a failure.
      stubApi(() => json({}))
      await useAppStore.getState().switchBook('book-b')
      expect(useAppStore.getState().serverSaveStatus).toBe('saved')
      expect(useAppStore.getState().lastSeenServerUpdatedAt).toBeNull()
      untouched()
    })

    // An answer that breaks the swap half-way used to leave auto-save
    // switched off, so nothing was saved for the rest of the session.
    it('a malformed answer is marked failed and leaves auto-save running', async () => {
      setIsInitialized(true)
      const calls = stubApi(call => call.method === 'GET' && call.url === '/api/books/book-b'
        ? json({ bookTitle: 'Book B', documents: 'not a list' })
        : json({ success: true, revision: 2, updatedAt: STAMP }))

      await useAppStore.getState().switchBook('book-b')

      expect(useAppStore.getState().serverSaveStatus).toBe('failed')
      expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['a'])
      expect(getIsInitialized()).toBe(true)

      // An edit made afterwards is still saved.
      useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
      await vi.advanceTimersByTimeAsync(3_000)
      await settle()
      expect(calls.some(c => c.method === 'PUT' && c.url.endsWith('/documents/a') && c.body?.content === '<p>edited</p>')).toBe(true)
    })

    it('a lost session (401) signs the tab out and says so', async () => {
      const alert = vi.fn()
      const reload = vi.fn()
      vi.stubGlobal('alert', alert)
      vi.stubGlobal('location', { reload })
      stubApi(() => json({ error: 'unauthorized' }, 401))

      await useAppStore.getState().switchBook('book-b')

      expect(useAppStore.getState().user).toBeNull()
      expect(useAppStore.getState().serverSaveStatus).toBe('local-only')
      expect(alert).toHaveBeenCalledTimes(1)
      expect(reload).toHaveBeenCalledTimes(1)
      untouched()
    })

    it('a chapter text that cannot be fetched stays a stub; the book is open', async () => {
      const calls = stubApi(call => call.url.includes('/documents/') ? json({ error: 'no' }, 500) : serveBookB()(call))
      await useAppStore.getState().switchBook('book-b')
      expect(requestLines(calls)).toContain('GET /api/books/book-b/documents/b2')
      const s = useAppStore.getState()
      expect(s.activeBookId).toBe('book-b')
      expect(s.documents[1]).toMatchObject({ id: 'b2', content: '', contentLoaded: false })
      expect(s.serverSaveStatus).toBe('saved')
    })
  })
})
