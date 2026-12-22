"""HTTP Model Lifecycle & Declarative Control Plugin bridge (Protocol v1).

This module talks strictly to operator-configured loopback HTTP plugin sidecars
via `httpx`. Web Canvas core executes ZERO subprocesses and knows nothing about
local scripts, systemd units, Docker containers, or vendor-specific inference
server control APIs.

Configuration (environment variables):
- `WEB_CANVAS_PLUGIN_URLS`: comma-separated loopback URLs
  (e.g. `http://127.0.0.1:9101`). Only `http`/`https` URLs pointing to
  `localhost`, `127.0.0.1`, or `::1` are accepted (SSRF guard). When unset or
  empty, plugins are disabled with zero network traffic.
- `WEB_CANVAS_PLUGIN_TOKEN`: optional shared Bearer token sent via
  `Authorization: Bearer <token>`. Never logged or returned in API responses.

Exposes:
- `router` — APIRouter for `/api/plugins*` (all routes require session auth;
  POST routes are protected by `server_auth.csrf_middleware`).
- `is_configured()` — whether any valid loopback plugin URL is configured.
- `normalize_local_url(url)` — canonicalizes `localhost` == `127.0.0.1`.
- `targets_match(...)` — shared target matching helper.
- `is_target_busy(model)` — checks active `GenerationJob`s and SQLite `runs`.
- `ensure_started_for_config(provider, config, on_wait=..., check_abort=...)`
  — auto-wake hook called by `server_generation._dispatch_with_retries`.
"""

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

import httpx
from fastapi import APIRouter, HTTPException, Request

from server_auth import get_authenticated_username
from server_config import sanitize_id
from server_db import get_db

logger = logging.getLogger("web_canvas.plugins")

router = APIRouter()

# ── Limits & allowlists ──────────────────────────────────────────────────────

PROTOCOL_VERSION = 1

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

ALLOWED_MODEL_STATUSES = frozenset({"running", "stopped", "starting", "stopping"})
ALLOWED_PROVIDERS = frozenset({
    "gemini",
    "openai",
    "anthropic",
    "grok",
    "ollama",
    "runpod",
    "moonshot",
    "fireworks",
})
ALLOWED_CONTROL_KINDS = frozenset({"toggle", "action", "select"})
ALLOWED_CONTROL_PLACEMENTS = frozenset({"header", "settings"})

MAX_ID_LEN = 128
MAX_LABEL_LEN = 80
MAX_DESCRIPTION_LEN = 160
MAX_BADGES = 4
MAX_BADGE_LEN = 32
MAX_MODELS_PER_PLUGIN = 32
MAX_CONTROLS_PER_PLUGIN = 32
MAX_SELECT_OPTIONS = 16
MAX_OPTION_LEN = 64
MAX_BASE_URL_LEN = 256
MAX_MODEL_NAME_LEN = 160

STATE_TIMEOUT_SECONDS = 5.0
MUTATION_TIMEOUT_SECONDS = 180.0
START_TIMEOUT_SECONDS = 180.0
POLL_INTERVAL_SECONDS = 2.0
WAIT_EMIT_INTERVAL_SECONDS = 3.0
ABORT_CHECK_SLICE_SECONDS = 0.5

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Per-event-loop locks keyed by plugin_id so concurrent auto-wake / start calls
# on the same plugin serialize cleanly without leaking locks across pytest loops.
_loop_locks: "WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = WeakKeyDictionary()

# In-flight model lifecycle transitions tracked by core: (plugin_id, model_id) -> "starting" | "stopping"
_inflight_transitions: Dict[Tuple[str, str], str] = {}


