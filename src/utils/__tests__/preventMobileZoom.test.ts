import { describe, it, expect, vi, afterEach } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { installPreventMobileZoom } from '../preventMobileZoom'

describe('preventMobileZoom', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('registers non-passive gesturestart/gesturechange listeners and cleans up both', () => {
    const target = new EventTarget()
    const addSpy = vi.spyOn(target, 'addEventListener')
    const cleanup = installPreventMobileZoom(target, { force: true })

    expect(addSpy).toHaveBeenCalledWith('gesturestart', expect.any(Function), { passive: false })
    expect(addSpy).toHaveBeenCalledWith('gesturechange', expect.any(Function), { passive: false })

    const startEvt = new Event('gesturestart', { cancelable: true })
    const changeEvt = new Event('gesturechange', { cancelable: true })
    const touchMoveEvt = new Event('touchmove', { cancelable: true })

    target.dispatchEvent(startEvt)
    target.dispatchEvent(changeEvt)
    target.dispatchEvent(touchMoveEvt)

    expect(startEvt.defaultPrevented).toBe(true)
    expect(changeEvt.defaultPrevented).toBe(true)
    // Single-finger scrolling must not be blocked by a non-passive touchmove listener.
    expect(touchMoveEvt.defaultPrevented).toBe(false)

    cleanup()

    const startAfter = new Event('gesturestart', { cancelable: true })
    const changeAfter = new Event('gesturechange', { cancelable: true })
    target.dispatchEvent(startAfter)
    target.dispatchEvent(changeAfter)
    expect(startAfter.defaultPrevented).toBe(false)
    expect(changeAfter.defaultPrevented).toBe(false)
  })

  it('skips gesture listeners on non-touch desktop devices and installs on touch devices', () => {
    const origTouchDesc = Object.getOwnPropertyDescriptor(navigator, 'maxTouchPoints')
    const origMatchMedia = window.matchMedia
    try {
      Object.defineProperty(navigator, 'maxTouchPoints', { value: 0, configurable: true })
      window.matchMedia = vi.fn().mockReturnValue({ matches: false } as MediaQueryList)

      const desktopTarget = new EventTarget()
      const desktopAddSpy = vi.spyOn(desktopTarget, 'addEventListener')
      const cleanupDesktop = installPreventMobileZoom(desktopTarget)
      expect(desktopAddSpy).not.toHaveBeenCalled()
      const desktopEvt = new Event('gesturestart', { cancelable: true })
      desktopTarget.dispatchEvent(desktopEvt)
      expect(desktopEvt.defaultPrevented).toBe(false)
      cleanupDesktop()

      Object.defineProperty(navigator, 'maxTouchPoints', { value: 5, configurable: true })
      const touchTarget = new EventTarget()
      const cleanupTouch = installPreventMobileZoom(touchTarget)
      const touchEvt = new Event('gesturestart', { cancelable: true })
      touchTarget.dispatchEvent(touchEvt)
      expect(touchEvt.defaultPrevented).toBe(true)
      cleanupTouch()
    } finally {
      window.matchMedia = origMatchMedia
      if (origTouchDesc) Object.defineProperty(navigator, 'maxTouchPoints', origTouchDesc)
      else delete (navigator as unknown as Record<string, unknown>).maxTouchPoints
    }
  })

  it('locks mobile viewport scaling in index.html and clamps touch inputs incl. .chat-textarea', () => {
    const html = readFileSync(resolve(process.cwd(), 'index.html'), 'utf-8')
    const match = html.match(/<meta\s+name="viewport"\s+content="([^"]+)"/i)
    expect(match).not.toBeNull()
    const content = match![1]
    expect(content).toContain('maximum-scale=1.0')
    expect(content).toContain('user-scalable=no')
    expect(content).toContain('viewport-fit=cover')

    const responsiveCss = readFileSync(resolve(process.cwd(), 'src/styles/responsive.css'), 'utf-8')
    expect(responsiveCss).toContain('.chat-textarea')
    expect(responsiveCss).toContain('font-size: 16px !important;')
  })
})
