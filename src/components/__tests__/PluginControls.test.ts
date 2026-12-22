import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createElement, act, type ReactElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { useAppStore } from '../../store/useAppStore'
import { PluginHeaderBar, PluginSettingsPanel } from '../PluginControls'
import { AppHeader } from '../AppHeader'
import { SettingsModal } from '../SettingsModal'
import { resetPluginsStore } from '../../hooks/usePlugins'
import type { ManagedPluginModel, PluginControl, PluginsResponse } from '../../services/plugins'

let root: Root | null = null
let container: HTMLDivElement | null = null

const flush = async () => {
  for (let i = 0; i < 6; i++) {
    await act(async () => { await Promise.resolve() })
  }
}

async function mount(element: ReactElement) {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => { root!.render(element) })
  await flush()
}

const jsonResponse = (data: unknown, status = 200) =>
  ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    json: async () => data,
  }) as Response

const makeModel = (overrides: Partial<ManagedPluginModel> = {}): ManagedPluginModel => ({
  pluginId: 'local-mgr',
  id: 'example-local',
  label: 'Example Local',
  provider: 'ollama',
  baseUrl: 'http://127.0.0.1:8000/v1',
  model: 'example-model',
  status: 'running',
  badges: ['64K ctx'],
  ...overrides,
})

const makeControl = (overrides: Partial<PluginControl> = {}): PluginControl => ({
  pluginId: 'local-mgr',
  id: 'adapter-toggle',
  label: 'Adapter',
  kind: 'toggle',
  value: false,
  placement: ['header', 'settings'],
  provider: 'ollama',
  modelId: 'example-local',
  description: 'Toggle adapter without restart',
  ...overrides,
})

let savedProvider: ReturnType<typeof useAppStore.getState>['activeProvider']
let savedConfigs: ReturnType<typeof useAppStore.getState>['providerConfigs']

beforeEach(() => {
  resetPluginsStore()
  savedProvider = useAppStore.getState().activeProvider
  savedConfigs = useAppStore.getState().providerConfigs
  useAppStore.setState({
    user: { username: 'alice' },
    csrfToken: 'csrf-tok',
    language: 'en',
    activeProvider: 'ollama',
    providerConfigs: {
      ...savedConfigs,
      ollama: { ...savedConfigs.ollama, baseUrl: 'http://localhost:8000/v1', model: 'example-model' },
    },
  })
})

afterEach(() => {
  act(() => { root?.unmount() })
  container?.remove()
  root = null
  container = null
  resetPluginsStore()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  useAppStore.setState({
    user: null,
    activeProvider: savedProvider,
    providerConfigs: savedConfigs,
  })
})

describe('zero UI when disabled or irrelevant', () => {
  it('renders nothing for both PluginHeaderBar and PluginSettingsPanel when plugins are disabled', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ enabled: false, plugins: [] })))

    await mount(createElement('div', null,
      createElement(PluginHeaderBar),
      createElement(PluginSettingsPanel, { provider: 'ollama' }),
    ))

    expect(container!.querySelector('.plugin-header-bar')).toBeNull()
    expect(container!.querySelector('.plugin-settings-panel')).toBeNull()
  })

  it('renders nothing in Settings for a provider with no matching models, controls, or offline plugins', async () => {
    const payload: PluginsResponse = {
      enabled: true,
      plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [makeModel()], controls: [makeControl()] }],
    }
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(payload)))

    await mount(createElement(PluginSettingsPanel, { provider: 'gemini' }))
    expect(container!.querySelector('.plugin-settings-panel')).toBeNull()
  })
})

