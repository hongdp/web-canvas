"""Tests for HTTP Model Lifecycle & Declarative Control Plugins (server_plugins.py)."""

import ast
import asyncio
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import api_server  # noqa: E402
import server_auth  # noqa: E402
import server_db  # noqa: E402
import server_generation  # noqa: E402
import server_plugins  # noqa: E402
import server_runs  # noqa: E402
import wc_providers.common  # noqa: E402


# ── Local fake plugin sidecar (ephemeral loopback HTTP server) ───────────────

class _FakePluginServer:
    """In-process loopback HTTP sidecar implementing Protocol v1 for tests."""

    def __init__(
        self,
        handler: Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Tuple[int, Any]],
    ) -> None:
        self._handler = handler
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class _ReqHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed_body: Optional[Dict[str, Any]] = None
                if raw_body:
                    try:
                        parsed_body = json.loads(raw_body.decode("utf-8"))
                    except Exception:
                        parsed_body = None
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append({
                    "method": method,
                    "path": self.path,
                    "headers": headers,
                    "body": parsed_body,
                })
                status, payload = outer._handler(method, self.path, headers, parsed_body)
                if isinstance(payload, (dict, list)):
                    body_bytes = json.dumps(payload).encode("utf-8")
                    content_type = "application/json"
                elif isinstance(payload, bytes):
                    body_bytes = payload
                    content_type = "text/plain"
                else:
                    body_bytes = str(payload).encode("utf-8")
                    content_type = "text/plain"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _ReqHandler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_FakePluginServer":
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _sample_model(
    model_id: str = "example-local",
    *,
    status: str = "stopped",
    provider: str = "ollama",
    base_url: str = "http://127.0.0.1:8000/v1",
    model: str = "example-model",
    label: str = "Example Local",
    badges: Optional[List[str]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": model_id,
        "label": label,
        "provider": provider,
        "baseUrl": base_url,
        "model": model,
        "status": status,
    }
    if badges is not None:
        out["badges"] = badges
    return out


def _sample_state(
    plugin_id: str = "example-plugin",
    name: str = "Example Plugin",
    models: Optional[List[Dict[str, Any]]] = None,
    controls: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "protocolVersion": 1,
        "plugin": {"id": plugin_id, "name": name},
        "models": models if models is not None else [_sample_model()],
        "controls": controls if controls is not None else [],
    }


@pytest.fixture(autouse=True)
def _clean_plugin_and_job_state(monkeypatch):
    monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", "")
    monkeypatch.setenv("WEB_CANVAS_PLUGIN_TOKEN", "")
    server_plugins._inflight_transitions.clear()
    server_generation.registry.clear()
    yield
    server_plugins._inflight_transitions.clear()
    server_generation.registry.clear()


@pytest.fixture()
def auth_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "metadata.db")
    sessions_path = str(tmp_path / "sessions.json")
    monkeypatch.setattr(server_db, "DB_PATH", db_path)
    monkeypatch.setattr(server_auth, "SESSIONS_FILE", sessions_path)
    server_db.init_db()
    server_runs.ensure_tables()

    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with open(sessions_path, "w", encoding="utf-8") as fh:
        json.dump({"sess-1": {"username": "alice", "expiresAt": expires}}, fh)

    client = TestClient(api_server.app)
    csrf = "csrf-test-token-123"
    cookies = {"web_canvas_session": "sess-1", "csrf_token": csrf}
    client.cookies.update(cookies)
    headers = {"x-csrf-token": csrf}
    return client, cookies, headers


# ── Static security & isolation checks ───────────────────────────────────────

