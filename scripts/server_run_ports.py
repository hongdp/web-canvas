"""A run's ports on the server (wc_agent.types.ToolContext): the book over the document store
and the event hub, and the side ports its tools reach the model, the book's reference files and
the web through. The engine (server_runs) builds them for each run.
"""
import asyncio
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import server_attachments
import server_context
import server_documents
import server_events
import server_generation
import server_web
from server_content import load_document_content
from server_run_store import Run, RunFailed, _now_iso
from wc_agent.polish import analyze_in_batches, look_in_batches, plan_analysis, polish_html, polish_model_for
from wc_agent.types import chapter_outline
from wc_text.document_tools import to_openai_tools
from wc_text.image_preservation import register_image, replace_images_with_placeholders, restore_image_placeholders

if TYPE_CHECKING:
    from server_runs import RunEngine


PREVIEW_THROTTLE_S = 0.25
SELECTION_PREVIEW_THROTTLE_S = 0.06


# ── Ports over the document store ────────────────────────────────────────────

class ServerPorts:
    """The run's ports (wc_agent.types.ToolContext) over SQLite + content files + the event hub."""

    def __init__(self, engine: "RunEngine", run: Run) -> None:
        self.engine = engine
        self.run = run
        self.username = run.username
        self.book_id = run.book_id
        self.start_id: str = run.request["activeDocumentId"]
        self.original: str = ""
        self.view: str = self.start_id        # what the sending tab shows
        self.expected: str = self.start_id    # what the run expects it to show
        self.moved = False
        self._contents: Dict[str, Dict[str, Any]] = {}   # id → {revision, content}
        self._last_preview = 0.0
        self._last_selection_preview = 0.0
        self.previewing: Optional[str] = None
        #: A selection preview was painted and has not been settled, discarded (discard_preview) or
        #: replaced by a write to its chapter (commit).
        self.selection_previewing = False
        self.writing: Optional[str] = None
        self.image_registry: List[Dict[str, str]] = []
        #: The book's image numbers as loaded (server_context.stable_image_registry), to save back.
        self.image_keys: List[str] = []
        self.selected_text: str = run.request.get("selectedText") or ""
        # For the reminders the model gets when the book moves under it: the
        # revision of each chapter as the model last saw or wrote it, the
        # chapter list it was given, and how many requests waited last time.
        self.watched: Dict[str, int] = {}
        self.last_outline: Optional[str] = None
        self.last_queued = 0

    # DocumentPort
    def chapters(self) -> List[Dict[str, Any]]:
        out = []
        for meta in server_documents.list_documents(self.username, self.book_id):
            cached = self._contents.get(meta["id"])
            if cached is None or cached["revision"] != meta["revision"]:
                cached = {"revision": meta["revision"], "content": load_document_content(self.username, self.book_id, meta["id"])}
                self._contents[meta["id"]] = cached
            out.append({"id": meta["id"], "title": meta["title"], "content": cached["content"],
                        "updatedAt": meta.get("updated_at"), "revision": meta["revision"], "loaded": True,
                        "pinned": bool(meta.get("pinned"))})
        return out

    def open_id(self) -> str:
        return self.view

    def user_moved(self) -> bool:
        if not self.moved and self.view != self.expected:
            self.moved = True
        return self.moved

    def commit(self, doc_id: str, html: str) -> None:
        cached = self._contents.get(doc_id)
        out = server_documents.write_document(self.username, self.book_id, doc_id, content=html,
                                              base_revision=cached["revision"] if cached else None, client_id=self._client_id())
        if not out.get("ok"):
            raise RuntimeError("the chapter changed while the write was being made")
        self._contents[doc_id] = {"revision": out["revision"], "content": html}
        self.watched[doc_id] = out["revision"]
        # Problem: a selection rewrite that landed was still recorded as a live selection preview, so
        #   a later discard_preview in the same step (a whole rewrite of another chapter) told the tab
        #   to put the stored text back — before the tab had fetched the write, i.e. the text from
        #   before the rewrite: the landed rewrite and its diff left the editor until the refetch.
        # Root Cause: only settle_preview and discard_preview ended `selection_previewing`.
        # Fix: a write to the selection's chapter ends it: what is there now is stored, not a preview,
        #   and the step's settle (which waits for the refetch) brings the tab onto it. A cut-off
        #   rewrite discards its preview before anything is written to that chapter in its reply
        #   (writes beside it are held back), so a half rewrite is still taken off the tab.
        if doc_id == self.start_id:
            self.selection_previewing = False

    def open(self, doc_id: str) -> None:
        self.expected = doc_id
        self.view = doc_id
        self.engine.publish(self.run, "open", {"documentId": doc_id})

    def create(self, title: str) -> str:
        created = server_documents.create_document(self.username, self.book_id, title, "<p></p>", client_id=self._client_id())
        self._contents[created["id"]] = {"revision": 1, "content": "<p></p>"}
        self.watched[created["id"]] = 1
        self.last_outline = chapter_outline(self.chapters())
        return created["id"]

    def move(self, doc_id: str, index: int) -> None:
        """Put a chapter at `index` (0-based) in the book's order; the others keep theirs around it."""
        ids = [c["id"] for c in server_documents.list_documents(self.username, self.book_id)]
        if doc_id not in ids:
            return
        ids.remove(doc_id)
        ids.insert(max(0, min(index, len(ids))), doc_id)
        server_documents.reorder_documents(self.username, self.book_id, ids, client_id=self._client_id())
        self.last_outline = chapter_outline(self.chapters())

    def rename(self, doc_id: str, title: str) -> None:
        out = server_documents.write_document(self.username, self.book_id, doc_id, title=title, client_id=self._client_id())
        if out.get("ok") and doc_id in self._contents:
            self._contents[doc_id]["revision"] = out["revision"]
        if out.get("ok"):
            self.watched[doc_id] = out["revision"]
        self.last_outline = chapter_outline(self.chapters())

    def remove(self, doc_id: str) -> None:
        server_documents.delete_document(self.username, self.book_id, doc_id, client_id=self._client_id())
        self._contents.pop(doc_id, None)
        self.watched.pop(doc_id, None)
        self.last_outline = chapter_outline(self.chapters())
        if self.view == doc_id:
            remaining = server_documents.list_documents(self.username, self.book_id)
            self.view = remaining[0]["id"] if remaining else ""
            if not self.moved:
                self.expected = self.view

    def snapshot(self, doc_id: str, label: str) -> None:
        content = next((c["content"] for c in self.chapters() if c["id"] == doc_id), "")
        self.run.snapshots.append(server_documents.snapshot_document(self.username, self.book_id, doc_id, label, content))

    # EditorPort
    def preview_document(self, html: str) -> None:
        now = time.monotonic()
        target = self.view
        if self.previewing != target:
            self.previewing = target
            self._last_preview = 0.0
            self.publish_lock()
        if now - self._last_preview < PREVIEW_THROTTLE_S:
            return
        self._last_preview = now
        self.engine.publish(self.run, "preview", {"documentId": target, "html": restore_image_placeholders(html, self.image_registry)})

    def preview_selection(self, html: str) -> None:
        now = time.monotonic()
        if now - self._last_selection_preview < SELECTION_PREVIEW_THROTTLE_S:
            return
        self._last_selection_preview = now
        self.selection_previewing = True
        self.engine.publish(self.run, "preview_selection", {"documentId": self.start_id, "html": restore_image_placeholders(html, self.image_registry)})

    def discard_preview(self) -> None:
        """What the live preview painted is not going to be written: the tab puts the stored text back.

        Problem: a selection rewrite whose write was refused (a reply cut off mid-rewrite, a step
          the provider declined partway, a step redone) kept its half-streamed text in the editor:
          only a whole-chapter preview was discarded.
        Root Cause: preview_selection never recorded that it had painted anything, so this
          returned early unless a document preview was on.
        Fix: a selection preview is recorded (`selection_previewing`) and discarded like a document
          preview — a `preview` event with no html for the selection's chapter.
        """
        targets = [self.previewing] if self.previewing is not None else []
        if self.selection_previewing and self.start_id not in targets:
            targets.append(self.start_id)
        self.selection_previewing = False
        if not targets:
            return
        for doc_id in targets:
            self.engine.publish(self.run, "preview", {"documentId": doc_id, "html": None})
        self.previewing = None
        self.publish_lock()

    def settle_preview(self) -> None:
        """A step's writes landed: the preview is over, the client converges on the store."""
        # A selection preview settles with the step on the tab; it is no longer one to discard.
        self.selection_previewing = False
        if self.previewing is None:
            return
        self.engine.publish(self.run, "preview", {"documentId": self.previewing, "html": None, "settled": True})
        self.previewing = None
        self._last_preview = 0.0
        self.publish_lock()

    # SelectionPort
    def range(self):
        return True if self.selected_text else None

    def original_text(self) -> str:
        return self.selected_text

    # ImagePort
    def preserve(self, html: str) -> str:
        # By the image, not its spelling: a tag re-spelled on the way (view_images reads it out of a split
        # paragraph, quotes normalized) is the picture the book already numbered, not a new one.
        def same_image(m) -> str:
            tag = m.group(0)
            if any(e["tag"] == tag for e in self.image_registry):
                return tag
            key = server_context.image_key(tag)
            known = next((e for e in self.image_registry if e["tag"] and server_context.image_key(e["tag"]) == key), None)
            return known["placeholder"] if known else tag
        return replace_images_with_placeholders(re.sub(r"<img[^>]+>", same_image, html), self.image_registry)

    def restore(self, html: str) -> str:
        return restore_image_placeholders(html, self.image_registry)

    def register(self, data_url: str, alt: str = "") -> str:
        return register_image(self.image_registry, data_url, alt)

    def load_image_numbers(self, chapters: List[Dict[str, Any]]) -> None:
        """Start the registry from the book's own image numbers, so a token means the same picture in every turn."""
        self.image_keys = server_context.load_image_numbers(self.username, self.book_id)
        self.image_registry[:] = server_context.stable_image_registry(self.image_keys, chapters)

    def save_image_numbers(self) -> None:
        keys = server_context.registry_keys(self.image_registry, self.image_keys)
        if keys != self.image_keys:
            server_context.save_image_numbers(self.username, self.book_id, keys, _now_iso())
            self.image_keys = keys

    # UiPort
    def progress(self, line: Optional[str]) -> None:
        self.engine.publish(self.run, "progress", {"line": line})

    def set_writing(self, doc_id: Optional[str]) -> None:
        self.writing = doc_id
        self.publish_lock()

    def publish_lock(self) -> None:
        ids = [i for i in (self.start_id if self.selected_text else None, self.previewing, self.writing) if i]
        self.engine.publish(self.run, "lock", {"documentIds": sorted(set(ids), key=ids.index)})

    def _client_id(self) -> Optional[str]:
        # The run's writes are not the sending tab's own: every tab, that one
        # included, must apply them.
        return None


