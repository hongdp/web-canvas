/**
 * What App renders again for, and what it makes its children render for.
 *
 * App is the root: before it subscribed to the fields it reads, every store
 * write re-rendered it and, with nothing memoized below, the whole tree. Now
 * a chat delta, a reasoning tick or a save-status flip must not render App at
 * all, and a keystroke — which App does follow, it hands the chapter's text
 * to the editor — must not reach the panels that show none of that text.
 *
 * App's children are replaced by counting stand-ins, memoized the way the
 * real panels are, so what is measured is App itself: which writes render it
 * and whether the props it hands down keep their identity. That the real
 * panels are memoized is checked at the end.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { Profiler, createElement, act, memo } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import App from '../App'
import { useAppStore } from '../store/useAppStore'

const { renders, lastProps } = vi.hoisted(() => ({
  renders: {} as Record<string, number>,
  lastProps: {} as Record<string, Record<string, unknown>>,
}))

/** A stand-in that counts its renders and keeps the props of the last one. */
async function standIn(name: string, memoized: boolean) {
  const react = await import('react')
  const Counted = (props: Record<string, unknown>) => {
    renders[name] = (renders[name] ?? 0) + 1
    lastProps[name] = props
    return null
  }
  return memoized ? react.memo(Counted) : Counted
}

vi.mock('../components/AppHeader', async () => ({ AppHeader: await standIn('AppHeader', true) }))
vi.mock('../components/ChaptersSidebar', async () => ({ ChaptersSidebar: await standIn('ChaptersSidebar', true) }))
vi.mock('../components/ChatPanel', async () => ({ ChatPanel: await standIn('ChatPanel', true) }))
vi.mock('../components/CanvasHeader', async () => ({ CanvasHeader: await standIn('CanvasHeader', true) }))
vi.mock('../components/CanvasFooter', async () => ({ CanvasFooter: await standIn('CanvasFooter', true) }))
vi.mock('../components/VersionHistorySidebar', async () => ({ VersionHistorySidebar: await standIn('VersionHistorySidebar', true) }))
vi.mock('../components/SettingsModal', async () => ({ SettingsModal: await standIn('SettingsModal', true) }))
vi.mock('../components/ImageGenerationModal', async () => ({ ImageGenerationModal: await standIn('ImageGenerationModal', true) }))
vi.mock('../components/AuthForm', async () => ({ AuthForm: await standIn('AuthForm', false) }))
// The editor is not memoized in the app either: it renders whenever App does.
vi.mock('../components/Editor', async () => ({ Editor: await standIn('Editor', false) }))
vi.mock('../store/bookEvents', async importOriginal => ({
  ...(await importOriginal<typeof import('../store/bookEvents')>()),
  connectBookEvents: () => () => {},
}))

/** The panels that show nothing of the open chapter's text. */
const TEXTLESS = ['AppHeader', 'ChaptersSidebar', 'ChatPanel', 'VersionHistorySidebar', 'SettingsModal', 'ImageGenerationModal']

let root: Root | null = null
let container: HTMLDivElement | null = null
let appCommits = 0

async function renderApp() {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => {
    root!.render(createElement(Profiler, { id: 'app', onRender: () => { appCommits += 1 } }, createElement(App)))
  })
  // The two modals are lazy chunks, and the model lists settle after mount.
  for (let i = 0; i < 10; i++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
}

/**
 * One store write on its own: how often each stand-in rendered, and how many
 * commits App's tree made. The commit count is only compared with zero: the
 * first update after mount commits twice (App sets its save status to the
 * value it already has when it mounts, and React renders such a component
 * once more before it can skip it — no child renders in that pass).
 */
function rendersFor(write: () => void): { app: number; children: Record<string, number> } {
  const appBefore = appCommits
  const before = { ...renders }
  act(write)
  const children: Record<string, number> = {}
  for (const name of Object.keys(renders)) {
    const count = renders[name] - (before[name] ?? 0)
    if (count > 0) children[name] = count
  }
  return { app: appCommits - appBefore, children }
}

const chapter = (id: string, title: string, content: string) =>
  ({ id, title, content, contentLoaded: true, createdAt: 't', updatedAt: 't' })

