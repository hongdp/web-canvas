import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../../store/useAppStore'
import {
  PluginApiError,
  fetchPlugins,
  findManagedPluginModel,
  invokePluginControl,
  normalizeLocalUrl,
  startPluginModel,
  stopPluginModel,
  type ManagedPluginModel,
  type PluginsResponse,
} from '../plugins'
import {
  clearPluginError,
  getPluginsSnapshot,
  handleExplicitModelSwitch,
  handleExplicitProviderSwitch,
  refreshPlugins,
  resetPluginsStore,
  runPluginControl,
  startManagedModel,
  stopManagedModel,
} from '../../hooks/usePlugins'

const makeModel = (overrides: Partial<ManagedPluginModel> = {}): ManagedPluginModel => ({
  pluginId: 'local-mgr',
  id: 'example-a',
  label: 'Example A',
  provider: 'ollama',
  baseUrl: 'http://127.0.0.1:8000/v1',
  model: 'example-model-a',
  status: 'stopped',
  badges: ['64K ctx'],
  ...overrides,
})

const jsonResponse = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

describe('normalizeLocalUrl', () => {
  it('treats localhost and 127.0.0.1 as equal and trims trailing slashes', () => {
    expect(normalizeLocalUrl('http://localhost:8000/v1/')).toBe('http://127.0.0.1:8000/v1')
    expect(normalizeLocalUrl('http://127.0.0.1:8000/v1')).toBe('http://127.0.0.1:8000/v1')
    expect(normalizeLocalUrl('  HTTP://LOCALHOST:11434/v1///  ')).toBe('http://127.0.0.1:11434/v1')
  })

  it('returns empty string for blank input and falls back safely for non-URLs', () => {
    expect(normalizeLocalUrl('   ')).toBe('')
    expect(normalizeLocalUrl('not a url///')).toBe('not a url')
  })
})

describe('findManagedPluginModel', () => {
  const modelA = makeModel({ id: 'm-a', baseUrl: 'http://127.0.0.1:8000/v1', model: 'alpha-7b' })
  const modelB = makeModel({ id: 'm-b', baseUrl: 'http://127.0.0.1:8000/v1', model: 'beta-14b' })
  const modelC = makeModel({ id: 'm-c', baseUrl: 'http://127.0.0.1:8001/v1', model: 'gamma-32b' })
  const openaiModel = makeModel({ id: 'm-oa', provider: 'openai', baseUrl: 'http://127.0.0.1:8000/v1', model: 'alpha-7b' })

  it('matches by provider + normalized URL + exact model', () => {
    expect(findManagedPluginModel([modelA, modelB, openaiModel], 'ollama', 'http://localhost:8000/v1/', 'alpha-7b')).toBe(modelA)
    expect(findManagedPluginModel([modelA, modelB, openaiModel], 'openai', 'http://localhost:8000/v1', 'alpha-7b')).toBe(openaiModel)
  })

  it('never falsely matches an unmanaged model at the same URL when model is non-blank', () => {
    expect(findManagedPluginModel([modelC], 'ollama', 'http://127.0.0.1:8001/v1', 'unmanaged-model')).toBeUndefined()
  })

  it('falls back to sole URL match only when model is blank', () => {
    expect(findManagedPluginModel([modelA, modelB, modelC], 'ollama', 'http://localhost:8001/v1', '')).toBe(modelC)
    // Two models share port 8000 -> ambiguous -> undefined.
    expect(findManagedPluginModel([modelA, modelB, modelC], 'ollama', 'http://localhost:8000/v1', '')).toBeUndefined()
  })

  it('falls back to sole exact model match when baseUrl is blank', () => {
    expect(findManagedPluginModel([modelA, modelC], 'ollama', '', 'gamma-32b')).toBe(modelC)
  })
})

