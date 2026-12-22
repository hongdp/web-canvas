/**
 * The settings a browser keeps (store/settingsPersistence): versioned
 * envelopes in localStorage, with the cookies older builds wrote as a
 * one-time fallback that is moved into localStorage when read.
 *
 * Each loader must survive whatever an older build, or a hand-edited store,
 * left behind: a prior version, a missing field, text that is not JSON.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import {
  getCookie, loadSavedActiveDocId, loadSavedConfigs, loadSavedDebugMode, loadSavedImageGenConfig, loadSavedLanguage,
  loadSavedPolishPrompt, loadSavedProvider, loadSavedSidebarOpen, loadSavedSystemPromptsData, loadSavedTheme,
  mergeProviderConfigs, migrateProvidersConfig, POLISH_PROMPT_KEY, saveConfigsToCookie, savePolishPrompt,
  saveSystemPromptsToCookie, setCookie
} from '../settingsPersistence'
import { localStorage as ls } from '../persistence'
import { DEFAULT_CONFIGS, DEFAULT_IMAGE_GEN_CONFIG, DEFAULT_POLISH_PROMPT, DEFAULT_SYSTEM_PROMPTS } from '../defaults'
import { chapter, cookieJar } from './storeTestKit'

const PROMPTS_KEY = 'web_canvas_system_prompts_backup'
const PROMPTS_COOKIE = '__Secure-web_canvas_system_prompts'
const PROVIDERS_KEY = 'web_canvas_providers_backup'
const PROVIDERS_COOKIE = '__Secure-web_canvas_providers'

const mine = { id: 'prompt-mine', name: 'mine', content: 'my own preset' }
const stored = (key: string) => JSON.parse(ls.getItem(key) ?? 'null')

let jar: ReturnType<typeof cookieJar>

beforeEach(() => {
  window.localStorage.clear()
  jar = cookieJar()
  vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.spyOn(console, 'log').mockImplementation(() => {})
})

afterEach(() => {
  jar.restore()
  vi.restoreAllMocks()
})

describe('cookie helpers', () => {
  it('round-trip a value that needs encoding, and read a missing cookie as empty', () => {
    setCookie('__Secure-web_canvas_theme', 'a b;c=d')
    expect(getCookie('__Secure-web_canvas_theme')).toBe('a b;c=d')
    expect(getCookie('__Secure-web_canvas_missing')).toBe('')
  })

  it('remove a cookie when given a negative lifetime', () => {
    setCookie('__Secure-web_canvas_theme', 'light')
    setCookie('__Secure-web_canvas_theme', '', -1)
    expect(getCookie('__Secure-web_canvas_theme')).toBe('')
  })
})

describe('system prompt presets', () => {
  it('are the shipped presets when nothing is saved', () => {
    expect(loadSavedSystemPromptsData()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-none' })
  })

  it('load from the v1 localStorage envelope exactly as saved', () => {
    ls.setItem(PROMPTS_KEY, JSON.stringify({ version: 1, prompts: [mine], activePromptId: 'prompt-mine' }))
    // Not merged with the shipped presets: a preset the user deleted stays deleted.
    expect(loadSavedSystemPromptsData()).toEqual({ prompts: [mine], activePromptId: 'prompt-mine' })
  })

  it('fill a v1 envelope’s missing fields with the defaults', () => {
    ls.setItem(PROMPTS_KEY, JSON.stringify({ version: 1 }))
    expect(loadSavedSystemPromptsData()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-none' })
  })

  it('save as a v1 envelope and round-trip', () => {
    saveSystemPromptsToCookie([mine], 'prompt-mine')
    expect(stored(PROMPTS_KEY)).toEqual({ version: 1, prompts: [mine], activePromptId: 'prompt-mine' })
    expect(loadSavedSystemPromptsData()).toEqual({ prompts: [mine], activePromptId: 'prompt-mine' })
  })

  it('drop the old cookie on save', () => {
    jar.cookies.set(PROMPTS_COOKIE, 'x')
    saveSystemPromptsToCookie([mine], 'prompt-mine')
    expect(jar.cookies.has(PROMPTS_COOKIE)).toBe(false)
  })

  it.each([
    ['an envelope of another version', JSON.stringify({ version: 2, prompts: [mine], activePromptId: 'prompt-mine' })],
    ['an envelope with no version', JSON.stringify({ prompts: [mine], activePromptId: 'prompt-mine' })],
    ['text that is not JSON', '{not json'],
    ['a JSON null', 'null']
  ])('ignore %s in localStorage', (_label, raw) => {
    ls.setItem(PROMPTS_KEY, raw)
    expect(loadSavedSystemPromptsData()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-none' })
    // Left as it was: only a save replaces it.
    expect(ls.getItem(PROMPTS_KEY)).toBe(raw)
  })

  describe('from the cookie an older build wrote', () => {
    const shipped = DEFAULT_SYSTEM_PROMPTS.find(p => p.id === 'prompt-concise')!
    const editedDefault = { ...shipped, content: 'my shorter wording' }

    it('are merged over the shipped presets, moved into localStorage, and the cookie removed', () => {
      setCookie(PROMPTS_COOKIE, JSON.stringify({ version: 1, prompts: [editedDefault, mine], activePromptId: 'prompt-mine' }))

      const loaded = loadSavedSystemPromptsData()

      // A saved preset replaces the shipped one of the same id in place; others follow.
      expect(loaded.prompts.map(p => p.id)).toEqual([...DEFAULT_SYSTEM_PROMPTS.map(p => p.id), 'prompt-mine'])
      expect(loaded.prompts.find(p => p.id === 'prompt-concise')).toEqual(editedDefault)
      expect(loaded.prompts.at(-1)).toEqual(mine)
      expect(loaded.activePromptId).toBe('prompt-mine')
      // The shipped list itself is not modified.
      expect(shipped.content).not.toBe('my shorter wording')

      expect(stored(PROMPTS_KEY)).toEqual({ version: 1, prompts: loaded.prompts, activePromptId: 'prompt-mine' })
      expect(jar.cookies.has(PROMPTS_COOKIE)).toBe(false)
      // The next load reads localStorage and returns the same thing.
      expect(loadSavedSystemPromptsData()).toEqual(loaded)
    })

    it('default the active preset when the cookie names none', () => {
      setCookie(PROMPTS_COOKIE, JSON.stringify({ version: 1, prompts: [mine] }))
      expect(loadSavedSystemPromptsData().activePromptId).toBe('prompt-none')
      expect(stored(PROMPTS_KEY).activePromptId).toBe('prompt-none')
    })

    it('are not read when localStorage already has a valid envelope', () => {
      ls.setItem(PROMPTS_KEY, JSON.stringify({ version: 1, prompts: [mine], activePromptId: 'prompt-mine' }))
      setCookie(PROMPTS_COOKIE, JSON.stringify({ version: 1, prompts: [editedDefault], activePromptId: 'prompt-concise' }))
      expect(loadSavedSystemPromptsData()).toEqual({ prompts: [mine], activePromptId: 'prompt-mine' })
      expect(jar.cookies.has(PROMPTS_COOKIE)).toBe(true)
    })

    it('fall back to the shipped presets for a cookie of another version, which is removed', () => {
      setCookie(PROMPTS_COOKIE, JSON.stringify({ version: 7, prompts: [mine], activePromptId: 'prompt-mine' }))
      expect(loadSavedSystemPromptsData()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-none' })
      expect(jar.cookies.has(PROMPTS_COOKIE)).toBe(false)
      expect(ls.getItem(PROMPTS_KEY)).toBeNull()
    })

    it('fall back to the shipped presets for a cookie that is not JSON', () => {
      setCookie(PROMPTS_COOKIE, '{not json')
      expect(loadSavedSystemPromptsData()).toEqual({ prompts: DEFAULT_SYSTEM_PROMPTS, activePromptId: 'prompt-none' })
      expect(ls.getItem(PROMPTS_KEY)).toBeNull()
    })
  })
})

describe('the polish prompt', () => {
  it('is the default when nothing is saved, as a copy', () => {
    const loaded = loadSavedPolishPrompt()
    expect(loaded).toEqual(DEFAULT_POLISH_PROMPT)
    expect(loaded).not.toBe(DEFAULT_POLISH_PROMPT)
  })

  it('is saved as a v1 envelope and round-trips', () => {
    const prompt = { system: 'be brief', template: 'rewrite: {part}' }
    savePolishPrompt(prompt)
    expect(stored(POLISH_PROMPT_KEY)).toEqual({ version: 1, data: prompt })
    expect(loadSavedPolishPrompt()).toEqual(prompt)
  })

  it('keeps the default template when the saved one has no {part} to fill', () => {
    ls.setItem(POLISH_PROMPT_KEY, JSON.stringify({ version: 1, data: { system: 'be brief', template: 'rewrite this' } }))
    expect(loadSavedPolishPrompt()).toEqual({ system: 'be brief', template: DEFAULT_POLISH_PROMPT.template })
  })

  it('takes each field only when it is a string', () => {
    ls.setItem(POLISH_PROMPT_KEY, JSON.stringify({ version: 1, data: { system: 3, template: 'rewrite: {part}' } }))
    expect(loadSavedPolishPrompt()).toEqual({ system: DEFAULT_POLISH_PROMPT.system, template: 'rewrite: {part}' })
    // An empty system prompt is the user's choice, not a missing one.
    ls.setItem(POLISH_PROMPT_KEY, JSON.stringify({ version: 1, data: { system: '', template: 'rewrite: {part}' } }))
    expect(loadSavedPolishPrompt().system).toBe('')
  })

  it.each([
    ['another version', JSON.stringify({ version: 2, data: { system: 'be brief', template: 'rewrite: {part}' } })],
    ['no version', JSON.stringify({ system: 'be brief', template: 'rewrite: {part}' })],
    ['no data', JSON.stringify({ version: 1 })],
    ['a JSON null', 'null'],
    ['text that is not JSON', '{not json']
  ])('falls back to the default for %s', (_label, raw) => {
    ls.setItem(POLISH_PROMPT_KEY, raw)
    expect(loadSavedPolishPrompt()).toEqual(DEFAULT_POLISH_PROMPT)
  })
})

describe('the image generation config', () => {
  const KEY = 'web_canvas_image_gen_config'

  it('is the default when nothing is saved', () => {
    expect(loadSavedImageGenConfig()).toEqual(DEFAULT_IMAGE_GEN_CONFIG)
  })

  it('lays the saved fields over the defaults, so a field added later has a value', () => {
    ls.setItem(KEY, JSON.stringify({ model: 'a-model', llmEnhancementEnabled: false }))
    expect(loadSavedImageGenConfig()).toEqual({ ...DEFAULT_IMAGE_GEN_CONFIG, model: 'a-model', llmEnhancementEnabled: false })
  })

  it('is the default when the saved text is not JSON', () => {
    ls.setItem(KEY, '{not json')
    expect(loadSavedImageGenConfig()).toEqual(DEFAULT_IMAGE_GEN_CONFIG)
  })
})

describe('provider configs', () => {
  const grokSaved = { apiKey: 'a-key', model: 'a-model', baseUrl: 'https://site.example.com/v1', maxOutputTokens: 1234 }

  it('are the defaults when nothing is saved', () => {
    expect(loadSavedConfigs()).toBe(DEFAULT_CONFIGS)
  })

  it('save as a v2 envelope, drop the old cookie, and round-trip', () => {
    jar.cookies.set(PROVIDERS_COOKIE, 'x')
    const configs = { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, ...grokSaved } }
    saveConfigsToCookie(configs)
    expect(stored(PROVIDERS_KEY)).toEqual({ version: 2, data: JSON.parse(JSON.stringify(configs)) })
    expect(jar.cookies.has(PROVIDERS_COOKIE)).toBe(false)
    expect(loadSavedConfigs().grok).toMatchObject(grokSaved)
  })

  it('move from the cookie an older build wrote into localStorage', () => {
    setCookie(PROVIDERS_COOKIE, JSON.stringify({ version: 2, data: { grok: grokSaved } }))

    const loaded = loadSavedConfigs()

    expect(loaded.grok).toMatchObject(grokSaved)
    expect(loaded.gemini).toEqual(DEFAULT_CONFIGS.gemini)
    expect(jar.cookies.has(PROVIDERS_COOKIE)).toBe(false)
    expect(stored(PROVIDERS_KEY).version).toBe(2)
    expect(stored(PROVIDERS_KEY).data.grok).toMatchObject(grokSaved)
  })

  it('prefer localStorage over the cookie', () => {
    ls.setItem(PROVIDERS_KEY, JSON.stringify({ version: 2, data: { grok: grokSaved } }))
    setCookie(PROVIDERS_COOKIE, JSON.stringify({ version: 2, data: { grok: { ...grokSaved, model: 'from-the-cookie' } } }))
    expect(loadSavedConfigs().grok.model).toBe('a-model')
  })

  describe('migrations', () => {
    /** The preset a migrated per-provider prompt becomes; its id carries the time of the migration. */
    const IMPORTED = { id: 'prompt-imported-1700000000000', name: 'Imported Preset' }

    it('v0 (bare record): fills defaults, moves the per-provider prompt into a preset, rewrites as v2', () => {
      vi.spyOn(Date, 'now').mockReturnValue(1_700_000_000_000)
      const migrated = migrateProvidersConfig(JSON.stringify({
        grok: { ...grokSaved, systemPrompt: 'write plainly' },
        gemini: { apiKey: 'g-key' }
      }))

      expect(migrated.grok).toMatchObject(grokSaved)
      expect(migrated.grok).not.toHaveProperty('systemPrompt')
      expect(migrated.gemini).toMatchObject({ ...DEFAULT_CONFIGS.gemini, apiKey: 'g-key' })
      expect(migrated.openai).toEqual(DEFAULT_CONFIGS.openai)

      expect(stored(PROMPTS_KEY)).toEqual({
        version: 1,
        prompts: [...DEFAULT_SYSTEM_PROMPTS, { ...IMPORTED, content: 'write plainly' }],
        activePromptId: IMPORTED.id
      })

      const rewritten = stored(PROVIDERS_KEY)
      expect(rewritten.version).toBe(2)
      expect(rewritten.data.grok).toMatchObject(grokSaved)
      expect(rewritten.data.grok).not.toHaveProperty('systemPrompt')
    })

    it('v0 without any prompt imports no preset', () => {
      migrateProvidersConfig(JSON.stringify({ grok: grokSaved }))
      expect(ls.getItem(PROMPTS_KEY)).toBeNull()
      expect(stored(PROVIDERS_KEY).version).toBe(2)
    })

    it('v1: moves the per-provider prompt into a preset and rewrites as v2', () => {
      vi.spyOn(Date, 'now').mockReturnValue(1_700_000_000_000)
      const migrated = migrateProvidersConfig(JSON.stringify({ version: 1, data: { grok: { ...grokSaved, systemPrompt: 'write plainly' } } }))

      expect(migrated.grok).toMatchObject(grokSaved)
      expect(migrated.grok).not.toHaveProperty('systemPrompt')
      expect(migrated.gemini).toEqual(DEFAULT_CONFIGS.gemini)
      expect(stored(PROMPTS_KEY)).toEqual({
        version: 1,
        prompts: [...DEFAULT_SYSTEM_PROMPTS, { ...IMPORTED, content: 'write plainly' }],
        activePromptId: IMPORTED.id
      })
      const rewritten = stored(PROVIDERS_KEY)
      expect(rewritten.version).toBe(2)
      expect(rewritten.data.grok).not.toHaveProperty('systemPrompt')
    })

    it('v1 with a blank prompt imports no preset', () => {
      migrateProvidersConfig(JSON.stringify({ version: 1, data: { grok: { ...grokSaved, systemPrompt: '   ' } } }))
      expect(ls.getItem(PROMPTS_KEY)).toBeNull()
      expect(stored(PROVIDERS_KEY).version).toBe(2)
    })

    it('v2: is read without being rewritten', () => {
      const migrated = migrateProvidersConfig(JSON.stringify({ version: 2, data: { grok: grokSaved } }))
      expect(migrated.grok).toMatchObject({ ...DEFAULT_CONFIGS.grok, ...grokSaved })
      expect(ls.getItem(PROVIDERS_KEY)).toBeNull()
    })

    it('text that is not JSON gives the defaults', () => {
      expect(migrateProvidersConfig('{not json')).toBe(DEFAULT_CONFIGS)
    })
  })

  describe('merged with the server’s', () => {
    const current = { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: 'local-key', model: 'local-model' } }

    it('take the server’s fields but keep this browser’s key when the server sends none', () => {
      const merged = mergeProviderConfigs(current, { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: '', model: 'server-model' } })
      expect(merged.grok).toMatchObject({ apiKey: 'local-key', model: 'server-model' })
    })

    it('take the server’s key when it has one', () => {
      const merged = mergeProviderConfigs(current, { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: 'server-key' } })
      expect(merged.grok.apiKey).toBe('server-key')
    })

    it('treat a key of spaces as no key', () => {
      const merged = mergeProviderConfigs(current, { ...DEFAULT_CONFIGS, grok: { ...DEFAULT_CONFIGS.grok, apiKey: '   ' } })
      expect(merged.grok.apiKey).toBe('local-key')
    })

    it('keep a provider the server does not list, and leave the inputs untouched', () => {
      const incoming = { grok: { ...DEFAULT_CONFIGS.grok, model: 'server-model' } } as typeof DEFAULT_CONFIGS
      const merged = mergeProviderConfigs(current, incoming)
      expect(merged.gemini).toEqual(DEFAULT_CONFIGS.gemini)
      expect(Object.keys(merged)).toEqual(Object.keys(current))
      expect(current.grok.model).toBe('local-model')
    })
  })
})

