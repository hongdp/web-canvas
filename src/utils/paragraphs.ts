/**
 * A chapter as numbered paragraphs — prose's equivalent of a source file's
 * lines (agentic_chat_loop.md, "Paragraphs as lines").
 *
 * Coding agents read files with line numbers (Claude Code's Read prints
 * `cat -n`; Codex reads ranges with `sed -n`) so a model can cite a place,
 * grep to it and read only around it. A novel has no meaningful lines; its
 * unit is the paragraph, i.e. a top-level block of the chapter's HTML. The
 * numbering is 1-based and counts every non-empty block, headings and images
 * included, so a number means the same thing to grep, read_chapter and the
 * user.
 *
 * The tab uses this numbering for the footer's character count and the
 * table conversions; the read tools, the paragraph spans and the paragraph
 * edit operations run on the server (scripts/wc_text/paragraphs.py), which
 * mirrors the functions here.
 */

export interface ChapterParagraph {
  /** 1-based position among the chapter's paragraphs. */
  number: number
  /** The block's own HTML, exactly as stored. */
  html: string
  /** Its plain text ('' for an image). */
  text: string
  /** `item`: one entry of a list — numbered on its own (see paragraphBlocks). */
  kind: 'paragraph' | 'heading' | 'image' | 'item' | 'table' | 'other'
  /**
   * A text paragraph that also carries an image (inline, at its end). Shown
   * as a trailing "[image]" in the text read and searchable by that word: an
   * image inside a paragraph used to vanish from the text view, so a model
   * that grepped for it reported the image lost (2026-10-11).
   */
  image?: boolean
}

const decodeEntities = (s: string) => s
  .replace(/&nbsp;/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&')

/**
 * A block's plain text: tags dropped, list items and line breaks kept apart.
 * A table reads as rows (tableText).
 */
export const blockText = (html: string): string => /^\s*<table\b/i.test(html) ? tableText(html) : inlineText(html)

const inlineText = (html: string) => decodeEntities(
  html
    .replace(/<(?:br|hr)\s*\/?>/gi, '\n')
    .replace(/<\/li>/gi, '\n')
    .replace(/<[^>]+>/g, '')
).replace(/[ \t]+\n/g, '\n').trim()

const IMAGE_RE = /<img\b|\{\{IMAGE_PLACEHOLDER_\d+\}\}/i

// ── Tables (docs/features/tables.md) ────────────────────────────────────────

/**
 * A table's text the way a text read shows it and grep searches it: one line
 * per row, `| a | b |`, with a `| --- |` line under a header row — the pipe
 * table every model reads and writes.
 * Problem: a table read as its cells run together ("NameAge…"), so a model
 *   could neither tell its rows apart nor anchor an edit on one.
 */
export function tableText(html: string): string {
  const lines: string[] = []
  const rows = html.match(/<tr\b[^>]*>[\s\S]*?<\/tr\s*>/gi) ?? []
  rows.forEach((row, i) => {
    const cells = [...row.matchAll(/<(td|th)\b[^>]*>([\s\S]*?)<\/\1\s*>/gi)]
    if (!cells.length) return
    lines.push(`| ${cells.map(c => cellText(c[2])).join(' | ')} |`)
    if (i === 0 && cells.every(c => c[1].toLowerCase() === 'th')) lines.push(`|${cells.map(() => ' --- ').join('|')}|`)
  })
  return lines.join('\n')
}

/** A cell on one line: its paragraphs and breaks as " / ", a "|" in it escaped. */
const cellText = (inner: string) =>
  inlineText(inner.replace(/<\/p\s*>/gi, '<br>')).replace(/\s*\n\s*/g, ' / ').replace(/\|/g, '\\|')

const PIPE_ROW_RE = /^\s*\|.*\|\s*$/
const PIPE_RULE_RE = /^\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*$/

/** The cells of one pipe-table line; `\|` is a "|" inside a cell. */
const pipeCells = (line: string) =>
  line.trim().slice(1, -1).split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, '|'))

