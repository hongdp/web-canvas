#!/usr/bin/env python3
"""Zero-dependency config-driven HTTP Model Lifecycle & Control Plugin (Protocol v1).

Manages self-hosted local model servers (llama.cpp, vLLM, systemd units, Docker
containers, etc.) and declarative HTTP/exec controls from a JSON config file
hot-reloaded by file mtime.

Standard library only (Python 3.10+).
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9101
DEFAULT_TOKEN_ENV = "WEB_CANVAS_PLUGIN_TOKEN"
DEFAULT_PLUGIN_ID = "shell-models"
DEFAULT_PLUGIN_NAME = "Local Models"
MAX_BODY_BYTES = 64 * 1024
MAX_MODELS = 32
MAX_CONTROLS = 32
MAX_BADGES = 4
MAX_BADGE_LEN = 32
MAX_LABEL_LEN = 80
MAX_DESC_LEN = 160
MAX_OPTIONS = 16
MAX_OPTION_LEN = 64
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ALLOWED_PROVIDERS = frozenset(
    {"gemini", "openai", "anthropic", "grok", "ollama", "runpod", "moonshot", "fireworks"}
)
ALLOWED_CONTROL_KINDS = frozenset({"toggle", "action", "select"})
ALLOWED_PLACEMENTS = frozenset({"header", "settings"})
ALLOWED_HTTP_PROBE_METHODS = frozenset({"GET", "POST"})
ALLOWED_HTTP_APPLY_METHODS = frozenset({"POST", "PUT", "PATCH"})
VALID_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
TRUTHY_TOKENS = frozenset({"true", "1", "on", "yes", "enabled", "active"})
FALSY_TOKENS = frozenset({"false", "0", "off", "no", "disabled", "inactive"})

_MISSING = object()


class PluginError(Exception):
    """Structured HTTP error whose message is safe to return to clients."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so loopback requests cannot be redirected off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, "Redirects are not permitted", headers, fp
        )


def _build_http_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


def validate_loopback_host(host: str) -> str:
    """Validate that a bind host refers strictly to loopback."""
    candidate = (host or "").strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not candidate:
        raise ValueError("Host must not be empty")
    if candidate.lower() in LOOPBACK_HOSTS:
        return candidate
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise ValueError(f"Non-loopback host rejected: {host!r}") from exc
    if not addr.is_loopback:
        raise ValueError(f"Non-loopback host rejected: {host!r}")
    return candidate


def validate_loopback_url(url: Any, field_name: str = "url") -> str:
    """Validate that an HTTP(S) URL points strictly to localhost, 127.0.0.1, or ::1."""
    if not isinstance(url, str):
        raise ValueError(f"Invalid {field_name}: must be a string URL")
    raw = url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"Invalid {field_name}: must be a loopback HTTP(S) URL")
    try:
        parsed = urllib.parse.urlparse(raw)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name}: invalid port or URL syntax") from exc
    if (parsed.scheme or "").lower() not in ("http", "https"):
        raise ValueError(f"Invalid {field_name}: scheme must be http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Invalid {field_name}: credentials are not allowed")
    hostname = (parsed.hostname or "").lower()
    if hostname not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Invalid {field_name}: host must be localhost, 127.0.0.1, or ::1"
        )
    return raw


def validate_command(cmd: Any, field_name: str) -> tuple[str, ...]:
    """Validate an argv command list: non-empty list of strings starting with an existing absolute file."""
    if not isinstance(cmd, list) or not cmd:
        raise ValueError(f"Invalid {field_name}: must be a non-empty list of strings")
    parts: list[str] = []
    for idx, item in enumerate(cmd):
        if not isinstance(item, str) or not item:
            raise ValueError(
                f"Invalid {field_name}[{idx}]: every argument must be a non-empty string"
            )
        if "\x00" in item:
            raise ValueError(f"Invalid {field_name}[{idx}]: NUL bytes are not allowed")
        parts.append(item)
    executable = parts[0]
    if not os.path.isabs(executable):
        raise ValueError(
            f"Invalid {field_name}: executable must be an absolute path"
        )
    if not os.path.isfile(executable):
        raise ValueError(
            f"Invalid {field_name}: executable path does not exist as a file"
        )
    return tuple(parts)


def validate_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not VALID_ID_RE.match(value):
        raise ValueError(f"Invalid {field_name}: must match ^[a-zA-Z0-9_-]+$")
    return value


def extract_json_path(data: Any, path: str | None) -> Any:
    """Navigate a dotted path across dicts and integer list indices (e.g. '0.scale', 'data.0.active')."""
    if not path:
        return data
    current = data
    for segment in path.split("."):
        if isinstance(current, dict):
            if segment not in current:
                return _MISSING
            current = current[segment]
        elif isinstance(current, list):
            if not segment.isdigit():
                return _MISSING
            idx = int(segment)
            if idx < 0 or idx >= len(current):
                return _MISSING
            current = current[idx]
        else:
            return _MISSING
    return current


def format_context_badge(n_ctx: Any) -> str | None:
    """Format an integer context window size as a compact badge (e.g. '64K ctx')."""
    if isinstance(n_ctx, bool) or not isinstance(n_ctx, (int, float)):
        return None
    val = int(n_ctx)
    if val <= 0:
        return None
    if val >= 1048576 and val % 1048576 == 0:
        return f"{val // 1048576}M ctx"
    if val >= 1024:
        if val % 1024 == 0:
            return f"{val // 1024}K ctx"
        if val % 1000 == 0:
            return f"{val // 1000}K ctx"
        return f"{round(val / 1024)}K ctx"
    return f"{val} ctx"


