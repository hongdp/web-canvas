/**
 * Editor.tsx ↔ store contract around the read-only toggle.
 *
 * TipTap's `setEditable(editable, emitUpdate = true)` emits a synthetic
 * `update` by default, and Editor.tsx's onUpdate publishes editor.getHTML()
 * to the store. The live LLM preview is written with emitUpdate:false so it
 * never reaches the store — flipping `isStreaming` (which toggles read-only)
 * must not undo that. Drives the real component against a real TipTap editor
 * in jsdom, since the leak lives in the wiring between the two.
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { Editor } from '../Editor'
import { useAppStore } from '../../store/useAppStore'
import { SILENT_PREVIEW_META } from '../../hooks/chat/selectionReplace'
import { SELECTION_SETTLE_MS } from '../selectionPublisher'

// jsdom has no ResizeObserver; the bubble menu's positioning wants one only
// when it shows, but a no-op keeps any code path from throwing on lookup.
if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver
}

let root: Root | null = null
let container: HTMLDivElement | null = null

const renderEditor = (onChange: (html: string) => void) => {
  container = document.createElement('div')
  document.body.appendChild(container)
  act(() => {
    root = createRoot(container!)
    root.render(createElement(Editor, {
      content: '<p>old text</p>',
      onChange,
      documentId: 'doc-1'
    }))
  })
  const editor = useAppStore.getState().activeEditor
  if (!editor) throw new Error('Editor did not register itself as the active editor')
  return editor
}

beforeEach(() => {
  useAppStore.setState({ isStreaming: false, activeEditor: null, selectedText: '' })
})

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
})

describe('Editor — read-only toggling while streaming', () => {
  it('publishes nothing to the store when isStreaming flips around a live preview', () => {
    const onChange = vi.fn()
    const editor = renderEditor(onChange)

    // A send: the editor goes read-only.
    act(() => { useAppStore.getState().setStreaming(true) })
    // The hook's live preview: a write that must stay out of the store.
    editor.chain().setMeta('addToHistory', false).setContent('<p>half-streamed draft</p>', { emitUpdate: false }).run()
    expect(editor.getHTML()).toBe('<p>half-streamed draft</p>')
    // Stop: streaming ends while the preview is still on screen.
    act(() => { useAppStore.getState().setStreaming(false) })

    expect(editor.isEditable).toBe(true)
    expect(onChange).not.toHaveBeenCalled()
  })

  it('still publishes real content changes', () => {
    const onChange = vi.fn()
    const editor = renderEditor(onChange)

    act(() => { editor.commands.setContent('<p>typed</p>') })

    expect(onChange).toHaveBeenCalledWith('<p>typed</p>')
  })
})

describe('Editor — re-renders from its parent', () => {
  it('dispatches no editor transaction when its parent re-renders it with unchanged content', () => {
    // The component re-renders whenever its parent does — on every keystroke,
    // through the `content` prop. A bubble-menu `shouldShow` re-created per
    // render made each re-render dispatch an "updateOptions" transaction
    // through every plugin. Each render here passes a fresh `onChange`, as a
    // parent's inline arrow would.
    const editor = renderEditor(vi.fn())
    const onTransaction = vi.fn()
    editor.on('transaction', onTransaction)

    for (let i = 0; i < 3; i++) {
      act(() => {
        root!.render(createElement(Editor, { content: '<p>old text</p>', onChange: () => {}, documentId: 'doc-1' }))
      })
    }

    expect(onTransaction).not.toHaveBeenCalled()
    editor.off('transaction', onTransaction)
  })
})

describe('Editor — the selection it publishes', () => {
  // jsdom has no layout; the bubble menu measures a non-empty selection (EditorToolbar.test.ts stubs the same).
  const emptyRect = { x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, toJSON: () => ({}) } as DOMRect
  const rectList = () => [emptyRect] as unknown as DOMRectList
  const stubs: Array<[object, string]> = [[Range.prototype, 'getClientRects'], [Range.prototype, 'getBoundingClientRect'], [Element.prototype, 'getClientRects']]
  const saved: Array<PropertyDescriptor | undefined> = []
  beforeAll(() => {
    for (const [target, key] of stubs) {
      saved.push(Object.getOwnPropertyDescriptor(target, key))
      Object.defineProperty(target, key, { value: key === 'getBoundingClientRect' ? () => emptyRect : rectList, configurable: true, writable: true })
    }
  })
  afterAll(() => {
    stubs.forEach(([target, key], i) => {
      const previous = saved[i]
      if (previous) Object.defineProperty(target, key, previous)
      else delete (target as Record<string, unknown>)[key]
    })
    saved.length = 0
  })

  const settle = () => act(async () => { await new Promise(resolve => setTimeout(resolve, SELECTION_SETTLE_MS + 50)) })

  it('publishes the user\'s selection, never one a run\'s silent preview moved or collapsed', async () => {
    const editor = renderEditor(vi.fn())
    act(() => { editor.commands.setTextSelection({ from: 1, to: 4 }) })
    await settle()
    const selected = useAppStore.getState().selectedText
    expect(selected).toContain('old')

    // A selection preview inserts over the selection: the editor maps the selection onto the new text.
    act(() => { editor.view.dispatch(editor.state.tr.insertText('new ', 1, 4).setMeta(SILENT_PREVIEW_META, true)) })
    await settle()
    expect(useAppStore.getState().selectedText).toBe(selected)
    // Its settle puts the stored text back, collapsing the selection.
    act(() => { editor.chain().setMeta(SILENT_PREVIEW_META, true).setContent('<p>old text</p>', { emitUpdate: false }).run() })
    expect(editor.state.selection.empty).toBe(true)
    await settle()
    expect(useAppStore.getState().selectedText).toBe(selected)

    // The user's own collapse still clears it at once.
    act(() => { editor.commands.setTextSelection({ from: 2, to: 5 }) })
    act(() => { editor.commands.setTextSelection(3) })
    expect(useAppStore.getState().selectedText).toBe('')
  })

  it('flushes the selection and document owner synchronously before quick-action events arrive', async () => {
    const editor = renderEditor(vi.fn())
    let seenDuringEvent: { text: string; docId: string | null; prompt: string } | null = null
    const onQuickAction = (e: Event) => {
      const s = useAppStore.getState()
      seenDuringEvent = { text: s.selectedText, docId: s.selectedDocumentId, prompt: (e as CustomEvent<string>).detail }
    }
    window.addEventListener('send-quick-action', onQuickAction)
    try {
      // Select text and wait only for BubbleMenu's updateDelay (~100ms), shorter than SELECTION_SETTLE_MS (200ms).
      act(() => { editor.commands.setTextSelection({ from: 1, to: 4 }) })
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 120)) })
      expect(useAppStore.getState().selectedText).toBe('')

      const expandBtn = document.querySelector<HTMLButtonElement>('button[title="Expand text"]')
      expect(expandBtn).not.toBeNull()
      act(() => { expandBtn!.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })

      expect(seenDuringEvent).toEqual({
        text: 'old',
        docId: 'doc-1',
        prompt: 'Elaborate on the selected text, adding more detail and depth.',
      })
    } finally {
      window.removeEventListener('send-quick-action', onQuickAction)
    }
  })

  it('re-publishes the live selection on quick action even after the store was cleared externally', async () => {
    const editor = renderEditor(vi.fn())
    let seenDuringEvent: { text: string; docId: string | null } | null = null
    const onQuickAction = () => {
      const s = useAppStore.getState()
      seenDuringEvent = { text: s.selectedText, docId: s.selectedDocumentId }
    }
    window.addEventListener('send-quick-action', onQuickAction)
    try {
      act(() => { editor.commands.setTextSelection({ from: 1, to: 4 }) })
      await settle()
      expect(useAppStore.getState().selectedText).toBe('old')

      // Simulate an external store clear (e.g. a Direct-mode run finishing without collapsing the editor).
      act(() => { useAppStore.getState().setSelectedText('') })
      expect(useAppStore.getState().selectedText).toBe('')

      const expandBtn = document.querySelector<HTMLButtonElement>('button[title="Expand text"]')
      expect(expandBtn).not.toBeNull()
      act(() => { expandBtn!.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })

      expect(seenDuringEvent).toEqual({ text: 'old', docId: 'doc-1' })
    } finally {
      window.removeEventListener('send-quick-action', onQuickAction)
    }
  })
})