class _Ui:
    def __init__(self, ports: ServerPorts) -> None:
        self.ports = ports

    def progress(self, line: Optional[str]) -> None:
        self.ports.progress(line)

    def writing(self, doc_id: Optional[str]) -> None:
        self.ports.set_writing(doc_id)


# ── Side ports: the model, the book's reference files, the web ───────────────

class _ModelCall:
    """One side call (a polish chunk, an analysis batch) as its own generation job."""

    def __init__(self, run: Run, model: Optional[str], reasoning_effort: Optional[str], conversation: str) -> None:
        self.run, self.model, self.effort, self.conversation = run, model, reasoning_effort, conversation

    async def __call__(self, system: str, user: str, images: Optional[List[str]] = None) -> str:
        req = self.run.request
        config = {k: v for k, v in (req.get("config") or {}).items() if k not in ("tools", "toolChoice")}
        if self.model:
            config["model"] = self.model
        config["reasoningEffort"] = self.effort
        config["conversationId"] = self.conversation
        config = {k: v for k, v in config.items() if v is not None}
        job = server_generation.registry.create(self.run.username, {"kind": "batch", "runId": self.run.id, "bookId": self.run.book_id})
        job.conversation = self.conversation
        job.model = config.get("model")
        if self.run.stop_event.is_set():
            raise RunFailed("stopped")
        self.run.side_jobs.add(job)
        try:
            user_message: Dict[str, Any] = {"role": "user", "content": user}
            if images:
                user_message["images"] = images
            call_messages = [{"role": "system", "content": system}, user_message]
            job.input_chars = sum(len(str(m.get("content") or "")) for m in call_messages)
            await server_generation.run_job(job, req["provider"], config, call_messages)
        finally:
            self.run.side_jobs.discard(job)
        job.result_delivered = True
        if job.status != "done":
            raise RunFailed(job.error or "stopped")
        return job.buffer


