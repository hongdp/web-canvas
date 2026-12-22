/**
 * Chapter actions (slices/documentsSlice): what each changes in the store
 * and which request it sends for a signed-in user. Placement of a new
 * chapter, the blank guard and the edit lock have their own test files.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import { CLIENT_ID, needsTextSync, serverCopies } from '../documentSync'
import { chapter, json, memoryIndexedDb, requestLines, settle, stubApi } from './storeTestKit'

const T = '2026-10-06T00:00:00Z'
const NOW = new Date('2026-11-02T08:00:00Z')
const STAMP = '2026-11-02T08:00:05Z'

const ids = () => useAppStore.getState().documents.map(d => d.id)

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  vi.setSystemTime(NOW)
  vi.spyOn(console, 'error').mockImplementation(() => {})
  window.localStorage.clear()
  serverCopies.clear()
  memoryIndexedDb()
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'tok',
    activeBookId: 'book-1',
    documents: [chapter('a', { revision: 1 }), chapter('b', { revision: 1 }), chapter('c', { revision: 1 })],
    activeDocumentId: 'b',
    lastSeenServerUpdatedAt: null
  })
})

afterEach(() => {
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('deleteDocument', () => {
  it('removes the chapter and deletes it on the server', async () => {
    const calls = stubApi(() => json({ success: true, updatedAt: STAMP }))

    useAppStore.getState().deleteDocument('c')

    expect(ids()).toEqual(['a', 'b'])
    expect(useAppStore.getState().activeDocumentId).toBe('b')
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({ method: 'DELETE', url: '/api/books/book-1/documents/c', headers: { 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID } })
    await settle()
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(STAMP)
  })

  it('opens the first remaining chapter when the open one is deleted', () => {
    stubApi(() => undefined)
    useAppStore.getState().deleteDocument('b')
    expect(ids()).toEqual(['a', 'c'])
    expect(useAppStore.getState().activeDocumentId).toBe('a')
    expect(ls.getItem('web_canvas_active_document_id')).toBe('a')
  })

  it('leaves a fresh chapter in place of the last one', () => {
    stubApi(() => undefined)
    useAppStore.setState({ documents: [chapter('only')], activeDocumentId: 'only' })

    useAppStore.getState().deleteDocument('only')

    const docs = useAppStore.getState().documents
    expect(docs).toHaveLength(1)
    expect(docs[0].id).toBe(`doc-${NOW.getTime()}`)
    // Not on the server until a save creates it (replaceChapters.test.ts).
    expect(docs[0]).toMatchObject({ contentLoaded: true, createdAt: NOW.toISOString(), unsynced: true })
    expect(docs[0].content).toContain('<h1>')
    expect(useAppStore.getState().activeDocumentId).toBe(docs[0].id)
  })

  it('leaves an unflagged fresh chapter when nobody is signed in', () => {
    useAppStore.setState({ user: null, documents: [chapter('only')], activeDocumentId: 'only' })
    const calls = stubApi(() => undefined)
    useAppStore.getState().deleteDocument('only')
    expect(useAppStore.getState().documents).toHaveLength(1)
    expect(useAppStore.getState().documents[0].unsynced).toBeUndefined()
    expect(calls).toHaveLength(0)
  })

  it('stays local when nobody is signed in', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    useAppStore.getState().deleteDocument('c')
    expect(ids()).toEqual(['a', 'b'])
    expect(calls).toHaveLength(0)
  })
})

describe('reorderDocuments', () => {
  it('takes the new order and sends it to the server', async () => {
    const calls = stubApi(() => json({ success: true, updatedAt: STAMP }))
    const [a, b, c] = useAppStore.getState().documents

    useAppStore.getState().reorderDocuments([c, a, b])

    expect(ids()).toEqual(['c', 'a', 'b'])
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({
      method: 'PUT', url: '/api/books/book-1/documents/reorder',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID }
    })
    expect(calls[0].body).toEqual({ documentIds: ['c', 'a', 'b'] })
    await settle()
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(STAMP)
  })

  it('stays local when nobody is signed in', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    const [a, b, c] = useAppStore.getState().documents
    useAppStore.getState().reorderDocuments([b, c, a])
    expect(ids()).toEqual(['b', 'c', 'a'])
    expect(calls).toHaveLength(0)
  })
})

describe('setDocumentPinned', () => {
  it('pins the chapter as metadata: no edit, no new timestamp, one small request', async () => {
    const calls = stubApi(() => json({ success: true, updatedAt: STAMP }))

    useAppStore.getState().setDocumentPinned('a', true)

    const a = useAppStore.getState().documents[0]
    expect(a).toMatchObject({ pinned: true, updatedAt: T, revision: 1 })
    expect(a.unsynced).toBeFalsy()
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({
      method: 'PUT', url: '/api/books/book-1/documents/a',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID }
    })
    expect(calls[0].body).toEqual({ pinned: true })
    await settle()
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(STAMP)

    useAppStore.getState().setDocumentPinned('a', false)
    expect(useAppStore.getState().documents[0].pinned).toBe(false)
    expect(calls[1].body).toEqual({ pinned: false })
  })

  it('stays local when nobody is signed in', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    useAppStore.getState().setDocumentPinned('a', true)
    expect(useAppStore.getState().documents[0].pinned).toBe(true)
    expect(calls).toHaveLength(0)
  })
})

describe('addDocument', () => {
  it('creates the chapter on the server and holds it as saved once that lands', async () => {
    const calls = stubApi(() => json({ success: true, revision: 1, updatedAt: STAMP }))

    const id = useAppStore.getState().addDocument('Chapter 2', '<p>text</p>')

    expect(id).toMatch(new RegExp(`^doc-${NOW.getTime()}-[a-z0-9]{1,4}$`))
    expect(ids()).toEqual(['a', 'b', 'c', id])
    expect(useAppStore.getState().activeDocumentId).toBe(id)
    expect(ls.getItem('web_canvas_active_document_id')).toBe(id)
    // Until the server has it, it is an edit the server has not seen.
    expect(useAppStore.getState().documents[3]).toMatchObject({ title: 'Chapter 2', content: '<p>text</p>', contentLoaded: true, unsynced: true })

    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({
      method: 'POST', url: '/api/books/book-1/documents',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID }
    })
    const sent = calls[0].body?.documents as Array<Record<string, unknown>>
    expect(sent).toHaveLength(1)
    expect(Object.keys(sent[0])).toEqual(['id', 'title', 'content', 'createdAt', 'updatedAt'])
    expect(sent[0]).toMatchObject({ id, title: 'Chapter 2', content: '<p>text</p>', createdAt: NOW.toISOString() })

    await settle()
    const created = useAppStore.getState().documents[3]
    expect(created).toMatchObject({ revision: 1, unsynced: false })
    expect(needsTextSync(created)).toBe(false)
    expect(useAppStore.getState().lastSeenServerUpdatedAt).toBe(STAMP)
    expect(requestLines(calls)).toEqual(['POST /api/books/book-1/documents'])
  })

  it('stays unsynced when the server refuses the creation', async () => {
    stubApi(() => json({ error: 'no' }, 500))
    const id = useAppStore.getState().addDocument('Chapter 2')
    await settle()
    expect(useAppStore.getState().documents.find(d => d.id === id)).toMatchObject({ unsynced: true })
  })

  it('can add a chapter without opening it', () => {
    stubApi(() => undefined)
    const id = useAppStore.getState().addDocument('Chapter 2', '<p>text</p>', { activate: false })
    expect(ids()).toEqual(['a', 'b', 'c', id])
    expect(useAppStore.getState().activeDocumentId).toBe('b')
    expect(ls.getItem('web_canvas_active_document_id')).toBeNull()
  })

  it('has a default title and text, and stays local and unflagged when nobody is signed in', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)
    const id = useAppStore.getState().addDocument()
    const added = useAppStore.getState().documents.find(d => d.id === id)
    expect(added?.title).toBe('New Chapter')
    expect(added?.content).toBe('<p>Start writing...</p>')
    expect(added?.unsynced).toBeUndefined()
    expect(calls).toHaveLength(0)
  })
})

// What the server is sent for a replacement: replaceChapters.test.ts.
describe('importAllDocuments', () => {
  it('replaces the chapters and opens the first', () => {
    useAppStore.setState({ user: null })
    const calls = stubApi(() => undefined)

    useAppStore.getState().importAllDocuments([{ title: 'Chapter 1', content: '<p>one</p>' }, { title: '', content: '' }])

    const docs = useAppStore.getState().documents
    expect(docs.map(d => d.id)).toEqual([`doc-${NOW.getTime()}-0`, `doc-${NOW.getTime()}-1`])
    expect(docs[0]).toMatchObject({ title: 'Chapter 1', content: '<p>one</p>', contentLoaded: true })
    // A chapter without a title or text gets a numbered title and an empty paragraph.
    expect(docs[1]).toMatchObject({ title: 'Chapter 2', content: '<p></p>', contentLoaded: true })
    expect(useAppStore.getState().activeDocumentId).toBe(docs[0].id)
    expect(ls.getItem('web_canvas_active_document_id')).toBe(docs[0].id)
    expect(calls).toHaveLength(0)
  })

  it('does nothing for an empty list', () => {
    const before = useAppStore.getState().documents
    useAppStore.getState().importAllDocuments([])
    expect(useAppStore.getState().documents).toBe(before)
    expect(useAppStore.getState().activeDocumentId).toBe('b')
  })
})

describe('setActiveDocumentId and ensureDocumentContents', () => {
  beforeEach(() => {
    useAppStore.setState({
      documents: [chapter('a', { revision: 1 }), chapter('b', { content: '', contentLoaded: false, revision: 2 }), chapter('c', { content: '', contentLoaded: false, revision: 1 })],
      activeDocumentId: 'a'
    })
  })

  const serveText = () => stubApi(call => call.url.endsWith('/documents/b')
    ? json({ content: '<p>one<br>two<br>three</p>', revision: 6 })
    : json({ error: 'no' }, 500))

  it('opening a chapter records the pointer and loads its text if it is a stub', async () => {
    const calls = serveText()

    useAppStore.getState().setActiveDocumentId('b')

    expect(useAppStore.getState().activeDocumentId).toBe('b')
    expect(ls.getItem('web_canvas_active_document_id')).toBe('b')
    await settle()
    expect(requestLines(calls)).toEqual(['GET /api/books/book-1/documents/b'])
    const b = useAppStore.getState().documents[1]
    expect(b).toMatchObject({ content: '<p>one</p><p>two</p><p>three</p>', contentLoaded: true, revision: 6 })
    // It is the server's copy: nothing to send back.
    expect(needsTextSync(b)).toBe(false)
    expect(b.unsynced).toBeFalsy()
  })

  it('opening a loaded chapter asks for nothing', async () => {
    const calls = serveText()
    useAppStore.getState().setActiveDocumentId('a')
    await settle()
    expect(calls).toHaveLength(0)
  })

  it('loads only the stubs among the ids asked for; one that fails stays a stub', async () => {
    const calls = serveText()

    await useAppStore.getState().ensureDocumentContents(['a', 'b', 'c', 'b', 'unknown'])

    expect(requestLines(calls).sort()).toEqual(['GET /api/books/book-1/documents/b', 'GET /api/books/book-1/documents/c'])
    const [a, b, c] = useAppStore.getState().documents
    expect(a.content).toBe('<p>a</p>')
    expect(b).toMatchObject({ contentLoaded: true, revision: 6 })
    expect(c).toMatchObject({ content: '', contentLoaded: false, revision: 1 })
  })

  it('asks for nothing when nobody is signed in', async () => {
    useAppStore.setState({ user: null })
    const calls = serveText()
    await useAppStore.getState().ensureDocumentContents(['b'])
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().documents[1].contentLoaded).toBe(false)
  })
})

describe('updateDocument and updateActiveDocument', () => {
  it('apply the same change the same way: one by id, one to the open chapter', () => {
    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>', title: 'Chapter 1' })
    useAppStore.getState().updateActiveDocument({ content: '<p>edited</p>', title: 'Chapter 1' })

    const [a, b, c] = useAppStore.getState().documents
    for (const doc of [a, b]) {
      expect(doc).toMatchObject({ content: '<p>edited</p>', title: 'Chapter 1', unsynced: true, updatedAt: NOW.toISOString(), revision: 1 })
    }
    expect(c).toMatchObject({ content: '<p>c</p>', updatedAt: T })
    expect(c.unsynced).toBeUndefined()
  })

  it('flag the chapter unsynced for a new title or text, not for anything else', () => {
    useAppStore.getState().updateDocument('a', { title: 'Chapter 1' })
    useAppStore.getState().updateActiveDocument({ title: 'Chapter 2' })
    useAppStore.getState().updateDocument('c', { pinned: true })
    const [a, b, c] = useAppStore.getState().documents
    expect(a.unsynced).toBe(true)
    expect(b.unsynced).toBe(true)
    expect(c.unsynced).toBeUndefined()
    // Any update, flagged or not, moves the chapter's timestamp.
    expect(c.updatedAt).toBe(NOW.toISOString())
  })

  it('do not flag a write of the text and title the chapter already has', () => {
    useAppStore.getState().updateDocument('a', { content: '<p>a</p>', title: 'Ch a' })
    useAppStore.getState().updateActiveDocument({ content: '<p>b</p>' })
    const [a, b] = useAppStore.getState().documents
    expect(a.unsynced).toBeUndefined()
    expect(b.unsynced).toBeUndefined()
  })

  it('leave the other chapters’ objects untouched, and ignore an unknown id', () => {
    const before = useAppStore.getState().documents
    useAppStore.getState().updateDocument('unknown', { content: '<p>x</p>' })
    expect(useAppStore.getState().documents).toEqual(before)

    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    const after = useAppStore.getState().documents
    expect(after[1]).toBe(before[1])
    expect(after[2]).toBe(before[2])
  })

  it('send nothing by themselves', () => {
    const calls = stubApi(() => undefined)
    useAppStore.getState().updateDocument('a', { content: '<p>edited</p>' })
    useAppStore.getState().updateActiveDocument({ content: '<p>edited too</p>' })
    expect(calls).toHaveLength(0)
  })
})
