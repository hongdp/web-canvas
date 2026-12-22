/**
 * Catching the open book up with the server (bookEvents.resyncBook): after a
 * structural event, or a reconnect that may have missed events. The chapter
 * list and order become the server's; a loaded chapter whose revision moved
 * is fetched again; a chapter holding an unsynced edit is never replaced.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { RESYNC_READ_TIMEOUT_MS, resyncBook } from '../bookEvents'
import { needsTextSync, recordServerCopy, serverCopies } from '../documentSync'
import { chapter, json, memoryIndexedDb, settle } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'

interface Meta { id: string; title?: string; revision?: number; pinned?: boolean }
const meta = ({ id, title = `Ch ${id}`, ...rest }: Meta) => ({ id, title, createdAt: T, updatedAt: T, ...rest })

/** The server: its chapter list, and the text it holds for the chapters a test names. */
function serve(list: Meta[], texts: Record<string, { title?: string; content: string; revision?: number }> = {}) {
  const requested: string[] = []
  const fetchFn = vi.fn(async (url: string) => {
    requested.push(String(url))
    if (url === '/api/books/book-1') return json({ bookTitle: 'Book A', documents: list.map(meta), versions: [], messages: [] })
    const id = String(url).split('/documents/')[1]
    return id && texts[id] ? json({ id, title: `Ch ${id}`, ...texts[id] }) : json({ error: 'not found' }, 404)
  }) as unknown as typeof fetch
  return { requested, fetchFn }
}

let idb: ReturnType<typeof memoryIndexedDb>

/** Put chapters in the store as the server's own copies, except the unsynced ones. */
function hold(documents: ReturnType<typeof chapter>[], activeDocumentId = documents[0]?.id ?? '') {
  useAppStore.setState({ documents, activeDocumentId })
  for (const d of documents) if (!d.unsynced && d.contentLoaded !== false) recordServerCopy(d.id, d)
}

beforeEach(() => {
  // An edit's debounced cache write must not fire after the test is over.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  vi.spyOn(console, 'error').mockImplementation(() => {})
  serverCopies.clear()
  idb = memoryIndexedDb()
  useAppStore.setState({ user: { username: 'alice' }, csrfToken: 'tok', activeBookId: 'book-1', versions: [], syncNotice: null })
})

