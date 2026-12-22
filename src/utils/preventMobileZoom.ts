/**
 * Detect touch-capable devices (phones and tablets, including tablets with a trackpad)
 * while excluding non-touch desktop browsers such as macOS Safari on a MacBook trackpad.
 */
export function isTouchCapableDevice(): boolean {
  if (typeof navigator !== 'undefined' && navigator.maxTouchPoints > 0) {
    return true
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(any-pointer: coarse)').matches
  }
  return false
}

/**
 * Prevent pinch-to-zoom gestures on iOS Safari without degrading scroll performance.
 *
 * Problem: iOS Safari ignores `user-scalable=no` in `<meta name="viewport">` and
 *   still zooms the visual viewport on two-finger pinch gestures.
 * Root Cause: Safari dispatches proprietary `gesturestart` / `gesturechange`
 *   events for pinch-zoom even when viewport scaling is disabled.
 * Fix: On touch-capable devices, cancel `gesturestart` and `gesturechange` with
 *   non-passive listeners. We deliberately avoid a non-passive `touchmove`
 *   listener on `document` because that blocks compositor-thread single-finger
 *   scrolling, and we skip non-touch desktop browsers so macOS Safari keeps
 *   trackpad pinch-to-zoom. Android browsers already respect
 *   `maximum-scale=1.0, user-scalable=no` plus CSS `touch-action: pan-x pan-y`.
 */
export function installPreventMobileZoom(
  target: EventTarget = document,
  options?: { force?: boolean },
): () => void {
  if (!options?.force && !isTouchCapableDevice()) {
    return () => {}
  }

  const preventZoom = (event: Event) => {
    event.preventDefault()
  }

  target.addEventListener('gesturestart', preventZoom, { passive: false })
  target.addEventListener('gesturechange', preventZoom, { passive: false })

  return () => {
    target.removeEventListener('gesturestart', preventZoom)
    target.removeEventListener('gesturechange', preventZoom)
  }
}