class _ConversationCall:
    """The summary asked for at the end of the conversation as the turn would send it (cache_continuity.md §3.4):
    the turn's model, reasoning effort, tools (none to be called) and conversation id, so it reads from the cache."""

    def __init__(self, run: Run, tool_specs: List[Dict[str, Any]]) -> None:
        self.run, self.tool_specs = run, tool_specs

    async def __call__(self, messages: List[Dict[str, Any]]) -> str:
        req = self.run.request
        config = {**(req.get("config") or {}), "conversationId": self.run.book_id,
                  "tools": to_openai_tools(self.tool_specs) if self.tool_specs else None,
                  "toolChoice": "none" if self.tool_specs else None}
        config["maxOutputTokens"] = min(int(config.get("maxOutputTokens") or 16_384), server_context.SUMMARY_MAX_OUTPUT_TOKENS)
        config = {k: v for k, v in config.items() if v is not None}
        job = server_generation.registry.create(self.run.username, {"kind": "batch", "runId": self.run.id, "bookId": self.run.book_id})
        job.conversation = self.run.book_id
        job.model = str(config.get("model") or "") or None
        job.input_chars = sum(len(str(m.get("content") or "")) for m in messages)
        if self.run.stop_event.is_set():
            raise RunFailed("stopped")
        # Stop reaches it as it reaches a side call: a summary may wait minutes for a deployment
        # waking from zero (server_generation.SCALE_UP_WAIT_SECONDS).
        self.run.side_jobs.add(job)
        try:
            await server_generation.run_job(job, req["provider"], config, messages)
        finally:
            self.run.side_jobs.discard(job)
        job.result_delivered = True
        if job.status != "done":
            raise RunFailed(job.error or "stopped")
        return job.buffer