def extract_context_window(payload: Any, model_name: str) -> int | None:
    """Extract `meta.n_ctx` (or `max_model_len`) from an OpenAI-style /v1/models payload."""
    if not isinstance(payload, dict):
        return None
    entries: list[dict[str, Any]] = []
    for key in ("data", "models"):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            entries.extend(item for item in candidate if isinstance(item, dict))
    if not entries:
        return None

    ordered: list[dict[str, Any]] = []
    for item in entries:
        if item.get("id") == model_name or item.get("name") == model_name:
            ordered.append(item)
    for item in entries:
        if item not in ordered:
            ordered.append(item)

    for item in ordered:
        meta = item.get("meta")
        if isinstance(meta, dict):
            n_ctx = meta.get("n_ctx")
            if isinstance(n_ctx, (int, float)) and not isinstance(n_ctx, bool) and n_ctx > 0:
                return int(n_ctx)
        max_len = item.get("max_model_len")
        if isinstance(max_len, (int, float)) and not isinstance(max_len, bool) and max_len > 0:
            return int(max_len)
    return None


def _strict_equals(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    return actual == expected


@dataclass(frozen=True)
class ModelConfig:
    id: str
    label: str
    provider: str
    base_url: str
    health_url: str
    model: str
    start_cmd: tuple[str, ...]
    stop_cmd: tuple[str, ...]
    exclusive_group: str | None
    context_window_from_models_endpoint: bool
    start_timeout_seconds: float
    stop_timeout_seconds: float
    static_badges: tuple[str, ...]


@dataclass(frozen=True)
class HttpProbeConfig:
    url: str
    method: str
    path: str | None
    truthy_above: float | None
    has_equals: bool
    equals: Any
    timeout_seconds: float


@dataclass(frozen=True)
class HttpDriverConfig:
    probe: HttpProbeConfig | None
    apply_method: str
    apply_url: str
    apply_timeout_seconds: float
    body_on: Any
    body_off: Any
    action_body: Any
    select_bodies: dict[str, Any]


@dataclass(frozen=True)
class ExecDriverConfig:
    probe_cmd: tuple[str, ...] | None
    on_cmd: tuple[str, ...] | None
    off_cmd: tuple[str, ...] | None
    run_cmd: tuple[str, ...] | None
    select_commands: dict[str, tuple[str, ...]]
    timeout_seconds: float


@dataclass(frozen=True)
class ControlConfig:
    id: str
    label: str
    kind: str
    placement: tuple[str, ...]
    provider: str | None
    model_id: str | None
    description: str | None
    options: tuple[dict[str, str], ...]
    driver_type: str
    http_driver: HttpDriverConfig | None
    exec_driver: ExecDriverConfig | None


@dataclass(frozen=True)
class PluginConfig:
    plugin_id: str
    plugin_name: str
    models: tuple[ModelConfig, ...]
    controls: tuple[ControlConfig, ...]


def _parse_positive_float(value: Any, default: float, field_name: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"Invalid {field_name}: must be a positive number")
    return float(value)


def _parse_model_config(raw: Any, idx: int) -> ModelConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"models[{idx}] must be an object")
    model_id = validate_id(raw.get("id"), f"models[{idx}].id")
    label_raw = raw.get("label") or model_id
    if not isinstance(label_raw, str):
        raise ValueError(f"models[{idx}].label must be a string")
    label = label_raw.strip()[:MAX_LABEL_LEN] or model_id

    provider = str(raw.get("provider") or "ollama").strip().lower()
    if provider not in ALLOWED_PROVIDERS:
        raise ValueError(f"models[{idx}].provider is not supported: {provider!r}")

    base_url = validate_loopback_url(raw.get("baseUrl"), f"models[{idx}].baseUrl")
    health_raw = raw.get("healthUrl")
    if health_raw is None:
        health_url = f"{base_url.rstrip('/')}/models"
    else:
        health_url = validate_loopback_url(health_raw, f"models[{idx}].healthUrl")

    model_name = raw.get("model")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError(f"models[{idx}].model must be a non-empty string")
    model_name = model_name.strip()

    start_cmd = validate_command(raw.get("start"), f"models[{idx}].start")
    stop_cmd = validate_command(raw.get("stop"), f"models[{idx}].stop")

    exclusive_raw = raw.get("exclusiveGroup")
    exclusive_group: str | None = None
    if exclusive_raw is not None:
        if not isinstance(exclusive_raw, str):
            raise ValueError(f"models[{idx}].exclusiveGroup must be a string")
        cleaned_group = exclusive_raw.strip()
        if cleaned_group:
            exclusive_group = cleaned_group

    ctx_flag = raw.get("contextWindowFromModelsEndpoint", True)
    if not isinstance(ctx_flag, bool):
        raise ValueError(
            f"models[{idx}].contextWindowFromModelsEndpoint must be a boolean"
        )

    start_timeout = _parse_positive_float(
        raw.get("startTimeoutSeconds"), 180.0, f"models[{idx}].startTimeoutSeconds"
    )
    stop_timeout = _parse_positive_float(
        raw.get("stopTimeoutSeconds"), 30.0, f"models[{idx}].stopTimeoutSeconds"
    )

    static_badges: list[str] = []
    badges_raw = raw.get("badges")
    if badges_raw is not None:
        if not isinstance(badges_raw, list):
            raise ValueError(f"models[{idx}].badges must be a list")
        for badge in badges_raw[:MAX_BADGES]:
            if isinstance(badge, str) and badge.strip():
                static_badges.append(badge.strip()[:MAX_BADGE_LEN])

    return ModelConfig(
        id=model_id,
        label=label,
        provider=provider,
        base_url=base_url,
        health_url=health_url,
        model=model_name,
        start_cmd=start_cmd,
        stop_cmd=stop_cmd,
        exclusive_group=exclusive_group,
        context_window_from_models_endpoint=ctx_flag,
        start_timeout_seconds=start_timeout,
        stop_timeout_seconds=stop_timeout,
        static_badges=tuple(static_badges),
    )


