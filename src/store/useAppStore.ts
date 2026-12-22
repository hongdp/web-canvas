/**
 * Combined app store. The state lives in slice creators under ./slices/*;
 * this module combines them into the single Zustand store, wires the
 * beforeunload flush and the debounced auto-save subscription, and
 * re-exports the store's public API for import sites outside src/store/.
 */
import { create } from 'zustand'

export type { LLMProvider } from '../types/llm'
export type { CanvasDocument } from '../types/document'
export { initializeStoreFromServer } from './serverSync'
export { isEditLocked } from './slices/chatSlice'
export type { DocumentWriteOptions } from './slices/documentsSlice'

import { flushPendingDocumentSave } from './persistence'
import type { AppState } from './types'
import { createDocumentsSlice } from './slices/documentsSlice'
import { createVersionsSlice } from './slices/versionsSlice'
import { createChatSlice } from './slices/chatSlice'
import { createSettingsSlice } from './slices/settingsSlice'
import { createUiSlice } from './slices/uiSlice'
import { createBooksSlice } from './slices/booksSlice'
import { createAuthSlice } from './slices/authSlice'
import { createAttachmentsSlice } from './slices/attachmentsSlice'
import { getIsInitialized, schedulePendingSave } from './syncRuntime'

if (typeof window !== 'undefined') {
  window.addEventListener('beforeunload', () => {
    const state = useAppStore.getState()
    flushPendingDocumentSave(state.documents)
  })
}

export const useAppStore = create<AppState>()((...a) => ({
  ...createDocumentsSlice(...a),
  ...createVersionsSlice(...a),
  ...createChatSlice(...a),
  ...createSettingsSlice(...a),
  ...createUiSlice(...a),
  ...createBooksSlice(...a),
  ...createAuthSlice(...a),
  ...createAttachmentsSlice(...a),
}))

/**
 * The state whose change (by identity) is a reason to save the book.
 * `versions` is among them although the book's PUT does not carry it
 * (snapshots are posted one by one).
 */
const SYNCABLE_KEYS = [
  'documents',
  'versions',
  'bookTitle',
  'activeDocumentId',
  'activeProvider',
  'providerConfigs',
  'customSystemPrompts',
  'activeSystemPromptId',
  'theme',
  'messages',
  'debugMode',
] as const satisfies readonly (keyof AppState)[]

type SyncableKey = typeof SYNCABLE_KEYS[number]
type SyncableState = Pick<AppState, SyncableKey>

const pickSyncable = (state: AppState): SyncableState => {
  const picked: Partial<Record<SyncableKey, unknown>> = {}
  for (const key of SYNCABLE_KEYS) picked[key] = state[key]
  return picked as SyncableState
}

let lastSyncableState: SyncableState = pickSyncable(useAppStore.getState())

const hasSyncableChanges = (state: AppState): boolean =>
  SYNCABLE_KEYS.some(key => state[key] !== lastSyncableState[key])

useAppStore.subscribe((state) => {
  if (!getIsInitialized()) {
    lastSyncableState = pickSyncable(state)
    return
  }
  if (!state.user) {
    if (useAppStore.getState().serverSaveStatus !== 'local-only') {
      useAppStore.setState({ serverSaveStatus: 'local-only' })
    }
    return // Don't auto-save if user is not logged in
  }

  if (!hasSyncableChanges(state)) {
    return // No syncable data changed (e.g. only serverSaveStatus, activeEditor, or selectedText changed)
  }

  lastSyncableState = pickSyncable(state)

  if (useAppStore.getState().serverSaveStatus !== 'saving') {
    useAppStore.setState({ serverSaveStatus: 'saving' })
  }

  schedulePendingSave(async () => {
    await useAppStore.getState().syncToServer()
  }, 3000) // 3-second debounce to accumulate edits and reduce server communication
})
