/**
 * External store for HTTP plugins (`useSyncExternalStore`, outside `useAppStore`).
 *
 * Kept outside `useAppStore` so plugin refreshes never trigger renders in
 * unrelated app panels and existing store-subscription guarantees remain intact.
 */
import { useEffect, useSyncExternalStore } from 'react'
import type { LLMProvider } from '../types/llm'
import { useAppStore } from '../store/useAppStore'
import {
  allPluginModels,
  fetchPlugins,
  findManagedPluginModel,
  invokePluginControl,
  normalizeLocalUrl,
  PluginApiError,
  startPluginModel,
  stopPluginModel,
  type ManagedPluginModel,
  type PluginControl,
  type PluginsResponse,
  type PluginState,
} from '../services/plugins'

export interface PluginsSnapshot {
  enabled: boolean
  plugins: PluginState[]
  loaded: boolean
  busyModels: ReadonlySet<string>
  busyControls: ReadonlySet<string>
  error: string | null
}

const POLL_INTERVAL_MS = 2_000

const EMPTY_SET: ReadonlySet<string> = new Set<string>()

function initialSnapshot(): PluginsSnapshot {
  return {
    enabled: false,
    plugins: [],
    loaded: false,
    busyModels: EMPTY_SET,
    busyControls: EMPTY_SET,
    error: null,
  }
}

let snapshot: PluginsSnapshot = initialSnapshot()
let hasInitialFetch = false
let inFlightFetch: Promise<PluginsResponse> | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null
const listeners = new Set<() => void>()

function emit(next: PluginsSnapshot): void {
  snapshot = next
  for (const listener of listeners) listener()
  syncPollTimer()
}

function hasTransitioningModel(plugins: readonly PluginState[]): boolean {
  for (const plugin of plugins) {
    for (const model of plugin.models) {
      if (model.status === 'starting' || model.status === 'stopping') return true
    }
  }
  return false
}

function clearPollTimer(): void {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function syncPollTimer(): void {
  clearPollTimer()
  if (listeners.size === 0 || !snapshot.enabled || !hasTransitioningModel(snapshot.plugins)) {
    return
  }
  pollTimer = setTimeout(() => {
    pollTimer = null
    if (listeners.size > 0 && useAppStore.getState().user) {
      void refreshPlugins()
    }
  }, POLL_INTERVAL_MS)
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  syncPollTimer()
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) clearPollTimer()
  }
}

export function getPluginsSnapshot(): PluginsSnapshot {
  return snapshot
}

export function resetPluginsStore(): void {
  clearPollTimer()
  hasInitialFetch = false
  inFlightFetch = null
  emit(initialSnapshot())
}

export function clearPluginError(): void {
  if (snapshot.error === null) return
  emit({ ...snapshot, error: null })
}

function formatError(err: unknown, fallback: string): string {
  if (err instanceof PluginApiError) {
    return err.detail || err.message
  }
  if (err instanceof Error && err.message) return err.message
  return fallback
}

export async function refreshPlugins(fetchFn: typeof fetch = fetch): Promise<PluginsResponse> {
  if (inFlightFetch && fetchFn === fetch) {
    return inFlightFetch
  }
  hasInitialFetch = true
  const task = (async (): Promise<PluginsResponse> => {
    try {
      const data = await fetchPlugins(fetchFn)
      // Avoid emitting a redundant snapshot when already loaded and still disabled with no plugins.
      if (
        snapshot.loaded &&
        !snapshot.enabled &&
        !data.enabled &&
        snapshot.plugins.length === 0 &&
        data.plugins.length === 0
      ) {
        return data
      }
      emit({
        ...snapshot,
        enabled: data.enabled,
        plugins: data.plugins,
        loaded: true,
      })
      return data
    } catch {
      const fallback: PluginsResponse = { enabled: false, plugins: [] }
      if (!snapshot.loaded) {
        emit({ ...snapshot, enabled: false, plugins: [], loaded: true })
      }
      return fallback
    }
  })()
  if (fetchFn === fetch) {
    inFlightFetch = task
    void task.finally(() => {
      if (inFlightFetch === task) inFlightFetch = null
    })
  }
  return task
}