def _parse_control_options(raw_options: Any, field_name: str) -> tuple[dict[str, str], ...]:
    if not isinstance(raw_options, list) or not raw_options:
        raise ValueError(f"{field_name} must be a non-empty list for select controls")
    parsed: list[dict[str, str]] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw_options[:MAX_OPTIONS]):
        if isinstance(entry, dict):
            val = entry.get("value")
            lbl = entry.get("label", val)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{field_name}[{idx}].value must be a non-empty string")
            if not isinstance(lbl, str) or not lbl.strip():
                raise ValueError(f"{field_name}[{idx}].label must be a non-empty string")
            val_clean = val.strip()[:MAX_OPTION_LEN]
            lbl_clean = lbl.strip()[:MAX_OPTION_LEN]
        elif isinstance(entry, str) and entry.strip():
            val_clean = entry.strip()[:MAX_OPTION_LEN]
            lbl_clean = val_clean
        else:
            raise ValueError(f"{field_name}[{idx}] must be an option object or string")
        if val_clean in seen:
            raise ValueError(f"{field_name} contains duplicate value {val_clean!r}")
        seen.add(val_clean)
        parsed.append({"value": val_clean, "label": lbl_clean})
    return tuple(parsed)


def _parse_http_driver(
    raw_driver: dict[str, Any],
    kind: str,
    options: tuple[dict[str, str], ...],
    prefix: str,
) -> HttpDriverConfig:
    probe_cfg: HttpProbeConfig | None = None
    raw_probe = raw_driver.get("probe")
    if kind in ("toggle", "select") and raw_probe is None:
        raise ValueError(f"{prefix}.probe is required for {kind} http controls")
    if raw_probe is not None:
        if not isinstance(raw_probe, dict):
            raise ValueError(f"{prefix}.probe must be an object")
        probe_url = validate_loopback_url(raw_probe.get("url"), f"{prefix}.probe.url")
        probe_method = str(raw_probe.get("method") or "GET").strip().upper()
        if probe_method not in ALLOWED_HTTP_PROBE_METHODS:
            raise ValueError(f"{prefix}.probe.method must be GET or POST")
        path_raw = raw_probe.get("path")
        if path_raw is not None and not isinstance(path_raw, str):
            raise ValueError(f"{prefix}.probe.path must be a string")
        truthy_above: float | None = None
        if "truthyAbove" in raw_probe and raw_probe["truthyAbove"] is not None:
            ta = raw_probe["truthyAbove"]
            if isinstance(ta, bool) or not isinstance(ta, (int, float)):
                raise ValueError(f"{prefix}.probe.truthyAbove must be a number")
            truthy_above = float(ta)
        has_equals = "equals" in raw_probe
        equals_val = raw_probe.get("equals")
        probe_timeout = _parse_positive_float(
            raw_probe.get("timeoutSeconds"), 3.0, f"{prefix}.probe.timeoutSeconds"
        )
        probe_cfg = HttpProbeConfig(
            url=probe_url,
            method=probe_method,
            path=path_raw,
            truthy_above=truthy_above,
            has_equals=has_equals,
            equals=equals_val,
            timeout_seconds=probe_timeout,
        )

    raw_apply = raw_driver.get("apply")
    if not isinstance(raw_apply, dict):
        raise ValueError(f"{prefix}.apply must be an object")
    apply_url = validate_loopback_url(raw_apply.get("url"), f"{prefix}.apply.url")
    apply_method = str(raw_apply.get("method") or "POST").strip().upper()
    if apply_method not in ALLOWED_HTTP_APPLY_METHODS:
        raise ValueError(f"{prefix}.apply.method must be POST, PUT, or PATCH")
    apply_timeout = _parse_positive_float(
        raw_apply.get("timeoutSeconds"), 10.0, f"{prefix}.apply.timeoutSeconds"
    )

    body_on: Any = None
    body_off: Any = None
    action_body: Any = None
    select_bodies: dict[str, Any] = {}

    if kind == "toggle":
        if "bodyOn" not in raw_apply or "bodyOff" not in raw_apply:
            raise ValueError(
                f"{prefix}.apply requires both bodyOn and bodyOff for toggle controls"
            )
        body_on = raw_apply["bodyOn"]
        body_off = raw_apply["bodyOff"]
    elif kind == "action":
        action_body = raw_apply.get("body", {})
    elif kind == "select":
        raw_bodies = raw_apply.get("bodies")
        if not isinstance(raw_bodies, dict) or not raw_bodies:
            raise ValueError(f"{prefix}.apply.bodies must be a non-empty object")
        for opt in options:
            if opt["value"] not in raw_bodies:
                raise ValueError(
                    f"{prefix}.apply.bodies missing payload for option {opt['value']!r}"
                )
            select_bodies[opt["value"]] = raw_bodies[opt["value"]]

    return HttpDriverConfig(
        probe=probe_cfg,
        apply_method=apply_method,
        apply_url=apply_url,
        apply_timeout_seconds=apply_timeout,
        body_on=body_on,
        body_off=body_off,
        action_body=action_body,
        select_bodies=select_bodies,
    )


