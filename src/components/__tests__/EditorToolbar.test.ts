/**
 * The editor toolbar and the bubble menu's content follow the EDITOR, not the
 * store.
 *
 * `useEditor` does not re-render its component on transactions, so a button
 * state computed while Editor renders is only as fresh as Editor's last
 * render. Every test here changes the editor through its own commands and
 * asserts on the buttons with no store write in between: it fails if the
 * toolbar reads editor state only at render time.
 *
 * Drives the real Editor against a real TipTap editor in jsdom.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, beforeEach, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import type { Editor as TipTapEditor } from '@tiptap/react'
import { Editor } from '../Editor'
import { useAppStore } from '../../store/useAppStore'

if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver
}

// jsdom has no layout. The bubble menu measures the selection when it shows
// (a caret inside a pending change shows it at once), which needs these three.
// Element.prototype.getBoundingClientRect is left alone on purpose: jsdom has
// it, and replacing it sends the Placeholder extension down a posAtCoords
// path that needs document.elementFromPoint.
const emptyRect = { x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, toJSON: () => ({}) } as DOMRect
const rectList = () => [emptyRect] as unknown as DOMRectList
type Stubbed = { target: object; key: string; had: boolean; previous: unknown }
const stubbed: Stubbed[] = []
const stub = (target: object, key: string, value: unknown) => {
  const had = Object.prototype.hasOwnProperty.call(target, key)
  stubbed.push({ target, key, had, previous: (target as Record<string, unknown>)[key] })
  Object.defineProperty(target, key, { value, configurable: true, writable: true })
}

beforeAll(() => {
  stub(Range.prototype, 'getClientRects', rectList)
  stub(Range.prototype, 'getBoundingClientRect', () => emptyRect)
  stub(Element.prototype, 'getClientRects', rectList)
})

afterAll(() => {
  for (const { target, key, had, previous } of stubbed.reverse()) {
    if (had) Object.defineProperty(target, key, { value: previous, configurable: true, writable: true })
    else delete (target as Record<string, unknown>)[key]
  }
  stubbed.length = 0
})

let root: Root | null = null
let container: HTMLDivElement | null = null
let storeWrites = vi.fn<() => void>()
let unsubscribe: (() => void) | null = null

const renderEditor = (content: string, onChange: (html: string) => void = () => {}) => {
  container = document.createElement('div')
  document.body.appendChild(container)
  act(() => {
    root = createRoot(container!)
    root.render(createElement(Editor, { content, onChange, documentId: 'doc-1' }))
  })
  const editor = useAppStore.getState().activeEditor
  if (!editor) throw new Error('Editor did not register itself as the active editor')
  // Everything after the mount must reach the buttons without the store.
  storeWrites = vi.fn<() => void>()
  unsubscribe = useAppStore.subscribe(storeWrites)
  return editor
}

/** A caret position inside the first text node that contains `word`. */
const inside = (editor: TipTapEditor, word: string): number => {
  let found = -1
  editor.state.doc.descendants((node, pos) => {
    if (found >= 0) return false
    const at = node.isText ? (node.text ?? '').indexOf(word) : -1
    if (at >= 0) found = pos + at + 1
    return true
  })
  if (found < 0) throw new Error(`"${word}" is not in the document`)
  return found
}

const caretInto = (editor: TipTapEditor, word: string) => {
  act(() => { editor.commands.setTextSelection(inside(editor, word)) })
}

const button = (title: string) =>
  document.querySelector<HTMLButtonElement>(`button[title="${title}"]`)

const toolbarButton = (title: string) => {
  const found = container!.querySelector<HTMLButtonElement>(`.editor-toolbar button[title="${title}"]`)
  if (!found) throw new Error(`No toolbar button titled "${title}"`)
  return found
}

const isActive = (title: string) => toolbarButton(title).classList.contains('active')

