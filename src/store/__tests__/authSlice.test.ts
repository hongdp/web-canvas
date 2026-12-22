/**
 * Signing in, registering and signing out (slices/authSlice).
 *
 * The workspace caches belong to the browser, not to an account: signing in
 * as someone else must drop them before anything syncs, and signing out must
 * leave nothing of the account behind.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { getCachedWorkspaceOwner, localStorage as ls, setCachedWorkspaceOwner } from '../persistence'
import { clearPendingSave, schedulePendingSave, setIsInitialized } from '../syncRuntime'
import { serverCopies } from '../documentSync'
import { DEFAULT_CONFIGS, DEFAULT_SYSTEM_PROMPTS, MOCK_DOCUMENTS } from '../defaults'
import { chapter, cookieJar, json, memoryIndexedDb, requestLines, settle, stubApi, type ApiCall } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'

/** The server after a successful sign-in as alice, whose last book is book-a. */
const aliceServer = (call: ApiCall): Response | undefined => {
  if (call.url === '/api/auth/login') return json({ username: 'alice', csrfToken: 'fresh' })
  if (call.url === '/api/auth/session') return json({ loggedIn: true, username: 'alice', csrfToken: 'fresh', lastActiveBookId: 'book-a' })
  if (call.url === '/api/books' && call.method === 'GET') return json([{ id: 'book-a', title: 'Book A', updatedAt: T }])
  if (call.url === '/api/books/book-a' && call.method === 'GET') {
    return json({
      bookTitle: 'Book A', activeDocumentId: 'a', updatedAt: T,
      documents: [{ id: 'a', title: 'Ch a', createdAt: T, updatedAt: T, revision: 4 }],
      versions: [], messages: []
    })
  }
  if (call.url === '/api/books/book-a/documents/a' && call.method === 'GET') return json({ content: '<p>from the server</p>', revision: 4 })
  return undefined
}

let idb: ReturnType<typeof memoryIndexedDb>
let jar: ReturnType<typeof cookieJar>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.spyOn(console, 'info').mockImplementation(() => {})
  window.localStorage.clear()
  serverCopies.clear()
  idb = memoryIndexedDb()
  jar = cookieJar()
  // The local bootstrap is not what these tests are about.
  setIsInitialized(true)
  useAppStore.setState({
    user: null,
    csrfToken: 'anon',
    activeBookId: 'default',
    bookTitle: 'Untitled Book',
    availableBooks: [],
    documents: MOCK_DOCUMENTS,
    activeDocumentId: 'doc-1',
    versions: [],
    messages: [],
    serverSaveStatus: 'local-only',
    syncNotice: null
  })
})

