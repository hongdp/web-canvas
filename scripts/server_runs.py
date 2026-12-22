"""The server-side run engine (backend_authority.md §2.3, §4.3).

A run is one chat turn executed on the server: the request is assembled
here (server_context), each step is a generation job (server_generation),
the tools write the document store (server_documents), and everything the
browser needs to render it arrives as `run.*` events on the book's event
stream (server_events). A run survives the tab: its state is persisted
after every step, so an API restart resumes it at its last completed step.

One run at a time per book; further requests queue. A run that does no
useful work is paused, never killed (the "Runaway runs" decision).

Exposes `engine` (the per-process RunEngine) and `router` (/api/books/{id}/runs*).
A run's row and stored request are server_run_store's; its ports, server_run_ports'.
"""
import asyncio
import json
import sqlite3
import logging
import secrets
import time
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, HTTPException, Request

import server_attachments
import server_context
import server_events
import server_generation
import server_plugins
import server_web
from server_auth import get_authenticated_username
from server_config import sanitize_id
from server_db import get_db
from server_run_ports import (SELECTION_PREVIEW_THROTTLE_S, ServerPorts, _AnalyzePort, _AttachmentsPort, _ConversationCall, _ModelCall,
                              _PolishPort, _Ui, _VisionPort, _WebPort)
from server_run_store import (ACTIVE_STATUSES, Run, RunFailed, RunStopped, _now_iso, _user_wrote, delete_book_runs, ensure_tables,
                              record_user_links, stored_request, user_links)
from wc_agent.polish import polish_offered
from wc_agent.registry import ToolRegistry, to_tool_specs
from wc_agent.run import AgentRun, StepOutput, StepUnavailable, offered_tools_for
from wc_agent.tools.ask_user import ask_user_tool
from wc_agent.tools.book_reads import BOOK_TOOLS, read_caps
from wc_agent.tools.chapter_state import applies_directly, commit_doc, doc_state, preview_rewrite, set_review_mode, user_edited
from wc_agent.tools.document_writes import DOCUMENT_WRITE_TOOLS, edit_paragraphs_tool, preview_selection_with_count, replace_text_tool
from wc_agent.tools.paragraph_moves import PARAGRAPH_MOVE_TOOLS
from wc_agent.tools.plan import plan_tool
from wc_agent.tools.polish_chapter import polish_chapter_tool
from wc_agent.tools.view_images import probe_local_model, view_images_tool
from wc_agent.tools.web import WEB_TOOLS
from wc_agent.types import urls_in_text
from wc_agent.types import ToolContext, chapter_outline, create_run_state
from wc_text.reminders import REPEAT_PAUSE_STEPS, queued_request_reminder, structure_changed_reminder, user_edited_reminder, wrap_reminder
from wc_text.plan import previous_turn_plan
from wc_text.context_window import resolve_context_window_tokens
from wc_text.policy import resolve_run_settings
from wc_text.protocol_choice import resolve_document_protocol
from wc_text.provider_profile import get_cache_profile, target_prompt_tokens
from wc_text.document_tools import to_openai_tools
from wc_text.chapters import cite_chapter
from wc_text.paragraphs import chapter_chars
from wc_text.jsstr import js_trim
from wc_text.stream_handlers import ASSISTANT_PLACEHOLDER, build_completion_warnings, split_streaming_response
from wc_text.text import is_blank_content, strip_incomplete_end_tag, trim_incomplete_html_tail
from wc_text.tool_call_stream import finish_tool_calls

logger = logging.getLogger("web_canvas.runs")
router = APIRouter()

CHAT_TOOLS = ToolRegistry([*DOCUMENT_WRITE_TOOLS, edit_paragraphs_tool, replace_text_tool, *PARAGRAPH_MOVE_TOOLS, *BOOK_TOOLS, view_images_tool, polish_chapter_tool, *WEB_TOOLS, plan_tool, ask_user_tool])

# ── Limits (the "Runaway runs" decision) ─────────────────────────────────────
#: Steps that repeated the same calls and wrote nothing before the run is
#: paused — after the loop's own nudge at REPEAT_NUDGE_STEPS (wc_text.reminders).
REPEAT_STEPS = REPEAT_PAUSE_STEPS
#: Steps shown in a pause notice, for the user to judge.
PAUSE_DETAIL_STEPS = 3
# A step that broke after it started streaming, or looped, is redone this many
# times before the run pauses (agentic_chat_loop.md §0.10).
STEP_REDO_BUDGET = 1
REPETITION_RETRY_NOTE = ("Your previous attempt at this reply was stopped because it began repeating the same text over and over. "
                         "Write the reply again from the start without repeating yourself. If the user asked for something repetitive, "
                         "write only as much of it as they asked for. If you cannot go on, say so and ask the user.")
#: The pause a step ends in when the provider declined partway (job error kind "refusal"); shown to the user, not the model.
REFUSAL_PAUSE_MESSAGE = ('The provider ended the reply partway with stop_reason "refusal"; nothing from that reply was applied. '
                         "Resume to send the step again, or stop and rephrase your request.")
#: Steps a run may take with no tab attached to the book before it pauses on
#: its own; the user's own limit applies while someone is watching.
UNATTENDED_STEP_CEILING = 12
#: Finished runs stay listed this long, so a reloading tab can settle its bubble.
FINISHED_RUN_TTL_SECONDS = 10 * 60
SPLIT_THROTTLE_S = 0.1
#: How long deleting a book waits for its running run to stop before its task is cancelled.
DELETE_STOP_WAIT_S = 10.0
#: A native tool call's preview is computed at most this often per call: the selection preview's own
#: cadence, the shortest of the editor port's two, so neither port publishes less often for it.
TOOL_PREVIEW_THROTTLE_S = SELECTION_PREVIEW_THROTTLE_S


# ── The engine ───────────────────────────────────────────────────────────────

