/**
 * How a server run's events change the chat messages (chat/serverRunEvents),
 * and that the book event stream hands `run` events to the run listeners
 * instead of resyncing the book.
 */
import { describe, it, expect, vi } from 'vitest'
import type { ChatMessage } from '../../types/chat'
import type { ServerRunSummary } from '../../services/serverRuns'
import { applyRunEvent, ensureRunMessages, bubbleOf, bubbleStillWaiting, KEPT_DRAFT_NOTE, runUsageDelta, turnSpentSelection, type RunLive } from '../chat/serverRunEvents'
import { applyBookEvent, connectBookEvents } from '../../store/bookEvents'
import { onRunCatchUp, onRunEvent } from '../../store/runEvents'
import { ASSISTANT_PLACEHOLDER } from '../chat/streamHandlers'
import { useAppStore } from '../../store/useAppStore'

const run = (over: Partial<ServerRunSummary> = {}): ServerRunSummary => ({
  id: 'run-1', bookId: 'book-1', status: 'running', createdAt: '2026-10-08T00:00:00.000Z', updatedAt: '2026-10-08T00:00:00.000Z',
  userMessageId: 'u1', assistantMessageId: 'a1', prompt: '写第一章', activeDocumentId: 'doc-1', clientId: 'tab',
  record: { status: 'running', steps: 0, trace: [], touched: [], timeline: [], prefix: '（前言）' },
  ...over
})
const base: ChatMessage[] = [
  { id: 'u1', role: 'user', content: '写第一章', timestamp: 't' },
  { id: 'a1', role: 'assistant', content: ASSISTANT_PLACEHOLDER, timestamp: 't' }
]