afterEach(() => {
  setIsInitialized(false)
  useAppStore.setState({ user: null })
  jar.restore()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('login', () => {
  it('posts the credentials, then loads the account’s last book', async () => {
    const calls = stubApi(aliceServer)

    await useAppStore.getState().login('alice', 'pw')

    expect(calls[0]).toMatchObject({
      method: 'POST', url: '/api/auth/login',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'anon' },
      body: { username: 'alice', password: 'pw' }
    })
    const lines = requestLines(calls)
    expect(lines).toContain('GET /api/auth/session')
    expect(lines).toContain('GET /api/books/book-a')
    expect(lines).toContain('GET /api/books')

    const s = useAppStore.getState()
    expect(s.user).toEqual({ username: 'alice' })
    expect(s.csrfToken).toBe('fresh')
    expect(s.activeBookId).toBe('book-a')
    expect(s.bookTitle).toBe('Book A')
    expect(s.documents).toHaveLength(1)
    expect(s.documents[0]).toMatchObject({ id: 'a', content: '<p>from the server</p>', contentLoaded: true, revision: 4 })
    expect(s.availableBooks.map(b => b.id)).toEqual(['book-a'])
    expect(getCachedWorkspaceOwner()).toBe('alice')

    // Loading the book counts as a change to save: the status settles once
    // the save that follows has run.
    await vi.advanceTimersByTimeAsync(15_000)
    await settle()
    expect(useAppStore.getState().serverSaveStatus).toBe('saved')
    expect(useAppStore.getState().documents[0]).toMatchObject({ id: 'a', content: '<p>from the server</p>', revision: 4 })
  })

  it('takes the token the login answer carries, and keeps the one it had when it carries none', async () => {
    // The session read that follows would replace it; here it is unreachable.
    stubApi(call => call.url === '/api/auth/login' ? json({ username: 'alice', csrfToken: 'from-login' }) : json({}, 500))
    await useAppStore.getState().login('alice', 'pw')
    expect(useAppStore.getState().user).toEqual({ username: 'alice' })
    expect(useAppStore.getState().csrfToken).toBe('from-login')

    useAppStore.setState({ user: null, csrfToken: 'anon' })
    stubApi(call => call.url === '/api/auth/login' ? json({ username: 'alice' }) : json({}, 500))
    await useAppStore.getState().login('alice', 'pw')
    expect(useAppStore.getState().csrfToken).toBe('anon')
  })

  it('drops another account’s workspace before anything syncs', async () => {
    setCachedWorkspaceOwner('second-user')
    ls.setItem('web_canvas_active_book_id', 'book-theirs')
    ls.setItem('web_canvas_book_title', 'theirs')
    useAppStore.setState({
      activeBookId: 'book-theirs',
      bookTitle: 'theirs',
      documents: [chapter('theirs', { content: '<p>their unsaved text</p>', unsynced: true, revision: 2 })],
      activeDocumentId: 'theirs',
      versions: [{ id: 'ver-theirs', documentId: 'theirs', bookId: 'book-theirs', timestamp: T, title: 'snapshot', content: '<p>their older text</p>' }],
      messages: [{ id: 'm1', role: 'user', content: 'their question', timestamp: T }]
    })
    const pendingSave = vi.fn()
    schedulePendingSave(pendingSave, 3000)
    const calls = stubApi(aliceServer)

    await useAppStore.getState().login('alice', 'pw')
    await settle()
    await vi.advanceTimersByTimeAsync(15_000)
    await settle()

    // The save queued for the previous account never ran.
    expect(pendingSave).not.toHaveBeenCalled()
    // Nothing of theirs was sent anywhere, and nothing went to their book.
    expect(calls.some(c => c.url.includes('book-theirs'))).toBe(false)
    expect(calls.some(c => JSON.stringify(c.body ?? {}).includes('their'))).toBe(false)
    // The browser cache is gone and now belongs to alice.
    expect(idb.removed).toEqual(expect.arrayContaining(['web_canvas_documents', 'web_canvas_versions']))
    expect(getCachedWorkspaceOwner()).toBe('alice')

    const s = useAppStore.getState()
    expect(s.activeBookId).toBe('book-a')
    expect(s.documents.map(d => d.id)).toEqual(['a'])
    expect(s.versions).toEqual([])
    expect(s.messages).toEqual([])
    expect(ls.getItem('web_canvas_active_book_id')).toBe('book-a')
  })

  it('keeps the same account’s unsaved chapter across a new sign-in', async () => {
    setCachedWorkspaceOwner('alice')
    ls.setItem('web_canvas_active_book_id', 'book-a')
    useAppStore.setState({
      activeBookId: 'book-a',
      documents: [chapter('a', { content: '<p>typed before the session ended</p>', unsynced: true, revision: 3 })],
      activeDocumentId: 'a'
    })
    const calls = stubApi(aliceServer)

    await useAppStore.getState().login('alice', 'pw')

    expect(idb.removed).toEqual([])
    expect(useAppStore.getState().documents[0]).toMatchObject({
      id: 'a', content: '<p>typed before the session ended</p>', unsynced: true, revision: 3
    })
    // The server's copy is not loaded over it.
    expect(requestLines(calls)).not.toContain('GET /api/books/book-a/documents/a')
  })

  describe('when the server refuses', () => {
    const refused = async (res: Response): Promise<string> => {
      stubApi(() => res)
      try {
        await useAppStore.getState().login('alice', 'wrong')
      } catch (e) {
        return (e as Error).message
      }
      throw new Error('login resolved')
    }

    it('reports the server’s own message: `error`, else `detail`', async () => {
      expect(await refused(json({ error: 'Invalid username or password.' }, 401))).toBe('Invalid username or password.')
      expect(await refused(json({ detail: 'Too many attempts.' }, 429))).toBe('Too many attempts.')
      expect(await refused(json({ error: 'first', detail: 'second' }, 400))).toBe('first')
    })

    it('falls back to "Login failed." for JSON without a message', async () => {
      expect(await refused(json({}, 401))).toBe('Login failed.')
    })

    it('shows a short plain-text answer as it is, trimmed', async () => {
      expect(await refused(new Response('  gateway timed out \n', { status: 502 }))).toBe('gateway timed out')
    })

    it('names the status for an empty, long or unreadable answer', async () => {
      expect(await refused(new Response('', { status: 500 }))).toBe('Server error: HTTP 500')
      expect(await refused(new Response('x'.repeat(200), { status: 502 }))).toBe('Server error: HTTP 502')
      expect(await refused(new Response('<not json', { status: 503, headers: { 'content-type': 'application/json' } }))).toBe('Server error: HTTP 503')
    })

    it('signs nobody in and asks for nothing else', async () => {
      const calls = stubApi(() => json({ error: 'no' }, 401))
      await expect(useAppStore.getState().login('alice', 'wrong')).rejects.toThrow('no')
      expect(requestLines(calls)).toEqual(['POST /api/auth/login'])
      expect(useAppStore.getState().user).toBeNull()
      expect(useAppStore.getState().csrfToken).toBe('anon')
      expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
    })
  })
})

describe('register', () => {
  it('posts the credentials and signs nobody in', async () => {
    const calls = stubApi(() => json({ success: true }))
    await useAppStore.getState().register('alice', 'pw')
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({
      method: 'POST', url: '/api/auth/register',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'anon' },
      body: { username: 'alice', password: 'pw' }
    })
    expect(useAppStore.getState().user).toBeNull()
  })

  it('reports a refusal the way login does, with its own fallback', async () => {
    const refused = async (res: Response): Promise<string> => {
      stubApi(() => res)
      try {
        await useAppStore.getState().register('alice', 'pw')
      } catch (e) {
        return (e as Error).message
      }
      throw new Error('register resolved')
    }
    expect(await refused(json({ error: 'Username already exists.' }, 409))).toBe('Username already exists.')
    expect(await refused(json({ detail: 'Registration is closed.' }, 403))).toBe('Registration is closed.')
    expect(await refused(json({ error: 'first', detail: 'second' }, 400))).toBe('first')
    expect(await refused(json({}, 400))).toBe('Registration failed.')
    expect(await refused(new Response(' try again later ', { status: 503 }))).toBe('try again later')
    expect(await refused(new Response('', { status: 500 }))).toBe('Server error: HTTP 500')
    expect(await refused(new Response('x'.repeat(200), { status: 502 }))).toBe('Server error: HTTP 502')
    expect(await refused(new Response('<not json', { status: 503, headers: { 'content-type': 'application/json' } }))).toBe('Server error: HTTP 503')
  })
})

