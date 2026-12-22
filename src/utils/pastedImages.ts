/**
 * Images in HTML pasted into the chapter editor
 * (docs/features/attachments_and_web.md §2f; the server half is
 * scripts/server_web.py `paste_images`).
 *
 * A fragment copied out of a web page carries `<img src="http://…">`. The app
 * is served over https, so an http image is mixed content the browser
 * refuses, and any remote host can disappear. The paste keeps the images, and the editor
 * then has the server fetch each remote one and swaps its src for the
 * returned data URL (`PastedImageImport` in components/pastedImageImport.ts).
 *
 * This module is the synchronous part, run on the pasted HTML before
 * ProseMirror parses it: forum lazy-load placeholders are replaced by the
 * real address their lazy attribute holds, or dropped, and the remote
 * addresses left are collected for the import.
 */

/** How often a landed import re-checks a read-only chapter. */
export const IMPORT_RETRY_MS = 1000
/** Remote images imported from one paste; the rest keep their web address. */
export const MAX_PASTE_IMPORT = 100

/** The attributes lazy-loading pages and forums (Discuz: `file`, `zoomfile`) keep the real address in. */
const LAZY_SRC_ATTRS = ['data-original', 'data-src', 'data-lazy-src', 'zoomfile', 'file', 'data-url', 'ess-data', 'data-echo']

/**
 * Known forum placeholder paths: Discuz's `images/default/attachimg.gif`
 * (a 404 once the page is archived) and `static/image/common/none.gif` /
 * `loading.gif` / `nophoto.gif`. A src on one of these is a placeholder
 * whatever else the tag says.
 */
const PLACEHOLDER_RE = /(?:^|\/)(?:images\/default\/attachimg\.gif|(?:static\/)?image(?:s)?\/common\/(?:none|loading|nophoto)\.gif)(?:[?#]|$)/i

/**
 * Generic spacer names. A real picture can be called `loading.gif` too, so
 * one of these is only a placeholder on evidence: a lazy attribute beside it,
 * or a declared size of at most 1x1.
 */
const SPACER_NAME_RE = /(?:^|\/)(?:spacer|blank|pixel|transparent|none|loading)\.gif(?:[?#]|$)/i

export function isPlaceholderImageSrc(src: string): boolean {
  return PLACEHOLDER_RE.test(src.trim())
}

/** Declared at most 1x1 by its own attributes. */
function declaredTiny(img: Element): boolean {
  const n = (attr: string) => Number.parseInt(img.getAttribute(attr) || '', 10)
  return (n('width') <= 1 && n('width') >= 0) || (n('height') <= 1 && n('height') >= 0)
}

function hasLazyAttribute(img: Element): boolean {
  return LAZY_SRC_ATTRS.some((attr) => img.hasAttribute(attr))
}

export function isRemoteImageSrc(src: string | null | undefined): boolean {
  return !!src && /^https?:\/\//i.test(src.trim())
}

/**
 * Where a known forum placeholder's path starts in its src: the forum's root,
 * which its path-relative lazy addresses (Discuz `file="data/attachment/…"`)
 * are relative to. Only for the forum placeholders, not generic spacers.
 */
const FORUM_PLACEHOLDER_PATH_RE = /(?:images\/default\/attachimg\.gif|(?:static\/)?image(?:s)?\/common\/(?:none|loading|nophoto)\.gif)(?:[?#]|$)/i

/** A lazy attribute's address made absolute against the placeholder's own (only when that is unambiguous). */
function absoluteFrom(raw: string, src: string): string | null {
  const value = raw.trim()
  if (!value || value.startsWith('data:')) return null
  if (isRemoteImageSrc(value)) return value
  const base = isRemoteImageSrc(src) ? src : null
  if (value.startsWith('//')) return `${base ? new URL(base).protocol : 'https:'}${value}`
  if (!base) return null // a relative address with no page address to resolve it against
  try {
    if (value.startsWith('/')) return new URL(value, base).href
    const at = base.search(FORUM_PLACEHOLDER_PATH_RE)
    return at > 0 ? new URL(value, base.slice(0, at)).href : null // a spacer's directory says nothing
  } catch {
    return null
  }
}

/** The address a lazy attribute holds, when it is a real one. */
function lazyAddress(img: Element, src: string): string | null {
  for (const attr of LAZY_SRC_ATTRS) {
    const raw = img.getAttribute(attr)
    const url = raw ? absoluteFrom(raw, src) : null
    if (url && !isPlaceholderImageSrc(url)) return url
  }
  return null
}

export interface CleanedPaste {
  html: string
  /** Remote image addresses left in `html`, each once, in document order. */
  remote: string[]
}

/** Pasted HTML with placeholders resolved or dropped, and the remote image addresses it still holds. */
export function cleanPastedImages(html: string): CleanedPaste {
  if (!/<img/i.test(html)) return { html, remote: [] }
  const doc = new DOMParser().parseFromString(html, 'text/html')
  const imgs = Array.from(doc.body.querySelectorAll('img'))
  let changed = false
  for (const img of imgs) {
    const src = (img.getAttribute('src') || '').trim()
    const real = lazyAddress(img, src)
    if (src.startsWith('data:')) {
      // An inline placeholder (a lazy-loading page's 1x1 GIF): the real picture is in the lazy attribute.
      if (real) { img.setAttribute('src', real); changed = true }
      continue
    }
    const spacerOnEvidence = SPACER_NAME_RE.test(src) && (hasLazyAttribute(img) || declaredTiny(img))
    if (src && !isPlaceholderImageSrc(src) && !spacerOnEvidence) continue
    changed = true
    if (real) img.setAttribute('src', real)
    else img.remove()
  }
  const remote: string[] = []
  for (const img of Array.from(doc.body.querySelectorAll('img'))) {
    const raw = img.getAttribute('src') || ''
    const src = raw.trim()
    if (src !== raw) {
      img.setAttribute('src', src)   // the swap finds the image by this exact value
      changed = true
    }
    if (isRemoteImageSrc(src) && !remote.includes(src)) remote.push(src)
  }
  return { html: changed ? doc.body.innerHTML : html, remote }
}

/** `&`, `"`, `<`, `>` as an HTML serializer writes them in an attribute value. */
function escapeAttr(value: string): string {
  return value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

/**
 * A chapter's stored HTML with each `<img src>` in `bySrc` replaced, as a
 * string edit of exactly those attributes inside `<img>` tags (no
 * re-serialization, so nothing else in the chapter changes; a `src="…"` in
 * text or on another tag is left alone). For an import that lands after its
 * editor is gone (`PastedImageImport`).
 */
export function replaceImageSrcs(html: string, bySrc: ReadonlyMap<string, string>): string {
  const byEscaped = new Map([...bySrc].map(([src, url]) => [escapeAttr(src), url]))
  return html.replace(/<img\b[^>]*>/gi, (tag) =>
    tag.replace(/(\ssrc=")([^"]*)(")/i, (whole, open: string, value: string, close: string) => {
      const url = byEscaped.get(value)
      return url === undefined ? whole : `${open}${url}${close}`
    })
  )
}
