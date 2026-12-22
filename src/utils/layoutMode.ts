/**
 * The app's layout for a viewport size.
 *
 * - `desktop`: 1024px wide or more — side-by-side panels, draggable widths.
 * - `landscape`: a phone on its side (wider than tall, under 500px tall).
 * - `tablet-square`: a near-square viewport (width/height in 0.75–1.35).
 * - `portrait`: everything else — the page itself scrolls and the chat docks.
 */
export type LayoutMode = 'desktop' | 'portrait' | 'landscape' | 'tablet-square'

export function getLayoutMode(width: number, height: number): LayoutMode {
  if (width >= 1024) return 'desktop'
  if (width > height && height < 500) return 'landscape'
  const ratio = width / height
  if (ratio >= 0.75 && ratio <= 1.35) return 'tablet-square'
  return 'portrait'
}