def _parse_exec_driver(
    raw_driver: dict[str, Any],
    kind: str,
    options: tuple[dict[str, str], ...],
    prefix: str,
) -> ExecDriverConfig:
    timeout = _parse_positive_float(
        raw_driver.get("timeoutSeconds"), 15.0, f"{prefix}.timeoutSeconds"
    )
    probe_cmd: tuple[str, ...] | None = None
    on_cmd: tuple[str, ...] | None = None
    off_cmd: tuple[str, ...] | None = None
    run_cmd: tuple[str, ...] | None = None
    select_commands: dict[str, tuple[str, ...]] = {}

    if kind == "toggle":
        probe_cmd = validate_command(raw_driver.get("probe"), f"{prefix}.probe")
        on_cmd = validate_command(raw_driver.get("on"), f"{prefix}.on")
        off_cmd = validate_command(raw_driver.get("off"), f"{prefix}.off")
    elif kind == "action":
        run_cmd = validate_command(raw_driver.get("run"), f"{prefix}.run")
    elif kind == "select":
        probe_cmd = validate_command(raw_driver.get("probe"), f"{prefix}.probe")
        raw_cmds = raw_driver.get("commands")
        if not isinstance(raw_cmds, dict) or not raw_cmds:
            raise ValueError(f"{prefix}.commands must be a non-empty object")
        for opt in options:
            val = opt["value"]
            if val not in raw_cmds:
                raise ValueError(
                    f"{prefix}.commands missing command for option {val!r}"
                )
            select_commands[val] = validate_command(
                raw_cmds[val], f"{prefix}.commands[{val!r}]"
            )

    return ExecDriverConfig(
        probe_cmd=probe_cmd,
        on_cmd=on_cmd,
        off_cmd=off_cmd,
        run_cmd=run_cmd,
        select_commands=select_commands,
        timeout_seconds=timeout,
    )


def _parse_control_config(raw: Any, idx: int) -> ControlConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"controls[{idx}] must be an object")
    control_id = validate_id(raw.get("id"), f"controls[{idx}].id")
    label_raw = raw.get("label") or control_id
    if not isinstance(label_raw, str):
        raise ValueError(f"controls[{idx}].label must be a string")
    label = label_raw.strip()[:MAX_LABEL_LEN] or control_id

    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ALLOWED_CONTROL_KINDS:
        raise ValueError(
            f"controls[{idx}].kind must be one of toggle, action, select"
        )

    raw_placement = raw.get("placement")
    if raw_placement is None:
        placement = ("settings",)
    else:
        if not isinstance(raw_placement, list):
            raise ValueError(f"controls[{idx}].placement must be a list")
        cleaned_placements: list[str] = []
        for item in raw_placement:
            if isinstance(item, str) and item in ALLOWED_PLACEMENTS:
                if item not in cleaned_placements:
                    cleaned_placements.append(item)
        if not cleaned_placements:
            raise ValueError(
                f"controls[{idx}].placement must contain 'header' and/or 'settings'"
            )
        placement = tuple(cleaned_placements)

    provider: str | None = None
    if raw.get("provider") is not None:
        prov = str(raw["provider"]).strip().lower()
        if prov not in ALLOWED_PROVIDERS:
            raise ValueError(f"controls[{idx}].provider is not supported: {prov!r}")
        provider = prov

    model_id: str | None = None
    if raw.get("modelId") is not None:
        model_id = validate_id(raw["modelId"], f"controls[{idx}].modelId")

    description: str | None = None
    if raw.get("description") is not None:
        if not isinstance(raw["description"], str):
            raise ValueError(f"controls[{idx}].description must be a string")
        cleaned_desc = raw["description"].strip()[:MAX_DESC_LEN]
        if cleaned_desc:
            description = cleaned_desc

    options: tuple[dict[str, str], ...] = ()
    if kind == "select":
        options = _parse_control_options(raw.get("options"), f"controls[{idx}].options")

    raw_driver = raw.get("driver")
    if not isinstance(raw_driver, dict):
        raise ValueError(f"controls[{idx}].driver must be an object")
    driver_type = str(raw_driver.get("type") or "").strip().lower()
    http_driver: HttpDriverConfig | None = None
    exec_driver: ExecDriverConfig | None = None
    if driver_type == "http":
        http_driver = _parse_http_driver(
            raw_driver, kind, options, f"controls[{idx}].driver"
        )
    elif driver_type == "exec":
        exec_driver = _parse_exec_driver(
            raw_driver, kind, options, f"controls[{idx}].driver"
        )
    else:
        raise ValueError(f"controls[{idx}].driver.type must be 'http' or 'exec'")

    return ControlConfig(
        id=control_id,
        label=label,
        kind=kind,
        placement=placement,
        provider=provider,
        model_id=model_id,
        description=description,
        options=options,
        driver_type=driver_type,
        http_driver=http_driver,
        exec_driver=exec_driver,
    )