const click = (el: HTMLElement) => {
  act(() => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
}

beforeEach(() => {
  useAppStore.setState({ isStreaming: false, activeEditor: null, selectedText: '' })
})

afterEach(() => {
  unsubscribe?.()
  unsubscribe = null
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
})

describe('Editor toolbar — follows the editor without a store update', () => {
  it('marks Bold active while the caret is in bold text', () => {
    const editor = renderEditor('<p>plain words and <strong>heavy</strong> ones</p>')
    expect(isActive('Bold (Ctrl+B)')).toBe(false)

    caretInto(editor, 'heavy')
    expect(editor.isActive('bold')).toBe(true)
    expect(isActive('Bold (Ctrl+B)')).toBe(true)
    expect(toolbarButton('Bold (Ctrl+B)').className).toBe('btn-icon active')
    expect(toolbarButton('Bold (Ctrl+B)').style.color).toBe('var(--accent)')
    expect(isActive('Italic (Ctrl+I)')).toBe(false)

    caretInto(editor, 'plain')
    expect(isActive('Bold (Ctrl+B)')).toBe(false)
    expect(toolbarButton('Bold (Ctrl+B)').className).toBe('btn-icon ')
    expect(toolbarButton('Bold (Ctrl+B)').style.color).toBe('inherit')

    expect(storeWrites).not.toHaveBeenCalled()
  })

  it('follows a mark toggled at the caret', () => {
    const editor = renderEditor('<p>plain words</p>')
    caretInto(editor, 'plain')

    act(() => { editor.commands.toggleItalic() })
    expect(isActive('Italic (Ctrl+I)')).toBe(true)
    act(() => { editor.commands.toggleCode() })
    expect(isActive('Inline Code')).toBe(true)
    act(() => { editor.commands.toggleItalic() })
    expect(isActive('Italic (Ctrl+I)')).toBe(false)

    expect(storeWrites).not.toHaveBeenCalled()
  })

  it('follows the block the caret is in: headings, lists, quote', () => {
    const editor = renderEditor(
      '<h1>title</h1><h2>section</h2><h3>part</h3>' +
      '<ul><li><p>bullet</p></li></ul><ol><li><p>numbered</p></li></ol>' +
      '<blockquote><p>quoted</p></blockquote><p>plain</p>'
    )
    const titles = ['Heading 1', 'Heading 2', 'Heading 3', 'Bullet List', 'Numbered List', 'Blockquote']
    const activeTitles = () => titles.filter(isActive)

    caretInto(editor, 'title')
    expect(activeTitles()).toEqual(['Heading 1'])
    caretInto(editor, 'section')
    expect(activeTitles()).toEqual(['Heading 2'])
    caretInto(editor, 'part')
    expect(activeTitles()).toEqual(['Heading 3'])
    caretInto(editor, 'bullet')
    expect(activeTitles()).toEqual(['Bullet List'])
    caretInto(editor, 'numbered')
    expect(activeTitles()).toEqual(['Numbered List'])
    caretInto(editor, 'quoted')
    expect(activeTitles()).toEqual(['Blockquote'])
    caretInto(editor, 'plain')
    expect(activeTitles()).toEqual([])

    expect(storeWrites).not.toHaveBeenCalled()
  })

  it('enables Undo after an edit and Redo after undoing it', () => {
    const editor = renderEditor('<p>plain words</p>')
    const undo = toolbarButton('Undo (Ctrl+Z)')
    const redo = toolbarButton('Redo (Ctrl+Shift+Z)')
    expect(undo.disabled).toBe(true)
    expect(undo.style.opacity).toBe('0.35')
    expect(undo.style.cursor).toBe('default')
    expect(redo.disabled).toBe(true)

    caretInto(editor, 'plain')
    act(() => { editor.commands.insertContent('more ') })
    expect(undo.disabled).toBe(false)
    expect(undo.style.opacity).toBe('1')
    expect(undo.style.cursor).toBe('pointer')
    expect(redo.disabled).toBe(true)

    click(undo)
    expect(editor.getText()).toBe('plain words')
    expect(undo.disabled).toBe(true)
    expect(redo.disabled).toBe(false)
    expect(redo.style.opacity).toBe('1')

    click(redo)
    expect(undo.disabled).toBe(false)
    expect(redo.disabled).toBe(true)

    expect(storeWrites).not.toHaveBeenCalled()
  })

  it('shows the row and column buttons only while the caret is in a table', () => {
    const editor = renderEditor(
      '<p>plain</p><table><tbody><tr><th><p>head</p></th></tr><tr><td><p>cell</p></td></tr></tbody></table>'
    )
    const tableTitles = ['Add Row Below', 'Add Column Right', 'Delete Row', 'Delete Column', 'Delete Table']
    const shown = () => Array.from(container!.querySelectorAll('.editor-toolbar button'))
      .map(el => el.getAttribute('title') ?? '')
      .filter(title => tableTitles.includes(title))
    const insert = toolbarButton('Insert Table')

    caretInto(editor, 'plain')
    expect(shown()).toEqual([])
    expect(insert.disabled).toBe(false)
    expect(insert.style.opacity).toBe('1')

    caretInto(editor, 'cell')
    expect(shown()).toEqual(tableTitles)
    expect(insert.disabled).toBe(true)
    expect(insert.style.opacity).toBe('0.35')

    click(toolbarButton('Add Row Below'))
    expect(editor.getHTML().match(/<tr>/g)).toHaveLength(3)

    caretInto(editor, 'plain')
    expect(shown()).toEqual([])
    expect(insert.disabled).toBe(false)

    expect(storeWrites).not.toHaveBeenCalled()
  })
})

describe('Editor bubble menu — follows the editor without a store update', () => {
  it('offers Accept / Reject for the change the caret is in, and resolves that one', () => {
    const onChange = vi.fn()
    const editor = renderEditor(
      '<p>plain <ins data-diff-id="d1">added</ins> middle <del data-diff-id="d2">removed</del> end</p>',
      onChange
    )
    expect(button('Accept change')).toBeNull()

    caretInto(editor, 'added')
    expect(button('Accept change')).not.toBeNull()
    expect(button('Reject change')).not.toBeNull()
    expect(button('Polish selection')).toBeNull()
    expect(button('Accept change')!.closest('.editor-bubble-menu')).not.toBeNull()

    // The caret moves to the other change: the buttons must act on it.
    caretInto(editor, 'removed')
    click(button('Reject change')!)
    expect(editor.getHTML()).toBe('<p>plain <ins data-diff-id="d1" class="diff-addition">added</ins> middle removed end</p>')
    expect(onChange).toHaveBeenLastCalledWith(editor.getHTML())

    caretInto(editor, 'added')
    click(button('Accept change')!)
    expect(editor.getHTML()).toBe('<p>plain added middle removed end</p>')

    // No change left under the caret: nothing to accept.
    expect(button('Accept change')).toBeNull()

    expect(storeWrites).not.toHaveBeenCalled()
  })
})
