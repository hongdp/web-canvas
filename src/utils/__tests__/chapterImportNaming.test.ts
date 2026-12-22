/**
 * The "<file> - Part N" rule for a chapter a splitter returned without a
 * title. Today's splitters always supply one ("Untitled Chapter"), so the
 * rule is driven here through a stubbed splitter.
 */
import { describe, it, expect, vi } from 'vitest'

vi.mock('../convert', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../convert')>()),
  splitHtmlToChapters: vi.fn(() => [
    { title: 'kept', content: '<p>a</p>' },
    { title: '   ', content: '<p>b</p>' },
    { title: '', content: '<p>c</p>' },
    { title: ' padded ', content: '<p>d</p>' },
  ]),
}))

import { importedFileToChapters } from '../chapterImport'

describe('importedFileToChapters — untitled chapters', () => {
  it('names a chapter with a blank title after the file and its position in the book', () => {
    expect(importedFileToChapters('book.v2.html', '<p>ignored</p>')).toEqual([
      { title: 'kept', content: '<p>a</p>' },
      { title: 'book.v2 - Part 2', content: '<p>b</p>' },
      { title: 'book.v2 - Part 3', content: '<p>c</p>' },
      // A title is trimmed on the way.
      { title: 'padded', content: '<p>d</p>' },
    ])
  })

  it('uses the whole file name when it has no extension to drop', () => {
    expect(importedFileToChapters('html', '<p>ignored</p>')[1].title).toBe('html - Part 2')
  })
})
