/**
 * Text helpers the tab runs: ids, the markup attributes and the status
 * trailer the streamed bubble hides (hooks/chat/streamHandlers.ts), the image
 * converters, and the editor's blank check. No React dependencies.
 *
 * The server reads replies and applies edits itself: markup parsing, edit
 * matching, reply checks and their rationale live in scripts/wc_text/text.py
 * (golden parity cases: scripts/parity/fixtures/text_server.json).
 */

/**
 * Generate a timestamp-based unique ID with the given prefix.
 */
export function getTimestampId(prefix: string): string {
  return `${prefix}-${Date.now()}`
}

/**
 * The `chapter="…"` attribute of an opening tag, if present. Single or double
 * quotes; an empty value counts as absent (the active chapter).
 */
export function chapterAttribute(openingTag: string): string | undefined {
  const m = /\bchapter\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(openingTag)
  const value = (m?.[1] ?? m?.[2] ?? '').trim()
  return value || undefined
}

/**
 * The `new_chapter="…"` attribute of a `<canvas>` opening tag: the title of a
 * chapter the block creates and fills. (`\bchapter` above never matches
 * inside it: `_c` is not a word boundary.)
 */
export function newChapterAttribute(openingTag: string): string | undefined {
  const m = /\bnew_chapter\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(openingTag)
  const value = (m?.[1] ?? m?.[2] ?? '').trim()
  return value || undefined
}

/**
 * Convert a blob: URL to a data: URL via fetch + FileReader.
 */
export const convertBlobUrlToDataUrl = async (blobUrl: string): Promise<string> => {
  try {
    const res = await fetch(blobUrl)
    const blob = await res.blob()
    return new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onloadend = () => resolve(reader.result as string)
      reader.onerror = reject
      reader.readAsDataURL(blob)
    })
  } catch (err) {
    console.error('Failed to convert blob URL to data URL:', err)
    return blobUrl
  }
}

/**
 * Convert a GIF data URL to JPEG by drawing the first frame on a canvas.
 * Returns the original URL unchanged if it's not a GIF.
 */
export const convertGifToJpegIfNeeded = (dataUrl: string): Promise<string> => {
  if (!dataUrl.startsWith('data:image/gif')) {
    return Promise.resolve(dataUrl)
  }
  return new Promise<string>((resolve) => {
    const img = new window.Image()
    img.onload = () => {
      try {
        const canvas = document.createElement('canvas')
        canvas.width = img.naturalWidth || img.width
        canvas.height = img.naturalHeight || img.height
        const ctx = canvas.getContext('2d')
        if (!ctx) {
          resolve(dataUrl)
          return
        }
        ctx.drawImage(img, 0, 0)
        const jpegDataUrl = canvas.toDataURL('image/jpeg', 0.9)
        resolve(jpegDataUrl)
      } catch (err) {
        console.error('Error drawing GIF to canvas:', err)
        resolve(dataUrl)
      }
    }
    img.onerror = () => {
      console.error('Error loading GIF image')
      resolve(dataUrl)
    }
    img.src = dataUrl
  })
}

/**
 * The model's own declaration of what it did to the document: every reply
 * ends with `<doc_status>updated|unchanged</doc_status>` (see
 * scripts/wc_text/system_prompt.py). The server checks it against the markup
 * (detect_failed_document_update in scripts/wc_text/text.py); here it is only
 * hidden from the bubble.
 */
const DOC_STATUS_RE = /<doc_status>\s*(updated|unchanged)\s*<\/doc_status>/i

/**
 * Remove the declaration from text headed for the chat bubble — it is
 * protocol, not something the user should read. Also swallows a trailer that
 * is still arriving, so it does not flicker through the live bubble one
 * character at a time.
 */
const TRAILER_OPEN = '<doc_status>'
const TRAILER_CLOSE = '</doc_status>'

/** Is this trailing fragment the beginning of a declaration and nothing else? */
function isPartialTrailer(tail: string): boolean {
  const t = tail.toLowerCase()
  if (TRAILER_OPEN.startsWith(t)) return true
  const m = /^<doc_status>\s*([a-z]*)(<\/?[a-z_]*)?$/.exec(t)
  if (!m) return false
  const [, word, close] = m
  if (word && !'updated'.startsWith(word) && !'unchanged'.startsWith(word)) return false
  if (close && !TRAILER_CLOSE.startsWith(close)) return false
  return true
}

export function stripDocStatus(text: string): string {
  let out = (text || '').replace(DOC_STATUS_RE, '')
  const lt = out.lastIndexOf('<')
  // A lone '<' is indistinguishable from prose, so it is left alone; it is
  // visible for at most one chunk.
  if (lt !== -1 && lt < out.length - 1 && isPartialTrailer(out.slice(lt))) {
    out = out.slice(0, lt)
  }
  return out.trimEnd()
}

/**
 * "Nothing there" as the editor writes it: an empty string, or the empty
 * paragraph ProseMirror keeps because a document must contain one block.
 */
export function isBlankContent(html: string): boolean {
  // Media carries no text but is very much content — a chapter holding only a
  // generated illustration must not read as empty to the blanking guard.
  if (/<(img|video|audio|iframe)\b/i.test(html)) return false
  return !html.replace(/<[^>]+>/g, '').replace(/&nbsp;|\s/g, '')
}
