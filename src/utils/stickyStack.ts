/**
 * The height of a pinned element, published as a CSS variable, so what is
 * pinned below it can sit directly under it (responsive.css: the canvas
 * banners and the formatting toolbar under page scroll).
 *
 * Measured, not assumed: the banners' height depends on their text (a sync
 * notice names the chapter and may wrap), the language and the reader's
 * font size. A ResizeObserver reports only real size changes, after layout
 * and before paint, so the variable is in place in the same frame the
 * banner appears or grows; nothing runs while the page scrolls, and nothing
 * re-renders React.
 */

/** The variable `.canvas-banners` writes on its column; responsive.css reads it. */
export const CANVAS_BANNERS_HEIGHT_VAR = '--canvas-banners-height'

/** An element's border-box height from a resize entry, or measured when the entry lacks it. */
function heightOf(el: HTMLElement, entry?: ResizeObserverEntry): number {
  const box = entry?.borderBoxSize?.[0]
  return box ? box.blockSize : el.getBoundingClientRect().height
}

/**
 * Keep `target`'s `varName` equal to `el`'s height in px until the returned
 * cleanup runs; the cleanup removes the variable.
 */
export function publishHeightVar(el: HTMLElement, target: HTMLElement, varName: string): () => void {
  const write = (entry?: ResizeObserverEntry) => target.style.setProperty(varName, `${heightOf(el, entry)}px`)
  write()
  if (typeof ResizeObserver === 'undefined') return () => target.style.removeProperty(varName)
  const observer = new ResizeObserver(entries => write(entries[entries.length - 1]))
  observer.observe(el)
  return () => {
    observer.disconnect()
    target.style.removeProperty(varName)
  }
}
