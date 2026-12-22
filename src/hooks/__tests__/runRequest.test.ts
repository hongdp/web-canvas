/**
 * The body a turn is posted with (chat/runRequest). The provider settings are
 * copied field by field, so a setting left out is silently not applied by the
 * server: the key sets are pinned here, in order, as the JSON carries them.
 */
import { describe, it, expect } from 'vitest'
import { buildRunRequest, type RunTurn } from '../chat/runRequest'
import { CLIENT_ID } from '../../store/documentSync'
import type { ProviderConfig } from '../../types/llm'
import type { ChatMessage } from '../../types/chat'

type State = Parameters<typeof buildRunRequest>[0]

const grok: ProviderConfig = {
  apiKey: 'k', model: 'grok-4.6', baseUrl: 'https://site.example.com/v1', maxOutputTokens: 8000,
  reasoningEffort: 'low', documentProtocol: 'auto', agentTools: true, agentMaxSteps: 12, continueAfterWrites: true,
  polishModel: 'polish-model', runTokenBudget: 500000, longReasoningReminderTokens: 4000, webAccess: true
}

const state = (over: Partial<State> = {}): State => ({
  providerConfigs: { grok } as State['providerConfigs'],
  activeProvider: 'grok',
  customSystemPrompts: [
    { id: 'preset-1', name: 'first', content: 'write plainly' },
    { id: 'preset-2', name: 'second', content: 'write tersely' }
  ] as State['customSystemPrompts'],
  activeSystemPromptId: 'preset-2',
  activeDocumentId: 'doc-1',
  polishPrompt: { system: 'polish system', template: 'polish {part}' },
  discoveredContextWindows: { 'grok-4.6': 256000 },
  reviewEdits: true,
  ...over
})

const turn = (over: Partial<RunTurn> = {}): RunTurn => ({
  promptText: 'continue', historySource: [], userMsgId: 'u-2', assistantMsgId: 'a-2', ...over
})

/** The request as it goes over the wire. */
const wire = (request: unknown) => JSON.parse(JSON.stringify(request)) as Record<string, unknown>

describe('buildRunRequest', () => {
  it('copies exactly these provider settings into config, in this order', () => {
    const request = buildRunRequest(state(), turn(), '')
    expect(Object.keys(request.config)).toEqual([
      'apiKey', 'model', 'baseUrl', 'maxOutputTokens', 'geminiSafetySettings', 'reasoningEffort', 'documentProtocol',
      'agentTools', 'agentMaxSteps', 'continueAfterWrites', 'polishModel', 'runTokenBudget', 'longReasoningReminderTokens',
      'webAccess'
    ])
    expect(wire(request).config).toEqual({
      apiKey: 'k', model: 'grok-4.6', baseUrl: 'https://site.example.com/v1', maxOutputTokens: 8000,
      reasoningEffort: 'low', documentProtocol: 'auto', agentTools: true, agentMaxSteps: 12, continueAfterWrites: true,
      polishModel: 'polish-model', runTokenBudget: 500000, longReasoningReminderTokens: 4000, webAccess: true
    })
  })

  it('sends a plain turn with no selection, choice or polish keys', () => {
    const body = wire(buildRunRequest(state(), turn(), ''))
    expect(Object.keys(body)).toEqual([
      'prompt', 'provider', 'config', 'activeDocumentId', 'history', 'userMessageId', 'assistantMessageId',
      'customInstructions', 'polishPrompt', 'contextWindowTokens', 'clientId', 'reviewEdits'
    ])
    expect(body).toMatchObject({
      prompt: 'continue', provider: 'grok', activeDocumentId: 'doc-1', history: [], userMessageId: 'u-2', assistantMessageId: 'a-2',
      customInstructions: 'write tersely', polishPrompt: { system: 'polish system', template: 'polish {part}' },
      contextWindowTokens: 256000, clientId: CLIENT_ID, reviewEdits: true
    })
  })

  it('adds the images, the selection and the choice mark only when the turn has them', () => {
    const body = wire(buildRunRequest(state({ reviewEdits: false }), turn({ images: ['data:image/png;base64,AAAA'], fromChoice: true }), 'the selected words'))
    expect(Object.keys(body)).toEqual([
      'prompt', 'images', 'provider', 'config', 'activeDocumentId', 'selectedText', 'history', 'userMessageId', 'assistantMessageId',
      'customInstructions', 'polishPrompt', 'contextWindowTokens', 'clientId', 'reviewEdits', 'promptFromChoice'
    ])
    expect(body).toMatchObject({ images: ['data:image/png;base64,AAAA'], selectedText: 'the selected words', promptFromChoice: true, reviewEdits: false })
  })

  it('sends a polish run on its own chapter, without the selection', () => {
    const polish = { documentId: 'doc-2', language: 'en' as const }
    const body = wire(buildRunRequest(state(), turn({ polish }), 'the selected words'))
    expect(body.activeDocumentId).toBe('doc-2')
    expect(body.polish).toEqual(polish)
    expect('selectedText' in body).toBe(false)
    expect(Object.keys(body).at(-1)).toBe('polish')
  })

  it('leaves out the welcome message and everything of a message but what the server reads', () => {
    const record = { status: 'done' as const, steps: 1, trace: [], touched: [], timeline: [] }
    const messages: ChatMessage[] = [
      { id: 'welcome', role: 'assistant', content: 'hi', timestamp: 't' },
      { id: 'u-1', role: 'user', content: 'first request', timestamp: 't', images: ['data:image/png;base64,AAAA'], provider: 'grok', model: 'grok-4.6' },
      { id: 'a-1', role: 'assistant', content: 'first reply', timestamp: 't', agent: record, reasoningItems: [{ type: 'reasoning', encrypted_content: 'x' }] }
    ]
    const request = buildRunRequest(state(), turn({ historySource: messages }), '')
    expect(request.history.map(m => Object.keys(m))).toEqual([
      ['id', 'role', 'content', 'images', 'agent', 'reasoningItems'],
      ['id', 'role', 'content', 'images', 'agent', 'reasoningItems']
    ])
    expect(wire(request).history).toEqual([
      { id: 'u-1', role: 'user', content: 'first request', images: ['data:image/png;base64,AAAA'] },
      { id: 'a-1', role: 'assistant', content: 'first reply', agent: record, reasoningItems: [{ type: 'reasoning', encrypted_content: 'x' }] }
    ])
  })

  it('sends no instructions when the active preset is gone, and no window for a model never measured', () => {
    const body = wire(buildRunRequest(state({ activeSystemPromptId: 'deleted', discoveredContextWindows: {} }), turn(), ''))
    expect('customInstructions' in body).toBe(false)
    expect('contextWindowTokens' in body).toBe(false)
  })
})