/**
 * A pipe table (the format a text read shows) as a table's HTML — or null
 * when the text is not one: two lines at least, each starting and ending with
 * "|". A `| --- |` line under the first row makes that row the header. Short
 * rows are filled with empty cells, so every row has as many as the widest.
 * `cellHtml` turns a cell's text into its HTML (a markdown import escapes it).
 */
export function pipeTableHtml(text: string, cellHtml: (cell: string) => string = cell => cell): string | null {
  const lines = text.trim().split('\n').filter(line => line.trim())
  if (lines.length < 2 || !lines.every(line => PIPE_ROW_RE.test(line))) return null
  const header = PIPE_RULE_RE.test(lines[1]) ? pipeCells(lines[0]) : null
  const body = (header ? lines.slice(2) : lines).filter(line => !PIPE_RULE_RE.test(line)).map(pipeCells)
  const width = Math.max(header?.length ?? 0, ...body.map(cells => cells.length))
  const row = (cells: string[], tag: 'th' | 'td') =>
    `<tr>${Array.from({ length: width }, (_, k) => `<${tag}><p>${cellHtml(cells[k] ?? '')}</p></${tag}>`).join('')}</tr>`
  return `<table><tbody>${header ? row(header, 'th') : ''}${body.map(cells => row(cells, 'td')).join('')}</tbody></table>`
}

/**
 * The blocks the numbering counts: the top-level blocks, except that a list
 * counts each of its items.
 *
 * Problem: a character card keeps each person's fields as one <ul>, which a
 *   text read showed as ONE paragraph; a model replaced that paragraph with
 *   one <p>, flattening every field into a line.
 * Fix: number each <li> of a top-level list on its own, so an entry is read,
 *   grepped and edited as itself (the server's apply_paragraph_edits keeps
 *   it an <li>). Its top_level_blocks stays whole-list: polishing and pending
 *   changes cut the chapter into blocks and put them back.
 */
export function paragraphBlocks(html: string): string[] {
  const doc = new DOMParser().parseFromString(`<body>${html}</body>`, 'text/html')
  const out: string[] = []
  const add = (node: ChildNode) => {
    if (node.nodeType === Node.ELEMENT_NODE) { out.push((node as Element).outerHTML); return }
    const text = node.textContent?.trim()
    if (text) out.push(`<p>${text}</p>`)
  }
  for (const node of [...doc.body.childNodes]) {
    if (node.nodeType === Node.ELEMENT_NODE && /^(UL|OL)$/i.test((node as Element).tagName)) [...node.childNodes].forEach(add)
    else add(node)
  }
  return out
}

export function chapterParagraphs(html: string): ChapterParagraph[] {
  let number = 0
  return paragraphBlocks(html).flatMap(block => {
    // An image placeholder token is an image, not words.
    const text = blockText(block).replace(/\{\{IMAGE_PLACEHOLDER_\d+\}\}/g, '').trim()
    const image = IMAGE_RE.test(block)
    if (!text && !image) return []
    number++
    const kind: ChapterParagraph['kind'] = /^<h[1-6]\b/i.test(block) ? 'heading'
      : image && !text ? 'image'
      : /^<p\b/i.test(block) ? 'paragraph'
      : /^<li\b/i.test(block) ? 'item'
      : /^<table\b/i.test(block) ? 'table'
      : 'other'
    return [{ number, html: block, text, kind, ...(image && text ? { image: true } : {}) }]
  })
}

/**
 * A chapter's length the way the read tools state it: the characters of its
 * paragraphs' text. Write results use the same count, so a model can compare
 * what it wrote with what it read ("¶869–¶933 (3585 characters)").
 */
export const chapterChars = (html: string) =>
  chapterParagraphs(html).reduce((sum, p) => sum + p.text.length, 0)
