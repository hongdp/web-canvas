/**
 * The small actions of the chat and UI slices (slices/chatSlice, uiSlice).
 * The edit lock itself is in editLock.test.ts.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import { loadSavedSidebarOpen } from '../settingsPersistence'
import { cookieJar } from './storeTestKit'

const NOW = new Date('2026-11-02T08:00:00Z')

let jar: ReturnType<typeof cookieJar>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(NOW)
  window.localStorage.clear()
  jar = cookieJar()
  useAppStore.setState({
    user: null,
    messages: [{ id: 'm1', role: 'user', content: 'hello', timestamp: '2026-11-01T00:00:00Z' }],
    isStreaming: false,
    editLockedIds: null,
    sessionInputTokens: 0, sessionOutputTokens: 0, sessionCacheHitTokens: 0, sessionCacheMissTokens: 0,
    lastTurnCache: null,
    isSidebarOpen: true,
    polishRequest: null
  })
})

afterEach(() => {
  jar.restore()
  vi.useRealTimers()
})

describe('chat messages', () => {
  it('addMessage appends, leaving the earlier list untouched', () => {
    const before = useAppStore.getState().messages
    useAppStore.getState().addMessage({ id: 'm2', role: 'assistant', content: 'hi', timestamp: NOW.toISOString() })
    expect(useAppStore.getState().messages.map(m => m.id)).toEqual(['m1', 'm2'])
    expect(before.map(m => m.id)).toEqual(['m1'])
  })

  it('setMessages replaces the list', () => {
    const next = [{ id: 'm9', role: 'user' as const, content: 'a question', timestamp: NOW.toISOString() }]
    useAppStore.getState().setMessages(next)
    expect(useAppStore.getState().messages).toBe(next)
  })

  it('clearChat leaves one assistant note', () => {
    useAppStore.getState().clearChat()
    const messages = useAppStore.getState().messages
    expect(messages).toHaveLength(1)
    expect(messages[0]).toMatchObject({ id: `welcome-${NOW.getTime()}`, role: 'assistant', timestamp: NOW.toISOString() })
    expect(messages[0].content.length).toBeGreaterThan(0)
  })
})

describe('streaming and the edit locks', () => {
  it('setStreaming(false) releases the locks; setStreaming(true) keeps what is set', () => {
    useAppStore.getState().setStreaming(true)
    useAppStore.getState().setEditLockedIds(['a'])
    useAppStore.getState().setStreaming(true)
    expect(useAppStore.getState()).toMatchObject({ isStreaming: true, editLockedIds: ['a'] })

    useAppStore.getState().setStreaming(false)
    expect(useAppStore.getState()).toMatchObject({ isStreaming: false, editLockedIds: null })
  })

  it('setEditLockedIds keeps the same array when the ids did not change', () => {
    useAppStore.getState().setEditLockedIds(['a', 'b'])
    const held = useAppStore.getState().editLockedIds
    useAppStore.getState().setEditLockedIds(['a', 'b'])
    expect(useAppStore.getState().editLockedIds).toBe(held)
    useAppStore.getState().setEditLockedIds(['b', 'a'])
    expect(useAppStore.getState().editLockedIds).toEqual(['b', 'a'])
    useAppStore.getState().setEditLockedIds(null)
    expect(useAppStore.getState().editLockedIds).toBeNull()
  })
})

describe('session token counters', () => {
  const counters = () => {
    const s = useAppStore.getState()
    return { input: s.sessionInputTokens, output: s.sessionOutputTokens, hit: s.sessionCacheHitTokens, miss: s.sessionCacheMissTokens }
  }

  it('add up input, output, and the cached and uncached parts of the input', () => {
    useAppStore.getState().addSessionTokens(1000, 200, 600)
    useAppStore.getState().addSessionTokens(500, 50)
    expect(counters()).toEqual({ input: 1500, output: 250, hit: 600, miss: 900 })
  })

  it('never count more cached tokens than there was input', () => {
    useAppStore.getState().addSessionTokens(100, 10, 250)
    expect(counters()).toEqual({ input: 100, output: 10, hit: 100, miss: 0 })
  })

  it('reset to zero, leaving the last turn’s cache record', () => {
    const record = { promptTokens: 1000, cachedTokens: 600 }
    useAppStore.getState().setLastTurnCache(record)
    useAppStore.getState().addSessionTokens(1000, 200, 600)
    useAppStore.getState().resetSessionTokens()
    expect(counters()).toEqual({ input: 0, output: 0, hit: 0, miss: 0 })
    expect(useAppStore.getState().lastTurnCache).toEqual(record)
  })
})

describe('the UI slice', () => {
  it('toggleSidebar flips the sidebar and remembers it', () => {
    useAppStore.getState().toggleSidebar()
    expect(useAppStore.getState().isSidebarOpen).toBe(false)
    expect(ls.getItem('web_canvas_sidebar_open')).toBe('false')
    expect(jar.cookies.get('__Secure-web_canvas_sidebar_open')).toBe('false')
    expect(loadSavedSidebarOpen()).toBe(false)

    useAppStore.getState().toggleSidebar()
    expect(useAppStore.getState().isSidebarOpen).toBe(true)
    expect(loadSavedSidebarOpen()).toBe(true)
  })

  it('requestPolish names the chapter with a fresh nonce; clearPolishRequest takes it back', () => {
    useAppStore.getState().requestPolish('a')
    expect(useAppStore.getState().polishRequest).toEqual({ documentId: 'a', nonce: NOW.getTime() })
    useAppStore.getState().clearPolishRequest()
    expect(useAppStore.getState().polishRequest).toBeNull()
  })

  it('holds the selection text, its chapter owner, and the streamed reasoning tail', () => {
    useAppStore.getState().setSelectedText('a few words', 'doc-2')
    useAppStore.getState().setStreamingReasoning('thinking')
    expect(useAppStore.getState()).toMatchObject({
      selectedText: 'a few words',
      selectedDocumentId: 'doc-2',
      streamingReasoning: 'thinking'
    })
    useAppStore.getState().setSelectedText('')
    expect(useAppStore.getState()).toMatchObject({ selectedText: '', selectedDocumentId: null })
  })
})
