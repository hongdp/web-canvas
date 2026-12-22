/**
 * The editor's selection → the store's selectedText (selectionPublisher.ts),
 * driven by a real TipTap editor so the handler sees real transactions.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { Editor } from '@tiptap/core'
import StarterKit from '@tiptap/starter-kit'
import { createSelectionPublisher, SELECTION_SETTLE_MS, type SelectionPublisher } from '../selectionPublisher'
import { SILENT_PREVIEW_META } from '../../hooks/chat/selectionReplace'

let editor: Editor
let publisher: SelectionPublisher
let published: string[]

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  published = []
  publisher = createSelectionPublisher(html => { published.push(html) })
  editor = new Editor({
    element: document.createElement('div'), extensions: [StarterKit],
    content: '<p>原文。</p><p>改过。</p>',
    onSelectionUpdate: publisher.onSelectionUpdate
  })
})

afterEach(() => {
  if (!editor.isDestroyed) editor.destroy()
  vi.useRealTimers()
})

const select = (from: number, to: number) => editor.commands.setTextSelection({ from, to })

describe('createSelectionPublisher', () => {
  it('publishes a selection once, after it has stayed put', () => {
    // A drag: one selection update per tick.
    select(1, 2)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS - 1)
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS - 1)
    expect(published).toEqual([])
    vi.advanceTimersByTime(1)
    expect(published).toEqual(['原文'])
  })

  it('serializes a selection across blocks as HTML', () => {
    select(1, 9)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual(['<p>原文。</p><p>改过。</p>'])
  })

  it('skips a publish that would not change what was published', () => {
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    select(1, 2)
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual(['原文'])
  })

  it('publishes a collapse at once, and only when something was published', () => {
    editor.commands.setTextSelection(2)
    expect(published).toEqual([])
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    editor.commands.setTextSelection(2)
    expect(published).toEqual(['原文', ''])
    editor.commands.setTextSelection(3)
    expect(published).toEqual(['原文', ''])
  })

  it('drops a publish still waiting when the selection collapses first', () => {
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS - 1)
    editor.commands.setTextSelection(2)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual([])
  })

  it('never lets a silent preview transaction change the published selection', () => {
    select(1, 3)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    // The preview inserts over the selection (the editor maps the selection onto the new text)...
    editor.view.dispatch(editor.state.tr.insertText('新文', 1, 3).setMeta(SILENT_PREVIEW_META, true))
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    // ...and its settle puts the text back, collapsing the selection.
    editor.chain().setMeta(SILENT_PREVIEW_META, true).setContent('<p>原文。</p><p>改过。</p>', { emitUpdate: false }).run()
    expect(editor.state.selection.empty).toBe(true)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual(['原文'])
    // The same collapse made by the user still publishes ''.
    select(1, 3)
    editor.commands.setTextSelection(2)
    expect(published).toEqual(['原文', ''])
  })

  it('drops a publish still waiting when a silent transaction arrives', () => {
    // The insert falls inside a wider selection, so the selection survives it: a publish left
    // waiting would report the preview's text as the user's selection.
    select(1, 9)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS - 1)
    editor.view.dispatch(editor.state.tr.insertText('新文', 2, 3).setMeta(SILENT_PREVIEW_META, true))
    expect(editor.state.selection.empty).toBe(false)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual([])
  })

  it('cancel drops a publish still waiting', () => {
    select(1, 3)
    publisher.cancel()
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual([])
    // Nothing is left armed: a second cancel is harmless, and the next selection publishes.
    publisher.cancel()
    select(1, 4)
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual(['原文。'])
  })

  it('publishes nothing for an editor destroyed while a publish waited', () => {
    select(1, 3)
    editor.destroy()
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual([])
  })

  it('flush publishes the selection immediately and cancels any pending settle timer', () => {
    select(1, 3)
    expect(published).toEqual([])
    expect(publisher.flush(editor)).toBe('原文')
    expect(published).toEqual(['原文'])

    // Advancing past the debounce must not re-publish or trigger a duplicate write.
    vi.advanceTimersByTime(SELECTION_SETTLE_MS)
    expect(published).toEqual(['原文'])

    // Flushing again with the same non-empty selection still publishes (the store may have been cleared externally).
    expect(publisher.flush(editor)).toBe('原文')
    expect(published).toEqual(['原文', '原文'])

    // Flushing a collapsed or destroyed editor returns '' and skips once lastPublished is ''.
    editor.commands.setTextSelection(2)
    expect(publisher.flush(editor)).toBe('')
    expect(published).toEqual(['原文', '原文', ''])
    expect(publisher.flush(editor)).toBe('')
    expect(published).toEqual(['原文', '原文', ''])

    select(1, 4)
    editor.destroy()
    expect(publisher.flush(editor)).toBe('')
    expect(published).toEqual(['原文', '原文', ''])
  })
})
