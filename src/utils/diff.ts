interface DiffItem {
  type: 'equal' | 'insert' | 'delete'
  value: string
}

/**
 * Checks if a token is an HTML tag.
 */
function isTag(token: string): boolean {
  return token.startsWith('<') && token.endsWith('>')
}

/**
 * An `<img>` is content, not structure: it is marked like text.
 *
 * Problem: an inserted image was emitted as a bare tag outside any `<ins>`,
 *   so "Reject" kept a picture the model had placed (an image copied from
 *   another chapter stayed after its paragraph was rejected); a deleted image
 *   was dropped like any tag, so it vanished without showing as a deletion and
 *   "Reject" could not bring it back (2026-10-18).
 * Fix: an image token goes inside the group's `<ins>` / `<del>` like a word.
 *   CustomImage is an inline node, so the editor's diff marks cover it and
 *   accept/reject resolve it with the text around it.
 */
function isImageTag(token: string): boolean {
  return /^<img\b/i.test(token)
}

/** A token the review markup carries: text, or an image. */
const isMarkedContent = (token: string): boolean => !isTag(token) || isImageTag(token)

/**
 * Runs the Longest Common Subsequence (LCS) algorithm to find the edits.
 * Since prefix/suffix optimization is applied first, the inputs here are typically small.
 */
function computeLcs(X: string[], Y: string[]): DiffItem[] {
  const m = X.length
  const n = Y.length
  
  // DP Table for LCS lengths
  const L: number[][] = Array(m + 1)
    .fill(0)
    .map(() => Array(n + 1).fill(0))

  for (let i = 0; i <= m; i++) {
    for (let j = 0; j <= n; j++) {
      if (i === 0 || j === 0) {
        L[i][j] = 0
      } else if (X[i - 1] === Y[j - 1]) {
        L[i][j] = L[i - 1][j - 1] + 1
      } else {
        L[i][j] = Math.max(L[i - 1][j], L[i][j - 1])
      }
    }
  }

  // Backtrack to find the diff path
  let i = m
  let j = n
  const result: DiffItem[] = []

  while (i > 0 || j > 0) {
    if (i > 0 && j > 0 && X[i - 1] === Y[j - 1]) {
      result.push({ type: 'equal', value: X[i - 1] })
      i--
      j--
    } else if (j > 0 && (i === 0 || L[i][j - 1] >= L[i - 1][j])) {
      result.push({ type: 'insert', value: Y[j - 1] })
      j--
    } else {
      result.push({ type: 'delete', value: X[i - 1] })
      i--
    }
  }

  return result.reverse()
}

// Closing tags that end a logical block (paragraph, heading, list item, …).
// We split the token stream on these so the expensive token-level LCS only runs
// on the blocks that actually changed.
const BLOCK_CLOSE_RE = /^<\/(p|h[1-6]|li|blockquote|pre|ul|ol|div|td|th|tr|table|figure|figcaption|section|article|header|footer)>$/i

const TABLE_OPEN_RE = /^<table\b/i
const TABLE_CLOSE_RE = /^<\/table\s*>$/i

/**
 * Group a flat token list into block-level chunks (one chunk per paragraph /
 * heading / list item, etc.). Each chunk is the list of tokens up to and
 * including its closing block tag. A table is ONE chunk, from `<table` to its
 * `</table>`: its rows are diffed as rows (diffTable), never as loose tokens.
 */
function groupIntoBlocks(tokens: string[]): string[][] {
  const blocks: string[][] = []
  let current: string[] = []
  let tableDepth = 0
  for (const tok of tokens) {
    if (TABLE_OPEN_RE.test(tok)) {
      if (tableDepth === 0 && current.length) {
        blocks.push(current)
        current = []
      }
      tableDepth++
      current.push(tok)
      continue
    }
    current.push(tok)
    if (tableDepth > 0) {
      if (TABLE_CLOSE_RE.test(tok) && --tableDepth === 0) {
        blocks.push(current)
        current = []
      }
      continue
    }
    if (BLOCK_CLOSE_RE.test(tok)) {
      blocks.push(current)
      current = []
    }
  }
  if (current.length) blocks.push(current)
  return blocks
}

const isTableBlock = (block: string[]): boolean => block.length > 0 && TABLE_OPEN_RE.test(block[0])