def _get_plugin_lock(plugin_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _loop_locks.get(loop)
    if per_loop is None:
        per_loop = {}
        _loop_locks[loop] = per_loop
    lock = per_loop.get(plugin_id)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[plugin_id] = lock
    return lock


# ── Configuration & URL helpers ──────────────────────────────────────────────

def _validate_loopback_plugin_url(raw: str) -> Optional[str]:
    """Validate that `raw` is a loopback http/https URL (SSRF guard)."""
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        parsed = urlparse(candidate)
        _ = parsed.port  # raises ValueError on invalid port
    except ValueError:
        logger.warning("Skipping invalid plugin URL in WEB_CANVAS_PLUGIN_URLS")
        return None

    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
        logger.warning("Skipping non-loopback or unsupported plugin URL in WEB_CANVAS_PLUGIN_URLS")
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        logger.warning("Skipping plugin URL with credentials, query, or fragment in WEB_CANVAS_PLUGIN_URLS")
        return None

    host_part = f"[{host}]" if ":" in host else host
    netloc = f"{host_part}:{parsed.port}" if parsed.port is not None else host_part
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def configured_plugin_urls() -> List[str]:
    """Return validated, deduplicated loopback plugin URLs from WEB_CANVAS_PLUGIN_URLS."""
    raw = os.environ.get("WEB_CANVAS_PLUGIN_URLS", "")
    if not raw or not raw.strip():
        return []
    urls: List[str] = []
    seen = set()
    for part in raw.split(","):
        if not part.strip():
            continue
        validated = _validate_loopback_plugin_url(part)
        if validated and validated not in seen:
            seen.add(validated)
            urls.append(validated)
    return urls


def is_configured() -> bool:
    """Whether at least one valid loopback plugin URL is configured."""
    return bool(configured_plugin_urls())


def _auth_headers() -> Dict[str, str]:
    token = os.environ.get("WEB_CANVAS_PLUGIN_TOKEN", "").strip()
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def normalize_local_url(url: str) -> str:
    """Canonicalize a URL for target matching, treating `localhost` == `127.0.0.1`."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return raw.rstrip("/").lower()
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return raw.rstrip("/").lower()
    if host == "localhost":
        host = "127.0.0.1"
    host_part = f"[{host}]" if ":" in host else host
    default_port = 80 if scheme == "http" else 443 if scheme == "https" else None
    netloc = f"{host_part}:{port}" if (port is not None and port != default_port) else host_part
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def targets_match(
    managed_provider: str,
    managed_norm_url: str,
    managed_model: str,
    target_provider: Optional[str],
    target_norm_url: str,
    target_model: Optional[str],
) -> bool:
    """Whether an active generation/run target refers to the managed model."""
    m_prov = (managed_provider or "").strip().lower()
    t_prov = (target_provider or "").strip().lower()
    if not m_prov or t_prov != m_prov:
        return False

    m_url = managed_norm_url or ""
    t_url = target_norm_url or ""
    m_mod = (managed_model or "").strip()
    t_mod = (target_model or "").strip()

    if m_url and t_url:
        if t_url != m_url:
            return False
        if m_mod and t_mod:
            return t_mod == m_mod
        return True

    if m_mod and t_mod:
        return t_mod == m_mod

    return False


# ── Strict sanitization helpers ──────────────────────────────────────────────

def _clean_text(value: Any, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", value).strip()
    return cleaned[:max_len]


def _validate_strict_id(value: Any, label: str = "id") -> Optional[str]:
    """Validate an ID strictly with `sanitize_id`, rejecting modified/unsafe values."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > MAX_ID_LEN:
        return None
    try:
        safe = sanitize_id(raw, label)
    except HTTPException:
        return None
    if safe != raw:
        return None
    return safe


def _sanitize_route_id(value: str, label: str) -> str:
    safe = _validate_strict_id(value, label)
    if safe is None:
        raise HTTPException(status_code=400, detail=f"Invalid {label} pattern.")
    return safe


def _sanitize_plugin_id(value: Any, fallback_index: int) -> str:
    fallback = f"plugin-{fallback_index}"
    if not isinstance(value, str) or not value.strip():
        return fallback
    raw = value.strip()[:MAX_ID_LEN]
    if "/" in raw or "\\" in raw or ".." in raw:
        return fallback
    try:
        safe = sanitize_id(raw, "pluginId")
    except HTTPException:
        return fallback
    return safe[:MAX_ID_LEN] or fallback


def _sanitize_base_url(value: Any) -> str:
    text = _clean_text(value, MAX_BASE_URL_LEN)
    if not text:
        return ""
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.hostname:
        return ""
    return text


def _sanitize_model(raw: Any, plugin_id: str) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    model_id = _validate_strict_id(raw.get("id"), "modelId")
    if not model_id:
        return None

    label = _clean_text(raw.get("label"), MAX_LABEL_LEN) or model_id[:MAX_LABEL_LEN]
    raw_provider = _clean_text(raw.get("provider"), 32).lower()
    provider = raw_provider if raw_provider in ALLOWED_PROVIDERS else "ollama"
    base_url = _sanitize_base_url(raw.get("baseUrl"))
    model_name = _clean_text(raw.get("model"), MAX_MODEL_NAME_LEN)
    raw_status = _clean_text(raw.get("status"), 32).lower()
    status = raw_status if raw_status in ALLOWED_MODEL_STATUSES else "stopped"

    entry: Dict[str, Any] = {
        "pluginId": plugin_id,
        "id": model_id,
        "label": label,
        "provider": provider,
        "baseUrl": base_url,
        "model": model_name,
        "status": status,
    }

    raw_badges = raw.get("badges")
    if isinstance(raw_badges, list):
        badges: List[str] = []
        for item in raw_badges:
            if len(badges) >= MAX_BADGES:
                break
            badge = _clean_text(item, MAX_BADGE_LEN)
            if badge:
                badges.append(badge)
        if badges:
            entry["badges"] = badges

    raw_group = _clean_text(raw.get("exclusiveGroup"), MAX_OPTION_LEN)
    if raw_group:
        entry["exclusiveGroup"] = raw_group

    return entry


def _sanitize_control(raw: Any, plugin_id: str) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    control_id = _validate_strict_id(raw.get("id"), "controlId")
    if not control_id:
        return None

    kind = _clean_text(raw.get("kind"), 32).lower()
    if kind not in ALLOWED_CONTROL_KINDS:
        return None

    label = _clean_text(raw.get("label"), MAX_LABEL_LEN) or control_id[:MAX_LABEL_LEN]

    placement: List[str] = []
    raw_placement = raw.get("placement")
    if isinstance(raw_placement, list):
        for item in raw_placement:
            p = _clean_text(item, 32).lower()
            if p in ALLOWED_CONTROL_PLACEMENTS and p not in placement:
                placement.append(p)
    if not placement:
        placement = ["settings"]

    entry: Dict[str, Any] = {
        "pluginId": plugin_id,
        "id": control_id,
        "label": label,
        "kind": kind,
        "placement": placement,
    }

    if kind == "toggle":
        raw_val = raw.get("value")
        entry["value"] = raw_val if isinstance(raw_val, bool) else False
    elif kind == "select":
        options: List[Dict[str, str]] = []
        seen_values = set()
        raw_options = raw.get("options")
        if isinstance(raw_options, list):
            for opt in raw_options:
                if len(options) >= MAX_SELECT_OPTIONS:
                    break
                if not isinstance(opt, dict):
                    continue
                opt_val = _clean_text(opt.get("value"), MAX_OPTION_LEN)
                if not opt_val or opt_val in seen_values:
                    continue
                seen_values.add(opt_val)
                opt_label = _clean_text(opt.get("label"), MAX_OPTION_LEN) or opt_val
                options.append({"value": opt_val, "label": opt_label})
        entry["options"] = options
        raw_val = _clean_text(raw.get("value"), MAX_OPTION_LEN)
        if raw_val and raw_val in seen_values:
            entry["value"] = raw_val

    raw_provider = _clean_text(raw.get("provider"), 32).lower()
    if raw_provider in ALLOWED_PROVIDERS:
        entry["provider"] = raw_provider

    model_id = _validate_strict_id(raw.get("modelId"), "modelId")
    if model_id:
        entry["modelId"] = model_id

    if isinstance(raw.get("disabled"), bool):
        entry["disabled"] = raw["disabled"]

    description = _clean_text(raw.get("description"), MAX_DESCRIPTION_LEN)
    if description:
        entry["description"] = description

    return entry


def _is_valid_protocol_version(value: Any) -> bool:
    return not isinstance(value, bool) and value == PROTOCOL_VERSION


def _sanitize_state_payload(data: Any, plugin_id: str, fallback_name: str) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict) or not _is_valid_protocol_version(data.get("protocolVersion")):
        return None
    plugin_meta = data.get("plugin") if isinstance(data.get("plugin"), dict) else {}
    name = _clean_text(plugin_meta.get("name"), MAX_LABEL_LEN) or fallback_name

    models: List[Dict[str, Any]] = []
    seen_models = set()
    raw_models = data.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if len(models) >= MAX_MODELS_PER_PLUGIN:
                break
            sanitized = _sanitize_model(item, plugin_id)
            if sanitized and sanitized["id"] not in seen_models:
                seen_models.add(sanitized["id"])
                models.append(sanitized)

    controls: List[Dict[str, Any]] = []
    seen_controls = set()
    raw_controls = data.get("controls")
    if isinstance(raw_controls, list):
        for item in raw_controls:
            if len(controls) >= MAX_CONTROLS_PER_PLUGIN:
                break
            sanitized = _sanitize_control(item, plugin_id)
            if sanitized and sanitized["id"] not in seen_controls:
                seen_controls.add(sanitized["id"])
                controls.append(sanitized)

    return {
        "id": plugin_id,
        "name": name,
        "reachable": True,
        "models": models,
        "controls": controls,
    }


