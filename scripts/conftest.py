"""Shared pytest setup for the backend tests."""
# Problem: importing the server modules initializes whatever database and
#   storage directory they resolve to: api_server runs init_db(), the legacy
#   file migration and two ensure_tables() at import, and server_secrets
#   creates or reads the sealing key beside that database. Under pytest that
#   was the checkout's own .local_db (the live server's database when the
#   suite runs from the main checkout, as the pre-push hook does) and a
#   cwd-relative storage/ directory.
# Root cause: server_db, server_config and server_generation read
#   WEB_CANVAS_DB_DIR / VITE_STORAGE_DIR once, at import, and nothing set them.
# Fix: point both at one throwaway directory here, BEFORE the first server
#   module is imported. Plain assignment, not setdefault: a developer's shell
#   may export the real install's directories. Nothing may be imported above
#   these lines except the standard library.
import atexit
import os
import shutil
import tempfile

_ISOLATED_ROOT = tempfile.mkdtemp(prefix="wc-pytest-")
os.environ["WEB_CANVAS_DB_DIR"] = os.path.join(_ISOLATED_ROOT, "db")
os.environ["VITE_STORAGE_DIR"] = os.path.join(_ISOLATED_ROOT, "storage")
os.environ["WEB_CANVAS_PLUGIN_URLS"] = ""
os.environ["WEB_CANVAS_PLUGIN_TOKEN"] = ""
atexit.register(shutil.rmtree, _ISOLATED_ROOT, ignore_errors=True)

import pytest  # noqa: E402

import server_generation  # noqa: E402


@pytest.fixture(scope="session")
def isolated_server_root():
    """The throwaway directory this session's database and storage live under."""
    return _ISOLATED_ROOT


@pytest.fixture(autouse=True)
def _journal_in_tmp(tmp_path, monkeypatch):
    """Finished test jobs must not land in the real step journal (.local_db)."""
    monkeypatch.setattr(server_generation, "JOURNAL_DIR", str(tmp_path / "step-journal"))
    monkeypatch.setattr(server_generation, "_journal_pruned_on", None)


@pytest.fixture(autouse=True)
def _no_retry_waits(monkeypatch):
    """A transient failure is retried with a backoff (agentic_chat_loop.md §0.10); tests must not sleep through it."""
    monkeypatch.setattr(server_generation, "with_jitter", lambda ms, unit: 0)