describe('plugin HTTP client', () => {
  beforeEach(() => {
    useAppStore.setState({ csrfToken: 'test-csrf' })
  })

  it('fetchPlugins normalizes disabled, non-ok, and malformed responses', async () => {
    const enabledPayload: PluginsResponse = {
      enabled: true,
      plugins: [{ id: 'p1', name: 'Local', reachable: true, models: [makeModel()], controls: [] }],
    }
    expect(await fetchPlugins((async () => jsonResponse(enabledPayload)) as typeof fetch)).toEqual(enabledPayload)
    expect(await fetchPlugins((async () => jsonResponse({ enabled: false, plugins: [] })) as typeof fetch)).toEqual({
      enabled: false,
      plugins: [],
    })
    expect(await fetchPlugins((async () => jsonResponse({ detail: 'unauth' }, 401)) as typeof fetch)).toEqual({
      enabled: false,
      plugins: [],
    })
    expect(await fetchPlugins((async () => jsonResponse({ success: true })) as typeof fetch)).toEqual({
      enabled: false,
      plugins: [],
    })
  })

  it('start/stop/control send POST with CSRF token and throw PluginApiError on refusal', async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = []
    const fetchFn = (async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (url.endsWith('/start')) return jsonResponse({ model: makeModel({ status: 'running' }) })
      if (url.endsWith('/stop')) return jsonResponse({ detail: 'Model is busy' }, 409)
      if (url.includes('/controls/')) {
        const body = JSON.parse(String(init?.body || '{}')) as { value?: boolean | string }
        return jsonResponse({
          control: {
            pluginId: 'local-mgr',
            id: 'adapter',
            label: 'Adapter',
            kind: 'toggle',
            value: body.value ?? true,
            placement: ['header'],
          },
        })
      }
      return new Response('bad gateway', { status: 502 })
    }) as typeof fetch

    const started = await startPluginModel('local-mgr', 'example-a', fetchFn)
    expect(started.status).toBe('running')
    expect(calls[0].url).toBe('/api/plugins/local-mgr/models/example-a/start')
    expect((calls[0].init?.headers as Record<string, string>)['X-CSRF-Token']).toBe('test-csrf')

    const stopErr = await stopPluginModel('local-mgr', 'example-a', fetchFn).catch(e => e)
    expect(stopErr).toBeInstanceOf(PluginApiError)
    expect(stopErr.status).toBe(409)
    expect(stopErr.detail).toBe('Model is busy')

    const ctrlToggle = await invokePluginControl('local-mgr', 'adapter', true, fetchFn)
    expect(ctrlToggle.value).toBe(true)
    expect(JSON.parse(String(calls[2].init?.body))).toEqual({ value: true })

    await invokePluginControl('local-mgr', 'unload', undefined, fetchFn)
    expect(JSON.parse(String(calls[3].init?.body))).toEqual({})
  })
})