def test_server_plugins_has_zero_subprocess_usage():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server_plugins.py")
    with open(path, "r", encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "subprocess"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "subprocess"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in ("system", "popen", "create_subprocess_exec", "create_subprocess_shell")


def test_pytest_isolation_disables_plugins_by_default():
    assert os.environ.get("WEB_CANVAS_PLUGIN_URLS") == ""
    assert os.environ.get("WEB_CANVAS_PLUGIN_TOKEN") == ""
    assert not server_plugins.is_configured()


# ── Disabled state & SSRF guard ──────────────────────────────────────────────

def test_disabled_state_returns_empty_without_network(auth_env):
    client, _cookies, headers = auth_env
    res = client.get("/api/plugins")
    assert res.status_code == 200
    assert res.json() == {"enabled": False, "plugins": []}

    assert client.post("/api/plugins/p1/models/m1/start", headers=headers).status_code == 404
    assert client.post("/api/plugins/p1/models/m1/stop", headers=headers).status_code == 404
    assert client.post("/api/plugins/p1/controls/c1", headers=headers, json={}).status_code == 404


def test_ssrf_guard_rejects_non_loopback_and_invalid_urls(auth_env, monkeypatch):
    client, _cookies, _ = auth_env
    bad_urls = ",".join([
        "http://example.com:9101",
        "https://169.254.169.254/latest/meta-data",
        "http://198.51.100.1:9101",
        "http://192.0.2.5:9101",
        "http://0.0.0.0:9101",
        "http://127.0.0.2:9101",
        "http://localhost.example.com:9101",
        "ftp://127.0.0.1:9101",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:9101",
        "http://127.0.0.1:9101?foo=bar",
        "http://127.0.0.1:notaport",
    ])
    monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", bad_urls)
    assert server_plugins.configured_plugin_urls() == []
    res = client.get("/api/plugins")
    assert res.status_code == 200
    assert res.json() == {"enabled": False, "plugins": []}

    monkeypatch.setenv(
        "WEB_CANVAS_PLUGIN_URLS",
        "http://example.com:9101, http://127.0.0.1:9101/, http://localhost:9102, https://[::1]:9103/",
    )
    assert server_plugins.configured_plugin_urls() == [
        "http://127.0.0.1:9101",
        "http://localhost:9102",
        "https://[::1]:9103",
    ]


# ── Auth & CSRF enforcement ──────────────────────────────────────────────────

def test_auth_and_csrf_enforced_on_plugin_routes(auth_env, monkeypatch):
    client, cookies, headers = auth_env
    anon_client = TestClient(api_server.app)
    csrf_only_client = TestClient(api_server.app)
    csrf_only_client.cookies.set("csrf_token", cookies["csrf_token"])
    state = _sample_state(
        controls=[{
            "id": "ping",
            "label": "Ping",
            "kind": "action",
            "placement": ["settings"],
        }]
    )

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, state
        if method == "POST" and path == "/v1/models/example-local/start":
            return 200, {"model": _sample_model(status="running")}
        if method == "POST" and path == "/v1/models/example-local/stop":
            return 200, {"model": _sample_model(status="stopped")}
        if method == "POST" and path == "/v1/controls/ping":
            return 200, {"control": state["controls"][0]}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        # Unauthenticated GET -> 401
        assert anon_client.get("/api/plugins").status_code == 401

        # Authenticated POST without CSRF -> 403
        assert client.post("/api/plugins/example-plugin/models/example-local/start").status_code == 403
        assert client.post("/api/plugins/example-plugin/models/example-local/stop").status_code == 403
        assert client.post("/api/plugins/example-plugin/controls/ping", json={}).status_code == 403

        # Unauthenticated POST with valid CSRF -> 401
        assert csrf_only_client.post(
            "/api/plugins/example-plugin/models/example-local/start",
            headers=headers,
        ).status_code == 401

        # Authenticated POST with valid CSRF -> 200
        res = client.post(
            "/api/plugins/example-plugin/models/example-local/start",
            headers=headers,
        )
        assert res.status_code == 200
        assert res.json()["model"]["status"] == "running"


# ── Bearer token, unreachable degradation, ID disambiguation ─────────────────

def test_bearer_token_and_unreachable_degradation_and_no_secret_leak(auth_env, monkeypatch):
    client, _cookies, headers = auth_env
    secret_token = "super-secret-plugin-token-xyz"
    state = _sample_state(plugin_id="dup-plugin", name="Primary")

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if req_headers.get("authorization") != f"Bearer {secret_token}":
            return 401, {"error": "unauthorized"}
        if method == "GET" and path == "/v1/state":
            return 200, state
        if method == "POST" and path == "/v1/models/example-local/start":
            return 500, {"error": f"secret trace {secret_token} http://127.0.0.1:9999"}
        return 404, {}

    # Find an unused loopback port that is guaranteed unreachable.
    with _FakePluginServer(handle) as tmp_closed:
        closed_url = tmp_closed.url

    with _FakePluginServer(handle) as sidecar_a, _FakePluginServer(handle) as sidecar_b:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_TOKEN", secret_token)
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", f"{sidecar_a.url},{closed_url},{sidecar_b.url}")

        res = client.get("/api/plugins")
        assert res.status_code == 200
        raw_text = res.text
        assert secret_token not in raw_text
        assert sidecar_a.url not in raw_text
        assert closed_url not in raw_text

        data = res.json()
        assert data["enabled"] is True
        plugins = data["plugins"]
        assert len(plugins) == 3

        assert plugins[0]["id"] == "dup-plugin"
        assert plugins[0]["reachable"] is True
        assert plugins[0]["models"][0]["pluginId"] == "dup-plugin"

        assert plugins[1]["id"] == "plugin-2"
        assert plugins[1]["reachable"] is False
        assert plugins[1]["models"] == []
        assert plugins[1]["controls"] == []

        # Duplicate plugin ID disambiguated with -2
        assert plugins[2]["id"] == "dup-plugin-2"
        assert plugins[2]["reachable"] is True
        assert plugins[2]["models"][0]["pluginId"] == "dup-plugin-2"

        # Verify upstream error never leaks token, URL, or raw trace
        err_res = client.post(
            "/api/plugins/dup-plugin/models/example-local/start",
            headers=headers,
        )
        assert err_res.status_code == 502
        assert secret_token not in err_res.text
        assert "127.0.0.1" not in err_res.text
        assert "secret trace" not in err_res.text


def test_invalid_protocol_version_degrades_gracefully(auth_env, monkeypatch):
    client, _cookies, _ = auth_env

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        return 200, {"protocolVersion": 99, "plugin": {"id": "future", "name": "Future"}, "models": [], "controls": []}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        res = client.get("/api/plugins")
        assert res.status_code == 200
        assert res.json() == {
            "enabled": True,
            "plugins": [{
                "id": "plugin-1",
                "name": "Plugin 1",
                "reachable": False,
                "models": [],
                "controls": [],
            }],
        }


# ── Strict payload sanitization & bounds ─────────────────────────────────────

def test_strict_payload_sanitization_and_bounds(auth_env, monkeypatch):
    client, _cookies, _ = auth_env

    huge_models = [
        {
            "id": "../traversal",
            "label": "Should be dropped",
            "provider": "ollama",
            "baseUrl": "http://127.0.0.1:8000/v1",
            "model": "bad",
            "status": "running",
        },
        {
            "id": "bad id!",
            "label": "Also dropped",
            "provider": "ollama",
            "baseUrl": "http://127.0.0.1:8000/v1",
            "model": "bad2",
            "status": "running",
        },
        {
            "id": "valid-first",
            "label": "A" * 120,
            "provider": "not-a-real-provider",
            "baseUrl": "javascript:alert(1)",
            "model": "example-model",
            "status": "bogus-status",
            "badges": ["B" * 50, "ok-2", "ok-3", "ok-4", "dropped-5"],
            "extraSecret": "/private/path",
            "pluginId": "spoofed-id",
        },
    ] + [
        _sample_model(f"extra-{i}", label=f"Extra {i}") for i in range(40)
    ]

    huge_controls = [
        {
            "id": "bad/id",
            "label": "Dropped",
            "kind": "toggle",
            "value": True,
        },
        {
            "id": "bad-kind",
            "label": "Dropped kind",
            "kind": "exec-shell",
        },
        {
            "id": "sel-ctrl",
            "label": "L" * 100,
            "kind": "select",
            "description": "D" * 200,
            "placement": ["header", "unknown-zone", "settings", "header"],
            "provider": "not-allowed-provider",
            "modelId": "../bad",
            "options": [
                {"value": f"v{i}-" + ("x" * 80), "label": f"l{i}-" + ("y" * 80)}
                for i in range(25)
            ],
            "value": "not-in-options",
            "extraField": "must-be-stripped",
        },
        {
            "id": "tog-ctrl",
            "label": "Toggle",
            "kind": "toggle",
            "value": "not-a-bool",
            "placement": ["invalid-only"],
            "provider": "openai",
            "modelId": "valid-first",
            "disabled": True,
        },
    ] + [
        {"id": f"act-{i}", "label": f"Action {i}", "kind": "action"} for i in range(40)
    ]

    payload = {
        "protocolVersion": 1,
        "plugin": {"id": "../../etc/passwd", "name": "N" * 120},
        "models": huge_models,
        "controls": huge_controls,
    }

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        return 200, payload

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        res = client.get("/api/plugins")
        assert res.status_code == 200
        plugin = res.json()["plugins"][0]

        assert plugin["id"] == "plugin-1"
        assert len(plugin["name"]) == 80

        # Models capped at 32; invalid IDs dropped
        models = plugin["models"]
        assert len(models) == 32
        first = models[0]
        assert first["id"] == "valid-first"
        assert first["pluginId"] == "plugin-1"
        assert len(first["label"]) == 80
        assert first["provider"] == "ollama"
        assert first["baseUrl"] == ""
        assert first["status"] == "stopped"
        assert len(first["badges"]) == 4
        assert len(first["badges"][0]) == 32
        assert "extraSecret" not in first

        # Controls capped at 32; invalid IDs and kinds dropped
        controls = plugin["controls"]
        assert len(controls) == 32
        sel = controls[0]
        assert sel["id"] == "sel-ctrl"
        assert sel["pluginId"] == "plugin-1"
        assert len(sel["label"]) == 80
        assert len(sel["description"]) == 160
        assert sel["placement"] == ["header", "settings"]
        assert "provider" not in sel
        assert "modelId" not in sel
        assert "value" not in sel
        assert "extraField" not in sel
        assert len(sel["options"]) == 16
        assert len(sel["options"][0]["value"]) == 64
        assert len(sel["options"][0]["label"]) == 64

        tog = controls[1]
        assert tog["id"] == "tog-ctrl"
        assert tog["value"] is False
        assert tog["placement"] == ["settings"]
        assert tog["provider"] == "openai"
        assert tog["modelId"] == "valid-first"
        assert tog["disabled"] is True


# ── Busy checks & HTTP 409 on stop ───────────────────────────────────────────

def test_stop_refused_with_409_when_generation_job_is_running(auth_env, monkeypatch):
    client, _cookies, headers = auth_env
    stop_calls = 0

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        nonlocal stop_calls
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(models=[_sample_model(status="running")])
        if method == "POST" and path == "/v1/models/example-local/stop":
            stop_calls += 1
            return 200, _sample_state(models=[_sample_model(status="stopped")])
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        # Running job on localhost (must match 127.0.0.1 via normalize_local_url)
        job = server_generation.registry.create("bob", {"kind": "chat"})
        job.provider = "ollama"
        job.base_url = "http://localhost:8000/v1/"
        job.model = "example-model"

        res = client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        )
        assert res.status_code == 409
        assert stop_calls == 0

        # A running job for a different model at the same URL does NOT block stopping this model
        job.model = "different-model"
        res_other = client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        )
        assert res_other.status_code == 200
        assert res_other.json()["model"]["status"] == "stopped"
        assert stop_calls == 1

        # Once the matching job finishes, stopping is allowed
        job.model = "example-model"
        job.finish("done")
        res_done = client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        )
        assert res_done.status_code == 200
        assert stop_calls == 2


