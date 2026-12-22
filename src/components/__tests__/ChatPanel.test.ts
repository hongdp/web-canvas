/**
 * The chat panel's rows are memoized (ChatMessageRow): what changes one
 * message renders one row, and what changes none — a character typed into
 * the input, a reasoning tick — renders none. The rows' buttons must still
 * reach the handlers as they are at the click, although the callbacks handed
 * to the rows never change identity.
 *
 * Renders are counted through the clock formatter: a row that is not being
 * edited formats its message's time exactly once per render, so the
 * timestamps it was called with are the rows that rendered.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { ChatPanel } from '../ChatPanel'
import { useAppStore } from '../../store/useAppStore'
import { emitRunEvent } from '../../store/runEvents'
import { serverCopies } from '../../store/documentSync'
import { memoryIndexedDb } from '../../store/__tests__/storeTestKit'
import { formatClockTime } from '../../utils/dateFormat'
import { hashContent } from '../../utils/contextLedger'
import { providerDisplayName } from '../../utils/providers'
import { en } from '../../i18n/en'
import type { ChatMessage } from '../../types/chat'
import type { LayoutMode } from '../../utils/layoutMode'

vi.mock('../../utils/dateFormat', async importOriginal => {
  const real = await importOriginal<typeof import('../../utils/dateFormat')>()
  return { ...real, formatClockTime: vi.fn(real.formatClockTime) }
})

const clock = vi.mocked(formatClockTime)

const T0 = Date.parse('2026-01-02T03:04:05.000Z')
const at = (i: number) => new Date(T0 + i * 61_000).toISOString()

/** `pairs` requests with their replies: u-0, a-0, u-1, a-1 … each with its own timestamp. */
const conversation = (pairs: number): ChatMessage[] => Array.from({ length: pairs }, (_, i): ChatMessage[] => [
  { id: `u-${i}`, role: 'user', content: `request ${i}`, timestamp: at(2 * i) },
  { id: `a-${i}`, role: 'assistant', content: `reply ${i}`, timestamp: at(2 * i + 1), provider: 'grok', model: 'grok-4.6' },
]).flat()

/** The ids of the rows rendered since the counter was last cleared, in order. */
const renderedRows = () => {
  const byTime = new Map(useAppStore.getState().messages.map(m => [m.timestamp, m.id]))
  return clock.mock.calls.map(([timestamp]) => byTime.get(String(timestamp)) ?? String(timestamp))
}

let root: Root | null = null
let container: HTMLDivElement | null = null
const flush = async () => { for (let i = 0; i < 6; i++) await act(async () => { await Promise.resolve() }) }

const panelProps = (layoutMode: LayoutMode) =>
  ({ chatWidth: 380, layoutMode, isHistoryOpen: false, forceSave: forceSaveSpy, setSaveStatus: setSaveStatusSpy })
const forceSaveSpy = vi.fn()
const setSaveStatusSpy = vi.fn()

async function renderPanel(layoutMode: LayoutMode = 'desktop') {
  if (!container) {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  }
  await act(async () => { root!.render(createElement(ChatPanel, panelProps(layoutMode))) })
  await flush()
  clock.mockClear()
}

const rowOf = (id: string): HTMLElement => {
  const index = useAppStore.getState().messages.findIndex(m => m.id === id)
  return container!.querySelectorAll<HTMLElement>('.chat-message')[index]
}
const buttonNamed = (within: Element, text: string) =>
  [...within.querySelectorAll('button')].find(b => b.textContent === text || b.title === text)!
const click = async (button: Element) => {
  await act(async () => { (button as HTMLElement).click() })
  await flush()
}
const typeInto = (field: HTMLTextAreaElement | HTMLInputElement, value: string) => act(() => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value')!.set!.call(field, value)
  field.dispatchEvent(new Event('input', { bubbles: true }))
})
/** A character typed into the chat input (jsdom has no innerText of its own; the handler reads it). */
const typeIntoChatInput = (text: string) => act(async () => {
  const input = container!.querySelector<HTMLElement>('.chat-textarea')!
  input.innerText = text
  input.dispatchEvent(new Event('input', { bubbles: true }))
})

