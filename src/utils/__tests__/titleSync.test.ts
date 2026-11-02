import { describe, it, expect } from 'vitest'
import { leadingH1Text, titleFollowingHeading, contentWithRenamedHeading, reviewedH1Text, headingUnderReview, headerRenameCommit } from '../titleSync'

describe('leadingH1Text', () => {
  it('reads a leading h1', () => {
    expect(leadingH1Text('<h1>第一章：雪夜</h1><p>正文</p>')).toBe('第一章：雪夜')
  })
  it('ignores an h1 that is not first', () => {
    expect(leadingH1Text('<p>intro</p><h1>Later</h1>')).toBeNull()
  })
  it('returns null for empty headings and no heading', () => {
    expect(leadingH1Text('<h1>   </h1><p>x</p>')).toBeNull()
    expect(leadingH1Text('<p>x</p>')).toBeNull()
  })
})

describe('titleFollowingHeading', () => {
  const doc = (h1: string) => `<h1>${h1}</h1><p>正文内容</p>`

  it('follows the heading when the heading itself changed', () => {
    expect(titleFollowingHeading(doc('旧标题'), doc('新标题'), '旧标题')).toBe('新标题')
  })

  it('follows a heading typed into a document that had none', () => {
    expect(titleFollowingHeading('<p>x</p>', doc('First Heading'), 'Chapter 1')).toBe('First Heading')
  })

  it('never touches the title while the heading is untouched (nothing is migrated)', () => {
    // A title that differs from its heading — a book from before the title-is-
    // the-heading rule — stays as it is while only the body changes: typing in
    // the body never rewrites it. (The first, unconditional sync returned
    // '旧标题' here.)
    const before = doc('旧标题')
    const after = doc('旧标题') + '<p>再补一句</p>'
    expect(titleFollowingHeading(before, after, '新章节名')).toBeNull()
  })

  it('leaves the title alone when heading and title already agree', () => {
    expect(titleFollowingHeading(doc('同名'), doc('同名'), '同名')).toBeNull()
  })

  it('never clears a title when the h1 is deleted', () => {
    expect(titleFollowingHeading(doc('标题'), '<p>只剩正文</p>', '标题')).toBeNull()
  })

  it('takes the heading once it changes, even over a title that differed', () => {
    // The title IS the heading: the first change to the heading ends the mismatch.
    expect(titleFollowingHeading(doc('旧标题'), doc('最终标题'), '新章节名')).toBe('最终标题')
  })

  describe('the title is the reviewed leading heading', () => {
    const body = '<p>Body text.</p>'
    const pendingNew = `<h1><ins class="diff-addition" data-diff-id="d1">Chapter Two: The Road</ins></h1>${body}`
    const pendingChange = `<h1><del class="diff-deletion" data-diff-id="d2">Old Name</del><ins class="diff-addition" data-diff-id="d3">New Name</ins></h1>${body}`

    it('does not take a heading while it is pending', () => {
      expect(titleFollowingHeading(body, pendingNew, 'Chapter Two')).toBeNull()
      expect(titleFollowingHeading(pendingNew, pendingNew + '<p>typed</p>', 'Chapter Two')).toBeNull()
      expect(titleFollowingHeading(`<h1>Old Name</h1>${body}`, pendingChange, 'Old Name')).toBeNull()
    })

    it('takes the heading on Accept, keeps the old one on Reject', () => {
      expect(titleFollowingHeading(pendingNew, `<h1>Chapter Two: The Road</h1>${body}`, 'Chapter Two')).toBe('Chapter Two: The Road')
      expect(titleFollowingHeading(pendingNew, body, 'Chapter Two')).toBeNull()
      expect(titleFollowingHeading(pendingChange, `<h1>New Name</h1>${body}`, 'Old Name')).toBe('New Name')
      expect(titleFollowingHeading(pendingChange, `<h1>Old Name</h1>${body}`, 'Old Name')).toBeNull()
    })

    it('a heading and an epigraph inserted above an existing heading: Accept gives the new, Reject the old', () => {
      const existing = `<h1>Old</h1>${body}`
      const pending = `<h1><ins data-diff-id="t">New</ins></h1><p><ins data-diff-id="t">An epigraph.</ins></p>${existing}`
      expect(titleFollowingHeading(existing, pending, 'Old')).toBeNull()
      expect(titleFollowingHeading(pending, `<h1>New</h1><p>An epigraph.</p>${existing}`, 'Old')).toBe('New')
      expect(titleFollowingHeading(pending, existing, 'Old')).toBeNull()
    })

    it('follows Undo after Accept back to the old heading', () => {
      expect(titleFollowingHeading(`<h1>New Name</h1>${body}`, pendingChange, 'New Name')).toBe('Old Name')
    })

    it('follows accepting one hunk of several', () => {
      const multi = `<h1>Chapter <del data-diff-id="t">2:</del><ins data-diff-id="t">3:</ins> The<ins data-diff-id="t"> Long</ins> Road</h1>${body}`
      expect(titleFollowingHeading(multi, `<h1>Chapter 3: The<ins data-diff-id="t"> Long</ins> Road</h1>${body}`, 'Chapter 2: The Road')).toBe('Chapter 3: The Road')
    })

    it('leaves a title that differs from an unchanged heading alone (no migration)', () => {
      expect(titleFollowingHeading(`<h1>Heading</h1>${body}`, `<h1>Heading</h1>${body}<p>More.</p>`, 'An older title')).toBeNull()
      expect(titleFollowingHeading(`<h1>Heading</h1>${body}`, `<h1>Heading, changed</h1>${body}`, 'An older title')).toBe('Heading, changed')
    })
  })
})

