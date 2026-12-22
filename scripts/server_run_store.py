"""A run's persisted state (backend_authority.md §4.3): its row in `runs`, the request as it is
stored (the provider key sealed while the run can still continue, dropped once it cannot), and
the links the user wrote in a book's messages.

`Run` is one run's row plus what only lives while it executes; the engine (server_runs) drives it.
"""
import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import server_attachments
import server_context
import server_secrets
from server_db import get_db
from wc_agent.types import urls_in_text

if TYPE_CHECKING:
    import server_generation
    from server_run_ports import ServerPorts
    from wc_agent.run import AgentRun

logger = logging.getLogger("web_canvas.runs")


#: Statuses a run can still continue from; any other is final.
ACTIVE_STATUSES = ("queued", "running", "paused")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RunStopped(Exception):
    """The step in flight was aborted by a stop request."""


class RunFailed(Exception):
    """The provider failed the step."""


# ── Persistence ──────────────────────────────────────────────────────────────

def _config_at_rest(request: Dict[str, Any], status: str) -> Dict[str, Any]:
    """The request's config as it is written to disk: a live run's API key sealed, a finished run's
    dropped (backend_authority.md §4.3, "API keys at rest")."""
    config = dict(request.get("config") or {})
    key = config.pop("apiKey", None)
    sealed = config.pop("apiKeySealed", None)
    if status in ACTIVE_STATUSES:
        if key:
            config["apiKeySealed"] = server_secrets.seal(key)
        elif sealed:
            config["apiKeySealed"] = sealed
    return config


#: What only a run that can still continue reads from its request: the build (after a restart, a
#: resume or an answer) assembles the conversation from them.
_LIVE_ONLY_REQUEST_FIELDS = ("history", "images")


def stored_request(request: Dict[str, Any], status: str) -> Dict[str, Any]:
    """The request as it is written to disk: its key at rest (_config_at_rest), and for a finished run
    without the conversation and the prompt's images.

    Problem: every finished run's row kept the client's whole conversation (`history`, with its images,
      records and reasoning items) and the prompt's images, so the runs table grew with the square of
      a book's turns, and nothing ever read them again.
    Root cause: the stored request was the live request minus only its key.
    Fix: a row written for a final status leaves out _LIVE_ONLY_REQUEST_FIELDS; everything a finished
      run is read for (summary(), detail(), the user-links back-fill, a rejoin) is kept. A live row keeps
      both, for a restart. Rows written before this are left as they are.
    """
    stored = {**request, "config": _config_at_rest(request, status)}
    if status not in ACTIVE_STATUSES:
        for field in _LIVE_ONLY_REQUEST_FIELDS:
            stored.pop(field, None)
    return stored


def restored_request(stored: Dict[str, Any]) -> Dict[str, Any]:
    """The request a run executes with: its sealed key opened. A key that cannot be opened stays
    missing, and the run's next call fails and pauses it rather than running without one."""
    config = dict(stored.get("config") or {})
    sealed = config.pop("apiKeySealed", None)
    if sealed and not config.get("apiKey"):
        key = server_secrets.unseal(sealed)
        if key:
            config["apiKey"] = key
    return {**stored, "config": config}


def _scrub_stored_keys() -> None:
    """Once, for rows written before keys were sealed: a finished run's key is dropped, a live
    run's sealed. The file is then vacuumed, or the old text would stay in its free pages."""
    conn = get_db()
    changed = 0
    try:
        rows = conn.execute("""SELECT id, status, request FROM runs WHERE request LIKE '%"apiKey"%'""").fetchall()
        for row in rows:
            try:
                request = json.loads(row["request"])
            except (TypeError, ValueError):
                continue
            if "apiKey" not in (request.get("config") or {}):
                continue
            # The key only: the rest of an earlier row stays as it was written.
            conn.execute("UPDATE runs SET request = ? WHERE id = ?",
                         (json.dumps({**request, "config": _config_at_rest(request, row["status"])}, ensure_ascii=False), row["id"]))
            changed += 1
        conn.commit()
        if changed:
            conn.execute("VACUUM")
            logger.info("Removed or sealed the API keys stored with %d earlier runs", changed)
    finally:
        conn.close()