/** One streamed delta: the last message replaced, every other kept as the object it was. */
const delta = (text: string) => act(() => {
  const s = useAppStore.getState()
  const last = s.messages[s.messages.length - 1]
  s.setMessages([...s.messages.slice(0, -1), { ...last, content: text }])
})

const posted: Array<{ url: string; body: Record<string, unknown> }> = []
const runsPosted = () => posted.filter(p => p.url === '/api/books/book-1/runs')

let savedProvider: ReturnType<typeof useAppStore.getState>['activeProvider']
let savedConfigs: ReturnType<typeof useAppStore.getState>['providerConfigs']
beforeEach(() => {
  posted.length = 0
  serverCopies.clear()
  memoryIndexedDb()
  // jsdom has no scrollTo on elements; the list scrolls to a message the user sent.
  Element.prototype.scrollTo = (() => {}) as typeof Element.prototype.scrollTo
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const json = (data: unknown) => ({ ok: true, status: 200, statusText: 'OK', json: async () => data }) as Response
    if (init?.method === 'POST') posted.push({ url, body: init.body ? JSON.parse(String(init.body)) : {} })
    if (url === '/api/generate/active') return json([])
    if (url === '/api/books/book-1/runs' && init?.method === 'POST') {
      const body = JSON.parse(String(init.body))
      return json({
        run: { id: 'run-new', bookId: 'book-1', status: 'queued', createdAt: 't', updatedAt: 't', activeDocumentId: 'doc-1', clientId: 'x',
          assistantMessageId: body.assistantMessageId, userMessageId: body.userMessageId,
          record: { status: 'queued', steps: 0, trace: [], touched: [], timeline: [] } },
        position: 1, queueHeld: false
      })
    }
    if (url === '/api/books/book-1/runs') return json({ runs: [], queueHeld: false })
    return json({ success: true })
  }))
  savedProvider = useAppStore.getState().activeProvider
  savedConfigs = useAppStore.getState().providerConfigs
  useAppStore.setState({
    user: { username: 'alice' }, activeBookId: 'book-1', csrfToken: 'tok', language: 'en', reviewEdits: true,
    documents: [
      { id: 'doc-1', title: 'chapter one', content: '<p>first text</p>', contentLoaded: true, createdAt: 't', updatedAt: 't' },
      { id: 'doc-2', title: 'chapter two', content: '<p>second text</p>', contentLoaded: true, createdAt: 't', updatedAt: 't' },
    ],
    activeDocumentId: 'doc-1', versions: [], isStreaming: false, editLockedIds: null, streamingReasoning: '',
    selectedText: '', selectedDocumentId: null, activeEditor: null, activeProvider: 'grok', messages: conversation(20),
  })
})

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  useAppStore.setState({ user: null, activeProvider: savedProvider, providerConfigs: savedConfigs, isStreaming: false, editLockedIds: null, messages: [] })
})

