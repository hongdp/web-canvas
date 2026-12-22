/**
 * The body of `POST /api/books/{id}/runs` for one turn (pure): what the
 * server needs from this tab to run it — the request, the provider settings
 * and the conversation before it.
 */
import type { AppState } from '../../store/types'
import type { ServerRunRequest } from '../../services/serverRuns'
import { CLIENT_ID } from '../../store/documentSync'

/** One turn as the chat hook sends it. */
export interface RunTurn {
  promptText: string
  images?: string[]
  /** The conversation before this turn. */
  historySource: ServerRunRequest['history']
  userMsgId: string
  assistantMsgId: string
  /** The Polish button's run (no agent loop). */
  polish?: { documentId: string; language: 'zh' | 'en' }
  /** The prompt is a clicked ask_user choice (the model's text, not the user's). */
  fromChoice?: boolean
}

type RunRequestState = Pick<AppState,
  'providerConfigs' | 'activeProvider' | 'customSystemPrompts' | 'activeSystemPromptId' | 'activeDocumentId' |
  'polishPrompt' | 'discoveredContextWindows' | 'reviewEdits'>

/**
 * `config` is copied field by field: a provider setting the server should
 * apply must be named here, or the run silently goes without it (the
 * test in hooks/__tests__/runRequest.test.ts pins the set).
 */
export function buildRunRequest(state: RunRequestState, turn: RunTurn, selectedText: string): ServerRunRequest {
  const cfg = state.providerConfigs[state.activeProvider]
  const preset = state.customSystemPrompts.find(p => p.id === state.activeSystemPromptId)
  return {
    prompt: turn.promptText,
    images: turn.images,
    provider: state.activeProvider,
    config: {
      apiKey: cfg.apiKey, model: cfg.model, baseUrl: cfg.baseUrl, maxOutputTokens: cfg.maxOutputTokens,
      geminiSafetySettings: cfg.geminiSafetySettings, reasoningEffort: cfg.reasoningEffort, documentProtocol: cfg.documentProtocol,
      agentTools: cfg.agentTools, agentMaxSteps: cfg.agentMaxSteps, continueAfterWrites: cfg.continueAfterWrites,
      polishModel: cfg.polishModel, runTokenBudget: cfg.runTokenBudget, longReasoningReminderTokens: cfg.longReasoningReminderTokens,
      webAccess: cfg.webAccess
    },
    activeDocumentId: turn.polish?.documentId ?? state.activeDocumentId,
    selectedText: turn.polish ? undefined : selectedText || undefined,
    history: turn.historySource.filter(m => m.id !== 'welcome').map(m => ({
      id: m.id, role: m.role, content: m.content, images: m.images, agent: m.agent, reasoningItems: m.reasoningItems
    })),
    userMessageId: turn.userMsgId,
    assistantMessageId: turn.assistantMsgId,
    customInstructions: preset?.content,
    polishPrompt: state.polishPrompt,
    contextWindowTokens: state.discoveredContextWindows[cfg.model],
    clientId: CLIENT_ID,
    reviewEdits: state.reviewEdits,
    ...(turn.fromChoice ? { promptFromChoice: true } : {}),
    ...(turn.polish ? { polish: turn.polish } : {})
  }
}