def ensure_tables() -> None:
    conn = get_db()
    try:
        had_links = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user_links'").fetchone() is not None
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                book_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                request TEXT NOT NULL,
                snapshot TEXT,
                record TEXT,
                result TEXT,
                pause TEXT,
                error TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_runs_book ON runs(username, book_id, status);
            CREATE TABLE IF NOT EXISTS run_books (
                username TEXT NOT NULL, book_id TEXT NOT NULL, queue_held INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (username, book_id)
            );
            CREATE TABLE IF NOT EXISTS user_links (
                username TEXT NOT NULL, book_id TEXT NOT NULL, url TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY (username, book_id, url)
            );
        """)
        if not had_links:
            # The turns stored before this table: only those whose request says its prompt was not a clicked
            # choice (one stored before that flag existed may have been).
            for username, book_id, raw, created_at in conn.execute("SELECT username, book_id, request, created_at FROM runs").fetchall():
                try:
                    req = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(req, dict) and req.get("promptFromChoice") is False and _user_wrote(req):
                    _insert_user_links(conn, username, book_id, urls_in_text(str(req.get("prompt") or "")), created_at)
        conn.commit()
    finally:
        conn.close()
    _scrub_stored_keys()
    server_context.ensure_tables()
    server_attachments.ensure_tables()


#: How many of a book's links the user wrote stay open to its later turns (the most recent).
USER_LINKS_KEPT = 50


def _user_wrote(request: Dict[str, Any]) -> bool:
    """Is the request's prompt the user's own text? Not a clicked choice (the model's text), nor the Polish
    button's prompt, which names the chapter's title — one the model may have written."""
    return not request.get("promptFromChoice") and not request.get("polish")


def delete_book_links(username: str, book_id: str) -> None:
    """A deleted book's links go with it: a book later given the same id must not open its LAN hosts."""
    conn = get_db()
    try:
        conn.execute("DELETE FROM user_links WHERE username = ? AND book_id = ?", (username, book_id))
        conn.commit()
    except sqlite3.OperationalError:   # a book deleted before the table existed: nothing to delete
        pass
    finally:
        conn.close()


def delete_book_runs(username: str, book_id: str) -> None:
    """A deleted book's runs and its queue hold go with it (RunEngine.delete_book lets go of them first)."""
    conn = get_db()
    try:
        conn.execute("DELETE FROM runs WHERE username = ? AND book_id = ?", (username, book_id))
        conn.execute("DELETE FROM run_books WHERE username = ? AND book_id = ?", (username, book_id))
        conn.commit()
    except sqlite3.OperationalError:   # a book deleted before the tables existed: nothing to delete
        pass
    finally:
        conn.close()


def _insert_user_links(conn, username: str, book_id: str, urls: List[str], created_at: str) -> None:
    for url in urls:
        conn.execute("INSERT INTO user_links (username, book_id, url, created_at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(username, book_id, url) DO UPDATE SET created_at = MAX(created_at, excluded.created_at)",
                     (username, book_id, url, created_at))


def record_user_links(username: str, book_id: str, text: str) -> None:
    """Remember the links the user wrote in a message to this book (never a clicked choice's: the model's text)."""
    urls = urls_in_text(text)
    if not urls:
        return
    conn = get_db()
    try:
        _insert_user_links(conn, username, book_id, urls, _now_iso())
        conn.commit()
    finally:
        conn.close()


def user_links(username: str, book_id: str) -> List[str]:
    """The links the user wrote in this book's earlier messages, most recent first."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT url FROM user_links WHERE username = ? AND book_id = ? ORDER BY created_at DESC LIMIT ?",
                            (username, book_id, USER_LINKS_KEPT)).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


class Run:
    """One run's persisted state plus what only lives while it executes."""

    def __init__(self, run_id: str, username: str, book_id: str, request: Dict[str, Any], status: str = "queued",
                 created_at: Optional[str] = None) -> None:
        self.id = run_id
        self.username = username
        self.book_id = book_id
        self.request = request
        #: The request differs from the row's copy (or no row holds it yet): the next persist writes it.
        #: Whatever changes `request` after that sets this again.
        self.request_dirty = True
        self.status = status
        self.created_at = created_at or _now_iso()
        self.updated_at = self.created_at
        self.finished_at: Optional[str] = None
        self.snapshot: Optional[Dict[str, Any]] = None
        self.record: Dict[str, Any] = {"status": "running", "steps": 0, "trace": [], "touched": [], "timeline": []}
        self.result: Optional[Dict[str, Any]] = None
        self.pause: Optional[Dict[str, Any]] = None
        self.error: Optional[str] = None
        # Live only
        self.task: Optional[asyncio.Task] = None
        self.agent: Optional[AgentRun] = None
        self.ports: Optional["ServerPorts"] = None
        self.job: Optional[server_generation.GenerationJob] = None
        self.live_text = ""
        self.live_reasoning = ""
        self.reasoning_heads: List[str] = []
        self.unattended_steps = 0
        #: The next step goes without xAI's repetition check (a resume after `repeating_output`).
        self.skip_loop_check_once = False
        self.snapshots: List[Dict[str, Any]] = []
        self.last_response_items: List[Any] = []
        self.finished_monotonic: Optional[float] = None
        self.stop_requested = False
        #: Set by Stop: a polish (the button's run, or the polish_chapter tool) checks it between chunks.
        self.stop_event = asyncio.Event()
        #: Side calls in flight (polish chunks, analysis batches): Stop aborts them too.
        self.side_jobs: set = set()
        #: Its book is being deleted: the row is going, and nothing writes it again (RunEngine.delete_book).
        self.discarded = False

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.id, "bookId": self.book_id, "status": self.status, "createdAt": self.created_at, "updatedAt": self.updated_at,
            "finishedAt": self.finished_at, "userMessageId": self.request.get("userMessageId"),
            "assistantMessageId": self.request.get("assistantMessageId"), "prompt": self.request.get("prompt"),
            "activeDocumentId": self.request.get("activeDocumentId"), "selectedText": self.request.get("selectedText") or "",
            "clientId": self.request.get("clientId"), "record": self.record, "pause": self.pause, "error": self.error,
            # The run's own review mode: a queued run keeps the one it was sent with, and the chat input's held
            # switch shows the running run's (runInFlight.runningReviewMode).
            "reviewEdits": self.request.get("reviewEdits") is not False,
        }

    def detail(self) -> Dict[str, Any]:
        return {**self.summary(), "liveText": self.live_text, "liveReasoning": self.live_reasoning[-400:],
                "result": self.result, "snapshots": self.snapshots}

    def _write_row(self, conn) -> None:
        """The whole row, request included (its key sealed or dropped by the status, stored_request)."""
        self.updated_at = _now_iso()
        conn.execute("""INSERT INTO runs (id, username, book_id, status, created_at, updated_at, finished_at, request, snapshot, record, result, pause, error)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at, finished_at = excluded.finished_at,
                        request = excluded.request, snapshot = excluded.snapshot, record = excluded.record, result = excluded.result, pause = excluded.pause, error = excluded.error""",
                     (self.id, self.username, self.book_id, self.status, self.created_at, self.updated_at, self.finished_at,
                      json.dumps(stored_request(self.request, self.status), ensure_ascii=False), json.dumps(self.snapshot, ensure_ascii=False) if self.snapshot else None,
                      json.dumps(self.record, ensure_ascii=False), json.dumps(self.result, ensure_ascii=False) if self.result else None,
                      json.dumps(self.pause, ensure_ascii=False) if self.pause else None, self.error))

    def persist(self) -> None:
        if self.discarded:
            return
        conn = get_db()
        try:
            self._write_row(conn)
            conn.commit()
        finally:
            conn.close()
        self.request_dirty = False

    def persist_progress(self, also: Optional[Callable[[sqlite3.Connection], None]] = None) -> None:
        """What a step changes: the snapshot, the record and the columns beside them.

        Problem: every step wrote the whole row. The request is the client's entire conversation
          (every message, with its images and records), so each step serialized it again, sealed
          the API key again and rewrote it, for a value that had not changed; the bubble's row was
          then updated on a second connection with a second commit.
        Root cause: one upsert of all thirteen columns served every transition.
        Fix: a step updates only the columns it can change. The request is written by the full
          persist at each status change (which is also where its key is sealed or dropped), and
          here too whenever it changed since the row was written (`request_dirty`): the first
          step after a build stores the request with its `attachmentsText`, as before. `also`
          writes on the same connection and is committed with the row.
        """
        if self.discarded:
            return
        conn = get_db()
        try:
            if self.request_dirty:
                self._write_row(conn)
            else:
                self.updated_at = _now_iso()
                conn.execute("UPDATE runs SET status = ?, updated_at = ?, snapshot = ?, record = ?, pause = ?, error = ? WHERE id = ?",
                             (self.status, self.updated_at, json.dumps(self.snapshot, ensure_ascii=False) if self.snapshot else None,
                              json.dumps(self.record, ensure_ascii=False), json.dumps(self.pause, ensure_ascii=False) if self.pause else None,
                              self.error, self.id))
            if also is not None:
                also(conn)
            conn.commit()
        finally:
            conn.close()
        self.request_dirty = False

    @staticmethod
    def from_row(row) -> "Run":
        run = Run(row["id"], row["username"], row["book_id"], restored_request(json.loads(row["request"])), row["status"], row["created_at"])
        run.updated_at = row["updated_at"]
        run.finished_at = row["finished_at"]
        run.snapshot = json.loads(row["snapshot"]) if row["snapshot"] else None
        run.record = json.loads(row["record"]) if row["record"] else run.record
        run.result = json.loads(row["result"]) if row["result"] else None
        run.pause = json.loads(row["pause"]) if row["pause"] else None
        run.error = row["error"]
        return run
