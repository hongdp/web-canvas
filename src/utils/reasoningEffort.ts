/**
 * Reasoning ("thinking") effort: what the user picks, and what each provider
 * wants to hear.
 *
 * Why this exists: a reasoning model can spend minutes thinking before its
 * first visible token — measured at 127s, 187s and 199s on grok-4.6 with a
 * 42k-char prompt, all of it reasoning (8,648 chars of it in one turn). The
 * effort level is the only lever that shortens that, and every provider spells
 * it differently.
 *
 * There is no capability API to ask. xAI's /language-models returns pricing
 * and modalities and nothing about reasoning; OpenAI's and Anthropic's model
 * lists are equally silent. So the supported levels live in the table below,
 * and anything the table gets wrong shows up as the provider's own error on
 * that request.
 */

/** Normalized levels. 'default' means "send nothing, let the provider decide". */
export const REASONING_EFFORTS = ['default', 'minimal', 'low', 'medium', 'high', 'xhigh'] as const
export type ReasoningEffort = (typeof REASONING_EFFORTS)[number]

interface ModelReasoningSupport {
  /** Matches the model id (case-insensitive substring or regex). */
  match: RegExp
  /** Levels this model family accepts, in ascending order of effort. */
  levels: ReasoningEffort[]
}

/**
 * Per-provider capability table, first match wins.
 *
 * Sources: xAI's reasoning docs (grok-4.6 takes low/medium/high/xhigh and
 * cannot disable reasoning; grok-4.5 has no xhigh; grok-3-mini is low/high),
 * and OpenAI's reasoning_effort on the o-series and gpt-5 families.
 * Anthropic and Gemini express effort as a token BUDGET rather than a word,
 * so their levels map to numbers in the server's request builders
 * (scripts/wc_text/reasoning_effort.py, which resolves the level and shapes
 * each provider's fields; the tab only offers the levels).
 *
 * Probed against api.x.ai on 2026-10-05, one tiny request per level:
 * grok-4.7 and grok-4.3 accept every level, so they get grok-4.6's set.
 * grok-4.20-0309-reasoning rejects the parameter outright ("does not support
 * parameter reasoningEffort") — listing levels for it only bought a failed
 * request and a retry on every turn, so it offers 'default' alone.
 * grok-4.5 also accepted xhigh, but spent exactly the reasoning tokens of
 * high, so xhigh looks silently clamped there and stays unlisted.
 */
const SUPPORT_TABLE: Record<string, ModelReasoningSupport[]> = {
  grok: [
    // First, so no broader grok-4 pattern added later can claim it.
    { match: /grok-4\.20/i, levels: ['default'] },
    { match: /grok-4\.(?:3|6|7)(?!\d)/i, levels: ['default', 'low', 'medium', 'high', 'xhigh'] },
    { match: /grok-4\.5/i, levels: ['default', 'low', 'medium', 'high'] },
    { match: /grok-3-mini/i, levels: ['default', 'low', 'high'] }
  ],
  // Probed against api.openai.com's Responses API on 2026-10-10, one tiny
  // request per model and level. gpt-4o / gpt-4.1 refuse the field.
  openai: [
    { match: /^gpt-5(?:-mini|-nano)?(?:-\d{4}-\d{2}-\d{2})?$/i, levels: ['default', 'minimal', 'low', 'medium', 'high'] },
    { match: /^gpt-5\.1(?!\d)/i, levels: ['default', 'low', 'medium', 'high'] },
    { match: /^gpt-(?:5\.(?:[2-9]|\d\d)|[6-9])/i, levels: ['default', 'low', 'medium', 'high', 'xhigh'] },
    { match: /^o[1-9]/i, levels: ['default', 'low', 'medium', 'high'] }
  ],
  // Probed against api.anthropic.com on 2026-10-10, one tiny request per
  // model and shape (the server's anthropic_thinking says what each family is sent):
  // Opus 4.7 and later take adaptive thinking with an effort up to xhigh;
  // 4.6 takes it without xhigh; 4.5 and earlier take a token budget only.
  anthropic: [
    { match: /claude-(?:opus|sonnet|haiku|fable)-[5-9]|claude-opus-4-[7-9]/i, levels: ['default', 'low', 'medium', 'high', 'xhigh'] },
    { match: /claude-(?:opus|sonnet)-4-6/i, levels: ['default', 'low', 'medium', 'high'] },
    { match: /claude-(?:3-7|opus-4|sonnet-4|haiku-4)/i, levels: ['default', 'low', 'medium', 'high'] }
  ],
  // Probed on 2026-10-10: Gemini 3.x takes thinkingLevel low/medium/high
  // (minimal only on some, so it is not offered); 2.5 takes a budget.
  gemini: [
    { match: /gemini-(?:[3-9]|\d\d)|gemini-(?:flash|flash-lite|pro)-latest/i, levels: ['default', 'low', 'medium', 'high'] },
    { match: /gemini-2\.5/i, levels: ['default', 'minimal', 'low', 'medium', 'high'] }
  ],
  // Local llama.cpp / Ollama models whose chat template accepts per-request
  // `reasoning_effort`. Probed 2026-12-20 on muse-glimmer-1.5-30b: accepts
  // low/medium/high/xhigh (template rejects minimal/none) and defaults to
  // xhigh; low keeps edits responsive.
  ollama: [
    { match: /muse-glimmer/i, levels: ['default', 'low', 'medium', 'high', 'xhigh'] }
  ],
  // Remote llama.cpp on a rented GPU shares the same per-model table.
  runpod: [
    { match: /muse-glimmer/i, levels: ['default', 'low', 'medium', 'high', 'xhigh'] }
  ],
  // Kimi (platform.kimi.ai, 2026-10-11): kimi-k3 always reasons and takes
  // reasoning_effort low / high / max (its own default is max — minutes of
  // thinking on a chapter edit); xhigh is sent as max (the server's moonshot_thinking).
  // kimi-k2.6 and k2.7-code take no effort: thinking is on or off.
  moonshot: [
    { match: /kimi-k3/i, levels: ['default', 'low', 'high', 'xhigh'] }
  ],
  // Fireworks (2026-12-01): `reasoning_effort` low / medium / high / xhigh,
  // one tiny request per level on eight catalog models (GLM, Kimi, DeepSeek,
  // Qwen, MiniMax, Nemotron, Hunyuan, Inkling) — accepted by every one, the
  // reasoning length moving with it on most. An own deployment runs the same
  // serving stack. 'none' is not offered: thinking-only models refuse it.
  fireworks: [
    { match: /./, levels: ['default', 'low', 'medium', 'high', 'xhigh'] }
  ]
}

/**
 * Levels the UI should offer for this provider/model. Always at least
 * ['default'] — an unknown model is not assumed to support anything.
 */
export function supportedReasoningEfforts(provider: string, model: string): ReasoningEffort[] {
  const entries = SUPPORT_TABLE[provider] ?? []
  const hit = entries.find(e => e.match.test(model || ''))
  return hit ? hit.levels : ['default']
}

/** Would this provider/model do anything with an effort setting at all? */
export function supportsReasoningEffort(provider: string, model: string): boolean {
  return supportedReasoningEfforts(provider, model).length > 1
}

/**
 * This app's default when the user has never chosen: LOW, not the provider's.
 *
 * grok-4.6 defaults to 'high' and spent 127-199s thinking before its first
 * visible token on a normal chapter edit. For document editing that trade is
 * wrong — the user is waiting, watching an empty page. Anyone who wants the
 * deeper pass can pick it, and 'default' (send nothing) remains available.
 */
export const DEFAULT_REASONING_EFFORT: ReasoningEffort = 'low'
