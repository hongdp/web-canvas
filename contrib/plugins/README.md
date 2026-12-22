# Web Canvas Model Lifecycle & Control Plugins (Protocol v1)

Web Canvas supports an optional, language-agnostic HTTP plugin protocol for
managing local model lifecycles (loading/unloading VRAM, starting/stopping local
inference servers) and exposing declarative controls (such as LoRA adapter
toggles or runtime mode switches) in the Settings modal.

## Architecture & Security Model

Web Canvas core follows a strict separation of responsibilities:

- **Zero subprocesses in core**: `api_server.py` never spawns shell commands or
  child processes and has no built-in knowledge of local scripts, systemd units,
  Docker containers, or inference-server vendor APIs.
- **Disabled by default**: When `WEB_CANVAS_PLUGIN_URLS` is unset or empty, the
  plugin subsystem is completely off — zero UI elements are rendered and zero
  HTTP calls are made.
- **Loopback-only SSRF guard**: Core only contacts plugin URLs whose scheme is
  `http` or `https` and whose host is `localhost`, `127.0.0.1`, or `::1`. Any
  other entry in `WEB_CANVAS_PLUGIN_URLS` is ignored with a startup warning.
- **Auth, CSRF, and secret isolation**: Every browser-facing `/api/plugins/*`
  route requires an authenticated Web Canvas session, and all `POST` routes are
  protected by CSRF checks. Plugin URLs, Bearer tokens, and raw upstream errors
  are never logged or returned to the browser.
- **Strict sanitization & plain-text UI**: Core validates every plugin response
  against Protocol v1, sanitizes IDs, caps string lengths and collection sizes,
  and renders all labels, descriptions, and badges as plain text (never raw
  HTML).
- **Busy guard on stop**: Before forwarding a `stop` request, core checks both
  active generation jobs and running/queued agent runs targeting that model and
  refuses the stop with HTTP `409 Conflict` if the model is busy.
- **On-demand auto-wake**: Before dispatching a model call, if the configured
  provider/endpoint/model matches a stopped managed model, core automatically
  calls `start` and waits (polling state for up to 180 seconds) while streaming
  start progress to the chat UI.
- **Explicit-switch lifecycle only**: Automatic stop/start on model or provider
  changes runs **only** when the user explicitly switches provider or model in
  Settings or the top header — **never** when switching books.

Plugins can be implemented in any language (Python, Go, Node.js, Rust, shell
wrappers, etc.) as long as they listen on loopback and speak Protocol v1 below.

## Core Configuration

Configure plugins via environment variables on the `api_server.py` process (for
example, `Environment=` or `EnvironmentFile=` in your systemd unit, then restart
the API):

| Variable | Required | Description |
|---|---|---|
| `WEB_CANVAS_PLUGIN_URLS` | Yes (to enable) | Comma-separated list of loopback plugin base URLs (e.g. `http://127.0.0.1:9101,http://127.0.0.1:9102`). Only `localhost`, `127.0.0.1`, and `::1` over `http`/`https` are accepted. |
| `WEB_CANVAS_PLUGIN_TOKEN` | No | Optional shared Bearer token sent to plugins as `Authorization: Bearer <token>`. Never logged or exposed to the browser. |

## Sidecar Plugin HTTP Protocol v1

A plugin sidecar binds to loopback (`127.0.0.1` or `::1`) and serves JSON over
HTTP.

### Authentication

If a token is configured, Web Canvas sends:

```http
Authorization: Bearer <token>
```

Plugins configured with a token should verify the header using a constant-time
comparison and return `401 Unauthorized` on missing or mismatched tokens.

### Endpoints

#### 1. `GET /v1/state`

Returns the plugin's identity, managed models, and declarative controls.

**Response (`200 OK`):**

```json
{
  "protocolVersion": 1,
  "plugin": {
    "id": "local-models",
    "name": "Local Models"
  },
  "models": [
    {
      "id": "example-local",
      "label": "Example Local",
      "provider": "ollama",
      "baseUrl": "http://127.0.0.1:8000/v1",
      "model": "example-model",
      "status": "running",
      "badges": ["64K ctx"]
    }
  ],
  "controls": [
    {
      "id": "adapter-toggle",
      "label": "Adapter",
      "kind": "toggle",
      "value": false,
      "placement": ["header", "settings"],
      "provider": "ollama",
      "modelId": "example-local",
      "disabled": false,
      "description": "Toggle LoRA adapter without restarting the server"
    },
    {
      "id": "preset-select",
      "label": "Preset",
      "kind": "select",
      "value": "balanced",
      "options": [
        { "value": "fast", "label": "Fast" },
        { "value": "balanced", "label": "Balanced" }
      ],
      "placement": ["settings"],
      "provider": "ollama",
      "modelId": "example-local",
      "description": "Select server inference preset"
    },
    {
      "id": "flush-cache",
      "label": "Clear KV Cache",
      "kind": "action",
      "placement": ["settings"],
      "provider": "ollama",
      "modelId": "example-local",
      "description": "Drop cached prompt state on the inference server"
    }
  ]
}
```

**Schema & core bounds:**

