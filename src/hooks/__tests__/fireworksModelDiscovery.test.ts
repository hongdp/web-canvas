import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createRoot } from 'react-dom/client'
import { act, createElement } from 'react'
import { useModelFetcher } from '../useModelFetcher'
import { useAppStore } from '../../store/useAppStore'

// A Fireworks deployment's id is never in the serverless catalog: it is listed
// only from a second API. When that listing failed, the catalog alone came back
// and the fetcher replaced the configured deployment with the recommended model.

const flush = async () => { await act(async () => { await Promise.resolve() }) }
const noop = () => {}
const DEPLOYMENT = 'accounts/example/deployments/abc123'

function renderFetcher() {
  const root = createRoot(document.createElement('div'))
  const Probe = () => {
    useModelFetcher(true, noop, noop)
    return null
  }
  act(() => { root.render(createElement(Probe)) })
  return () => act(() => { root.unmount() })
}

function serveListing(listing: Record<string, unknown>) {
  globalThis.fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : {}
    return String(url).includes('/api/models') && body.provider === 'fireworks'
      ? ({ ok: true, json: async () => listing } as Response)
      : ({ ok: false, json: async () => ({}) } as Response)
  }) as typeof fetch
}

const originalFetch = globalThis.fetch

beforeEach(() => {
  useAppStore.setState({
    availableModels: {},
    providerConfigs: {
      ...useAppStore.getState().providerConfigs,
      fireworks: { apiKey: 'fw-test', model: DEPLOYMENT, baseUrl: 'https://api.fireworks.ai/inference/v1', maxOutputTokens: 4096 }
    }
  })
})

afterEach(() => {
  globalThis.fetch = originalFetch
  vi.restoreAllMocks()
})

describe('useModelFetcher — Fireworks', () => {
  it('keeps a configured deployment when the listing says it is partial', async () => {
    serveListing({ models: ['accounts/fireworks/models/kimi-k3'], partial: true })
    const unmount = renderFetcher()
    await flush()
    expect(useAppStore.getState().availableModels.fireworks).toEqual(['accounts/fireworks/models/kimi-k3'])
    expect(useAppStore.getState().providerConfigs.fireworks.model).toBe(DEPLOYMENT)
    unmount()
  })

  it('replaces a configured model a complete listing lacks', async () => {
    serveListing({ models: ['accounts/fireworks/models/kimi-k3'] })
    const unmount = renderFetcher()
    await flush()
    expect(useAppStore.getState().providerConfigs.fireworks.model).toBe('accounts/fireworks/models/kimi-k3')
    unmount()
  })
})