describe('which rows render', () => {
  it('a delta to the last assistant message renders that row and no other', async () => {
    await renderPanel()
    expect(container!.querySelectorAll('.chat-message')).toHaveLength(40)

    delta('reply 19, and more')
    expect(renderedRows()).toEqual(['a-19'])
    expect(rowOf('a-19').querySelector('.chat-message-bubble')!.textContent).toBe('reply 19, and more')

    clock.mockClear()
    delta('reply 19, and more, and more')
    delta('reply 19, and more, and more still')
    expect(renderedRows()).toEqual(['a-19', 'a-19'])
  })

  it('a new message renders its own row only', async () => {
    await renderPanel()
    act(() => useAppStore.getState().addMessage({ id: 'u-20', role: 'user', content: 'request 20', timestamp: at(40) }))
    expect(renderedRows()).toEqual(['u-20'])
    expect(container!.querySelectorAll('.chat-message')).toHaveLength(41)
  })

  it('a character typed into the chat input renders no row, and the rows stay memoized after it', async () => {
    await renderPanel()
    const placeholder = () => container!.querySelector('.chat-input-field span')
    expect(placeholder()).not.toBeNull()

    await typeIntoChatInput('a draft')
    // The panel itself did render: the placeholder is gone.
    expect(placeholder()).toBeNull()
    expect(renderedRows()).toEqual([])

    // The send handler changed with the typed text; the rows were not handed the new one.
    delta('reply 19, after typing')
    expect(renderedRows()).toEqual(['a-19'])
  })

  it('a turn shown split at a steer does not render again for a typed character', async () => {
    useAppStore.setState({ messages: [...conversation(2),
      { id: 'u-2', role: 'user', content: 'request 2', timestamp: at(4) },
      { id: 'a-2', role: 'assistant', content: 'reply 2', timestamp: at(5), agent: { status: 'done', steps: 2, trace: [], touched: [],
        timeline: [{ type: 'text', text: 'before the steer' }, { type: 'steer', messageIds: ['u-3'], text: 'a change of plan' }, { type: 'text', text: 'after the steer' }] } },
      { id: 'u-3', role: 'user', content: 'a change of plan', timestamp: at(6) },
    ] })
    await renderPanel()
    // The turn is two rows with the steering message between them.
    expect([...container!.querySelectorAll('.chat-message')].slice(-3).map(row => row.querySelector('.chat-message-bubble')!.textContent))
      .toEqual(['before the steer', 'a change of plan', 'after the steer'])

    await typeIntoChatInput('a draft')
    expect(renderedRows()).toEqual([])
  })

  it('a selection settling in the editor renders no row', async () => {
    await renderPanel()
    // Settled selections do not re-render message rows.
    act(() => useAppStore.getState().setSelectedText('<p>a picked sentence</p>'))
    expect(renderedRows()).toEqual([])
    delta('reply 19, after selecting')
    expect(renderedRows()).toEqual(['a-19'])
  })

  it('a reasoning tick renders no row', async () => {
    useAppStore.setState({ isStreaming: true })
    await renderPanel()
    act(() => useAppStore.getState().setStreamingReasoning('weighing the two endings'))
    expect(container!.textContent).toContain('weighing the two endings')
    expect(renderedRows()).toEqual([])
  })

  it('the end of a turn renders every row once: the edit buttons come back', async () => {
    useAppStore.setState({ isStreaming: true })
    await renderPanel()
    expect(buttonNamed(rowOf('u-3'), 'Edit message')).toBeUndefined()
    act(() => useAppStore.getState().setStreaming(false))
    expect(renderedRows()).toHaveLength(40)
    expect(buttonNamed(rowOf('u-3'), 'Edit message')).toBeDefined()
  })

  it('opening, typing in and closing an edit box renders that row only', async () => {
    await renderPanel()
    await click(buttonNamed(rowOf('u-3'), 'Edit message'))
    const box = () => rowOf('u-3').querySelector<HTMLTextAreaElement>('textarea.chat-message-edit-textarea')!
    expect(box().value).toBe('request 3')
    // The row being edited shows no time; no other row rendered.
    expect(renderedRows()).toEqual([])

    typeInto(box(), 'request 3, reworded')
    expect(box().value).toBe('request 3, reworded')
    expect(renderedRows()).toEqual([])

    await click(buttonNamed(rowOf('u-3'), 'Dismiss'))
    expect(rowOf('u-3').querySelector('textarea')).toBeNull()
    expect(rowOf('u-3').querySelector('.chat-message-bubble')!.textContent).toBe('request 3')
    expect(renderedRows()).toEqual(['u-3'])
  })
})

describe('the line under a bubble', () => {
  const infoOf = (id: string) => rowOf(id).querySelector('.chat-message-info')!.textContent!

  it('names who wrote the message, then the time', async () => {
    await renderPanel()
    const time = (i: number) => new Date(at(i)).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    expect(infoOf('u-4')).toBe(`You • ${time(8)}`)
    expect(infoOf('a-4')).toBe(`${providerDisplayName('grok')} (grok-4.6) • ${time(9)}`)
  })

  it('falls back to the provider and model in use for a message that recorded none', async () => {
    const s = useAppStore.getState()
    useAppStore.setState({
      messages: [...conversation(2), { id: 'a-bare', role: 'assistant', content: 'an old reply', timestamp: at(4) }],
      providerConfigs: { ...s.providerConfigs, grok: { ...s.providerConfigs.grok, model: 'grok-4.6' }, gemini: { ...s.providerConfigs.gemini, model: 'gemini-3-pro' } },
    })
    await renderPanel()
    expect(infoOf('a-bare')).toContain(`${providerDisplayName('grok')} (grok-4.6)`)

    act(() => useAppStore.getState().setProvider('gemini'))
    expect(infoOf('a-bare')).toContain(`${providerDisplayName('gemini')} (gemini-3-pro)`)
    // Only the row whose line changed rendered again.
    expect(renderedRows()).toEqual(['a-bare'])
  })
})