describe('reviewedH1Text', () => {
  it('reads the accepted heading, skipping one that is all pending addition', () => {
    expect(reviewedH1Text('<h1>Plain</h1>')).toBe('Plain')
    expect(reviewedH1Text('<h1><ins data-diff-id="t">New</ins></h1><p>x</p>')).toBeNull()
    expect(reviewedH1Text('<h1><del data-diff-id="t">Old</del><ins data-diff-id="t">New</ins></h1>')).toBe('Old')
    expect(reviewedH1Text('<h1><ins data-diff-id="t">Added</ins></h1><h1>Below</h1>')).toBe('Below')
    expect(reviewedH1Text('<h1>   </h1><h1>Second</h1>')).toBeNull()
  })
})

describe('headingUnderReview', () => {
  it('is true while the leading heading carries a pending change', () => {
    expect(headingUnderReview('<h1><ins data-diff-id="t">New</ins></h1><p>x</p>')).toBe(true)
    expect(headingUnderReview('<h1><del data-diff-id="t">Old</del><ins data-diff-id="t">New</ins></h1>')).toBe(true)
    expect(headingUnderReview('<h1><ins data-diff-id="t">New</ins></h1><h1>Old</h1>')).toBe(true)
    expect(headingUnderReview('<h1>Plain</h1><p><ins data-diff-id="t">body</ins></p>')).toBe(false)
    expect(headingUnderReview('<p>none</p>')).toBe(false)
    // Plain <ins>/<del> (pasted or typed) is styling, not review markup: renaming is not held.
    expect(headingUnderReview('<h1>Text <ins>underlined</ins> <del>struck</del></h1>')).toBe(false)
    expect(reviewedH1Text('<h1>Text <ins>underlined</ins></h1>')).toBe('Text underlined')
    // A heading replaced by one with other attributes: the old text is a bare <del> before it.
    expect(headingUnderReview('<del class="diff-deletion" data-diff-id="r">Old</del><h1 style="text-align: center"><ins class="diff-addition" data-diff-id="r">New</ins></h1>')).toBe(true)
    // A pending picture far longer than any byte window still does not hide the heading below it.
    const picture = `<p><ins class="diff-addition" data-diff-id="i"><img src="data:image/png;base64,${'A'.repeat(6000)}"></ins></p>`
    expect(reviewedH1Text(`${picture}<h1>Below</h1>`)).toBe('Below')
    expect(headingUnderReview(`${picture}<h1>Below</h1>`)).toBe(true)
    // An empty plain <ins> is not a pending heading to read past.
    expect(reviewedH1Text('<h1><ins></ins></h1><h1>Second</h1>')).toBeNull()
  })
})

describe('contentWithRenamedHeading (rename → h1 linkage)', () => {
  it('rewrites a leading h1 to the committed title', () => {
    expect(contentWithRenamedHeading('<h1>旧标题</h1><p>正文</p>', '新章节名'))
      .toBe('<h1>新章节名</h1><p>正文</p>')
  })
  it('preserves h1 attributes', () => {
    expect(contentWithRenamedHeading('<h1 id="t">Old</h1><p>x</p>', 'New'))
      .toBe('<h1 id="t">New</h1><p>x</p>')
  })
  it('escapes markup-significant characters in the title', () => {
    expect(contentWithRenamedHeading('<h1>Old</h1><p>x</p>', 'A <b> & B'))
      .toBe('<h1>A &lt;b&gt; &amp; B</h1><p>x</p>')
  })
  it('does not insert a heading into a document that has none', () => {
    expect(contentWithRenamedHeading('<p>只有正文</p>', '新章节名')).toBeNull()
  })
  it('is a no-op when the heading already matches', () => {
    expect(contentWithRenamedHeading('<h1>同名</h1><p>x</p>', '同名')).toBeNull()
  })
  it('refuses to rewrite a heading holding pending diff markup', () => {
    const c = '<h1><span data-diff-id="d1" class="diff-addition">Old</span></h1><p>x</p>'
    expect(contentWithRenamedHeading(c, 'New')).toBeNull()
  })
  it('ignores empty titles', () => {
    expect(contentWithRenamedHeading('<h1>Old</h1><p>x</p>', '   ')).toBeNull()
  })

  it('round-trips with titleFollowingHeading without fighting', () => {
    // Rename commits → h1 rewritten; the editor then reports that content.
    // The follow logic must see heading==title and leave everything alone.
    const before = '<h1>旧标题</h1><p>正文</p>'
    const after = contentWithRenamedHeading(before, '新章节名')!
    expect(titleFollowingHeading(before, after, '新章节名')).toBeNull()
  })
})

describe('headerRenameCommit (the header input on blur)', () => {
  it('writes nothing when the title did not change during the focus (no migration)', () => {
    expect(headerRenameCommit('<h1>Heading</h1><p>x</p>', 'A differing title', 'A differing title')).toBeNull()
    expect(headerRenameCommit('<h1>Heading</h1><p>x</p>', null, 'Anything')).toBeNull()
  })
  it('rewrites the heading on a rename, keeping a version when the heading read something else', () => {
    expect(headerRenameCommit('<h1>Old</h1><p>x</p>', 'Old', 'New')).toEqual({ content: '<h1>New</h1><p>x</p>', keepVersion: false })
    expect(headerRenameCommit('<h1>Heading</h1><p>x</p>', 'A differing title', 'New')).toEqual({ content: '<h1>New</h1><p>x</p>', keepVersion: true })
  })
})