describe('usePlugins external store and explicit switch hooks', () => {
  let savedProvider: ReturnType<typeof useAppStore.getState>['activeProvider']
  let savedConfigs: ReturnType<typeof useAppStore.getState>['providerConfigs']

  beforeEach(() => {
    resetPluginsStore()
    savedProvider = useAppStore.getState().activeProvider
    savedConfigs = useAppStore.getState().providerConfigs
    useAppStore.setState({ user: { username: 'alice' }, csrfToken: 'tok' })
  })

  afterEach(() => {
    resetPluginsStore()
    vi.restoreAllMocks()
    useAppStore.setState({ user: null, activeProvider: savedProvider, providerConfigs: savedConfigs })
  })

  it('stops running model for previous provider and auto-starts stopped model for next provider', async () => {
    const ollamaModel = makeModel({
      id: 'local-a',
      provider: 'ollama',
      baseUrl: 'http://127.0.0.1:8000/v1',
      model: 'local-a',
      status: 'running',
    })
    const openaiModel = makeModel({
      id: 'local-b',
      provider: 'openai',
      baseUrl: 'http://127.0.0.1:8001/v1',
      model: 'local-b',
      status: 'stopped',
    })

    const state: PluginsResponse = {
      enabled: true,
      plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [ollamaModel, openaiModel], controls: [] }],
    }

    const actions: string[] = []
    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        actions.push(url)
        if (url.endsWith('/local-a/stop')) {
          ollamaModel.status = 'stopped'
          return jsonResponse({ model: { ...ollamaModel } })
        }
        if (url.endsWith('/local-b/start')) {
          openaiModel.status = 'running'
          return jsonResponse({ model: { ...openaiModel } })
        }
      }
      return jsonResponse({
        enabled: true,
        plugins: [{
          id: 'local-mgr',
          name: 'Local',
          reachable: true,
          models: [{ ...ollamaModel }, { ...openaiModel }],
          controls: [],
        }],
      })
    }) as typeof fetch

    useAppStore.setState({
      providerConfigs: {
        ...savedConfigs,
        ollama: { ...savedConfigs.ollama, baseUrl: 'http://localhost:8000/v1', model: 'local-a' },
        openai: { ...savedConfigs.openai, baseUrl: 'http://localhost:8001/v1', model: 'local-b' },
      },
    })

    await refreshPlugins(fetchFn)
    expect(getPluginsSnapshot().enabled).toBe(true)

    // Same provider -> no-op.
    await handleExplicitProviderSwitch('ollama', 'ollama', fetchFn)
    expect(actions).toEqual([])

    // Explicit switch from ollama -> openai stops local-a then starts local-b.
    await handleExplicitProviderSwitch('ollama', 'openai', fetchFn)
    expect(actions).toEqual([
      '/api/plugins/local-mgr/models/local-a/stop',
      '/api/plugins/local-mgr/models/local-b/start',
    ])
    expect(state.plugins[0].models[0].status).toBe('stopped')
    expect(state.plugins[0].models[1].status).toBe('running')
  })

  it('handleExplicitModelSwitch stops old model and starts new managed model (or only stops for unmanaged)', async () => {
    const modelA = makeModel({ id: 'm-a', baseUrl: 'http://127.0.0.1:11434/v1', model: 'alpha', status: 'running' })
    const modelB = makeModel({ id: 'm-b', baseUrl: 'http://127.0.0.1:11434/v1', model: 'beta', status: 'stopped' })

    const actions: string[] = []
    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        actions.push(url)
        if (url.endsWith('/m-a/stop')) {
          modelA.status = 'stopped'
          return jsonResponse({ model: { ...modelA } })
        }
        if (url.endsWith('/m-b/start')) {
          modelB.status = 'running'
          return jsonResponse({ model: { ...modelB } })
        }
        if (url.endsWith('/m-b/stop')) {
          modelB.status = 'stopped'
          return jsonResponse({ model: { ...modelB } })
        }
      }
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...modelA }, { ...modelB }], controls: [] }],
      })
    }) as typeof fetch

    await refreshPlugins(fetchFn)

    // Switch to already running model -> no-op.
    await handleExplicitModelSwitch('ollama', 'http://localhost:11434/v1', 'alpha', fetchFn)
    expect(actions).toEqual([])

    // Switch to stopped managed model beta -> stop alpha, start beta.
    await handleExplicitModelSwitch('ollama', 'http://localhost:11434/v1', 'beta', fetchFn)
    expect(actions).toEqual([
      '/api/plugins/local-mgr/models/m-a/stop',
      '/api/plugins/local-mgr/models/m-b/start',
    ])

    // Switch to unmanaged model at same URL -> stop beta, do NOT start anything.
    actions.length = 0
    await handleExplicitModelSwitch('ollama', 'http://localhost:11434/v1', 'unmanaged-model', fetchFn)
    expect(actions).toEqual(['/api/plugins/local-mgr/models/m-b/stop'])
  })

  it('surfaces mutation errors and clears them via clearPluginError', async () => {
    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/stop')) {
        return jsonResponse({ detail: 'Active run in progress' }, 409)
      }
      if (init?.method === 'POST' && url.includes('/controls/')) {
        return jsonResponse({ detail: 'Control rejected' }, 400)
      }
      if (init?.method === 'POST' && url.endsWith('/start')) {
        return jsonResponse({ detail: 'Start timed out' }, 504)
      }
      return jsonResponse({ enabled: true, plugins: [] })
    }) as typeof fetch

    expect(await stopManagedModel('p1', 'm1', fetchFn)).toBeNull()
    expect(getPluginsSnapshot().error).toBe('Active run in progress')
    clearPluginError()
    expect(getPluginsSnapshot().error).toBeNull()

    expect(await runPluginControl('p1', 'c1', true, fetchFn)).toBeNull()
    expect(getPluginsSnapshot().error).toBe('Control rejected')

    expect(await startManagedModel('p1', 'm1', fetchFn)).toBeNull()
    expect(getPluginsSnapshot().error).toBe('Start timed out')
  })

  it('aborts follow-up auto-start when stopping the previous model fails (e.g. HTTP 409 busy)', async () => {
    const modelA = makeModel({ id: 'm-a', baseUrl: 'http://127.0.0.1:11434/v1', model: 'alpha', status: 'running' })
    const modelB = makeModel({ id: 'm-b', baseUrl: 'http://127.0.0.1:11434/v1', model: 'beta', status: 'stopped' })

    const actions: string[] = []
    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        actions.push(url)
        if (url.endsWith('/m-a/stop')) {
          return jsonResponse({ detail: 'Busy with active run' }, 409)
        }
        return jsonResponse({ model: { ...modelB, status: 'running' } })
      }
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...modelA }, { ...modelB }], controls: [] }],
      })
    }) as typeof fetch

    await refreshPlugins(fetchFn)
    await handleExplicitModelSwitch('ollama', 'http://127.0.0.1:11434/v1', 'beta', fetchFn)
    expect(actions).toEqual(['/api/plugins/local-mgr/models/m-a/stop'])
  })

  it('handleExplicitProviderSwitch hydrates plugins on demand when no header bar is mounted', async () => {
    const modelA = makeModel({ id: 'm-a', baseUrl: 'http://127.0.0.1:11434/v1', model: 'alpha', status: 'running' })
    const actions: string[] = []
    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        actions.push(url)
        return jsonResponse({ model: { ...modelA, status: 'stopped' } })
      }
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...modelA }], controls: [] }],
      })
    }) as typeof fetch

    await handleExplicitProviderSwitch('ollama', 'openai', fetchFn)
    expect(actions).toEqual(['/api/plugins/local-mgr/models/m-a/stop'])
  })

  it('handleExplicitModelSwitch hydrates on demand and refreshes stale transitioning state', async () => {
    const modelA = makeModel({ id: 'm-a', baseUrl: 'http://127.0.0.1:11434/v1', model: 'alpha', status: 'starting' })
    const modelB = makeModel({ id: 'm-b', baseUrl: 'http://127.0.0.1:11434/v1', model: 'beta', status: 'stopped' })
    const actions: string[] = []
    let getCount = 0

    const fetchFn = (async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        actions.push(url)
        if (url.endsWith('/m-a/stop')) {
          modelA.status = 'stopped'
          return jsonResponse({ model: { ...modelA } })
        }
        if (url.endsWith('/m-b/start')) {
          modelB.status = 'running'
          return jsonResponse({ model: { ...modelB } })
        }
      }
      getCount += 1
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...modelA }, { ...modelB }], controls: [] }],
      })
    }) as typeof fetch

    // First switch hydrates from cold state while m-a is still transitioning ("starting") -> starts m-b only.
    await handleExplicitModelSwitch('ollama', 'http://127.0.0.1:11434/v1', 'beta', fetchFn)
    expect(getCount).toBeGreaterThanOrEqual(1)
    expect(actions).toEqual(['/api/plugins/local-mgr/models/m-b/start'])

    // Server-side m-a finishes starting while no component is mounted to poll; next switch refreshes and stops m-a.
    actions.length = 0
    modelA.status = 'running'
    modelB.status = 'stopped'
    await handleExplicitModelSwitch('ollama', 'http://127.0.0.1:11434/v1', 'beta', fetchFn)
    expect(actions).toEqual([
      '/api/plugins/local-mgr/models/m-a/stop',
      '/api/plugins/local-mgr/models/m-b/start',
    ])
  })

  it('skips plugin fetches while signed out and does not refetch once plugins are disabled', async () => {
    let fetchCalls = 0
    const fetchFn = (async () => {
      fetchCalls += 1
      return jsonResponse({ enabled: false, plugins: [] })
    }) as typeof fetch

    useAppStore.setState({ user: null })
    await handleExplicitProviderSwitch('ollama', 'openai', fetchFn)
    await handleExplicitModelSwitch('ollama', 'http://127.0.0.1:11434/v1', 'alpha', fetchFn)
    expect(fetchCalls).toBe(0)

    // Once signed in and the server reports enabled: false, subsequent switches make zero fetches.
    useAppStore.setState({ user: { username: 'alice' } })
    await handleExplicitProviderSwitch('ollama', 'openai', fetchFn)
    expect(fetchCalls).toBe(1)
    await handleExplicitModelSwitch('ollama', 'http://127.0.0.1:11434/v1', 'alpha', fetchFn)
    await handleExplicitProviderSwitch('openai', 'ollama', fetchFn)
    expect(fetchCalls).toBe(1)
  })
})