def _apply_inflight_overlay(plugin_state: Dict[str, Any]) -> Dict[str, Any]:
    plugin_id = plugin_state["id"]
    for model in plugin_state.get("models") or []:
        transition = _inflight_transitions.get((plugin_id, model["id"]))
        if transition == "starting" and model["status"] == "stopped":
            model["status"] = "starting"
        elif transition == "stopping" and model["status"] == "running":
            model["status"] = "stopping"
    return plugin_state


# ── Upstream HTTP client helpers ─────────────────────────────────────────────

def _http_client(timeout: float) -> httpx.AsyncClient:
    # follow_redirects=False prevents a plugin from redirecting core to non-loopback targets.
    # trust_env=False prevents HTTP_PROXY/HTTPS_PROXY from routing loopback requests (and Bearer
    # tokens) off-host.
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)


async def _fetch_raw_state(plugin_url: str) -> Optional[Dict[str, Any]]:
    try:
        async with _http_client(STATE_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{plugin_url}/v1/state", headers=_auth_headers())
        if response.status_code != 200:
            logger.warning("Plugin state request returned HTTP %d", response.status_code)
            return None
        payload = response.json()
        if not isinstance(payload, dict) or not _is_valid_protocol_version(payload.get("protocolVersion")):
            logger.warning("Plugin state response had invalid protocolVersion")
            return None
        return payload
    except Exception:
        logger.warning("Plugin state request failed (unreachable or invalid JSON)")
        return None


async def _fetch_all_plugins() -> List[Tuple[str, Dict[str, Any]]]:
    """Fetch and sanitize state for every configured plugin in deterministic order."""
    urls = configured_plugin_urls()
    if not urls:
        return []

    raw_states = await asyncio.gather(*(_fetch_raw_state(url) for url in urls))

    results: List[Tuple[str, Dict[str, Any]]] = []
    used_ids = set()

    for idx, (url, raw) in enumerate(zip(urls, raw_states), start=1):
        fallback_name = f"Plugin {idx}"
        if raw is not None:
            plugin_meta = raw.get("plugin") if isinstance(raw.get("plugin"), dict) else {}
            base_id = _sanitize_plugin_id(plugin_meta.get("id"), idx)
        else:
            base_id = f"plugin-{idx}"

        plugin_id = base_id
        suffix = 2
        while plugin_id in used_ids:
            suffix_str = f"-{suffix}"
            plugin_id = f"{base_id[: MAX_ID_LEN - len(suffix_str)]}{suffix_str}"
            suffix += 1
        used_ids.add(plugin_id)

        if raw is None:
            state: Dict[str, Any] = {
                "id": plugin_id,
                "name": fallback_name,
                "reachable": False,
                "models": [],
                "controls": [],
            }
        else:
            parsed = _sanitize_state_payload(raw, plugin_id, fallback_name)
            if parsed is None:
                state = {
                    "id": plugin_id,
                    "name": fallback_name,
                    "reachable": False,
                    "models": [],
                    "controls": [],
                }
            else:
                state = _apply_inflight_overlay(parsed)

        results.append((url, state))

    return results


async def _resolve_plugin(plugin_id: str) -> Tuple[str, Dict[str, Any]]:
    plugins = await _fetch_all_plugins()
    for url, state in plugins:
        if state["id"] == plugin_id:
            if not state["reachable"]:
                raise HTTPException(status_code=503, detail="Plugin is unavailable.")
            return url, state
    raise HTTPException(status_code=404, detail="Plugin not found.")


def _extract_model_from_response(
    payload: Any,
    plugin_id: str,
    model_id: str,
) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("model"), dict):
        sanitized = _sanitize_model(payload["model"], plugin_id)
        if sanitized and sanitized["id"] == model_id:
            return sanitized
    if isinstance(payload.get("models"), list):
        for item in payload["models"][:MAX_MODELS_PER_PLUGIN]:
            sanitized = _sanitize_model(item, plugin_id)
            if sanitized and sanitized["id"] == model_id:
                return sanitized
    return None