def test_stop_refused_with_409_on_active_or_queued_db_run_and_fails_closed_on_db_error(auth_env, monkeypatch):
    client, _cookies, headers = auth_env
    stop_calls = 0

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        nonlocal stop_calls
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(models=[_sample_model(status="running")])
        if method == "POST" and path == "/v1/models/example-local/stop":
            stop_calls += 1
            return 200, {"model": _sample_model(status="stopped")}
        return 404, {}

    def _insert_run(run_id: str, status: str, req_json: str) -> None:
        conn = server_db.get_db()
        try:
            conn.execute(
                "INSERT INTO runs (id, username, book_id, status, created_at, updated_at, request) "
                "VALUES (?, 'alice', 'book-1', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', ?)",
                (run_id, status, req_json),
            )
            conn.commit()
        finally:
            conn.close()

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        matching_req = json.dumps({
            "provider": "ollama",
            "config": {"baseUrl": "http://localhost:8000/v1", "model": "example-model"},
        })

        # Queued DB run blocks stop with 409
        _insert_run("run-q", "queued", matching_req)
        assert client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        ).status_code == 409
        assert stop_calls == 0

        # Running DB run blocks stop with 409
        conn = server_db.get_db()
        conn.execute("UPDATE runs SET status = 'running' WHERE id = 'run-q'")
        conn.commit()
        conn.close()
        assert client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        ).status_code == 409
        assert stop_calls == 0

        # Done DB run does NOT block stop
        conn = server_db.get_db()
        conn.execute("UPDATE runs SET status = 'done' WHERE id = 'run-q'")
        conn.commit()
        conn.close()
        assert client.post(
            "/api/plugins/example-plugin/models/example-local/stop",
            headers=headers,
        ).status_code == 200
        assert stop_calls == 1

        # DB failure fails closed (409) without calling upstream stop
        def _broken_db():
            raise sqlite3.OperationalError("database is locked")

        with patch.object(server_plugins, "get_db", _broken_db):
            assert client.post(
                "/api/plugins/example-plugin/models/example-local/stop",
                headers=headers,
            ).status_code == 409
            assert stop_calls == 1