describe('logout', () => {
  const signedIn = () => {
    setCachedWorkspaceOwner('alice')
    for (const key of [
      'web_canvas_system_prompts_backup', 'web_canvas_providers_backup', 'web_canvas_theme', 'web_canvas_sidebar_open',
      'web_canvas_debug_mode', 'web_canvas_review_edits_default', 'web_canvas_active_provider',
      'web_canvas_active_book_id', 'web_canvas_active_document_id', 'web_canvas_book_title'
    ]) ls.setItem(key, 'x')
    ls.setItem('web_canvas_language', 'zh')
    for (const name of ['theme', 'sidebar_open', 'debug_mode', 'active_provider', 'system_prompts', 'providers']) {
      jar.cookies.set(`__Secure-web_canvas_${name}`, 'x')
    }
    useAppStore.setState({
      user: { username: 'alice' },
      csrfToken: 'tok',
      activeBookId: 'book-a',
      availableBooks: [{ id: 'book-a', title: 'Book A', updatedAt: T }],
      documents: [chapter('a')],
      activeDocumentId: 'a',
      versions: [{ id: 'ver-1', documentId: 'a', bookId: 'book-a', timestamp: T, title: 'snapshot', content: '<p>a</p>' }],
      messages: [{ id: 'm1', role: 'user', content: 'a question', timestamp: T }],
      customSystemPrompts: [{ id: 'prompt-mine', name: 'mine', content: 'my own preset' }],
      activeSystemPromptId: 'prompt-mine',
      providerConfigs: { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: 'a-key' } },
      activeProvider: 'grok',
      theme: 'light',
      isSidebarOpen: false,
      debugMode: true
    })
    // Setting the workspace up is itself a change the auto-save would pick up.
    clearPendingSave()
    useAppStore.setState({ serverSaveStatus: 'saved' })
  }

  it('tells the server, then leaves nothing of the account in the browser', async () => {
    signedIn()
    const calls = stubApi(() => undefined)

    await useAppStore.getState().logout()

    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({ method: 'POST', url: '/api/auth/logout', headers: { 'X-CSRF-Token': 'tok' } })

    // The local cache, its owner and every per-account key.
    expect(idb.removed).toEqual(expect.arrayContaining(['web_canvas_documents', 'web_canvas_versions']))
    expect(getCachedWorkspaceOwner()).toBeNull()
    for (const key of [
      'web_canvas_system_prompts_backup', 'web_canvas_providers_backup', 'web_canvas_theme', 'web_canvas_sidebar_open',
      'web_canvas_debug_mode', 'web_canvas_review_edits_default', 'web_canvas_active_provider',
      'web_canvas_active_book_id', 'web_canvas_active_document_id', 'web_canvas_book_title'
    ]) expect({ key, value: ls.getItem(key) }).toEqual({ key, value: null })
    // The interface language is the browser's, not the account's.
    expect(ls.getItem('web_canvas_language')).toBe('zh')
    expect([...jar.cookies.keys()]).toEqual([])

    const s = useAppStore.getState()
    expect(s.user).toBeNull()
    expect(s.activeBookId).toBe('default')
    expect(s.availableBooks).toEqual([])
    expect(s.customSystemPrompts).toBe(DEFAULT_SYSTEM_PROMPTS)
    expect(s.activeSystemPromptId).toBe('prompt-none')
    expect(s.providerConfigs).toBe(DEFAULT_CONFIGS)
    expect(s.activeProvider).toBe('gemini')
    expect(s.theme).toBe('dark')
    expect(s.isSidebarOpen).toBe(true)
    expect(s.debugMode).toBe(false)
    expect(s.documents).toBe(MOCK_DOCUMENTS)
    expect(s.activeDocumentId).toBe('doc-1')
    expect(s.versions).toEqual([])
    expect(s.messages.map(m => m.id)).toEqual(['welcome'])
    // With auto-save on, a signed-out store shows as local.
    expect(s.serverSaveStatus).toBe('local-only')
  })

  it('saves nothing afterwards', async () => {
    signedIn()
    const pendingSave = vi.fn()
    schedulePendingSave(pendingSave, 3000)
    const calls = stubApi(() => undefined)

    await useAppStore.getState().logout()
    await vi.advanceTimersByTimeAsync(15_000)
    await settle()

    expect(pendingSave).not.toHaveBeenCalled()
    expect(requestLines(calls)).toEqual(['POST /api/auth/logout'])
  })

  it('finishes a save that was under way before it signs out', async () => {
    signedIn()
    useAppStore.setState({
      documents: [chapter('a', { content: '<p>edited</p>', unsynced: true, revision: 1 })],
      serverSaveStatus: 'saving'
    })
    const calls = stubApi(call => call.url.includes('/documents/') ? json({ success: true, revision: 2, updatedAt: T }) : undefined)

    await useAppStore.getState().logout()

    const lines = requestLines(calls)
    expect(lines).toContain('PUT /api/books/book-a/documents/a')
    expect(lines.at(-1)).toBe('POST /api/auth/logout')
    expect(lines.indexOf('PUT /api/books/book-a/documents/a')).toBeLessThan(lines.indexOf('POST /api/auth/logout'))
    expect(useAppStore.getState().user).toBeNull()
  })

  it('signs out locally even when the server cannot be reached', async () => {
    signedIn()
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))

    await useAppStore.getState().logout()

    expect(useAppStore.getState().user).toBeNull()
    expect(useAppStore.getState().documents).toBe(MOCK_DOCUMENTS)
    expect(getCachedWorkspaceOwner()).toBeNull()
  })
})