def parse_config_dict(raw: Any) -> PluginConfig:
    """Validate and parse a JSON config dictionary into a PluginConfig."""
    if not isinstance(raw, dict):
        raise ValueError("Top-level config must be a JSON object")

    plugin_meta = raw.get("plugin")
    if plugin_meta is None:
        plugin_meta = {}
    if not isinstance(plugin_meta, dict):
        raise ValueError("plugin section must be an object")
    plugin_id = validate_id(plugin_meta.get("id", DEFAULT_PLUGIN_ID), "plugin.id")
    plugin_name_raw = plugin_meta.get("name", DEFAULT_PLUGIN_NAME)
    if not isinstance(plugin_name_raw, str) or not plugin_name_raw.strip():
        raise ValueError("plugin.name must be a non-empty string")
    plugin_name = plugin_name_raw.strip()[:MAX_LABEL_LEN]

    raw_models = raw.get("models", [])
    if not isinstance(raw_models, list):
        raise ValueError("models must be a list")
    models: list[ModelConfig] = []
    seen_model_ids: set[str] = set()
    for idx, item in enumerate(raw_models[:MAX_MODELS]):
        parsed_model = _parse_model_config(item, idx)
        if parsed_model.id in seen_model_ids:
            raise ValueError(f"Duplicate model id: {parsed_model.id!r}")
        seen_model_ids.add(parsed_model.id)
        models.append(parsed_model)

    raw_controls = raw.get("controls", [])
    if not isinstance(raw_controls, list):
        raise ValueError("controls must be a list")
    controls: list[ControlConfig] = []
    seen_control_ids: set[str] = set()
    for idx, item in enumerate(raw_controls[:MAX_CONTROLS]):
        parsed_control = _parse_control_config(item, idx)
        if parsed_control.id in seen_control_ids:
            raise ValueError(f"Duplicate control id: {parsed_control.id!r}")
        seen_control_ids.add(parsed_control.id)
        controls.append(parsed_control)

    return PluginConfig(
        plugin_id=plugin_id,
        plugin_name=plugin_name,
        models=tuple(models),
        controls=tuple(controls),
    )