// Above this many DP cells the token-level LCS is too expensive to run inline,
// so fall back to a coarse delete-all-then-insert-all diff for that region.
const MAX_LCS_CELLS = 1_500_000

/**
 * Diff two token lists (a single changed region) with prefix/suffix trimming
 * and a capped LCS. Returns token-level DiffItems.
 */
function diffTokens(oldTokens: string[], newTokens: string[]): DiffItem[] {
  let prefix = 0
  while (
    prefix < oldTokens.length &&
    prefix < newTokens.length &&
    oldTokens[prefix] === newTokens[prefix]
  ) {
    prefix++
  }

  let suffix = 0
  while (
    suffix < oldTokens.length - prefix &&
    suffix < newTokens.length - prefix &&
    oldTokens[oldTokens.length - 1 - suffix] === newTokens[newTokens.length - 1 - suffix]
  ) {
    suffix++
  }

  const prefixTokens = oldTokens.slice(0, prefix)
  const suffixTokens = oldTokens.slice(oldTokens.length - suffix)
  const middleOld = oldTokens.slice(prefix, oldTokens.length - suffix)
  const middleNew = newTokens.slice(prefix, newTokens.length - suffix)

  const middleDiff: DiffItem[] =
    middleOld.length * middleNew.length > MAX_LCS_CELLS
      ? [
          ...middleOld.map(value => ({ type: 'delete' as const, value })),
          ...middleNew.map(value => ({ type: 'insert' as const, value }))
        ]
      : computeLcs(middleOld, middleNew)

  return [
    ...prefixTokens.map(value => ({ type: 'equal' as const, value })),
    ...middleDiff,
    ...suffixTokens.map(value => ({ type: 'equal' as const, value }))
  ]
}

/** A pre-rendered piece of the result (a diffed table), emitted as is. */
type RenderItem = DiffItem | { type: 'raw'; value: string }

const randomDiffId = () => `diff-${Math.random().toString(36).substring(2, 9)}`

/**
 * Diff two HTML strings and render a merged HTML containing <ins> and <del> tags.
 *
 * Two-level diff: an LCS over block-level chunks (cheap — there are far fewer
 * blocks than tokens) identifies which paragraphs/headings actually changed,
 * then a token-level LCS runs only on those. This keeps both the computation
 * and the resulting diff small even for large documents, where a single
 * whole-document token LCS would freeze the UI and produce a giant diff.
 *
 * Tables are diffed by row (diffTable): a token diff across a table's tags
 * dropped the tags of a deleted row, so its text landed loose between rows
 * and the parser moved it out of the table, and Reject could not give the
 * row back (docs/features/tables.md).
 */
export function diffHtml(oldHtml: string, newHtml: string, nextId: () => string = randomDiffId): string {
  // Tokenize: Matches HTML tags (<p>, </h1>), words (Hello, text), or whitespaces (\n, spaces)
  const tokenRegex = /(<[^>]+>|[^\s<]+|\s+)/g
  const oldTokens = oldHtml.match(tokenRegex) || []
  const newTokens = newHtml.match(tokenRegex) || []

  // 1. Block-level LCS to locate the changed blocks.
  const oldBlocks = groupIntoBlocks(oldTokens)
  const newBlocks = groupIntoBlocks(newTokens)
  const blockDiff = computeLcs(
    oldBlocks.map(b => b.join('')),
    newBlocks.map(b => b.join(''))
  )

  // 2. Walk the block diff; emit unchanged blocks verbatim and token-diff each
  //    contiguous run of changed (deleted/inserted) blocks.
  const fullDiff: RenderItem[] = []
  let oi = 0
  let ni = 0
  let pendingOld: string[][] = []
  let pendingNew: string[][] = []

  const flushPending = () => {
    if (pendingOld.some(isTableBlock) || pendingNew.some(isTableBlock)) {
      for (const item of diffRegionWithTables(pendingOld, pendingNew, nextId)) fullDiff.push(item)
    } else {
      for (const item of diffRegion(pendingOld.flat(), pendingNew.flat())) fullDiff.push(item)
    }
    pendingOld = []
    pendingNew = []
  }

  for (const d of blockDiff) {
    if (d.type === 'equal') {
      flushPending()
      for (const value of oldBlocks[oi]) fullDiff.push({ type: 'equal', value })
      oi++
      ni++
    } else if (d.type === 'delete') {
      pendingOld.push(oldBlocks[oi])
      oi++
    } else {
      pendingNew.push(newBlocks[ni])
      ni++
    }
  }
  flushPending()

  return renderItems(fullDiff, nextId)
}

