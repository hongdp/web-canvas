/**
 * Shared fixtures for the store's tests: a request-logging API stub, an
 * in-memory stand-in for the IndexedDB wrapper, and a cookie jar.
 *
 * Not a test file (the runner collects only *.test.ts); import it from one.
 * Every stub here is undone by `vi.unstubAllGlobals()` / `vi.restoreAllMocks()`
 * except the cookie jar, which returns its own `restore`.
 */
import { vi } from 'vitest'
import { db } from '../persistence'
import type { CanvasDocument } from '../../types/document'

export interface ApiCall {
  method: string
  url: string
  /** The parsed JSON body, or null when the request had none. */
  body: Record<string, unknown> | null
  headers: Record<string, string>
}

export const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

/**
 * Replace the global fetch. `route` answers a request, or returns undefined
 * for `{ success: true }`. Returns the log of every request made.
 */
export function stubApi(route: (call: ApiCall) => Response | undefined | Promise<Response | undefined>): ApiCall[] {
  const calls: ApiCall[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const call: ApiCall = {
      method: init?.method ?? 'GET',
      url: String(input),
      body: typeof init?.body === 'string' ? JSON.parse(init.body) as Record<string, unknown> : null,
      headers: (init?.headers ?? {}) as Record<string, string>
    }
    calls.push(call)
    return (await route(call)) ?? json({ success: true })
  }))
  return calls
}

/** `METHOD url` of each call, for asserting on which requests were made. */
export const requestLines = (calls: ApiCall[]): string[] => calls.map(c => `${c.method} ${c.url}`)

/**
 * jsdom has no IndexedDB. Back the wrapper with a Map so loads return what
 * was saved and a test can see which keys a store action wrote or removed.
 */
export function memoryIndexedDb(initial: Record<string, unknown> = {}): { records: Map<string, unknown>; removed: string[] } {
  const records = new Map<string, unknown>(Object.entries(initial))
  const removed: string[] = []
  vi.spyOn(db, 'get').mockImplementation((async (key: string) => records.get(key) ?? null) as typeof db.get)
  vi.spyOn(db, 'set').mockImplementation(async (key: string, value: unknown) => { records.set(key, value) })
  vi.spyOn(db, 'remove').mockImplementation(async (key: string) => { records.delete(key); removed.push(key) })
  return { records, removed }
}

/**
 * A `document.cookie` that behaves like a jar for the helpers in
 * settingsPersistence: a write sets one cookie, a write with a past
 * `expires` removes it, a read lists what is left. The app's cookies are
 * `__Secure-` prefixed and written with `Secure`, which a jsdom page on http
 * does not keep.
 */
export function cookieJar(initial: Record<string, string> = {}): { cookies: Map<string, string>; restore: () => void } {
  const cookies = new Map<string, string>(Object.entries(initial).map(([k, v]) => [k, encodeURIComponent(v)]))
  Object.defineProperty(document, 'cookie', {
    configurable: true,
    get: () => [...cookies].map(([k, v]) => `${k}=${v}`).join('; '),
    set: (assignment: string) => {
      const [pair, ...attributes] = assignment.split(';')
      const at = pair.indexOf('=')
      const name = pair.slice(0, at).trim()
      const expires = attributes.map(a => a.trim()).find(a => a.toLowerCase().startsWith('expires='))
      if (expires && Date.parse(expires.slice('expires='.length)) <= Date.now()) cookies.delete(name)
      else cookies.set(name, pair.slice(at + 1))
    }
  })
  return {
    cookies,
    // The own property shadows Document.prototype's accessor; removing it brings jsdom's back.
    restore: () => { delete (document as { cookie?: string }).cookie }
  }
}

/** A loaded chapter. */
export const chapter = (id: string, extra: Partial<CanvasDocument> = {}): CanvasDocument => ({
  id, title: `Ch ${id}`, content: `<p>${id}</p>`, contentLoaded: true,
  createdAt: '2026-10-06T00:00:00Z', updatedAt: '2026-10-06T00:00:00Z', ...extra
})

/**
 * Let detached promise chains (fire-and-forget requests) run to completion.
 * Uses the real setImmediate, so a test with fake timers must leave it real:
 * `vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })`.
 */
export async function settle(turns = 5): Promise<void> {
  for (let i = 0; i < turns; i++) await new Promise<void>(resolve => setImmediate(resolve))
}
