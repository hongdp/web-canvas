import { describe, it, expect } from 'vitest'
import { importedFileToHtml, importedFileToChapters, MAX_IMPORT_BYTES } from '../chapterImport'
import {
  markdownToHtml,
  txtToHtml,
  sanitizeHtml,
  splitHtmlToChapters,
  splitMarkdownToChapters,
  splitTxtToChapters,
} from '../convert'

const MARKDOWN = '# first part\n\nsome *words* here\n\n---\n\n# second part\n\nmore words'
const HTML = '<h1>first part</h1><p>some words</p><script>bad()</script><hr><h1>second part</h1><p>more words</p>'
const TEXT = 'first part\n==========\nsome words here\n\nsecond part\n===========\nmore words'

describe('MAX_IMPORT_BYTES', () => {
  it('is 10 MB', () => {
    expect(MAX_IMPORT_BYTES).toBe(10 * 1024 * 1024)
  })
})

describe('importedFileToHtml', () => {
  it('reads Markdown by extension, whatever its case', () => {
    for (const name of ['notes.md', 'notes.markdown', 'notes.MD', 'notes.Markdown']) {
      expect(importedFileToHtml(name, MARKDOWN)).toEqual({ title: 'notes', html: markdownToHtml(MARKDOWN) })
    }
  })

  it('sanitizes an HTML file', () => {
    for (const name of ['page.html', 'page.htm', 'page.HTML']) {
      const out = importedFileToHtml(name, HTML)
      expect(out).toEqual({ title: 'page', html: sanitizeHtml(HTML) })
      expect(out.html).not.toContain('<script')
    }
  })

  it('reads anything else as plain text', () => {
    expect(importedFileToHtml('draft.txt', TEXT)).toEqual({ title: 'draft', html: txtToHtml(TEXT) })
    expect(importedFileToHtml('draft.rtf', TEXT)).toEqual({ title: 'draft', html: txtToHtml(TEXT) })
    // Markdown-looking text in a .txt file stays text.
    expect(importedFileToHtml('draft.txt', MARKDOWN).html).toBe(txtToHtml(MARKDOWN))
  })

  it('titles the chapter by the name up to its LAST dot', () => {
    expect(importedFileToHtml('part.one.final.md', 'x').title).toBe('part.one.final')
    expect(importedFileToHtml('trailing.', 'x').title).toBe('trailing')
  })

  it('keeps the whole name when nothing precedes the dot, or there is none', () => {
    expect(importedFileToHtml('.md', 'x').title).toBe('.md')
    expect(importedFileToHtml('.hidden', 'x').title).toBe('.hidden')
    expect(importedFileToHtml('plain', 'x')).toEqual({ title: 'plain', html: txtToHtml('x') })
  })

  it('takes a dotless name as its own extension', () => {
    // "md" has no dot: split('.').pop() is the whole name, so it reads as Markdown.
    expect(importedFileToHtml('md', '# heading')).toEqual({ title: 'md', html: markdownToHtml('# heading') })
    expect(importedFileToHtml('HTML', '<p>a</p>')).toEqual({ title: 'HTML', html: sanitizeHtml('<p>a</p>') })
  })
})

describe('importedFileToChapters', () => {
  it('splits each kind of file with its own splitter', () => {
    expect(importedFileToChapters('book.md', MARKDOWN)).toEqual(splitMarkdownToChapters(MARKDOWN))
    expect(importedFileToChapters('book.html', HTML)).toEqual(splitHtmlToChapters(HTML))
    expect(importedFileToChapters('book.txt', TEXT)).toEqual(splitTxtToChapters(TEXT))
    expect(importedFileToChapters('book.md', MARKDOWN).map(c => c.title)).toEqual(['first part', 'second part'])
    expect(importedFileToChapters('book.htm', HTML).map(c => c.title)).toEqual(['first part', 'second part'])
    expect(importedFileToChapters('book.txt', TEXT).map(c => c.title)).toEqual(['first part', 'second part'])
  })

  it('falls back to one chapter named after the file when nothing splits out', () => {
    // An empty HTML file splits into no chapters at all.
    expect(splitHtmlToChapters('')).toEqual([])
    expect(importedFileToChapters('empty.html', '')).toEqual([{ title: 'empty', content: sanitizeHtml('') }])
    expect(importedFileToChapters('blank.html', '  \n ')).toEqual([{ title: 'blank', content: sanitizeHtml('  \n ') }])
  })
})
