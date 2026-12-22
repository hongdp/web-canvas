/**
 * Shared store-internal types. AppState is the intersection of the slice
 * interfaces; slices import it TYPE-ONLY from here so no value-level import
 * cycle exists between the slice modules and the combined store.
 */
import type { LLMProvider, ProviderConfig, SystemPromptTemplate } from '../types/llm'
import type { ChatMessage } from '../types/chat'
import type { DocumentsSlice } from './slices/documentsSlice'
import type { VersionsSlice } from './slices/versionsSlice'
import type { ChatSlice } from './slices/chatSlice'
import type { SettingsSlice } from './slices/settingsSlice'
import type { UiSlice } from './slices/uiSlice'
import type { BooksSlice } from './slices/booksSlice'
import type { AuthSlice } from './slices/authSlice'
import type { AttachmentsSlice } from './slices/attachmentsSlice'

export type AppState = DocumentsSlice &
  VersionsSlice &
  ChatSlice &
  SettingsSlice &
  UiSlice &
  BooksSlice &
  AuthSlice &
  AttachmentsSlice

// Minimal shapes of the document/version metadata returned by the books API
// (content is omitted server-side and lazy-loaded on demand).
export interface ServerDocumentMeta {
  id: string
  title: string
  createdAt: string
  updatedAt: string
  pinned?: boolean
  revision?: number
}

export interface ServerVersionMeta {
  id: string
  documentId: string
  title: string
  timestamp: string
}

/** The settings a book's GET carries beside its chapter and version lists. */
export interface ServerBookSettings {
  bookTitle?: string
  activeDocumentId?: string
  activeProvider?: LLMProvider
  providerConfigs?: Record<LLMProvider, ProviderConfig>
  customSystemPrompts?: SystemPromptTemplate[]
  activeSystemPromptId?: string
  theme?: 'dark' | 'light'
  messages?: ChatMessage[]
  debugMode?: boolean
}