describe('PluginHeaderBar', () => {
  it('renders model pill and header controls (toggle, action, select) and invokes endpoints', async () => {
    const model = makeModel({ status: 'running' })
    const toggleCtrl = makeControl({ id: 'adapter', label: 'Adapter', kind: 'toggle', value: false, placement: ['header'] })
    const actionCtrl = makeControl({ id: 'flush', label: 'Flush', kind: 'action', placement: ['header'], modelId: undefined })
    const selectCtrl = makeControl({
      id: 'preset',
      label: 'Preset',
      kind: 'select',
      value: 'fast',
      options: [{ value: 'fast', label: 'Fast' }, { value: 'quality', label: 'Quality' }],
      placement: ['header'],
    })
    const settingsOnly = makeControl({ id: 'hidden-header', label: 'Settings Only', placement: ['settings'] })

    const calls: Array<{ url: string; method?: string; body?: unknown }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, method: init?.method, body })
      if (url.endsWith('/stop')) {
        model.status = 'stopped'
        return jsonResponse({ model: { ...model } })
      }
      if (url.endsWith('/start')) {
        model.status = 'running'
        return jsonResponse({ model: { ...model } })
      }
      if (url.endsWith('/controls/adapter')) {
        toggleCtrl.value = Boolean((body as { value?: boolean })?.value)
        return jsonResponse({ control: { ...toggleCtrl } })
      }
      if (url.endsWith('/controls/flush')) {
        return jsonResponse({ control: { ...actionCtrl } })
      }
      if (url.endsWith('/controls/preset')) {
        selectCtrl.value = String((body as { value?: string })?.value)
        return jsonResponse({ control: { ...selectCtrl } })
      }
      return jsonResponse({
        enabled: true,
        plugins: [{
          id: 'local-mgr',
          name: 'Local',
          reachable: true,
          models: [{ ...model }],
          controls: [{ ...toggleCtrl }, { ...actionCtrl }, { ...selectCtrl }, { ...settingsOnly }],
        }],
      })
    }))

    await mount(createElement(PluginHeaderBar))

    const modelBtn = container!.querySelector<HTMLButtonElement>('.plugin-model-pill')!
    expect(modelBtn).not.toBeNull()
    expect(modelBtn.textContent).toBe('Example Local')
    expect(modelBtn.getAttribute('aria-pressed')).toBe('true')
    expect(container!.textContent).not.toContain('Settings Only')

    // Toggle control
    const toggleBtn = container!.querySelector<HTMLButtonElement>('.plugin-control-toggle')!
    expect(toggleBtn.getAttribute('aria-pressed')).toBe('false')
    await act(async () => { toggleBtn.click() })
    await flush()
    expect(calls.some(c => c.url === '/api/plugins/local-mgr/controls/adapter' && (c.body as { value?: boolean })?.value === true)).toBe(true)
    expect(container!.querySelector<HTMLButtonElement>('.plugin-control-toggle')!.getAttribute('aria-pressed')).toBe('true')

    // Action control
    const actionBtn = container!.querySelector<HTMLButtonElement>('.plugin-control-action')!
    await act(async () => { actionBtn.click() })
    await flush()
    expect(calls.some(c => c.url === '/api/plugins/local-mgr/controls/flush')).toBe(true)

    // Select control
    const selectEl = container!.querySelector<HTMLSelectElement>('.plugin-header-select')!
    expect(selectEl.value).toBe('fast')
    await act(async () => {
      selectEl.value = 'quality'
      selectEl.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(calls.some(c => c.url === '/api/plugins/local-mgr/controls/preset' && (c.body as { value?: string })?.value === 'quality')).toBe(true)

    // Stop model then start model
    await act(async () => { modelBtn.click() })
    await flush()
    expect(calls.some(c => c.url === '/api/plugins/local-mgr/models/example-local/stop')).toBe(true)
    expect(container!.querySelector<HTMLButtonElement>('.plugin-model-pill')!.getAttribute('aria-pressed')).toBe('false')

    await act(async () => { container!.querySelector<HTMLButtonElement>('.plugin-model-pill')!.click() })
    await flush()
    expect(calls.some(c => c.url === '/api/plugins/local-mgr/models/example-local/start')).toBe(true)
  })

  it('hides modelId-scoped controls when that model is neither running nor selected, and disables pill while starting', async () => {
    const model = makeModel({ id: 'm-other', model: 'other-model', status: 'starting' })
    const scoped = makeControl({ id: 'scoped-ctrl', modelId: 'm-stopped', placement: ['header'] })
    const stoppedOther = makeModel({ id: 'm-stopped', model: 'stopped-model', status: 'stopped' })

    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
      enabled: true,
      plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [model, stoppedOther], controls: [scoped] }],
    })))

    await mount(createElement(PluginHeaderBar))

    const modelBtn = container!.querySelector<HTMLButtonElement>('.plugin-model-pill')!
    expect(modelBtn.disabled).toBe(true)
    expect(container!.querySelector('.plugin-control-toggle')).toBeNull()
  })
})