class ShellModelsPlugin:
    """Config-driven model lifecycle & declarative control manager."""

    def __init__(
        self,
        config_path: str,
        *,
        probe_timeout: float = 2.0,
        poll_interval: float = 0.2,
    ) -> None:
        self.config_path = os.path.abspath(config_path)
        self.probe_timeout = max(0.2, float(probe_timeout))
        self.poll_interval = max(0.05, float(poll_interval))
        self._opener = _build_http_opener()
        self._config_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._control_lock = threading.Lock()
        self._transitions: dict[str, str] = {}
        self._config_stamp: tuple[int, int, int] | None = None
        self._config: PluginConfig = self._load_config_from_disk(strict=True)

    def _stat_stamp(self) -> tuple[int, int, int]:
        st = os.stat(self.config_path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _load_config_from_disk(self, *, strict: bool) -> PluginConfig:
        try:
            stamp = self._stat_stamp()
            with open(self.config_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            parsed = parse_config_dict(raw)
        except Exception as exc:
            if strict:
                raise ValueError(f"Failed to load config: {exc}") from exc
            sys.stderr.write(f"[shell-models] Config hot-reload rejected: {exc}\n")
            return self._config
        self._config_stamp = stamp
        return parsed

    def get_config(self) -> PluginConfig:
        """Return current config, hot-reloading automatically when mtime/size/inode changes."""
        with self._config_lock:
            try:
                current_stamp = self._stat_stamp()
            except OSError as exc:
                sys.stderr.write(f"[shell-models] Unable to stat config: {exc}\n")
                return self._config
            if current_stamp != self._config_stamp:
                self._config = self._load_config_from_disk(strict=False)
            return self._config

    def _http_json(
        self,
        method: str,
        url: str,
        payload: Any = _MISSING,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        validate_loopback_url(url, "runtime_url")
        headers = {"Accept": "application/json"}
        data: bytes | None = None
        if payload is not _MISSING:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        eff_timeout = timeout if timeout is not None else self.probe_timeout
        with self._opener.open(req, timeout=eff_timeout) as resp:
            status = int(resp.status)
            raw = resp.read()
        if not raw:
            return status, None
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return status, raw.decode("utf-8", errors="replace")

    def _probe_model_health(self, model: ModelConfig) -> tuple[bool, list[str]]:
        badges = list(model.static_badges)
        try:
            status, payload = self._http_json(
                "GET", model.health_url, timeout=self.probe_timeout
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False, badges[:MAX_BADGES]
        if not (200 <= status < 300):
            return False, badges[:MAX_BADGES]

        if model.context_window_from_models_endpoint:
            n_ctx = extract_context_window(payload, model.model)
            ctx_badge = format_context_badge(n_ctx)
            if ctx_badge and ctx_badge not in badges:
                badges.append(ctx_badge[:MAX_BADGE_LEN])
        return True, badges[:MAX_BADGES]

    def _build_model_dict(self, model: ModelConfig) -> dict[str, Any]:
        healthy, badges = self._probe_model_health(model)
        with self._state_lock:
            transition = self._transitions.get(model.id)
        if transition is not None:
            status = transition
        else:
            status = "running" if healthy else "stopped"
        payload: dict[str, Any] = {
            "id": model.id,
            "label": model.label,
            "provider": model.provider,
            "baseUrl": model.base_url,
            "model": model.model,
            "status": status,
            "badges": badges,
        }
        if model.exclusive_group:
            payload["exclusiveGroup"] = model.exclusive_group
        return payload

    def _run_command(
        self,
        cmd: tuple[str, ...],
        timeout: float,
        context_label: str,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                list(cmd),
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            sys.stderr.write(
                f"[shell-models] Command timed out during {context_label} after {timeout}s\n"
            )
            raise PluginError(
                HTTPStatus.GATEWAY_TIMEOUT, f"Timed out during {context_label}"
            ) from exc
        except OSError as exc:
            sys.stderr.write(
                f"[shell-models] Command launch error during {context_label}: {exc}\n"
            )
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, f"Failed during {context_label}"
            ) from exc

    def _probe_http_control(self, control: ControlConfig) -> Any:
        driver = control.http_driver
        assert driver is not None and driver.probe is not None
        probe = driver.probe
        status, payload = self._http_json(
            probe.method, probe.url, timeout=probe.timeout_seconds
        )
        if not (200 <= status < 300):
            raise RuntimeError(f"HTTP probe returned status {status}")
        extracted = extract_json_path(payload, probe.path)
        if extracted is _MISSING:
            raise KeyError(f"Path {probe.path!r} missing in probe response")

        if control.kind == "toggle":
            if probe.truthy_above is not None:
                if isinstance(extracted, bool) or not isinstance(
                    extracted, (int, float)
                ):
                    return False
                return float(extracted) > probe.truthy_above
            if probe.has_equals:
                return _strict_equals(extracted, probe.equals)
            return bool(extracted)

        if control.kind == "select":
            return "" if extracted is None else str(extracted)

        return None

    def _probe_exec_control(self, control: ControlConfig) -> Any:
        driver = control.exec_driver
        assert driver is not None and driver.probe_cmd is not None
        proc = self._run_command(
            driver.probe_cmd, driver.timeout_seconds, f"probe control {control.id}"
        )
        stdout = (proc.stdout or "").strip()
        if control.kind == "toggle":
            lower = stdout.lower()
            if lower in FALSY_TOKENS:
                return False
            if lower in TRUTHY_TOKENS:
                return proc.returncode == 0
            if stdout:
                try:
                    parsed = json.loads(stdout)
                    if isinstance(parsed, bool):
                        return parsed and proc.returncode == 0
                except json.JSONDecodeError:
                    pass
            return proc.returncode == 0

        if control.kind == "select":
            if proc.returncode != 0:
                sys.stderr.write(
                    f"[shell-models] Exec select probe failed for {control.id} "
                    f"(rc={proc.returncode}): {proc.stderr.strip()}\n"
                )
                raise RuntimeError("Exec select probe failed")
            return stdout.splitlines()[0].strip() if stdout else ""

        return None

    def _build_control_dict(
        self,
        control: ControlConfig,
        model_status_by_id: dict[str, str],
    ) -> dict[str, Any]:
        disabled = False
        if control.model_id is not None:
            if model_status_by_id.get(control.model_id) != "running":
                disabled = True

        value: Any = _MISSING
        if not disabled and control.kind in ("toggle", "select"):
            try:
                if control.driver_type == "http":
                    value = self._probe_http_control(control)
                else:
                    value = self._probe_exec_control(control)
            except Exception as exc:
                sys.stderr.write(
                    f"[shell-models] Probe failed for control {control.id}: {exc}\n"
                )
                disabled = True
                if control.kind == "toggle":
                    value = False
        elif disabled and control.kind == "toggle":
            value = False

        result: dict[str, Any] = {
            "id": control.id,
            "label": control.label,
            "kind": control.kind,
            "placement": list(control.placement),
            "disabled": disabled,
        }
        if value is not _MISSING:
            result["value"] = value
        if control.options:
            result["options"] = [dict(opt) for opt in control.options]
        if control.provider is not None:
            result["provider"] = control.provider
        if control.model_id is not None:
            result["modelId"] = control.model_id
        if control.description is not None:
            result["description"] = control.description
        return result

    def get_state(self) -> dict[str, Any]:
        cfg = self.get_config()
        models = [self._build_model_dict(m) for m in cfg.models]
        status_by_id = {m["id"]: m["status"] for m in models}
        controls = [self._build_control_dict(c, status_by_id) for c in cfg.controls]
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "plugin": {"id": cfg.plugin_id, "name": cfg.plugin_name},
            "models": models,
            "controls": controls,
        }

    def _stop_model_locked(self, model: ModelConfig) -> dict[str, Any]:
        healthy, _ = self._probe_model_health(model)
        if not healthy:
            return self._build_model_dict(model)

        with self._state_lock:
            self._transitions[model.id] = "stopping"
        try:
            deadline = time.monotonic() + model.stop_timeout_seconds
            proc = self._run_command(
                model.stop_cmd, model.stop_timeout_seconds, "model stop"
            )
            if proc.returncode != 0:
                sys.stderr.write(
                    f"[shell-models] Stop command failed for {model.id} "
                    f"(rc={proc.returncode}): {proc.stderr.strip()}\n"
                )
                raise PluginError(HTTPStatus.BAD_GATEWAY, "Failed to stop model")

            while True:
                still_up, _ = self._probe_model_health(model)
                if not still_up:
                    break
                if time.monotonic() >= deadline:
                    raise PluginError(
                        HTTPStatus.GATEWAY_TIMEOUT,
                        "Timed out waiting for model to stop",
                    )
                time.sleep(min(self.poll_interval, max(0.01, deadline - time.monotonic())))
        finally:
            with self._state_lock:
                self._transitions.pop(model.id, None)

        return self._build_model_dict(model)

    def start_model(self, model_id: str) -> dict[str, Any]:
        cfg = self.get_config()
        model = next((m for m in cfg.models if m.id == model_id), None)
        if model is None:
            raise PluginError(HTTPStatus.NOT_FOUND, "Unknown model")

        with self._lifecycle_lock:
            healthy, _ = self._probe_model_health(model)
            if healthy:
                return {"model": self._build_model_dict(model)}

            if model.exclusive_group is not None:
                for peer in cfg.models:
                    if (
                        peer.id != model.id
                        and peer.exclusive_group == model.exclusive_group
                    ):
                        peer_up, _ = self._probe_model_health(peer)
                        if peer_up:
                            self._stop_model_locked(peer)

            with self._state_lock:
                self._transitions[model.id] = "starting"
            try:
                deadline = time.monotonic() + model.start_timeout_seconds
                proc = self._run_command(
                    model.start_cmd, model.start_timeout_seconds, "model start"
                )
                if proc.returncode != 0:
                    sys.stderr.write(
                        f"[shell-models] Start command failed for {model.id} "
                        f"(rc={proc.returncode}): {proc.stderr.strip()}\n"
                    )
                    raise PluginError(HTTPStatus.BAD_GATEWAY, "Failed to start model")

                while True:
                    is_up, _ = self._probe_model_health(model)
                    if is_up:
                        break
                    if time.monotonic() >= deadline:
                        raise PluginError(
                            HTTPStatus.GATEWAY_TIMEOUT,
                            "Timed out waiting for model to start",
                        )
                    time.sleep(
                        min(self.poll_interval, max(0.01, deadline - time.monotonic()))
                    )
            finally:
                with self._state_lock:
                    self._transitions.pop(model.id, None)

            return {"model": self._build_model_dict(model)}

    def stop_model(self, model_id: str) -> dict[str, Any]:
        cfg = self.get_config()
        model = next((m for m in cfg.models if m.id == model_id), None)
        if model is None:
            raise PluginError(HTTPStatus.NOT_FOUND, "Unknown model")

        with self._lifecycle_lock:
            return {"model": self._stop_model_locked(model)}

    def invoke_control(self, control_id: str, body: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_config()
        control = next((c for c in cfg.controls if c.id == control_id), None)
        if control is None:
            raise PluginError(HTTPStatus.NOT_FOUND, "Unknown control")

        status_by_id: dict[str, str] = {}
        if control.model_id is not None:
            linked = next((m for m in cfg.models if m.id == control.model_id), None)
            if linked is None:
                raise PluginError(
                    HTTPStatus.CONFLICT, "Target model is not running"
                )
            linked_state = self._build_model_dict(linked)
            status_by_id[linked.id] = linked_state["status"]
            if linked_state["status"] != "running":
                raise PluginError(
                    HTTPStatus.CONFLICT, "Target model is not running"
                )

        value = body.get("value", _MISSING)
        if control.kind == "toggle":
            if not isinstance(value, bool):
                raise PluginError(
                    HTTPStatus.BAD_REQUEST, "Toggle control requires a boolean value"
                )
        elif control.kind == "select":
            allowed_values = {opt["value"] for opt in control.options}
            if not isinstance(value, str) or value not in allowed_values:
                raise PluginError(
                    HTTPStatus.BAD_REQUEST,
                    "Select control requires a valid option value",
                )

        with self._control_lock:
            if control.driver_type == "http":
                self._apply_http_control(control, value)
            else:
                self._apply_exec_control(control, value)

        return {"control": self._build_control_dict(control, status_by_id)}

    def _apply_http_control(self, control: ControlConfig, value: Any) -> None:
        driver = control.http_driver
        assert driver is not None
        if control.kind == "toggle":
            payload = driver.body_on if value else driver.body_off
        elif control.kind == "action":
            payload = driver.action_body
        else:
            payload = driver.select_bodies[str(value)]

        try:
            status, _ = self._http_json(
                driver.apply_method,
                driver.apply_url,
                payload=payload,
                timeout=driver.apply_timeout_seconds,
            )
        except urllib.error.HTTPError as exc:
            sys.stderr.write(
                f"[shell-models] HTTP control {control.id} returned {exc.code}\n"
            )
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Control target returned an error"
            ) from exc
        except TimeoutError as exc:
            sys.stderr.write(f"[shell-models] HTTP control {control.id} timed out\n")
            raise PluginError(
                HTTPStatus.GATEWAY_TIMEOUT, "Control request timed out"
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            sys.stderr.write(
                f"[shell-models] HTTP control {control.id} unreachable: {exc}\n"
            )
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Control target is unreachable"
            ) from exc

        if not (200 <= status < 300):
            sys.stderr.write(
                f"[shell-models] HTTP control {control.id} returned non-2xx status {status}\n"
            )
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Control target returned an error"
            )

    def _apply_exec_control(self, control: ControlConfig, value: Any) -> None:
        driver = control.exec_driver
        assert driver is not None
        if control.kind == "toggle":
            cmd = driver.on_cmd if value else driver.off_cmd
        elif control.kind == "action":
            cmd = driver.run_cmd
        else:
            cmd = driver.select_commands[str(value)]
        assert cmd is not None

        proc = self._run_command(
            cmd, driver.timeout_seconds, f"control {control.id}"
        )
        if proc.returncode != 0:
            sys.stderr.write(
                f"[shell-models] Exec control {control.id} failed "
                f"(rc={proc.returncode}): {proc.stderr.strip()}\n"
            )
            raise PluginError(HTTPStatus.BAD_GATEWAY, "Control execution failed")


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        plugin: ShellModelsPlugin,
        token: str,
    ) -> None:
        host = server_address[0]
        try:
            if ipaddress.ip_address(host).version == 6:
                self.address_family = socket.AF_INET6
        except ValueError:
            self.address_family = socket.AF_INET
        self.plugin = plugin
        self.auth_token = token
        super().__init__(server_address, request_handler_class)


class _ShellPluginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected: str = self.server.auth_token  # type: ignore[attr-defined]
        if not expected:
            return True
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "Unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return False
        provided = auth_header[len("Bearer ") :]
        if not hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "Unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return False
        return True

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return {}
        try:
            length = int(length_header)
        except ValueError as exc:
            raise PluginError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise PluginError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body too large"
            )
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PluginError(HTTPStatus.BAD_REQUEST, "Invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise PluginError(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        path = urllib.parse.urlsplit(self.path).path
        plugin: ShellModelsPlugin = self.server.plugin  # type: ignore[attr-defined]
        try:
            if path == "/v1/state":
                self._send_json(HTTPStatus.OK, plugin.get_state())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except PluginError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # pragma: no cover - defensive fallback
            sys.stderr.write(f"[shell-models] Unexpected error on GET {path}: {exc}\n")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal plugin error"}
            )

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        path = urllib.parse.urlsplit(self.path).path
        segments = [seg for seg in path.split("/") if seg]
        plugin: ShellModelsPlugin = self.server.plugin  # type: ignore[attr-defined]
        try:
            if (
                len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "models"
                and segments[3] in ("start", "stop")
            ):
                model_id = urllib.parse.unquote(segments[2])
                if "/" in model_id or not model_id:
                    raise PluginError(HTTPStatus.BAD_REQUEST, "Invalid model id")
                _ = self._read_json_body()
                if segments[3] == "start":
                    self._send_json(HTTPStatus.OK, plugin.start_model(model_id))
                else:
                    self._send_json(HTTPStatus.OK, plugin.stop_model(model_id))
                return

            if len(segments) == 3 and segments[0] == "v1" and segments[1] == "controls":
                control_id = urllib.parse.unquote(segments[2])
                if "/" in control_id or not control_id:
                    raise PluginError(HTTPStatus.BAD_REQUEST, "Invalid control id")
                body = self._read_json_body()
                self._send_json(
                    HTTPStatus.OK, plugin.invoke_control(control_id, body)
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except PluginError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # pragma: no cover - defensive fallback
            sys.stderr.write(f"[shell-models] Unexpected error on POST {path}: {exc}\n")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal plugin error"}
            )

    def do_PUT(self) -> None:
        if not self._check_auth():
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})

    def do_DELETE(self) -> None:
        if not self._check_auth():
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})

    def do_PATCH(self) -> None:
        if not self._check_auth():
            return
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})