- `protocolVersion` (required): integer `1`.
- `plugin` (required):
  - `id`: sanitized identifier. Duplicate IDs across plugins are automatically
    disambiguated by core (`-2`, `-3`, …).
  - `name`: human-readable plugin name (plain text).
- `models` (optional array, max 32 per plugin):
  - `id` (required): sanitized identifier unique within the plugin.
  - `label` (required): display name (capped at 80 chars).
  - `provider` (optional): one of `gemini`, `openai`, `anthropic`, `grok`,
    `ollama`, `runpod`, `moonshot`, `fireworks` (defaults to `ollama`).
  - `baseUrl` (required): provider endpoint URL used to match Web Canvas
    provider config (`localhost` and `127.0.0.1` are normalized as equivalent).
  - `model` (required): model identifier used to match Web Canvas provider
    config.
  - `status` (required): one of `running`, `stopped`, `starting`, `stopping`.
  - `badges` (optional): array of up to 4 short plain-text strings (capped at
    32 chars each).
  - `exclusiveGroup` (optional): string identifier shared by models that cannot
    run simultaneously (e.g. `"gpu0"`). When present, core refuses to start a
    model (HTTP 409) if another running model in the same group has an active or
    queued turn.
- `controls` (optional array, max 32 per plugin):
  - `id` (required): sanitized identifier unique within the plugin.
  - `label` (required): control label (capped at 80 chars).
  - `kind` (required): one of `toggle`, `action`, `select`.
  - `value` (optional): boolean for `toggle`; string matching an option `value`
    for `select`; omitted for `action`.
  - `options` (required for `select`): array of up to 16 `{ "value", "label" }`
    objects (each string capped at 64 chars).
  - `placement` (optional): non-empty subset of `["header", "settings"]`
    (defaults to `["settings"]`). Controls are rendered in the Settings modal
    (`"header"` is accepted for Protocol v1 compatibility and also shown in
    Settings).
  - `provider` (optional): restricts the control to a specific provider tab in
    Settings.
  - `modelId` (optional): ties the control to a specific managed model `id`.
    When that model is not `running`, plugins should set `disabled: true`.
  - `disabled` (optional): boolean.
  - `description` (optional): plain-text helper text shown in Settings (capped
    at 160 chars).

If a plugin is unreachable when Web Canvas queries `GET /api/plugins`, core
degrades gracefully — marking that plugin `reachable: false` with empty model
and control lists — without breaking other configured plugins.

#### 2. `POST /v1/models/{model_id}/start`

Starts or loads the specified model.

**Response (`200 OK`):**

```json
{
  "model": {
    "id": "example-local",
    "label": "Example Local",
    "provider": "ollama",
    "baseUrl": "http://127.0.0.1:8000/v1",
    "model": "example-model",
    "status": "running",
    "badges": ["64K ctx"]
  }
}
```

A plugin may either block until the model is ready and return
`"status": "running"`, or return `"status": "starting"` immediately; during
auto-wake, core polls `GET /v1/state` until the status becomes `"running"`.
Returning a full `/v1/state` payload is also accepted.

#### 3. `POST /v1/models/{model_id}/stop`

Stops or unloads the specified model.

**Response (`200 OK`):**

```json
{
  "model": {
    "id": "example-local",
    "label": "Example Local",
    "provider": "ollama",
    "baseUrl": "http://127.0.0.1:8000/v1",
    "model": "example-model",
    "status": "stopped"
  }
}
```

Returning a full `/v1/state` payload is also accepted.

#### 4. `POST /v1/controls/{control_id}`

Invokes or updates a declarative control.

**Request body (JSON):**

- `toggle`: `{ "value": true }` or `{ "value": false }`
- `select`: `{ "value": "balanced" }`
- `action`: `{}` (or omitted)

**Response (`200 OK`):**

```json
{
  "control": {
    "id": "adapter-toggle",
    "label": "Adapter",
    "kind": "toggle",
    "value": true,
    "placement": ["header", "settings"],
    "provider": "ollama",
    "modelId": "example-local",
    "disabled": false,
    "description": "Toggle LoRA adapter without restarting the server"
  }
}
```

Return `409 Conflict` if a model-scoped control cannot be invoked while its
target model is stopped. Returning a full `/v1/state` payload is also accepted.

## Shipped Reference Plugins

Two reference plugins ship in `contrib/plugins/`. Both use the **Python 3
standard library only** (zero extra packages) and bind strictly to loopback.

### 1. `contrib/plugins/ollama_vram.py` — Stock Ollama VRAM Manager

Manages models already installed in a local Ollama instance with no shell
scripts or config file required:

- Discovers installed models via `GET /api/tags` and currently loaded VRAM
  models via `GET /api/ps` (reporting a VRAM usage badge when loaded).
- **Start**: calls `POST /api/generate` with `keep_alive` (default `30m`) to
  load the model into VRAM.
- **Stop**: calls `POST /api/generate` with `keep_alive: 0` to unload the model
  from VRAM immediately.
- **Declarative control**: exposes an `Unload VRAM` (`unload-all`) action in
  Settings to unload all currently loaded Ollama models.

