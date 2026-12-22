/**
 * Turning an imported file (the sidebar's "Import Chapter" and "Replace All
 * Chapters") into chapters. The file's kind is read from its extension:
 * Markdown, HTML, and plain text for anything else.
 */
import {
  markdownToHtml,
  txtToHtml,
  sanitizeHtml,
  splitHtmlToChapters,
  splitMarkdownToChapters,
  splitTxtToChapters,
} from './convert'

/** Larger files are refused before parsing: parsing one would lock up the tab. */
export const MAX_IMPORT_BYTES = 10 * 1024 * 1024

export interface ImportedChapter {
  title: string
  content: string
}

type FileKind = 'markdown' | 'html' | 'text'

/** Decided by the text after the last dot, lowercased (the whole name when it has no dot). */
function fileKind(fileName: string): FileKind {
  const extension = fileName.split('.').pop()?.toLowerCase() || ''
  if (['md', 'markdown'].includes(extension)) return 'markdown'
  if (['html', 'htm'].includes(extension)) return 'html'
  return 'text'
}

/** The name up to its last dot; the whole name when that leaves nothing. */
function nameWithoutExtension(fileName: string): string {
  return fileName.substring(0, fileName.lastIndexOf('.')) || fileName
}

function wholeFileHtml(kind: FileKind, text: string): string {
  if (kind === 'markdown') return markdownToHtml(text)
  if (kind === 'html') return sanitizeHtml(text)
  return txtToHtml(text)
}

/** A file imported as ONE chapter: titled by its name, its text as HTML. */
export function importedFileToHtml(fileName: string, text: string): { title: string; html: string } {
  return { title: nameWithoutExtension(fileName), html: wholeFileHtml(fileKind(fileName), text) }
}

/**
 * A file imported as a whole book: split at its headings. A file that splits
 * into nothing becomes one chapter. Titles are trimmed, and a chapter left
 * without one is named after the file ("<name> - Part N", N its position in
 * the book).
 */
export function importedFileToChapters(fileName: string, text: string): ImportedChapter[] {
  const kind = fileKind(fileName)
  const name = nameWithoutExtension(fileName)

  let chapters = kind === 'markdown' ? splitMarkdownToChapters(text)
    : kind === 'html' ? splitHtmlToChapters(text)
    : splitTxtToChapters(text)

  if (chapters.length === 0) {
    chapters = [{ title: name, content: wholeFileHtml(kind, text) }]
  }

  return chapters.map((chapter, index) => ({
    title: chapter.title.trim() || `${name} - Part ${index + 1}`,
    content: chapter.content
  }))
}