def _extract_control_from_response(
    payload: Any,
    plugin_id: str,
    control_id: str,
) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("control"), dict):
        sanitized = _sanitize_control(payload["control"], plugin_id)
        if sanitized and sanitized["id"] == control_id:
            return sanitized
    if isinstance(payload.get("controls"), list):
        for item in payload["controls"][:MAX_CONTROLS_PER_PLUGIN]:
            sanitized = _sanitize_control(item, plugin_id)
            if sanitized and sanitized["id"] == control_id:
                return sanitized
    return None


async def _post_upstream(
    plugin_url: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = MUTATION_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    try:
        async with _http_client(timeout) as client:
            response = await client.post(
                f"{plugin_url}{path}",
                headers=_auth_headers(),
                json=body if body is not None else {},
            )
    except httpx.TimeoutException:
        logger.warning("Plugin mutation timed out for %s", path)
        raise HTTPException(status_code=504, detail="Plugin request timed out.")
    except httpx.HTTPError:
        logger.warning("Plugin mutation failed to reach plugin for %s", path)
        raise HTTPException(status_code=503, detail="Plugin is unavailable.")

    if response.status_code == 409:
        raise HTTPException(status_code=409, detail="Plugin rejected the request due to a conflict.")
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="Plugin resource not found.")
    if response.status_code == 400:
        raise HTTPException(status_code=400, detail="Plugin rejected the request parameters.")
    if response.status_code in (401, 403):
        logger.warning("Plugin rejected authentication for %s (HTTP %d)", path, response.status_code)
        raise HTTPException(status_code=503, detail="Plugin authentication failed.")
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("Plugin returned HTTP %d for %s", response.status_code, path)
        raise HTTPException(status_code=502, detail="Plugin request failed.")

    try:
        payload = response.json()
    except ValueError:
        logger.warning("Plugin returned invalid JSON for %s", path)
        raise HTTPException(status_code=502, detail="Plugin returned an invalid response.")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="Plugin returned an invalid response.")
    return payload