/** One changed region, token by token. */
function diffRegion(oldTokens: string[], newTokens: string[]): DiffItem[] {
  if (oldTokens.length && newTokens.length) return diffTokens(oldTokens, newTokens)
  if (oldTokens.length) return oldTokens.map(value => ({ type: 'delete' as const, value }))
  return newTokens.map(value => ({ type: 'insert' as const, value }))
}

/**
 * A changed region holding tables. The tables pair up in order when both
 * sides hold as many, each pair diffed by row, and the text between them is
 * diffed as usual; otherwise each old table is shown removed and each new one
 * added, whole, as rows.
 */
function diffRegionWithTables(oldBlocks: string[][], newBlocks: string[][], nextId: () => string): RenderItem[] {
  const split = (blocks: string[][]) => {
    const between: string[][] = [[]]
    const tables: string[] = []
    for (const block of blocks) {
      if (isTableBlock(block)) {
        tables.push(block.join(''))
        between.push([])
      } else {
        between[between.length - 1].push(...block)
      }
    }
    return { between, tables }
  }
  const o = split(oldBlocks)
  const n = split(newBlocks)
  const out: RenderItem[] = []
  if (o.tables.length === n.tables.length) {
    o.tables.forEach((_, i) => {
      out.push(...diffRegion(o.between[i], n.between[i]))
      out.push({ type: 'raw', value: diffTable(o.tables[i], n.tables[i], nextId) })
    })
    out.push(...diffRegion(o.between[o.tables.length], n.between[n.tables.length]))
    return out
  }
  o.between.forEach((tokens, i) => {
    out.push(...tokens.map(value => ({ type: 'delete' as const, value })))
    if (i < o.tables.length) out.push({ type: 'raw', value: markTable(o.tables[i], 'delete', nextId()) })
  })
  n.between.forEach((tokens, i) => {
    out.push(...tokens.map(value => ({ type: 'insert' as const, value })))
    if (i < n.tables.length) out.push({ type: 'raw', value: markTable(n.tables[i], 'insert', nextId()) })
  })
  return out
}

/** Render diff items: each contiguous change becomes one group with its own id. */
function renderItems(items: RenderItem[], nextId: () => string): string {
  let html = ''
  let idx = 0

  while (idx < items.length) {
    const item = items[idx]

    if (item.type === 'equal' || item.type === 'raw') {
      html += item.value
      idx++
    } else {
      // Transitioned into a change range -> generate a unique group ID
      const diffId = nextId()

      const deletedTokens: string[] = []
      const insertedTokens: string[] = []

      // Collect contiguous deletes and inserts
      while (idx < items.length && (items[idx].type === 'delete' || items[idx].type === 'insert')) {
        const current = items[idx]
        if (current.type === 'delete') {
          deletedTokens.push(current.value)
        } else {
          insertedTokens.push(current.value)
        }
        idx++
      }

      // Format deleted content: text and images only, ignore tags to prevent structural breakages
      const deletedText = deletedTokens
        .filter(isMarkedContent)
        .join('')

      // Output deletions (<del>) then insertions (<ins>)
      if (deletedText) {
        html += `<del class="diff-deletion" data-diff-id="${diffId}">${deletedText}</del>`
      }
      html += markContent(insertedTokens, 'insert', diffId)
    }
  }

  return html
}

const TOKEN_RE = /(<[^>]+>|[^\s<]+|\s+)/g

/**
 * Tags as they are; each run of text and images wrapped in the change's
 * `<ins>` (insert) or `<del>` (delete).
 */
function markContent(tokens: string[], op: 'insert' | 'delete', diffId: string): string {
  const tag = op === 'insert' ? 'ins' : 'del'
  const cls = op === 'insert' ? 'diff-addition' : 'diff-deletion'
  let html = ''
  let run = ''
  const flush = () => {
    if (run) html += `<${tag} class="${cls}" data-diff-id="${diffId}">${run}</${tag}>`
    run = ''
  }
  for (const token of tokens) {
    if (isMarkedContent(token)) run += token
    else {
      flush()
      html += token
    }
  }
  flush()
  return html
}