def create_server(
    *,
    config_path: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str = "",
    probe_timeout: float = 2.0,
    poll_interval: float = 0.2,
) -> _LoopbackHTTPServer:
    """Create a loopback-bound Protocol v1 HTTP server driven by a JSON config file."""
    safe_host = validate_loopback_host(host)
    plugin = ShellModelsPlugin(
        config_path=config_path,
        probe_timeout=probe_timeout,
        poll_interval=poll_interval,
    )
    return _LoopbackHTTPServer(
        (safe_host, int(port)),
        _ShellPluginHandler,
        plugin=plugin,
        token=token or "",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Web Canvas Protocol v1 config-driven local model lifecycle & control plugin."
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to JSON plugin configuration file (hot-reloaded on mtime change).",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Loopback bind address (default: {DEFAULT_HOST}). Non-loopback rejected.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"TCP port to listen on (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Optional Bearer token (overrides --token-env).",
    )
    parser.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help=f"Environment variable holding optional Bearer token (default: {DEFAULT_TOKEN_ENV}).",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=2.0,
        help="Timeout in seconds for model health probes (default: 2.0).",
    )
    return parser


def resolve_token(token: str | None, token_env: str | None) -> str:
    if token is not None:
        return token.strip()
    if token_env:
        return os.environ.get(token_env, "").strip()
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    token = resolve_token(args.token, args.token_env)
    try:
        server = create_server(
            config_path=args.config,
            host=args.host,
            port=args.port,
            token=token,
            probe_timeout=args.probe_timeout,
        )
    except ValueError as exc:
        sys.stderr.write(f"[shell-models] Configuration error: {exc}\n")
        return 2

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    bound_host, bound_port = server.server_address[:2]
    sys.stderr.write(
        f"[shell-models] Listening on http://{bound_host}:{bound_port} "
        f"(auth={'on' if token else 'off'})\n"
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
