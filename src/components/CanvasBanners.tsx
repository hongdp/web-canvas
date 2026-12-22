import { useLayoutEffect, useRef, type ReactNode } from 'react'
import { CANVAS_BANNERS_HEIGHT_VAR, publishHeightVar } from '../utils/stickyStack'

/**
 * The bars above the chapter (the sync notice, the "Review Changes" bar), as
 * ONE block. Under page scroll the block is pinned below the two headers, and
 * the formatting toolbar is pinned directly below the block: its height is
 * published on the column (`--canvas-banners-height`) for responsive.css.
 * Rendered only while a bar shows, so the toolbar's own slot comes back the
 * moment the last bar goes (the CSS keys on this block's presence).
 */
export function CanvasBanners({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const el = ref.current
    const column = el?.parentElement
    if (!el || !column) return
    return publishHeightVar(el, column, CANVAS_BANNERS_HEIGHT_VAR)
  }, [])
  return <div ref={ref} className="canvas-banners">{children}</div>
}