describe('resetWorkspaceForUser', () => {
  const workspace = () => {
    ls.setItem('web_canvas_active_book_id', 'book-a')
    useAppStore.setState({
      activeBookId: 'book-a',
      bookTitle: 'Book A',
      availableBooks: [{ id: 'book-a', title: 'Book A', updatedAt: T }],
      documents: [chapter('a')],
      activeDocumentId: 'a',
      versions: [{ id: 'ver-1', documentId: 'a', bookId: 'book-a', timestamp: T, title: 'snapshot', content: '<p>a</p>' }],
      messages: [{ id: 'm1', role: 'user', content: 'a question', timestamp: T }],
      lastSeenServerUpdatedAt: T,
      serverSaveStatus: 'failed'
    })
  }

  it('keeps the cache for the account that owns it', async () => {
    setCachedWorkspaceOwner('alice')
    workspace()
    await useAppStore.getState().resetWorkspaceForUser('alice')
    expect(idb.removed).toEqual([])
    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['a'])
    expect(useAppStore.getState().activeBookId).toBe('book-a')
    expect(ls.getItem('web_canvas_active_book_id')).toBe('book-a')
  })

  it.each([
    ['another account', 'second-user'],
    ['no recorded owner', null]
  ])('starts from an empty workspace when the cache has %s', async (_label, owner) => {
    setCachedWorkspaceOwner(owner)
    workspace()
    const pendingSave = vi.fn()
    schedulePendingSave(pendingSave, 3000)

    await useAppStore.getState().resetWorkspaceForUser('alice')
    await vi.advanceTimersByTimeAsync(15_000)

    // A save queued for the previous workspace does not run.
    expect(pendingSave).not.toHaveBeenCalled()
    expect(idb.removed).toEqual(expect.arrayContaining(['web_canvas_documents', 'web_canvas_versions']))
    expect(ls.getItem('web_canvas_active_book_id')).toBeNull()
    expect(getCachedWorkspaceOwner()).toBe('alice')
    const s = useAppStore.getState()
    expect(s.documents).toBe(MOCK_DOCUMENTS)
    expect(s.activeDocumentId).toBe(MOCK_DOCUMENTS[0].id)
    expect(s.versions).toEqual([])
    expect(s.messages).toEqual([])
    expect(s.bookTitle).toBe('Untitled Book')
    expect(s.activeBookId).toBe('default')
    expect(s.availableBooks).toEqual([])
    expect(s.lastSeenServerUpdatedAt).toBeNull()
  })
})
