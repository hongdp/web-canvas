/**
 * Version snapshots (slices/versionsSlice): the exact requests, what is kept
 * locally, and the shape of a restore. The reasons the history exists, and
 * its per-book cap, are in versionsSlice.test.ts.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { applyBookEvent } from '../bookEvents'
import { mergeServerChapters } from '../documentSync'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'
const NOW = new Date('2026-11-02T08:00:00Z')

const snapshot = (id: string, extra: Record<string, unknown> = {}) => ({
  id, documentId: 'a', bookId: 'book-1', timestamp: T, title: 'snapshot', content: '<p>older a</p>', ...extra
})

let idb: ReturnType<typeof memoryIndexedDb>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.setSystemTime(NOW)
  vi.spyOn(console, 'error').mockImplementation(() => {})
  idb = memoryIndexedDb()
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-1',
    documents: [chapter('a', { revision: 1 }), chapter('b', { revision: 1 })],
    activeDocumentId: 'a',
    versions: []
  })
})

afterEach(() => {
  useAppStore.setState({ user: null, versions: [] })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('createVersionSnapshot', () => {
  it('snapshots the open chapter, keeps it locally and posts it', () => {
    const calls = stubApi(() => undefined)

    useAppStore.getState().createVersionSnapshot()

    const [version] = useAppStore.getState().versions
    expect(version.id).toMatch(new RegExp(`^ver-${NOW.getTime()}-[a-z0-9]{1,4}$`))
    expect(version).toMatchObject({ documentId: 'a', bookId: 'book-1', timestamp: NOW.toISOString(), content: '<p>a</p>' })
    expect(version.title).toBe('Manual Snapshot')
    expect(idb.records.get('web_canvas_versions')).toEqual([version])

    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({
      method: 'POST', url: '/api/books/book-1/versions',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok' }
    })
    // The book is in the address, not in the body.
    expect(calls[0].body).toEqual({
      id: version.id, documentId: 'a', title: version.title, timestamp: NOW.toISOString(), content: '<p>a</p>'
    })
    expect(Object.keys(calls[0].body ?? {})).toEqual(['id', 'documentId', 'title', 'timestamp', 'content'])
  })

  it('snapshots a named chapter that is not the open one', () => {
    const calls = stubApi(() => undefined)
    useAppStore.getState().createVersionSnapshot('before the rewrite', 'b')
    expect(useAppStore.getState().versions[0]).toMatchObject({ documentId: 'b', title: 'before the rewrite', content: '<p>b</p>' })
    expect(calls[0].body).toMatchObject({ documentId: 'b', content: '<p>b</p>' })
    expect(useAppStore.getState().activeDocumentId).toBe('a')
  })

  it('puts the newest first', () => {
    stubApi(() => undefined)
    useAppStore.setState({ versions: [snapshot('ver-old')] })
    useAppStore.getState().createVersionSnapshot('newer')
    expect(useAppStore.getState().versions.map(v => v.title)).toEqual(['newer', 'snapshot'])
  })

  it('stays local when nobody is signed in', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    useAppStore.getState().createVersionSnapshot('local')
    expect(useAppStore.getState().versions).toHaveLength(1)
    expect(idb.records.get('web_canvas_versions')).toHaveLength(1)
    expect(calls).toHaveLength(0)
  })

  it('files the snapshot under "default" when no book id is set', () => {
    const calls = stubApi(() => undefined)
    useAppStore.setState({ activeBookId: '' })
    useAppStore.getState().createVersionSnapshot()
    expect(useAppStore.getState().versions[0].bookId).toBe('default')
    expect(calls[0].url).toBe('/api/books/default/versions')
  })

  it('survives a request that cannot be sent', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    useAppStore.getState().createVersionSnapshot()
    await settle()
    expect(useAppStore.getState().versions).toHaveLength(1)
  })
})

describe('restoreVersion', () => {
  it('does nothing for a snapshot it does not have', async () => {
    const calls = stubApi(() => undefined)
    const before = useAppStore.getState()
    await useAppStore.getState().restoreVersion('ver-unknown')
    expect(useAppStore.getState().documents).toBe(before.documents)
    expect(useAppStore.getState().versions).toBe(before.versions)
    expect(calls).toHaveLength(0)
  })

  it('writes the snapshot’s text into its chapter and first snapshots what it replaces', async () => {
    const calls = stubApi(() => undefined)
    useAppStore.setState({ versions: [snapshot('ver-1')] })
    const before = useAppStore.getState().documents

    await useAppStore.getState().restoreVersion('ver-1')

    const s = useAppStore.getState()
    expect(s.documents[0]).toMatchObject({ id: 'a', title: 'Ch a', content: '<p>older a</p>', updatedAt: NOW.toISOString(), revision: 1 })
    // The other chapter is the same object as before.
    expect(s.documents[1]).toBe(before[1])
    expect(idb.records.get('web_canvas_doc:a')).toMatchObject({ content: '<p>older a</p>' })

    expect(s.versions.map(v => v.id)).toEqual([`ver-${NOW.getTime()}`, 'ver-1'])
    expect(s.versions[0]).toEqual({
      id: `ver-${NOW.getTime()}`, documentId: 'a', bookId: 'book-1', timestamp: NOW.toISOString(),
      title: 'Auto-save before restoring "snapshot"', content: '<p>a</p>'
    })
    expect(idb.records.get('web_canvas_versions')).toEqual(s.versions)

    // Only the snapshot of the replaced text goes to the server here.
    expect(requestLines(calls)).toEqual(['POST /api/books/book-1/versions'])
    expect(calls[0].body).toEqual({
      id: `ver-${NOW.getTime()}`, documentId: 'a', title: 'Auto-save before restoring "snapshot"',
      timestamp: NOW.toISOString(), content: '<p>a</p>'
    })
  })

  it('changes the chapter and the version list in one store update', async () => {
    stubApi(() => undefined)
    useAppStore.setState({ versions: [snapshot('ver-1')] })
    const updates: string[] = []
    const unsubscribe = useAppStore.subscribe((state, previous) => {
      const changed = [state.documents !== previous.documents && 'documents', state.versions !== previous.versions && 'versions'].filter(Boolean)
      if (changed.length > 0) updates.push(changed.join('+'))
    })
    try {
      await useAppStore.getState().restoreVersion('ver-1')
    } finally {
      unsubscribe()
    }
    expect(updates).toEqual(['documents+versions'])
  })

  // A restore is an edit the server has not seen: until its save lands it must
  // survive a reload and another tab's write, as a typed edit does.
  describe('leaves the chapter unsynced', () => {
    it('in the store and in the cache a reload reads', async () => {
      stubApi(() => undefined)
      useAppStore.setState({ versions: [snapshot('ver-1')] })

      await useAppStore.getState().restoreVersion('ver-1')

      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>older a</p>', unsynced: true, revision: 1 })
      expect(idb.records.get('web_canvas_doc:a')).toMatchObject({ content: '<p>older a</p>', unsynced: true })
      // The chapter it did not touch is not flagged.
      expect(useAppStore.getState().documents[1].unsynced).toBeUndefined()
    })

    it('so the next load of the book keeps the restored text over the server’s', async () => {
      stubApi(() => undefined)
      useAppStore.setState({ versions: [snapshot('ver-1')] })
      await useAppStore.getState().restoreVersion('ver-1')

      const serverList = [chapter('a', { content: '', contentLoaded: false, revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 1 })]
      const [kept] = mergeServerChapters(serverList, useAppStore.getState().documents)
      expect(kept).toMatchObject({ content: '<p>older a</p>', contentLoaded: true, unsynced: true, revision: 1 })
    })

    it('so another tab’s write arriving before the save does not replace it', async () => {
      stubApi(() => undefined)
      useAppStore.setState({ versions: [snapshot('ver-1')] })
      await useAppStore.getState().restoreVersion('ver-1')
      const fetchFn = vi.fn(async () => json({ id: 'a', title: 'Ch a', content: '<p>from the other tab</p>', revision: 2 })) as unknown as typeof fetch

      await applyBookEvent({ id: 1, type: 'document', kind: 'updated', documentId: 'a', revision: 2, clientId: 'other-tab' }, { bookId: 'book-1', fetchFn })

      expect(fetchFn).not.toHaveBeenCalled()
      expect(useAppStore.getState().documents[0]).toMatchObject({ content: '<p>older a</p>', unsynced: true, revision: 1 })
    })

    it('when only the restored heading renames it', async () => {
      stubApi(() => undefined)
      const text = '<h1>Chapter 2</h1><p>a</p>'
      useAppStore.setState({
        documents: [chapter('a', { title: 'Ch a', content: text, revision: 1 }), chapter('b', { revision: 1 })],
        versions: [snapshot('ver-1', { content: text })]
      })

      await useAppStore.getState().restoreVersion('ver-1')

      expect(useAppStore.getState().documents[0]).toMatchObject({ title: 'Chapter 2', content: text, unsynced: true })
    })

    it('but not when the restore changes nothing', async () => {
      stubApi(() => undefined)
      useAppStore.setState({ versions: [snapshot('ver-1', { content: '<p>a</p>' })] })

      await useAppStore.getState().restoreVersion('ver-1')

      const restored = useAppStore.getState().documents[0]
      expect(restored).toMatchObject({ title: 'Ch a', content: '<p>a</p>' })
      expect(restored.unsynced).toBeUndefined()
    })
  })

  it('fetches a metadata-only snapshot from the book it belongs to and keeps the text for next time', async () => {
    const calls = stubApi(call => call.method === 'GET' ? json({ content: '<p>from the server</p>' }) : undefined)
    useAppStore.setState({ versions: [snapshot('ver-1', { content: '', bookId: 'book-other' })] })

    await useAppStore.getState().restoreVersion('ver-1')

    expect(calls[0]).toMatchObject({ method: 'GET', url: '/api/books/book-other/versions/ver-1' })
    expect(useAppStore.getState().documents[0].content).toBe('<p>from the server</p>')
    expect(useAppStore.getState().versions.find(v => v.id === 'ver-1')?.content).toBe('<p>from the server</p>')
    // The snapshot of what was replaced belongs to the open book.
    expect(requestLines(calls)).toEqual(['GET /api/books/book-other/versions/ver-1', 'POST /api/books/book-1/versions'])
  })

  it('refuses when the snapshot’s text cannot be fetched', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    useAppStore.setState({ versions: [snapshot('ver-1', { content: '' })] })
    await useAppStore.getState().restoreVersion('ver-1')
    expect(useAppStore.getState().documents[0].content).toBe('<p>a</p>')
    expect(useAppStore.getState().versions.map(v => v.id)).toEqual(['ver-1'])
  })

  it('posts nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null, versions: [snapshot('ver-1')] })
    const calls = stubApi(() => undefined)
    await useAppStore.getState().restoreVersion('ver-1')
    expect(useAppStore.getState().documents[0].content).toBe('<p>older a</p>')
    expect(useAppStore.getState().versions).toHaveLength(2)
    expect(calls).toHaveLength(0)
  })
})

describe('deleteVersionSnapshot', () => {
  it('removes the snapshot here and in the book it belongs to', () => {
    const calls = stubApi(() => undefined)
    useAppStore.setState({ versions: [snapshot('ver-1', { bookId: 'book-other' }), snapshot('ver-2')] })

    useAppStore.getState().deleteVersionSnapshot('ver-1')

    expect(useAppStore.getState().versions.map(v => v.id)).toEqual(['ver-2'])
    expect(idb.records.get('web_canvas_versions')).toEqual(useAppStore.getState().versions)
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({ method: 'DELETE', url: '/api/books/book-other/versions/ver-1', headers: { 'X-CSRF-Token': 'tok' } })
  })

  it('uses the open book for a snapshot that records none', () => {
    const calls = stubApi(() => undefined)
    useAppStore.setState({ versions: [{ id: 'ver-1', documentId: 'a', timestamp: T, title: 'snapshot', content: '<p>older a</p>' }] })
    useAppStore.getState().deleteVersionSnapshot('ver-1')
    expect(calls[0].url).toBe('/api/books/book-1/versions/ver-1')
  })

  it('stays local when nobody is signed in', () => {
    useAppStore.setState({ user: null, versions: [snapshot('ver-1')] })
    const calls = stubApi(() => undefined)
    useAppStore.getState().deleteVersionSnapshot('ver-1')
    expect(useAppStore.getState().versions).toEqual([])
    expect(calls).toHaveLength(0)
  })
})
