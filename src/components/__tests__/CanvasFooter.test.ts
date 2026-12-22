/**
 * The footer's character count is computed from a deferred copy of the
 * chapter (so the whole-chapter parse stays off the keystroke's render). What
 * it shows once that render lands must be exactly the count of the text it
 * was given: chapterChars over the accepted reading of any pending diff.
 */
import { describe, it, expect, afterEach } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { CanvasFooter } from '../CanvasFooter'
import { chapterChars } from '../../utils/paragraphs'
import { stripDiffMarkup } from '../../utils/diff'

let root: Root | null = null
let container: HTMLDivElement | null = null

const render = (content: string) => {
  if (!container) {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  }
  act(() => {
    root!.render(createElement(CanvasFooter, { activeDoc: { title: 'chapter one', content } }))
  })
}

const shownCount = () => container!.querySelector('.footer-words')!.textContent

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
})

const PIXEL = 'data:image/png;base64,iVBORw0KGgo='

const SAMPLES: Record<string, string> = {
  'plain paragraphs and a heading':
    '<h1>first heading</h1><p>one short line.</p><p>another line, with punctuation!</p>',
  'a list counted by item':
    '<p>before the list</p><ul><li><p>first entry</p></li><li><p>second entry</p></li></ul><ol><li>third</li></ol>',
  'a table read as pipe rows':
    '<table><tbody><tr><th><p>name</p></th><th><p>count</p></th></tr><tr><td><p>apples</p></td><td><p>12</p></td></tr></tbody></table><p>after the table</p>',
  'images alone and inside a paragraph':
    `<p><img src="${PIXEL}" alt="a picture"></p><p>text beside a picture <img src="${PIXEL}"></p><p>{{IMAGE_PLACEHOLDER_3}}</p>`,
  'pending diff markup':
    '<p>kept words <del data-diff-id="d1" class="diff-deletion">removed words</del><ins data-diff-id="d1" class="diff-addition">added words</ins> and the rest</p>'
    + '<p><ins data-diff-id="d2" class="diff-addition">a whole new paragraph</ins></p>'
    + '<table><tbody><tr data-diff-row="added" data-diff-id="d3"><td><p>new row</p></td></tr><tr><td><p>old row</p></td></tr></tbody></table>',
  'entities, line breaks and empty blocks':
    '<p>a &amp; b &lt;c&gt;&nbsp;d</p><p></p><p>line one<br>line two</p><blockquote><p>quoted</p></blockquote>',
  'an empty chapter': '',
}

describe('CanvasFooter — character count', () => {
  for (const [name, html] of Object.entries(SAMPLES)) {
    it(`shows the chapter's count for ${name}`, () => {
      render(html)
      expect(shownCount()).toBe(`Chars: ${chapterChars(stripDiffMarkup(html))}`)
    })
  }

  it('counts a known chapter as its tools would', () => {
    render('<p>abc</p><ul><li>de</li></ul><p><del data-diff-id="d1">xx</del><ins data-diff-id="d1">fgh</ins></p>')
    expect(shownCount()).toBe('Chars: 8')
  })

  it('follows the text when the chapter changes', () => {
    const samples = Object.values(SAMPLES)
    render(samples[0])
    for (const html of samples.slice(1)) {
      render(html)
      expect(shownCount()).toBe(`Chars: ${chapterChars(stripDiffMarkup(html))}`)
    }
    render('<p>abcd</p>')
    expect(shownCount()).toBe('Chars: 4')
  })

  it('keeps the chapter name and the other stats on the changed render', () => {
    render('<p>abcd</p>')
    expect(container!.querySelector('.footer-chapter')!.textContent).toBe('Active Chapter: chapter one')
    expect(container!.querySelector('.footer-tokens')).not.toBeNull()
  })

  it('shows no storage size (it was a constant "0 B")', () => {
    render('<p>abcd</p>')
    expect(container!.querySelector('.footer-storage')).toBeNull()
    expect(container!.textContent).not.toContain('Storage')
    // The separators sit between the stats shown: none is left dangling at the end.
    expect(container!.querySelector('.footer-stats')!.lastElementChild!.className).not.toContain('footer-sep')
  })
})