describe('what the rows\' buttons do', () => {
  it('Save & Submit sends the edited text as the turn and drops what followed it', async () => {
    await renderPanel()
    await click(buttonNamed(rowOf('u-18'), 'Edit message'))
    typeInto(rowOf('u-18').querySelector<HTMLTextAreaElement>('textarea')!, 'request 18, reworded')
    await click(buttonNamed(rowOf('u-18'), 'Save & Submit'))

    expect(runsPosted()).toHaveLength(1)
    expect(runsPosted()[0].body).toMatchObject({ prompt: 'request 18, reworded', userMessageId: 'u-18' })
    const messages = useAppStore.getState().messages
    expect(messages.map(m => m.id).slice(0, 37)).toEqual(conversation(20).slice(0, 37).map(m => m.id))
    expect(messages).toHaveLength(38)
    expect(messages[36]).toMatchObject({ id: 'u-18', content: 'request 18, reworded' })
    expect(container!.querySelector('textarea.chat-message-edit-textarea')).toBeNull()
  })

  it('an answer to a paused run goes to that run', async () => {
    useAppStore.setState({ messages: [...conversation(2), {
      id: 'a-asks', role: 'assistant', content: '', timestamp: at(10),
      agent: { status: 'paused', steps: 2, trace: [], touched: [], timeline: [],
        run: { id: 'run-9', status: 'paused', pause: { reason: 'question', message: 'which ending?', question: 'which ending?', options: ['the quiet one', 'the loud one'] } } }
    }] })
    await renderPanel()
    await click(buttonNamed(rowOf('a-asks'), 'the loud one'))

    expect(posted.map(p => p.url)).toEqual(['/api/books/book-1/runs/run-9/answer'])
    expect(posted[0].body).toEqual({ answer: 'the loud one', reviewEdits: true })
  })

  const asksWithoutRun = (question: NonNullable<ChatMessage['agent']>['question']): ChatMessage => ({
    id: 'a-asks', role: 'assistant', content: 'which ending?', timestamp: at(10),
    agent: { status: 'done', steps: 1, trace: [], touched: [], question }
  })

  it('an answer to a question a turn ended on is sent as the next message, by the handler as it is at the click', async () => {
    useAppStore.setState({ messages: [...conversation(2), asksWithoutRun({ question: 'which ending?', options: ['the quiet one', 'the loud one'] })] })
    await renderPanel('desktop')
    const panel = () => container!.querySelector('section.chat-panel')!
    // Both change the send handler after the rows were first given their callbacks.
    await typeIntoChatInput('half a thought')
    await renderPanel('portrait')
    expect(panel().classList.contains('expanded')).toBe(false)

    await click(buttonNamed(rowOf('a-asks'), 'the quiet one'))

    expect(runsPosted()).toHaveLength(1)
    expect(runsPosted()[0].body).toMatchObject({ prompt: 'the quiet one', promptFromChoice: true })
    expect(useAppStore.getState().messages.at(-2)).toMatchObject({ role: 'user', content: 'the quiet one' })
    // Sending from the portrait dock opens the chat: only the handler built for this layout does that.
    expect(panel().classList.contains('expanded')).toBe(true)
    // An answer is not the draft: the typed text stays in the input.
    expect(container!.querySelector('.chat-input-field span')).toBeNull()
  })

  it('the Delete button of such a question deletes the chapter, then sends the answer', async () => {
    const confirm = { action: 'delete_chapter' as const, documentId: 'doc-2', title: 'chapter two', number: 2, chars: 11, contentHash: hashContent('<p>second text</p>') }
    useAppStore.setState({ messages: [...conversation(2), asksWithoutRun({ question: 'delete it?', options: [], confirm })] })
    await renderPanel()
    await click(buttonNamed(rowOf('a-asks'), 'Delete'))

    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['doc-1'])
    expect(runsPosted()).toHaveLength(1)
    expect(runsPosted()[0].body).toMatchObject({ prompt: 'Delete #2 "chapter two".', promptFromChoice: true })
  })

  it('the Delete button deletes nothing and sends nothing when the chapter changed since the question', async () => {
    const confirm = { action: 'delete_chapter' as const, documentId: 'doc-2', title: 'chapter two', number: 2, chars: 11, contentHash: hashContent('<p>second text, as it was</p>') }
    useAppStore.setState({ messages: [...conversation(2), asksWithoutRun({ question: 'delete it?', options: [], confirm })] })
    await renderPanel()
    await click(buttonNamed(rowOf('a-asks'), 'Delete'))

    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['doc-1', 'doc-2'])
    expect(runsPosted()).toEqual([])
    expect(useAppStore.getState().messages).toHaveLength(5)
    expect(container!.textContent).toContain(en.agent.deleteChanged)
  })

  it('Keep answers without deleting', async () => {
    const confirm = { action: 'delete_chapter' as const, documentId: 'doc-2', title: 'chapter two', number: 2, chars: 11, contentHash: hashContent('<p>second text</p>') }
    useAppStore.setState({ messages: [...conversation(2), asksWithoutRun({ question: 'delete it?', options: [], confirm })] })
    await renderPanel()
    await click(buttonNamed(rowOf('a-asks'), 'Keep'))

    expect(useAppStore.getState().documents.map(d => d.id)).toEqual(['doc-1', 'doc-2'])
    expect(runsPosted()[0].body).toMatchObject({ prompt: 'Keep #2 "chapter two".', promptFromChoice: true })
  })

  it('a queued run\'s controls reach the run', async () => {
    useAppStore.setState({ messages: [...conversation(2), {
      id: 'a-queued', role: 'assistant', content: '', timestamp: at(10),
      agent: { status: 'queued', steps: 0, trace: [], touched: [], timeline: [], run: { id: 'run-7', status: 'queued', position: 1 } }
    }] })
    await renderPanel()
    await click(buttonNamed(rowOf('a-queued'), 'Send now'))
    expect(posted.map(p => p.url)).toEqual(['/api/books/book-1/runs/run-7/start'])
  })
})