describe('applyRunEvent', () => {
  it('creates the turn\'s messages for a run another device sent, and marks a queued one', () => {
    const live = new Map<string, RunLive>()
    const out = applyRunEvent([], { type: 'run', kind: 'queued', runId: 'run-1', run: run({ status: 'queued' }), position: 2 }, live)
    expect(out.map(m => m.id)).toEqual(['u1', 'a1'])
    expect(out[0].content).toBe('写第一章')
    expect(out[1].agent?.status).toBe('queued')
    expect(out[1].agent?.run).toEqual({ id: 'run-1', status: 'queued', position: 2 })
    expect(ensureRunMessages(out, run()).length).toBe(2)
  })

  it('keeps the run\'s own review mode on the bubble through its steps', () => {
    const live = new Map<string, RunLive>()
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run({ reviewEdits: false }) }, live)
    expect(out[1].agent?.run?.reviewEdits).toBe(false)
    out = applyRunEvent(out, { type: 'run', kind: 'step', runId: 'run-1', record: { status: 'running', steps: 1, trace: [], touched: [], timeline: [] } } as never, live)
    expect(out[1].agent?.run?.reviewEdits).toBe(false)
  })

  it('shows the step in flight: chat text live, markup hidden, the progress line below', () => {
    const live = new Map<string, RunLive>()
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'delta', runId: 'run-1', text: '好的，开始写。\n<canvas><p>正' }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'progress', runId: 'run-1', line: '✍️ #2 "第二章" … 120 chars' }, live)
    const bubble = out[1]
    expect(bubbleOf(out, 'run-1')).toBe('a1')
    expect(bubble.agent?.live).toBe('好的，开始写。\n\n✍️ #2 "第二章" … 120 chars')
    expect(bubble.content).toBe('（前言）\n\n好的，开始写。\n\n✍️ #2 "第二章" … 120 chars')
    expect(bubble.content).not.toContain('<canvas>')
  })

  // The hook writes the store only when the array changed: one write per
  // delta of a whole-chapter stream re-rendered the app for an unchanged bubble.
  it('hands back the same messages for a delta or progress line that changes nothing on the bubble', () => {
    const live = new Map<string, RunLive>()
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    const opened = applyRunEvent(out, { type: 'run', kind: 'delta', runId: 'run-1', text: '好的，开始写。\n<canvas><p>正' }, live)
    expect(opened).not.toBe(out)
    // Inside the open document block: the raw text grows, the bubble does not.
    const inside = applyRunEvent(opened, { type: 'run', kind: 'delta', runId: 'run-1', text: '文</p><p>正文' }, live)
    expect(inside).toBe(opened)
    expect(live.get('run-1')?.text).toBe('好的，开始写。\n<canvas><p>正文</p><p>正文')
    // The same progress line again changes nothing either; a new one does.
    out = applyRunEvent(inside, { type: 'run', kind: 'progress', runId: 'run-1', line: '✍️ #2 "第二章" … 120 chars' }, live)
    expect(out).not.toBe(inside)
    expect(applyRunEvent(out, { type: 'run', kind: 'progress', runId: 'run-1', line: '✍️ #2 "第二章" … 120 chars' }, live)).toBe(out)
    expect(out[1].content).toBe('（前言）\n\n好的，开始写。\n\n✍️ #2 "第二章" … 120 chars')
  })

  it('hands back new messages when a delta changes the chat text, and at every started and step event', () => {
    const live = new Map<string, RunLive>()
    const started = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    expect(started).not.toBe(base)
    const first = applyRunEvent(started, { type: 'run', kind: 'delta', runId: 'run-1', text: 'Reading' }, live)
    const second = applyRunEvent(first, { type: 'run', kind: 'delta', runId: 'run-1', text: '.' }, live)
    expect(second).not.toBe(first)
    expect(second[1]).not.toBe(first[1])
    expect(second[0]).toBe(first[0])
    expect(second[1].agent?.live).toBe('Reading.')
    const record = { status: 'running' as const, steps: 1, trace: [], touched: [], timeline: [] }
    const step = applyRunEvent(second, { type: 'run', kind: 'step', runId: 'run-1', record }, live)
    expect(step).not.toBe(second)
    // The same record again is still the server's word: the bubble is replaced, never compared.
    expect(applyRunEvent(step, { type: 'run', kind: 'step', runId: 'run-1', record }, live)).not.toBe(step)
    expect(applyRunEvent(step, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)).not.toBe(step)
  })

  it('repaints when only the live line or only the text is out of date', () => {
    const live = new Map<string, RunLive>()
    const started = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run({ record: { status: 'running', steps: 0, trace: [], touched: [], timeline: [] } }) }, live)
    // The retry notice replaced the text; the next step's first delta opens a document block.
    const retrying = applyRunEvent(started, { type: 'run', kind: 'corrective', runId: 'run-1', failure: 'malformed', attempt: 1, max: 3 }, live)
    const writing = applyRunEvent(retrying, { type: 'run', kind: 'delta', runId: 'run-1', text: '<canvas><p>正' }, live)
    expect(writing).not.toBe(retrying)
    expect(writing[1].content).toBe('Updating document...')
    // A live line left on the record, with the text already what it should be.
    const stale = writing.map(m => m.id === 'a1' ? { ...m, agent: { ...m.agent!, live: '好的，开始写。' } } : m)
    const cleared = applyRunEvent(stale, { type: 'run', kind: 'delta', runId: 'run-1', text: '文</p>' }, live)
    expect(cleared).not.toBe(stale)
    expect(cleared[1].agent?.live).toBeUndefined()
    expect(cleared[1].content).toBe('Updating document...')
  })

  it('replaces the bubble\'s record at each step boundary and clears the live text', () => {
    const live = new Map<string, RunLive>()
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'delta', runId: 'run-1', text: 'Reading.' }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'step', runId: 'run-1', record: { status: 'running', steps: 1, trace: ['📖 read #2'], touched: [], timeline: [{ type: 'text', text: 'Reading.' }, { type: 'tool', line: '📖 read #2', ok: true }] } }, live)
    expect(out[1].agent?.steps).toBe(1)
    expect(out[1].agent?.live).toBeUndefined()
    expect(out[1].agent?.run).toEqual({ id: 'run-1', status: 'running' })
    expect(out[1].content).toContain('Reading.')
    expect(live.get('run-1')?.text).toBe('')
  })

  it('marks a paused run with why, and finishes with the server\'s content, record and reasoning', () => {
    const live = new Map<string, RunLive>()
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'paused', runId: 'run-1', record: { status: 'running', steps: 3, trace: ['a', 'a', 'a'], touched: [], timeline: [] },
      pause: { reason: 'repeating', message: 'same calls', steps: [] } }, live)
    expect(out[1].agent?.status).toBe('paused')
    expect(out[1].agent?.run?.pause?.reason).toBe('repeating')
    expect(bubbleStillWaiting(out[1])).toBe(true)
    out = applyRunEvent(out, { type: 'run', kind: 'finished', runId: 'run-1', status: 'done', run: run({ status: 'done' }),
      result: { content: '写完了。', record: { status: 'done', steps: 4, trace: ['a', 'a', 'a', '✏️ rewrote #1'], touched: [{ documentId: 'doc-1', titleAtRun: 'C1', kind: 'rewrite', changes: 1, failed: 0 }], timeline: [] }, reasoningItems: [{ type: 'reasoning', encrypted_content: 'x' }] } }, live)
    expect(out[1].content).toBe('写完了。')
    expect(out[1].agent?.status).toBe('done')
    expect(out[1].agent?.run).toEqual({ id: 'run-1', status: 'done' })
    expect(out[1].reasoningItems).toHaveLength(1)
    expect(bubbleStillWaiting(out[1])).toBe(false)
    expect(live.has('run-1')).toBe(false)
  })

  it('preserves pre-step progress when a synthetic started arrives after SSE progress, and clears it on step_started', () => {
    const live = new Map<string, RunLive>()
    // SSE `started` + `progress` arrive while POST /runs is still resolving.
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run({ record: { status: 'running', steps: 0, trace: [], touched: [], timeline: [] } }) }, live)
    out = applyRunEvent(out, { type: 'run', kind: 'progress', runId: 'run-1', line: '📝 Summarizing earlier conversation…' }, live)
    expect(out[1].content).toBe('📝 Summarizing earlier conversation…')
    // Synthetic `started` from POST /runs response must not wipe the live progress line.
    out = applyRunEvent(out, { type: 'run', kind: 'started', runId: 'run-1', run: run({ record: { status: 'running', steps: 0, trace: [], touched: [], timeline: [] } }) }, live)
    expect(out[1].content).toBe('📝 Summarizing earlier conversation…')
    expect(out[1].agent?.live).toBe('📝 Summarizing earlier conversation…')
    // Once step 1 actually begins, step_started clears the pre-step live entry without touching the bubble.
    expect(applyRunEvent(out, { type: 'run', kind: 'step_started', runId: 'run-1' }, live)).toBe(out)
    expect(live.get('run-1')).toEqual({ text: '', progress: null })
  })

  it('says the draft was kept when this tab stopped the run and kept it', () => {
    const live = new Map<string, RunLive>([['run-1', { text: '', progress: null, keptDraft: true }]])
    let out = applyRunEvent(base, { type: 'run', kind: 'started', runId: 'run-1', run: run() }, live)
    live.get('run-1')!.keptDraft = true
    out = applyRunEvent(out, { type: 'run', kind: 'finished', runId: 'run-1', status: 'stopped', run: run({ status: 'stopped' }),
      result: { content: 'Half.\n\n⏹️ Stopped.', record: { status: 'stopped', steps: 1, trace: [], touched: [], timeline: [] } } }, live)
    expect(out[1].content).toBe(`Half.\n\n${KEPT_DRAFT_NOTE}`)
    expect(out[1].agent).toBeUndefined()
  })
})