describe('single-value settings', () => {
  it.each([
    ['theme', 'web_canvas_theme', () => loadSavedTheme(), 'light', 'dark'],
    ['language', 'web_canvas_language', () => loadSavedLanguage(), 'zh', 'en'],
    ['active provider', 'web_canvas_active_provider', () => loadSavedProvider(), 'grok', 'gemini']
  ] as const)('%s: localStorage, else the old cookie (moved over), else the default', (_label, key, load, saved, fallback) => {
    expect(load()).toBe(fallback)

    setCookie(`__Secure-${key}`, saved)
    expect(load()).toBe(saved)
    expect(ls.getItem(key)).toBe(saved)

    ls.setItem(key, 'not-a-valid-value')
    jar.cookies.clear()
    expect(load()).toBe(fallback)
  })

  it('sidebar: open unless saved as closed', () => {
    expect(loadSavedSidebarOpen()).toBe(true)
    setCookie('__Secure-web_canvas_sidebar_open', 'false')
    expect(loadSavedSidebarOpen()).toBe(false)
    expect(ls.getItem('web_canvas_sidebar_open')).toBe('false')
    ls.setItem('web_canvas_sidebar_open', 'true')
    expect(loadSavedSidebarOpen()).toBe(true)
  })

  it('debug mode: off unless saved as on', () => {
    expect(loadSavedDebugMode()).toBe(false)
    setCookie('__Secure-web_canvas_debug_mode', 'true')
    expect(loadSavedDebugMode()).toBe(true)
    expect(ls.getItem('web_canvas_debug_mode')).toBe('true')
    ls.setItem('web_canvas_debug_mode', 'false')
    expect(loadSavedDebugMode()).toBe(false)
  })

  it('active chapter: the saved one when it exists, else the first, else none', () => {
    const docs = [chapter('a'), chapter('b')]
    expect(loadSavedActiveDocId(docs)).toBe('a')
    ls.setItem('web_canvas_active_document_id', 'b')
    expect(loadSavedActiveDocId(docs)).toBe('b')
    ls.setItem('web_canvas_active_document_id', 'gone')
    expect(loadSavedActiveDocId(docs)).toBe('a')
    expect(loadSavedActiveDocId([])).toBe('')
  })
})
