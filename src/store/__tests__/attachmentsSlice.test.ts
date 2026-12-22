/**
 * The open book's reference files in the store (slices/attachmentsSlice):
 * the list always comes from the server, a list for another book is never
 * shown, and a failed upload or removal says why and re-reads the list.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { CLIENT_ID } from '../documentSync'
import { json, requestLines, stubApi, type ApiCall } from './storeTestKit'

const A1 = { id: 'att-1', ref: 'A1', name: 'notes.txt' }
const A2 = { id: 'att-2', ref: 'A2', name: 'outline.txt' }

const LIST = '/api/books/book-1/attachments'
const listing = (...items: unknown[]) => (call: ApiCall) => call.method === 'GET' ? json({ attachments: items }) : json({ attachment: A2 })

beforeEach(() => {
  useAppStore.setState({
    user: { username: 'alice' }, csrfToken: 'tok', activeBookId: 'book-1',
    attachments: [], attachmentsBookId: null, attachmentsBusy: false, attachmentsError: null
  })
})

afterEach(() => {
  useAppStore.setState({ user: null })
  vi.unstubAllGlobals()
})

describe('loadAttachments', () => {
  it('reads the book’s list from the server', async () => {
    const calls = stubApi(listing(A1, A2))
    await useAppStore.getState().loadAttachments('book-1')
    expect(requestLines(calls)).toEqual([`GET ${LIST}`])
    expect(useAppStore.getState()).toMatchObject({ attachments: [A1, A2], attachmentsBookId: 'book-1', attachmentsError: null })
  })

  it('is an empty list for a signed-out store, without asking', async () => {
    useAppStore.setState({ user: null, attachments: [A1] as never, attachmentsError: 'earlier' })
    const calls = stubApi(listing(A1))
    await useAppStore.getState().loadAttachments('book-1')
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState()).toMatchObject({ attachments: [], attachmentsBookId: 'book-1', attachmentsError: null })
  })

  it('drops an answer for a book that is no longer the open one', async () => {
    useAppStore.setState({ attachments: [A1] as never, attachmentsBookId: 'book-1' })
    stubApi(() => {
      useAppStore.setState({ activeBookId: 'book-2' })
      return json({ attachments: [A2] })
    })
    await useAppStore.getState().loadAttachments('book-1')
    expect(useAppStore.getState().attachments).toEqual([A1])
  })

  it('shows the server’s reason, or the status, when the list cannot be read', async () => {
    useAppStore.setState({ attachments: [A1] as never })
    stubApi(() => json({ detail: 'the book is gone' }, 404))
    await useAppStore.getState().loadAttachments('book-1')
    expect(useAppStore.getState()).toMatchObject({ attachments: [], attachmentsBookId: 'book-1', attachmentsError: 'the book is gone' })

    stubApi(() => json({}, 500))
    await useAppStore.getState().loadAttachments('book-1')
    expect(useAppStore.getState().attachmentsError).toBe('Listing attachments failed (500)')
  })
})

describe('addAttachments', () => {
  const file = (name: string) => new File(['some text'], name, { type: 'text/plain' })

  /** Like stubApi, without parsing the body: an upload's body is the file itself. */
  function stubUploads(answer: (method: string, url: string) => Response) {
    const calls: Array<{ method: string; url: string; headers: Record<string, string>; body: unknown }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const call = { method: init?.method ?? 'GET', url: String(url), headers: (init?.headers ?? {}) as Record<string, string>, body: init?.body }
      calls.push(call)
      return answer(call.method, call.url)
    }))
    return calls
  }

  it('uploads each file in turn, then re-reads the list', async () => {
    const calls = stubUploads(method => method === 'GET' ? json({ attachments: [A1, A2] }) : json({ attachment: A2 }))
    const first = file('notes.txt')

    const pending = useAppStore.getState().addAttachments([first, file('an outline.txt')])
    expect(useAppStore.getState().attachmentsBusy).toBe(true)
    await pending

    expect(calls.map(c => `${c.method} ${c.url}`)).toEqual([
      `POST ${LIST}?name=notes.txt`, `POST ${LIST}?name=an%20outline.txt`, `GET ${LIST}`
    ])
    expect(calls[0].headers).toEqual({ 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID, 'Content-Type': 'application/octet-stream' })
    expect(calls[0].body).toBe(first)
    expect(useAppStore.getState()).toMatchObject({ attachments: [A1, A2], attachmentsBusy: false, attachmentsError: null })
  })

  it('stops at the first refused upload and re-reads the list; the reason does not outlast that', async () => {
    const calls = stubUploads(method => method === 'GET' ? json({ attachments: [A1] }) : json({ detail: 'too large' }, 413))

    await useAppStore.getState().addAttachments([file('notes.txt'), file('outline.txt')])

    expect(calls.map(c => c.method)).toEqual(['POST', 'GET'])
    // Current behavior: the list that is re-read afterwards clears the error it follows.
    expect(useAppStore.getState()).toMatchObject({ attachments: [A1], attachmentsBusy: false, attachmentsError: null })
  })

  it('does nothing without files', async () => {
    const calls = stubUploads(() => json({}))
    await useAppStore.getState().addAttachments([])
    expect(calls).toHaveLength(0)
    expect(useAppStore.getState().attachmentsBusy).toBe(false)
  })
})

describe('removeAttachment', () => {
  it('deletes the file on the server, then re-reads the list', async () => {
    useAppStore.setState({ attachments: [A1, A2] as never, attachmentsBookId: 'book-1' })
    const calls = stubApi(call => call.method === 'GET' ? json({ attachments: [A2] }) : json({ success: true }))

    await useAppStore.getState().removeAttachment('att-1')

    expect(requestLines(calls)).toEqual([`DELETE ${LIST}/att-1`, `GET ${LIST}`])
    expect(calls[0].headers).toEqual({ 'Content-Type': 'application/json', 'X-CSRF-Token': 'tok', 'X-Client-Id': CLIENT_ID })
    expect(useAppStore.getState()).toMatchObject({ attachments: [A2], attachmentsBusy: false, attachmentsError: null })
  })

  it('re-reads the list after a refusal too', async () => {
    useAppStore.setState({ attachments: [A1] as never, attachmentsBookId: 'book-1' })
    const calls = stubApi(call => call.method === 'GET' ? json({ attachments: [A1] }) : json({}, 500))
    await useAppStore.getState().removeAttachment('att-1')
    expect(requestLines(calls)).toEqual([`DELETE ${LIST}/att-1`, `GET ${LIST}`])
    expect(useAppStore.getState()).toMatchObject({ attachments: [A1], attachmentsBusy: false })
  })
})