describe('the book event stream', () => {
  it('hands run events to the run listeners and never resyncs the book for them', async () => {
    const seen: unknown[] = []
    const off = onRunEvent(e => seen.push(e))
    const fetchFn = vi.fn()
    await applyBookEvent({ id: 1, type: 'run', kind: 'delta', documentId: undefined } as never, { bookId: 'book-1', fetchFn: fetchFn as never })
    off()
    expect(seen).toHaveLength(1)
    expect(fetchFn).not.toHaveBeenCalled()
  })

  // A phone suspends the stream in the background (2026-10-10): coming back
  // must reopen a stream that gave up and let the runs catch up.
  it('reopens a closed stream and asks the runs to catch up when the page comes back', async () => {
    vi.useFakeTimers()
    const sources: Array<{ url: string; readyState: number; close: () => void; onopen?: () => void; onerror?: () => void }> = []
    class FakeEventSource {
      static CLOSED = 2
      readyState = 1
      onopen?: () => void
      onerror?: () => void
      onmessage?: (m: unknown) => void
      url: string
      constructor(url: string) { this.url = url; sources.push(this) }
      close() { this.readyState = 2 }
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, json: async () => ({}) })))
    let catchUps = 0
    const off = onRunCatchUp(() => { catchUps++ })
    const disconnect = connectBookEvents('book-1')
    expect(sources).toHaveLength(1)

    // Back in the foreground with the stream still open: catch up only.
    document.dispatchEvent(new Event('visibilitychange'))
    window.dispatchEvent(new Event('focus'))
    vi.advanceTimersByTime(400)
    expect(catchUps).toBe(1)
    expect(sources).toHaveLength(1)

    // The stream gave up while hidden: reopened, and caught up.
    sources[0].readyState = 2
    document.dispatchEvent(new Event('visibilitychange'))
    vi.advanceTimersByTime(400)
    expect(sources).toHaveLength(2)
    expect(catchUps).toBe(2)

    // A reconnect after a drop catches up too.
    sources[1].onerror?.()
    sources[1].onopen?.()
    expect(catchUps).toBe(3)

    disconnect()
    document.dispatchEvent(new Event('visibilitychange'))
    vi.advanceTimersByTime(400)
    expect(catchUps).toBe(3)
    expect(sources[1].readyState).toBe(2)
    off()
    // The two resyncs asked for above run one after the other: let the second
    // finish on the stubbed fetch before the stub goes.
    await vi.advanceTimersByTimeAsync(0)
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })
})

