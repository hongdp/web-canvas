/**
 * The modal's document context is seeded when it opens. App hands it the
 * chapter's plain text only while the modal is open ('' otherwise, so a
 * closed modal costs nothing per keystroke): opening and the text arrive in
 * the same render, and the field must show that text's first 800 characters.
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { ImageGenerationModal } from '../ImageGenerationModal'

let root: Root | null = null
let container: HTMLDivElement | null = null

const render = (isOpen: boolean, documentContext: string, initialPrompt = '') => {
  if (!container) {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  }
  act(() => {
    root!.render(createElement(ImageGenerationModal, {
      isOpen,
      documentContext,
      initialPrompt,
      onClose: () => {},
      onInsertImage: () => {},
    }))
  })
}

const contextField = () =>
  container!.querySelector<HTMLTextAreaElement>('textarea[placeholder^="Paste relevant document excerpt"]')

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
  vi.useRealTimers()
})

describe('ImageGenerationModal — document context', () => {
  it('renders nothing while closed', () => {
    render(false, '')
    expect(container!.innerHTML).toBe('')
  })

  it('seeds the context with the first 800 characters when it opens', () => {
    vi.useFakeTimers()
    const text = 'a line of the chapter. '.repeat(60)
    expect(text.length).toBeGreaterThan(800)

    render(false, '')
    render(true, text, 'a lighthouse at dusk')

    expect(contextField()!.value).toBe(text.slice(0, 800))
    expect(container!.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('a lighthouse at dusk')
  })

  it('reseeds when the chapter changes while it is open', () => {
    vi.useFakeTimers()
    render(false, '')
    render(true, 'first text')
    expect(contextField()!.value).toBe('first text')

    render(true, 'first text, then more')
    expect(contextField()!.value).toBe('first text, then more')
  })

  it('takes the text of the moment each time it is opened', () => {
    vi.useFakeTimers()
    render(false, '')
    render(true, 'before')
    render(false, '')
    expect(container!.innerHTML).toBe('')

    render(true, 'after')
    expect(contextField()!.value).toBe('after')
  })

  it('opens with an empty context for an empty chapter', () => {
    vi.useFakeTimers()
    render(false, '')
    render(true, '')
    expect(contextField()!.value).toBe('')
  })
})
