/**
 * Vitest global setup: polyfill localStorage for jsdom environments
 * that don't implement the full Storage API (e.g., when --localstorage-file is absent),
 * and tell React this is a test environment.
 */

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined
}

// React warns on every act() call ("The current testing environment is not
// configured to support act(...)") unless the environment says it supports it.
// The hook and component tests drive React through act directly.
globalThis.IS_REACT_ACT_ENVIRONMENT = true

// Build a simple in-memory localStorage polyfill
const store: Record<string, string> = {}

const localStoragePolyfill: Storage = {
  getItem: (key: string) => store[key] ?? null,
  setItem: (key: string, value: string) => { store[key] = String(value) },
  removeItem: (key: string) => { delete store[key] },
  clear: () => { Object.keys(store).forEach(k => delete store[k]) },
  key: (index: number) => Object.keys(store)[index] ?? null,
  get length() { return Object.keys(store).length }
}

Object.defineProperty(window, 'localStorage', {
  value: localStoragePolyfill,
  writable: true,
  configurable: true
})
