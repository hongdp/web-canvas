/**
 * Client for the HTTP Model Lifecycle & Declarative Control Plugin Protocol v1
 * (`/api/plugins*`, implemented on the server by `scripts/server_plugins.py`).
 */
import type { LLMProvider } from '../types/llm'
import { useAppStore } from '../store/useAppStore'

export type PluginModelStatus = 'running' | 'stopped' | 'starting' | 'stopping'

export interface ManagedPluginModel {
  pluginId: string
  id: string
  label: string
  provider: LLMProvider
  baseUrl: string
  model: string
  status: PluginModelStatus
  badges?: string[]
}

export type PluginControlKind = 'toggle' | 'action' | 'select'
export type PluginControlPlacement = 'header' | 'settings'

export interface PluginControlOption {
  value: string
  label: string
}

export interface PluginControl {
  pluginId: string
  id: string
  label: string
  kind: PluginControlKind
  value?: boolean | string
  options?: PluginControlOption[]
  placement: PluginControlPlacement[]
  provider?: LLMProvider
  modelId?: string
  disabled?: boolean
  description?: string
}

export interface PluginState {
  id: string
  name: string
  reachable: boolean
  models: ManagedPluginModel[]
  controls: PluginControl[]
}

export interface PluginsResponse {
  enabled: boolean
  plugins: PluginState[]
}

export class PluginApiError extends Error {
  status: number
  detail: string

  constructor(message: string, status: number, detail: string) {
    super(message)
    this.name = 'PluginApiError'
    this.status = status
    this.detail = detail
  }
}

function postHeaders(): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    'X-CSRF-Token': useAppStore.getState().csrfToken || '',
  }
}

async function expectPluginOk(res: Response, what: string): Promise<unknown> {
  if (!res.ok) {
    let detail = ''
    try {
      const data = (await res.json()) as { detail?: unknown; error?: unknown } | null
      if (typeof data?.detail === 'string') detail = data.detail
      else if (typeof data?.error === 'string') detail = data.error
    } catch {
      /* non-JSON error body */
    }
    throw new PluginApiError(`${what} failed (${res.status})${detail ? `: ${detail}` : ''}`, res.status, detail)
  }
  return res.json()
}

/**
 * Normalize a local or remote base URL for comparison:
 * - lowercases scheme and host
 * - treats `localhost` as equivalent to `127.0.0.1`
 * - removes trailing slashes from the path
 */
export function normalizeLocalUrl(rawUrl: string): string {
  const trimmed = (rawUrl || '').trim()
  if (!trimmed) return ''
  try {
    const parsed = new URL(trimmed)
    const rawHost = parsed.hostname.toLowerCase()
    const hostname = rawHost === 'localhost' ? '127.0.0.1' : rawHost
    const port = parsed.port ? `:${parsed.port}` : ''
    const path = parsed.pathname.replace(/\/+$/, '')
    return `${parsed.protocol.toLowerCase()}//${hostname}${port}${path}`
  } catch {
    return trimmed.replace(/\/+$/, '').toLowerCase()
  }
}

/**
 * Find the managed plugin model matching `(provider, baseUrl, model)`.
 * - Always filters by `provider`.
 * - Matches normalized URL (`localhost` == `127.0.0.1`) + exact `model`.
 * - Falls back to a sole URL match ONLY when `model` is blank (never falsely
 *   matching an unmanaged model served at the same URL).
 * - Falls back to a sole exact model match when `baseUrl` is blank.
 */
export function findManagedPluginModel(
  models: readonly ManagedPluginModel[],
  provider: LLMProvider,
  baseUrl: string,
  model: string,
): ManagedPluginModel | undefined {
  const candidates = models.filter(m => m.provider === provider)
  if (candidates.length === 0) return undefined

  const normUrl = normalizeLocalUrl(baseUrl)
  const trimmedModel = (model || '').trim()

  if (normUrl && trimmedModel) {
    return candidates.find(
      m => normalizeLocalUrl(m.baseUrl) === normUrl && m.model.trim() === trimmedModel,
    )
  }

  if (normUrl && !trimmedModel) {
    const urlMatches = candidates.filter(m => normalizeLocalUrl(m.baseUrl) === normUrl)
    return urlMatches.length === 1 ? urlMatches[0] : undefined
  }

  if (!normUrl && trimmedModel) {
    const modelMatches = candidates.filter(m => m.model.trim() === trimmedModel)
    return modelMatches.length === 1 ? modelMatches[0] : undefined
  }

  return undefined
}

export function allPluginModels(plugins: readonly PluginState[]): ManagedPluginModel[] {
  const result: ManagedPluginModel[] = []
  for (const plugin of plugins) {
    if (Array.isArray(plugin.models)) result.push(...plugin.models)
  }
  return result
}

export function allPluginControls(plugins: readonly PluginState[]): PluginControl[] {
  const result: PluginControl[] = []
  for (const plugin of plugins) {
    if (Array.isArray(plugin.controls)) result.push(...plugin.controls)
  }
  return result
}

export async function fetchPlugins(fetchFn: typeof fetch = fetch): Promise<PluginsResponse> {
  const res = await fetchFn('/api/plugins')
  if (!res.ok) {
    return { enabled: false, plugins: [] }
  }
  const data = (await res.json()) as Partial<PluginsResponse> | null
  if (!data || data.enabled !== true || !Array.isArray(data.plugins)) {
    return { enabled: false, plugins: [] }
  }
  return {
    enabled: true,
    plugins: data.plugins,
  }
}

export async function startPluginModel(
  pluginId: string,
  modelId: string,
  fetchFn: typeof fetch = fetch,
): Promise<ManagedPluginModel> {
  const res = await fetchFn(
    `/api/plugins/${encodeURIComponent(pluginId)}/models/${encodeURIComponent(modelId)}/start`,
    { method: 'POST', headers: postHeaders() },
  )
  const data = (await expectPluginOk(res, 'Starting model')) as { model: ManagedPluginModel }
  return data.model
}

export async function stopPluginModel(
  pluginId: string,
  modelId: string,
  fetchFn: typeof fetch = fetch,
): Promise<ManagedPluginModel> {
  const res = await fetchFn(
    `/api/plugins/${encodeURIComponent(pluginId)}/models/${encodeURIComponent(modelId)}/stop`,
    { method: 'POST', headers: postHeaders() },
  )
  const data = (await expectPluginOk(res, 'Stopping model')) as { model: ManagedPluginModel }
  return data.model
}

export async function invokePluginControl(
  pluginId: string,
  controlId: string,
  value?: boolean | string,
  fetchFn: typeof fetch = fetch,
): Promise<PluginControl> {
  const res = await fetchFn(
    `/api/plugins/${encodeURIComponent(pluginId)}/controls/${encodeURIComponent(controlId)}`,
    {
      method: 'POST',
      headers: postHeaders(),
      body: JSON.stringify(value !== undefined ? { value } : {}),
    },
  )
  const data = (await expectPluginOk(res, 'Invoking control')) as { control: PluginControl }
  return data.control
}
