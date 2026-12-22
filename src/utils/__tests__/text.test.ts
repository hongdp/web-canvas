import { describe, it, expect } from 'vitest'
import { getTimestampId, chapterAttribute, newChapterAttribute, stripDocStatus } from '../text'

// The server-only text logic (markup parsing, edit matching, reply checks) is
// tested in Python: scripts/parity/fixtures/text_server.json holds these tests'
// former inputs as golden cases.

// ── getTimestampId ────────────────────────────────────────────────────────────
describe('getTimestampId', () => {
  it('returns a string with the given prefix', () => {
    const id = getTimestampId('doc')
    expect(id).toMatch(/^doc-\d+$/)
  })

  it('includes a numeric timestamp after the prefix', () => {
    const before = Date.now()
    const id = getTimestampId('x')
    const after = Date.now()
    const ts = parseInt(id.split('-')[1], 10)
    expect(ts).toBeGreaterThanOrEqual(before)
    expect(ts).toBeLessThanOrEqual(after)
  })

  it('handles an empty prefix', () => {
    const id = getTimestampId('')
    expect(id).toMatch(/^-\d+$/)
  })
})

// ── doc_status declaration ───────────────────────────────────────────────────
// The model declares what it did; the server checks the declaration against
// the markup. The bubble never shows it.
describe('stripDocStatus', () => {
  it('keeps the declaration out of the chat bubble', () => {
    expect(stripDocStatus('好了。\n<doc_status>updated</doc_status>')).toBe('好了。')
  })

  it('hides a declaration that is still arriving mid-stream', () => {
    // A lone trailing '<' is left alone: nothing distinguishes it from prose,
    // and it is visible for one chunk at most.
    for (const partial of ['<d', '<doc', '<doc_status', '<doc_status>', '<doc_status>unch']) {
      expect(stripDocStatus('好了。\n' + partial), partial).toBe('好了。')
    }
  })

  it('leaves ordinary trailing text alone', () => {
    expect(stripDocStatus('第三章写完了。')).toBe('第三章写完了。')
    expect(stripDocStatus('a < b')).toBe('a < b')
  })
})

// ── new_chapter: a canvas that creates its chapter ──────────────────────────
describe('new_chapter', () => {
  it('is its own attribute: never read as `chapter`', () => {
    expect(newChapterAttribute('<canvas new_chapter="第二章 进城">')).toBe('第二章 进城')
    expect(chapterAttribute('<canvas new_chapter="第二章 进城">')).toBeUndefined()
    expect(newChapterAttribute("<canvas new_chapter=' 尾声 '>")).toBe('尾声')
    expect(newChapterAttribute('<canvas new_chapter="">')).toBeUndefined()
    expect(newChapterAttribute('<canvas chapter="3">')).toBeUndefined()
  })
})
