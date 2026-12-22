"""Server configuration: CLI arguments, storage paths, and shared helpers.

This module owns the command-line/env configuration and the small
filesystem/validation helpers shared by the other server_* modules.
It is imported with plain sibling imports (`import server_config`) because
scripts/ is not a package — running `python3 scripts/api_server.py` puts
this directory on sys.path.
"""

import os
import re
import json
import stat
import argparse
from fastapi import HTTPException

# Parse command line arguments
parser = argparse.ArgumentParser(description="Web Canvas API Server")
parser.add_argument("--storage-dir", default=os.getenv("VITE_STORAGE_DIR", "storage"), help="Path to storage folder")
parser.add_argument("--host", default="127.0.0.1", help="Host IP to listen on")
parser.add_argument("--port", type=int, default=3000, help="Port to listen on")
parser.add_argument("--serve-dist", nargs="?", const="", default=None, metavar="DIR",
                    help="Also serve the built frontend (default DIR: the repository's dist/), so one process is the whole app")
parser.add_argument("--ssl-certfile", default=None, help="Serve HTTPS with this certificate (PEM)")
parser.add_argument("--ssl-keyfile", default=None, help="…and this private key (PEM)")
args, unknown = parser.parse_known_args()

STORAGE_DIR = os.path.abspath(args.storage_dir)
if not os.path.exists(STORAGE_DIR):
    os.makedirs(STORAGE_DIR, exist_ok=True)

CONTENT_DIR = os.path.join(STORAGE_DIR, "content")
if not os.path.exists(CONTENT_DIR):
    os.makedirs(CONTENT_DIR, exist_ok=True)

USERS_FILE = os.path.join(STORAGE_DIR, "users.json")
SESSIONS_FILE = os.path.join(STORAGE_DIR, "sessions.json")

# ── Helper to read/write json files safely ─────────────────────────────────────
def load_json_file(file_path: str) -> dict:
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def write_json_atomic(file_path: str, data, **dump_kwargs) -> None:
    """Write `data` as JSON to `file_path`, replacing the file in one step.

    Problem: a file rewritten in place (open "w" + dump) is truncated first,
    so a crash or a full disk mid-write leaves it cut off — and a reader can
    catch it half-written. For users.json that reads back as "no accounts",
    and the next registration then saves a file holding only the new one.
    Fix: write a temporary file beside it and rename it over the old one;
    os.replace is atomic on the same filesystem, so a reader sees the old
    file or the new one, never a mix.

    What an in-place write kept is kept: the existing file's permission bits
    (users.json holds password hashes; an operator may have made it 0600) and
    a symlinked path (the file it points to is the one replaced).
    """
    target = os.path.realpath(file_path)
    tmp_path = f"{target}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, **dump_kwargs)
        try:
            os.chmod(tmp_path, stat.S_IMODE(os.stat(target).st_mode))
        except OSError:
            pass  # a new file: the mode open() gave it stands
        os.replace(tmp_path, target)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def save_json_file(file_path: str, data: dict):
    try:
        write_json_atomic(file_path, data, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[API Server] Error saving file {file_path}: {e}")

# ── Input validation helpers ───────────────────────────────────────────────────
def sanitize_username(username: str) -> str:
    """Strict alphanumeric username validation."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", os.path.basename(username))
    if not safe:
        raise HTTPException(status_code=400, detail="Invalid username pattern.")
    return safe

def sanitize_id(value: str, label: str = "id") -> str:
    """Strict alphanumeric ID validation."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", os.path.basename(value))
    if not safe:
        raise HTTPException(status_code=400, detail=f"Invalid {label} pattern.")
    return safe
