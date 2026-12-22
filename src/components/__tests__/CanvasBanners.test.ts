/**
 * The bars above the chapter, pinned as one block under page scroll, and the
 * formatting toolbar pinned below them (responsive.css). What jsdom can check
 * without a layout engine: the height the block publishes for the CSS, and
 * that the stylesheet reads the same variable through the same structure.
 * Where the boxes land is checked in a real browser, not here.
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot } from 'react-dom/client'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { CanvasBanners } from '../CanvasBanners'
import { CANVAS_BANNERS_HEIGHT_VAR, publishHeightVar } from '../../utils/stickyStack'

const responsiveCss = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../styles/responsive.css'), 'utf8')

/** A ResizeObserver the test drives: `resize(height)` reports a new border-box height. */
class FakeResizeObserver {
  static last: FakeResizeObserver | null = null
  observed: Element[] = []
  disconnected = false
  private callback: ResizeObserverCallback
  constructor(callback: ResizeObserverCallback) { this.callback = callback; FakeResizeObserver.last = this }
  observe(el: Element) { this.observed.push(el) }
  unobserve() {}
  disconnect() { this.disconnected = true }
  resize(height: number) {
    const entry = { target: this.observed[0], borderBoxSize: [{ blockSize: height, inlineSize: 390 }] } as unknown as ResizeObserverEntry
    this.callback([entry], this as unknown as ResizeObserver)
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  FakeResizeObserver.last = null
})

describe('publishHeightVar', () => {
  it('writes the element\'s height at once, follows every resize, and removes the variable on cleanup', () => {
    vi.stubGlobal('ResizeObserver', FakeResizeObserver)
    const el = document.createElement('div')
    const target = document.createElement('div')
    vi.spyOn(el, 'getBoundingClientRect').mockReturnValue({ height: 41.5 } as DOMRect)
    const stop = publishHeightVar(el, target, '--h')
    expect(target.style.getPropertyValue('--h')).toBe('41.5px')
    expect(FakeResizeObserver.last?.observed).toEqual([el])
    FakeResizeObserver.last!.resize(88)
    expect(target.style.getPropertyValue('--h')).toBe('88px')
    stop()
    expect(FakeResizeObserver.last?.disconnected).toBe(true)
    expect(target.style.getPropertyValue('--h')).toBe('')
  })

  it('still writes the height once where there is no ResizeObserver', () => {
    vi.stubGlobal('ResizeObserver', undefined)
    const el = document.createElement('div')
    const target = document.createElement('div')
    vi.spyOn(el, 'getBoundingClientRect').mockReturnValue({ height: 44 } as DOMRect)
    const stop = publishHeightVar(el, target, '--h')
    expect(target.style.getPropertyValue('--h')).toBe('44px')
    stop()
    expect(target.style.getPropertyValue('--h')).toBe('')
  })
})

describe('CanvasBanners', () => {
  it('publishes its height on the column it sits in while mounted', () => {
    vi.stubGlobal('ResizeObserver', FakeResizeObserver)
    const column = document.createElement('div')
    column.className = 'canvas-column'
    const root = createRoot(column)
    act(() => { root.render(createElement(CanvasBanners, null, createElement('div', { className: 'diff-review-banner' }))) })
    const block = column.querySelector(':scope > .canvas-banners')
    expect(block?.querySelector('.diff-review-banner')).not.toBeNull()
    expect(FakeResizeObserver.last?.observed).toEqual([block])
    act(() => { FakeResizeObserver.last!.resize(46) })
    expect(column.style.getPropertyValue(CANVAS_BANNERS_HEIGHT_VAR)).toBe('46px')
    act(() => { root.unmount() })
    expect(column.style.getPropertyValue(CANVAS_BANNERS_HEIGHT_VAR)).toBe('')
  })
})

describe('the page-scroll stylesheet', () => {
  const rule = (selector: string): string => {
    const at = responsiveCss.indexOf(`${selector} {`)
    expect(at, selector).toBeGreaterThanOrEqual(0)
    return responsiveCss.slice(at, responsiveCss.indexOf('}', at))
  }

  it('pins the bars as one block under the two headers', () => {
    expect(rule('html.root-scroll .canvas-banners')).toMatch(/position:\s*sticky;[\s\S]*top:\s*112px;/)
    // No bar pins on its own: two of them would share one slot.
    expect(rule('html.root-scroll .diff-review-banner')).not.toMatch(/position:\s*sticky/)
  })

  it('keeps only the review bar on one line: the sync notice wraps, its buttons on a row of their own', () => {
    // The one-line rules reach no bar but the review bar (they pushed the notice's buttons off a phone's edge).
    expect(responsiveCss).not.toMatch(/html\.root-scroll \.diff-banner-(actions|btn) \{[^}]*(flex-shrink|white-space)/)
    expect(rule('html.root-scroll .diff-review-banner:not(.sync-notice-banner) .diff-banner-btn')).toMatch(/white-space:\s*nowrap/)
    expect(rule('html.root-scroll .diff-review-banner:not(.sync-notice-banner) .diff-banner-actions')).toMatch(/flex-shrink:\s*0/)
    expect(rule('html.root-scroll .sync-notice-banner')).toMatch(/flex-wrap:\s*wrap/)
    expect(rule('html.root-scroll .sync-notice-banner .diff-banner-text')).toMatch(/flex:\s*1 1 100%/)
  })

  it('pins the toolbar below the block, by the variable the block publishes, only while the block is there', () => {
    expect(rule('html.root-scroll .editor-toolbar')).toMatch(/top:\s*112px !important;/)
    expect(rule('html.root-scroll .canvas-column:has(> .canvas-banners) .editor-toolbar'))
      .toContain(`top: calc(112px + var(${CANVAS_BANNERS_HEIGHT_VAR}, 0px)) !important;`)
  })
})