describe('PluginSettingsPanel', () => {
  it('renders models, badges, Use button, Start/Stop, settings controls, and offline notice without URLs', async () => {
    const m1 = makeModel({ id: 'm1', label: 'Model One', model: 'example-model', status: 'running', badges: ['64K ctx', '8 GB VRAM'] })
    const m2 = makeModel({ id: 'm2', label: 'Model Two', model: 'example-model-2', baseUrl: 'http://127.0.0.1:8002/v1', status: 'stopped', badges: [] })
    const globalCtrl = makeControl({
      id: 'global-mode',
      label: 'Power Mode',
      kind: 'select',
      value: 'balanced',
      options: [{ value: 'balanced', label: 'Balanced' }, { value: 'quiet', label: 'Quiet' }],
      placement: ['settings'],
      provider: undefined,
      modelId: undefined,
      description: 'Adjust thermal profile',
    })
    const toggleCtrl = makeControl({
      id: 'lora',
      label: 'LoRA Adapter',
      kind: 'toggle',
      value: true,
      placement: ['settings'],
      provider: 'ollama',
      description: 'Enable LoRA weights',
    })
    const actionCtrl = makeControl({
      id: 'unload-all',
      label: 'Unload VRAM',
      kind: 'action',
      placement: ['settings'],
      provider: 'ollama',
    })

    const posts: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(url)
        if (url.endsWith('/m1/stop')) { m1.status = 'stopped'; return jsonResponse({ model: { ...m1 } }) }
        if (url.endsWith('/m2/start')) { m2.status = 'running'; return jsonResponse({ model: { ...m2 } }) }
        return jsonResponse({ control: { ...toggleCtrl, value: false } })
      }
      return jsonResponse({
        enabled: true,
        plugins: [
          {
            id: 'local-mgr',
            name: 'Local Models',
            reachable: true,
            models: [{ ...m1 }, { ...m2 }],
            controls: [{ ...toggleCtrl }, { ...actionCtrl }, { ...globalCtrl }],
          },
          {
            id: 'offline-plugin',
            name: 'Remote Helper',
            reachable: false,
            models: [],
            controls: [],
          },
        ],
      })
    }))

    await mount(createElement(PluginSettingsPanel, { provider: 'ollama' }))

    expect(container!.querySelectorAll('.plugin-model-row')).toHaveLength(2)
    expect(container!.textContent).toContain('64K ctx')
    expect(container!.textContent).toContain('8 GB VRAM')
    expect(container!.textContent).toContain('Enable LoRA weights')
    expect(container!.textContent).toContain('Adjust thermal profile')
    expect(container!.querySelector('.plugin-offline-notice')!.textContent).toContain('Remote Helper')
    expect(container!.textContent).not.toContain('http://')

    // Toggle switch
    const toggleSwitch = container!.querySelector<HTMLButtonElement>('[role="switch"]')!
    expect(toggleSwitch.getAttribute('aria-checked')).toBe('true')
    await act(async () => { toggleSwitch.click() })
    await flush()
    expect(posts).toContain('/api/plugins/local-mgr/controls/lora')

    // Click "Use" on Model Two -> updates config, stops Model One, starts Model Two.
    const useBtn = [...container!.querySelectorAll<HTMLButtonElement>('.plugin-model-actions button')]
      .find(b => b.textContent === 'Use')!
    await act(async () => { useBtn.click() })
    await flush()

    expect(useAppStore.getState().providerConfigs.ollama.model).toBe('example-model-2')
    expect(useAppStore.getState().providerConfigs.ollama.baseUrl).toBe('http://127.0.0.1:8002/v1')
    expect(posts).toContain('/api/plugins/local-mgr/models/m1/stop')
    expect(posts).toContain('/api/plugins/local-mgr/models/m2/start')
  })

  it('renders plugin strings strictly as plain text nodes (XSS safe)', async () => {
    const xss = '<img src=x onerror=alert(1)><script>alert(2)</script>'
    const model = makeModel({ label: xss, badges: [xss] })
    const ctrl = makeControl({ label: xss, description: xss, placement: ['header', 'settings'] })

    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
      enabled: true,
      plugins: [{ id: 'p1', name: xss, reachable: true, models: [model], controls: [ctrl] }],
    })))

    await mount(createElement('div', null,
      createElement(PluginHeaderBar),
      createElement(PluginSettingsPanel, { provider: 'ollama' }),
    ))

    expect(container!.querySelectorAll('img')).toHaveLength(0)
    expect(container!.querySelectorAll('script')).toHaveLength(0)
    expect(container!.textContent).toContain(xss)
  })

  it('keeps header-only Protocol v1 controls reachable inside PluginSettingsPanel', async () => {
    const headerOnly = makeControl({
      id: 'header-only-toggle',
      label: 'Header Only Mode',
      kind: 'toggle',
      value: false,
      placement: ['header'],
      provider: 'ollama',
    })
    const posts: string[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(url)
        headerOnly.value = true
        return jsonResponse({ control: { ...headerOnly } })
      }
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [makeModel()], controls: [{ ...headerOnly }] }],
      })
    }))

    await mount(createElement(PluginSettingsPanel, { provider: 'ollama' }))

    expect(container!.textContent).toContain('Header Only Mode')
    const toggleSwitch = container!.querySelector<HTMLButtonElement>('[role="switch"]')!
    expect(toggleSwitch).not.toBeNull()
    await act(async () => { toggleSwitch.click() })
    await flush()
    expect(posts).toEqual(['/api/plugins/local-mgr/controls/header-only-toggle'])
  })
})