# ── Declarative controls validation ──────────────────────────────────────────

def test_control_validation_for_toggle_select_action_and_disabled(auth_env, monkeypatch):
    client, _cookies, headers = auth_env
    controls = {
        "adapter-toggle": {
            "id": "adapter-toggle",
            "label": "Adapter",
            "kind": "toggle",
            "value": False,
            "placement": ["header", "settings"],
            "provider": "ollama",
            "modelId": "example-local",
        },
        "mode-select": {
            "id": "mode-select",
            "label": "Mode",
            "kind": "select",
            "value": "fast",
            "options": [
                {"value": "fast", "label": "Fast"},
                {"value": "quality", "label": "Quality"},
            ],
            "placement": ["header"],
        },
        "unload-all": {
            "id": "unload-all",
            "label": "Unload VRAM",
            "kind": "action",
            "placement": ["settings"],
        },
        "locked-toggle": {
            "id": "locked-toggle",
            "label": "Locked",
            "kind": "toggle",
            "value": False,
            "disabled": True,
            "placement": ["settings"],
        },
    }
    forwarded: List[Tuple[str, Any]] = []

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(controls=list(controls.values()))
        if method == "POST" and path.startswith("/v1/controls/"):
            cid = path.split("/")[-1]
            forwarded.append((cid, body))
            ctrl = dict(controls[cid])
            if ctrl["kind"] in ("toggle", "select") and isinstance(body, dict) and "value" in body:
                ctrl["value"] = body["value"]
            controls[cid] = ctrl
            return 200, {"control": ctrl}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        # Toggle validation
        assert client.post(
            "/api/plugins/example-plugin/controls/adapter-toggle",
            headers=headers, json={"value": "true"},
        ).status_code == 400
        assert client.post(
            "/api/plugins/example-plugin/controls/adapter-toggle",
            headers=headers, json={"value": 1},
        ).status_code == 400
        assert client.post(
            "/api/plugins/example-plugin/controls/adapter-toggle",
            headers=headers, json={},
        ).status_code == 400

        ok_toggle = client.post(
            "/api/plugins/example-plugin/controls/adapter-toggle",
            headers=headers, json={"value": True},
        )
        assert ok_toggle.status_code == 200
        assert ok_toggle.json()["control"]["value"] is True
        assert ok_toggle.json()["control"]["pluginId"] == "example-plugin"

        # Select validation
        assert client.post(
            "/api/plugins/example-plugin/controls/mode-select",
            headers=headers, json={"value": "unknown"},
        ).status_code == 400
        assert client.post(
            "/api/plugins/example-plugin/controls/mode-select",
            headers=headers, json={"value": 42},
        ).status_code == 400

        ok_select = client.post(
            "/api/plugins/example-plugin/controls/mode-select",
            headers=headers, json={"value": "quality"},
        )
        assert ok_select.status_code == 200
        assert ok_select.json()["control"]["value"] == "quality"

        # Action ignores value and forwards {}
        ok_action = client.post(
            "/api/plugins/example-plugin/controls/unload-all",
            headers=headers, json={"value": "ignored"},
        )
        assert ok_action.status_code == 200
        assert forwarded[-1] == ("unload-all", {})

        # Disabled control returns 409 without forwarding
        before = len(forwarded)
        assert client.post(
            "/api/plugins/example-plugin/controls/locked-toggle",
            headers=headers, json={"value": True},
        ).status_code == 409
        assert len(forwarded) == before