// ── Tables ──────────────────────────────────────────────────────────────────

interface TableCellParts { open: string; inner: string; close: string }
interface TableRowParts { open: string; cells: TableCellParts[] }
interface TableParts { open: string; rows: TableRowParts[] }

/**
 * A table as its open tag, rows and cells — or null for anything this reading
 * would lose: a nested table, a caption, text between rows, an unclosed row.
 */
function parseTable(html: string): TableParts | null {
  const open = /^<table\b[^>]*>/i.exec(html)
  if (!open) return null
  const body = html.slice(open[0].length).replace(/<\/table\s*>\s*$/i, '')
  if (/<table\b/i.test(body)) return null
  const rows: TableRowParts[] = []
  const rowRe = /(<tr\b[^>]*>)([\s\S]*?)<\/tr\s*>/gi
  const rest = body.replace(rowRe, (_m, rowOpen: string, inner: string) => {
    const cells: TableCellParts[] = []
    const left = inner.replace(/(<(td|th)\b[^>]*>)([\s\S]*?)(<\/\2\s*>)/gi, (_c, cellOpen: string, _n: string, cellInner: string, cellClose: string) => {
      cells.push({ open: cellOpen, inner: cellInner, close: cellClose })
      return ''
    })
    rows.push({ open: rowOpen, cells: left.trim() ? [] : cells })
    return left.trim() ? '\u0000' : ''
  })
  if (rest.replace(/<\/?(?:tbody|thead|tfoot)\b[^>]*>/gi, '').trim()) return null
  if (!rows.length || rows.some(r => !r.cells.length)) return null
  return { open: open[0], rows }
}

const cleanRowOpen = (open: string) => open.replace(/\s+data-diff-(?:row|id)="[^"]*"/gi, '')

/** A table left with no rows once its removed rows are gone. */
const EMPTIED_TABLE_RE = /<table\b[^>]*>\s*(?:<tbody\b[^>]*>\s*<\/tbody>\s*)?<\/table\s*>/gi

/** What a row says, for lining rows up: its cells' text. */
const rowKey = (row: TableRowParts) =>
  row.cells.map(c => c.inner.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()).join('\u0001')

const tableHtml = (open: string, rows: string[]) => `${open}<tbody>${rows.join('')}</tbody></table>`

/** A row the change adds or removes: marked as a row, its text marked like any. */
function markRow(row: TableRowParts, op: 'insert' | 'delete', diffId: string): string {
  const open = cleanRowOpen(row.open).replace(/^<tr\b/i, `<tr data-diff-row="${op}" data-diff-id="${diffId}"`)
  const cells = row.cells.map(c => c.open + markContent(c.inner.match(TOKEN_RE) || [], op, diffId) + c.close)
  return `${open}${cells.join('')}</tr>`
}

/** A whole table added or removed. */
function markTable(html: string, op: 'insert' | 'delete', diffId: string): string {
  const table = parseTable(html)
  if (!table) return markContent(html.match(TOKEN_RE) || [], op, diffId)
  return tableHtml(table.open, table.rows.map(row => markRow(row, op, diffId)))
}

/** Two rows with as many cells: the new row, each changed cell diffed in place. */
function pairRow(oldRow: TableRowParts, newRow: TableRowParts, nextId: () => string): string {
  const cells = newRow.cells.map((cell, k) => {
    const before = oldRow.cells[k].inner
    return cell.open + (before === cell.inner ? cell.inner : diffHtml(before, cell.inner, nextId)) + cell.close
  })
  return `${cleanRowOpen(newRow.open)}${cells.join('')}</tr>`
}

/**
 * Two versions of a table, diffed by row: rows line up by their text; a
 * changed run of as many rows as it replaces, cell for cell, is diffed inside
 * the cells; any other run shows its old rows removed and its new rows added.
 * A column added or removed changes every row's cell count, so it reads as
 * the old rows replaced by the new ones.
 */
