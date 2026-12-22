import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'

/**
 * A chapter added from the sidebar goes right after the open one, not at the
 * end of the book. The server's create appends, so the order follows in a
 * reorder request — sent only once the create has landed, or the server
 * would not know the new id yet.
 */
const doc = (id: string) => ({
  id, title: id, content: '<p>x</p>', contentLoaded: true,
  createdAt: '2026-11-01T00:00:00Z', updatedAt: '2026-11-01T00:00:00Z'
})

describe('addDocument placement', () => {
  let calls: Array<{ url: string; method: string; body: { documentIds?: string[] } }>

  beforeEach(() => {
    calls = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, method: init?.method || 'GET', body: JSON.parse(String(init?.body || '{}')) })
      return new Response(JSON.stringify({ revision: 1 }), { status: 200 })
    }))
    useAppStore.setState({
      user: { username: 'alice' }, activeBookId: 'book-t', csrfToken: 'tok',
      documents: [doc('doc-a'), doc('doc-b'), doc('doc-c')], activeDocumentId: 'doc-a'
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  const ids = () => useAppStore.getState().documents.map(d => d.id)

  it('puts the new chapter after the named one and sends the order after the create', async () => {
    const id = useAppStore.getState().addDocument('New', undefined, { afterId: 'doc-a' })
    expect(ids()).toEqual(['doc-a', id, 'doc-b', 'doc-c'])
    expect(useAppStore.getState().activeDocumentId).toBe(id)
    await vi.waitFor(() => expect(calls.map(c => c.method)).toEqual(['POST', 'PUT']))
    expect(calls[1].url).toBe('/api/books/book-t/documents/reorder')
    expect(calls[1].body.documentIds).toEqual(['doc-a', id, 'doc-b', 'doc-c'])
  })

  it('after the last chapter, or with none named, appends and sends no reorder', async () => {
    const last = useAppStore.getState().addDocument('Last', undefined, { afterId: 'doc-c' })
    const plain = useAppStore.getState().addDocument('Plain')
    expect(ids()).toEqual(['doc-a', 'doc-b', 'doc-c', last, plain])
    await vi.waitFor(() => expect(calls.filter(c => c.method === 'POST')).toHaveLength(2))
    await new Promise(resolve => setTimeout(resolve, 10))
    expect(calls.some(c => c.method === 'PUT')).toBe(false)
  })

  it('a chapter that is gone appends', () => {
    const id = useAppStore.getState().addDocument('New', undefined, { afterId: 'doc-missing' })
    expect(ids()).toEqual(['doc-a', 'doc-b', 'doc-c', id])
  })
})