# ── Async start polling, auto-wake, and run_job / server_runs integration ────

def test_start_endpoint_polls_when_plugin_returns_starting(auth_env, monkeypatch):
    client, _cookies, headers = auth_env
    monkeypatch.setattr(server_plugins, "POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(server_plugins, "ABORT_CHECK_SLICE_SECONDS", 0.01)

    state_polls = 0
    model_status = "stopped"

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        nonlocal state_polls, model_status
        if method == "GET" and path == "/v1/state":
            if model_status == "starting":
                state_polls += 1
                if state_polls >= 2:
                    model_status = "running"
            return 200, _sample_state(models=[_sample_model(status=model_status)])
        if method == "POST" and path == "/v1/models/example-local/start":
            model_status = "starting"
            return 200, {"model": _sample_model(status="starting")}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        res = client.post(
            "/api/plugins/example-plugin/models/example-local/start",
            headers=headers,
        )
        assert res.status_code == 200
        assert res.json()["model"]["status"] == "running"
        assert state_polls >= 2


def test_auto_wake_in_run_job_emits_waking_progress_for_any_provider(monkeypatch):
    monkeypatch.setattr(server_plugins, "POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(server_plugins, "WAIT_EMIT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(server_plugins, "ABORT_CHECK_SLICE_SECONDS", 0.01)

    status = "stopped"
    polls = 0
    start_calls = 0

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        nonlocal status, polls, start_calls
        if method == "GET" and path == "/v1/state":
            if status == "starting":
                polls += 1
                if polls >= 2:
                    status = "running"
            return 200, _sample_state(models=[
                _sample_model(
                    "remote-wake",
                    status=status,
                    provider="openai",
                    base_url="http://127.0.0.1:8000/v1",
                    model="example-model",
                )
            ])
        if method == "POST" and path == "/v1/models/remote-wake/start":
            start_calls += 1
            status = "starting"
            return 200, {"model": _sample_model(
                "remote-wake",
                status="starting",
                provider="openai",
                base_url="http://127.0.0.1:8000/v1",
                model="example-model",
            )}
        return 404, {}

    class _StreamResp:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"Hello"}}]}'
            yield "data: [DONE]"

    captured: List[Dict[str, Any]] = []

    @asynccontextmanager
    async def fake_stream(url, headers, body, read_timeout=None):
        captured.append({"url": url, "body": body})
        yield _StreamResp()

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        job = server_generation.registry.create("alice", {"kind": "chat"})
        queue: asyncio.Queue = asyncio.Queue()
        job.subscribers.add(queue)

        async def _drive():
            await server_generation.run_job(
                job,
                "openai",
                {"apiKey": "sk-test", "baseUrl": "http://localhost:8000/v1/", "model": "example-model"},
                [{"role": "user", "content": "hi"}],
            )
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
            return events

        with patch.object(wc_providers.common, "_http_stream", fake_stream):
            events = asyncio.run(_drive())

        assert start_calls == 1
        assert job.status == "done"
        assert job.buffer == "Hello"
        assert job.provider == "openai"
        assert job.base_url == "http://localhost:8000/v1/"
        assert job.model == "example-model"
        assert len(captured) == 1

        waking_events = [e for e in events if e.get("type") == "retry" and e.get("waking")]
        assert len(waking_events) >= 1
        assert all(str(e.get("reason") or "").startswith("starting model") for e in waking_events)


