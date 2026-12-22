/**
 * Declarative UI controls for HTTP plugins:
 * - `PluginHeaderBar`: compact status/toggle pill bar (retained for standalone use; not mounted in ChatPanel).
 * - `PluginSettingsPanel`: managed models and controls rendered inside SettingsModal.
 *
 * All plugin-supplied strings are rendered strictly as React text nodes (never HTML).
 * Both components return `null` when plugins are disabled or nothing applies.
 */
import React, { memo } from 'react'
import { AlertCircle, X } from 'lucide-react'
import { useShallow } from 'zustand/react/shallow'
import type { LLMProvider } from '../types/llm'
import { useAppStore } from '../store/useAppStore'
import { useTranslation } from '../i18n'
import {
  allPluginControls,
  allPluginModels,
  findManagedPluginModel,
  normalizeLocalUrl,
  type ManagedPluginModel,
  type PluginControl,
  type PluginModelStatus,
} from '../services/plugins'
import {
  handleExplicitModelSwitch,
  handleExplicitProviderSwitch,
  usePlugins,
} from '../hooks/usePlugins'

function modelKey(pluginId: string, modelId: string): string {
  return `${pluginId}:${modelId}`
}

function controlKey(pluginId: string, controlId: string): string {
  return `${pluginId}:${controlId}`
}

function isTransitioning(status: PluginModelStatus): boolean {
  return status === 'starting' || status === 'stopping'
}

function statusLabel(
  status: PluginModelStatus,
  pluginsT: ReturnType<typeof useTranslation>['t']['plugins'],
): string {
  switch (status) {
    case 'running':
      return pluginsT.statusRunning
    case 'stopped':
      return pluginsT.statusStopped
    case 'starting':
      return pluginsT.statusStarting
    case 'stopping':
      return pluginsT.statusStopping
  }
}

function filterHeaderControls(
  controls: readonly PluginControl[],
  models: readonly ManagedPluginModel[],
  activeProvider: LLMProvider,
  selectedModel: ManagedPluginModel | undefined,
): PluginControl[] {
  return controls.filter(control => {
    if (!control.placement.includes('header')) return false
    if (control.modelId) {
      const linked = models.find(m => m.pluginId === control.pluginId && m.id === control.modelId)
      if (!linked) return false
      const isSelected = selectedModel?.pluginId === linked.pluginId && selectedModel?.id === linked.id
      return linked.status === 'running' || isSelected
    }
    if (control.provider) {
      if (control.provider === activeProvider) return true
      return models.some(m => m.provider === control.provider && m.status === 'running')
    }
    return true
  })
}