class _PolishPort:
    # Problem: the run was kept as `self.run`, which hid this class's own
    #   `run()` method — every server-side polish_chapter raised "'Run' object
    #   is not callable" (found in the logs, 2026-10-09).
    # Fix: the run is `self.owner`; `run` is the port's method, as the tool calls it.
    def __init__(self, run: Run) -> None:
        self.owner = run

    async def run(self, html: str, on_progress):
        req = self.owner.request
        cfg = req.get("config") or {}
        model = polish_model_for(req["provider"], cfg)
        transport = _ModelCall(self.owner, model, "default", f"{self.owner.book_id}:polish")
        prompt = req.get("polishPrompt") or {"system": "", "template": "{part}"}
        return await polish_html(html, transport, prompt, req.get("customInstructions"), self.owner.stop_event, on_progress)


#: The effort of a read-for-task or look-for-task batch (read_and_list.md §2): notes, not the turn's reasoning.
ANALYZE_EFFORT = "low"


class _AnalyzePort:
    # The run is `self.owner` for the reason given on _PolishPort.
    def __init__(self, run: Run, prompt_target: Optional[int] = None) -> None:
        self.owner = run
        self.prompt_target = prompt_target

    def plan(self, task: str, chapters):
        return plan_analysis(task, chapters, self.owner.request["provider"], self.prompt_target)

    async def run(self, task: str, chapters, on_progress):
        # Problem: a batch ran at the turn's effort (high), and a reading of six chapters thought 4.4 minutes
        # before its first note. Root cause: a batch only reads and takes notes; the turn's own step does the
        # reasoning on them. Fix: batches always run at low effort.
        transport = _ModelCall(self.owner, None, ANALYZE_EFFORT, f"{self.owner.book_id}:analyze")
        # Batches sized under the provider's window and long-context price line (ANALYZE_BATCH_TOKENS).
        # The run's stop event, so a Stop mid-batch reads as "stopped", not as a failed batch (a live Stop showed "(failed)").
        return await analyze_in_batches(task, chapters, self.plan(task, chapters)["batchChars"], transport, self.owner.stop_event, on_progress)

    async def look(self, task: str, items, on_progress):
        """view_images with a task: the pictures in batches, outside the conversation (polish.look_in_batches)."""
        # Problem: look batches ran at the turn's reasoning effort (e.g. high/xhigh), spending tens of
        #   seconds on private reasoning just to write one-line picture descriptions.
        # Root Cause: look forwarded the turn's raw reasoningEffort instead of ANALYZE_EFFORT.
        # Fix: run look batches at ANALYZE_EFFORT ("low"), matching read-for-task batches above.
        transport = _ModelCall(self.owner, None, ANALYZE_EFFORT, f"{self.owner.book_id}:look")
        return await look_in_batches(task, items, transport, self.owner.stop_event, on_progress)