describe('AppHeader and SettingsModal explicit switch wiring', () => {
  it('AppHeader triggers explicit provider and model switch hooks on change', async () => {
    const m1 = makeModel({ id: 'm1', model: 'llama3', baseUrl: 'http://127.0.0.1:11434/v1', status: 'running' })
    const m2 = makeModel({ id: 'm2', model: 'qwen3', baseUrl: 'http://127.0.0.1:11434/v1', status: 'stopped' })
    const posts: string[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(url)
        if (url.endsWith('/m1/stop')) { m1.status = 'stopped'; return jsonResponse({ model: { ...m1 } }) }
        if (url.endsWith('/m2/start')) { m2.status = 'running'; return jsonResponse({ model: { ...m2 } }) }
        if (url.endsWith('/m2/stop')) { m2.status = 'stopped'; return jsonResponse({ model: { ...m2 } }) }
      }
      return jsonResponse({
        enabled: true,
        plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...m1 }, { ...m2 }], controls: [] }],
      })
    }))

    useAppStore.setState({
      activeProvider: 'ollama',
      availableModels: { ...useAppStore.getState().availableModels, ollama: ['llama3', 'qwen3'] },
      providerConfigs: {
        ...savedConfigs,
        ollama: { ...savedConfigs.ollama, baseUrl: 'http://localhost:11434/v1', model: 'llama3' },
      },
    })

    await mount(createElement(AppHeader, { layoutMode: 'desktop', onOpenSettings: () => {} }))

    // Switch model in AppHeader dropdown -> stop m1, start m2.
    const modelSelect = container!.querySelector<HTMLSelectElement>('select[title="Select ollama Model"]')!
    await act(async () => {
      modelSelect.value = 'qwen3'
      modelSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(posts).toEqual([
      '/api/plugins/local-mgr/models/m1/stop',
      '/api/plugins/local-mgr/models/m2/start',
    ])

    // Switch provider from ollama -> gemini -> stops running m2.
    posts.length = 0
    const providerSelect = container!.querySelector<HTMLSelectElement>('select[title="Select LLM Provider"]')!
    await act(async () => {
      providerSelect.value = 'gemini'
      providerSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(posts).toEqual(['/api/plugins/local-mgr/models/m2/stop'])
  })

  it('SettingsModal refreshes plugins on open and triggers explicit switch on Set Active', async () => {
    const m1 = makeModel({ id: 'm1', provider: 'ollama', model: 'llama3', baseUrl: 'http://127.0.0.1:11434/v1', status: 'stopped' })
    const fetchedUrls: string[] = []
    const posts: string[] = []

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      fetchedUrls.push(url)
      if (init?.method === 'POST' && url.startsWith('/api/plugins')) {
        posts.push(url)
        if (url.endsWith('/m1/start')) { m1.status = 'running'; return jsonResponse({ model: { ...m1 } }) }
      }
      if (url === '/api/plugins') {
        return jsonResponse({
          enabled: true,
          plugins: [{ id: 'local-mgr', name: 'Local', reachable: true, models: [{ ...m1 }], controls: [] }],
        })
      }
      return jsonResponse({ models: [] })
    }))

    useAppStore.setState({
      activeProvider: 'gemini',
      providerConfigs: {
        ...savedConfigs,
        ollama: { ...savedConfigs.ollama, baseUrl: 'http://localhost:11434/v1', model: 'llama3' },
      },
    })

    await mount(createElement(SettingsModal, { isOpen: true, onClose: () => {} }))
    expect(fetchedUrls).toContain('/api/plugins')

    // Switch to Ollama tab (does NOT auto-start yet).
    const ollamaTab = [...container!.querySelectorAll<HTMLButtonElement>('.settings-tab-btn')]
      .find(b => b.textContent === 'Ollama')!
    await act(async () => { ollamaTab.click() })
    await flush()
    expect(posts).toEqual([])
    expect(container!.querySelector('.plugin-settings-panel')).not.toBeNull()

    // Click "Set Active" -> switches active provider to ollama and auto-starts m1.
    const setActiveBtn = [...container!.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent === 'Set Active')!
    await act(async () => { setActiveBtn.click() })
    await flush()
    expect(useAppStore.getState().activeProvider).toBe('ollama')
    expect(posts).toEqual(['/api/plugins/local-mgr/models/m1/start'])
  })
})
