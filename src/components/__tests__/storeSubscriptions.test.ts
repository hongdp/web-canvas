/**
 * What each store-connected component renders again for.
 *
 * Problem: every component read the store with a selector-less
 *   `useAppStore()`, which hands back the whole state object — a new one on
 *   every `set`. A streamed delta, a reasoning tick, a save-status flip or a
 *   selection change re-rendered the chapter list, both headers, the footer,
 *   the version list and the two closed modals.
 * Fix: each component subscribes to the fields it reads. These tests mount
 *   the real components and count the commits their subtree makes: a store
 *   write to a field a component does not read must cause none, and a write
 *   to one it does read must still reach it.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { Profiler, createElement, act, type ReactElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { useAppStore } from '../../store/useAppStore'
import { CanvasFooter } from '../CanvasFooter'
import { VersionHistorySidebar } from '../VersionHistorySidebar'
import { AppHeader } from '../AppHeader'
import { CanvasHeader } from '../CanvasHeader'
import { ChaptersSidebar } from '../ChaptersSidebar'
import { SettingsModal } from '../SettingsModal'
import { ImageGenerationModal } from '../ImageGenerationModal'
import { AuthForm } from '../AuthForm'
import { Editor } from '../Editor'
import { ChatPanel } from '../ChatPanel'
import { useModelFetcher } from '../../hooks/useModelFetcher'
import { exportDocument } from '../../utils/export'

// The export itself (a download) is not what is tested here: what it is handed is.
vi.mock('../../utils/export', () => ({ exportDocument: vi.fn() }))

if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver
}

const noop = () => {}
const chapter = (id: string, title: string, content: string) =>
  ({ id, title, content, contentLoaded: true, createdAt: 't', updatedAt: 't' })
const firstChapter = chapter('doc-1', 'chapter one', '<p>first text</p>')

let root: Root | null = null
let container: HTMLDivElement | null = null
let commits = 0

/** Mounts `element` and counts every later commit in which something inside it rendered. */
async function mountCounted(element: ReactElement) {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => {
    root!.render(createElement(Profiler, { id: 'counted', onRender: () => { commits += 1 } }, element))
  })
  commits = 0
}

/** One store write, on its own, and how many commits it caused. */
function commitsFor(write: () => void): number {
  const before = commits
  act(write)
  return commits - before
}

/** Store writes of the kinds that happen many times a minute while the app is in use. */
const WRITES: Record<string, () => void> = {
  'a reasoning tick': () => useAppStore.getState().setStreamingReasoning(`thinking ${Math.random()}`),
  'a streamed chat delta': () => {
    const s = useAppStore.getState()
    s.setMessages([...s.messages.slice(0, -1), { ...s.messages[s.messages.length - 1], content: `reply ${Math.random()}` }])
  },
  'a save-status flip': () => useAppStore.setState(s => ({ serverSaveStatus: s.serverSaveStatus === 'saving' ? 'saved' : 'saving' })),
  'a settled selection': () => useAppStore.getState().setSelectedText(`<p>picked ${Math.random()}</p>`),
  'a keystroke in another chapter': () => useAppStore.getState().updateDocument('doc-2', { content: `<p>typed ${Math.random()}</p>` }),
  'a server timestamp': () => useAppStore.getState().setLastSeenServerUpdatedAt(`stamp ${Math.random()}`),
}

const expectUntouchedBy = (names: string[]) => {
  for (const name of names) expect(commitsFor(WRITES[name]), name).toBe(0)
}
const ALL = Object.keys(WRITES)
const allBut = (...skipped: string[]) => ALL.filter(name => !skipped.includes(name))

let savedProvider: ReturnType<typeof useAppStore.getState>['activeProvider']
let savedConfigs: ReturnType<typeof useAppStore.getState>['providerConfigs']
beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, statusText: 'OK', json: async () => ({}) }) as Response))
  savedProvider = useAppStore.getState().activeProvider
  savedConfigs = useAppStore.getState().providerConfigs
  useAppStore.setState({
    user: null, activeBookId: 'book-1', isStreaming: false, editLockedIds: null, streamingReasoning: '', selectedText: '',
    documents: [firstChapter, chapter('doc-2', 'chapter two', '<p>second text</p>')],
    activeDocumentId: 'doc-1', versions: [], serverSaveStatus: 'saved', activeEditor: null,
    messages: [
      { id: 'welcome', role: 'assistant', content: 'hello', timestamp: '2026-01-02T03:04:05.000Z' },
      { id: 'u-1', role: 'user', content: 'a request', timestamp: '2026-01-02T03:05:05.000Z' },
      { id: 'a-1', role: 'assistant', content: 'a reply', timestamp: '2026-01-02T03:06:05.000Z' },
    ],
  })
})

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
  vi.unstubAllGlobals()
  vi.mocked(exportDocument).mockClear()
  useAppStore.setState({ activeProvider: savedProvider, providerConfigs: savedConfigs, activeEditor: null, isStreaming: false, editLockedIds: null })
})