async def _fetch_plugin_model(plugin_url: str, plugin_id: str, model_id: str) -> Optional[Dict[str, Any]]:
    raw = await _fetch_raw_state(plugin_url)
    if raw is None:
        return None
    return _extract_model_from_response(raw, plugin_id, model_id)


# ── Busy check ───────────────────────────────────────────────────────────────

def is_target_busy(model: Dict[str, Any]) -> bool:
    """Return True if any active generation job or running/queued DB run targets `model`.

    Fails closed (returns True) if the SQLite `runs` table cannot be read or a
    live row's request JSON cannot be parsed.
    """
    import server_generation

    provider = str(model.get("provider") or "").strip().lower()
    norm_base_url = normalize_local_url(str(model.get("baseUrl") or ""))
    model_name = str(model.get("model") or "").strip()

    if server_generation.has_running_job_for_target(provider, norm_base_url, model_name):
        return True

    conn = None
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT request FROM runs WHERE status IN ('running', 'queued')"
        ).fetchall()
    except Exception:
        logger.warning("Failed to query active runs for plugin busy check; failing closed")
        return True
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    for row in rows:
        try:
            raw_req = row["request"]
            req = json.loads(raw_req)
            if not isinstance(req, dict):
                return True
        except Exception:
            logger.warning("Malformed run request in DB during plugin busy check; failing closed")
            return True

        r_provider = req.get("provider")
        r_cfg = req.get("config") if isinstance(req.get("config"), dict) else {}
        r_base_url = normalize_local_url(str(r_cfg.get("baseUrl") or ""))
        r_model = str(r_cfg.get("model") or "").strip()
        if targets_match(provider, norm_base_url, model_name, r_provider, r_base_url, r_model):
            return True

    return False