def test_auto_wake_matching_rules_and_abort(monkeypatch):
    monkeypatch.setattr(server_plugins, "POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(server_plugins, "ABORT_CHECK_SLICE_SECONDS", 0.01)

    start_calls: List[str] = []

    models = [
        _sample_model("m-a", status="stopped", provider="ollama", base_url="http://127.0.0.1:8001/v1", model="model-a"),
        _sample_model("m-b", status="stopped", provider="ollama", base_url="http://127.0.0.1:8001/v1", model="model-b"),
        _sample_model("m-sole", status="stopped", provider="ollama", base_url="http://127.0.0.1:8002/v1", model="sole-model"),
        _sample_model("m-slow", status="stopped", provider="ollama", base_url="http://127.0.0.1:8003/v1", model="slow-model"),
    ]

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(models=models)
        if method == "POST" and path.startswith("/v1/models/") and path.endswith("/start"):
            mid = path.split("/")[3]
            start_calls.append(mid)
            if mid == "m-slow":
                return 200, {"model": _sample_model(mid, status="starting", base_url="http://127.0.0.1:8003/v1", model="slow-model")}
            return 200, {"model": _sample_model(mid, status="running", base_url="http://127.0.0.1:8002/v1", model="sole-model")}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        # Unmanaged model at same URL must NOT match
        assert asyncio.run(server_plugins.ensure_started_for_config(
            "ollama", {"baseUrl": "http://localhost:8001/v1", "model": "unmanaged"},
        )) is None
        assert start_calls == []

        # Blank model with multiple entries at same URL must NOT match
        assert asyncio.run(server_plugins.ensure_started_for_config(
            "ollama", {"baseUrl": "http://localhost:8001/v1", "model": ""},
        )) is None
        assert start_calls == []

        # Blank model with SOLE entry at URL matches and starts
        res = asyncio.run(server_plugins.ensure_started_for_config(
            "ollama", {"baseUrl": "http://localhost:8002/v1", "model": ""},
        ))
        assert res is not None and res["id"] == "m-sole"
        assert start_calls == ["m-sole"]

        # Blank baseUrl with matching model matches
        res2 = asyncio.run(server_plugins.ensure_started_for_config(
            "ollama", {"baseUrl": "", "model": "sole-model"},
        ))
        assert res2 is not None and res2["id"] == "m-sole"

        # Abort while waiting raises _JobAborted promptly
        job = server_generation.registry.create("alice", {"kind": "chat"})

        async def _abort_flow():
            task = asyncio.create_task(
                server_plugins.ensure_started_for_config(
                    "ollama",
                    {"baseUrl": "http://127.0.0.1:8003/v1", "model": "slow-model"},
                    check_abort=lambda: server_generation._check_abort(job),
                )
            )
            await asyncio.sleep(0.03)
            job.abort()
            with pytest.raises(server_generation._JobAborted):
                await task

        asyncio.run(_abort_flow())


def test_server_runs_formats_starting_model_progress(monkeypatch):
    """server_runs emits 'Starting model' text when waking reason starts with 'starting model'."""
    progress_lines: List[str] = []

    class _FakePorts:
        def progress(self, line: Optional[str]) -> None:
            if line:
                progress_lines.append(line)

        def discard_preview(self) -> None:
            pass

    class _FakeAgent:
        def offered_tools(self):
            return []

    class _FakeRun:
        id = "run-wake-1"
        username = "alice"
        book_id = "book-1"
        request = {"provider": "ollama", "config": {"baseUrl": "http://127.0.0.1:8000/v1", "model": "example-model"}}
        agent = _FakeAgent()
        ports = _FakePorts()
        job = None
        live_text = ""
        live_reasoning = ""
        reasoning_heads: List[str] = []

    async def fake_run_job(job, provider, config, messages):
        job._publish({"type": "retry", "waking": True, "waitedSeconds": 6, "reason": "starting model"})
        job._publish({"type": "retry", "waking": True, "waitedSeconds": 15, "reason": "the deployment is scaling up from zero"})
        job.append("ok")
        job.finish("done")

    engine = server_runs.RunEngine()
    run = _FakeRun()
    with patch.object(server_generation, "run_job", fake_run_job):
        job = asyncio.run(engine._run_step_job(run, [{"role": "user", "content": "hi"}], 1, False, False, None))

    assert job.status == "done"
    assert job.provider == "ollama"
    assert job.base_url == "http://127.0.0.1:8000/v1"
    assert job.model == "example-model"
    assert "⏳ Starting model — 6s so far…" in progress_lines
    assert "⏳ Waking the model's deployment (it was scaled to zero) — 15s so far…" in progress_lines


def test_concurrent_auto_wake_serializes_through_per_loop_lock(monkeypatch):
    monkeypatch.setattr(server_plugins, "ABORT_CHECK_SLICE_SECONDS", 0.01)
    model_status = "stopped"
    start_calls = 0

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        nonlocal model_status, start_calls
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(models=[_sample_model(status=model_status)])
        if method == "POST" and path == "/v1/models/example-local/start":
            start_calls += 1
            time.sleep(0.05)
            model_status = "running"
            return 200, {"model": _sample_model(status="running")}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        cfg = {"baseUrl": "http://localhost:8000/v1", "model": "example-model"}

        async def _both():
            return await asyncio.gather(
                server_plugins.ensure_started_for_config("ollama", cfg),
                server_plugins.ensure_started_for_config("ollama", cfg),
            )

        r1, r2 = asyncio.run(_both())
        assert r1["status"] == "running"
        assert r2["status"] == "running"
        assert start_calls == 1


def test_http_client_ignores_env_proxies_and_preserves_token_locality(auth_env, monkeypatch):
    """HTTP_PROXY/ALL_PROXY must never intercept loopback plugin requests or receive Bearer tokens."""
    client, _cookies, _headers = auth_env
    seen_auth: List[Optional[str]] = []

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        seen_auth.append(req_headers.get("authorization"))
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state()
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_TOKEN", "loopback-only-secret")

        res = client.get("/api/plugins")
        assert res.status_code == 200
        body = res.json()
        assert body["enabled"] is True
        assert body["plugins"][0]["reachable"] is True
        assert seen_auth == ["Bearer loopback-only-secret"]


def test_start_refused_with_409_when_exclusive_group_peer_is_busy(auth_env, monkeypatch):
    """Starting a peer in the same exclusiveGroup must return 409 if a running peer has an active job."""
    client, _cookies, headers = auth_env
    start_calls: List[str] = []
    model_a = {**_sample_model("m-a", status="running", base_url="http://127.0.0.1:8001/v1", model="model-a"), "exclusiveGroup": "gpu0"}
    model_b = {**_sample_model("m-b", status="stopped", base_url="http://127.0.0.1:8002/v1", model="model-b"), "exclusiveGroup": "gpu0"}

    def handle(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(models=[model_a, model_b])
        if method == "POST" and path.endswith("/start"):
            start_calls.append(path)
            return 200, {"model": {**model_b, "status": "running"}}
        return 404, {}

    with _FakePluginServer(handle) as sidecar:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", sidecar.url)

        job = server_generation.registry.create("alice", {"kind": "chat"})
        job.provider = "ollama"
        job.base_url = "http://127.0.0.1:8001/v1"
        job.model = "model-a"
        try:
            res = client.post("/api/plugins/example-plugin/models/m-b/start", headers=headers)
            assert res.status_code == 409
            assert start_calls == []
        finally:
            job.finish("done")


def test_duplicate_max_len_plugin_id_and_boolean_protocol_version(auth_env, monkeypatch):
    """Duplicate 128-char plugin IDs stay <= MAX_ID_LEN, and boolean protocolVersion=true is rejected."""
    client, _cookies, headers = auth_env
    long_id = "p" * server_plugins.MAX_ID_LEN

    def handle_long(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, _sample_state(plugin_id=long_id, models=[_sample_model("m1", status="stopped")])
        if method == "POST" and path == "/v1/models/m1/start":
            return 200, {"model": _sample_model("m1", status="running")}
        return 404, {}

    def handle_bool_proto(method: str, path: str, req_headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        if method == "GET" and path == "/v1/state":
            return 200, {"protocolVersion": True, "plugin": {"id": "bool-proto", "name": "Bad"}, "models": [], "controls": []}
        return 404, {}

    with _FakePluginServer(handle_long) as s1, _FakePluginServer(handle_long) as s2, _FakePluginServer(handle_bool_proto) as s3:
        monkeypatch.setenv("WEB_CANVAS_PLUGIN_URLS", f"{s1.url},{s2.url},{s3.url}")

        res = client.get("/api/plugins")
        assert res.status_code == 200
        plugins = res.json()["plugins"]
        assert len(plugins) == 3
        assert len(plugins[0]["id"]) == server_plugins.MAX_ID_LEN
        assert len(plugins[1]["id"]) == server_plugins.MAX_ID_LEN
        assert plugins[1]["id"] != plugins[0]["id"]
        assert plugins[1]["id"].endswith("-2")
        assert plugins[2]["reachable"] is False

        # Route must accept the disambiguated 128-char plugin ID without 400
        res2 = client.post(f"/api/plugins/{plugins[1]['id']}/models/m1/start", headers=headers)
        assert res2.status_code == 200
