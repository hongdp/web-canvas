import { describe, it, expect } from 'vitest'
import {
  supportedReasoningEfforts,
  supportsReasoningEffort,
  DEFAULT_REASONING_EFFORT
} from '../reasoningEffort'

// What the server sends for a level (its resolution and each provider's fields)
// is pinned by the golden parity cases in scripts/parity/fixtures/reasoning_effort_server.json.

describe('fireworks', () => {
  it('offers every model low to xhigh', () => {
    // Probed 2026-12-01: eight catalog models took every level.
    expect(supportedReasoningEfforts('fireworks', 'accounts/fireworks/models/glm-5p3-flash')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportsReasoningEffort('fireworks', 'accounts/example/deployments/abc123')).toBe(true)
  })
})

describe('moonshot (Kimi)', () => {
  it('offers kimi-k3 its three efforts and the others none', () => {
    expect(supportedReasoningEfforts('moonshot', 'kimi-k3')).toEqual(['default', 'low', 'high', 'xhigh'])
    expect(supportedReasoningEfforts('moonshot', 'kimi-k2.6')).toEqual(['default'])
    expect(supportedReasoningEfforts('moonshot', 'kimi-k2.7-code')).toEqual(['default'])
  })
})

describe('supportedReasoningEfforts', () => {
  it('follows the provider docs per model family', () => {
    // xAI: grok-4.6 adds xhigh, grok-4.5 does not, grok-3-mini has no medium.
    expect(supportedReasoningEfforts('grok', 'grok-4.6')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportedReasoningEfforts('grok', 'grok-4.5')).toEqual(['default', 'low', 'medium', 'high'])
    expect(supportedReasoningEfforts('grok', 'grok-3-mini')).toEqual(['default', 'low', 'high'])
  })

  it('follows what api.x.ai actually accepted when probed (2026-10-05)', () => {
    // grok-4.7 and grok-4.3 took every level; they were missing from the
    // table, so the UI offered only the provider default for them.
    expect(supportedReasoningEfforts('grok', 'grok-4.7')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportedReasoningEfforts('grok', 'grok-4.3')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportedReasoningEfforts('grok', 'grok-4.3-latest')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    // grok-4.20 rejects the parameter, so offering levels only cost a 400
    // and a retry per turn. Every 4.20 id shares that, whatever its suffix.
    expect(supportedReasoningEfforts('grok', 'grok-4.20-0309-reasoning')).toEqual(['default'])
    expect(supportedReasoningEfforts('grok', 'grok-4.20')).toEqual(['default'])
    // A two-digit minor must not be mistaken for its first digit.
    expect(supportedReasoningEfforts('grok', 'grok-4.35')).toEqual(['default'])
  })

  it('offers nothing but the provider default for a model with no such control', () => {
    // An unknown model is not assumed to accept the parameter — sending it
    // would 400 a turn for a setting the user cannot benefit from.
    expect(supportedReasoningEfforts('grok', 'grok-2-1212')).toEqual(['default'])
    expect(supportedReasoningEfforts('openai', 'gpt-4o')).toEqual(['default'])
    expect(supportedReasoningEfforts('ollama', 'llama3')).toEqual(['default'])
    expect(supportedReasoningEfforts('made-up', 'whatever')).toEqual(['default'])
  })

  it('offers low to xhigh for muse-glimmer on local ollama and runpod endpoints', () => {
    // Probed 2026-12-20 on llama.cpp: accepts low/medium/high/xhigh and defaults to xhigh.
    expect(supportedReasoningEfforts('ollama', 'muse-glimmer-1.5-30b')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportedReasoningEfforts('runpod', 'muse-glimmer-1.5-30b')).toEqual(['default', 'low', 'medium', 'high', 'xhigh'])
    expect(supportsReasoningEffort('ollama', 'muse-glimmer-1.5-30b')).toBe(true)
    expect(supportsReasoningEffort('ollama', 'llama3')).toBe(false)
  })

  it('knows which models can be adjusted at all', () => {
    expect(supportsReasoningEffort('grok', 'grok-4.6')).toBe(true)
    expect(supportsReasoningEffort('openai', 'o3-mini')).toBe(true)
    expect(supportsReasoningEffort('openai', 'gpt-4o')).toBe(false)
  })
})

describe('DEFAULT_REASONING_EFFORT', () => {
  it('is this app\'s, not the provider\'s', () => {
    // grok-4.6 defaults to 'high' and spent minutes thinking before its first
    // visible token; for document editing that trade is wrong.
    expect(DEFAULT_REASONING_EFFORT).toBe('low')
  })
})
