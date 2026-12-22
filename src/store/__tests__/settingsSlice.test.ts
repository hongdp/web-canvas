/**
 * Settings actions (slices/settingsSlice): each changes the store and writes
 * the browser's copy of the setting, so the next visit starts with it. The
 * review-changes switch has its own file (reviewEditsSetting.test.ts).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useAppStore } from '../useAppStore'
import { localStorage as ls } from '../persistence'
import {
  loadSavedConfigs, loadSavedDebugMode, loadSavedImageGenConfig, loadSavedLanguage, loadSavedPolishPrompt,
  loadSavedProvider, loadSavedSystemPromptsData, loadSavedTheme
} from '../settingsPersistence'
import { DEFAULT_CONFIGS, DEFAULT_IMAGE_GEN_CONFIG, DEFAULT_SYSTEM_PROMPTS } from '../defaults'
import { cookieJar } from './storeTestKit'

const NOW = new Date('2026-11-02T08:00:00Z')
const cookie = (jar: ReturnType<typeof cookieJar>, name: string) => jar.cookies.get(`__Secure-web_canvas_${name}`)

let jar: ReturnType<typeof cookieJar>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(NOW)
  window.localStorage.clear()
  jar = cookieJar()
  useAppStore.setState({
    user: null,
    theme: 'dark',
    language: 'en',
    activeProvider: 'gemini',
    providerConfigs: DEFAULT_CONFIGS,
    availableModels: {},
    discoveredContextWindows: {},
    debugMode: false,
    customSystemPrompts: DEFAULT_SYSTEM_PROMPTS,
    activeSystemPromptId: 'prompt-none',
    imageGenConfig: DEFAULT_IMAGE_GEN_CONFIG
  })
})

afterEach(() => {
  jar.restore()
  vi.useRealTimers()
})

describe('single-value settings', () => {
  it('theme', () => {
    useAppStore.getState().setTheme('light')
    expect(useAppStore.getState().theme).toBe('light')
    expect(ls.getItem('web_canvas_theme')).toBe('light')
    expect(cookie(jar, 'theme')).toBe('light')
    expect(loadSavedTheme()).toBe('light')
  })

  it('language', () => {
    useAppStore.getState().setLanguage('zh')
    expect(useAppStore.getState().language).toBe('zh')
    expect(ls.getItem('web_canvas_language')).toBe('zh')
    expect(cookie(jar, 'language')).toBe('zh')
    expect(loadSavedLanguage()).toBe('zh')
  })

  it('active provider', () => {
    useAppStore.getState().setProvider('grok')
    expect(useAppStore.getState().activeProvider).toBe('grok')
    expect(ls.getItem('web_canvas_active_provider')).toBe('grok')
    expect(cookie(jar, 'active_provider')).toBe('grok')
    expect(loadSavedProvider()).toBe('grok')
  })

  it('debug mode', () => {
    useAppStore.getState().setDebugMode(true)
    expect(useAppStore.getState().debugMode).toBe(true)
    expect(ls.getItem('web_canvas_debug_mode')).toBe('true')
    expect(cookie(jar, 'debug_mode')).toBe('true')
    expect(loadSavedDebugMode()).toBe(true)
  })
})

describe('provider configs', () => {
  it('update one provider’s fields, leave the others, and save the whole set', () => {
    const before = useAppStore.getState().providerConfigs

    useAppStore.getState().updateProviderConfig('grok', { apiKey: 'a-key', model: 'a-model' })

    const configs = useAppStore.getState().providerConfigs
    expect(configs.grok).toEqual({ ...before.grok, apiKey: 'a-key', model: 'a-model' })
    expect(configs.gemini).toBe(before.gemini)
    expect(before.grok.apiKey).not.toBe('a-key')
    expect(JSON.parse(ls.getItem('web_canvas_providers_backup') ?? 'null')).toEqual({ version: 2, data: JSON.parse(JSON.stringify(configs)) })
    expect(loadSavedConfigs().grok).toMatchObject({ apiKey: 'a-key', model: 'a-model' })
  })

  it('keep a discovered model list per provider', () => {
    useAppStore.getState().setAvailableModels('grok', ['model-a', 'model-b'])
    useAppStore.getState().setAvailableModels('ollama', ['model-c'])
    expect(useAppStore.getState().availableModels).toEqual({ grok: ['model-a', 'model-b'], ollama: ['model-c'] })
    useAppStore.getState().setAvailableModels('grok', [])
    expect(useAppStore.getState().availableModels).toEqual({ grok: [], ollama: ['model-c'] })
  })

  it('add discovered context windows to the ones already known', () => {
    useAppStore.getState().setDiscoveredContextWindows({ 'model-a': 32_000 })
    useAppStore.getState().setDiscoveredContextWindows({ 'model-b': 64_000, 'model-a': 128_000 })
    expect(useAppStore.getState().discoveredContextWindows).toEqual({ 'model-a': 128_000, 'model-b': 64_000 })
  })
})

describe('system prompt presets', () => {
  const saved = () => loadSavedSystemPromptsData()

  it('add a preset at the end without making it the active one', () => {
    const id = useAppStore.getState().addSystemPrompt('mine', 'my own preset')

    expect(id).toBe(`prompt-${NOW.getTime()}`)
    const s = useAppStore.getState()
    expect(s.customSystemPrompts).toEqual([...DEFAULT_SYSTEM_PROMPTS, { id, name: 'mine', content: 'my own preset' }])
    expect(s.activeSystemPromptId).toBe('prompt-none')
    expect(saved()).toEqual({ prompts: s.customSystemPrompts, activePromptId: 'prompt-none' })
  })

  it('add an empty preset with a default name', () => {
    const id = useAppStore.getState().addSystemPrompt()
    const added = useAppStore.getState().customSystemPrompts.at(-1)
    expect(added).toMatchObject({ id, content: '' })
    expect(added?.name).toBe('New Preset')
  })

  it('choose the active preset', () => {
    useAppStore.getState().setActiveSystemPromptId('prompt-concise')
    expect(useAppStore.getState().activeSystemPromptId).toBe('prompt-concise')
    expect(saved()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-concise' })
  })

  it('edit a preset in place', () => {
    useAppStore.getState().updateSystemPrompt('prompt-concise', { content: 'my shorter wording' })
    const prompts = useAppStore.getState().customSystemPrompts
    expect(prompts.map(p => p.id)).toEqual(DEFAULT_SYSTEM_PROMPTS.map(p => p.id))
    expect(prompts.find(p => p.id === 'prompt-concise')).toEqual({
      ...DEFAULT_SYSTEM_PROMPTS.find(p => p.id === 'prompt-concise'), content: 'my shorter wording'
    })
    expect(saved().prompts).toEqual(prompts)
    expect(DEFAULT_SYSTEM_PROMPTS.find(p => p.id === 'prompt-concise')?.content).not.toBe('my shorter wording')
  })

  it('delete a preset that is not active and keep the active one', () => {
    useAppStore.setState({ activeSystemPromptId: 'prompt-concise' })
    useAppStore.getState().deleteSystemPrompt('prompt-academic')
    const s = useAppStore.getState()
    expect(s.customSystemPrompts.map(p => p.id)).toEqual(DEFAULT_SYSTEM_PROMPTS.map(p => p.id).filter(id => id !== 'prompt-academic'))
    expect(s.activeSystemPromptId).toBe('prompt-concise')
    expect(saved()).toEqual({ prompts: s.customSystemPrompts, activePromptId: 'prompt-concise' })
  })

  it('delete the active preset and fall to the first one left', () => {
    useAppStore.setState({ activeSystemPromptId: 'prompt-concise' })
    useAppStore.getState().deleteSystemPrompt('prompt-concise')
    expect(useAppStore.getState().activeSystemPromptId).toBe(DEFAULT_SYSTEM_PROMPTS[0].id)
    expect(saved().activePromptId).toBe(DEFAULT_SYSTEM_PROMPTS[0].id)
  })

  it('delete the last preset and fall to "prompt-none"', () => {
    const only = { id: 'prompt-mine', name: 'mine', content: 'my own preset' }
    useAppStore.setState({ customSystemPrompts: [only], activeSystemPromptId: 'prompt-mine' })
    useAppStore.getState().deleteSystemPrompt('prompt-mine')
    expect(useAppStore.getState().customSystemPrompts).toEqual([])
    expect(useAppStore.getState().activeSystemPromptId).toBe('prompt-none')
    expect(JSON.parse(ls.getItem('web_canvas_system_prompts_backup') ?? 'null')).toEqual({ version: 1, prompts: [], activePromptId: 'prompt-none' })
  })
})

describe('the polish prompt and the image generation config', () => {
  it('save the polish prompt', () => {
    const prompt = { system: 'be brief', template: 'rewrite: {part}' }
    useAppStore.getState().setPolishPrompt(prompt)
    expect(useAppStore.getState().polishPrompt).toEqual(prompt)
    expect(loadSavedPolishPrompt()).toEqual(prompt)
  })

  it('update some image generation fields and save the whole config', () => {
    useAppStore.getState().updateImageGenConfig({ model: 'a-model', llmEnhancementEnabled: false })
    const config = useAppStore.getState().imageGenConfig
    expect(config).toEqual({ ...DEFAULT_IMAGE_GEN_CONFIG, model: 'a-model', llmEnhancementEnabled: false })
    expect(JSON.parse(ls.getItem('web_canvas_image_gen_config') ?? 'null')).toEqual(config)
    expect(loadSavedImageGenConfig()).toEqual(config)
  })
})