function setModelBusy(key: string, busy: boolean, optimisticStatus?: 'starting' | 'stopping'): void {
  const next = new Set(snapshot.busyModels)
  if (busy) next.add(key)
  else next.delete(key)

  let nextPlugins = snapshot.plugins
  if (busy && optimisticStatus) {
    const sep = key.indexOf(':')
    const targetPluginId = key.slice(0, sep)
    const targetModelId = key.slice(sep + 1)
    nextPlugins = snapshot.plugins.map(plugin => {
      if (plugin.id !== targetPluginId) return plugin
      return {
        ...plugin,
        models: plugin.models.map(m =>
          m.id === targetModelId ? { ...m, status: optimisticStatus } : m,
        ),
      }
    })
  }
  emit({ ...snapshot, plugins: nextPlugins, busyModels: next })
}

function setControlBusy(key: string, busy: boolean): void {
  const next = new Set(snapshot.busyControls)
  if (busy) next.add(key)
  else next.delete(key)
  emit({ ...snapshot, busyControls: next })
}

export async function startManagedModel(
  pluginId: string,
  modelId: string,
  fetchFn: typeof fetch = fetch,
  options?: { surfaceError?: boolean },
): Promise<ManagedPluginModel | null> {
  const key = `${pluginId}:${modelId}`
  if (snapshot.busyModels.has(key)) return null
  const surfaceError = options?.surfaceError !== false
  if (surfaceError && snapshot.error !== null) clearPluginError()
  setModelBusy(key, true, 'starting')
  try {
    const updated = await startPluginModel(pluginId, modelId, fetchFn)
    await refreshPlugins(fetchFn)
    return updated
  } catch (err) {
    await refreshPlugins(fetchFn)
    if (surfaceError) {
      emit({ ...snapshot, error: formatError(err, 'Failed to start model') })
    }
    return null
  } finally {
    setModelBusy(key, false)
  }
}

export async function stopManagedModel(
  pluginId: string,
  modelId: string,
  fetchFn: typeof fetch = fetch,
  options?: { surfaceError?: boolean },
): Promise<ManagedPluginModel | null> {
  const key = `${pluginId}:${modelId}`
  if (snapshot.busyModels.has(key)) return null
  const surfaceError = options?.surfaceError !== false
  if (surfaceError && snapshot.error !== null) clearPluginError()
  setModelBusy(key, true, 'stopping')
  try {
    const updated = await stopPluginModel(pluginId, modelId, fetchFn)
    await refreshPlugins(fetchFn)
    return updated
  } catch (err) {
    await refreshPlugins(fetchFn)
    if (surfaceError) {
      emit({ ...snapshot, error: formatError(err, 'Failed to stop model') })
    }
    return null
  } finally {
    setModelBusy(key, false)
  }
}

export async function runPluginControl(
  pluginId: string,
  controlId: string,
  value?: boolean | string,
  fetchFn: typeof fetch = fetch,
): Promise<PluginControl | null> {
  const key = `${pluginId}:${controlId}`
  if (snapshot.busyControls.has(key)) return null
  if (snapshot.error !== null) clearPluginError()
  setControlBusy(key, true)
  try {
    const updated = await invokePluginControl(pluginId, controlId, value, fetchFn)
    await refreshPlugins(fetchFn)
    return updated
  } catch (err) {
    emit({ ...snapshot, error: formatError(err, 'Failed to update control') })
    return null
  } finally {
    setControlBusy(key, false)
  }
}

/**
 * Ensure plugin state is loaded and fresh before an explicit user switch.
 * Skips network calls when signed out or once the server has reported plugins disabled;
 * when plugins are enabled, refreshes so models that were transitioning (or changed
 * while no Settings panel was mounted to poll) are never evaluated from stale state.
 */