describe('a quick action from the editor', () => {
  it('is sent once, by the handler as it is when the event arrives', async () => {
    await renderPanel('desktop')
    await typeIntoChatInput('half a thought')
    await renderPanel('portrait')

    await act(async () => { window.dispatchEvent(new CustomEvent('send-quick-action', { detail: 'Make the selected text shorter.' })) })
    await flush()

    expect(runsPosted()).toHaveLength(1)
    expect(runsPosted()[0].body).toMatchObject({ prompt: 'Make the selected text shorter.' })
    // The user's own instruction, not a choice the model offered.
    expect(runsPosted()[0].body.promptFromChoice).toBeUndefined()
    expect(container!.querySelector('section.chat-panel')!.classList.contains('expanded')).toBe(true)
  })

  it('queues a new run with the active chapter selection instead of steering while another turn streams', async () => {
    await renderPanel('desktop')
    // Attach an actual running run so steerRunningTurn would post to /steer if not bypassed.
    act(() => {
      emitRunEvent({
        type: 'run',
        kind: 'started',
        runId: 'run-1',
        run: {
          id: 'run-1', bookId: 'book-1', status: 'running', createdAt: 't', updatedAt: 't',
          activeDocumentId: 'doc-1', selectedText: '<p>first text</p>', clientId: 'x',
          userMessageId: 'u-19', assistantMessageId: 'a-19',
          record: { status: 'running', steps: 0, trace: [], touched: [], timeline: [] },
        },
      })
    })
    await flush()

    act(() => {
      useAppStore.getState().setActiveDocumentId('doc-2')
      useAppStore.getState().setSelectedText('<p>second text</p>', 'doc-2')
    })
    await act(async () => { window.dispatchEvent(new CustomEvent('send-quick-action', { detail: 'Elaborate on the selected text, adding more detail and depth.' })) })
    await flush()

    expect(posted.some(p => p.url.endsWith('/steer'))).toBe(false)
    expect(runsPosted()).toHaveLength(1)
    expect(runsPosted()[0].body).toMatchObject({
      prompt: 'Elaborate on the selected text, adding more detail and depth.',
      activeDocumentId: 'doc-2',
      selectedText: '<p>second text</p>',
    })
  })
})