# ── Lifecycle start / auto-wake ──────────────────────────────────────────────

async def _start_model_locked(
    plugin_url: str,
    plugin_id: str,
    model_id: str,
    *,
    poll_until_ready: bool,
    on_wait: Optional[Callable[[int], None]] = None,
    check_abort: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Start a model while holding the per-loop plugin lock.

    Handles both synchronous plugins (blocking POST until running) and
    asynchronous plugins (returning status='starting' followed by /v1/state
    polling). Emits `on_wait(elapsed_sec)` every ~WAIT_EMIT_INTERVAL_SECONDS
    and honors `check_abort()`.
    """
    if check_abort is not None:
        check_abort()

    # Re-check current state inside the lock in case another waiter already started it,
    # and refuse to start if a running peer in the same exclusiveGroup is busy with a turn.
    raw_state = await _fetch_raw_state(plugin_url)
    parsed_state = _sanitize_state_payload(raw_state, plugin_id, plugin_id) if raw_state is not None else None
    current = (
        next((m for m in parsed_state["models"] if m["id"] == model_id), None)
        if parsed_state is not None
        else None
    )
    if current is not None and current["status"] == "running":
        return current
    if parsed_state is not None and current is not None:
        group = current.get("exclusiveGroup")
        if group:
            for peer in parsed_state["models"]:
                if (
                    peer["id"] != model_id
                    and peer.get("exclusiveGroup") == group
                    and peer["status"] == "running"
                    and is_target_busy(peer)
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot start model while another model in the same exclusive group has an active turn.",
                    )

    started_at = time.monotonic()
    last_emit = -1e9

    def _maybe_emit_wait(force: bool = False) -> None:
        nonlocal last_emit
        if on_wait is None:
            return
        now = time.monotonic()
        if force or (now - last_emit >= WAIT_EMIT_INTERVAL_SECONDS):
            last_emit = now
            on_wait(int(max(0.0, now - started_at)))

    key = (plugin_id, model_id)
    _inflight_transitions[key] = "starting"
    try:
        _maybe_emit_wait(force=True)
        post_task = asyncio.create_task(
            _post_upstream(
                plugin_url,
                f"/v1/models/{model_id}/start",
                body={},
                timeout=max(MUTATION_TIMEOUT_SECONDS, START_TIMEOUT_SECONDS),
            )
        )
        try:
            while not post_task.done():
                if check_abort is not None:
                    check_abort()
                elapsed = time.monotonic() - started_at
                if elapsed >= START_TIMEOUT_SECONDS:
                    raise HTTPException(status_code=504, detail="Timed out waiting for model to start.")
                _maybe_emit_wait()
                slice_sec = min(ABORT_CHECK_SLICE_SECONDS, max(0.01, START_TIMEOUT_SECONDS - elapsed))
                await asyncio.wait({post_task}, timeout=slice_sec)
            payload = await post_task
        except BaseException:
            if not post_task.done():
                post_task.cancel()
                try:
                    await post_task
                except BaseException:
                    pass
            raise

        model = _extract_model_from_response(payload, plugin_id, model_id)
        if model is None:
            model = await _fetch_plugin_model(plugin_url, plugin_id, model_id)
        if model is None:
            raise HTTPException(status_code=502, detail="Plugin returned an invalid model response.")

        if not poll_until_ready or model["status"] == "running":
            return model

        # Poll /v1/state while the plugin reports an in-progress transition.
        while model["status"] in ("starting", "stopping"):
            if check_abort is not None:
                check_abort()
            elapsed = time.monotonic() - started_at
            if elapsed >= START_TIMEOUT_SECONDS:
                raise HTTPException(status_code=504, detail="Timed out waiting for model to start.")
            _maybe_emit_wait()

            remaining_poll = POLL_INTERVAL_SECONDS
            while remaining_poll > 0:
                if check_abort is not None:
                    check_abort()
                now = time.monotonic()
                if now - started_at >= START_TIMEOUT_SECONDS:
                    raise HTTPException(status_code=504, detail="Timed out waiting for model to start.")
                _maybe_emit_wait()
                step = min(remaining_poll, ABORT_CHECK_SLICE_SECONDS)
                await asyncio.sleep(step)
                remaining_poll -= step

            refreshed = await _fetch_plugin_model(plugin_url, plugin_id, model_id)
            if refreshed is None:
                raise HTTPException(status_code=503, detail="Plugin became unavailable while starting model.")
            model = refreshed

        return model
    finally:
        _inflight_transitions.pop(key, None)


def _find_matching_model(
    plugins: List[Tuple[str, Dict[str, Any]]],
    provider: str,
    config: Dict[str, Any],
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """Match `(provider, config)` to a managed model across reachable plugins.

    Rules:
    1. Filter to reachable plugins' models with matching `provider`.
    2. If `baseUrl` and `model` are both non-empty: match normalized URL + exact model.
    3. If `baseUrl` is non-empty and `model` is blank: match ONLY if there is a sole
       managed model entry at that normalized URL.
    4. If `baseUrl` is blank and `model` is non-empty: match by exact model.
    """
    prov = str(provider or "").strip().lower()
    if not prov:
        return None
    cfg = config if isinstance(config, dict) else {}
    norm_url = normalize_local_url(str(cfg.get("baseUrl") or ""))
    model_name = str(cfg.get("model") or "").strip()

    candidates: List[Tuple[str, str, Dict[str, Any]]] = []
    for plugin_url, state in plugins:
        if not state.get("reachable"):
            continue
        plugin_id = state["id"]
        for m in state.get("models") or []:
            if m.get("provider") == prov:
                candidates.append((plugin_url, plugin_id, m))

    if not candidates:
        return None

    if norm_url and model_name:
        for plugin_url, plugin_id, m in candidates:
            if normalize_local_url(m.get("baseUrl") or "") == norm_url and m.get("model") == model_name:
                return plugin_url, plugin_id, m
        return None

    if norm_url and not model_name:
        url_matches = [
            item for item in candidates
            if normalize_local_url(item[2].get("baseUrl") or "") == norm_url
        ]
        if len(url_matches) == 1:
            return url_matches[0]
        return None

    if not norm_url and model_name:
        model_matches = [item for item in candidates if item[2].get("model") == model_name]
        if len(model_matches) == 1:
            return model_matches[0]
        return None

    return None


async def ensure_started_for_config(
    provider: str,
    config: Dict[str, Any],
    *,
    on_wait: Optional[Callable[[int], None]] = None,
    check_abort: Optional[Callable[[], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Auto-wake a matching managed model before dispatching a generation request.

    No-op if plugins are not configured, no managed model matches `(provider, config)`,
    or the matched model is already `"running"`.
    """
    if not is_configured():
        return None

    if check_abort is not None:
        check_abort()

    plugins = await _fetch_all_plugins()
    match = _find_matching_model(plugins, provider, config)
    if match is None:
        return None

    plugin_url, plugin_id, model = match
    if model.get("status") == "running":
        return model

    lock = _get_plugin_lock(plugin_id)
    async with lock:
        started = await _start_model_locked(
            plugin_url,
            plugin_id,
            model["id"],
            poll_until_ready=True,
            on_wait=on_wait,
            check_abort=check_abort,
        )
        if started.get("status") != "running":
            raise RuntimeError("Managed model failed to reach running state.")
        return started


# ── Core API endpoints ───────────────────────────────────────────────────────

@router.get("/api/plugins")
async def list_plugins(request: Request):
    get_authenticated_username(request)
    if not is_configured():
        return {"enabled": False, "plugins": []}
    plugins = [state for _, state in await _fetch_all_plugins()]
    return {"enabled": True, "plugins": plugins}


@router.post("/api/plugins/{plugin_id}/models/{model_id}/start")
async def start_plugin_model(request: Request, plugin_id: str, model_id: str):
    get_authenticated_username(request)
    safe_plugin_id = _sanitize_route_id(plugin_id, "pluginId")
    safe_model_id = _sanitize_route_id(model_id, "modelId")

    if not is_configured():
        raise HTTPException(status_code=404, detail="Plugin not found.")

    plugin_url, state = await _resolve_plugin(safe_plugin_id)
    model = next((m for m in state["models"] if m["id"] == safe_model_id), None)
    if model is None:
        raise HTTPException(status_code=404, detail="Model not found.")

    lock = _get_plugin_lock(safe_plugin_id)
    async with lock:
        updated = await _start_model_locked(
            plugin_url,
            safe_plugin_id,
            safe_model_id,
            poll_until_ready=True,
        )
    return {"model": updated}


@router.post("/api/plugins/{plugin_id}/models/{model_id}/stop")
async def stop_plugin_model(request: Request, plugin_id: str, model_id: str):
    get_authenticated_username(request)
    safe_plugin_id = _sanitize_route_id(plugin_id, "pluginId")
    safe_model_id = _sanitize_route_id(model_id, "modelId")

    if not is_configured():
        raise HTTPException(status_code=404, detail="Plugin not found.")

    plugin_url, state = await _resolve_plugin(safe_plugin_id)
    model = next((m for m in state["models"] if m["id"] == safe_model_id), None)
    if model is None:
        raise HTTPException(status_code=404, detail="Model not found.")

    lock = _get_plugin_lock(safe_plugin_id)
    async with lock:
        if is_target_busy(model):
            raise HTTPException(
                status_code=409,
                detail="Cannot stop model while a generation or run is active on it.",
            )

        key = (safe_plugin_id, safe_model_id)
        _inflight_transitions[key] = "stopping"
        try:
            payload = await _post_upstream(
                plugin_url,
                f"/v1/models/{safe_model_id}/stop",
                body={},
                timeout=MUTATION_TIMEOUT_SECONDS,
            )
            updated = _extract_model_from_response(payload, safe_plugin_id, safe_model_id)
            if updated is None:
                updated = await _fetch_plugin_model(plugin_url, safe_plugin_id, safe_model_id)
            if updated is None:
                raise HTTPException(status_code=502, detail="Plugin returned an invalid model response.")
            return {"model": updated}
        finally:
            _inflight_transitions.pop(key, None)


@router.post("/api/plugins/{plugin_id}/controls/{control_id}")
async def invoke_plugin_control(request: Request, plugin_id: str, control_id: str):
    get_authenticated_username(request)
    safe_plugin_id = _sanitize_route_id(plugin_id, "pluginId")
    safe_control_id = _sanitize_route_id(control_id, "controlId")

    if not is_configured():
        raise HTTPException(status_code=404, detail="Plugin not found.")

    raw_body = await request.body()
    if raw_body and raw_body.strip():
        try:
            body = json.loads(raw_body)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    else:
        body = {}

    plugin_url, state = await _resolve_plugin(safe_plugin_id)
    control = next((c for c in state["controls"] if c["id"] == safe_control_id), None)
    if control is None:
        raise HTTPException(status_code=404, detail="Control not found.")
    if control.get("disabled"):
        raise HTTPException(status_code=409, detail="Control is currently disabled.")

    kind = control["kind"]
    forward_body: Dict[str, Any]
    if kind == "toggle":
        if "value" not in body or not isinstance(body["value"], bool):
            raise HTTPException(status_code=400, detail="Toggle control requires a boolean value.")
        forward_body = {"value": body["value"]}
    elif kind == "select":
        val = body.get("value")
        valid_values = {opt["value"] for opt in (control.get("options") or [])}
        if not isinstance(val, str) or val not in valid_values:
            raise HTTPException(status_code=400, detail="Select control requires a valid option value.")
        forward_body = {"value": val}
    else:
        # kind == "action": ignore any value field.
        forward_body = {}

    payload = await _post_upstream(
        plugin_url,
        f"/v1/controls/{safe_control_id}",
        body=forward_body,
        timeout=MUTATION_TIMEOUT_SECONDS,
    )
    updated = _extract_control_from_response(payload, safe_plugin_id, safe_control_id)
    if updated is None:
        refreshed_raw = await _fetch_raw_state(plugin_url)
        if refreshed_raw is not None:
            updated = _extract_control_from_response(refreshed_raw, safe_plugin_id, safe_control_id)
    if updated is None:
        raise HTTPException(status_code=502, detail="Plugin returned an invalid control response.")
    return {"control": updated}