afterEach(() => {
  useAppStore.setState({ user: null })
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('resyncBook', () => {
  it('asks for the book once and changes nothing when the tab is already current', async () => {
    const a = chapter('a', { revision: 2 })
    const b = chapter('b', { content: '', contentLoaded: false, revision: 1 })
    hold([a, b])
    const { requested, fetchFn } = serve([{ id: 'a', revision: 2 }, { id: 'b', revision: 1 }])

    await resyncBook({ bookId: 'book-1', fetchFn })

    expect(requested).toEqual(['/api/books/book-1'])
    const docs = useAppStore.getState().documents
    expect(docs[0]).toBe(a)
    expect(docs[1]).toBe(b)
    expect(useAppStore.getState().activeDocumentId).toBe('a')
  })

  it('takes the server’s chapter list and order: new chapters as stubs, gone ones dropped', async () => {
    const a = chapter('a', { revision: 1 })
    hold([a, chapter('gone', { revision: 1 }), chapter('b', { revision: 1 })])
    const { requested, fetchFn } = serve([{ id: 'b', revision: 1 }, { id: 'n', title: 'Chapter 2', revision: 7, pinned: true }, { id: 'a', revision: 1 }])

    await resyncBook({ bookId: 'book-1', fetchFn })

    const docs = useAppStore.getState().documents
    expect(docs.map(d => d.id)).toEqual(['b', 'n', 'a'])
    expect(docs[1]).toMatchObject({
      id: 'n', title: 'Chapter 2', content: '', contentLoaded: false, createdAt: T, updatedAt: T, revision: 7, pinned: true
    })
    expect(docs[2]).toBe(a)
    // No chapter text was needed for that.
    expect(requested).toEqual(['/api/books/book-1'])
    expect(idb.records.get('web_canvas_doc:n')).toMatchObject({ id: 'n', contentLoaded: false })
  })

  it('fetches again a loaded chapter whose revision moved, and holds it as the server’s copy', async () => {
    hold([chapter('a', { revision: 1 }), chapter('b', { revision: 1 })])
    const { requested, fetchFn } = serve(
      [{ id: 'a', revision: 3 }, { id: 'b', revision: 1 }],
      { a: { title: 'Ch a: Renamed', content: '<p>one<br>two<br>three</p>', revision: 3 } }
    )

    await resyncBook({ bookId: 'book-1', fetchFn })

    expect(requested).toEqual(['/api/books/book-1', '/api/books/book-1/documents/a'])
    const [a, b] = useAppStore.getState().documents
    expect(a).toMatchObject({
      title: 'Ch a: Renamed', content: '<p>one</p><p>two</p><p>three</p>', revision: 3, contentLoaded: true, unsynced: false
    })
    expect(needsTextSync(a)).toBe(false)
    expect(b).toMatchObject({ content: '<p>b</p>', revision: 1 })
  })

  it('keeps the chapter as it is when that fetch is refused', async () => {
    hold([chapter('a', { revision: 1 })])
    const { requested, fetchFn } = serve([{ id: 'a', revision: 3 }])
    await resyncBook({ bookId: 'book-1', fetchFn })
    expect(requested).toEqual(['/api/books/book-1', '/api/books/book-1/documents/a'])
    expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>a</p>', revision: 1 })
  })

  it('moves an unloaded chapter’s title and revision without fetching its text', async () => {
    hold([chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1 })])
    const { requested, fetchFn } = serve([{ id: 'a', revision: 1 }, { id: 'b', title: 'Ch b: Renamed', revision: 4 }])

    await resyncBook({ bookId: 'book-1', fetchFn })

    expect(requested).toEqual(['/api/books/book-1'])
    expect(useAppStore.getState().documents[1]).toMatchObject({ title: 'Ch b: Renamed', revision: 4, content: '', contentLoaded: false })
  })

  it('leaves a chapter alone when the server’s list carries no revision for it', async () => {
    const a = chapter('a', { revision: 1 })
    hold([a])
    const { requested, fetchFn } = serve([{ id: 'a', title: 'Ch a: Renamed' }])
    await resyncBook({ bookId: 'book-1', fetchFn })
    expect(requested).toEqual(['/api/books/book-1'])
    expect(useAppStore.getState().documents[0]).toBe(a)
  })

  it('takes a pin set or cleared elsewhere, on loaded and unloaded chapters alike', async () => {
    hold([chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1, pinned: true })])
    const { requested, fetchFn } = serve([{ id: 'a', revision: 1, pinned: true }, { id: 'b', revision: 1 }])

    await resyncBook({ bookId: 'book-1', fetchFn })

    expect(requested).toEqual(['/api/books/book-1'])
    const [a, b] = useAppStore.getState().documents
    expect(a).toMatchObject({ pinned: true, content: '<p>a</p>', revision: 1 })
    expect(b).toMatchObject({ pinned: false, contentLoaded: false })
  })

  describe('a chapter with an unsynced edit', () => {
    it('keeps its text and base revision even though the server’s copy moved', async () => {
      hold([chapter('a', { content: '<p>typing</p>', unsynced: true, revision: 1 })])
      const { requested, fetchFn } = serve([{ id: 'a', revision: 3 }], { a: { content: '<p>from elsewhere</p>', revision: 3 } })

      await resyncBook({ bookId: 'book-1', fetchFn })

      expect(requested).toEqual(['/api/books/book-1'])
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>typing</p>', unsynced: true, revision: 1 })
    })

    it('is kept, after the server’s chapters, when the server does not list it', async () => {
      hold([chapter('offline', { unsynced: true }), chapter('a', { revision: 1 })], 'offline')
      const { fetchFn } = serve([{ id: 'a', revision: 1 }])

      await resyncBook({ bookId: 'book-1', fetchFn })

      expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['a', 'offline'])
      expect(useAppStore.getState().activeDocumentId).toBe('offline')
    })

    it('is not replaced by a fetch that was already out when the edit was typed', async () => {
      hold([chapter('a', { revision: 1 })])
      const fetchFn = vi.fn(async (url: string) => {
        if (url === '/api/books/book-1') return json({ documents: [meta({ id: 'a', revision: 2 })] })
        useAppStore.getState().updateDocument('a', { content: '<p>typed meanwhile</p>' })
        return json({ id: 'a', title: 'Ch a', content: '<p>from elsewhere</p>', revision: 2 })
      }) as unknown as typeof fetch

      await resyncBook({ bookId: 'book-1', fetchFn })

      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>typed meanwhile</p>', unsynced: true, revision: 1 })
    })
  })

  it('opens the first chapter when the open one is gone', async () => {
    hold([chapter('a', { revision: 1 }), chapter('b', { revision: 1 }), chapter('c', { revision: 1 })], 'b')
    const { fetchFn } = serve([{ id: 'c', revision: 1 }, { id: 'a', revision: 1 }])
    await resyncBook({ bookId: 'book-1', fetchFn })
    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['c', 'a'])
    expect(useAppStore.getState().activeDocumentId).toBe('c')
  })

  describe('does nothing', () => {
    const unchanged = async (fetchFn: typeof fetch, bookId = 'book-1') => {
      const docs = [chapter('a', { revision: 1 })]
      hold(docs)
      await resyncBook({ bookId, fetchFn })
      expect(useAppStore.getState().documents).toBe(docs)
    }

    it('when the book cannot be read', async () => {
      await unchanged(vi.fn(async () => json({ error: 'no' }, 500)) as unknown as typeof fetch)
    })

    it('when the answer has no chapter list', async () => {
      await unchanged(vi.fn(async () => json({ bookTitle: 'Book A' })) as unknown as typeof fetch)
    })

    it('when another book was opened before the answer arrived', async () => {
      const fetchFn = vi.fn(async () => {
        useAppStore.setState({ activeBookId: 'book-2' })
        return json({ documents: [meta({ id: 'x', revision: 1 })] })
      }) as unknown as typeof fetch
      await unchanged(fetchFn)
    })
  })

  it('uses the global fetch when none is passed', async () => {
    hold([chapter('a', { revision: 1 })])
    const requested: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      requested.push(String(url))
      return json({ documents: [meta({ id: 'a', revision: 1 }), meta({ id: 'n', revision: 1 })] })
    }))
    try {
      await resyncBook({ bookId: 'book-1' })
    } finally {
      vi.unstubAllGlobals()
    }
    expect(requested).toEqual(['/api/books/book-1'])
    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['a', 'n'])
  })

  // A run that creates or moves N chapters raises N events, each asking for a
  // resync: they share one read of the book and one more after it.
  describe('asked for again while one is under way', () => {
    /** A server that answers a read only when released, with the list as it was when the read arrived. */
    function heldServer(initial: Meta[]) {
      const server = { list: initial, reads: 0 }
      const waiting: Array<() => void> = []
      const fetchFn = vi.fn(async () => {
        server.reads += 1
        const answer = json({ documents: server.list.map(meta) })
        await new Promise<void>(resolve => waiting.push(resolve))
        return answer
      }) as unknown as typeof fetch
      return { server, fetchFn, release: () => waiting.shift()?.() }
    }
    const ids = () => useAppStore.getState().documents.map(d => d.id)

    it('a burst of requests reads the book twice, and ends on what the server held last', async () => {
      hold([chapter('a', { revision: 1 })])
      const { server, fetchFn, release } = heldServer([{ id: 'a', revision: 1 }, { id: 'n1', revision: 1 }])

      const first = resyncBook({ bookId: 'book-1', fetchFn })
      // Two more chapters are created while the first read is out.
      server.list = [...server.list, { id: 'n2', revision: 1 }]
      const second = resyncBook({ bookId: 'book-1', fetchFn })
      server.list = [...server.list, { id: 'n3', revision: 1 }]
      const third = resyncBook({ bookId: 'book-1', fetchFn })
      let laterDone = false
      void Promise.all([second, third]).then(() => { laterDone = true })
      expect(server.reads).toBe(1)

      // The first read answers with the list from before those chapters.
      release()
      await settle()
      expect(ids()).toEqual(['a', 'n1'])
      // One more read is made for the requests that came meanwhile, and they wait for it.
      expect(server.reads).toBe(2)
      expect(laterDone).toBe(false)

      release()
      await Promise.all([first, second, third])
      expect(server.reads).toBe(2)
      expect(ids()).toEqual(['a', 'n1', 'n2', 'n3'])
    })

    it('a request made during the second read gets a read of its own after it', async () => {
      hold([chapter('a', { revision: 1 })])
      const { server, fetchFn, release } = heldServer([{ id: 'a', revision: 1 }])

      const first = resyncBook({ bookId: 'book-1', fetchFn })
      const second = resyncBook({ bookId: 'book-1', fetchFn })
      release()
      await settle()
      expect(server.reads).toBe(2)
      server.list = [...server.list, { id: 'n', revision: 1 }]
      const third = resyncBook({ bookId: 'book-1', fetchFn })
      release()
      await settle()
      expect(server.reads).toBe(3)
      release()
      await Promise.all([first, second, third])
      expect(ids()).toEqual(['a', 'n'])
    })

    it('the read that follows is made the way the latest request asked', async () => {
      hold([chapter('a', { revision: 1 })])
      const held = heldServer([{ id: 'a', revision: 1 }])
      const { requested, fetchFn: latest } = serve([{ id: 'a', revision: 1 }, { id: 'n', revision: 1 }])

      const first = resyncBook({ bookId: 'book-1', fetchFn: held.fetchFn })
      const second = resyncBook({ bookId: 'book-1', fetchFn: latest })
      held.release()
      await Promise.all([first, second])

      expect(held.server.reads).toBe(1)
      expect(requested).toEqual(['/api/books/book-1'])
      expect(ids()).toEqual(['a', 'n'])
    })

    it('a read that fails still lets the one asked for meanwhile run', async () => {
      hold([chapter('a', { revision: 1 })])
      let fail: (e: Error) => void = () => {}
      const failing = vi.fn(() => new Promise<Response>((_resolve, reject) => { fail = reject })) as unknown as typeof fetch
      const { fetchFn: working } = serve([{ id: 'a', revision: 1 }, { id: 'n', revision: 1 }])

      const first = resyncBook({ bookId: 'book-1', fetchFn: failing })
      const second = resyncBook({ bookId: 'book-1', fetchFn: working })
      fail(new TypeError('network down'))
      await Promise.all([first, second])

      expect(ids()).toEqual(['a', 'n'])
    })

    it('a read that never answers is given up after the time limit, and the one asked for meanwhile runs', async () => {
      hold([chapter('a', { revision: 1 })])
      // A half-open connection: the request settles only when it is aborted.
      const hung = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
      })) as unknown as typeof fetch
      const { requested, fetchFn: working } = serve([{ id: 'a', revision: 1 }, { id: 'n', revision: 1 }])

      const first = resyncBook({ bookId: 'book-1', fetchFn: hung })
      const second = resyncBook({ bookId: 'book-1', fetchFn: working })
      let done = false
      void Promise.all([first, second]).then(() => { done = true })

      await vi.advanceTimersByTimeAsync(RESYNC_READ_TIMEOUT_MS - 1)
      expect(done).toBe(false)
      expect(requested).toEqual([])

      await vi.advanceTimersByTimeAsync(1)
      await Promise.all([first, second])
      expect(requested).toEqual(['/api/books/book-1'])
      expect(ids()).toEqual(['a', 'n'])
    })

    it('a chapter read that never answers does not hold the resync either', async () => {
      hold([chapter('a', { revision: 1 })])
      const fetchFn = vi.fn((url: string, init?: RequestInit) => url === '/api/books/book-1'
        ? Promise.resolve(json({ documents: [meta({ id: 'a', revision: 2 })] }))
        : new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
        })) as unknown as typeof fetch

      const pass = resyncBook({ bookId: 'book-1', fetchFn })
      const outcome = pass.then(() => 'resolved', () => 'rejected')
      await vi.advanceTimersByTimeAsync(RESYNC_READ_TIMEOUT_MS)
      expect(await outcome).toBe('rejected')
      // The chapter stays as it was; the next resync is not held.
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>a</p>', revision: 1 })
      const { requested, fetchFn: working } = serve([{ id: 'a', revision: 1 }])
      await resyncBook({ bookId: 'book-1', fetchFn: working })
      expect(requested).toEqual(['/api/books/book-1'])
    })

    it('another book is read on its own', async () => {
      hold([chapter('a', { revision: 1 })])
      const held = heldServer([{ id: 'a', revision: 1 }])
      const other = vi.fn(async () => json({ documents: [meta({ id: 'x', revision: 1 })] })) as unknown as typeof fetch

      const first = resyncBook({ bookId: 'book-1', fetchFn: held.fetchFn })
      await resyncBook({ bookId: 'book-2', fetchFn: other })
      expect(other).toHaveBeenCalledTimes(1)
      held.release()
      await first
      // book-2 is not the open book: its list is not applied.
      expect(ids()).toEqual(['a'])
    })
  })

  it('a read that fails rejects, and does not block the next resync', async () => {
    hold([chapter('a', { revision: 1 })])
    const failing = vi.fn(async () => { throw new TypeError('network down') }) as unknown as typeof fetch
    await expect(resyncBook({ bookId: 'book-1', fetchFn: failing })).rejects.toThrow('network down')

    const { requested, fetchFn } = serve([{ id: 'a', revision: 1 }, { id: 'n', revision: 1 }])
    await resyncBook({ bookId: 'book-1', fetchFn })
    expect(requested).toEqual(['/api/books/book-1'])
    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['a', 'n'])
  })
})