```bash
WEB_CANVAS_PLUGIN_TOKEN="replace-with-random-token" \
python3 contrib/plugins/ollama_vram.py \
  --port 9101 \
  --ollama-url http://127.0.0.1:11434 \
  --keep-alive 30m \
  --token-env WEB_CANVAS_PLUGIN_TOKEN
```

### 2. `contrib/plugins/shell_models.py` — Config-Driven Local Server Manager

Manages arbitrary local inference servers (llama.cpp, vLLM, systemd units,
Docker containers, etc.) from a hot-reloaded JSON config file:

- **`exclusiveGroup`** (optional): when set (e.g. `"gpu0"`), starting a model
  automatically stops any other running model in the same group first. Omit it
  on multi-GPU machines where models can run concurrently.
- **`contextWindowFromModelsEndpoint`** (default `true`): queries the server's
  OpenAI-compatible `/v1/models` endpoint for `meta.n_ctx` and surfaces a
  context-window badge (e.g. `64K ctx`).
- **Declarative `http` controls**: probe and mutate loopback HTTP endpoints on a
  running inference server (for example, toggling a LoRA adapter without
  restarting). Supports `toggle` (`bodyOn` / `bodyOff`, dotted-path probe with
  `truthyAbove` or `equals`), `action` (`body`), and `select` (`bodies`).
- **Declarative `exec` controls**: run absolute-path executables directly
  (`shell=False`) for `toggle` (`probe` / `on` / `off`), `action` (`run`), or
  `select` (`probe` / `commands`).
- **Safety rules**: all URLs in the config must be loopback-only; all command
  arrays must begin with an absolute path to an existing file; script paths and
  raw subprocess stderr are logged locally and never returned over HTTP.

```bash
WEB_CANVAS_PLUGIN_TOKEN="replace-with-random-token" \
python3 contrib/plugins/shell_models.py \
  --config /path/to/plugins.json \
  --port 9101 \
  --token-env WEB_CANVAS_PLUGIN_TOKEN
```

#### Example `plugins.json`

```json
{
  "plugin": {
    "id": "local-models",
    "name": "Local Models"
  },
  "models": [
    {
      "id": "example-local",
      "label": "Example Local",
      "provider": "ollama",
      "baseUrl": "http://127.0.0.1:8000/v1",
      "healthUrl": "http://127.0.0.1:8000/v1/models",
      "model": "example-model",
      "start": ["/path/to/start-model.sh"],
      "stop": ["/path/to/stop-model.sh"],
      "exclusiveGroup": "gpu0",
      "contextWindowFromModelsEndpoint": true,
      "startTimeoutSeconds": 180,
      "stopTimeoutSeconds": 30
    }
  ],
  "controls": [
    {
      "id": "adapter-toggle",
      "label": "Adapter",
      "kind": "toggle",
      "placement": ["header", "settings"],
      "provider": "ollama",
      "modelId": "example-local",
      "description": "Toggle LoRA adapter without restarting",
      "driver": {
        "type": "http",
        "probe": {
          "url": "http://127.0.0.1:8000/lora-adapters",
          "path": "0.scale",
          "truthyAbove": 0
        },
        "apply": {
          "method": "POST",
          "url": "http://127.0.0.1:8000/lora-adapters",
          "bodyOn": [{ "id": 0, "scale": 1.0 }],
          "bodyOff": [{ "id": 0, "scale": 0.0 }]
        }
      }
    },
    {
      "id": "mode-toggle",
      "label": "Draft Mode",
      "kind": "toggle",
      "placement": ["settings"],
      "provider": "ollama",
      "driver": {
        "type": "exec",
        "probe": ["/path/to/mode-status.sh"],
        "on": ["/path/to/mode-on.sh"],
        "off": ["/path/to/mode-off.sh"]
      }
    }
  ]
}
```

## Running Alongside Web Canvas with systemd

Store the shared token in a mode-`0600` environment file (for example
`~/.config/web-canvas/plugin.env`):

```ini
WEB_CANVAS_PLUGIN_TOKEN=replace-with-a-long-random-token
```

Create a user unit `~/.config/systemd/user/web-canvas-plugin.service`:

```ini
[Unit]
Description=Web Canvas Model Plugin Sidecar
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/web_canvas
EnvironmentFile=%h/.config/web-canvas/plugin.env
ExecStart=/usr/bin/python3 contrib/plugins/ollama_vram.py \
  --port 9101 \
  --ollama-url http://127.0.0.1:11434 \
  --keep-alive 30m \
  --token-env WEB_CANVAS_PLUGIN_TOKEN
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
```

Then add `WEB_CANVAS_PLUGIN_URLS` and the same `EnvironmentFile=` to
`~/.config/systemd/user/web-canvas.service`:

```ini
Environment=WEB_CANVAS_PLUGIN_URLS=http://127.0.0.1:9101
EnvironmentFile=%h/.config/web-canvas/plugin.env
```

Reload and start both services:

```bash
systemctl --user daemon-reload
systemctl --user enable --now web-canvas-plugin
systemctl --user restart web-canvas
```
