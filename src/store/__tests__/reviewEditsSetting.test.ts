import { describe, it, expect, beforeEach } from 'vitest'
import { useAppStore } from '../useAppStore'
import { loadSavedReviewEditsDefault } from '../settingsPersistence'
import { localStorage } from '../persistence'

describe('the review-changes setting', () => {
  beforeEach(() => {
    localStorage.removeItem('web_canvas_review_edits_default')
    useAppStore.setState({ reviewEditsDefault: true, reviewEdits: true, reviewEditsDeferred: null, isStreaming: false, messages: [] })
  })

  it('defaults to on when nothing is saved', () => {
    expect(loadSavedReviewEditsDefault()).toBe(true)
  })

  it('persists the default and sets the switch with it', () => {
    useAppStore.getState().setReviewEditsDefault(false)
    expect(loadSavedReviewEditsDefault()).toBe(false)
    expect(useAppStore.getState().reviewEdits).toBe(false)
    useAppStore.getState().setReviewEditsDefault(true)
    expect(loadSavedReviewEditsDefault()).toBe(true)
    expect(useAppStore.getState().reviewEdits).toBe(true)
  })

  it('lets the switch change this tab without touching the default', () => {
    useAppStore.getState().setReviewEdits(false)
    expect(useAppStore.getState().reviewEdits).toBe(false)
    expect(useAppStore.getState().reviewEditsDefault).toBe(true)
    expect(loadSavedReviewEditsDefault()).toBe(true)
  })

  it('leaves a held switch alone and applies the new default once no run holds it', () => {
    useAppStore.setState({ messages: [{ id: 'a', role: 'assistant', content: '', agent: { run: { id: 'r', status: 'running' } } }] as never })
    useAppStore.getState().setReviewEditsDefault(false)
    expect(useAppStore.getState().reviewEdits).toBe(true)
    expect(useAppStore.getState().reviewEditsDefault).toBe(false)
    useAppStore.getState().applyDeferredReviewEdits()
    expect(useAppStore.getState().reviewEdits).toBe(true)  // still held
    useAppStore.setState({ messages: [{ id: 'a', role: 'assistant', content: '', agent: { run: { id: 'r', status: 'done' } } }] as never })
    useAppStore.getState().applyDeferredReviewEdits()
    expect(useAppStore.getState().reviewEdits).toBe(false)
    expect(useAppStore.getState().reviewEditsDeferred).toBeNull()
  })
})