describe('runUsageDelta', () => {
  it('counts what a run spent since the last report, never less than nothing', () => {
    expect(runUsageDelta(undefined, undefined)).toBeNull()
    const first = runUsageDelta(undefined, { promptTokens: 100, completionTokens: 10 })
    expect(first?.delta).toEqual({ promptTokens: 100, completionTokens: 10, cachedPromptTokens: 0 })
    const second = runUsageDelta(first!.total, { promptTokens: 250, completionTokens: 30, cachedPromptTokens: 90 })
    expect(second?.delta).toEqual({ promptTokens: 150, completionTokens: 20, cachedPromptTokens: 90 })
    // The same report again, or an older one: nothing to add.
    expect(runUsageDelta(second!.total, { promptTokens: 250, completionTokens: 30, cachedPromptTokens: 90 })).toBeNull()
    expect(runUsageDelta(second!.total, { promptTokens: 100, completionTokens: 10 })).toBeNull()
  })
})

describe('a pin set in another tab', () => {
  it('arrives with the chapter list, without touching the chapter text', async () => {
    useAppStore.setState({
      activeBookId: 'book-1', activeDocumentId: 'd1',
      documents: [
        { id: 'd1', title: '第一章', content: '<p>正文</p>', contentLoaded: true, createdAt: 't', updatedAt: 't', revision: 3 },
        { id: 'd2', title: '人物卡', content: '<p>卡</p>', contentLoaded: true, createdAt: 't', updatedAt: 't', revision: 1 }
      ]
    })
    const fetchFn = vi.fn(async () => ({ ok: true, json: async () => ({ documents: [
      { id: 'd1', title: '第一章', createdAt: 't', updatedAt: 't', revision: 3, pinned: false },
      { id: 'd2', title: '人物卡', createdAt: 't', updatedAt: 't', revision: 1, pinned: true }
    ] }) }))
    await applyBookEvent({ id: 2, type: 'document', kind: 'pinned', documentId: 'd2', revision: 1, clientId: 'other-tab' } as never, { bookId: 'book-1', fetchFn: fetchFn as never })
    const docs = useAppStore.getState().documents
    expect(docs.find(d => d.id === 'd2')?.pinned).toBe(true)
    expect(docs.find(d => d.id === 'd2')?.content).toBe('<p>卡</p>')
    expect(docs.find(d => d.id === 'd1')?.pinned ?? false).toBe(false)
    expect(fetchFn).toHaveBeenCalledTimes(1)
  })
})

describe('turnSpentSelection: did the turn rewrite the selection it was sent with', () => {
  const touched = (documentId: string, kind: 'edits' | 'rewrite' | 'selection' | 'created' | 'polished' | 'renamed') =>
    ({ status: 'done' as const, steps: 1, trace: [], touched: [{ documentId, titleAtRun: '第一章', kind, changes: 1, failed: 0 }], timeline: [] })

  it('is spent by a selection write', () => {
    expect(turnSpentSelection(touched('doc-1', 'selection'), 'doc-1')).toBe(true)
  })

  it('is spent by a whole rewrite or polish of its chapter, which may hide the selection write in the record', () => {
    expect(turnSpentSelection(touched('doc-1', 'rewrite'), 'doc-1')).toBe(true)
    expect(turnSpentSelection(touched('doc-1', 'polished'), 'doc-1')).toBe(true)
  })

  it('is kept by a turn that wrote nothing, edited around it, or wrote other chapters', () => {
    expect(turnSpentSelection(undefined, 'doc-1')).toBe(false)
    expect(turnSpentSelection({ status: 'done', steps: 1, trace: [], touched: [], timeline: [] }, 'doc-1')).toBe(false)
    expect(turnSpentSelection(touched('doc-1', 'edits'), 'doc-1')).toBe(false)
    expect(turnSpentSelection(touched('doc-1', 'renamed'), 'doc-1')).toBe(false)
    expect(turnSpentSelection(touched('doc-2', 'rewrite'), 'doc-1')).toBe(false)
    expect(turnSpentSelection(touched('doc-3', 'created'), 'doc-1')).toBe(false)
  })
})