class _AttachmentsPort:
    """The book's reference files (attachments_and_web.md §1)."""

    def __init__(self, username: str, book_id: str) -> None:
        self.username, self.book_id = username, book_id

    def list(self):
        return server_attachments.list_attachments(self.username, self.book_id)

    async def paragraphs(self, attachment_id: str):
        return await asyncio.to_thread(server_attachments.attachment_paragraphs, self.username, self.book_id, attachment_id)

    async def images(self, attachment_id: str):
        return await asyncio.to_thread(server_attachments.attachment_images, self.username, self.book_id, attachment_id)

    async def save(self, name: str, text: str, images=None):
        """A new attachment from text the run fetched (web_save), with its pictures; the book's tabs reload their list."""
        saved = await asyncio.to_thread(server_attachments.store_attachment, self.username, self.book_id, name, text.encode("utf-8"), images)
        server_events.hub.publish(self.username, self.book_id, {"type": "attachments", "kind": "created", "clientId": None})
        return saved


class _VisionPort:
    """A chapter's images for view_images: inline ones shrunk, linked ones fetched like a page's (server_web.view_images)."""

    def __init__(self, username: str) -> None:
        self.username = username

    async def view(self, srcs):
        return await server_web.view_images(self.username, srcs)


class _WebPort:
    """The anonymous browser (attachments_and_web.md §2)."""

    def __init__(self, username: str, user_urls: Callable[[], List[str]] = lambda: []) -> None:
        self.username = username
        # The links the user wrote this turn (steered messages included) and in the book's earlier turns
        # (user_links): only their hosts may be LAN ones.
        self.user_urls = user_urls

    async def search(self, query: str, max_results: int):
        return await server_web.web_search(self.username, query, max_results)

    async def read(self, url: str):
        return await server_web.web_read(self.username, url, server_web.user_lan_hosts(self.username, self.user_urls()))

    async def images(self, url: str, numbers):
        return await server_web.web_images(self.username, url, numbers, server_web.user_lan_hosts(self.username, self.user_urls()))