function diffTable(oldHtml: string, newHtml: string, nextId: () => string): string {
  const o = parseTable(oldHtml)
  const n = parseTable(newHtml)
  const whole = () => markTable(oldHtml, 'delete', nextId()) + markTable(newHtml, 'insert', nextId())
  if (!o || !n) return whole()
  // Problem: a column added or removed put the old rows (marked removed) and
  //   the new ones (marked added) in ONE table, rows of two widths. The
  //   editor's table plugin (prosemirror-tables fixTables) pads every short
  //   row on the first transaction that touches the table — setContent is
  //   one — so Reject of an added column left an empty column behind, and
  //   Accept of a removed one did the same (review of PR 173).
  // Fix: when the rows do not all have one width, the old table is shown
  //   removed and the new one added, as two tables; the same when a changed
  //   row would take a rowspan cell with it, which leaves its neighbours short.
  const widths = new Set([...o.rows, ...n.rows].map(rowWidth))
  if (widths.size > 1) return whole()

  const rows: string[] = []
  let markedRows = false
  let deleted: TableRowParts[] = []
  let inserted: TableRowParts[] = []
  const flush = () => {
    if (deleted.length === inserted.length && deleted.every((row, k) => row.cells.length === inserted[k].cells.length)) {
      deleted.forEach((row, k) => rows.push(pairRow(row, inserted[k], nextId)))
    } else if (deleted.length || inserted.length) {
      markedRows = true
      const diffId = nextId()
      deleted.forEach(row => rows.push(markRow(row, 'delete', diffId)))
      inserted.forEach(row => rows.push(markRow(row, 'insert', diffId)))
    }
    deleted = []
    inserted = []
  }

  let oi = 0
  let ni = 0
  for (const d of computeLcs(o.rows.map(rowKey), n.rows.map(rowKey))) {
    if (d.type === 'equal') {
      flush()
      rows.push(pairRow(o.rows[oi++], n.rows[ni++], nextId))
    } else if (d.type === 'delete') {
      deleted.push(o.rows[oi++])
    } else {
      inserted.push(n.rows[ni++])
    }
  }
  flush()
  if (markedRows && (hasRowspan(o) || hasRowspan(n))) return whole()
  return tableHtml(n.open, rows)
}

/** A cell's colspan or rowspan (1 when absent). */
function spanOf(open: string, name: 'colspan' | 'rowspan'): number {
  const m = new RegExp(`\\b${name}\\s*=\\s*["']?(\\d+)`, 'i').exec(open)
  const value = m ? parseInt(m[1], 10) : 1
  return value > 0 ? value : 1
}

/** How many columns a row spans. */
const rowWidth = (row: TableRowParts) => row.cells.reduce((sum, cell) => sum + spanOf(cell.open, 'colspan'), 0)

const hasRowspan = (table: TableParts) => table.rows.some(row => row.cells.some(cell => spanOf(cell.open, 'rowspan') > 1))

/**
 * The document as it currently READS, with review markup removed.
 *
 * A pending diff leaves `<ins class="diff-addition">` and
 * `<del class="diff-deletion">` in the stored content, and that content is
 * what gets sent to the model. Measured from a real turn: the model copied
 * `<ins data-diff-id="diff-abc123" class="diff-addition">` into an
 * `edit_document` search string. The moment the user accepts or rejects that
 * diff the markup is gone, so the search can never match again — a silently
 * failed edit whose cause is invisible from the outside.
 *
 * Insertions are kept (they are what the draft now says) and deletions are
 * dropped, which is exactly the "accepted" reading the user is looking at.
 */
export function stripDiffMarkup(html: string): string {
  // Review markup is an <ins>/<del> carrying data-diff-id (what diffHtml writes,
  // what the review banner and utils/titleSync count); a pasted one with only
  // the class is text, so every reading agrees on what is pending.
  if (!html || !html.includes('data-diff-id')) return html || ''
  return html
    // A table row the change removes goes whole; one it adds stays, unmarked.
    .replace(/<tr\b[^>]*\bdata-diff-row="delete"[^>]*>[\s\S]*?<\/tr\s*>/gi, '')
    .replace(/<tr\b[^>]*\bdata-diff-row="insert"[^>]*>/gi, cleanRowOpen)
    .replace(EMPTIED_TABLE_RE, '')
    .replace(/<del\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]*?<\/del>/gi, '')
    .replace(/<ins\b[^>]*\bdata-diff-id\b[^>]*>([\s\S]*?)<\/ins>/gi, '$1')
}
