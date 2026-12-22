import { describe, it, expect, afterEach } from 'vitest'
import { Editor } from '@tiptap/core'
import StarterKit from '@tiptap/starter-kit'
import { CanvasTableExtensions, DiffAddition, DiffDeletion } from '../../components/editorExtensions'
import { diffHtml, stripDiffMarkup } from '../diff'
import { applyDiffRanges, collectDiffRanges, resolveDiffMarkupInHtml, type DiffAction } from '../diffResolution'

/**
 * Tables under review (docs/features/tables.md): a pending change to a table
 * must stay a table in the editor, and Accept / Reject must leave exactly the
 * new or the old table — rows as rows, never loose text or emptied cells.
 * Driven through a real editor with the app's table nodes, because the
 * failure this guards against was the parser moving a removed row's text out
 * of the table.
 */
let editor: Editor | null = null

const makeEditor = (content: string) => {
  editor = new Editor({
    element: document.createElement('div'),
    extensions: [StarterKit.configure({ strike: false }), DiffAddition, DiffDeletion, ...CanvasTableExtensions],
    content: '<p></p>'
  })
  // As the app loads content: through a transaction, so the table plugin's
  // fixTables runs (constructor content skips it and hid a padded column).
  editor.commands.setContent(content, { emitUpdate: false })
  return editor
}

afterEach(() => {
  editor?.destroy()
  editor = null
})

/** The editor's own serialization of some HTML. */
const canonical = (html: string) => {
  const e = makeEditor(html)
  const out = trimTrailing(e.getHTML())
  e.destroy()
  editor = null
  return out
}

const resolve = (e: Editor, action: DiffAction, diffId?: string) => {
  const tr = e.state.tr
  applyDiffRanges(tr, e.state.schema, collectDiffRanges(e.state.doc, action, diffId))
  e.view.dispatch(tr)
  return trimTrailing(e.getHTML())
}

/** StarterKit's trailing-node plugin adds an empty paragraph after a final table on any dispatch. */
const trimTrailing = (html: string) => html.replace(/<p><\/p>$/, '')

const table = (rows: string[][]) =>
  '<table><tbody>' +
  rows.map((r, i) => '<tr>' + r.map(c => (i === 0 ? `<th><p>${c}</p></th>` : `<td><p>${c}</p></td>`)).join('') + '</tr>').join('') +
  '</tbody></table>'

const BASE = table([['name', 'kind'], ['apple', 'fruit'], ['carrot', 'root']])

const CHANGES: Record<string, string> = {
  'a cell edited': table([['name', 'kind'], ['apple', 'tree fruit'], ['carrot', 'root']]),
  'a row added': table([['name', 'kind'], ['apple', 'fruit'], ['pear', 'fruit'], ['carrot', 'root']]),
  'a row removed': table([['name', 'kind'], ['carrot', 'root']]),
  'a row replaced and one added': table([['name', 'kind'], ['plum', 'stone'], ['pear', 'fruit'], ['carrot', 'root']]),
  'a column added': table([['name', 'kind', 'color'], ['apple', 'fruit', 'red'], ['carrot', 'root', 'orange']]),
  'a column removed': table([['name'], ['apple'], ['carrot']]),
  'a column added and a row changed': table([['name', 'kind', 'color'], ['plum', 'stone', 'red'], ['carrot', 'root', 'orange']]),
  'the table replaced by text': '<p>no table now</p>',
  'a table added after text': `${BASE}<p>after</p>${table([['a', 'b'], ['c', 'd']])}`
}

describe('diffHtml on tables', () => {
  for (const [name, updated] of Object.entries(CHANGES)) {
    it(`${name}: Accept gives the new table, Reject the old`, () => {
      const before = canonical(BASE)
      const after = canonical(updated)
      const diffed = diffHtml(before, after)

      expect(resolve(makeEditor(diffed), 'accept')).toBe(after)
      editor?.destroy()
      expect(resolve(makeEditor(diffed), 'reject')).toBe(before)
      editor?.destroy()
      // Without an editor, the string resolvers agree with it.
      expect(canonical(resolveDiffMarkupInHtml(diffed, 'accept'))).toBe(after)
      expect(canonical(resolveDiffMarkupInHtml(diffed, 'reject'))).toBe(before)
      // What the model reads of a pending change is the accepted text.
      expect(canonical(stripDiffMarkup(diffed))).toBe(after)
    })
  }

  it('keeps a removed row inside the table, marked as a removed row', () => {
    const diffed = diffHtml(canonical(BASE), canonical(CHANGES['a row removed']))
    const html = makeEditor(diffed).getHTML()
    expect(html).toMatch(/^<table>/)
    expect(html).toContain('<tr data-diff-row="delete" data-diff-id="')
    expect(html).toMatch(/<del [^>]*class="diff-deletion"[^>]*>apple<\/del>/)
  })

  it('shows a column change as the old table removed and the new one added', () => {
    const diffed = diffHtml(canonical(BASE), canonical(CHANGES['a column added']))
    expect(diffed.match(/<table>/g)).toHaveLength(2)
    // No row of one width sits in a table of another, so nothing gets padded.
    const loaded = makeEditor(diffed).getHTML()
    expect(loaded.match(/<th>|<td>/g)).toHaveLength(6 + 9)
  })

  it('keeps a row change next to a rowspan cell exact', () => {
    const before = canonical('<table><tr><td rowspan="2">a</td><td>b</td></tr><tr><td>c</td></tr><tr><td>d</td><td>e</td></tr></table>')
    const after = canonical('<table><tr><td rowspan="2">a</td><td>b</td></tr><tr><td>c</td></tr></table>')
    const diffed = diffHtml(before, after)
    expect(trimTrailing(resolve(makeEditor(diffed), 'accept'))).toBe(after)
    editor?.destroy()
    expect(trimTrailing(resolve(makeEditor(diffed), 'reject'))).toBe(before)
  })

  it('diffs an edited cell inside the cell, with no row marker', () => {
    const diffed = diffHtml(canonical(BASE), canonical(CHANGES['a cell edited']))
    expect(diffed).not.toContain('data-diff-row')
    expect(diffed).toContain('<ins class="diff-addition"')
  })

  it('lines rows up by their text, not their markup', () => {
    // A model writes bare cells; the editor stores <td><p>…</p></td>.
    const bare = '<table><tr><th>name</th><th>kind</th></tr><tr><td>apple</td><td>fruit</td></tr><tr><td>carrot</td><td>root</td></tr></table>'
    const diffed = diffHtml(canonical(BASE), bare)
    expect(diffed).not.toContain('data-diff-id')
  })

  it('resolves one hunk of a table and leaves the other pending', () => {
    const before = canonical(BASE)
    const after = canonical(table([['name', 'kind'], ['apple', 'tree fruit'], ['carrot', 'root'], ['pear', 'fruit']]))
    const e = makeEditor(diffHtml(before, after))
    const rowId = /data-diff-row="insert" data-diff-id="([^"]+)"/.exec(e.getHTML())?.[1]
    expect(rowId).toBeTruthy()
    const html = resolve(e, 'reject', rowId)
    expect(html).not.toContain('data-diff-row')
    expect(html).toContain('tree')
    expect(html).toContain('data-diff-id')
  })

  it('a pasted table never carries editor bookkeeping into the stored HTML', () => {
    expect(canonical('<table><tr><td colspan="2">wide</td></tr><tr><td>a</td><td>b</td></tr></table>'))
      .toBe('<table><tbody><tr><td colspan="2"><p>wide</p></td></tr><tr><td><p>a</p></td><td><p>b</p></td></tr></tbody></table>')
  })
})
