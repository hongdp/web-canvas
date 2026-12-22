"""The backend suite runs against a throwaway database and storage directory
(conftest.py sets WEB_CANVAS_DB_DIR / VITE_STORAGE_DIR before any server module
is imported). These tests take no fixture that patches a path, so they see what
the modules resolved at import — the paths a test that forgets to patch would use."""
import os

import server_config
import server_db
import server_secrets

_CHECKOUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _inside(path: str, folder: str) -> bool:
    return os.path.abspath(path).startswith(os.path.abspath(folder) + os.sep)


def test_the_database_and_its_key_resolve_under_the_session_directory(isolated_server_root):
    db_dir = os.path.join(isolated_server_root, "db")
    assert os.environ["WEB_CANVAS_DB_DIR"] == db_dir
    assert server_db.DB_PATH == os.path.join(db_dir, "metadata.db")
    assert server_secrets.key_path() == os.path.join(db_dir, "run_secret.key")
    assert not _inside(server_db.DB_PATH, _CHECKOUT)


def test_storage_resolves_under_the_session_directory(isolated_server_root):
    storage = os.path.join(isolated_server_root, "storage")
    assert os.environ["VITE_STORAGE_DIR"] == storage
    assert server_config.STORAGE_DIR == storage
    assert server_config.CONTENT_DIR == os.path.join(storage, "content")
    assert server_config.USERS_FILE == os.path.join(storage, "users.json")
    assert server_config.SESSIONS_FILE == os.path.join(storage, "sessions.json")
    assert not _inside(server_config.STORAGE_DIR, _CHECKOUT)