class RunEngine:
    def __init__(self) -> None:
        self.runs: Dict[str, Run] = {}
        self.queue_held: Dict[tuple, bool] = {}
        self._loaded = False

    # ── lookup ────────────────────────────────────────────────────────────
    def _key(self, run: Run) -> tuple:
        return (run.username, run.book_id)

    def get(self, username: str, run_id: str) -> Optional[Run]:
        run = self.runs.get(run_id)
        return run if run and run.username == username else None

    def active(self, username: str, book_id: str) -> List[Run]:
        self.prune()
        return sorted((r for r in self.runs.values() if r.username == username and r.book_id == book_id and r.status in ACTIVE_STATUSES),
                      key=lambda r: r.created_at)

    def listed(self, username: str, book_id: str) -> List[Run]:
        self.prune()
        return sorted((r for r in self.runs.values() if r.username == username and r.book_id == book_id), key=lambda r: r.created_at)

    def queued(self, username: str, book_id: str) -> List[Run]:
        """The book's requests waiting their turn, oldest first."""
        return [r for r in self.active(username, book_id) if r.status == "queued"]

    def running(self, username: str, book_id: str) -> Optional[Run]:
        return next((r for r in self.runs.values() if r.username == username and r.book_id == book_id and r.status == "running"), None)

    def prune(self) -> None:
        now = time.monotonic()
        for run_id, run in list(self.runs.items()):
            if run.finished_monotonic is not None and now - run.finished_monotonic > FINISHED_RUN_TTL_SECONDS:
                del self.runs[run_id]

    def queue_is_held(self, username: str, book_id: str) -> bool:
        return self.queue_held.get((username, book_id), False)

    def set_queue_held(self, username: str, book_id: str, held: bool) -> None:
        self.queue_held[(username, book_id)] = held
        conn = get_db()
        try:
            conn.execute("INSERT INTO run_books (username, book_id, queue_held) VALUES (?, ?, ?) ON CONFLICT(username, book_id) DO UPDATE SET queue_held = excluded.queue_held",
                         (username, book_id, 1 if held else 0))
            conn.commit()
        finally:
            conn.close()

    def _release_hold_if_drained(self, username: str, book_id: str) -> None:
        """The book's queue hold ends with the last request it held.

        Problem: Stop held the book's queue, and nothing in the app released it (its one release, POST
          /runs/queue, has no client): from the first Stop on, every request that queued behind a running
          turn in that book stayed queued until "send now", across restarts.
        Root cause: the hold was a flag on the book, not on the requests that were waiting when Stop was
          pressed, so it outlived them.
        Fix: the hold covers the requests queued at Stop. It is released wherever the book's queue can
          become empty (a run finalized or removed, a queued one started now, a restart that finds none),
          and before a new request is queued or launched into an empty queue, so a later turn's request
          starts on its own.
        """
        if self.queue_is_held(username, book_id) and not self.queued(username, book_id):
            self.set_queue_held(username, book_id, False)

    # ── events ────────────────────────────────────────────────────────────
    def publish(self, run: Run, kind: str, payload: Dict[str, Any]) -> None:
        server_events.hub.publish(run.username, run.book_id, {"type": "run", "kind": kind, "runId": run.id, **payload})

    def attended(self, run: Run) -> bool:
        return server_events.hub.subscriber_count(run.username, run.book_id) > 0

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def recover(self) -> None:
        """At startup: runs that were running or queued when the process died continue."""
        if self._loaded:
            return
        self._loaded = True
        ensure_tables()
        conn = get_db()
        try:
            rows = conn.execute(f"SELECT * FROM runs WHERE status IN ({', '.join('?' * len(ACTIVE_STATUSES))}) ORDER BY created_at",
                                ACTIVE_STATUSES).fetchall()
            held = conn.execute("SELECT username, book_id, queue_held FROM run_books").fetchall()
        finally:
            conn.close()
        for h in held:
            self.queue_held[(h["username"], h["book_id"])] = bool(h["queue_held"])
        for row in rows:
            run = Run.from_row(row)
            self.runs[run.id] = run
        # A hold whose requests are all gone (one stored before holds were released) ends here.
        for key in [k for k, on in self.queue_held.items() if on]:
            self._release_hold_if_drained(*key)
        for run in list(self.runs.values()):
            if run.status == "running":
                logger.info("Run %s: resuming after restart at step %s", run.id, (run.snapshot or {}).get("stepsTaken", 0))
                self._launch(run)
        for key in {self._key(r) for r in self.runs.values() if r.status == "queued"}:
            self._advance(*key)

    def submit(self, username: str, book_id: str, request: Dict[str, Any]) -> Run:
        # A new turn supersedes any earlier paused run in this book that the user abandoned.
        self.stop_paused(username, book_id)
        run = Run(f"run-{secrets.token_hex(6)}", username, book_id, request)
        if _user_wrote(request):
            record_user_links(username, book_id, request.get("prompt") or "")
        # Into an empty queue: a hold left by an earlier Stop has nothing left to hold.
        self._release_hold_if_drained(username, book_id)
        self.runs[run.id] = run
        self._write_messages_at_start(run)
        if self.running(username, book_id) is None:
            self._launch(run)
        else:
            run.persist()
            position = len(self.queued(username, book_id))
            self.publish(run, "queued", {"run": run.summary(), "position": position})
        return run

    def _advance(self, username: str, book_id: str) -> None:
        if self.running(username, book_id) is not None or self.queue_is_held(username, book_id):
            return
        queued = self.queued(username, book_id)
        if queued:
            self._launch(queued[0])

    def _launch(self, run: Run) -> None:
        run.status = "running"
        run.stop_requested = False
        run.stop_event = asyncio.Event()
        run.persist()
        run.task = asyncio.create_task(self._guarded(run, self._execute(run)))

    def stop(self, run: Run) -> None:
        """Stop holds the queue: the current run stops, the requests queued now stay queued (until each is
        started or removed; see _release_hold_if_drained)."""
        if run.status == "queued":
            self._finalize(run, "stopped", content_note="⏹️ Removed before it started.")
            return
        if run.status == "paused":
            self._finalize(run, "stopped", content_note="⏹️ Stopped while paused.")
            return
        if run.status != "running":
            return
        if self.queued(run.username, run.book_id):
            self.set_queue_held(run.username, run.book_id, True)
        run.stop_requested = True
        run.stop_event.set()
        for side in list(run.side_jobs):
            side.abort()
        if run.agent:
            run.agent.cancel()
        if run.job is not None:
            run.job.abort()

    @staticmethod
    def _set_review_edits(run: Run, review_edits: Optional[bool]) -> None:
        """A paused run continues in the review mode the tab shows now (the chat input's switch).

        Problem: a run kept the mode it started with, so the switch had to be held while any run
          was paused — and a paused run nobody resumed held it through every later turn.
        Fix: a resume and an answer carry the switch; the stored request (a rebuild reads it) and the
          live run state both take it.
        """
        if review_edits is None:
            return
        run.request["reviewEdits"] = review_edits
        run.request_dirty = True
        if run.agent is not None:
            set_review_mode(run.agent.ctx, review_edits)

    def resume(self, run: Run, review_edits: Optional[bool] = None) -> bool:
        if run.status != "paused":
            return False
        if self.running(run.username, run.book_id) is not None:
            return False
        self._set_review_edits(run, review_edits)
        run.status = "running"
        # The user saw what it was repeating and chose to go on: that step goes without the check.
        run.skip_loop_check_once = (run.pause or {}).get("reason") == "repeating_output"
        run.pause = None
        run.unattended_steps = 0
        run.persist()
        run.task = asyncio.create_task(self._guarded(run, self._execute(run, resuming=True)))
        return True

    def start_now(self, run: Run) -> bool:
        if run.status != "queued" or self.running(run.username, run.book_id) is not None:
            return False
        self._launch(run)
        self._release_hold_if_drained(run.username, run.book_id)
        return True

    def remove(self, run: Run) -> bool:
        if run.status not in ("queued", "paused"):
            return False
        self._finalize(run, "stopped", content_note="⏹️ Removed.")
        return True

    def stop_paused(self, username: str, book_id: str, *, keep_message_ids: Optional[Set[str]] = None,
                    silent: bool = False, advance: bool = True) -> int:
        """Finalize abandoned or orphaned paused runs for a book.

        Problem: a paused run that the user neither resumed nor answered stayed
          `paused` in SQLite across later turns and even across Clear Chat. On the
          next reload or catch-up, `reconcileServerRuns` re-appended its old
          user/assistant bubbles (`Thinking...`) to the bottom of the chat.
        Root Cause: neither submitting a new turn nor replacing the book's
          messages (e.g. Clear Chat) finalized superseded or orphaned `paused` runs.
        Fix: `submit()` stops earlier paused runs in the same book, and
          `PUT /api/books/{id}` stops paused runs whose `assistantMessageId` is no
          longer in the saved conversation. When a paused run's bubble is already
          gone from `messages`, finalize it silently (no message write, no
          `finished` SSE event, removed from `self.runs`) so `applyRunEvent`
          cannot resurrect the deleted bubbles; `advance=False` on Clear Chat
          prevents stopping a paused run from launching a queued run into the
          freshly cleared conversation.
        """
        paused = [r for r in self.runs.values() if r.username == username and r.book_id == book_id and r.status == "paused"]
        existing_ids: Optional[Set[str]] = keep_message_ids
        if existing_ids is None and paused:
            conn = get_db()
            try:
                existing_ids = {
                    row["id"] for row in conn.execute(
                        "SELECT id FROM messages WHERE username = ? AND book_id = ?",
                        (username, book_id),
                    ).fetchall()
                }
            finally:
                conn.close()

        stopped = 0
        for run in paused:
            msg_id = run.request.get("assistantMessageId")
            if keep_message_ids is not None and msg_id and msg_id in keep_message_ids:
                continue
            bubble_missing = not msg_id or (existing_ids is not None and msg_id not in existing_ids)
            self._finalize(run, "stopped", content_note="⏹️ Stopped while paused.",
                           silent=silent or bubble_missing, advance=advance)
            stopped += 1

        if not self._loaded:
            stopped += self._stop_unloaded_paused_rows(username, book_id, keep_message_ids=keep_message_ids)
        return stopped

    def _stop_unloaded_paused_rows(self, username: str, book_id: str, *, keep_message_ids: Optional[Set[str]]) -> int:
        conn = get_db()
        try:
            try:
                rows = conn.execute(
                    "SELECT id, request FROM runs WHERE username = ? AND book_id = ? AND status = 'paused'",
                    (username, book_id),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return 0
                raise
            if not rows:
                return 0
            now = _now_iso()
            stopped = 0
            for row in rows:
                if row["id"] in self.runs:
                    continue
                try:
                    req = json.loads(row["request"]) if row["request"] else {}
                except (TypeError, ValueError):
                    req = {}
                msg_id = req.get("assistantMessageId") if isinstance(req, dict) else None
                if keep_message_ids is not None and msg_id and msg_id in keep_message_ids:
                    continue
                cleaned_req = json.dumps(stored_request(req, "stopped"), ensure_ascii=False) if isinstance(req, dict) else row["request"]
                conn.execute(
                    "UPDATE runs SET status = 'stopped', pause = NULL, snapshot = NULL, finished_at = ?, updated_at = ?, request = ? "
                    "WHERE id = ? AND status = 'paused'",
                    (now, now, cleaned_req, row["id"]),
                )
                stopped += 1
            if stopped:
                conn.commit()
            return stopped
        finally:
            conn.close()

    async def delete_book(self, username: str, book_id: str) -> None:
        """A deleted book's runs go with it: none is left running, listed, held or stored.

        Problem: deleting a book left its runs and its queue hold in the database (each with the
          request's prompt, selected text and results) and in the engine: a running run kept writing,
          and a book later made under the same id inherited the hold.
        Root cause: the book's delete removed every other table of the book, but runs were the engine's.
        Fix: the book's queued and paused runs are finalized, the running one is stopped and awaited
          (its task cancelled after DELETE_STOP_WAIT_S), all of them leave the engine and the hold, and
          only then are their rows deleted. Each is marked `discarded` first, so a persist that comes late
          writes nothing, and neither the hold nor the queue moves on for them (_finalize). Runs sent
          to the book meanwhile are taken the same way.
        """
        key = (username, book_id)
        while True:
            runs = [r for r in self.runs.values() if self._key(r) == key]
            if not runs:
                break
            for run in runs:
                run.discarded = True
            for run in runs:
                if run.status in ("queued", "paused"):
                    self._finalize(run, "stopped", content_note="⏹️ Removed.")
            for run in runs:
                if run.status == "running":
                    self.stop(run)
                    await self._stopped(run)
            for run in runs:
                self.runs.pop(run.id, None)
        self.queue_held.pop(key, None)
        delete_book_runs(username, book_id)

    @staticmethod
    async def _stopped(run: Run) -> None:
        """Wait for a stopped run's task to end. One that does not within DELETE_STOP_WAIT_S has its model
        call aborted and its task cancelled (a step awaits its call even when cancelled), and is waited
        for that long again; past that it is left, discarded, and logged."""
        task = run.task
        if task is None or task.done():
            return
        done, _ = await asyncio.wait({task}, timeout=DELETE_STOP_WAIT_S)
        if done:
            return
        if run.job is not None:
            run.job.abort()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=DELETE_STOP_WAIT_S)
        if not done:
            logger.warning("Run %s did not end when its book was deleted", run.id)

    def set_view(self, run: Run, document_id: str) -> None:
        if run.ports is not None:
            run.ports.view = document_id

    def steer(self, run: Run, text: str, message_id: Optional[str] = None, from_choice: bool = False) -> bool:
        """A message sent while the run works goes to the run (agentic_chat_loop.md §0.8); only a running run takes it."""
        if run.status != "running" or run.agent is None or run.stop_requested:
            return False
        run.agent.steer(text, message_id, from_choice)
        if not from_choice:
            record_user_links(run.username, run.book_id, text)
        # In the snapshot, so a restart between steps keeps it.
        run.snapshot = run.agent.snapshot()
        run.persist_progress()
        return True

    # ── execution ─────────────────────────────────────────────────────────
    async def _guarded(self, run: Run, work) -> None:
        """A run's task: `work` to its end. A stop ends the run as stopped, any other failure as an
        error; a cancelled task (the process is going down) leaves the run as it stands, to be resumed."""
        try:
            await work
        except RunStopped:
            self._finalize(run, "stopped")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — any failure ends the run with its error on the bubble
            logger.warning("Run %s failed: %s", run.id, exc)
            run.error = str(exc) or "Run failed"
            self._finalize(run, "error")
        finally:
            run.job = None

    def _restore_agent(self, run: Run) -> None:
        """Put a rebuilt agent back at its snapshot's step. The chapters it had seen are checked against
        the book as it is now, listed once."""
        contents: Dict[str, str] = {}
        for chapter in run.ports.chapters():
            contents.setdefault(chapter["id"], chapter["content"])
        run.agent.restore(run.snapshot, contents.get)

    async def _execute(self, run: Run, resuming: bool = False) -> None:
        if run.request.get("polish"):
            await self._execute_polish(run)
            return
        # Problem: `_build()` can emit pre-step `"progress"` events (model auto-wake, conversation
        #   compaction), which used to precede `"started"`. Queued runs promoted by `_advance()` and
        #   other tabs watching SSE dropped those progress events and stayed without a Stop button
        #   until `_build()` finished; the event stream also violated `kinds[0] == "started"`.
        # Root Cause: `"started"` was only published after `await self._build(run)`.
        # Fix: publish `"started"` once before `_build()` so every tab attaches immediately and
        #   displays wake/compaction progress, matching `_execute_polish()`.
        restarting = bool(run.snapshot and run.snapshot.get("stepsTaken") and (run.agent is None or not run.agent.steps_taken))
        if restarting:
            run.record = {**run.record, "status": "running"}
        started_payload: Dict[str, Any] = {"run": run.summary(), "resumed": True} if (resuming or restarting) else {"run": run.summary()}
        self.publish(run, "started", started_payload)
        if run.agent is None:
            await self._build(run)
        agent = run.agent
        assert agent is not None
        if run.snapshot and run.snapshot.get("stepsTaken") and not agent.steps_taken:
            # A restart: continue from the last completed step.
            self._restore_agent(run)
            await agent.resume()
        elif resuming and (agent.has_next or agent.steps_taken):
            await agent.resume()
        else:
            # Fresh start, or paused before its first step got through and rebuilt after a restart.
            await agent.start()

    async def _execute_polish(self, run: Run) -> None:
        """The Polish button's run: one chapter through the polish model, no agent loop.

        It was the one turn left in the tab (backend_authority.md phase 4): the
        button called the model from the browser, so closing the page lost it.
        Here it is a run like any other — queued behind a running turn, stopped
        by Stop, rejoined by a reload — whose record has the shape the tab's
        polish built: a user line, one tool line, the chapter in "changed this turn".
        """
        doc_id = run.request["polish"]["documentId"]
        zh = run.request["polish"].get("language") == "zh"
        ports = ServerPorts(self, run)
        run.ports = ports
        chapters = ports.chapters()
        index = next((i for i, c in enumerate(chapters) if c["id"] == doc_id), -1)
        if index < 0:
            raise RunFailed("The chapter to polish is gone.")
        ports.start_id = ports.view = ports.expected = doc_id
        ports.original = chapters[index]["content"]
        ports.load_image_numbers(chapters)
        ctx = ToolContext(ports, ports, ports, ports, _Ui(ports), create_run_state(doc_id), polish=_PolishPort(run))
        ctx.run.review_edits = run.request.get("reviewEdits") is not False
        # Not the start chapter for commit_doc: the polish takes its version snapshot here, before the change.
        target = {"id": doc_id, "title": chapters[index]["title"], "number": index + 1, "isStart": False}
        self.publish(run, "started", {"run": run.summary()})
        st = doc_state(ctx, target)
        if is_blank_content(st.html):
            raise RunFailed("The chapter is empty.")
        cite = cite_chapter(target)
        ctx.ui.writing(doc_id)
        try:
            outcome = await ctx.polish.run(ctx.images.preserve(st.html), lambda done, total: ports.progress(
                f"✨ 润色中 {done}/{total}…" if zh else f"✨ Polishing {done}/{total}…"))
        finally:
            ctx.ui.writing(None)
            ports.progress(None)
        discarded = user_edited(ctx, doc_id)
        kept_for_review = False
        if outcome["polished"] > 0 and not discarded:
            st.html = ctx.images.restore(outcome["html"])
            st.dirty = True
            # Its own signal, not ctx.run.notes: those carry other notes too (a rename by heading).
            kept_for_review = not ctx.run.review_edits and not applies_directly(ctx, st.original)
            commit_doc(ctx, target, st)
        polished = 0 if discarded else outcome["polished"]
        line = f"✨ polished {cite} ({polished} of {outcome['chunks']} chunk(s) rewritten)"
        notes = "\n\n".join(n for n in [
            ((f"保留初稿的段落：{'；'.join(outcome['kept'])}" if zh else f"Kept as drafted — {'; '.join(outcome['kept'])}") if outcome["kept"] else ""),
            (("⏹️ 已停止，未完成的段落保留初稿。" if zh else "⏹️ Stopped; unfinished chunks kept their draft.") if outcome["stopped"] else ""),
            (("你在润色期间改动了这一章，润色结果已丢弃。" if zh else "You edited the chapter while it was being polished, so the polish was discarded.") if discarded else ""),
            # commit_doc kept the polish as a diff on a chapter with changes still under review
            # (applies_directly): no tool result carries that here, so the bubble says it. A polish
            # leaves headings as they are, so it never renames the chapter.
            (("这一章还有待审阅的修改，所以润色结果也以 diff 显示，等你审阅。" if zh else "The chapter has changes still under review, so the polish was added to them as a diff to review.")
             if kept_for_review else ""),
        ] if n)
        ctx.run.notes.clear()
        status = "stopped" if outcome["stopped"] else "done"
        run.record = {"status": status, "steps": 1, "trace": [line],
                      "touched": [{"documentId": doc_id, "titleAtRun": target["title"], "kind": "polished",
                                   "changes": polished, "failed": outcome["chunks"] - polished}],
                      "timeline": [{"type": "tool", "line": line, "ok": polished > 0}],
                      "prefix": None, "suffix": notes or None, "plan": []}
        run.result = {"content": _join(line, notes), "record": run.record, "reasoningItems": [], "readIds": [],
                      "usage": None, "snapshots": run.snapshots}
        self._finalize(run, status)

    async def _build(self, run: Run) -> None:
        req = run.request
        ports = ServerPorts(self, run)
        run.ports = ports
        chapters = ports.chapters()
        if not any(c["id"] == ports.start_id for c in chapters):
            if not chapters:
                raise RunFailed("The book has no chapters.")
            ports.start_id = chapters[0]["id"]
            ports.view = ports.expected = ports.start_id
        ports.original = next(c["content"] for c in chapters if c["id"] == ports.start_id)
        ports.load_image_numbers(chapters)
        provider = req["provider"]
        config = req.get("config") or {}
        scope = _scope(req)
        state = server_context.load_state(run.username, run.book_id, scope)
        # A LAN link the user wrote in an earlier turn of this book opens too ("read that post again");
        # it is not one of this turn's sources (user_urls), so it is not kept as an attachment again.
        earlier_links = user_links(run.username, run.book_id)
        if provider == "ollama" and server_plugins.is_configured():
            # Problem: on a cold start after an API restart while a plugin-managed local model is stopped,
            #   probe_local_model() ran before ensure_started_for_config() woke the server, so turn 1 fell
            #   back to the 32K window and vision=False (later flipping tools on turn 2 and busting cache).
            # Root Cause: auto-wake only ran inside server_generation._dispatch_with_retries, after _build().
            # Fix: wake any matching managed local model before probing so turn 1 sees true n_ctx and vision.
            woke_progress = [False]

            def _on_wake_wait(waited_sec: int) -> None:
                woke_progress[0] = True
                ports.progress(f"⏳ Starting model — {waited_sec}s so far…")

            def _check_wake_abort() -> None:
                if run.stop_requested or run.stop_event.is_set():
                    raise RunStopped()

            try:
                await server_plugins.ensure_started_for_config(
                    provider,
                    config,
                    on_wait=_on_wake_wait,
                    check_abort=_check_wake_abort,
                )
            finally:
                if woke_progress[0]:
                    ports.progress(None)
        local_info = await probe_local_model(provider, config)
        # Prefer live-probed contextWindow for local ollama over a missing or stale browser value
        # (e.g. model was stopped when the tab loaded, or --ctx-size changed without a page reload).
        discovered_window = local_info["contextWindow"] if local_info["contextWindow"] is not None else req.get("contextWindowTokens")
        prompt_target = target_prompt_tokens(get_cache_profile(provider), resolve_context_window_tokens(provider, config.get("model") or "", discovered_window))
        ctx = ToolContext(ports, ports, ports, ports, _Ui(ports), create_run_state(ports.start_id),
                          polish=_PolishPort(run) if polish_offered(provider, config) else None, analyze=_AnalyzePort(run, prompt_target),
                          attachments=_AttachmentsPort(run.username, run.book_id),
                          web=_WebPort(run.username, lambda: ctx.run.user_urls + earlier_links) if config.get("webAccess") is not False and server_web.available() else None,
                          vision=_VisionPort(run.username) if local_info["vision"] else None)
        history = self._history_for(run)
        # A summary asked for at the end of the live conversation offers the turn's tools, as the turn's steps
        # do: the tools are part of the cached prefix (cache_continuity.md §3.4).
        offered = offered_tools_for(CHAT_TOOLS, ctx, resolve_document_protocol(provider, config.get("documentProtocol")),
                                    resolve_run_settings(provider, config)["agentTools"])
        try:
            assembled = await server_context.assemble_request(
                provider=provider, config=config, prompt_text=req["prompt"], images=req.get("images"),
                history=history, documents=chapters, active_document_id=ports.start_id,
                selected_text=ports.selected_text, custom_instructions=req.get("customInstructions"),
                context_window_tokens=discovered_window, state=state, image_registry=ports.image_registry,
                attachments=server_attachments.list_attachments(run.username, run.book_id),
                stored_summary=server_context.load_chat_summary(run.username, run.book_id),
                summarize=_ModelCall(run, None, "low", f"{run.book_id}:summary"),
                transcripts=server_context.load_transcripts(run.username, run.book_id,
                                                            [str(m.get("id")) for m in history if m.get("role") == "assistant" and m.get("id")], scope),
                turn=str(req.get("assistantMessageId") or ""),
                summarize_live=_ConversationCall(run, to_tool_specs(offered)),
                on_progress=ports.progress,
                is_stopped=lambda: run.stop_requested or run.stop_event.is_set())
        except Exception:
            if run.stop_requested or run.stop_event.is_set():
                raise RunStopped()
            raise
        server_context.save_state(run.username, run.book_id, scope, state, _now_iso())
        if assembled.get("chatSummary"):
            server_context.save_chat_summary(run.username, run.book_id, assembled["chatSummary"], _now_iso())
        run.request["attachmentsText"] = assembled["attachmentsText"]
        run.request_dirty = True
        run.record["prefix"] = assembled["attachmentsText"] or None
        settings = assembled["settings"]
        ctx.run = create_run_state(ports.start_id, assembled["inContextIds"], ports.original, chapter_outline(chapters),
                                   text_seen=server_context.text_seen_in_context(chapters, assembled["inContextIds"]))
        # The pages the user linked are the turn's sources: web_read keeps them as attachments (attachments_and_web.md §2d).
        # A clicked ask_user choice is the model's text, not the user's: its links are not theirs (nor a LAN opening).
        ctx.run.user_urls = [] if req.get("promptFromChoice") else urls_in_text(req["prompt"])
        ctx.run.review_edits = req.get("reviewEdits") is not False
        ports.last_outline = chapter_outline(chapters)
        for doc_id in ctx.run.known:
            ports.watched[doc_id] = next((c["revision"] for c in chapters if c["id"] == doc_id), 0)
        long_reasoning = config.get("longReasoningReminderTokens")
        # What one read may return follows the same target (read_and_list.md §2a).
        ctx.run.read_call_cap, ctx.run.read_chapter_cap = read_caps(prompt_target)
        # The prompt a step may use: the window's target less the output reserve (capped at half the
        # window so a large maxOutputTokens setting cannot disable mid-run elision; wc_text.run_compaction).
        output_reserve = min(int(config.get("maxOutputTokens") or 16_384), prompt_target // 2)
        prompt_limit = prompt_target - output_reserve
        run.agent = AgentRun(
            registry=CHAT_TOOLS, ctx=ctx, write_protocol=assembled["protocol"],
            driver=lambda messages, step, final: self._step(run, messages, step, final),
            observer=_Observer(self, run), budgets=settings["budgets"], policy=settings["policy"],
            agent_tools=settings["agentTools"], initial_messages=assembled["apiMessages"],
            guard=lambda agent: self._guard(run, agent),
            long_reasoning_tokens=int(long_reasoning) if isinstance(long_reasoning, (int, float)) and long_reasoning > 0 else 0,
            reminders=lambda agent: self._reminders(run, agent), prompt_token_limit=max(0, prompt_limit),
            # A new turn picks up the plan the previous one left unfinished (wc_text.reminders.carried_plan_reminder).
            carried_plan=previous_turn_plan(history, str(req.get("assistantMessageId") or "")))

    def _history_for(self, run: Run) -> List[Dict[str, Any]]:
        """The conversation before this turn.

        The client's copy, with two corrections for a request that waited in
        the queue: a bubble that was still a placeholder when it was sent is
        read from the messages table (the server wrote the finished turn
        there), and turns that landed after the snapshot are appended.
        """
        history = list(run.request.get("history") or [])
        own = {run.request.get("userMessageId"), run.request.get("assistantMessageId")}
        conn = get_db()
        try:
            rows = conn.execute("SELECT * FROM messages WHERE username = ? AND book_id = ? ORDER BY sort_order",
                                (run.username, run.book_id)).fetchall()
        finally:
            conn.close()
        by_id = {m["id"]: m for m in rows}

        def from_row(m) -> Dict[str, Any]:
            entry: Dict[str, Any] = {"id": m["id"], "role": m["role"], "content": m["content"]}
            for column, key in (("agent", "agent"), ("reasoning_items", "reasoningItems")):
                if m[column]:
                    try:
                        entry[key] = json.loads(m[column])
                    except ValueError:
                        pass
            return entry

        merged: List[Dict[str, Any]] = []
        last_order = -1
        for m in history:
            row = by_id.get(m.get("id"))
            if row is not None:
                last_order = max(last_order, row["sort_order"])
                if m.get("role") == "assistant" and m.get("content") == ASSISTANT_PLACEHOLDER and row["content"] != ASSISTANT_PLACEHOLDER:
                    merged.append({**m, **from_row(row)})
                    continue
            merged.append(m)
        known = {m.get("id") for m in history} | own
        for m in rows:
            if m["id"] in known or m["sort_order"] <= last_order or m["role"] not in ("user", "assistant") or m["content"] == ASSISTANT_PLACEHOLDER:
                continue
            merged.append(from_row(m))
        return merged

    async def _step(self, run: Run, messages: List[Dict[str, Any]], step: int, final: bool) -> StepOutput:
        """One model call, as a generation job whose events are forwarded live.

        A job that broke after it started streaming, or that xAI's repetition
        detector stopped, is sent once more (the preview discarded, the tab
        told the step starts over; a loop gets a reminder). When that is not
        enough, or the stream went idle, the step is unavailable and the run
        pauses (agentic_chat_loop.md §0.10). A provider that declined partway
        (a "refusal" job) pauses it at once, without a redo. Other failures end the run.
        """
        if run.stop_requested:
            raise RunStopped()
        provider = run.request["provider"]
        # A resume after `repeating_output` sends the step without the check: the user chose to go on.
        loop_check = provider == "grok" and not run.skip_loop_check_once
        run.skip_loop_check_once = False
        request_messages = messages
        notice: Optional[str] = None
        redone = 0
        while True:
            job = await self._run_step_job(run, request_messages, step, final, loop_check, notice)
            if job.status == "aborted":
                raise RunStopped()
            if job.status != "error":
                break
            kind = job.error_kind or "fatal"
            redo = kind == "repetition" or (kind == "transient" and job.failed_after_output)
            if redo and redone < STEP_REDO_BUDGET and not run.stop_requested:
                redone += 1
                if run.ports is not None:
                    run.ports.discard_preview()
                if kind == "repetition":
                    request_messages = [*messages, {"role": "user", "content": wrap_reminder(REPETITION_RETRY_NOTE)}]
                    notice = "🔁 The reply started repeating itself; writing it again."
                else:
                    notice = "🔁 The connection dropped mid-reply; writing it again."
                logger.info("Run %s step %s: %s (%s); redoing it", run.id, step, kind, job.error)
                continue
            # Problem: a provider that declined partway (Anthropic's stop_reason "refusal" after some
            #   text or a tool call) finished the step as if the reply were complete, and the run
            #   executed the half reply.
            # Root Cause: only a refusal with no output at all was an error; anything else that
            #   streamed counted as a normal end.
            # Fix: the job fails as kind "refusal" (wc_providers/anthropic.py). Nothing of the reply
            #   runs (the driver raises before step_done), its live preview is discarded, and the run
            #   PAUSES with its state: re-sending the same request to get another outcome is the
            #   user's call (resume, or stop and rephrase), never the run's.
            if kind == "refusal":
                if run.ports is not None:
                    run.ports.discard_preview()
                logger.info("Run %s step %s: the provider declined partway (%s); pausing", run.id, step, job.error)
                raise StepUnavailable({"reason": "step_failed", "stopReason": "refusal", "message": REFUSAL_PAUSE_MESSAGE})
            if kind == "repetition":
                raise StepUnavailable({"reason": "repeating_output", "triggers": list(job.loop_triggers),
                                       "message": f"The reply kept repeating itself ({', '.join(job.loop_triggers)})."})
            if kind in ("transient", "idle"):
                raise StepUnavailable({"reason": "step_failed", "message": job.error or "The model call failed."})
            raise RunFailed(job.error or "Generation failed.")
        calls = finish_tool_calls({i: {"id": c.get("id"), "name": c.get("name"), "argumentsText": c.get("arguments") or "",
                                       **({"signature": c["signature"]} if c.get("signature") else {})}
                                   for i, c in job.tool_calls.items()})
        run.last_response_items = list(job.response_items)
        return StepOutput(job.buffer, calls, thinking=list(job.thinking_blocks) or None,
                          response_items=list(job.response_items) or None, usage=job.usage)

    async def _run_step_job(self, run: Run, messages: List[Dict[str, Any]], step: int, final: bool, loop_check: bool,
                            notice: Optional[str]) -> server_generation.GenerationJob:
        """Stream one attempt of a step to a terminal job, forwarding its events."""
        agent, ports = run.agent, run.ports
        assert agent is not None and ports is not None
        req = run.request
        provider = req["provider"]
        offered = agent.offered_tools()
        config = {**(req.get("config") or {}), "conversationId": run.book_id,
                  "tools": to_openai_tools(to_tool_specs(offered)) if offered else None,
                  "toolChoice": "none" if final and offered else None,
                  "loopCheck": True if loop_check else None}
        config = {k: v for k, v in config.items() if v is not None}
        job = server_generation.registry.create(run.username, {"kind": "run", "runId": run.id, "step": step, "bookId": run.book_id})
        job.input_chars = sum(len(str(m.get("content") or "")) for m in messages)
        job.conversation = run.book_id
        job.provider = provider
        job.base_url = str(config.get("baseUrl") or "") or None
        job.model = str(config.get("model") or "") or None
        run.job = job
        run.live_text = ""
        run.live_reasoning = ""
        queue: asyncio.Queue = asyncio.Queue()
        job.subscribers.add(queue)
        task = asyncio.create_task(server_generation.run_job(job, provider, config, messages))
        job.task = task  # what GenerationJob.abort cancels
        tool_acc: Dict[int, Dict[str, Any]] = {}
        tool_previewed: Dict[int, float] = {}   # call index → when its last preview ran
        last_split = 0.0
        self.publish(run, "step_started", {"step": step, "final": final})
        if notice:
            ports.progress(notice)
        try:
            while True:
                event = await queue.get()
                kind = event.get("type")
                if kind == "delta":
                    run.live_text += event["text"]
                    self.publish(run, "delta", {"step": step, "text": event["text"]})
                    now = time.monotonic()
                    if now - last_split >= SPLIT_THROTTLE_S:
                        last_split = now
                        self._preview_markup(run, run.live_text)
                elif kind == "reasoning":
                    run.live_reasoning = (run.live_reasoning + event["text"])[-2000:]
                    self.publish(run, "reasoning", {"step": step, "text": event["text"]})
                elif kind == "retry" and event.get("waking"):
                    waited = event.get("waitedSeconds") or 0
                    reason = str(event.get("reason") or "")
                    if reason.startswith("starting model"):
                        ports.progress(f"⏳ Starting model — {waited}s so far…")
                    else:
                        ports.progress(f"⏳ Waking the model's deployment (it was scaled to zero) — {waited}s so far…")
                elif kind == "retry":
                    ports.progress(f"⏳ The model call failed ({event.get('reason') or 'error'}); retry {event.get('attempt')}/{event.get('max')}…")
                elif kind == "tool_call":
                    index = event.get("index") or 0
                    acc = tool_acc.setdefault(index, {"argumentsText": ""})
                    if event.get("id"):
                        acc["id"] = event["id"]
                    if event.get("name"):
                        acc["name"] = event["name"]
                    acc["argumentsText"] = event["text"] if event.get("replay") else acc["argumentsText"] + (event.get("text") or "")
                    tool = CHAT_TOOLS.get(acc.get("name"))
                    # Problem: every argument delta of a native call re-read the whole accumulated argument
                    #   (a per-character scan, then the partial HTML as plain text), listed the book and
                    #   published a progress line: an 11 KB rewrite in 12-character deltas was 926 previews
                    #   and about a second of event-loop time, growing with the square of the length.
                    # Root cause: the markup path beside this one is throttled (SPLIT_THROTTLE_S); this one
                    #   was not.
                    # Fix: a call's preview runs for every event until one PAINTS (the first event whose
                    #   arguments open the html string), for the provider's final arguments (`replay`),
                    #   and otherwise at most every TOOL_PREVIEW_THROTTLE_S. The clock starts when a
                    #   preview painted, never on the name-only event that opens a call nor on a chunk
                    #   before the html key (`{"`, `{"chapter": …`): grok and Anthropic send the name, then
                    #   (grok) the whole call in one delta milliseconds later, and a short call that
                    #   arrives inside one interval would otherwise never be previewed. The call executes
                    #   from the job's final arguments, so what is written is the same.
                    if tool and tool.preview and acc["argumentsText"]:
                        last = tool_previewed.get(index)
                        if event.get("replay") or last is None or time.monotonic() - last >= TOOL_PREVIEW_THROTTLE_S:
                            painted = False
                            try:
                                painted = bool(tool.preview(acc["argumentsText"], agent.ctx))
                            except Exception as exc:  # noqa: BLE001 — a preview must never fail the step
                                logger.debug("Run %s preview failed: %s", run.id, exc)
                            if painted:
                                tool_previewed[index] = time.monotonic()
                elif kind in server_generation.TERMINAL_EVENT_TYPES:
                    break
        finally:
            job.subscribers.discard(queue)
            await task
            job.result_delivered = True
        run.reasoning_heads.append(job.reasoning_text[:400])
        run.reasoning_heads = run.reasoning_heads[-6:]
        return job

    def _preview_markup(self, run: Run, raw: str) -> None:
        agent = run.agent
        if agent is None:
            return
        try:
            split = split_streaming_response(raw)
            if split["isSelectionEdit"]:
                cleaned = strip_incomplete_end_tag(split["selectionReplaceText"])
                if cleaned:
                    preview_selection_with_count(agent.ctx, cleaned)
            elif js_trim(split["canvasText"]):
                ref = {"create": split["canvasNewChapter"]} if split.get("canvasNewChapter") else split.get("canvasChapter")
                preview_rewrite(agent.ctx, ref, trim_incomplete_html_tail(split["canvasText"]))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Run %s markup preview failed: %s", run.id, exc)

    def _reminders(self, run: Run, agent: AgentRun) -> List[str]:
        """What moved under the run since its last step: the user's edits to
        chapters the model has seen, the chapter list, and requests waiting
        behind this turn (wc_text.reminders)."""
        ports = run.ports
        if ports is None:
            return []
        out: List[str] = []
        chapters = ports.chapters()
        current = {c["id"]: c for c in chapters}
        edited = []
        for doc_id in [*agent.ctx.run.known, *[i for i in agent.ctx.run.read_ids if i not in agent.ctx.run.known]]:
            now = current.get(doc_id)
            seen = ports.watched.get(doc_id)
            if now is None:
                continue
            if seen is None:
                ports.watched[doc_id] = now["revision"]
                continue
            if now["revision"] > seen:
                ports.watched[doc_id] = now["revision"]
                # Accepting the run's diff saves the chapter too; it is not an
                # edit to read again (user_edited adopts it).
                if doc_id in agent.ctx.run.known and not user_edited(agent.ctx, doc_id):
                    continue
                edited.append({"number": chapters.index(now) + 1, "title": now["title"]})
        if edited:
            out.append(user_edited_reminder(edited))
        outline = chapter_outline(chapters)
        if ports.last_outline is not None and outline != ports.last_outline:
            out.append(structure_changed_reminder("\n".join(f'{i + 1}. "{c["title"]}"' for i, c in enumerate(chapters))))
        ports.last_outline = outline
        queued = len(self.queued(run.username, run.book_id))
        if queued != ports.last_queued and queued > 0:
            out.append(queued_request_reminder(queued))
        ports.last_queued = queued
        return out

    def _guard(self, run: Run, agent: AgentRun) -> Optional[Dict[str, Any]]:
        """Pause, never kill: the reasons a run is suspended between steps."""
        if run.stop_requested:
            return None
        # The calls, not their answers: a repeated list_chapters answers with
        # "identical to your previous result" from the second time on, and
        # the loop this guards against (13× list_chapters, 2026-10-06) is
        # the same call with the same arguments, whatever the tool says back.
        # The loop itself nudged the model at REPEAT_NUDGE_STEPS; this is
        # the pause after the nudge went unheeded.
        if agent.identical_run_length() >= REPEAT_STEPS:
            return self._pause_detail(run, agent, "repeating",
                                      f"The last {REPEAT_STEPS} steps made the same calls with the same arguments, and wrote nothing, after being told so.")
        if self.attended(run):
            run.unattended_steps = 0
        else:
            run.unattended_steps += 1
            if run.unattended_steps > UNATTENDED_STEP_CEILING:
                return self._pause_detail(run, agent, "unattended",
                                          f"No tab has been watching this book for {run.unattended_steps} steps.")
        budget = (run.request.get("config") or {}).get("runTokenBudget")
        if isinstance(budget, (int, float)) and budget > 0:
            spent = agent.usage["promptTokens"] + agent.usage["completionTokens"]
            if spent > budget:
                return self._pause_detail(run, agent, "token_budget", f"This run has used {spent:,} tokens, past its budget of {int(budget):,}.")
        return None

    def _pause_detail(self, run: Run, agent: AgentRun, reason: str, message: str) -> Dict[str, Any]:
        steps = []
        heads = run.reasoning_heads[-PAUSE_DETAIL_STEPS:]
        for i, s in enumerate(agent.step_log[-PAUSE_DETAIL_STEPS:]):
            steps.append({"calls": [c["name"] for c in s["calls"]], "results": [r[:200] for r in s["results"]],
                          "reasoning": heads[i] if i < len(heads) else ""})
        return {"reason": reason, "message": message, "steps": steps, "usage": dict(agent.usage)}

    # ── observers ─────────────────────────────────────────────────────────
    def on_corrective(self, run: Run, failure: str, attempt: int, mx: int) -> None:
        run.ports.settle_preview() if run.ports else None
        self.publish(run, "corrective", {"failure": failure, "attempt": attempt, "max": mx})

    @staticmethod
    def _progress_record(run: Run, progress: Dict[str, Any], status: str) -> Dict[str, Any]:
        """The run's record while it can still continue: where the agent stands, under `status`."""
        return {**run.record, "status": status, "steps": progress["steps"], "trace": progress["trace"], "touched": progress["touched"],
                "timeline": progress["timeline"], "seen": progress["seen"], "plan": progress.get("plan") or []}

    def on_step_executed(self, run: Run, progress: Dict[str, Any]) -> None:
        if run.ports:
            run.ports.progress(None)
            run.ports.settle_preview()
            # A restart rebuilds the registry from the saved numbers: a number given this step must be among them.
            run.ports.save_image_numbers()
        run.record = self._progress_record(run, progress, "running")
        run.snapshot = run.agent.snapshot() if run.agent else None
        content = run.request.get("attachmentsText") or ASSISTANT_PLACEHOLDER
        run.persist_progress(lambda conn: self._update_assistant_message(run, content=content, conn=conn))
        self.publish(run, "step", {"record": run.record, "usage": progress.get("usage")})

    def on_asked(self, run: Run, question: Dict[str, Any], progress: Dict[str, Any]) -> None:
        """The model asked the user (ask_user): the run waits as a pause with the question."""
        reason = {"reason": "question", "message": question["question"], "question": question["question"], "options": question.get("options") or []}
        if question.get("confirm"):
            reason["confirm"] = question["confirm"]
        self.on_paused(run, reason, progress)

    def answer(self, run: Run, answer: str, confirm: bool = False, review_edits: Optional[bool] = None) -> bool:
        """Continue a run paused on a question. `confirm` is the Delete button of a delete_chapter question."""
        # Problem: a run paused on a question when the API restarted came back from the database with no
        #   agent, and every answer was refused (409 "not waiting for an answer") — the question could never
        #   be answered (2026-10-18: a deploy restarted the API three seconds after the run asked).
        # Fix: the run is rebuilt from its snapshot (which keeps the question) when the answer arrives.
        if run.status != "paused" or not run.pause or run.pause.get("reason") != "question":
            return False
        if run.agent is None and not (run.snapshot and run.snapshot.get("stepsTaken")):
            return False
        if self.running(run.username, run.book_id) is not None:
            return False
        self._set_review_edits(run, review_edits)
        run.status = "running"
        run.pause = None
        run.unattended_steps = 0
        run.persist()
        run.task = asyncio.create_task(self._guarded(run, self._execute_answer(run, answer, confirm)))
        return True

    async def _execute_answer(self, run: Run, answer: str, confirm: bool = False) -> None:
        self.publish(run, "started", {"run": run.summary(), "resumed": True})
        if run.agent is None:
            # Paused across a restart: rebuild it and restore the step it asked at.
            await self._build(run)
            self._restore_agent(run)
        await run.agent.resume_with_answer(answer, confirmed=confirm)

    def on_paused(self, run: Run, reason: Dict[str, Any], progress: Dict[str, Any]) -> None:
        if run.ports:
            run.ports.settle_preview()
        run.status = "paused"
        run.pause = reason
        run.record = self._progress_record(run, progress, "paused")
        run.snapshot = run.agent.snapshot() if run.agent else None
        run.persist()
        self._update_assistant_message(run, content=_join(run.request.get("attachmentsText"), progress["chatText"]) or ASSISTANT_PLACEHOLDER)
        self.publish(run, "paused", {"record": run.record, "pause": reason})
        logger.info("Run %s paused: %s", run.id, reason.get("reason"))

    def on_finish(self, run: Run, summary: Dict[str, Any]) -> None:
        if run.ports:
            run.ports.progress(None)
            run.ports.settle_preview()
        end = summary["endReason"]
        status = "stopped" if end == "cancelled" else "done"
        record_status = "step_limit" if end == "step_limit" else "stopped" if end == "cancelled" else "done"
        warning = build_completion_warnings({
            "canvasIssue": summary["effects"]["canvasIssue"], "canvasIssueAfterWrites": summary["effects"].get("canvasIssueAfterWrites"),
            "editFailedCount": summary["effects"]["failedEdits"],
            "strayMarkup": summary["strayMarkup"], "selectionGone": summary["effects"]["selectionGone"],
            "toolCallProducedNothing": summary["effects"]["producedNothing"], "exhaustedNoActionRetries": summary["exhaustedCorrective"],
            "unretriableFailedUpdate": summary["unretriableFailedUpdate"], "reinsertedImages": summary["effects"]["reinsertedImages"],
        })
        limit_note = (f"\n\nℹ️ This turn stopped at its step limit ({summary['steps']} steps). Reply \"continue\" to let it go on, or raise the limit in Settings."
                      if end == "step_limit" else "")
        # Text kept for a chapter that does not exist and never placed (backend_authority.md §6.2) is discarded, and said so.
        held = run.agent.ctx.run.held_text if run.agent else None
        if held:
            limit_note += (f"\n\nℹ️ Text written for a chapter that does not exist (\"{held['ref']}\", "
                           f"{chapter_chars(held['html'])} characters) was never placed, so it was discarded.")
        chat_text = summary["chatText"] or "Document updated successfully."
        if end == "cancelled":
            chat_text = _join(summary["chatText"], "⏹️ Stopped.")
        content = _join(run.request.get("attachmentsText"), chat_text) + warning + limit_note
        reasoning_items = [i for i in run.last_response_items if isinstance(i, dict) and i.get("type") == "reasoning"]
        run.record = {"status": record_status, "steps": summary["steps"], "trace": summary["trace"], "touched": summary["touched"],
                      "timeline": summary["timeline"], "prefix": run.request.get("attachmentsText") or None,
                      "suffix": js_trim(warning + limit_note) or None, "plan": summary.get("plan") or []}
        run.result = {"content": content, "record": run.record, "reasoningItems": reasoning_items, "readIds": summary["readIds"],
                      "usage": summary.get("usage"), "snapshots": run.snapshots}
        run.snapshot = None
        self._remember_reads(run, summary)
        # The turn as sent, for the next one to replay verbatim (cache_continuity.md §3.1).
        if summary.get("transcript") and run.request.get("assistantMessageId"):
            server_context.save_transcript(run.username, run.book_id, run.request["assistantMessageId"], run.request.get("userMessageId"),
                                           summary["transcript"], _now_iso(), _scope(run.request))
        self._finalize(run, status)

    def _remember_reads(self, run: Run, summary: Dict[str, Any]) -> None:
        """What the model read and wrote this turn feeds the next turn's context (D4, D7, D8)."""
        from wc_text.context_ledger import hash_content
        from wc_text.diff import strip_diff_markup
        from wc_text.freshness import record_seen
        scope = _scope(run.request)
        state = server_context.load_state(run.username, run.book_id, scope)
        state["modelReadIds"] = list(summary["readIds"])
        # How far this provider|model counts from the estimate, for the next turn's history budget
        # (AgentRun.token_ratio; below 1 is taken as 1, above 3 as 3).
        if isinstance(summary.get("tokenRatio"), (int, float)) and summary["tokenRatio"] > 0:
            state["tokenRatio"] = min(3.0, max(1.0, float(summary["tokenRatio"])))
        if run.ports:
            chapters = {c["id"]: c for c in run.ports.chapters()}
            for doc_id in [*summary["readIds"], *[t["documentId"] for t in summary["touched"]]]:
                if doc_id in chapters:
                    record_seen(state.setdefault("seen", {}), doc_id, chapters[doc_id]["content"], int(state.get("turn") or 0))
            # Problem: after the model edited the active chapter, the next turn compared the
            #   post-edit hash against the pre-turn `state["sent"]["active"]` hash, saw a mismatch,
            #   and re-sent the entire chapter verbatim even though the model's edits are already
            #   replayed in its transcript.
            # Fix: when this turn's transcript is saved and the model itself edited the active
            #   chapter (excluding opaque external-text writes like `polish_chapter`, cross-chapter
            #   `copy_paragraphs`, or `web_save`), verify against `ctx.run.known[start_id]` and
            #   `html_shown` so a mid-run user edit (even after `_reminders()` updates `watched`)
            #   still forces a fresh send; otherwise advance `state["sent"]["active"]` while
            #   keeping `baseTurn` for incremental edits.
            turn_id = str(run.request.get("assistantMessageId") or "")
            start_id = run.ports.start_id
            touched_start = next((t for t in summary["touched"] if t.get("documentId") == start_id), None)
            prev_active = (state.get("sent") or {}).get("active")
            run_state = run.agent.ctx.run if run.agent is not None else None
            known_html = run_state.known.get(start_id) if run_state is not None else None
            if (summary.get("transcript") and turn_id and start_id in chapters
                    and touched_start is not None and touched_start.get("kind") != "polished"
                    and run_state is not None and start_id in run_state.html_shown
                    and start_id not in run_state.opaque_writes and isinstance(known_html, str)
                    and isinstance(prev_active, dict) and prev_active.get("id") == start_id):
                new_hash = hash_content(strip_diff_markup(chapters[start_id]["content"]))
                prev_raw_hash = str(prev_active.get("hash") or "").split("|", 1)[0]
                if new_hash != prev_raw_hash and hash_content(strip_diff_markup(known_html)) == new_hash:
                    older = False
                    if chapters[start_id].get("pinned"):
                        prev_pins = (state.get("sent") or {}).get("pinned") or {}
                        live_pin = prev_pins.get(start_id)
                        if live_pin and live_pin.get("hash") != "unpinned":
                            older = live_pin.get("hash") != new_hash
                        else:
                            ledger_entries = (state.get("ledger") or {}).get("entries") or []
                            latest = next((e.get("hash") for e in reversed(ledger_entries) if e.get("id") == start_id), None)
                            older = bool(latest and latest != new_hash)
                    base_turn = (turn_id if touched_start.get("kind") in ("rewrite", "created")
                                 else (prev_active.get("baseTurn") or prev_active.get("turn") or turn_id))
                    entry: Dict[str, Any] = {
                        "id": start_id,
                        "hash": f"{new_hash}{'|older' if older else ''}",
                        "turn": turn_id,
                        "edited": True,
                    }
                    if base_turn and base_turn != turn_id:
                        entry["baseTurn"] = base_turn
                    state.setdefault("sent", {})["active"] = entry
        server_context.save_state(run.username, run.book_id, scope, state, _now_iso())

    def _finalize(self, run: Run, status: str, content_note: Optional[str] = None, *,
                  silent: bool = False, advance: bool = True) -> None:
        if run.ports:
            run.ports.save_image_numbers()
        run.status = status
        run.finished_at = _now_iso()
        run.finished_monotonic = time.monotonic()
        if run.result is None:
            progress = run.agent.progress() if run.agent else {"chatText": "", "steps": run.record.get("steps", 0), "trace": run.record.get("trace", []),
                                                             "touched": run.record.get("touched", []), "timeline": run.record.get("timeline", []), "readIds": []}
            note = content_note or ("⏹️ Stopped." if status == "stopped" else f"⚠️ Error during stream: {run.error}")
            run.record = {**run.record, "status": "stopped", "steps": progress["steps"], "trace": progress["trace"], "touched": progress["touched"],
                          "timeline": progress["timeline"], "suffix": note}
            run.record.pop("seen", None)
            run.result = {"content": _join(run.request.get("attachmentsText"), progress["chatText"], note), "record": run.record,
                          "reasoningItems": [], "readIds": progress.get("readIds", []), "snapshots": run.snapshots}
        run.snapshot = None
        run.pause = None
        if run.ports:
            run.ports.previewing = None
            run.ports.writing = None
            if not silent:
                self.publish(run, "lock", {"documentIds": []})
        run.persist()
        if silent:
            self.runs.pop(run.id, None)
        else:
            self._update_assistant_message(run, content=run.result["content"], final=True)
            self.publish(run, "finished", {"status": status, "run": run.summary(), "result": run.result})
        logger.info("Run %s %s after %s steps", run.id, status, run.record.get("steps", 0))
        # Problem: a finished run stays listed for FINISHED_RUN_TTL_SECONDS, and it kept its ports and
        #   its agent all that time: a copy of every chapter's text, the book's image tags and the
        #   run's whole message list. A few quick turns on a book with inline images held hundreds
        #   of megabytes.
        # Root cause: nothing reads either once the run is final (every reader checks for None or for
        #   a status that can still continue), but nothing let them go.
        # Fix: released here, after the last use above. What a listing, a reload or the next turn
        #   needs is on the run itself: its request, record and result.
        run.ports = None
        run.agent = None
        if run.discarded:   # its book is being deleted (delete_book): nothing moves on for it
            return
        self._release_hold_if_drained(run.username, run.book_id)
        if advance:
            self._advance(run.username, run.book_id)

    # ── messages ──────────────────────────────────────────────────────────
    def _write_messages_at_start(self, run: Run) -> None:
        """The turn's two messages, as the client holds them, so another device loads them."""
        req = run.request
        now = _now_iso()
        conn = get_db()
        try:
            base = conn.execute("SELECT COALESCE(MAX(sort_order), -1) AS m FROM messages WHERE username = ? AND book_id = ?",
                                (run.username, run.book_id)).fetchone()["m"]
            for offset, (msg_id, role, content, images) in enumerate([
                (req.get("userMessageId"), "user", req["prompt"], req.get("images")),
                (req.get("assistantMessageId"), "assistant", ASSISTANT_PLACEHOLDER, None),
            ]):
                if not msg_id:
                    continue
                exists = conn.execute("SELECT 1 FROM messages WHERE username = ? AND book_id = ? AND id = ?", (run.username, run.book_id, msg_id)).fetchone()
                if exists:
                    continue
                conn.execute("""INSERT INTO messages (id, username, book_id, role, content, timestamp, model, sort_order, agent)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                             (msg_id, run.username, run.book_id, role, content, now, (req.get("config") or {}).get("model"), base + 1 + offset,
                              json.dumps(self._linked_record(run), ensure_ascii=False) if role == "assistant" else None))
            conn.commit()
        finally:
            conn.close()

    def _linked_record(self, run: Run) -> Dict[str, Any]:
        return {**run.record, "run": {"id": run.id, "status": run.status}}

    def _update_assistant_message(self, run: Run, content: str, final: bool = False, conn: Optional[sqlite3.Connection] = None) -> None:
        """The turn's bubble as the run stands. With `conn`, the update joins the caller's transaction."""
        msg_id = run.request.get("assistantMessageId")
        if not msg_id:
            return
        # Always a record, with the run behind it: a reloading tab tells a
        # bubble that waits on a run from one that waits on nothing by it.
        record = self._linked_record(run)
        own = conn is None
        if own:
            conn = get_db()
        try:
            if final and run.result:
                usage = run.result.get("usage") or {}
                conn.execute("""UPDATE messages SET content = ?, agent = ?, reasoning_items = ?, input_tokens = ?, output_tokens = ?, cache_hit_tokens = ?
                                WHERE username = ? AND book_id = ? AND id = ?""",
                             (content, json.dumps(record, ensure_ascii=False) if record else None,
                              json.dumps(run.result["reasoningItems"], ensure_ascii=False) if run.result.get("reasoningItems") else None,
                              usage.get("promptTokens"), usage.get("completionTokens"), usage.get("cachedPromptTokens"),
                              run.username, run.book_id, msg_id))
            else:
                conn.execute("UPDATE messages SET content = ?, agent = ? WHERE username = ? AND book_id = ? AND id = ?",
                             (content, json.dumps(record, ensure_ascii=False) if record else None, run.username, run.book_id, msg_id))
            if own:
                conn.commit()
        finally:
            if own:
                conn.close()


def _scope(request: Dict[str, Any]) -> str:
    """What a book's context state and transcripts are kept under: the request's provider and model."""
    return f"{request['provider']}|{(request.get('config') or {}).get('model') or ''}"


def _join(*parts: Optional[str]) -> str:
    return "\n\n".join(js_trim(p) for p in parts if p and js_trim(p))


class _Observer:
    def __init__(self, engine: RunEngine, run: Run) -> None:
        self.engine, self.run = engine, run

    def on_corrective(self, failure, attempt, mx):
        self.engine.on_corrective(self.run, failure, attempt, mx)

    def on_step_executed(self, progress):
        self.engine.on_step_executed(self.run, progress)

    def on_paused(self, reason, progress):
        self.engine.on_paused(self.run, reason, progress)

    def on_asked(self, question, progress):
        self.engine.on_asked(self.run, question, progress)

    def on_finish(self, summary):
        self.engine.on_finish(self.run, summary)


engine = RunEngine()


# ── Endpoints ────────────────────────────────────────────────────────────────

def _validate_request(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not js_trim(prompt):
        raise HTTPException(status_code=400, detail="prompt must be a non-empty string.")
    provider = body.get("provider")
    if provider not in server_generation.SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported LLM provider: {provider}")
    config = body.get("config") or {}
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="config must be an object.")
    if not config.get("apiKey") and provider not in ("ollama", "runpod"):
        raise HTTPException(status_code=400, detail=f"API key is missing for {provider}. Please configure it in Settings.")
    active = body.get("activeDocumentId")
    if not isinstance(active, str) or not active:
        raise HTTPException(status_code=400, detail="activeDocumentId is required.")
    history = body.get("history") or []
    if not isinstance(history, list):
        raise HTTPException(status_code=400, detail="history must be an array.")
    return {
        "prompt": prompt, "provider": provider, "config": config, "activeDocumentId": sanitize_id(active, "docId"),
        "images": body.get("images") if isinstance(body.get("images"), list) else None,
        "selectedText": body.get("selectedText") if isinstance(body.get("selectedText"), str) else "",
        "history": [m for m in history if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)],
        "userMessageId": body.get("userMessageId") if isinstance(body.get("userMessageId"), str) else None,
        "assistantMessageId": body.get("assistantMessageId") if isinstance(body.get("assistantMessageId"), str) else None,
        "customInstructions": body.get("customInstructions") if isinstance(body.get("customInstructions"), str) else None,
        "polishPrompt": body.get("polishPrompt") if isinstance(body.get("polishPrompt"), dict) else None,
        "contextWindowTokens": body.get("contextWindowTokens") if isinstance(body.get("contextWindowTokens"), int) else None,
        "clientId": body.get("clientId") if isinstance(body.get("clientId"), str) else None,
        "polish": _polish_request(body.get("polish")),
        # The chat input's switch: false applies the run's writes without review (no diff to accept).
        "reviewEdits": body.get("reviewEdits") is not False,
        # The prompt is a clicked ask_user choice (sent as a turn when no run waits for it).
        "promptFromChoice": body.get("promptFromChoice") is True,
    }


def _polish_request(value: Any) -> Optional[Dict[str, Any]]:
    """The Polish button's chapter (and the bubble's language), or None for a chat turn."""
    if not isinstance(value, dict) or not isinstance(value.get("documentId"), str) or not value["documentId"]:
        return None
    return {"documentId": sanitize_id(value["documentId"], "docId"), "language": "zh" if value.get("language") == "zh" else "en"}


@router.post("/api/books/{book_id}/runs")
async def start_run(request: Request, book_id: str):
    username = get_authenticated_username(request)
    safe_book_id = sanitize_id(book_id, "bookId")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    req = _validate_request(body)
    req["clientId"] = server_events.client_id_of(request) or req.get("clientId")
    await engine.recover()
    run = engine.submit(username, safe_book_id, req)
    position = len([r for r in engine.queued(username, safe_book_id) if r.created_at < run.created_at])
    return {"run": run.summary(), "position": position if run.status == "queued" else 0, "queueHeld": engine.queue_is_held(username, safe_book_id)}


@router.get("/api/books/{book_id}/runs")
async def list_runs(request: Request, book_id: str):
    username = get_authenticated_username(request)
    safe_book_id = sanitize_id(book_id, "bookId")
    await engine.recover()
    runs = engine.listed(username, safe_book_id)
    return {"runs": [r.detail() if r.status in ACTIVE_STATUSES else r.summary() | {"result": r.result} for r in runs],
            "queueHeld": engine.queue_is_held(username, safe_book_id)}


def _run_or_404(username: str, run_id: str) -> Run:
    run = engine.get(username, sanitize_id(run_id, "runId"))
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    return run


def _stored_run(username: str, run_id: str) -> Optional[Run]:
    """A run no longer in memory (pruned after FINISHED_RUN_TTL_SECONDS, or finished before a restart), from its row."""
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM runs WHERE id = ? AND username = ?", (sanitize_id(run_id, "runId"), username)).fetchone()
    finally:
        conn.close()
    return Run.from_row(row) if row else None


@router.get("/api/books/{book_id}/runs/{run_id}")
async def get_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    await engine.recover()
    # Problem: a tab that missed a run's `finished` (its stream dropped, the API restarted) asks for the run
    #   it follows; once the run had left memory it got 404, settled nothing, and kept the chapter locked
    #   and the chat "working" (2026-10-18: Accept all disabled on a chapter the finished run had written).
    # Fix: a finished run is read from its row; its result settles the tab as the live event would have.
    run = engine.get(username, sanitize_id(run_id, "runId")) or _stored_run(username, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    return {"run": run.detail() if run.status in ACTIVE_STATUSES else run.summary() | {"result": run.result}}


@router.post("/api/books/{book_id}/runs/{run_id}/stop")
async def stop_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    engine.stop(run)
    return {"success": True, "run": run.summary(), "queueHeld": engine.queue_is_held(username, run.book_id)}


def _review_edits_of(body: Any) -> Optional[bool]:
    """The review switch a resume or an answer carries (its current value in the tab), or None."""
    value = body.get("reviewEdits") if isinstance(body, dict) else None
    return value if isinstance(value, bool) else None


@router.post("/api/books/{book_id}/runs/{run_id}/resume")
async def resume_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    try:
        body = await request.json()
    except Exception:
        body = None
    if not engine.resume(run, review_edits=_review_edits_of(body)):
        raise HTTPException(status_code=409, detail="This run is not paused, or another run is active.")
    return {"success": True, "run": run.summary()}


@router.post("/api/books/{book_id}/runs/{run_id}/answer")
async def answer_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    answer = body.get("answer") if isinstance(body, dict) else None
    if not isinstance(answer, str) or not js_trim(answer):
        raise HTTPException(status_code=400, detail="answer must be a non-empty string.")
    if not engine.answer(run, js_trim(answer), confirm=body.get("confirm") is True, review_edits=_review_edits_of(body)):
        raise HTTPException(status_code=409, detail="This run is not waiting for an answer, or another run is active.")
    return {"success": True, "run": run.summary()}


@router.post("/api/books/{book_id}/runs/{run_id}/steer")
async def steer_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not js_trim(text):
        raise HTTPException(status_code=400, detail="text must be a non-empty string.")
    message_id = body.get("messageId") if isinstance(body.get("messageId"), str) else None
    if not engine.steer(run, js_trim(text), message_id, from_choice=body.get("fromChoice") is True):
        raise HTTPException(status_code=409, detail="This run is not running; send the request as a new turn.")
    return {"success": True, "run": run.summary()}


@router.post("/api/books/{book_id}/runs/{run_id}/start")
async def start_queued_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    if not engine.start_now(run):
        raise HTTPException(status_code=409, detail="This run is not queued, or another run is active.")
    return {"success": True, "run": run.summary()}


@router.post("/api/books/{book_id}/runs/{run_id}/view")
async def report_view(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    doc_id = body.get("documentId") if isinstance(body, dict) else None
    if isinstance(doc_id, str) and doc_id:
        engine.set_view(run, sanitize_id(doc_id, "docId"))
    return {"success": True}


@router.delete("/api/books/{book_id}/runs/{run_id}")
async def remove_run(request: Request, book_id: str, run_id: str):
    username = get_authenticated_username(request)
    run = _run_or_404(username, run_id)
    if not engine.remove(run):
        raise HTTPException(status_code=409, detail="Only a queued or paused run can be removed.")
    return {"success": True, "run": run.summary()}


@router.post("/api/books/{book_id}/runs/queue")
async def set_queue(request: Request, book_id: str):
    username = get_authenticated_username(request)
    safe_book_id = sanitize_id(book_id, "bookId")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    held = bool((body or {}).get("held"))
    engine.set_queue_held(username, safe_book_id, held)
    if not held:
        engine._advance(username, safe_book_id)
    return {"success": True, "queueHeld": held}
