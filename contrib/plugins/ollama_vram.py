#!/usr/bin/env python3
"""Zero-dependency HTTP Model Lifecycle & Control Plugin (Protocol v1) for Ollama.

Exposes installed and VRAM-loaded Ollama models over loopback HTTP so Web Canvas
can display VRAM badges, warm/load models on demand, unload models immediately
via `keep_alive: 0`, and unload all loaded models from Settings.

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
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9101
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_KEEP_ALIVE = "30m"
DEFAULT_TOKEN_ENV = "WEB_CANVAS_PLUGIN_TOKEN"
DEFAULT_PLUGIN_ID = "ollama-vram"
DEFAULT_PLUGIN_NAME = "Ollama VRAM"
MAX_BODY_BYTES = 64 * 1024
MAX_MODELS = 32
MAX_LABEL_LEN = 80
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
VALID_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
NON_ID_CHARS_RE = re.compile(r"[^a-zA-Z0-9_-]+")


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
    lower = candidate.lower()
    if lower in LOOPBACK_HOSTS:
        return candidate
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise ValueError(f"Non-loopback host rejected: {host!r}") from exc
    if not addr.is_loopback:
        raise ValueError(f"Non-loopback host rejected: {host!r}")
    return candidate


def validate_loopback_url(url: str, field_name: str = "url") -> str:
    """Validate that an HTTP(S) URL points strictly to a loopback host."""
    raw = (url or "").strip()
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
    if parsed.query or parsed.fragment:
        raise ValueError(f"Invalid {field_name}: query and fragment are not allowed")
    hostname = (parsed.hostname or "").lower()
    if hostname not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Invalid {field_name}: host must be localhost, 127.0.0.1, or ::1"
        )
    return raw.rstrip("/")


def normalize_ollama_url(raw_url: str) -> str:
    """Normalize OLLAMA_HOST-style values (with or without scheme) and validate loopback."""
    candidate = (raw_url or "").strip()
    if not candidate:
        candidate = DEFAULT_OLLAMA_URL
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    return validate_loopback_url(candidate, field_name="ollama_url")


def validate_plugin_id(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or not VALID_ID_RE.match(cleaned):
        raise ValueError("plugin_id must match ^[a-zA-Z0-9_-]+$")
    return cleaned


def _slugify_model_name(name: str) -> str:
    slug = NON_ID_CHARS_RE.sub("-", name).strip("-")
    if not slug:
        slug = "model"
    return slug[:64]


def format_vram_badge(size_vram: Any) -> str | None:
    """Format Ollama `size_vram` bytes into a compact badge string."""
    if isinstance(size_vram, bool) or not isinstance(size_vram, (int, float)):
        return None
    if size_vram <= 0:
        return None
    gib = 1024 ** 3
    mib = 1024 ** 2
    if size_vram >= gib:
        return f"{size_vram / gib:.1f} GB VRAM"
    if size_vram >= mib:
        return f"{round(size_vram / mib)} MB VRAM"
    return f"{int(size_vram)} B VRAM"


class OllamaVramPlugin:
    """Core logic for Protocol v1 over a local Ollama daemon."""

    def __init__(
        self,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        keep_alive: str | int = DEFAULT_KEEP_ALIVE,
        plugin_id: str = DEFAULT_PLUGIN_ID,
        plugin_name: str = DEFAULT_PLUGIN_NAME,
        probe_timeout: float = 5.0,
        action_timeout: float = 120.0,
    ) -> None:
        self.ollama_url = normalize_ollama_url(ollama_url)
        self.keep_alive = keep_alive
        self.plugin_id = validate_plugin_id(plugin_id)
        self.plugin_name = (plugin_name or DEFAULT_PLUGIN_NAME).strip()[:MAX_LABEL_LEN]
        self.probe_timeout = max(0.5, float(probe_timeout))
        self.action_timeout = max(1.0, float(action_timeout))
        self._opener = _build_http_opener()
        self._state_lock = threading.Lock()
        self._mutation_lock = threading.Lock()
        self._transitions: dict[str, str] = {}

    def _ollama_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.ollama_url}{path}"
        data: bytes | None = None
        headers: dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        effective_timeout = timeout if timeout is not None else self.probe_timeout
        try:
            with self._opener.open(req, timeout=effective_timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            sys.stderr.write(
                f"[ollama-vram] Ollama HTTP {exc.code} on {method} {path}\n"
            )
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Ollama daemon returned an error"
            ) from exc
        except TimeoutError as exc:
            sys.stderr.write(f"[ollama-vram] Ollama timeout on {method} {path}\n")
            raise PluginError(
                HTTPStatus.GATEWAY_TIMEOUT, "Timed out communicating with Ollama"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            sys.stderr.write(f"[ollama-vram] Ollama unreachable on {method} {path}: {exc}\n")
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Ollama daemon is unreachable"
            ) from exc

        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[ollama-vram] Invalid JSON from Ollama on {path}\n")
            raise PluginError(
                HTTPStatus.BAD_GATEWAY, "Invalid response from Ollama daemon"
            ) from exc
        if not isinstance(parsed, dict):
            return {}
        return parsed

    def _discover_models(self) -> tuple[list[dict[str, Any]], dict[str, str], int]:
        """Fetch /api/tags and /api/ps and build Protocol v1 model records.

        Returns `(models_list, id_to_ollama_name, running_count)`.
        """
        tags_resp = self._ollama_request("GET", "/api/tags", timeout=self.probe_timeout)
        ps_resp = self._ollama_request("GET", "/api/ps", timeout=self.probe_timeout)

        running_by_name: dict[str, dict[str, Any]] = {}
        for item in ps_resp.get("models") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                name = item["name"].strip()
                if name:
                    running_by_name[name] = item

        names_set: set[str] = set(running_by_name.keys())
        for item in tags_resp.get("models") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                name = item["name"].strip()
                if name:
                    names_set.add(name)

        sorted_names = sorted(names_set)[:MAX_MODELS]
        with self._state_lock:
            transitions_snapshot = dict(self._transitions)

        used_ids: set[str] = set()
        id_to_name: dict[str, str] = {}
        models: list[dict[str, Any]] = []
        running_count = 0

        for name in sorted_names:
            base_slug = _slugify_model_name(name)
            model_id = base_slug
            suffix = 2
            while model_id in used_ids:
                tail = f"-{suffix}"
                model_id = f"{base_slug[: max(1, 64 - len(tail))]}{tail}"
                suffix += 1
            used_ids.add(model_id)
            id_to_name[model_id] = name

            ps_entry = running_by_name.get(name)
            is_running = ps_entry is not None
            if is_running:
                running_count += 1

            status = transitions_snapshot.get(name)
            if status is None:
                status = "running" if is_running else "stopped"

            badges: list[str] = []
            if ps_entry is not None:
                vram_badge = format_vram_badge(ps_entry.get("size_vram"))
                if vram_badge:
                    badges.append(vram_badge)

            models.append(
                {
                    "id": model_id,
                    "label": name[:MAX_LABEL_LEN],
                    "provider": "ollama",
                    "baseUrl": f"{self.ollama_url}/v1",
                    "model": name,
                    "status": status,
                    "badges": badges,
                }
            )

        return models, id_to_name, running_count

    def _build_unload_all_control(self, running_count: int) -> dict[str, Any]:
        return {
            "id": "unload-all",
            "label": "Unload VRAM",
            "kind": "action",
            "placement": ["settings"],
            "provider": "ollama",
            "disabled": running_count == 0,
            "description": "Unload all running Ollama models from VRAM",
        }

    def get_state(self) -> dict[str, Any]:
        models, _, running_count = self._discover_models()
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "plugin": {"id": self.plugin_id, "name": self.plugin_name},
            "models": models,
            "controls": [self._build_unload_all_control(running_count)],
        }

    def _resolve_model(self, model_id: str) -> tuple[str, str]:
        """Resolve a Protocol v1 model_id (or exact Ollama name) to `(model_id, ollama_name)`."""
        models, id_to_name, _ = self._discover_models()
        if model_id in id_to_name:
            return model_id, id_to_name[model_id]
        for model in models:
            if model["model"] == model_id:
                return model["id"], model["model"]
        raise PluginError(HTTPStatus.NOT_FOUND, "Unknown model")

    def start_model(self, model_id: str) -> dict[str, Any]:
        with self._mutation_lock:
            resolved_id, ollama_name = self._resolve_model(model_id)
            with self._state_lock:
                self._transitions[ollama_name] = "starting"
            try:
                self._ollama_request(
                    "POST",
                    "/api/generate",
                    payload={
                        "model": ollama_name,
                        "prompt": "",
                        "keep_alive": self.keep_alive,
                        "stream": False,
                    },
                    timeout=self.action_timeout,
                )
            finally:
                with self._state_lock:
                    self._transitions.pop(ollama_name, None)

            models, _, _ = self._discover_models()
            for model in models:
                if model["id"] == resolved_id:
                    return {"model": model}
            return {
                "model": {
                    "id": resolved_id,
                    "label": ollama_name[:MAX_LABEL_LEN],
                    "provider": "ollama",
                    "baseUrl": f"{self.ollama_url}/v1",
                    "model": ollama_name,
                    "status": "running",
                    "badges": [],
                }
            }

    def stop_model(self, model_id: str) -> dict[str, Any]:
        with self._mutation_lock:
            resolved_id, ollama_name = self._resolve_model(model_id)
            with self._state_lock:
                self._transitions[ollama_name] = "stopping"
            try:
                self._ollama_request(
                    "POST",
                    "/api/generate",
                    payload={
                        "model": ollama_name,
                        "prompt": "",
                        "keep_alive": 0,
                        "stream": False,
                    },
                    timeout=self.action_timeout,
                )
            finally:
                with self._state_lock:
                    self._transitions.pop(ollama_name, None)

            models, _, _ = self._discover_models()
            for model in models:
                if model["id"] == resolved_id:
                    return {"model": model}
            return {
                "model": {
                    "id": resolved_id,
                    "label": ollama_name[:MAX_LABEL_LEN],
                    "provider": "ollama",
                    "baseUrl": f"{self.ollama_url}/v1",
                    "model": ollama_name,
                    "status": "stopped",
                    "badges": [],
                }
            }

    def invoke_control(self, control_id: str, _body: dict[str, Any]) -> dict[str, Any]:
        if control_id != "unload-all":
            raise PluginError(HTTPStatus.NOT_FOUND, "Unknown control")

        with self._mutation_lock:
            ps_resp = self._ollama_request("GET", "/api/ps", timeout=self.probe_timeout)
            running_names: list[str] = []
            for item in ps_resp.get("models") or []:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    name = item["name"].strip()
                    if name and name not in running_names:
                        running_names.append(name)

            for name in running_names:
                with self._state_lock:
                    self._transitions[name] = "stopping"
                try:
                    self._ollama_request(
                        "POST",
                        "/api/generate",
                        payload={
                            "model": name,
                            "prompt": "",
                            "keep_alive": 0,
                            "stream": False,
                        },
                        timeout=self.action_timeout,
                    )
                finally:
                    with self._state_lock:
                        self._transitions.pop(name, None)

            _, _, running_count = self._discover_models()
            return {"control": self._build_unload_all_control(running_count)}


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        plugin: OllamaVramPlugin,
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


class _OllamaPluginHandler(BaseHTTPRequestHandler):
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
        plugin: OllamaVramPlugin = self.server.plugin  # type: ignore[attr-defined]
        try:
            if path == "/v1/state":
                self._send_json(HTTPStatus.OK, plugin.get_state())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except PluginError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # pragma: no cover - defensive fallback
            sys.stderr.write(f"[ollama-vram] Unexpected error on GET {path}: {exc}\n")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal plugin error"}
            )

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        path = urllib.parse.urlsplit(self.path).path
        segments = [seg for seg in path.split("/") if seg]
        plugin: OllamaVramPlugin = self.server.plugin  # type: ignore[attr-defined]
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
            sys.stderr.write(f"[ollama-vram] Unexpected error on POST {path}: {exc}\n")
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
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    keep_alive: str | int = DEFAULT_KEEP_ALIVE,
    token: str = "",
    plugin_id: str = DEFAULT_PLUGIN_ID,
    plugin_name: str = DEFAULT_PLUGIN_NAME,
    probe_timeout: float = 5.0,
    action_timeout: float = 120.0,
) -> _LoopbackHTTPServer:
    """Create a loopback-bound Protocol v1 HTTP server for Ollama VRAM management."""
    safe_host = validate_loopback_host(host)
    plugin = OllamaVramPlugin(
        ollama_url=ollama_url,
        keep_alive=keep_alive,
        plugin_id=plugin_id,
        plugin_name=plugin_name,
        probe_timeout=probe_timeout,
        action_timeout=action_timeout,
    )
    return _LoopbackHTTPServer(
        (safe_host, int(port)),
        _OllamaPluginHandler,
        plugin=plugin,
        token=token or "",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Web Canvas Protocol v1 sidecar plugin for Ollama VRAM lifecycle."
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
        "--ollama-url",
        default=os.environ.get("OLLAMA_HOST", DEFAULT_OLLAMA_URL),
        help=f"Loopback Ollama base URL (default: OLLAMA_HOST or {DEFAULT_OLLAMA_URL}).",
    )
    parser.add_argument(
        "--keep-alive",
        default=DEFAULT_KEEP_ALIVE,
        help=f"Ollama keep_alive duration on model start (default: {DEFAULT_KEEP_ALIVE}).",
    )
    parser.add_argument(
        "--plugin-id",
        default=DEFAULT_PLUGIN_ID,
        help=f"Plugin ID reported in /v1/state (default: {DEFAULT_PLUGIN_ID}).",
    )
    parser.add_argument(
        "--plugin-name",
        default=DEFAULT_PLUGIN_NAME,
        help=f"Plugin display name (default: {DEFAULT_PLUGIN_NAME}).",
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
        default=5.0,
        help="Timeout in seconds for Ollama /api/tags and /api/ps probes (default: 5.0).",
    )
    parser.add_argument(
        "--action-timeout",
        type=float,
        default=120.0,
        help="Timeout in seconds for Ollama model load/unload calls (default: 120.0).",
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
            host=args.host,
            port=args.port,
            ollama_url=args.ollama_url,
            keep_alive=args.keep_alive,
            token=token,
            plugin_id=args.plugin_id,
            plugin_name=args.plugin_name,
            probe_timeout=args.probe_timeout,
            action_timeout=args.action_timeout,
        )
    except ValueError as exc:
        sys.stderr.write(f"[ollama-vram] Configuration error: {exc}\n")
        return 2

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    bound_host, bound_port = server.server_address[:2]
    sys.stderr.write(
        f"[ollama-vram] Listening on http://{bound_host}:{bound_port} "
        f"(ollama={server.plugin.ollama_url}, auth={'on' if token else 'off'})\n"
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
