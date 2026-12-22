import type { ProviderConfig, LLMMessage, StreamCallbacks } from '../types/llm'
import { startRemoteGeneration, isRemoteGenerationAvailable } from './remoteGeneration'

/**
 * Streams one generation. Every call runs as a backend job
 * (scripts/server_generation.py, resumable_generation.md §5): the API server
 * holds the one implementation of each provider's wire format, and a job
 * outlives the tab. There is no in-browser transport any more — it was
 * reached only when a logged-in tab failed to start a job, and it was a
 * second copy of every provider to keep in step (removed 2026-10-10).
 *
 * `callbacks` goes to the transport as the caller built it, optional
 * callbacks included.
 */
export async function streamLLM(
  messages: LLMMessage[],
  config: ProviderConfig & {
    provider: string
    signal?: AbortSignal
    conversationId?: string
  },
  callbacks: StreamCallbacks
): Promise<void> {
  const { provider, apiKey } = config

  try {
    if (!apiKey && provider !== 'ollama') {
      throw new Error(`API key is missing for ${provider}. Please configure it in Settings.`)
    }
    if (!isRemoteGenerationAvailable()) {
      throw new Error('Not signed in: generation runs on the server. Please sign in again.')
    }
    await startRemoteGeneration(messages, config, {}, callbacks, config.signal)
  } catch (error) {
    callbacks.onError(error instanceof Error ? error : new Error(String(error) || 'Unknown network error'))
  }
}