async function ensurePluginsReady(fetchFn: typeof fetch): Promise<boolean> {
  if (!useAppStore.getState().user) return false
  if (inFlightFetch && fetchFn === fetch) {
    await inFlightFetch
  } else if (!snapshot.loaded || snapshot.enabled) {
    await refreshPlugins(fetchFn)
  }
  return snapshot.enabled
}

/**
 * Explicit user-initiated provider switch hook (never called on book switches).
 * Stops any running managed model belonging to `prev` whose target no longer
 * matches `next`, then auto-starts the stopped managed model matching `next`.
 */
export async function handleExplicitProviderSwitch(
  prev: LLMProvider,
  next: LLMProvider,
  fetchFn: typeof fetch = fetch,
): Promise<void> {
  if (prev === next) return
  if (!(await ensurePluginsReady(fetchFn))) return

  const models = allPluginModels(snapshot.plugins)
  const nextConfig = useAppStore.getState().providerConfigs[next]
  const nextTarget = nextConfig
    ? findManagedPluginModel(models, next, nextConfig.baseUrl, nextConfig.model)
    : undefined

  const toStop = models.filter(m => {
    if (m.provider !== prev || m.status !== 'running') return false
    if (nextTarget && m.pluginId === nextTarget.pluginId && m.id === nextTarget.id) return false
    return true
  })

  let stopFailed = false
  for (const model of toStop) {
    const stopped = await stopManagedModel(model.pluginId, model.id, fetchFn, { surfaceError: false })
    if (stopped === null) stopFailed = true
  }

  if (!stopFailed && nextTarget && nextTarget.status === 'stopped') {
    await startManagedModel(nextTarget.pluginId, nextTarget.id, fetchFn, { surfaceError: false })
  }
}

/**
 * Explicit user-initiated model switch hook (never called on book switches).
 * Stops any running managed model for `provider` that does not match
 * `(provider, baseUrl, nextModel)`, then auto-starts a stopped matching model.
 */
export async function handleExplicitModelSwitch(
  provider: LLMProvider,
  baseUrl: string,
  nextModel: string,
  fetchFn: typeof fetch = fetch,
): Promise<void> {
  if (!(await ensurePluginsReady(fetchFn))) return

  const models = allPluginModels(snapshot.plugins)
  const nextTarget = findManagedPluginModel(models, provider, baseUrl, nextModel)
  const normNextUrl = normalizeLocalUrl(baseUrl)
  const trimmedNextModel = (nextModel || '').trim()

  const toStop = models.filter(m => {
    if (m.provider !== provider || m.status !== 'running') return false
    if (nextTarget && m.pluginId === nextTarget.pluginId && m.id === nextTarget.id) return false
    if (
      normNextUrl &&
      trimmedNextModel &&
      normalizeLocalUrl(m.baseUrl) === normNextUrl &&
      m.model.trim() === trimmedNextModel
    ) {
      return false
    }
    return true
  })

  let stopFailed = false
  for (const model of toStop) {
    const stopped = await stopManagedModel(model.pluginId, model.id, fetchFn, { surfaceError: false })
    if (stopped === null) stopFailed = true
  }

  if (!stopFailed && nextTarget && nextTarget.status === 'stopped') {
    await startManagedModel(nextTarget.pluginId, nextTarget.id, fetchFn, { surfaceError: false })
  }
}

export function usePlugins() {
  const state = useSyncExternalStore(subscribe, getPluginsSnapshot, getPluginsSnapshot)

  useEffect(() => {
    if (!hasInitialFetch && useAppStore.getState().user) {
      void refreshPlugins()
    }
  }, [])

  return {
    ...state,
    refresh: refreshPlugins,
    startModel: startManagedModel,
    stopModel: stopManagedModel,
    invokeControl: runPluginControl,
    clearError: clearPluginError,
  }
}