describe('store writes a component does not read cause it no render', () => {
  it('the footer: only the token counters reach it', async () => {
    await mountCounted(createElement(CanvasFooter, { activeDoc: firstChapter }))
    expectUntouchedBy(ALL)
    expect(commitsFor(() => useAppStore.getState().addSessionTokens(120, 30, 100))).toBe(1)
    expect(container!.querySelector('.footer-tokens')!.textContent).toContain('In: 120')
  })

  it('the version history drawer: only the snapshots and the open chapter reach it', async () => {
    await mountCounted(createElement(VersionHistorySidebar, { isHistoryOpen: true, onClose: noop }))
    expectUntouchedBy(ALL)
    expect(commitsFor(() => useAppStore.setState({
      versions: [{ id: 'v-1', documentId: 'doc-1', title: 'a snapshot', content: '<p>x</p>', timestamp: '2026-01-02T03:04:05.000Z' }]
    }))).toBe(1)
    expect(container!.querySelector('.history-item-title')!.textContent).toBe('a snapshot')
  })

  it('the application bar: the theme and the sidebar switch reach it', async () => {
    await mountCounted(createElement(AppHeader, { layoutMode: 'desktop', onOpenSettings: noop }))
    expectUntouchedBy(ALL)
    expect(commitsFor(() => useAppStore.getState().toggleSidebar())).toBe(1)
    act(() => useAppStore.getState().toggleSidebar())
  })

  it('the canvas header: the chapter list is not subscribed to, the save badge is', async () => {
    await mountCounted(createElement(CanvasHeader, {
      activeDoc: firstChapter, layoutMode: 'desktop', saveStatus: 'saved', forceSave: noop, triggerUnsaved: noop,
      isHistoryOpen: false, setIsHistoryOpen: noop, onOpenImageGen: noop
    }))
    expectUntouchedBy(allBut('a save-status flip', 'a settled selection'))
    expect(commitsFor(WRITES['a save-status flip'])).toBe(1)
  })

  it('the canvas header exports the chapters as they are at the click, though it never rendered for them', async () => {
    await mountCounted(createElement(CanvasHeader, {
      activeDoc: firstChapter, layoutMode: 'desktop', saveStatus: 'saved', forceSave: noop, triggerUnsaved: noop,
      isHistoryOpen: false, setIsHistoryOpen: noop, onOpenImageGen: noop
    }))
    expect(commitsFor(() => useAppStore.getState().updateDocument('doc-2', { content: '<p>second text, typed since</p>' }))).toBe(0)

    act(() => { container!.querySelector<HTMLButtonElement>('#export-dropdown-trigger')!.click() })
    const wholeBookHtml = [...container!.querySelectorAll<HTMLButtonElement>('.dropdown-item')].filter(b => b.textContent === 'HTML (.html)')[1]
    act(() => { wholeBookHtml.click() })

    expect(vi.mocked(exportDocument)).toHaveBeenCalledTimes(1)
    const [format, exportAll, chapters, shown] = vi.mocked(exportDocument).mock.calls[0]
    expect([format, exportAll]).toEqual(['html', true])
    expect(chapters).toBe(useAppStore.getState().documents)
    expect(chapters.map(d => d.content)).toEqual(['<p>first text</p>', '<p>second text, typed since</p>'])
    expect(shown).toBe(firstChapter)
  })

  it('the chapters sidebar: chat and save traffic do not reach it, the chapters do', async () => {
    await mountCounted(createElement(ChaptersSidebar))
    expectUntouchedBy(allBut('a keystroke in another chapter'))
    expect(commitsFor(() => useAppStore.getState().updateDocument('doc-2', { title: 'chapter two, renamed' }))).toBe(1)
    expect(container!.textContent).toContain('chapter two, renamed')
  })

  it('the closed settings modal', async () => {
    await mountCounted(createElement(SettingsModal, { isOpen: false, onClose: noop }))
    expectUntouchedBy(ALL)
    expect(commitsFor(() => useAppStore.getState().setProvider(savedProvider === 'gemini' ? 'grok' : 'gemini'))).toBeGreaterThan(0)
  })

  it('the closed image modal', async () => {
    await mountCounted(createElement(ImageGenerationModal, { isOpen: false, onClose: noop, initialPrompt: '', documentContext: '', onInsertImage: noop }))
    expectUntouchedBy(ALL)
    expect(commitsFor(() => useAppStore.getState().setProvider(savedProvider === 'gemini' ? 'grok' : 'gemini'))).toBe(1)
  })

  it('the sign-in form', async () => {
    await mountCounted(createElement(AuthForm))
    expectUntouchedBy(ALL)
  })

  it('the editor: only a lock on its own chapter reaches it', async () => {
    await mountCounted(createElement(Editor, { content: '<p>first text</p>', onChange: noop, documentId: 'doc-1' }))
    expect(useAppStore.getState().activeEditor).not.toBeNull()
    commits = 0
    expectUntouchedBy(ALL)
    expect(commitsFor(() => {
      useAppStore.getState().setStreaming(true)
      useAppStore.getState().setEditLockedIds(['doc-1'])
    })).toBe(1)
    expect(useAppStore.getState().activeEditor!.isEditable).toBe(false)
  })

  it('the chat panel: chapters and save traffic do not reach it, the conversation does', async () => {
    await mountCounted(createElement(ChatPanel, { chatWidth: 380, layoutMode: 'desktop', isHistoryOpen: false, forceSave: noop, setSaveStatus: noop }))
    expectUntouchedBy(['a save-status flip', 'a keystroke in another chapter', 'a server timestamp'])
    expect(commitsFor(WRITES['a streamed chat delta'])).toBe(1)
  })

  it('a component using the model fetcher: only the provider settings reach it', async () => {
    let renders = 0
    const Probe = () => {
      renders += 1
      useModelFetcher(false, noop, noop)
      return null
    }
    await mountCounted(createElement(Probe))
    renders = 0
    for (const name of ALL) act(WRITES[name])
    expect(renders).toBe(0)
    act(() => useAppStore.getState().updateProviderConfig('gemini', { maxOutputTokens: 4321 }))
    expect(renders).toBe(1)
  })
})
