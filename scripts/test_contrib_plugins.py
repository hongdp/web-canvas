"""End-to-end and unit tests for contrib/plugins reference sidecars (Protocol v1)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRIB_PLUGINS_DIR = REPO_ROOT / "contrib" / "plugins"
OLLAMA_PLUGIN_PATH = CONTRIB_PLUGINS_DIR / "ollama_vram.py"
SHELL_PLUGIN_PATH = CONTRIB_PLUGINS_DIR / "shell_models.py"

VALID_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
ALLOWED_STATUSES = {"running", "stopped", "starting", "stopping"}
ALLOWED_PROVIDERS = {
    "gemini",
    "openai",
    "anthropic",
    "grok",
    "ollama",
    "runpod",
    "moonshot",
    "fireworks",
}
ALLOWED_KINDS = {"toggle", "action", "select"}
ALLOWED_PLACEMENTS = {"header", "settings"}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ollama_vram = _load_module("contrib_ollama_vram", OLLAMA_PLUGIN_PATH)
shell_models = _load_module("contrib_shell_models", SHELL_PLUGIN_PATH)


def _http_call(
    base_url: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    token: str | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any], Any]:
    headers: dict[str, str] = {"Accept": "application/json"}
    data: bytes | None = None
    if raw_body is not None:
        data = raw_body
        headers["Content-Type"] = "application/json"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        f"{base_url}{path}", data=data, headers=headers, method=method
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10.0) as resp:
            raw = resp.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return int(resp.status), dict(resp.headers.items()), parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw.decode("utf-8", errors="replace")}
        return int(exc.code), dict(exc.headers.items()), parsed


def _assert_protocol_v1_state(state: dict[str, Any]) -> None:
    assert state["protocolVersion"] == 1
    plugin = state["plugin"]
    assert isinstance(plugin, dict)
    assert VALID_ID_RE.match(plugin["id"])
    assert isinstance(plugin["name"], str) and 0 < len(plugin["name"]) <= 80

    assert isinstance(state["models"], list) and len(state["models"]) <= 32
    for model in state["models"]:
        assert VALID_ID_RE.match(model["id"])
        assert isinstance(model["label"], str) and 0 < len(model["label"]) <= 80
        assert model["provider"] in ALLOWED_PROVIDERS
        assert isinstance(model["baseUrl"], str) and model["baseUrl"].startswith(
            ("http://", "https://")
        )
        assert isinstance(model["model"], str) and model["model"]
        assert model["status"] in ALLOWED_STATUSES
        badges = model.get("badges", [])
        assert isinstance(badges, list) and len(badges) <= 4
        for badge in badges:
            assert isinstance(badge, str) and len(badge) <= 32

    assert isinstance(state["controls"], list) and len(state["controls"]) <= 32
    for ctrl in state["controls"]:
        assert VALID_ID_RE.match(ctrl["id"])
        assert isinstance(ctrl["label"], str) and 0 < len(ctrl["label"]) <= 80
        assert ctrl["kind"] in ALLOWED_KINDS
        assert isinstance(ctrl["placement"], list) and ctrl["placement"]
        assert set(ctrl["placement"]).issubset(ALLOWED_PLACEMENTS)
        assert isinstance(ctrl["disabled"], bool)
        if "provider" in ctrl:
            assert ctrl["provider"] in ALLOWED_PROVIDERS
        if "modelId" in ctrl:
            assert VALID_ID_RE.match(ctrl["modelId"])
        if "description" in ctrl:
            assert isinstance(ctrl["description"], str) and len(ctrl["description"]) <= 160
        if ctrl["kind"] == "select":
            options = ctrl.get("options", [])
            assert isinstance(options, list) and 0 < len(options) <= 16
            for opt in options:
                assert 0 < len(opt["value"]) <= 64
                assert 0 < len(opt["label"]) <= 64


def _start_bg_server(server: ThreadingHTTPServer) -> tuple[str, threading.Thread]:
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://{host}:{port}", thread


def _stop_bg_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5.0)


def _write_script(path: Path, content: str) -> str:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)
    return str(path)


# ── Zero-dependency stdlib-only check ────────────────────────────────────────


@pytest.mark.parametrize("plugin_path", [OLLAMA_PLUGIN_PATH, SHELL_PLUGIN_PATH])
def test_plugins_use_stdlib_only(plugin_path: Path) -> None:
    tree = ast.parse(plugin_path.read_text(encoding="utf-8"), filename=str(plugin_path))
    stdlib_names = set(sys.stdlib_module_names)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    non_stdlib = imported - stdlib_names
    assert not non_stdlib, f"{plugin_path.name} imports non-stdlib modules: {non_stdlib}"


# ── Mock Ollama Daemon ───────────────────────────────────────────────────────


class _MockOllamaState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.installed: list[str] = [
            "example-model:latest",
            "example-coder:7b",
            "example.small:q4_0",
        ]
        self.vram_sizes: dict[str, int] = {
            "example-model:latest": int(8.4 * (1024 ** 3)),
            "example-coder:7b": int(4.2 * (1024 ** 3)),
            "example.small:q4_0": 512 * (1024 ** 2),
        }
        self.loaded: set[str] = {"example-model:latest"}
        self.generate_calls: list[dict[str, Any]] = []
        self.redirect_to_external: bool = False


def _make_mock_ollama_server(state: _MockOllamaState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if state.redirect_to_external:
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "http://example.com/evil")
                self.end_headers()
                return
            with state.lock:
                if self.path == "/api/tags":
                    self._send_json(
                        HTTPStatus.OK,
                        {"models": [{"name": n} for n in state.installed]},
                    )
                    return
                if self.path == "/api/ps":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "models": [
                                {
                                    "name": n,
                                    "size_vram": state.vram_sizes.get(n, 0),
                                }
                                for n in sorted(state.loaded)
                            ]
                        },
                    )
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            if self.path == "/api/generate":
                with state.lock:
                    state.generate_calls.append(payload)
                    model = payload.get("model", "")
                    if model not in state.installed:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "missing"})
                        return
                    keep_alive = payload.get("keep_alive")
                    if keep_alive == 0 or keep_alive == "0":
                        state.loaded.discard(model)
                    else:
                        state.loaded.add(model)
                self._send_json(HTTPStatus.OK, {"done": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    class Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return Server(("127.0.0.1", 0), Handler)


# ── Ollama Plugin Tests ──────────────────────────────────────────────────────


def test_ollama_vram_lifecycle_vram_badges_and_unload_all() -> None:
    mock_state = _MockOllamaState()
    ollama_srv = _make_mock_ollama_server(mock_state)
    ollama_url, ollama_thread = _start_bg_server(ollama_srv)

    plugin_srv = ollama_vram.create_server(
        host="127.0.0.1",
        port=0,
        ollama_url=ollama_url,
        keep_alive="45m",
        token="secret-ollama-token",
    )
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        # Auth checks
        code, _, _ = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.UNAUTHORIZED
        code, _, _ = _http_call(
            plugin_url, "GET", "/v1/state", token="wrong-token"
        )
        assert code == HTTPStatus.UNAUTHORIZED

        # Initial /v1/state
        code, _, state = _http_call(
            plugin_url, "GET", "/v1/state", token="secret-ollama-token"
        )
        assert code == HTTPStatus.OK
        _assert_protocol_v1_state(state)
        assert state["plugin"] == {"id": "ollama-vram", "name": "Ollama VRAM"}

        by_model = {m["model"]: m for m in state["models"]}
        assert set(by_model.keys()) == {
            "example-model:latest",
            "example-coder:7b",
            "example.small:q4_0",
        }
        running_m = by_model["example-model:latest"]
        assert running_m["status"] == "running"
        assert running_m["baseUrl"] == f"{ollama_url}/v1"
        assert running_m["provider"] == "ollama"
        assert running_m["badges"] == ["8.4 GB VRAM"]
        assert VALID_ID_RE.match(running_m["id"])

        stopped_m = by_model["example-coder:7b"]
        assert stopped_m["status"] == "stopped"
        assert stopped_m["badges"] == []

        unload_ctrl = state["controls"][0]
        assert unload_ctrl["id"] == "unload-all"
        assert unload_ctrl["label"] == "Unload VRAM"
        assert unload_ctrl["kind"] == "action"
        assert unload_ctrl["placement"] == ["settings"]
        assert unload_ctrl["provider"] == "ollama"
        assert unload_ctrl["disabled"] is False

        # Start stopped model (loads with configured keep_alive="45m")
        code, _, started = _http_call(
            plugin_url,
            "POST",
            f"/v1/models/{stopped_m['id']}/start",
            body={},
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.OK
        assert started["model"]["status"] == "running"
        assert started["model"]["badges"] == ["4.2 GB VRAM"]
        assert mock_state.generate_calls[-1]["model"] == "example-coder:7b"
        assert mock_state.generate_calls[-1]["keep_alive"] == "45m"

        # Start third model (MB VRAM badge)
        small_m = by_model["example.small:q4_0"]
        code, _, started_small = _http_call(
            plugin_url,
            "POST",
            f"/v1/models/{small_m['id']}/start",
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.OK
        assert started_small["model"]["badges"] == ["512 MB VRAM"]

        # Stop single model (keep_alive=0)
        code, _, stopped = _http_call(
            plugin_url,
            "POST",
            f"/v1/models/{running_m['id']}/stop",
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.OK
        assert stopped["model"]["status"] == "stopped"
        assert stopped["model"]["badges"] == []
        assert mock_state.generate_calls[-1]["model"] == "example-model:latest"
        assert mock_state.generate_calls[-1]["keep_alive"] == 0

        # Invoke unload-all control -> unloads remaining two running models
        code, _, ctrl_resp = _http_call(
            plugin_url,
            "POST",
            "/v1/controls/unload-all",
            body={},
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.OK
        assert ctrl_resp["control"]["id"] == "unload-all"
        assert ctrl_resp["control"]["disabled"] is True
        assert mock_state.loaded == set()

        # Unknown model / unknown control / unsupported method
        code, _, _ = _http_call(
            plugin_url,
            "POST",
            "/v1/models/does-not-exist/start",
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.NOT_FOUND
        code, _, _ = _http_call(
            plugin_url,
            "POST",
            "/v1/controls/unknown-ctrl",
            token="secret-ollama-token",
        )
        assert code == HTTPStatus.NOT_FOUND
        code, _, _ = _http_call(
            plugin_url, "DELETE", "/v1/state", token="secret-ollama-token"
        )
        assert code == HTTPStatus.METHOD_NOT_ALLOWED

        # Redirect from loopback to external host is blocked
        mock_state.redirect_to_external = True
        code, _, err = _http_call(
            plugin_url, "GET", "/v1/state", token="secret-ollama-token"
        )
        assert code == HTTPStatus.BAD_GATEWAY
        assert "example.com" not in json.dumps(err)
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
        _stop_bg_server(ollama_srv, ollama_thread)


def test_ollama_vram_loopback_and_ssrf_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    for bad_host in ("0.0.0.0", "::", "192.0.2.5", "example.com"):
        with pytest.raises(ValueError):
            ollama_vram.create_server(host=bad_host, port=0)

    for bad_url in (
        "http://example.com:11434",
        "http://198.51.100.2:11434",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:11434",
        "ftp://127.0.0.1:11434",
    ):
        with pytest.raises(ValueError):
            ollama_vram.create_server(ollama_url=bad_url, port=0)

    # Scheme-less OLLAMA_HOST normalization works for loopback
    assert (
        ollama_vram.normalize_ollama_url("127.0.0.1:11434")
        == "http://127.0.0.1:11434"
    )
    assert (
        ollama_vram.normalize_ollama_url("localhost:11434/")
        == "http://localhost:11434"
    )

    # Token resolution from environment and explicit override
    monkeypatch.setenv("WEB_CANVAS_PLUGIN_TOKEN", "env-tok")
    assert ollama_vram.resolve_token(None, "WEB_CANVAS_PLUGIN_TOKEN") == "env-tok"
    assert ollama_vram.resolve_token("cli-tok", "WEB_CANVAS_PLUGIN_TOKEN") == "cli-tok"

    # IPv6 loopback URLs accepted
    assert (
        ollama_vram.validate_loopback_url("http://[::1]:11434/")
        == "http://[::1]:11434"
    )
    assert (
        shell_models.validate_loopback_url("http://[::1]:8000/v1")
        == "http://[::1]:8000/v1"
    )


def test_ollama_vram_slug_collision_and_unreachable_daemon() -> None:
    mock_state = _MockOllamaState()
    mock_state.installed = ["example:tag", "example-tag"]
    mock_state.loaded = set()
    ollama_srv = _make_mock_ollama_server(mock_state)
    ollama_url, ollama_thread = _start_bg_server(ollama_srv)

    plugin_srv = ollama_vram.create_server(
        host="127.0.0.1", port=0, ollama_url=ollama_url, probe_timeout=1.0
    )
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        code, _, state = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.OK
        _assert_protocol_v1_state(state)
        ids = [m["id"] for m in state["models"]]
        assert len(ids) == 2 and len(set(ids)) == 2
        assert all(VALID_ID_RE.match(mid) for mid in ids)

        # Stop mock Ollama daemon -> plugin degrades to 502 cleanly
        _stop_bg_server(ollama_srv, ollama_thread)
        code, _, err = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.BAD_GATEWAY
        assert "error" in err
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
        if ollama_thread.is_alive():
            _stop_bg_server(ollama_srv, ollama_thread)


# ── Mock Local Model Server for shell_models.py ──────────────────────────────


class _MockModelBackend:
    """Loopback fake OpenAI/llama.cpp server toggled via a state flag file."""

    def __init__(self, flag_file: Path, model_name: str, n_ctx: int) -> None:
        self.flag_file = flag_file
        self.model_name = model_name
        self.n_ctx = n_ctx
        self.lock = threading.Lock()
        self.lora_scale: float = 0.0
        self.mode: str = "balanced"
        self.preset: str = "fast"
        self.action_count: int = 0

    def is_up(self) -> bool:
        return self.flag_file.exists()


def _make_mock_model_server(backend: _MockModelBackend) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if not backend.is_up():
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "stopped"})
                return
            with backend.lock:
                if self.path == "/v1/models":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": backend.model_name,
                                    "meta": {"n_ctx": backend.n_ctx},
                                }
                            ],
                        },
                    )
                    return
                if self.path == "/lora-adapters":
                    self._send_json(
                        HTTPStatus.OK,
                        [{"id": 0, "scale": backend.lora_scale}],
                    )
                    return
                if self.path == "/mode":
                    self._send_json(
                        HTTPStatus.OK,
                        {"data": [{"mode": backend.mode}]},
                    )
                    return
                if self.path == "/preset":
                    self._send_json(HTTPStatus.OK, {"preset": backend.preset})
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            if not backend.is_up():
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "stopped"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            with backend.lock:
                if self.path == "/lora-adapters":
                    backend.lora_scale = float(payload[0]["scale"])
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if self.path == "/mode":
                    backend.mode = str(payload["mode"])
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if self.path == "/preset":
                    backend.preset = str(payload["preset"])
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if self.path == "/flush-cache":
                    backend.action_count += 1
                    self._send_json(HTTPStatus.OK, {"flushed": backend.action_count})
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    class Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return Server(("127.0.0.1", 0), Handler)


def _make_flag_scripts(
    tmp_path: Path, name: str, flag_file: Path, delay_s: float = 0.0
) -> tuple[list[str], list[str]]:
    sleep_line = f"sleep {delay_s}\n" if delay_s > 0 else ""
    start_sh = _write_script(
        tmp_path / f"start_{name}.sh",
        f"#!/bin/sh\n{sleep_line}touch '{flag_file}'\n",
    )
    stop_sh = _write_script(
        tmp_path / f"stop_{name}.sh",
        f"#!/bin/sh\nrm -f '{flag_file}'\n",
    )
    return [start_sh], [stop_sh]


# ── Shell Models Plugin Tests ────────────────────────────────────────────────


def test_shell_models_exclusive_group_and_multi_gpu_independence(tmp_path: Path) -> None:
    """Models in the same exclusiveGroup swap cleanly; models without exclusiveGroup run independently."""
    flag_a = tmp_path / "model_a.up"
    flag_b = tmp_path / "model_b.up"
    flag_c = tmp_path / "model_c.up"

    back_a = _MockModelBackend(flag_a, "example-model-a", 65536)
    back_b = _MockModelBackend(flag_b, "example-model-b", 131072)
    back_c = _MockModelBackend(flag_c, "example-model-c", 32768)

    srv_a = _make_mock_model_server(back_a)
    srv_b = _make_mock_model_server(back_b)
    srv_c = _make_mock_model_server(back_c)
    url_a, th_a = _start_bg_server(srv_a)
    url_b, th_b = _start_bg_server(srv_b)
    url_c, th_c = _start_bg_server(srv_c)

    start_a, stop_a = _make_flag_scripts(tmp_path, "a", flag_a)
    start_b, stop_b = _make_flag_scripts(tmp_path, "b", flag_b)
    start_c, stop_c = _make_flag_scripts(tmp_path, "c", flag_c)

    config = {
        "plugin": {"id": "shell-models", "name": "Local Models"},
        "models": [
            {
                "id": "model-a",
                "label": "Example Model A",
                "provider": "ollama",
                "baseUrl": f"{url_a}/v1",
                "healthUrl": f"{url_a}/v1/models",
                "model": "example-model-a",
                "start": start_a,
                "stop": stop_a,
                "exclusiveGroup": "gpu0",
                "contextWindowFromModelsEndpoint": True,
                "startTimeoutSeconds": 10,
                "stopTimeoutSeconds": 10,
            },
            {
                "id": "model-b",
                "label": "Example Model B",
                "provider": "ollama",
                "baseUrl": f"{url_b}/v1",
                "healthUrl": f"{url_b}/v1/models",
                "model": "example-model-b",
                "start": start_b,
                "stop": stop_b,
                "exclusiveGroup": "gpu0",
                "contextWindowFromModelsEndpoint": True,
                "startTimeoutSeconds": 10,
                "stopTimeoutSeconds": 10,
            },
            {
                "id": "model-c",
                "label": "Example Model C",
                "provider": "openai",
                "baseUrl": f"{url_c}/v1",
                "healthUrl": f"{url_c}/v1/models",
                "model": "example-model-c",
                "start": start_c,
                "stop": stop_c,
                "contextWindowFromModelsEndpoint": True,
                "startTimeoutSeconds": 10,
                "stopTimeoutSeconds": 10,
            },
        ],
        "controls": [],
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")

    plugin_srv = shell_models.create_server(
        config_path=str(config_file),
        host="127.0.0.1",
        port=0,
        token="shell-secret",
        poll_interval=0.05,
    )
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        # Auth enforcement
        code, _, _ = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.UNAUTHORIZED
        code, _, _ = _http_call(plugin_url, "GET", "/v1/state", token="bad")
        assert code == HTTPStatus.UNAUTHORIZED

        # Start model-a -> running with 64K ctx badge
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/models/model-a/start", token="shell-secret"
        )
        assert code == HTTPStatus.OK
        assert resp["model"]["status"] == "running"
        assert "64K ctx" in resp["model"]["badges"]

        # Start model-c (no exclusiveGroup) -> BOTH model-a and model-c stay running
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/models/model-c/start", token="shell-secret"
        )
        assert code == HTTPStatus.OK
        assert resp["model"]["status"] == "running"
        assert "32K ctx" in resp["model"]["badges"]

        code, _, state = _http_call(
            plugin_url, "GET", "/v1/state", token="shell-secret"
        )
        assert code == HTTPStatus.OK
        _assert_protocol_v1_state(state)
        statuses = {m["id"]: m["status"] for m in state["models"]}
        assert statuses == {
            "model-a": "running",
            "model-b": "stopped",
            "model-c": "running",
        }

        # Start model-b (same exclusiveGroup "gpu0" as model-a):
        # model-a MUST be stopped, model-b becomes running (128K ctx), model-c stays running!
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/models/model-b/start", token="shell-secret"
        )
        assert code == HTTPStatus.OK
        assert resp["model"]["status"] == "running"
        assert "128K ctx" in resp["model"]["badges"]

        code, _, state = _http_call(
            plugin_url, "GET", "/v1/state", token="shell-secret"
        )
        statuses = {m["id"]: m["status"] for m in state["models"]}
        assert statuses == {
            "model-a": "stopped",
            "model-b": "running",
            "model-c": "running",
        }

        # Stop model-b explicitly
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/models/model-b/stop", token="shell-secret"
        )
        assert code == HTTPStatus.OK
        assert resp["model"]["status"] == "stopped"
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
        _stop_bg_server(srv_a, th_a)
        _stop_bg_server(srv_b, th_b)
        _stop_bg_server(srv_c, th_c)


def test_shell_models_http_and_exec_controls_and_disabled_when_stopped(
    tmp_path: Path,
) -> None:
    """Verify toggle/action/select for both HTTP and exec drivers + disabled-when-stopped 409."""
    model_flag = tmp_path / "example.up"
    backend = _MockModelBackend(model_flag, "example-model", 65536)
    model_srv = _make_mock_model_server(backend)
    model_url, model_thread = _start_bg_server(model_srv)

    start_cmd, stop_cmd = _make_flag_scripts(tmp_path, "example", model_flag)

    # Exec toggle files & scripts
    toggle_flag = tmp_path / "exec_toggle.flag"
    exec_toggle_probe = _write_script(
        tmp_path / "toggle_probe.sh",
        f"#!/bin/sh\nif [ -f '{toggle_flag}' ]; then echo on; else echo off; fi\n",
    )
    exec_toggle_on = _write_script(
        tmp_path / "toggle_on.sh", f"#!/bin/sh\ntouch '{toggle_flag}'\n"
    )
    exec_toggle_off = _write_script(
        tmp_path / "toggle_off.sh", f"#!/bin/sh\nrm -f '{toggle_flag}'\n"
    )

    # Exec action file & script
    action_log = tmp_path / "exec_action.log"
    exec_action_run = _write_script(
        tmp_path / "action_run.sh", f"#!/bin/sh\necho ran >> '{action_log}'\n"
    )

    # Exec select file & scripts
    select_file = tmp_path / "exec_select.val"
    select_file.write_text("low\n", encoding="utf-8")
    exec_select_probe = _write_script(
        tmp_path / "select_probe.sh", f"#!/bin/sh\ncat '{select_file}'\n"
    )
    exec_select_low = _write_script(
        tmp_path / "select_low.sh", f"#!/bin/sh\necho low > '{select_file}'\n"
    )
    exec_select_high = _write_script(
        tmp_path / "select_high.sh", f"#!/bin/sh\necho high > '{select_file}'\n"
    )

    config = {
        "plugin": {"id": "shell-models", "name": "Local Models"},
        "models": [
            {
                "id": "example-local",
                "label": "Example Local",
                "provider": "ollama",
                "baseUrl": f"{model_url}/v1",
                "healthUrl": f"{model_url}/v1/models",
                "model": "example-model",
                "start": start_cmd,
                "stop": stop_cmd,
                "startTimeoutSeconds": 10,
                "stopTimeoutSeconds": 10,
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
                "description": "Toggle LoRA adapter without restart",
                "driver": {
                    "type": "http",
                    "probe": {
                        "url": f"{model_url}/lora-adapters",
                        "path": "0.scale",
                        "truthyAbove": 0,
                    },
                    "apply": {
                        "method": "POST",
                        "url": f"{model_url}/lora-adapters",
                        "bodyOn": [{"id": 0, "scale": 1.0}],
                        "bodyOff": [{"id": 0, "scale": 0.0}],
                    },
                },
            },
            {
                "id": "mode-equals-toggle",
                "label": "Creative Mode",
                "kind": "toggle",
                "placement": ["settings"],
                "provider": "ollama",
                "modelId": "example-local",
                "driver": {
                    "type": "http",
                    "probe": {
                        "url": f"{model_url}/mode",
                        "path": "data.0.mode",
                        "equals": "creative",
                    },
                    "apply": {
                        "method": "POST",
                        "url": f"{model_url}/mode",
                        "bodyOn": {"mode": "creative"},
                        "bodyOff": {"mode": "balanced"},
                    },
                },
            },
            {
                "id": "http-action",
                "label": "Flush Cache",
                "kind": "action",
                "placement": ["settings"],
                "provider": "ollama",
                "modelId": "example-local",
                "driver": {
                    "type": "http",
                    "apply": {
                        "method": "POST",
                        "url": f"{model_url}/flush-cache",
                        "body": {"scope": "all"},
                    },
                },
            },
            {
                "id": "http-select",
                "label": "Preset",
                "kind": "select",
                "placement": ["header", "settings"],
                "provider": "ollama",
                "modelId": "example-local",
                "options": [
                    {"value": "fast", "label": "Fast"},
                    {"value": "quality", "label": "Quality"},
                ],
                "driver": {
                    "type": "http",
                    "probe": {"url": f"{model_url}/preset", "path": "preset"},
                    "apply": {
                        "method": "POST",
                        "url": f"{model_url}/preset",
                        "bodies": {
                            "fast": {"preset": "fast"},
                            "quality": {"preset": "quality"},
                        },
                    },
                },
            },
            {
                "id": "exec-toggle",
                "label": "Script Mode",
                "kind": "toggle",
                "placement": ["settings"],
                "driver": {
                    "type": "exec",
                    "probe": [exec_toggle_probe],
                    "on": [exec_toggle_on],
                    "off": [exec_toggle_off],
                },
            },
            {
                "id": "exec-action",
                "label": "Run Maintenance",
                "kind": "action",
                "placement": ["settings"],
                "driver": {"type": "exec", "run": [exec_action_run]},
            },
            {
                "id": "exec-select",
                "label": "Power Profile",
                "kind": "select",
                "placement": ["settings"],
                "options": [
                    {"value": "low", "label": "Low"},
                    {"value": "high", "label": "High"},
                ],
                "driver": {
                    "type": "exec",
                    "probe": [exec_select_probe],
                    "commands": {
                        "low": [exec_select_low],
                        "high": [exec_select_high],
                    },
                },
            },
        ],
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")

    plugin_srv = shell_models.create_server(
        config_path=str(config_file), port=0, poll_interval=0.05
    )
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        # While example-local is stopped, modelId-linked controls are disabled and return 409
        code, _, state = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.OK
        _assert_protocol_v1_state(state)
        ctrls = {c["id"]: c for c in state["controls"]}
        assert ctrls["adapter-toggle"]["disabled"] is True
        assert ctrls["mode-equals-toggle"]["disabled"] is True
        assert ctrls["http-action"]["disabled"] is True
        assert ctrls["http-select"]["disabled"] is True
        # Unlinked exec controls remain enabled
        assert ctrls["exec-toggle"]["disabled"] is False
        assert ctrls["exec-toggle"]["value"] is False
        assert ctrls["exec-select"]["disabled"] is False
        assert ctrls["exec-select"]["value"] == "low"

        code, _, _ = _http_call(
            plugin_url,
            "POST",
            "/v1/controls/adapter-toggle",
            body={"value": True},
        )
        assert code == HTTPStatus.CONFLICT

        # Start example-local
        code, _, _ = _http_call(plugin_url, "POST", "/v1/models/example-local/start")
        assert code == HTTPStatus.OK

        # HTTP toggle (truthyAbove)
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/adapter-toggle", body={"value": True}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is True
        assert backend.lora_scale == 1.0

        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/adapter-toggle", body={"value": False}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is False
        assert backend.lora_scale == 0.0

        # Invalid toggle value type -> 400
        code, _, _ = _http_call(
            plugin_url, "POST", "/v1/controls/adapter-toggle", body={"value": "yes"}
        )
        assert code == HTTPStatus.BAD_REQUEST

        # HTTP toggle (equals with nested path data.0.mode)
        code, _, resp = _http_call(
            plugin_url,
            "POST",
            "/v1/controls/mode-equals-toggle",
            body={"value": True},
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is True
        assert backend.mode == "creative"

        # HTTP action
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/http-action", body={}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["id"] == "http-action"
        assert backend.action_count == 1

        # HTTP select
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/http-select", body={"value": "quality"}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] == "quality"
        assert backend.preset == "quality"

        code, _, _ = _http_call(
            plugin_url, "POST", "/v1/controls/http-select", body={"value": "bogus"}
        )
        assert code == HTTPStatus.BAD_REQUEST

        # Exec toggle
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/exec-toggle", body={"value": True}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is True

        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/exec-toggle", body={"value": False}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is False

        # Exec action
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/exec-action", body={}
        )
        assert code == HTTPStatus.OK
        assert action_log.read_text(encoding="utf-8").strip() == "ran"

        # Exec select
        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/exec-select", body={"value": "high"}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] == "high"

        code, _, _ = _http_call(
            plugin_url, "POST", "/v1/controls/exec-select", body={"value": "invalid"}
        )
        assert code == HTTPStatus.BAD_REQUEST
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
        _stop_bg_server(model_srv, model_thread)


def test_shell_models_hot_reload_transition_and_error_sanitization(
    tmp_path: Path,
) -> None:
    """Verify hot-reload by mtime, concurrent 'starting' status, and zero leakage of paths/stderr."""
    flag_file = tmp_path / "slow.up"
    backend = _MockModelBackend(flag_file, "example-model", 65536)
    model_srv = _make_mock_model_server(backend)
    model_url, model_thread = _start_bg_server(model_srv)

    start_cmd, stop_cmd = _make_flag_scripts(tmp_path, "slow", flag_file, delay_s=0.35)
    secret_dir = tmp_path / "private_script_dir"
    secret_dir.mkdir()
    failing_script = _write_script(
        secret_dir / "fail_action.sh",
        "#!/bin/sh\necho 'TOP_SECRET_STDERR_DETAIL /var/private/key' >&2\nexit 1\n",
    )

    config: dict[str, Any] = {
        "plugin": {"id": "shell-models", "name": "Local Models v1"},
        "models": [
            {
                "id": "slow-local",
                "label": "Slow Local",
                "provider": "ollama",
                "baseUrl": f"{model_url}/v1",
                "healthUrl": f"{model_url}/v1/models",
                "model": "example-model",
                "start": start_cmd,
                "stop": stop_cmd,
                "startTimeoutSeconds": 10,
                "stopTimeoutSeconds": 10,
            }
        ],
        "controls": [
            {
                "id": "failing-action",
                "label": "Failing Action",
                "kind": "action",
                "placement": ["settings"],
                "driver": {"type": "exec", "run": [failing_script]},
            }
        ],
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")

    plugin_srv = shell_models.create_server(
        config_path=str(config_file), port=0, poll_interval=0.05
    )
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        # Concurrent start -> /v1/state observes "starting" without blocking
        start_result: dict[str, Any] = {}

        def _do_start() -> None:
            c, _, body = _http_call(
                plugin_url, "POST", "/v1/models/slow-local/start"
            )
            start_result["code"] = c
            start_result["body"] = body

        worker = threading.Thread(target=_do_start)
        worker.start()

        observed_starting = False
        for _ in range(25):
            _, _, st = _http_call(plugin_url, "GET", "/v1/state")
            if st["models"][0]["status"] == "starting":
                observed_starting = True
                break
            time.sleep(0.03)
        worker.join(timeout=10.0)
        assert observed_starting is True
        assert start_result["code"] == HTTPStatus.OK
        assert start_result["body"]["model"]["status"] == "running"

        # Failing exec control NEVER leaks script path or raw stderr in HTTP response
        code, _, err_body = _http_call(
            plugin_url, "POST", "/v1/controls/failing-action", body={}
        )
        assert code == HTTPStatus.BAD_GATEWAY
        serialized = json.dumps(err_body)
        assert "TOP_SECRET_STDERR_DETAIL" not in serialized
        assert "private_script_dir" not in serialized
        assert "fail_action.sh" not in serialized

        # Hot-reload by mtime: update plugin name and bump mtime
        config["plugin"]["name"] = "Local Models v2"
        config_file.write_text(json.dumps(config), encoding="utf-8")
        new_mtime = time.time() + 10
        os.utime(config_file, (new_mtime, new_mtime))

        code, _, state = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.OK
        assert state["plugin"]["name"] == "Local Models v2"

        # Corrupted config on hot-reload keeps last known good config
        config_file.write_text("{not valid json", encoding="utf-8")
        new_mtime += 10
        os.utime(config_file, (new_mtime, new_mtime))

        code, _, state = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.OK
        assert state["plugin"]["name"] == "Local Models v2"
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
        _stop_bg_server(model_srv, model_thread)


def test_shell_models_config_ssrf_and_command_validation(tmp_path: Path) -> None:
    valid_script = _write_script(tmp_path / "ok.sh", "#!/bin/sh\nexit 0\n")

    def _base_config() -> dict[str, Any]:
        return {
            "plugin": {"id": "shell-models", "name": "Local Models"},
            "models": [
                {
                    "id": "example-local",
                    "label": "Example Local",
                    "provider": "ollama",
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "healthUrl": "http://127.0.0.1:8000/v1/models",
                    "model": "example-model",
                    "start": [valid_script],
                    "stop": [valid_script],
                }
            ],
            "controls": [],
        }

    # Valid config passes
    parsed = shell_models.parse_config_dict(_base_config())
    assert len(parsed.models) == 1

    # Reject non-loopback bind host
    cfg_path = tmp_path / "valid.json"
    cfg_path.write_text(json.dumps(_base_config()), encoding="utf-8")
    with pytest.raises(ValueError):
        shell_models.create_server(config_path=str(cfg_path), host="0.0.0.0", port=0)

    # Reject non-loopback baseUrl
    bad = _base_config()
    bad["models"][0]["baseUrl"] = "http://example.com:8000/v1"
    with pytest.raises(ValueError):
        shell_models.parse_config_dict(bad)

    # Reject non-loopback healthUrl
    bad = _base_config()
    bad["models"][0]["healthUrl"] = "http://192.0.2.5:8000/v1/models"
    with pytest.raises(ValueError):
        shell_models.parse_config_dict(bad)

    # Reject non-loopback HTTP control probe / apply URLs
    bad = _base_config()
    bad["controls"] = [
        {
            "id": "c1",
            "label": "Bad Probe",
            "kind": "toggle",
            "placement": ["settings"],
            "driver": {
                "type": "http",
                "probe": {"url": "http://example.com/status", "path": "on"},
                "apply": {
                    "url": "http://127.0.0.1:8000/apply",
                    "bodyOn": {"on": True},
                    "bodyOff": {"on": False},
                },
            },
        }
    ]
    with pytest.raises(ValueError):
        shell_models.parse_config_dict(bad)

    bad = _base_config()
    bad["controls"] = [
        {
            "id": "c2",
            "label": "Bad Apply",
            "kind": "action",
            "placement": ["settings"],
            "driver": {
                "type": "http",
                "apply": {"url": "http://198.51.100.9:8000/apply", "body": {}},
            },
        }
    ]
    with pytest.raises(ValueError):
        shell_models.parse_config_dict(bad)

    # Reject relative, missing, empty, or non-list commands
    for bad_cmd in (
        [],
        "not-a-list",
        ["./relative.sh"],
        ["/nonexistent/path/to/script.sh"],
    ):
        bad = _base_config()
        bad["models"][0]["start"] = bad_cmd
        with pytest.raises(ValueError):
            shell_models.parse_config_dict(bad)


def test_shell_models_exec_exit_code_toggle_probe(tmp_path: Path) -> None:
    """Exec toggle probe using exit status only (silent stdout like `test -f`)."""
    flag = tmp_path / "silent.flag"
    probe = _write_script(tmp_path / "p.sh", f"#!/bin/sh\ntest -f '{flag}'\n")
    on = _write_script(tmp_path / "on.sh", f"#!/bin/sh\ntouch '{flag}'\n")
    off = _write_script(tmp_path / "off.sh", f"#!/bin/sh\nrm -f '{flag}'\n")

    cfg = {
        "plugin": {"id": "shell-models", "name": "Local Models"},
        "models": [],
        "controls": [
            {
                "id": "silent-toggle",
                "label": "Silent Toggle",
                "kind": "toggle",
                "placement": ["settings"],
                "driver": {"type": "exec", "probe": [probe], "on": [on], "off": [off]},
            }
        ],
    }
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    plugin_srv = shell_models.create_server(config_path=str(cfg_file), port=0)
    plugin_url, plugin_thread = _start_bg_server(plugin_srv)
    try:
        code, _, state = _http_call(plugin_url, "GET", "/v1/state")
        assert code == HTTPStatus.OK
        assert state["controls"][0]["value"] is False

        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/silent-toggle", body={"value": True}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is True

        code, _, resp = _http_call(
            plugin_url, "POST", "/v1/controls/silent-toggle", body={"value": False}
        )
        assert code == HTTPStatus.OK
        assert resp["control"]["value"] is False
    finally:
        _stop_bg_server(plugin_srv, plugin_thread)
