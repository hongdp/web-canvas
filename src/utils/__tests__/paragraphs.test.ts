import { describe, it, expect } from 'vitest'
import { chapterParagraphs, chapterChars } from '../paragraphs'

describe('chapterParagraphs', () => {
  it('numbers every non-empty top-level block, headings and images included', () => {
    const paras = chapterParagraphs('<h1>标题</h1><p>一。</p><p></p><p><img src="x"></p><ul><li>a</li><li>b</li></ul>loose')
    expect(paras.map(p => [p.number, p.kind, p.text])).toEqual([
      [1, 'heading', '标题'],
      [2, 'paragraph', '一。'],
      [3, 'image', ''],
      // Each list entry on its own (a card's fields were once one ¶).
      [4, 'item', 'a'],
      [5, 'item', 'b'],
      [6, 'paragraph', 'loose']
    ])
  })

  it('treats an image placeholder token as an image', () => {
    expect(chapterParagraphs('<p>{{IMAGE_PLACEHOLDER_3}}</p>')[0].kind).toBe('image')
  })

  // An image at the end of a text paragraph used to vanish from the text
  // view, so a model that grepped for it reported it lost (2026-10-11).
  it('marks a text paragraph that carries an image', () => {
    const [p, mixed] = chapterParagraphs('<p>Plain.</p><p>She smiled at the camera. <img src="pic"></p>')
    expect(p.image).toBeUndefined()
    expect(mixed).toMatchObject({ kind: 'paragraph', text: 'She smiled at the camera.', image: true })
  })
})

describe('chapterChars', () => {
  // The one length the footer and the write tools both state (CanvasFooter).
  it('counts every character of the paragraphs\' text, punctuation included, not the markup or the gaps between blocks', () => {
    expect(chapterChars('<h1>第三章</h1>\n<p>“你来了。”她说……</p>\n<p>Hello, world!</p><p><img src="x"></p>')).toBe(3 + 10 + 13)
  })
})