const PluginHeaderBarImpl: React.FC = () => {
  const { t } = useTranslation()
  const { enabled, plugins, busyModels, busyControls, error, startModel, stopModel, invokeControl, clearError } = usePlugins()
  const { activeProvider, activeConfig } = useAppStore(useShallow(s => ({
    activeProvider: s.activeProvider,
    activeConfig: s.providerConfigs[s.activeProvider],
  })))

  if (!enabled) return null

  const models = allPluginModels(plugins)
  const controls = allPluginControls(plugins)
  const selectedModel = activeConfig
    ? findManagedPluginModel(models, activeProvider, activeConfig.baseUrl, activeConfig.model)
    : undefined

  const pillModel =
    selectedModel ??
    models.find(m => m.status === 'running' || m.status === 'starting' || m.status === 'stopping')

  const headerControls = filterHeaderControls(controls, models, activeProvider, selectedModel)

  if (!pillModel && headerControls.length === 0) return null

  const pillBusy = pillModel ? busyModels.has(modelKey(pillModel.pluginId, pillModel.id)) : false
  const pillDisabled = pillModel ? pillBusy || isTransitioning(pillModel.status) : false

  const handleModelToggle = () => {
    if (!pillModel || pillDisabled) return
    if (pillModel.status === 'running') {
      void stopModel(pillModel.pluginId, pillModel.id)
    } else if (pillModel.status === 'stopped') {
      void startModel(pillModel.pluginId, pillModel.id)
    }
  }

  return (
    <div className="plugin-header-bar">
      {pillModel && (
        <button
          type="button"
          className={`plugin-pill plugin-model-pill status-${pillModel.status}`}
          aria-pressed={pillModel.status === 'running'}
          disabled={pillDisabled}
          title={
            pillModel.status === 'running'
              ? t.plugins.clickToStop(pillModel.label)
              : pillModel.status === 'stopped'
              ? t.plugins.clickToStart(pillModel.label)
              : `${pillModel.label}: ${statusLabel(pillModel.status, t.plugins)}`
          }
          onClick={handleModelToggle}
        >
          <span className={`plugin-dot status-${pillModel.status}`} aria-hidden="true" />
          <span className="plugin-pill-label">{pillModel.label}</span>
        </button>
      )}

      {headerControls.map(control => {
        const key = controlKey(control.pluginId, control.id)
        const disabled = Boolean(control.disabled) || busyControls.has(key)

        if (control.kind === 'toggle') {
          const isOn = control.value === true
          return (
            <button
              key={key}
              type="button"
              className={`plugin-pill plugin-control-toggle ${isOn ? 'on' : 'off'}`}
              aria-pressed={isOn}
              disabled={disabled}
              title={control.description || control.label}
              onClick={() => { void invokeControl(control.pluginId, control.id, !isOn) }}
            >
              <span className={`plugin-dot ${isOn ? 'status-running' : 'status-stopped'}`} aria-hidden="true" />
              <span className="plugin-pill-label">{control.label}</span>
            </button>
          )
        }

        if (control.kind === 'select') {
          const options = control.options ?? []
          const currentVal = typeof control.value === 'string' && options.some(o => o.value === control.value)
            ? control.value
            : ''
          return (
            <select
              key={key}
              className="plugin-header-select"
              aria-label={control.label}
              title={control.description || control.label}
              value={currentVal}
              disabled={disabled}
              onChange={(e) => {
                if (e.target.value) void invokeControl(control.pluginId, control.id, e.target.value)
              }}
            >
              {currentVal === '' && <option value="" disabled hidden />}
              {options.map(opt => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          )
        }

        return (
          <button
            key={key}
            type="button"
            className="plugin-pill plugin-control-action"
            disabled={disabled}
            title={control.description || control.label}
            onClick={() => { void invokeControl(control.pluginId, control.id) }}
          >
            <span className="plugin-pill-label">{control.label}</span>
          </button>
        )
      })}

      {error && (
        <button
          type="button"
          role="alert"
          className="plugin-header-error"
          title={error}
          aria-label={t.plugins.dismissError}
          onClick={clearError}
        >
          <AlertCircle size={13} aria-hidden="true" />
        </button>
      )}
    </div>
  )
}

export const PluginHeaderBar = memo(PluginHeaderBarImpl)

interface PluginSettingsPanelProps {
  provider: LLMProvider
}

const PluginSettingsPanelImpl: React.FC<PluginSettingsPanelProps> = ({ provider }) => {
  const { t } = useTranslation()
  const { enabled, plugins, busyModels, busyControls, error, startModel, stopModel, invokeControl, clearError } = usePlugins()
  const { activeProvider, providerConfig, setProvider, updateProviderConfig } = useAppStore(useShallow(s => ({
    activeProvider: s.activeProvider,
    providerConfig: s.providerConfigs[provider],
    setProvider: s.setProvider,
    updateProviderConfig: s.updateProviderConfig,
  })))

  if (!enabled) return null

  const models = allPluginModels(plugins)
  const controls = allPluginControls(plugins)
  const providerModels = models.filter(m => m.provider === provider)
  const providerControls = controls.filter(c => {
    if (!c.placement.includes('settings') && !c.placement.includes('header')) return false
    if (c.provider) return c.provider === provider
    return providerModels.length > 0
  })
  const offlinePlugins = plugins.filter(p => !p.reachable)

  if (providerModels.length === 0 && providerControls.length === 0 && offlinePlugins.length === 0) {
    return null
  }

  const normCurrentUrl = normalizeLocalUrl(providerConfig?.baseUrl || '')
  const trimmedCurrentModel = (providerConfig?.model || '').trim()

  const isModelSelected = (model: ManagedPluginModel): boolean =>
    activeProvider === model.provider &&
    normCurrentUrl === normalizeLocalUrl(model.baseUrl) &&
    trimmedCurrentModel === model.model.trim()

  const handleUseModel = (model: ManagedPluginModel) => {
    const prev = activeProvider
    const patch: { baseUrl?: string; model?: string } = {}
    if (model.baseUrl.trim()) patch.baseUrl = model.baseUrl
    if (model.model.trim()) patch.model = model.model
    if (patch.baseUrl !== undefined || patch.model !== undefined) {
      updateProviderConfig(model.provider, patch)
    }
    const effectiveBaseUrl = patch.baseUrl ?? providerConfig?.baseUrl ?? ''
    const effectiveModel = patch.model ?? providerConfig?.model ?? ''
    if (prev !== model.provider) {
      setProvider(model.provider)
      void handleExplicitProviderSwitch(prev, model.provider)
    } else {
      void handleExplicitModelSwitch(model.provider, effectiveBaseUrl, effectiveModel)
    }
  }

  return (
    <div className="plugin-settings-panel">
      <div className="plugin-settings-header">{t.plugins.sectionTitle}</div>

      {error && (
        <div className="plugin-settings-error" role="alert">
          <div className="plugin-settings-error-main">
            <AlertCircle size={14} aria-hidden="true" />
            <span>{error}</span>
          </div>
          <button
            type="button"
            className="btn-icon plugin-error-dismiss"
            aria-label={t.plugins.dismissError}
            title={t.plugins.dismissError}
            onClick={clearError}
          >
            <X size={13} aria-hidden="true" />
          </button>
        </div>
      )}

      {providerModels.length > 0 && (
        <div className="plugin-settings-list">
          {providerModels.map(model => {
            const key = modelKey(model.pluginId, model.id)
            const busy = busyModels.has(key) || isTransitioning(model.status)
            const selected = isModelSelected(model)
            const showUseButton = providerModels.length > 1 || !selected

            return (
              <div key={key} className="plugin-model-row">
                <div className="plugin-model-info">
                  <div className="plugin-model-title">
                    <span className={`plugin-dot status-${model.status}`} aria-hidden="true" />
                    <span className="plugin-model-label">{model.label}</span>
                  </div>
                  <div className="plugin-model-meta">
                    <span className={`plugin-model-status status-${model.status}`}>
                      {statusLabel(model.status, t.plugins)}
                    </span>
                    {(model.badges ?? []).map((badge, index) => (
                      <span key={`${key}:badge:${index}`} className="plugin-badge">
                        {badge}
                      </span>
                    ))}
                  </div>
                </div>

                <div className="plugin-model-actions">
                  {showUseButton && (
                    <button
                      type="button"
                      className="plugin-btn"
                      disabled={selected}
                      onClick={() => handleUseModel(model)}
                    >
                      {selected ? t.plugins.inUse : t.plugins.use}
                    </button>
                  )}
                  <button
                    type="button"
                    className={`plugin-btn ${model.status === 'running' ? 'plugin-btn-stop' : 'plugin-btn-start'}`}
                    disabled={busy}
                    onClick={() => {
                      if (model.status === 'running') {
                        void stopModel(model.pluginId, model.id)
                      } else if (model.status === 'stopped') {
                        void startModel(model.pluginId, model.id)
                      }
                    }}
                  >
                    {model.status === 'running'
                      ? t.plugins.stop
                      : model.status === 'stopped'
                      ? t.plugins.start
                      : statusLabel(model.status, t.plugins)}
                  </button>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {providerControls.length > 0 && (
        <div className="plugin-settings-controls">
          {providerControls.map(control => {
            const key = controlKey(control.pluginId, control.id)
            const disabled = Boolean(control.disabled) || busyControls.has(key)

            return (
              <div key={key} className="plugin-control-row">
                <div className="plugin-control-info">
                  <span className="plugin-control-label">{control.label}</span>
                  {control.description && (
                    <span className="plugin-control-desc">{control.description}</span>
                  )}
                </div>

                <div className="plugin-control-input">
                  {control.kind === 'toggle' && (
                    <button
                      type="button"
                      role="switch"
                      aria-checked={control.value === true}
                      className={`plugin-switch ${control.value === true ? 'on' : 'off'}`}
                      disabled={disabled}
                      onClick={() => { void invokeControl(control.pluginId, control.id, !(control.value === true)) }}
                    >
                      <span className={`plugin-dot ${control.value === true ? 'status-running' : 'status-stopped'}`} aria-hidden="true" />
                      <span>{control.value === true ? t.plugins.on : t.plugins.off}</span>
                    </button>
                  )}

                  {control.kind === 'action' && (
                    <button
                      type="button"
                      className="plugin-btn"
                      disabled={disabled}
                      onClick={() => { void invokeControl(control.pluginId, control.id) }}
                    >
                      {control.label}
                    </button>
                  )}

                  {control.kind === 'select' && (() => {
                    const options = control.options ?? []
                    const currentVal = typeof control.value === 'string' && options.some(o => o.value === control.value)
                      ? control.value
                      : ''
                    return (
                      <select
                        className="select-styled plugin-settings-select"
                        aria-label={control.label}
                        value={currentVal}
                        disabled={disabled}
                        onChange={(e) => {
                          if (e.target.value) void invokeControl(control.pluginId, control.id, e.target.value)
                        }}
                      >
                        {currentVal === '' && <option value="" disabled hidden />}
                        {options.map(opt => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    )
                  })()}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {offlinePlugins.length > 0 && (
        <div className="plugin-offline-notice">
          {t.plugins.offlineNotice(offlinePlugins.map(p => p.name || p.id).join(', '))}
        </div>
      )}
    </div>
  )
}

export const PluginSettingsPanel = memo(PluginSettingsPanelImpl)