beforeEach(() => {
  for (const name of Object.keys(renders)) delete renders[name]
  appCommits = 0
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, statusText: 'OK', json: async () => ({}) }) as Response))
  useAppStore.setState({
    isStoreInitialized: true, user: { username: 'alice' }, activeBookId: 'book-1', csrfToken: 'tok',
    documents: [chapter('doc-1', 'chapter one', '<p>first text</p>'), chapter('doc-2', 'chapter two', '<p>second text</p>')],
    activeDocumentId: 'doc-1', versions: [], serverSaveStatus: 'saved', isStreaming: false, editLockedIds: null,
    streamingReasoning: '', selectedText: '', activeEditor: null, syncNotice: null,
    messages: [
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
  useAppStore.setState({ user: null, isStoreInitialized: false, isStreaming: false, editLockedIds: null, syncNotice: null })
})

describe('App', () => {
  it('mounts every panel once', async () => {
    await renderApp()
    for (const name of [...TEXTLESS, 'CanvasHeader', 'CanvasFooter']) expect(renders[name], name).toBe(1)
    expect(renders.Editor).toBeGreaterThan(0)
    expect(renders.AuthForm).toBeUndefined()
    expect(lastProps.Editor).toMatchObject({ documentId: 'doc-1', content: '<p>first text</p>' })
  })

  it('does not render for chat, reasoning, selection or save traffic', async () => {
    await renderApp()
    const writes: Record<string, () => void> = {
      'a reasoning tick': () => useAppStore.getState().setStreamingReasoning('thinking it over'),
      'a streamed chat delta': () => {
        const s = useAppStore.getState()
        s.setMessages([...s.messages.slice(0, -1), { ...s.messages[s.messages.length - 1], content: 'a reply, and more' }])
      },
      'a save starting': () => useAppStore.setState({ serverSaveStatus: 'saving' }),
      'a save finishing': () => useAppStore.setState({ serverSaveStatus: 'saved' }),
      'a settled selection': () => useAppStore.getState().setSelectedText('<p>picked</p>'),
      'a server timestamp': () => useAppStore.getState().setLastSeenServerUpdatedAt('stamp-2'),
      'a token count': () => useAppStore.getState().addSessionTokens(100, 20, 80),
    }
    for (const [name, write] of Object.entries(writes)) {
      expect(rendersFor(write), name).toEqual({ app: 0, children: {} })
    }
  })

  it('a keystroke in the open chapter reaches the editor, the header and the footer only', async () => {
    await renderApp()
    const result = rendersFor(() => useAppStore.getState().updateDocument('doc-1', { content: '<p>first text, typed</p>' }))
    expect(result.children).toEqual({ Editor: 1, CanvasHeader: 1, CanvasFooter: 1 })
    expect(lastProps.Editor.content).toBe('<p>first text, typed</p>')
    expect(lastProps.CanvasFooter.activeDoc).toMatchObject({ content: '<p>first text, typed</p>' })
  })

  it('a write to another chapter renders App but no memoized panel', async () => {
    await renderApp()
    const result = rendersFor(() => useAppStore.getState().updateDocument('doc-2', { content: '<p>second text, typed</p>' }))
    expect(result.app).toBeGreaterThan(0)
    expect(result.children).toEqual({ Editor: 1 })
  })

  it('hands the same callbacks down on every render', async () => {
    await renderApp()
    const handlers = () => ({
      onOpenSettings: lastProps.AppHeader.onOpenSettings,
      closeHistory: lastProps.VersionHistorySidebar.onClose,
      closeSettings: lastProps.SettingsModal.onClose,
      closeImageGen: lastProps.ImageGenerationModal.onClose,
      onInsertImage: lastProps.ImageGenerationModal.onInsertImage,
      forceSave: lastProps.ChatPanel.forceSave,
      setSaveStatus: lastProps.ChatPanel.setSaveStatus,
      triggerUnsaved: lastProps.CanvasHeader.triggerUnsaved,
      onOpenImageGen: lastProps.CanvasHeader.onOpenImageGen,
    })
    const before = handlers()
    // Each stand-in keeps the props of its latest render: make every one render again.
    act(() => useAppStore.getState().updateDocument('doc-1', { content: '<p>changed</p>' }))
    act(() => (lastProps.CanvasHeader.setIsHistoryOpen as (open: boolean) => void)(true))
    act(() => (lastProps.AppHeader.onOpenSettings as () => void)())
    act(() => (lastProps.CanvasHeader.onOpenImageGen as (text: string) => void)('a lamp on a desk'))
    expect(lastProps.VersionHistorySidebar.isHistoryOpen).toBe(true)
    expect(lastProps.ChatPanel.isHistoryOpen).toBe(true)
    expect(lastProps.SettingsModal.isOpen).toBe(true)
    expect(lastProps.ImageGenerationModal).toMatchObject({ isOpen: true, initialPrompt: 'a lamp on a desk' })
    const after = handlers()
    for (const name of Object.keys(before) as Array<keyof typeof before>) expect(after[name], name).toBe(before[name])
  })

  it('the settings opener it hands down opens the modal, and the modal\'s closer closes it', async () => {
    await renderApp()
    expect(lastProps.SettingsModal.isOpen).toBe(false)
    const result = rendersFor(() => (lastProps.AppHeader.onOpenSettings as () => void)())
    expect(lastProps.SettingsModal.isOpen).toBe(true)
    // Opening the modal is App state: only the modal's props changed.
    expect(result.children).toEqual({ Editor: 1, SettingsModal: 1 })
    act(() => (lastProps.SettingsModal.onClose as () => void)())
    expect(lastProps.SettingsModal.isOpen).toBe(false)
  })

  it('a book with no chapter hands the header and footer one stand-in chapter, the same on every render', async () => {
    useAppStore.setState({ documents: [], activeDocumentId: '' })
    await renderApp()
    const shown = lastProps.CanvasFooter.activeDoc
    expect(shown).toMatchObject({ id: 'default', content: '<p>Start writing...</p>' })
    const result = rendersFor(() => useAppStore.getState().toggleSidebar())
    expect(result.app).toBeGreaterThan(0)
    expect(result.children).toEqual({})
    expect(lastProps.CanvasFooter.activeDoc).toBe(shown)
    act(() => useAppStore.getState().toggleSidebar())
  })
})

// responsive.css pins the bars above the chapter as one block and the
// formatting toolbar below it; it relies on this structure.
describe('the bars above the chapter', () => {
  const pending = '<p>first <ins class="diff-addition" data-diff-id="d1">new </ins>text</p>'
  const column = () => container!.querySelector('.canvas-column') as HTMLElement

  it('render as one block in the column, right before the editor, only while one shows', async () => {
    await renderApp()
    expect(column().querySelector('.canvas-banners')).toBeNull()
    act(() => {
      useAppStore.setState({ documents: useAppStore.getState().documents.map(d => d.id === 'doc-1' ? { ...d, content: pending } : d) })
      useAppStore.getState().setSyncNotice({ kind: 'conflict', documentTitle: 'chapter one' })
    })
    const block = column().querySelector(':scope > .canvas-banners')!
    expect(block).not.toBeNull()
    expect([...block.children].map(c => c.className)).toEqual(['diff-review-banner sync-notice-banner', 'diff-review-banner'])
    expect(block.nextElementSibling?.className).toBe('canvas-editor-container')
    expect(column().style.getPropertyValue('--canvas-banners-height')).not.toBe('')

    act(() => { useAppStore.getState().setSyncNotice(null) })
    expect([...column().querySelector(':scope > .canvas-banners')!.children].map(c => c.className)).toEqual(['diff-review-banner'])

    // Every change resolved: the block is gone, and so is the height it published.
    act(() => { useAppStore.setState({ documents: useAppStore.getState().documents.map(d => d.id === 'doc-1' ? { ...d, content: '<p>first new text</p>' } : d) }) })
    expect(column().querySelector('.canvas-banners')).toBeNull()
    expect(column().style.getPropertyValue('--canvas-banners-height')).toBe('')
  })
})

describe('the real panels', () => {
  it('are memoized, so the stand-ins above stand for them', async () => {
    const memoMark = (memo(() => null) as unknown as { $$typeof: symbol }).$$typeof
    const real = {
      ...await vi.importActual<typeof import('../components/AppHeader')>('../components/AppHeader'),
      ...await vi.importActual<typeof import('../components/ChaptersSidebar')>('../components/ChaptersSidebar'),
      ...await vi.importActual<typeof import('../components/ChatPanel')>('../components/ChatPanel'),
      ...await vi.importActual<typeof import('../components/CanvasHeader')>('../components/CanvasHeader'),
      ...await vi.importActual<typeof import('../components/CanvasFooter')>('../components/CanvasFooter'),
      ...await vi.importActual<typeof import('../components/VersionHistorySidebar')>('../components/VersionHistorySidebar'),
      ...await vi.importActual<typeof import('../components/SettingsModal')>('../components/SettingsModal'),
      ...await vi.importActual<typeof import('../components/ImageGenerationModal')>('../components/ImageGenerationModal'),
    }
    const names = Object.keys(real).sort()
    expect(names).toEqual([...TEXTLESS, 'CanvasHeader', 'CanvasFooter'].sort())
    for (const name of names) {
      expect((real as Record<string, unknown> as Record<string, { $$typeof?: symbol }>)[name].$$typeof, name).toBe(memoMark)
    }
  })
})
