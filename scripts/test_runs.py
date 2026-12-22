"""The server-side run engine (server_runs) against a scripted provider:
runs that write the book, queue, stop, pause and survive a restart."""
import asyncio
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

import api_server  # noqa: F401 — registers the router
import server_auth
import server_content
import server_context
import server_db
import server_documents
import server_events
import server_generation
import server_run_ports
import server_run_store
import server_runs
import server_web
from wc_text.diff import strip_diff_markup


# ── a book, a session, a scripted provider ────────────────────────────────────

@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(server_db, "DB_PATH", str(tmp_path / "metadata.db"))
    monkeypatch.setattr(server_auth, "SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(server_content, "CONTENT_DIR", str(tmp_path / "content"))
    server_db.init_db()
    server_run_store.ensure_tables()
    now = datetime.now(timezone.utc).isoformat()
    conn = server_db.get_db()
    try:
        conn.execute("INSERT INTO books (id, username, title, active_document_id, created_at, updated_at) VALUES ('book-1', 'alice', 'My Book', 'doc-1', ?, ?)", (now, now))
        for i, (doc_id, title) in enumerate([("doc-1", "Chapter 1"), ("doc-2", "Chapter 2")]):
            conn.execute("INSERT INTO documents (id, username, book_id, title, sort_order, created_at, updated_at) VALUES (?, 'alice', 'book-1', ?, ?, ?, ?)",
                         (doc_id, title, i, now, now))
        conn.commit()
    finally:
        conn.close()
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>alpha</p>")
    server_content.save_document_content("alice", "book-1", "doc-2", "<p>two</p>")
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with open(server_auth.SESSIONS_FILE, "w", encoding="utf-8") as f:
        json.dump({"sess-1": {"username": "alice", "expiresAt": expires, "csrfToken": "tok-1"}}, f)
    engine = server_runs.RunEngine()
    engine._loaded = True
    monkeypatch.setattr(server_runs, "engine", engine)
    server_generation.registry.clear()
    yield engine
    server_generation.registry.clear()


class Scripted:
    """Replies in order; each is text, or a dict {text, calls:[(id,name,args_json)]}."""

    def __init__(self, replies: List[Any], by_step: bool = False) -> None:
        self.replies = list(replies)
        self.by_step = by_step
        self.requests: List[Dict[str, Any]] = []
        self.gate: "asyncio.Event | None" = None

    async def __call__(self, job, provider, config, messages):
        self.requests.append({"config": config, "messages": messages})
        if self.gate is not None:
            await self.gate.wait()
        if self.by_step:
            step = (job.meta or {}).get("step") or 0
            reply = self.replies[step] if step < len(self.replies) else "<doc_status>unchanged</doc_status>"
        else:
            reply = self.replies.pop(0) if self.replies else "<doc_status>unchanged</doc_status>"
        if isinstance(reply, str):
            reply = {"text": reply}
        for i, (call_id, name, args) in enumerate(reply.get("calls", [])):
            job.note_tool_call(i, call_id, name, args)
        for piece in reply.get("chunks") or ([reply["text"]] if reply.get("text") else []):
            job.append(piece)
            await asyncio.sleep(0)
        if reply.get("triggers"):
            job.note_loop_triggers(reply["triggers"])
        if reply.get("raise") is not None:
            raise reply["raise"]
        return {"promptTokens": 100, "completionTokens": 10, "cachedPromptTokens": 50}


def request(prompt="写第一章", **over) -> Dict[str, Any]:
    return {"prompt": prompt, "provider": "grok", "config": {"apiKey": "k", "model": "grok-4.6", "baseUrl": "https://x", "agentMaxSteps": 0},
            "activeDocumentId": "doc-1", "history": [], "userMessageId": f"u-{prompt}", "assistantMessageId": f"a-{prompt}",
            "images": None, "selectedText": "", "customInstructions": None, "polishPrompt": None, "contextWindowTokens": None, "clientId": "tab-1", **over}


def content_of(doc_id: str) -> str:
    return server_content.load_document_content("alice", "book-1", doc_id)


def message_row(msg_id: str) -> sqlite3.Row:
    conn = server_db.get_db()
    try:
        return conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
    finally:
        conn.close()


def events_of(queue: asyncio.Queue) -> List[Dict[str, Any]]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


async def settle(run: server_run_store.Run) -> None:
    while run.task is not None and not run.task.done():
        await run.task
    await asyncio.sleep(0)


# ── runs ──────────────────────────────────────────────────────────────────────

def test_a_markup_turn_writes_the_chapter_and_the_bubble(book, monkeypatch):
    provider = Scripted(["好的。\n<canvas><h1>第一章</h1><p>新的正文。</p></canvas>\n<doc_status>updated</doc_status>", "写完了。"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    assert run.status == "done", run.error
    assert strip_diff_markup(content_of("doc-1")) == "<h1>第一章</h1><p>新的正文。</p>"
    assert "diff-addition" in content_of("doc-1")
    kinds = [e["kind"] for e in events if e.get("type") == "run"]
    assert kinds[0] == "started" and kinds[-1] == "finished" and "preview" in kinds and "step" in kinds
    assert any(e["type"] == "document" and e["kind"] == "updated" for e in events)
    row = message_row("a-写第一章")
    assert "好的。" in row["content"] and "写完了。" in row["content"]
    record = json.loads(row["agent"])
    assert record["status"] == "done" and record["steps"] == 2 and record["touched"][0]["documentId"] == "doc-1"
    assert run.result["usage"]["promptTokens"] == 200
    # The system prompt went first, the request last, with the chapter index in it.
    first = provider.requests[0]["messages"]
    assert first[0]["role"] == "system" and "CHAPTER INDEX" in first[-1]["content"] and first[-1]["content"].endswith("写第一章")
    assert provider.requests[1]["messages"][: len(first)] == first


def test_review_off_applies_the_write_as_text_and_its_heading_titles_the_chapter(book, monkeypatch):
    provider = Scripted(["<canvas><h1>Chapter One: Dawn</h1><p>New text.</p></canvas>\n<doc_status>updated</doc_status>", "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request(reviewEdits=False))
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert content_of("doc-1") == "<h1>Chapter One: Dawn</h1><p>New text.</p>"
    titles = {d["id"]: d["title"] for d in server_documents.list_documents("alice", "book-1")}
    assert titles["doc-1"] == "Chapter One: Dawn"


def test_a_second_request_queues_and_sees_the_first_turn_in_its_history(book, monkeypatch):
    provider = Scripted(["<canvas><p>one</p></canvas>", "第一轮写完了。", "<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        first = book.submit("alice", "book-1", request("A"))
        second = book.submit("alice", "book-1", request("B", history=[
            {"id": "u-A", "role": "user", "content": "A"}, {"id": "a-A", "role": "assistant", "content": "Thinking..."}]))
        assert second.status == "queued"
        await settle(first)
        await asyncio.sleep(0.01)
        await settle(second)
        return first, second, events_of(queue)
    first, second, events = asyncio.run(main())
    assert first.status == "done" and second.status == "done"
    assert [e["kind"] for e in events if e.get("type") == "run" and e["runId"] == second.id][0] == "queued"
    history = provider.requests[2]["messages"]
    assistant_turns = [m for m in history if m["role"] == "assistant"]
    assert any("第一轮写完了" in m["content"] for m in assistant_turns), [m["content"][:40] for m in history]


def test_the_next_turn_replays_the_finished_turn_and_extends_its_last_request(book, monkeypatch):
    # cache_continuity.md §3.1: the transcript is stored when the run ends and replayed verbatim.
    provider = Scripted([{"text": "", "calls": [("c1", "read", '{"chapters":["2"]}')]}, "读完了。<doc_status>unchanged</doc_status>",
                         "好的。<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        first = book.submit("alice", "book-1", request("A"))
        await settle(first)
        second = book.submit("alice", "book-1", request("B", history=[
            {"id": "u-A", "role": "user", "content": "A"}, {"id": "a-A", "role": "assistant", "content": "读完了。"}]))
        await settle(second)
        return first, second
    first, second = asyncio.run(main())
    assert first.status == "done" and second.status == "done", (first.error, second.error)
    stored = server_context.load_transcripts("alice", "book-1", ["a-A"], "grok|grok-4.6")["a-A"]
    assert stored["userMessageId"] == "u-A"
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant", "tool", "assistant"]
    last_of_first = provider.requests[1]["messages"]
    turn_two = provider.requests[2]["messages"]
    assert turn_two[: len(last_of_first)] == last_of_first
    assert turn_two[len(last_of_first)]["content"] == "读完了。<doc_status>unchanged</doc_status>"
    # The active chapter's text is in the replayed turn; the index changed (chapter 2 was read) and goes in full.
    assert 'CURRENT ACTIVE DOCUMENT: #1 "Chapter 1" — unchanged since your last turn' in turn_two[-1]["content"]
    assert "read earlier, not in context" in turn_two[-1]["content"]


def test_stop_aborts_the_step_and_holds_the_queue(book, monkeypatch):
    provider = Scripted(["<canvas><p>never</p></canvas>"])
    provider.gate = asyncio.Event()
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        provider.gate = asyncio.Event()
        first = book.submit("alice", "book-1", request("A"))
        second = book.submit("alice", "book-1", request("B"))
        await asyncio.sleep(0.01)
        book.stop(first)
        await settle(first)
        await asyncio.sleep(0.01)
        return first, second
    first, second = asyncio.run(main())
    assert first.status == "stopped" and second.status == "queued"
    assert book.queue_is_held("alice", "book-1")
    assert "Stopped" in message_row("a-A")["content"]
    assert content_of("doc-1") == "<p>alpha</p>"


def _held_row(book_id: str = "book-1"):
    conn = server_db.get_db()
    try:
        row = conn.execute("SELECT queue_held FROM run_books WHERE username = 'alice' AND book_id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else row["queue_held"]


@pytest.mark.parametrize("queued_at_stop", [True, False])
def test_a_request_queued_in_a_later_turn_starts_on_its_own_after_an_earlier_stop(book, monkeypatch, queued_at_stop):
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted([]))

    async def main():
        server_generation._dispatch_provider.gate = asyncio.Event()
        first = book.submit("alice", "book-1", request("A"))
        held = book.submit("alice", "book-1", request("B")) if queued_at_stop else None
        await asyncio.sleep(0.01)
        book.stop(first)
        await settle(first)
        if held is not None:
            # The request waiting at Stop stays held until the user removes it (or sends it now).
            assert held.status == "queued" and book.queue_is_held("alice", "book-1")
            assert book.remove(held)
        assert not book.queue_is_held("alice", "book-1")
        server_generation._dispatch_provider.gate = None
        # A later turn: C runs, D queues behind it and starts when C ends.
        third = book.submit("alice", "book-1", request("C"))
        fourth = book.submit("alice", "book-1", request("D"))
        assert third.status == "running" and fourth.status == "queued"
        await settle(third)
        await settle(fourth)
        return first, third, fourth
    first, third, fourth = asyncio.run(main())
    assert first.status == "stopped" and third.status == "done" and fourth.status == "done", fourth.error
    assert _held_row() in (None, 0)


def test_a_hold_with_nothing_queued_ends_when_the_next_request_comes(book, monkeypatch):
    """A hold set on an empty queue (POST /runs/queue) holds nothing: the next turn's requests run in order."""
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted([]))
    book.set_queue_held("alice", "book-1", True)

    async def main():
        first = book.submit("alice", "book-1", request("C"))
        second = book.submit("alice", "book-1", request("D"))
        assert second.status == "queued" and not book.queue_is_held("alice", "book-1")
        await settle(first)
        await settle(second)
        return second
    assert asyncio.run(main()).status == "done"
    assert _held_row() == 0


def test_the_requests_queued_at_stop_stay_held_until_each_is_started_or_removed(book, monkeypatch):
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted([]))

    async def main():
        provider = server_generation._dispatch_provider
        provider.gate = asyncio.Event()
        first = book.submit("alice", "book-1", request("A"))
        second = book.submit("alice", "book-1", request("B"))
        third = book.submit("alice", "book-1", request("C"))
        await asyncio.sleep(0.01)
        book.stop(first)
        await settle(first)
        provider.gate = None
        await asyncio.sleep(0.01)
        assert (second.status, third.status) == ("queued", "queued") and _held_row() == 1
        # A request sent while nothing runs starts at once, and the held ones stay held after it.
        other = book.submit("alice", "book-1", request("D"))
        assert other.status == "running"
        await settle(other)
        assert (other.status, second.status, third.status) == ("done", "queued", "queued")
        assert book.queue_is_held("alice", "book-1")
        # Sent now: the other one still waits.
        assert book.start_now(second)
        await settle(second)
        assert (second.status, third.status) == ("done", "queued") and book.queue_is_held("alice", "book-1")
        # The last one held removed: the hold goes with it.
        assert book.remove(third)
        return third
    third = asyncio.run(main())
    assert third.status == "stopped"
    assert not book.queue_is_held("alice", "book-1") and _held_row() == 0


def test_the_hold_survives_a_restart_while_its_requests_remain_and_ends_with_them(book, monkeypatch):
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted([]))
    # A hold stored with nothing left to hold (as Stop left one before holds were released): a restart ends it.
    conn = server_db.get_db()
    try:
        conn.execute("INSERT INTO run_books (username, book_id, queue_held) VALUES ('alice', 'book-2', 1)")
        conn.commit()
    finally:
        conn.close()

    async def main():
        server_generation._dispatch_provider.gate = asyncio.Event()
        first = book.submit("alice", "book-1", request("A"))
        second = book.submit("alice", "book-1", request("B"))
        await asyncio.sleep(0.01)
        book.stop(first)
        await settle(first)
        server_generation._dispatch_provider.gate = None
        restarted = server_runs.RunEngine()
        await restarted.recover()
        revived = restarted.get("alice", second.id)
        await asyncio.sleep(0.01)
        assert revived.status == "queued" and revived.task is None and restarted.queue_is_held("alice", "book-1")
        assert not restarted.queue_is_held("alice", "book-2")
        assert restarted.remove(revived)
        again = server_runs.RunEngine()
        await again.recover()
        return again
    again = asyncio.run(main())
    assert not again.queue_is_held("alice", "book-1") and _held_row() == 0
    assert _held_row("book-2") == 0


class Blocking(Scripted):
    """Scripted, each call held while `blocked` (a plain flag: a TestClient serves on its own thread)."""

    blocked = False

    async def __call__(self, job, provider, config, messages):
        while self.blocked:
            await asyncio.sleep(0.005)
        return await super().__call__(job, provider, config, messages)


def test_http_the_queue_endpoint_releases_a_hold(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Blocking([])
    provider.blocked = True
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        first = client.post("/api/books/book-1/runs", json=request("A"), headers=headers).json()["run"]["id"]
        second = client.post("/api/books/book-1/runs", json=request("B"), headers=headers).json()
        assert second["run"]["status"] == "queued" and second["queueHeld"] is False
        stopped = client.post(f"/api/books/book-1/runs/{first}/stop", headers=headers).json()
        assert stopped["queueHeld"] is True
        _wait_for(client, first, ("stopped",))
        provider.blocked = False
        listed = client.get("/api/books/book-1/runs").json()
        assert listed["queueHeld"] is True and _wait_for(client, second["run"]["id"], ("queued",))
        res = client.post("/api/books/book-1/runs/queue", json={"held": False}, headers=headers)
        assert res.status_code == 200 and res.json() == {"success": True, "queueHeld": False}
        assert _wait_for(client, second["run"]["id"], ("done",))["status"] == "done"


# ── the server's analyze and polish ports (agentic_chat_loop.md §0.11) ──────

def test_analyze_book_runs_on_a_server_run(book, monkeypatch):
    """Regression: the port kept the run as `self.run`, hiding its run() method — every call failed."""
    # By its old name (an alias of read, read_and_list.md §4), for the whole book: read in batches.
    call = {"text": "", "calls": [("a1", "analyze_book", json.dumps({"task": "审阅"}))]}
    provider = Scripted([call, "NOTES: 两章都在。", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done"
    assert any(line.startswith("📚 read the book for a task") and "(failed)" not in line for line in run.record["trace"]), run.record["trace"]
    assert "NOTES: 两章都在。" in json.dumps(provider.requests[2]["messages"], ensure_ascii=False)


def _polish_request(language="zh"):
    return request("润色《Chapter 1》", polish={"documentId": "doc-1", "language": language})


def test_the_polish_button_runs_on_the_server(book, monkeypatch):
    """Phase 4: the Polish button is a run — no agent loop, one polish call per chunk, the tab's record."""
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>她推开门，屋里没有人。</p>")
    provider = Scripted(["<p>她推开了门，屋里空无一人。</p>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", _polish_request())
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    assert run.status == "done", run.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>她推开了门，屋里空无一人。</p>"
    assert "diff-addition" in content_of("doc-1")
    assert len(provider.requests) == 1 and provider.requests[0]["config"]["model"] == "grok-4.20-0309-reasoning"
    assert run.record["trace"] == ['✨ polished #1 "Chapter 1" (1 of 1 chunk(s) rewritten)']
    assert run.record["touched"][0]["kind"] == "polished"
    runs = [e for e in events if e.get("type") == "run"]
    assert any(e["kind"] == "progress" and "润色中" in (e.get("line") or "") for e in runs)
    assert any(e["kind"] == "lock" and e.get("documentIds") == ["doc-1"] for e in runs)
    row = message_row("a-润色《Chapter 1》")
    assert row["content"].startswith("✨ polished") and json.loads(row["agent"])["status"] == "done"
    assert message_row("u-润色《Chapter 1》")["content"] == "润色《Chapter 1》"
    assert run.snapshots, "a version snapshot before the change"


def _offered_tools(book, monkeypatch, provider, config):
    scripted = Scripted(["好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", scripted)

    async def main():
        run = book.submit("alice", "book-1", request(provider=provider, config={"apiKey": "k", "baseUrl": "https://x", **config}))
        await settle(run)
    asyncio.run(main())
    return {t.get("function", t).get("name") for t in scripted.requests[0]["config"].get("tools") or []}


def test_a_polish_run_with_review_off_writes_the_text(book, monkeypatch):
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>She opened the door.</p>")
    provider = Scripted(["<p>She pushed the door open.</p>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", {**_polish_request(), "reviewEdits": False})
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert content_of("doc-1") == "<p>She pushed the door open.</p>"
    assert run.snapshots, "a version snapshot before the change"


def test_a_direct_polish_on_a_chapter_under_review_stays_a_diff_and_says_why(book, monkeypatch):
    server_content.save_document_content("alice", "book-1", "doc-1",
                                         '<p><ins class="diff-addition" data-diff-id="p1">She opened the door.</ins></p>')
    provider = Scripted(["<p>She pushed the door open.</p>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", {**_polish_request("en"), "reviewEdits": False})
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert "data-diff" in content_of("doc-1")
    assert "still under review" in (run.record["suffix"] or "")


def test_a_direct_polish_on_a_clean_chapter_says_nothing_about_review(book, monkeypatch):
    server_content.save_document_content("alice", "book-1", "doc-1", "<h1>Chapter 1</h1><p>She opened the door.</p>")
    provider = Scripted(["<p>She pushed the door open.</p>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", {**_polish_request("en"), "reviewEdits": False})
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert content_of("doc-1") == "<h1>Chapter 1</h1><p>She pushed the door open.</p>"
    assert "under review" not in (run.record["suffix"] or "")


def test_polish_chapter_is_offered_only_with_a_polish_model_other_than_the_chat_model(book, monkeypatch):
    """2026-10-19: on Claude the polish model was Claude itself, re-writing its own prose in chunks."""
    assert "polish_chapter" in _offered_tools(book, monkeypatch, "grok", {"model": "grok-4.6"})
    assert "polish_chapter" not in _offered_tools(book, monkeypatch, "anthropic", {"model": "claude-sonnet-5-5"})
    assert "polish_chapter" not in _offered_tools(book, monkeypatch, "anthropic", {"model": "claude-sonnet-5-5", "polishModel": " claude-sonnet-5-5 "})
    assert "polish_chapter" in _offered_tools(book, monkeypatch, "anthropic", {"model": "claude-sonnet-5-5", "polishModel": "claude-haiku-5-5"})


def test_a_run_splits_a_chapter_and_the_new_one_lands_right_after_it(book, monkeypatch):
    """copy_paragraphs through the real document store: the new chapter is placed by sort order, text moved as stored."""
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>甲。</p><p>乙。</p><p>丙。</p>")
    args = {"from_chapter": "1", "paragraphs": "2-3", "starts_with": "乙", "last_starts_with": "丙", "new_chapter": "Chapter 1b"}
    provider = Scripted([{"text": "", "calls": [("m1", "copy_paragraphs", json.dumps(args, ensure_ascii=False))]}, "好了。"], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    assert run.status == "done", run.error
    order = [d["title"] for d in server_documents.list_documents("alice", "book-1")]
    assert order == ["Chapter 1", "Chapter 1b", "Chapter 2"]
    new_id = next(d["id"] for d in server_documents.list_documents("alice", "book-1") if d["title"] == "Chapter 1b")
    assert strip_diff_markup(content_of(new_id)) == "<p>乙。</p><p>丙。</p>"
    assert strip_diff_markup(content_of("doc-1")) == "<p>甲。</p>"
    assert any(e.get("type") == "documents" and e.get("kind") == "reordered" for e in events)


def test_stop_ends_a_polish_and_keeps_the_draft(book, monkeypatch):
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>她推开门，屋里没有人。</p>")
    provider = Scripted(["<p>她推开了门，屋里空无一人。</p>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        provider.gate = asyncio.Event()
        run = book.submit("alice", "book-1", _polish_request("en"))
        await asyncio.sleep(0.01)
        book.stop(run)
        provider.gate.set()
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "stopped"
    assert content_of("doc-1") == "<p>她推开门，屋里没有人。</p>"
    assert "Stopped" in message_row("a-润色《Chapter 1》")["content"]


def test_a_finished_run_remembers_its_token_ratio_for_the_next_budget(book, monkeypatch):
    """Token calibration on the server: measured ÷ estimated per provider|model, clamped to [1, 3]."""
    class Counting(Scripted):
        async def __call__(self, job, provider, config, messages):
            usage = await super().__call__(job, provider, config, messages)
            return {**usage, "promptTokens": 10_000_000}
    provider = Counting(["好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    state = server_context.load_state("alice", "book-1", "grok|grok-4.6")
    assert state["tokenRatio"] == 3.0
    assert server_context._token_ratio(state) == 3.0
    assert server_context._token_ratio({}) == 1.0 and server_context._token_ratio({"tokenRatio": 0.5}) == 1.0


def test_text_kept_for_a_missing_chapter_and_never_placed_is_noted_in_the_bubble(book, monkeypatch):
    call = {"text": "", "calls": [("c1", "update_document", json.dumps({"chapter": "9", "html": "<p>迷路的正文。</p>"}, ensure_ascii=False))]}
    provider = Scripted([call, "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert "KEPT" in json.dumps(provider.requests[1]["messages"], ensure_ascii=False)
    assert "was never placed, so it was discarded" in message_row("a-写第一章")["content"]


# ── a step that fails (agentic_chat_loop.md §0.10) ────────────────────────────

def test_a_step_that_broke_mid_reply_is_written_again(book, monkeypatch):
    import httpx
    provider = Scripted([{"text": "<canvas><p>半", "raise": httpx.ReadError("connection reset")},
                         "<canvas><p>beta</p></canvas>\n<doc_status>updated</doc_status>", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    assert run.status == "done"
    assert strip_diff_markup(content_of("doc-1")) == "<p>beta</p>"
    runs = [e for e in events if e.get("type") == "run"]
    assert [e["step"] for e in runs if e["kind"] == "step_started"][:2] == [0, 0]
    assert any(e["kind"] == "progress" and "connection dropped" in (e.get("line") or "") for e in runs)


def test_a_looping_reply_is_retried_with_a_reminder_then_pauses_and_resume_goes_without_the_check(book, monkeypatch):
    loop = {"text": "The lantern swung. " * 30, "triggers": ["tail_repetition:16@response"],
            "raise": server_generation.ProviderError("xAI API error: Internal error during token generation", transient=True)}
    provider = Scripted([loop, loop, "<canvas><p>gamma</p></canvas>\n<doc_status>updated</doc_status>", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        paused = (run.status, dict(run.pause or {}), bool((run.snapshot or {}).get("next")))
        assert book.resume(run)
        await settle(run)
        return run, paused
    run, (status, pause, has_next) = asyncio.run(main())
    assert status == "paused" and pause["reason"] == "repeating_output" and pause["triggers"] == ["tail_repetition:16@response"]
    assert has_next
    assert provider.requests[0]["config"].get("loopCheck") is True
    assert "stopped because it began repeating" in provider.requests[1]["messages"][-1]["content"]
    assert provider.requests[2]["config"].get("loopCheck") is None
    assert provider.requests[3]["config"].get("loopCheck") is True
    assert run.status == "done" and strip_diff_markup(content_of("doc-1")) == "<p>gamma</p>"


def test_a_step_that_never_gets_through_pauses_the_run_and_resume_sends_it_again(book, monkeypatch):
    busy = {"raise": server_generation.ProviderError("xAI API error (503): busy", status=503)}
    provider = Scripted([busy] * 5 + ["<canvas><p>delta</p></canvas>\n<doc_status>updated</doc_status>", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        paused = (run.status, dict(run.pause or {}))
        book.resume(run)
        await settle(run)
        return run, paused
    run, (status, pause) = asyncio.run(main())
    assert status == "paused" and pause["reason"] == "step_failed" and "503" in pause["message"]
    assert len(provider.requests) == 7
    assert run.status == "done" and strip_diff_markup(content_of("doc-1")) == "<p>delta</p>"


def test_a_step_paused_before_its_first_reply_resumes_after_a_restart(book, monkeypatch):
    busy = {"raise": server_generation.ProviderError("xAI API error (503): busy", status=503)}
    provider = Scripted([busy] * 5 + ["<canvas><p>epsilon</p></canvas>\n<doc_status>updated</doc_status>", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def first():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run.id, run.status
    run_id, status = asyncio.run(first())
    assert status == "paused"
    fresh = server_runs.RunEngine()
    monkeypatch.setattr(server_runs, "engine", fresh)

    async def second():
        await fresh.recover()
        run = fresh.get("alice", run_id)
        assert run is not None and run.status == "paused"
        assert fresh.resume(run)
        await settle(run)
        return run
    run = asyncio.run(second())
    assert run.status == "done" and strip_diff_markup(content_of("doc-1")) == "<p>epsilon</p>"


def test_a_rejection_retrying_cannot_fix_still_ends_the_run(book, monkeypatch):
    provider = Scripted([{"raise": server_generation.ProviderError("xAI API error (401): bad key", status=401)}])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "error" and "401" in (run.error or "") and len(provider.requests) == 1


# ── a provider that declines partway (agentic_chat_loop.md §0.10) ────────────

class AnthropicWire:
    """The real Anthropic stream reader behind the run, fed one scripted SSE stream per request
    (patched at wc_providers.common._http_stream, the module that owns it)."""

    def __init__(self, streams: List[List[str]]) -> None:
        self.streams = list(streams)
        self.bodies: List[Dict[str, Any]] = []

    @staticmethod
    def reply(text: str = "", stop: str = "end_turn", tool: "tuple | None" = None) -> List[str]:
        lines = ['data: {"type":"message_start","message":{"usage":{"input_tokens":40,"output_tokens":1}}}']
        if text:
            lines.append("data: " + json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}, ensure_ascii=False))
        if tool:
            call_id, name, partial = tool
            lines.append("data: " + json.dumps({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}}))
            lines.append("data: " + json.dumps({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": partial}}, ensure_ascii=False))
        lines.append("data: " + json.dumps({"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 12}}))
        return lines

    def __call__(self):
        from contextlib import asynccontextmanager

        wire = self

        class _Response:
            status_code = 200

            def __init__(self, lines):
                self.lines = lines

            async def aiter_lines(self):
                for line in self.lines:
                    yield line
                    await asyncio.sleep(0)

        @asynccontextmanager
        async def fake_stream(url, headers, body, read_timeout=None):
            wire.bodies.append(body)
            yield _Response(wire.streams.pop(0))
        return fake_stream


def anthropic_request(prompt="写第一章", protocol="markup") -> Dict[str, Any]:
    return request(prompt, provider="anthropic", config={"apiKey": "k", "model": "claude-sonnet-5-5", "baseUrl": "https://x",
                                                         "agentMaxSteps": 0, "documentProtocol": protocol})


def test_a_reply_the_provider_declines_partway_pauses_the_run_with_nothing_of_it_applied_and_resume_goes_on(book, monkeypatch):
    import wc_providers.common
    wire = AnthropicWire([
        AnthropicWire.reply("<canvas><p>beta</p></canvas>\n<doc_status>updated</doc_status>"),
        AnthropicWire.reply("好的。\n<canvas><p>新的正文", stop="refusal"),
        # The resume: the same step, sent again because the user chose to.
        AnthropicWire.reply("<canvas><p>gamma</p></canvas>\n<doc_status>updated</doc_status>"),
        AnthropicWire.reply("写完了。<doc_status>unchanged</doc_status>"),
    ])
    monkeypatch.setattr(wc_providers.common, "_http_stream", wire())

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", anthropic_request())
        await settle(run)
        paused = (run.status, dict(run.pause or {}), content_of("doc-1"), len(wire.bodies), events_of(queue))
        assert book.resume(run)
        await settle(run)
        return run, paused
    run, (status, pause, held, sent, events) = asyncio.run(main())
    assert status == "paused" and pause["reason"] == "step_failed" and pause["stopReason"] == "refusal"
    assert pause["message"] == server_runs.REFUSAL_PAUSE_MESSAGE
    assert 'stop_reason "refusal"' in pause["message"] and "nothing from that reply was applied" in pause["message"]
    # The step before it keeps its write; nothing of the declined reply was applied, and it was not sent again.
    assert strip_diff_markup(held) == "<p>beta</p>" and "新的正文" not in held
    assert sent == 2
    runs = [e for e in events if e.get("type") == "run"]
    painted = max(i for i, e in enumerate(runs) if e["kind"] == "preview" and "新的正文" in (e.get("html") or ""))
    assert any(e["kind"] == "preview" and e.get("html") is None and not e.get("settled") for e in runs[painted + 1:])
    assert not any(e["kind"] == "progress" and "writing it again" in (e.get("line") or "") for e in runs)
    # The journal says why the reply ended.
    journal = []
    for name in os.listdir(server_generation.JOURNAL_DIR):
        with open(os.path.join(server_generation.JOURNAL_DIR, name), encoding="utf-8") as fh:
            journal.extend(json.loads(line) for line in fh)
    assert [r.get("stopReason") for r in journal if r["kind"] == "run"].count("refusal") == 1
    # Resume sends the same step again, and the run goes on from there.
    assert wire.bodies[2]["messages"] == wire.bodies[1]["messages"]
    assert run.status == "done" and strip_diff_markup(content_of("doc-1")) == "<p>gamma</p>" and len(wire.bodies) == 4


def test_a_tool_call_in_a_reply_declined_partway_is_not_run(book, monkeypatch):
    import wc_providers.common
    wire = AnthropicWire([AnthropicWire.reply("", stop="refusal", tool=("t1", "update_document", json.dumps({"html": "<p>delta</p>"})))])
    monkeypatch.setattr(wc_providers.common, "_http_stream", wire())

    async def main():
        run = book.submit("alice", "book-1", anthropic_request(protocol="tools"))
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "paused" and (run.pause or {}).get("stopReason") == "refusal"
    assert content_of("doc-1") == "<p>alpha</p>" and len(wire.bodies) == 1


def test_a_refusal_with_no_output_still_ends_the_run_with_its_message(book, monkeypatch):
    import wc_providers.common
    wire = AnthropicWire([AnthropicWire.reply("", stop="refusal")])
    monkeypatch.setattr(wc_providers.common, "_http_stream", wire())

    async def main():
        run = book.submit("alice", "book-1", anthropic_request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "error" and run.error == "Anthropic declined to answer this request (stop_reason: refusal)."
    assert len(wire.bodies) == 1


def test_a_cut_off_selection_rewrite_takes_its_preview_off_the_tab(book, monkeypatch):
    provider = Scripted([{"chunks": ["好的。\n<selection_replace><p>新的", "正文"]}, "写完了。<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request(selectedText="alpha"))
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    runs = [e for e in events if e.get("type") == "run"]
    painted = max(i for i, e in enumerate(runs) if e["kind"] == "preview_selection")
    assert any(e["kind"] == "preview" and e.get("html") is None and e.get("documentId") == "doc-1" and not e.get("settled")
               for e in runs[painted + 1:])
    assert content_of("doc-1") == "<p>alpha</p>"


def test_a_landed_selection_rewrite_is_not_discarded_by_a_write_to_another_chapter_in_its_reply(book, monkeypatch):
    """A write to another chapter discards a live preview; a selection rewrite that already landed
    is not one any more: the tab must not be told to put the text from before it back."""
    provider = Scripted([{"chunks": ["好的。\n<selection_replace><p>新的", "正文</p></selection_replace>\n<canvas chapter=\"2\"><p>two",
                                     " new</p></canvas>\n<doc_status>updated</doc_status>"]},
                         "写完了。<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request(selectedText="alpha"))
        await settle(run)
        return run, events_of(queue)
    run, events = asyncio.run(main())
    assert run.status == "done", run.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>新的正文</p>"
    assert any(e.get("type") == "run" and e["kind"] == "preview_selection" for e in events)
    landed = next(i for i, e in enumerate(events) if e.get("type") == "document" and e["kind"] == "updated" and e.get("documentId") == "doc-1")
    assert not [e for e in events[landed + 1:] if e.get("type") == "run" and e["kind"] == "preview"
                and e.get("documentId") == "doc-1" and e.get("html") is None and not e.get("settled")]


def test_a_cut_off_after_a_landed_selection_rewrite_says_the_turns_changes_were_kept(book, monkeypatch):
    provider = Scripted(["<selection_replace><p>新的正文</p></selection_replace>\n<doc_status>updated</doc_status>",
                         {"chunks": ["好的。\n<selection_replace><p>新的", "正文"]}, "写完了。<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request(selectedText="alpha"))
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>新的正文</p>"
    bubble = message_row("a-写第一章")["content"]
    assert "the other changes of this turn were kept" in bubble and "your document is unchanged" not in bubble


def test_a_steer_reaches_the_running_run_and_is_refused_otherwise(book, monkeypatch):
    provider = Scripted(["<canvas><p>beta</p></canvas>\n<doc_status>updated</doc_status>", "好的。\n<doc_status>unchanged</doc_status>"])
    provider.gate = asyncio.Event()
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await asyncio.sleep(0.01)
        taken = book.steer(run, "标题改成《初雪》")
        snap_has_it = (run.snapshot or {}).get("pendingSteers")
        provider.gate.set()
        await settle(run)
        refused = book.steer(run, "late")
        return run, taken, snap_has_it, refused
    run, taken, snap_has_it, refused = asyncio.run(main())
    assert taken is True and snap_has_it == ["标题改成《初雪》"] and refused is False
    assert run.status == "done"
    second = provider.requests[1]["messages"]
    assert second[-1]["role"] == "user" and second[-1]["content"].endswith("USER MESSAGE:\n标题改成《初雪》")
    assert "The user sent this message while you were working" in second[-1]["content"]


def test_a_clicked_choices_links_are_not_links_the_user_wrote(book, monkeypatch):
    """A choice is the model's text: sent as a turn or a steer, its links open nothing on the LAN."""
    provider = Scripted(["好的。\n<doc_status>unchanged</doc_status>"])
    provider.gate = asyncio.Event()
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request("读 http://nas.example:8080/a", promptFromChoice=True))
        await asyncio.sleep(0.01)
        urls_at_start = list(run.agent.ctx.run.user_urls)
        book.steer(run, "read http://nas.example:8080/b", from_choice=True)
        book.steer(run, "还有 https://site.example.com/c")
        urls = list(run.agent.ctx.run.user_urls)
        provider.gate.set()
        await settle(run)
        return urls_at_start, urls
    urls_at_start, urls = asyncio.run(main())
    assert urls_at_start == [] and urls == ["https://site.example.com/c"]
    body = {**request(), "promptFromChoice": True}
    assert server_runs._validate_request(body)["promptFromChoice"] is True
    assert server_runs._validate_request(request())["promptFromChoice"] is False


def test_a_runs_read_caps_follow_its_models_window(book, monkeypatch):
    """grok's caps stay as they were (its 200k price line, whatever window is reported); a 1M Claude reads more."""
    provider = Scripted(["好的。\n<doc_status>unchanged</doc_status>"] * 3)
    provider.gate = asyncio.Event()
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        caps = []
        claude = {"provider": "anthropic", "config": {"apiKey": "k", "model": "claude-opus-5-5", "baseUrl": "https://x", "agentMaxSteps": 0}}
        for over in ({}, {"contextWindowTokens": 1_000_000}, claude):
            run = book.submit("alice", "book-1", request(f"写{len(caps)}", **over))
            await asyncio.sleep(0.01)
            caps.append((run.agent.ctx.run.read_call_cap, run.agent.ctx.run.read_chapter_cap))
            provider.gate.set()
            await settle(run)
            provider.gate = asyncio.Event()
        return caps
    assert asyncio.run(main()) == [(60_000, 20_000), (60_000, 20_000), (150_000, 50_000)]


def test_a_link_the_user_wrote_in_an_earlier_turn_stays_open_to_the_books_later_turns(book, monkeypatch):
    """"Read that post again" needs no link: the book's earlier links the user wrote open too, a choice's never."""
    monkeypatch.setattr(server_web, "available", lambda: True)
    replies = ["好的。\n<doc_status>unchanged</doc_status>"] * 4
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(replies))
    ports: List[Any] = []
    real = server_runs._WebPort

    def web_port(username, user_urls):
        ports.append(real(username, user_urls))
        return ports[-1]
    monkeypatch.setattr(server_runs, "_WebPort", web_port)

    async def turn(book_id, prompt, **extra):
        await settle(book.submit("alice", book_id, request(prompt, **extra)))
        return ports[-1].user_urls()

    async def main():
        first = await turn("book-1", "读 http://nas.example:8080/a")
        await turn("book-1", "读 http://nas.example:8080/b", promptFromChoice=True)
        return first, await turn("book-1", "read that post again")
    first, later = asyncio.run(main())
    # This turn's own link is a source (user_urls) and remembered; later turns open it without it being their source.
    assert first == ["http://nas.example:8080/a", "http://nas.example:8080/a"]
    assert later == ["http://nas.example:8080/a"] and len(ports) == 3
    assert server_run_store.user_links("alice", "book-2") == [] and server_run_store.user_links("bob", "book-1") == []


def test_a_steered_link_is_remembered_and_a_steered_choice_is_not(book, monkeypatch):
    provider = Scripted(["好的。\n<doc_status>unchanged</doc_status>"])
    provider.gate = asyncio.Event()
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request("hello"))
        await asyncio.sleep(0.01)
        book.steer(run, "read http://nas.example:8080/b", from_choice=True)
        book.steer(run, "还有 https://site.example.com/c")
        provider.gate.set()
        await settle(run)
    asyncio.run(main())
    assert server_run_store.user_links("alice", "book-1") == ["https://site.example.com/c"]


def test_the_links_of_turns_stored_before_the_table_are_taken_from_their_requests(book):
    conn = server_db.get_db()
    try:
        for n, extra in enumerate([{"promptFromChoice": False}, {"promptFromChoice": True}, {},
                                   {"promptFromChoice": False, "polish": {"documentId": "doc-1", "language": "en"}}]):
            req = {"prompt": f"读 http://nas.example:8080/{n}", **extra}
            conn.execute("INSERT INTO runs (id, username, book_id, status, created_at, updated_at, request) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (f"run-{n}", "alice", "book-1", "done", f"2026-01-0{n + 1}", f"2026-01-0{n + 1}", json.dumps(req)))
        conn.execute("DROP TABLE user_links")
        conn.commit()
    finally:
        conn.close()
    server_run_store.ensure_tables()
    # Only a prompt known not to be a clicked choice (one stored before that flag existed may be one), nor a Polish prompt.
    assert server_run_store.user_links("alice", "book-1") == ["http://nas.example:8080/0"]
    server_run_store.ensure_tables()   # once only: the table exists now
    assert server_run_store.user_links("alice", "book-1") == ["http://nas.example:8080/0"]


def test_a_polish_prompt_names_a_title_the_model_may_have_written_and_records_no_link(book, monkeypatch):
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(["ok"] * 3))

    async def main():
        run = book.submit("alice", "book-1", request("Polish \"http://nas.example:8080/x\"", polish={"documentId": "doc-1", "language": "en"}))
        await settle(run)
    asyncio.run(main())
    assert server_run_store.user_links("alice", "book-1") == []


def test_a_deleted_books_links_go_with_it(book):
    from fastapi.testclient import TestClient
    server_run_store.record_user_links("alice", "book-1", "读 http://nas.example:8080/a")
    server_run_store.record_user_links("alice", "book-2", "读 http://nas.example:8080/b")
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        assert client.delete("/api/books/book-1", headers={"x-csrf-token": "tok-1"}).status_code == 200
    assert server_run_store.user_links("alice", "book-1") == []
    assert server_run_store.user_links("alice", "book-2") == ["http://nas.example:8080/b"]


def test_history_past_the_window_is_summarized_and_the_note_stored(book, monkeypatch):
    provider = Scripted(["<summary>\n1. Requests: everything so far.\n</summary>", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    history = [{"id": f"h{i}", "role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + "word " * 1200} for i in range(16)]

    async def main():
        run = book.submit("alice", "book-1", request("继续", history=history, contextWindowTokens=8000))
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done"
    assert "You summarize the earlier part of a conversation" in provider.requests[0]["messages"][0]["content"]
    turn = provider.requests[1]["messages"]
    note_at = next(i for i, m in enumerate(turn) if "<conversation_summary>\n1. Requests: everything so far.\n</conversation_summary>" in (m.get("content") or ""))
    assert turn[note_at + 1]["content"] == "Understood. I will continue from this summary."
    assert not any((m.get("content") or "").startswith("turn 0 ") for m in turn)
    assert any((m.get("content") or "").startswith("turn 14 ") for m in turn)
    stored = server_context.load_chat_summary("alice", "book-1")
    assert stored["text"] == "1. Requests: everything so far."
    # The note's key is the first message kept verbatim, right after the acknowledgement.
    kept_first = turn[note_at + 2]
    assert kept_first["role"] == "user" and kept_first["content"].startswith(f"turn {stored['upToId'][1:]} ")


def test_the_turn_after_a_stop_carries_the_interrupt_reminder(book, monkeypatch):
    provider = Scripted(["好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    history = [{"id": "u0", "role": "user", "content": "写第一章"},
               {"id": "a0", "role": "assistant", "content": "写到一半\n\n⏹️ Stopped.", "agent": {"status": "stopped", "steps": 1, "trace": [], "touched": [], "timeline": []}}]

    async def main():
        run = book.submit("alice", "book-1", request("继续", history=history))
        await settle(run)
        return run
    asyncio.run(main())
    last = provider.requests[0]["messages"][-1]["content"]
    assert "USER REQUEST:\n继续" in last and "The user stopped your previous turn before it finished" in last


def test_repeating_steps_are_nudged_then_paused_and_resume_continues(book, monkeypatch):
    same = {"text": "", "calls": [("c", "list_chapters", "{}")]}
    provider = Scripted([same] * 6 + ["完成。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        paused_status = run.status
        pause = dict(run.pause or {})
        assert book.resume(run)
        await settle(run)
        return run, paused_status, pause
    run, paused_status, pause = asyncio.run(main())
    # The loop told the model at the third identical step (in that step's results)…
    nudged = provider.requests[3]["messages"][-1]["content"]
    assert "<system-reminder>" in nudged and "the same call (list_chapters)" in nudged
    assert "<system-reminder>" not in provider.requests[2]["messages"][-1]["content"]
    # …and the engine paused at the sixth, with the last steps for the user.
    assert paused_status == "paused" and pause["reason"] == "repeating" and len(pause["steps"]) == 3
    assert run.status == "done" and run.record["steps"] == 7


def test_ask_user_pauses_the_run_and_the_answer_continues_it(book, monkeypatch):
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"删掉第二章？","options":["删 (Recommended)","留着"]}')]},
                         "好，留着。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request())
        await settle(run)
        status, pause = run.status, dict(run.pause or {})
        assert book.answer(run, "留着")
        await settle(run)
        return run, status, pause, events_of(queue)
    run, status, pause, events = asyncio.run(main())
    assert status == "paused" and pause["reason"] == "question" and pause["question"] == "删掉第二章？" and pause["options"] == ["删 (Recommended)", "留着"]
    assert run.status == "done"
    answered = provider.requests[1]["messages"]
    assert answered[-1] == {"role": "user", "content": "The user answered: 留着"}
    assert any(m.get("role") == "tool" and m.get("toolCallId") == "q1" for m in answered)
    assert any(e.get("kind") == "paused" and e["pause"]["reason"] == "question" for e in events if e.get("type") == "run")


def test_an_answer_carries_the_review_switch_into_the_paused_run(book, monkeypatch):
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]},
                         "<canvas><p>Rewritten.</p></canvas>", "Done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())  # started with review on
        await settle(run)
        assert run.status == "paused"
        assert book.answer(run, "Yes", review_edits=False)
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert content_of("doc-1") == "<p>Rewritten.</p>"
    assert run.request["reviewEdits"] is False


def test_a_resume_carries_the_review_switch(book, monkeypatch):
    run = server_run_store.Run.__new__(server_run_store.Run)
    run.request = {"reviewEdits": True}
    run.agent = None
    server_runs.RunEngine._set_review_edits(run, False)
    assert run.request["reviewEdits"] is False
    server_runs.RunEngine._set_review_edits(run, None)
    assert run.request["reviewEdits"] is False


def test_a_question_asked_before_a_restart_can_still_be_answered(book, monkeypatch):
    """2026-10-18: a deploy restarted the API three seconds after the run asked; every answer got 409."""
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"继续哪一章？","options":["第二章","第五章"]}')]},
                         "好，写第五章。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def first():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run.id, run.status
    run_id, status = asyncio.run(first())
    assert status == "paused"
    fresh = server_runs.RunEngine()
    monkeypatch.setattr(server_runs, "engine", fresh)

    async def second():
        await fresh.recover()
        run = fresh.get("alice", run_id)
        assert run is not None and run.status == "paused" and run.agent is None
        assert fresh.answer(run, "第五章")
        await settle(run)
        return run
    run = asyncio.run(second())
    assert run.status == "done", run.error
    answered = provider.requests[-1]["messages"]
    assert answered[-1] == {"role": "user", "content": "The user answered: 第五章"}
    assert any(m.get("role") == "tool" and m.get("toolCallId") == "q1" for m in answered)


def test_a_chapter_with_text_is_deleted_only_by_the_delete_button(book, monkeypatch):
    import server_documents

    def scripted():
        return Scripted([{"text": "", "calls": [("d1", "delete_chapter", '{"chapter":"2"}')]}, "好。\n<doc_status>unchanged</doc_status>"])

    async def main(answer, confirm):
        provider = scripted()
        monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
        run = book.submit("alice", "book-1", request())
        await settle(run)
        pause = dict(run.pause or {})
        assert book.answer(run, answer, confirm=confirm)
        await settle(run)
        return run, pause, provider
    # A typed answer keeps the chapter, whatever it says.
    run, pause, provider = asyncio.run(main("yes delete it", False))
    assert pause["reason"] == "question" and pause["confirm"]["documentId"] == "doc-2" and pause["confirm"]["chars"] == 3
    assert [d["id"] for d in server_documents.list_documents("alice", "book-1")] == ["doc-1", "doc-2"]
    assert '#2 "Chapter 2" was not deleted.' in provider.requests[1]["messages"][-1]["content"]
    # The Delete button deletes it, and the model is told.
    run, pause, provider = asyncio.run(main("删除 #2「Chapter 2」。", True))
    assert run.status == "done" and [d["id"] for d in server_documents.list_documents("alice", "book-1")] == ["doc-1"]
    assert '#2 "Chapter 2" was deleted, as the user confirmed.' in provider.requests[1]["messages"][-1]["content"]


def test_a_user_edit_during_the_run_is_reported_in_the_next_results(book, monkeypatch):
    provider = Scripted([{"text": "", "calls": [("c1", "read_chapter", '{"chapters":["2"],"format":"html"}')]},
                         {"text": "", "calls": [("c2", "grep", '{"pattern":"x"}')]}, "done.\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        while run.record.get("steps", 0) < 1:
            await asyncio.sleep(0.001)
        # The user saves chapter 2 while the second step runs.
        import server_documents
        server_documents.write_document("alice", "book-1", "doc-2", content="<p>two, edited by the user</p>", client_id="tab-9")
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done"
    third = provider.requests[2]["messages"][-1]["content"]
    assert "<system-reminder>" in third and 'The user changed #2 "Chapter 2"' in third


def test_a_run_survives_a_restart_at_its_last_completed_step(book, monkeypatch):
    provider = Scripted([{"text": "", "calls": [("c1", "read_chapter", '{"chapters":["2"]}')]}, "<canvas><p>after restart</p></canvas>", "done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request())
        # Let the first step finish, then "die" before the second completes.
        while run.record.get("steps", 0) < 1:
            await asyncio.sleep(0.001)
        run.task.cancel()
        try:
            await run.task
        except asyncio.CancelledError:
            pass
        assert run.status == "running"
        fresh = server_runs.RunEngine()
        monkeypatch.setattr(server_runs, "engine", fresh)
        await fresh.recover()
        revived = fresh.get("alice", run.id)
        await settle(revived)
        return revived
    revived = asyncio.run(main())
    assert revived.status == "done", revived.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>after restart</p>"
    assert revived.record["steps"] == 3 and revived.record["trace"][0].startswith("📖 read")
    # The resumed step's request carried the read's result under its call id.
    replayed = provider.requests[-2]["messages"]
    assert any(m.get("role") == "tool" and m.get("toolCallId") == "c1" for m in replayed)


def test_a_title_renamed_by_heading_still_resolves_after_a_restart(book, monkeypatch):
    provider = Scripted(["<canvas><h1>Chapter One: Dawn</h1><p>alpha</p></canvas>",
                         '<canvas chapter="Chapter 1"><h1>Chapter One: Dawn</h1><p>after restart</p></canvas>', "done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request(reviewEdits=False))
        while run.record.get("steps", 0) < 1:
            await asyncio.sleep(0.001)
        run.task.cancel()
        try:
            await run.task
        except asyncio.CancelledError:
            pass
        fresh = server_runs.RunEngine()
        monkeypatch.setattr(server_runs, "engine", fresh)
        await fresh.recover()
        revived = fresh.get("alice", run.id)
        await settle(revived)
        return revived
    revived = asyncio.run(main())
    assert revived.status == "done", revived.error
    assert content_of("doc-1") == "<h1>Chapter One: Dawn</h1><p>after restart</p>"
    titles = [d["title"] for d in server_documents.list_documents("alice", "book-1")]
    assert titles == ["Chapter One: Dawn", "Chapter 2"]


def test_endpoints_start_list_and_stop(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Scripted(["<canvas><p>via http</p></canvas>", "ok"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        res = client.post("/api/books/book-1/runs", json=request(), headers={"x-csrf-token": "tok-1", "x-client-id": "tab-1"})
        assert res.status_code == 200, res.text
        run_id = res.json()["run"]["id"]
        for _ in range(200):
            listed = client.get("/api/books/book-1/runs").json()
            if listed["runs"][0]["status"] == "done":
                break
            import time
            time.sleep(0.01)
        assert listed["runs"][0]["status"] == "done" and listed["runs"][0]["result"]["record"]["steps"] == 2
        assert client.get(f"/api/books/book-1/runs/{run_id}").json()["run"]["id"] == run_id
        assert client.post(f"/api/books/book-1/runs/{run_id}/stop", headers={"x-csrf-token": "tok-1"}).status_code == 200
        # Gone from memory (the TTL, a restart): the run alone is still read, with its result, from its row.
        server_runs.engine.runs.pop(run_id)
        alone = client.get(f"/api/books/book-1/runs/{run_id}")
        assert alone.status_code == 200 and alone.json()["run"]["status"] == "done"
        assert alone.json()["run"]["result"]["record"]["steps"] == 2
        assert client.get("/api/books/book-1/runs/run-missing").status_code == 404
        bad = client.post("/api/books/book-1/runs", json={"prompt": ""}, headers={"x-csrf-token": "tok-1"})
        assert bad.status_code == 400
    assert strip_diff_markup(content_of("doc-1")) == "<p>via http</p>"


def _wait_for(client, run_id: str, statuses) -> Dict[str, Any]:
    import time
    for _ in range(300):
        run = client.get(f"/api/books/book-1/runs/{run_id}").json()["run"]
        if run["status"] in statuses:
            return run
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} never reached {statuses}: {run['status']} {run.get('pause')}")


def test_http_a_run_with_review_off_writes_text_and_its_heading_titles_the_chapter(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Scripted(["<canvas><h1>Chapter One: Dawn</h1><p>via http</p></canvas>", "ok"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        res = client.post("/api/books/book-1/runs", json=request(reviewEdits=False), headers={"x-csrf-token": "tok-1", "x-client-id": "tab-1"})
        assert res.status_code == 200, res.text
        _wait_for(client, res.json()["run"]["id"], ("done",))
    assert content_of("doc-1") == "<h1>Chapter One: Dawn</h1><p>via http</p>"
    assert server_documents.list_documents("alice", "book-1")[0]["title"] == "Chapter One: Dawn"


def test_http_an_answer_and_a_resume_carry_the_review_switch(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]},
                         "<canvas><p>Rewritten.</p></canvas>", "Done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        run_id = client.post("/api/books/book-1/runs", json=request(), headers=headers).json()["run"]["id"]
        _wait_for(client, run_id, ("paused",))
        res = client.post(f"/api/books/book-1/runs/{run_id}/answer", json={"answer": "Yes", "reviewEdits": False}, headers=headers)
        assert res.status_code == 200, res.text
        _wait_for(client, run_id, ("done",))
        assert content_of("doc-1") == "<p>Rewritten.</p>"
        seen: List[Any] = []
        monkeypatch.setattr(server_runs.engine, "resume", lambda run, review_edits=None: seen.append(review_edits) or True)
        assert client.post(f"/api/books/book-1/runs/{run_id}/resume", json={"reviewEdits": False}, headers=headers).status_code == 200
        assert client.post(f"/api/books/book-1/runs/{run_id}/resume", headers=headers).status_code == 200
    assert seen == [False, None]


def test_http_a_resume_switch_reaches_the_run_and_its_next_write(book, monkeypatch):
    from fastapi.testclient import TestClient
    busy = {"raise": server_generation.ProviderError("xAI API error (503): busy", status=503)}
    provider = Scripted([busy] * 5 + ["<canvas><p>Resumed text.</p></canvas>", "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        run_id = client.post("/api/books/book-1/runs", json=request(), headers=headers).json()["run"]["id"]
        _wait_for(client, run_id, ("paused",))
        res = client.post(f"/api/books/book-1/runs/{run_id}/resume", json={"reviewEdits": False}, headers=headers)
        assert res.status_code == 200, res.text
        _wait_for(client, run_id, ("done",))
        assert server_runs.engine.get("alice", run_id).request["reviewEdits"] is False
    assert content_of("doc-1") == "<p>Resumed text.</p>"



def test_batch_reading_runs_at_low_effort_whatever_the_turn_uses(monkeypatch):
    """Live: a six-chapter read with a task, at the turn's high effort, thought 4.4 minutes before its notes."""
    class Owner:
        request = {"provider": "anthropic", "config": {"reasoningEffort": "high"}}
        book_id = "book-1"
        stop_event = asyncio.Event()

    efforts = []

    async def call(self, system, user, images=None):
        efforts.append(self.effort)
        return "笔记。"

    monkeypatch.setattr(server_run_ports._ModelCall, "__call__", call)
    out = asyncio.run(server_run_ports._AnalyzePort(Owner()).run("a task", [{"id": "d", "title": "T", "content": "<p>x</p>"}], lambda done, total: None))
    assert efforts == ["low"] and "笔记" in out["notes"]


def test_look_batches_run_at_low_effort_and_record_side_call_input_chars(monkeypatch):
    class Owner:
        request = {"provider": "ollama", "config": {"model": "local-vision-model", "reasoningEffort": "high"}}
        book_id = "book-1"
        username = "alice"
        id = "run-1"
        stop_event = asyncio.Event()
        side_jobs: set = set()

    seen = []

    async def fake_run_job(job, provider, config, messages):
        seen.append({"effort": config.get("reasoningEffort"), "input_chars": job.input_chars})
        job.status = "done"
        job.buffer = "P1: ok"

    monkeypatch.setattr(server_generation, "run_job", fake_run_job)
    out = asyncio.run(server_run_ports._AnalyzePort(Owner()).look(
        "describe", [{"label": "P1", "dataUrl": "data:image/jpeg;base64,QUJD"}], lambda done, total: None,
    ))
    assert out["lines"] == ["P1: ok"]
    assert seen[0]["effort"] == "low"
    assert seen[0]["input_chars"] > 0

    # _ConversationCall also populates job.input_chars for logging.
    seen.clear()
    summary = asyncio.run(server_run_ports._ConversationCall(Owner(), [])([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "summarize this"},
    ]))
    assert summary == "P1: ok"
    assert seen[0]["input_chars"] == len("sys") + len("summarize this")


def test_ollama_analyze_batch_chars_scales_with_discovered_window():
    from wc_text.chapter_index import analyze_batch_chars

    # Without prompt_tokens, legacy 20k fallback is preserved.
    assert analyze_batch_chars("ollama", 1.0) == 20_000
    # Small 16k window shrinks below 20k; large 96k window scales up; very large caps at 140k.
    assert analyze_batch_chars("ollama", 1.0, 16_384) == int(16_384 * 0.55)
    assert analyze_batch_chars("ollama", 1.0, 98_304) == int(98_304 * 0.55)
    assert analyze_batch_chars("ollama", 1.0, 500_000) == 140_000
    # Non-ollama providers keep their static table caps regardless of prompt_tokens.
    assert analyze_batch_chars("anthropic", 1.0, 1_000_000) == 120_000


def test_history_budget_and_prompt_limit_cap_output_reserve_at_half_window(book, monkeypatch):
    from wc_text.context_window import history_budget_chars

    # maxOutputTokens == contextTokens must not collapse history_budget_chars to MIN_HISTORY_CHARS (4000).
    budget = history_budget_chars({"contextTokens": 32_768, "maxOutputTokens": 32_768, "fixedTokens": 4_000, "cjkRatio": 1.0})
    assert budget == 32_768 - 16_384 - 4_000 - 3_277

    observed = {}
    base = Scripted(["ok"])

    async def spy(job, provider, config, messages):
        run = book.get("alice", job.meta["runId"])
        observed["prompt_token_limit"] = run.agent.prompt_token_limit
        return await base(job, provider, config, messages)

    monkeypatch.setattr(server_generation, "_dispatch_provider", spy)
    req = request("hello")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://198.51.100.1:8001/v1", "model": "local-m", "maxOutputTokens": 32_768}
    req["contextWindowTokens"] = 32_768

    async def main():
        run = book.submit("alice", "book-1", req)
        await settle(run)
        return run

    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert observed["prompt_token_limit"] == 16_384


def test_compaction_emits_progress_and_propagates_stop_cleanly(book, monkeypatch, caplog):
    import logging
    import server_events

    run_events = []
    q = server_events.hub.subscribe("alice", "book-1")
    started_summary = asyncio.Event()
    release_summary = asyncio.Event()

    async def slow_live_summary(self, messages):
        started_summary.set()
        await release_summary.wait()
        if self.run.stop_event.is_set():
            raise server_run_store.RunFailed("stopped")
        return "<summary>ok</summary>"

    async def slow_fallback_summary(self, system, user, images=None):
        started_summary.set()
        await release_summary.wait()
        if self.run.stop_event.is_set():
            raise server_run_store.RunFailed("stopped")
        return "<summary>ok</summary>"

    monkeypatch.setattr(server_run_ports._ConversationCall, "__call__", slow_live_summary)
    monkeypatch.setattr(server_run_ports._ModelCall, "__call__", slow_fallback_summary)
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(["should-not-run"]))

    # Long history forces plan_conversation_summary to trigger compaction on a small window.
    long_history = []
    for i in range(6):
        long_history.append({"id": f"u{i}", "role": "user", "content": "x" * 6_000})
        long_history.append({"id": f"a{i}", "role": "assistant", "content": "y" * 6_000})

    req = request("next")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://198.51.100.1:8001/v1", "model": "local-m", "maxOutputTokens": 8_192}
    req["contextWindowTokens"] = 16_384
    req["history"] = long_history

    async def main():
        run = book.submit("alice", "book-1", req)
        await asyncio.wait_for(started_summary.wait(), timeout=2.0)
        book.stop(run)
        release_summary.set()
        await settle(run)
        while not q.empty():
            ev = q.get_nowait()
            if ev.get("type") == "run":
                run_events.append(ev)
        server_events.hub.unsubscribe("alice", "book-1", q)
        return run

    with caplog.at_level(logging.WARNING, logger="web_canvas.context"):
        run = asyncio.run(main())
    assert run.status == "stopped"
    kinds = [ev["kind"] for ev in run_events]
    assert kinds[0] == "started" and kinds.count("started") == 1
    assert kinds.index("started") < kinds.index("progress")
    progress_lines = [ev.get("line") for ev in run_events if ev.get("kind") == "progress"]
    assert any(line and "Summarizing earlier conversation" in line for line in progress_lines)
    assert progress_lines[-1] is None
    assert "Conversation summary failed" not in caplog.text


def test_build_auto_wakes_managed_ollama_model_before_probing_capabilities(book, monkeypatch):
    import server_events
    import server_plugins

    order = []
    run_events = []
    q = server_events.hub.subscribe("alice", "book-1")

    monkeypatch.setattr(server_plugins, "is_configured", lambda: True)

    async def fake_wake(provider, config, *, on_wait=None, check_abort=None):
        order.append("wake")
        if on_wait is not None:
            on_wait(3)
        if check_abort is not None:
            check_abort()
        return {"id": "local-v", "status": "running"}

    async def fake_probe(provider, config):
        order.append("probe")
        return {"vision": True, "contextWindow": 98_304}

    monkeypatch.setattr(server_plugins, "ensure_started_for_config", fake_wake)
    monkeypatch.setattr(server_runs, "probe_local_model", fake_probe)
    observed = {}
    base = Scripted(["ok"])

    async def spy(job, provider, config, messages):
        run = book.get("alice", job.meta["runId"])
        observed["prompt_token_limit"] = run.agent.prompt_token_limit
        observed["has_vision"] = run.agent.ctx.vision is not None
        return await base(job, provider, config, messages)

    monkeypatch.setattr(server_generation, "_dispatch_provider", spy)

    req = request("hi")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://127.0.0.1:8001/v1", "model": "local-v", "maxOutputTokens": 8_192}

    async def main():
        run = book.submit("alice", "book-1", req)
        await settle(run)
        while not q.empty():
            ev = q.get_nowait()
            if ev.get("type") == "run":
                run_events.append(ev)
        server_events.hub.unsubscribe("alice", "book-1", q)
        return run

    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert order[:2] == ["wake", "probe"]
    assert observed == {"prompt_token_limit": 98_304 - 8_192, "has_vision": True}
    kinds = [ev["kind"] for ev in run_events]
    assert kinds[0] == "started" and kinds.count("started") == 1
    assert kinds.index("started") < kinds.index("progress")
    progress_lines = [ev.get("line") for ev in run_events if ev.get("kind") == "progress"]
    assert any(line and "Starting model — 3s so far" in line for line in progress_lines)
    assert progress_lines[-1] is None


def test_build_auto_wake_respects_stop_without_probing(book, monkeypatch):
    import server_plugins

    probed = []
    wake_started = asyncio.Event()
    wake_release = asyncio.Event()

    monkeypatch.setattr(server_plugins, "is_configured", lambda: True)

    async def fake_wake(provider, config, *, on_wait=None, check_abort=None):
        wake_started.set()
        await wake_release.wait()
        if check_abort is not None:
            check_abort()
        return {"id": "local-v", "status": "running"}

    async def fake_probe(provider, config):
        probed.append(True)
        return {"vision": True, "contextWindow": 98_304}

    monkeypatch.setattr(server_plugins, "ensure_started_for_config", fake_wake)
    monkeypatch.setattr(server_runs, "probe_local_model", fake_probe)
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(["never"]))

    req = request("hi")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://127.0.0.1:8001/v1", "model": "local-v"}

    async def main():
        run = book.submit("alice", "book-1", req)
        await asyncio.wait_for(wake_started.wait(), timeout=2.0)
        book.stop(run)
        wake_release.set()
        await settle(run)
        return run

    run = asyncio.run(main())
    assert run.status == "stopped"
    assert probed == []


def test_a_stop_during_batch_reading_is_reported_as_stopped(monkeypatch):
    """Live: Stop pressed while read with a task ran its first batch showed "(failed)" in the trace."""
    class Owner:
        request = {"provider": "anthropic", "config": {}}
        book_id = "book-1"
        stop_event = asyncio.Event()

    async def stopped_mid_call(self, system, user, images=None):
        Owner.stop_event.set()
        raise server_run_store.RunFailed("stopped")

    monkeypatch.setattr(server_run_ports._ModelCall, "__call__", stopped_mid_call)
    port = server_run_ports._AnalyzePort(Owner())
    out = asyncio.run(port.run("a task", [{"id": "d", "title": "T", "content": "<p>x</p>"}], lambda done, total: None))
    assert out["stopped"] is True and "failed" not in out
    Owner.stop_event = asyncio.Event()
    looked = asyncio.run(port.look("a task", [{"label": "P1", "dataUrl": "data:image/png;base64,AA=="}], lambda done, total: None))
    assert looked["stopped"] is True


def test_the_summary_call_is_a_side_job_stop_reaches(monkeypatch):
    """A summary may wait minutes for a deployment waking from zero: Stop must be able to abort it."""
    class Owner:
        request = {"provider": "fireworks", "config": {"model": "m"}}
        book_id = "book-1"
        username = "u"
        id = "run-1"
        stop_event = asyncio.Event()
        side_jobs: set = set()

    seen = []

    async def run_job(job, provider, config, messages):
        seen.append(job in Owner.side_jobs)
        job.status = "done"
        job.buffer = "summary"

    monkeypatch.setattr(server_generation, "run_job", run_job)
    assert asyncio.run(server_run_ports._ConversationCall(Owner(), [])([{"role": "user", "content": "q"}])) == "summary"
    assert seen == [True] and not Owner.side_jobs
    Owner.stop_event.set()
    with pytest.raises(server_run_store.RunFailed):
        asyncio.run(server_run_ports._ConversationCall(Owner(), [])([{"role": "user", "content": "q"}]))
    assert seen == [True]


# ── deleting a book takes its runs ────────────────────────────────────────────

def _run_rows(username: str, book_id: str) -> List[str]:
    conn = server_db.get_db()
    try:
        return [r["id"] for r in conn.execute("SELECT id FROM runs WHERE username = ? AND book_id = ? ORDER BY created_at", (username, book_id))]
    finally:
        conn.close()


def _hold_rows(username: str, book_id: str) -> List[int]:
    conn = server_db.get_db()
    try:
        return [r["queue_held"] for r in conn.execute("SELECT queue_held FROM run_books WHERE username = ? AND book_id = ?", (username, book_id))]
    finally:
        conn.close()


ASK = {"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]}


def test_deleting_a_book_takes_its_finished_paused_queued_and_running_runs(book, monkeypatch):
    provider = Scripted(["好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        finished = book.submit("alice", "book-1", request("A"))
        await settle(finished)
        provider.gate = asyncio.Event()
        running = book.submit("alice", "book-1", request("C"))
        queued = book.submit("alice", "book-1", request("D"))
        await asyncio.sleep(0.01)
        paused = server_run_store.Run("run-paused", "alice", "book-1", request("B"))
        paused.status = "paused"
        paused.pause = {"reason": "question", "question": "Rewrite it?", "options": ["Yes", "No"]}
        paused.persist()
        book.runs[paused.id] = paused
        # Another book of the same user, and another user's book of the same id: neither is touched.
        elsewhere = book.submit("alice", "book-2", request("E"))
        await settle(elsewhere)
        other = server_run_store.Run("run-bob", "bob", "book-1", request("F"))
        other.persist()
        book.runs[other.id] = other
        book.set_queue_held("bob", "book-1", True)
        mine = [finished, paused, running, queued]
        assert [r.status for r in mine] == ["done", "paused", "running", "queued"]
        assert len(_run_rows("alice", "book-1")) == 4
        await book.delete_book("alice", "book-1")
        # Gone from the engine, every task ended, no row left; a late write of one of them writes nothing.
        assert book.listed("alice", "book-1") == [] and all(book.get("alice", r.id) is None for r in mine)
        assert all(r.task is None or r.task.done() for r in mine)
        assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []
        assert (running.status, queued.status, paused.status) == ("stopped", "stopped", "stopped")
        running.persist()
        paused.persist_progress()
        assert _run_rows("alice", "book-1") == [] and _hold_rows("alice", "book-1") == []
        assert not book.queue_is_held("alice", "book-1")
        assert _run_rows("alice", "book-2") == [elsewhere.id] and book.get("alice", elsewhere.id) is elsewhere
        assert _run_rows("bob", "book-1") == ["run-bob"] and _hold_rows("bob", "book-1") == [1]
        assert book.get("bob", "run-bob").status == "queued" and book.queue_is_held("bob", "book-1")
        # A book made again under the id starts clean: its first request runs at once and is the only one.
        provider.gate = None
        again = book.submit("alice", "book-1", request("G"))
        assert again.status == "running"
        await settle(again)
        return again
    again = asyncio.run(main())
    assert again.status == "done", again.error
    assert [r.id for r in book.listed("alice", "book-1")] == [again.id] and _run_rows("alice", "book-1") == [again.id]
    # The stopped run wrote nothing to the chapter.
    assert content_of("doc-1") == "<p>alpha</p>"


def test_deleting_a_book_cancels_a_run_that_does_not_stop_in_time(book, monkeypatch):
    provider = Scripted([])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "DELETE_STOP_WAIT_S", 0.05)

    async def main():
        provider.gate = asyncio.Event()
        running = book.submit("alice", "book-1", request("C"))
        await asyncio.sleep(0.01)
        # A run whose stop goes unheard.
        monkeypatch.setattr(book, "stop", lambda run: None)
        await book.delete_book("alice", "book-1")
        # Ended by the delete itself, its model call aborted, not left for the loop's shutdown.
        assert running.task.done() and running.job is None
        return running
    running = asyncio.run(main())
    assert running.task.cancelled() and running.status == "running"
    assert book.listed("alice", "book-1") == [] and _run_rows("alice", "book-1") == []
    running.persist()
    assert _run_rows("alice", "book-1") == []


def test_http_deleting_a_book_stops_its_run_and_a_book_made_again_under_the_id_starts_clean(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Blocking([])
    provider.blocked = True
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        first = client.post("/api/books/book-1/runs", json=request("A"), headers=headers).json()["run"]["id"]
        second = client.post("/api/books/book-1/runs", json=request("B"), headers=headers).json()["run"]["id"]
        assert client.post(f"/api/books/book-1/runs/{first}/stop", headers=headers).json()["queueHeld"] is True
        res = client.delete("/api/books/book-1", headers=headers)
        assert res.status_code == 200 and res.json() == {"success": True}
        assert server_runs.engine.listed("alice", "book-1") == [] and _run_rows("alice", "book-1") == []
        assert _hold_rows("alice", "book-1") == []
        assert client.get(f"/api/books/book-1/runs/{first}").status_code == 404
        assert client.get(f"/api/books/book-1/runs/{second}").status_code == 404
        provider.blocked = False
        made = client.post("/api/books", headers=headers, json={"id": "book-1", "title": "My Book",
                                                                 "documents": [{"id": "doc-1", "title": "Chapter 1", "content": "<p>alpha</p>"}]})
        assert made.status_code == 200, made.text
        listed = client.get("/api/books/book-1/runs").json()
        assert listed == {"runs": [], "queueHeld": False}
        again = client.post("/api/books/book-1/runs", json=request("C"), headers=headers).json()
        assert again["run"]["status"] == "running" and again["queueHeld"] is False
        assert _wait_for(client, again["run"]["id"], ("done",))["status"] == "done"


def test_submitting_a_new_turn_stops_earlier_paused_runs_in_the_same_book(book, monkeypatch):
    provider = Scripted([ASK, "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        req1 = {**request("First"), "userMessageId": "u-1", "assistantMessageId": "a-1"}
        paused = book.submit("alice", "book-1", req1)
        await settle(paused)
        assert paused.status == "paused"

        # A paused run in another book must stay paused.
        other = server_run_store.Run("run-other-book", "alice", "book-2", {**request("Other"), "assistantMessageId": "a-other"})
        other.status = "paused"
        other.pause = {"reason": "step_failed", "message": "503"}
        other.persist()
        book.runs[other.id] = other

        req2 = {**request("Second"), "userMessageId": "u-2", "assistantMessageId": "a-2"}
        next_run = book.submit("alice", "book-1", req2)
        await settle(next_run)
        return paused, next_run, other

    paused, next_run, other = asyncio.run(main())
    assert paused.status == "stopped" and paused.pause is None and paused.snapshot is None
    assert next_run.status == "done"
    assert other.status == "paused"
    conn = server_db.get_db()
    try:
        row = conn.execute("SELECT status, pause, snapshot FROM runs WHERE id = ?", (paused.id,)).fetchone()
        assert row["status"] == "stopped" and row["pause"] is None and row["snapshot"] is None
        msg = conn.execute("SELECT content FROM messages WHERE username = 'alice' AND book_id = 'book-1' AND id = 'a-1'").fetchone()
        assert msg is not None and "Stopped while paused" in msg["content"]
    finally:
        conn.close()


def test_submitting_a_new_turn_silently_drops_paused_run_whose_bubble_was_already_removed(book, monkeypatch):
    provider = Scripted([ASK, "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        req1 = {**request("Old"), "userMessageId": "u-old", "assistantMessageId": "a-old"}
        paused = book.submit("alice", "book-1", req1)
        await settle(paused)
        assert paused.status == "paused"

        conn = server_db.get_db()
        try:
            conn.execute("DELETE FROM messages WHERE username = 'alice' AND book_id = 'book-1'")
            conn.commit()
        finally:
            conn.close()

        queue = server_events.hub.subscribe("alice", "book-1")
        try:
            req2 = {**request("Fresh"), "userMessageId": "u-new", "assistantMessageId": "a-new"}
            next_run = book.submit("alice", "book-1", req2)
            await settle(next_run)
            events = events_of(queue)
        finally:
            server_events.hub.unsubscribe("alice", "book-1", queue)
        return paused, next_run, events

    paused, next_run, events = asyncio.run(main())
    assert paused.status == "stopped" and next_run.status == "done"
    assert book.get("alice", paused.id) is None
    assert not any(e.get("type") == "run" and e.get("runId") == paused.id and e.get("kind") == "finished" for e in events)
    conn = server_db.get_db()
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM messages WHERE username = 'alice' AND book_id = 'book-1'").fetchall()]
        assert "a-old" not in ids and "u-old" not in ids and "a-new" in ids
    finally:
        conn.close()


def test_clearing_chat_stops_orphaned_paused_runs_silently_and_keeps_live_paused_run_on_normal_save(book, monkeypatch):
    from fastapi.testclient import TestClient
    provider = Scripted([ASK])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        req = {**request("Ask"), "userMessageId": "u-pause", "assistantMessageId": "a-pause"}
        run_id = client.post("/api/books/book-1/runs", json=req, headers=headers).json()["run"]["id"]
        _wait_for(client, run_id, ("paused",))

        # A normal autosave that still includes the paused run's assistant bubble leaves it paused.
        keep_res = client.put("/api/books/book-1", headers=headers, json={
            "messages": [
                {"id": "u-pause", "role": "user", "content": "Ask", "timestamp": "2026-10-18T00:00:00Z"},
                {"id": "a-pause", "role": "assistant", "content": "Thinking...", "timestamp": "2026-10-18T00:00:00Z"},
            ],
        })
        assert keep_res.status_code == 200
        assert any(r["id"] == run_id and r["status"] == "paused" for r in client.get("/api/books/book-1/runs").json()["runs"])

        # Clear Chat replaces messages with only a welcome bubble: the paused run stops silently,
        # emits no `finished` event, leaves GET /runs empty, and writes no ghost message back.
        queue = server_events.hub.subscribe("alice", "book-1")
        try:
            clear_res = client.put("/api/books/book-1", headers=headers, json={
                "messages": [{"id": "welcome-1", "role": "assistant", "content": "Hello", "timestamp": "2026-10-18T00:01:00Z"}],
            })
            assert clear_res.status_code == 200
            events = events_of(queue)
        finally:
            server_events.hub.unsubscribe("alice", "book-1", queue)

        assert not any(e.get("type") == "run" and e.get("runId") == run_id and e.get("kind") == "finished" for e in events)
        assert client.get("/api/books/book-1/runs").json()["runs"] == []
        saved = client.get("/api/books/book-1").json()["messages"]
        assert [m["id"] for m in saved] == ["welcome-1"]

        conn = server_db.get_db()
        try:
            row = conn.execute("SELECT status, pause, snapshot FROM runs WHERE id = ?", (run_id,)).fetchone()
            assert row["status"] == "stopped" and row["pause"] is None and row["snapshot"] is None
        finally:
            conn.close()


def test_clearing_chat_does_not_launch_queued_runs_behind_a_paused_run(book, monkeypatch):
    provider = Scripted([ASK, "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        r1 = book.submit("alice", "book-1", {**request("First"), "userMessageId": "u-1", "assistantMessageId": "a-1"})
        await settle(r1)
        assert r1.status == "paused"
        r2 = server_run_store.Run("run-queued-2", "alice", "book-1", {**request("Queued"), "userMessageId": "u-2", "assistantMessageId": "a-2"})
        r2.status = "queued"
        r2.persist()
        book.runs[r2.id] = r2
        calls_before = len(provider.requests)
        stopped = book.stop_paused("alice", "book-1", keep_message_ids={"welcome-1"}, silent=True, advance=False)
        await asyncio.sleep(0.02)
        return r1, r2, stopped, calls_before, len(provider.requests)

    r1, r2, stopped, calls_before, calls_after = asyncio.run(main())
    assert stopped == 1 and r1.status == "stopped"
    assert r2.status == "queued" and calls_after == calls_before


def test_stop_paused_unloaded_fallback_scrubs_secrets_and_handles_missing_runs_table(book):
    # Persist two paused runs with sealed keys & history, then simulate an unloaded engine.
    r_drop = server_run_store.Run(
        "run-unloaded-drop", "alice", "book-1",
        {**request("Drop"), "assistantMessageId": "a-drop", "history": [{"role": "user", "content": "old"}]},
    )
    r_drop.status = "paused"
    r_drop.pause = {"reason": "step_failed", "message": "503"}
    r_drop.persist()

    r_keep = server_run_store.Run(
        "run-unloaded-keep", "alice", "book-1",
        {**request("Keep"), "assistantMessageId": "a-keep", "history": [{"role": "user", "content": "keep"}]},
    )
    r_keep.status = "paused"
    r_keep.pause = {"reason": "question", "question": "Continue?", "options": ["Yes"]}
    r_keep.persist()

    book.runs.clear()
    book._loaded = False

    stopped = book.stop_paused("alice", "book-1", keep_message_ids={"a-keep"}, silent=True, advance=False)
    assert stopped == 1

    conn = server_db.get_db()
    try:
        dropped = conn.execute("SELECT status, pause, snapshot, request FROM runs WHERE id = 'run-unloaded-drop'").fetchone()
        kept = conn.execute("SELECT status, pause FROM runs WHERE id = 'run-unloaded-keep'").fetchone()
        assert dropped["status"] == "stopped" and dropped["pause"] is None and dropped["snapshot"] is None
        dropped_req = json.loads(dropped["request"])
        assert "history" not in dropped_req
        assert "apiKey" not in dropped_req.get("config", {}) and "apiKeySealed" not in dropped_req.get("config", {})
        assert kept["status"] == "paused" and kept["pause"] is not None

        # Missing `runs` table (e.g. DB initialized without ensure_tables) is a safe no-op.
        conn.execute("DROP TABLE runs")
        conn.commit()
    finally:
        conn.close()

    assert book.stop_paused("alice", "book-1", keep_message_ids=set(), silent=True, advance=False) == 0


def test_inline_base64_images_in_active_chapter_do_not_collapse_history_budget():
    big_b64 = "A" * 400_000
    docs = [{"id": "doc-1", "title": "Chapter 1", "content": f'<p>Hello world.</p><p><img src="data:image/jpeg;base64,{big_b64}"></p>'}]
    history = [
        {"id": f"u-{i}", "role": "user", "content": f"Turn {i} " + ("x" * 600)}
        if i % 2 == 0 else
        {"id": f"a-{i}", "role": "assistant", "content": f"Reply {i} " + ("y" * 600)}
        for i in range(10)
    ]
    summarize_calls = []

    async def fake_summarize(messages):
        summarize_calls.append(messages)
        return "<summary>bad</summary>"

    state = {"ledger": {"entries": []}, "seen": {}, "turn": 0}
    assembled = asyncio.run(server_context.assemble_request(
        provider="ollama", config={"model": "local-model", "maxOutputTokens": 16_384},
        prompt_text="Next", images=None, history=history, documents=docs, active_document_id="doc-1",
        selected_text="", custom_instructions=None, context_window_tokens=98_304, state=state,
        image_registry=[], attachments=[], stored_summary=None, summarize=None, transcripts={},
        turn="a-next", summarize_live=fake_summarize,
    ))
    assert summarize_calls == []
    assert assembled["chatSummary"] is None


def test_active_chapter_is_not_resent_after_model_edit_or_selection_but_resends_on_user_edit(book, monkeypatch):
    from wc_text.dynamic_context import diff_tail_parts
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>Opening line.</p><p>Second paragraph.</p>")
    edit_call = {"text": "", "calls": [("e1", "edit_document", json.dumps({
        "chapter": "1",
        "edits": [{"search": "Opening line.", "replace": "Revised opening line."}],
    }))]}
    provider = Scripted([edit_call, "Done.", "Noted.", "Expanded.", "Seen user edit."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    def req_tools(prompt, **over):
        base = request(prompt, **over)
        base["config"] = {**base["config"], "documentProtocol": "tools"}
        return base

    async def main():
        # Turn 1: sends full chapter once, model edits it.
        r1 = book.submit("alice", "book-1", req_tools("Revise opening", userMessageId="u-1", assistantMessageId="a-1"))
        await settle(r1)
        assert r1.status == "done", r1.error
        assert "Revised opening" in content_of("doc-1")

        # Turn 2 (no user edit): active chapter matches model's edits — must NOT resend full chapter.
        hist2 = [
            {"id": "u-1", "role": "user", "content": "Revise opening"},
            {"id": "a-1", "role": "assistant", "content": "Done."},
        ]
        r2 = book.submit("alice", "book-1", req_tools("How is the pacing?", history=hist2, userMessageId="u-2", assistantMessageId="a-2"))
        await settle(r2)
        assert r2.status == "done", r2.error

        # Turn 3 (selection on same chapter, no user edit): still must NOT resend full chapter.
        hist3 = [*hist2, {"id": "u-2", "role": "user", "content": "How is the pacing?"}, {"id": "a-2", "role": "assistant", "content": "Noted."}]
        r3 = book.submit("alice", "book-1", req_tools(
            "Expand this", history=hist3, selectedText="Second paragraph.",
            userMessageId="u-3", assistantMessageId="a-3",
        ))
        await settle(r3)
        assert r3.status == "done", r3.error

        # User edits the chapter before Turn 4 — accepted hash changes, so full chapter MUST be sent fresh.
        server_content.save_document_content("alice", "book-1", "doc-1", "<p>User changed this line.</p><p>Second paragraph.</p>")
        hist4 = [*hist3, {"id": "u-3", "role": "user", "content": "Expand this"}, {"id": "a-3", "role": "assistant", "content": "Expanded."}]
        r4 = book.submit("alice", "book-1", req_tools("Check my edit", history=hist4, userMessageId="u-4", assistantMessageId="a-4"))
        await settle(r4)
        assert r4.status == "done", r4.error

    asyncio.run(main())

    # Turn 1 initial request carried the full chapter.
    turn1_user = provider.requests[0]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" in turn1_user and "Opening line." in turn1_user

    # Turn 2 (requests[2], after Turn 1's 2 steps) folded active chapter to 1 line.
    turn2_user = provider.requests[2]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" not in turn2_user
    assert "matches your edits from an earlier turn" in turn2_user

    # Turn 3 (requests[3], with selectedText) carried selection + 1-line active notice, NOT full chapter.
    turn3_user = provider.requests[3]["messages"][-1]["content"]
    assert "CURRENT SELECTED TEXT" in turn3_user and "Second paragraph." in turn3_user
    assert "CURRENT ACTIVE DOCUMENT CONTENT" not in turn3_user
    assert "matches your edits from an earlier turn" in turn3_user

    # Turn 4 (requests[4], after user edit) sent full chapter again with the user's new text.
    turn4_user = provider.requests[4]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" in turn4_user and "User changed this line." in turn4_user

    # If baseTurn is compacted out of `present`, diff_tail_parts must re-send the full chapter.
    out = diff_tail_parts(
        {"index": "", "attachments": "", "active": {"id": "doc-1", "number": 1, "title": "Chapter 1", "hash": "h2"}},
        {"active": {"id": "doc-1", "hash": "h2", "turn": "a-2", "baseTurn": "a-1", "edited": True}},
        ["a-2"],
        "a-3",
    )
    assert out["active"] is None and out["sent"]["active"] == {"id": "doc-1", "hash": "h2", "turn": "a-3"}


def test_mid_run_user_edit_and_opaque_writes_still_resend_active_chapter_next_turn(book, monkeypatch):
    server_content.save_document_content("alice", "book-1", "doc-1", "<p>Start text.</p><p>Keep me.</p>")
    server_content.save_document_content("alice", "book-1", "doc-2", "<p>Copied from chapter two.</p>")

    # 1. Mid-run user edit absorbed by _reminders() into ports.watched must still force Turn 2 resend.
    edit_call = {"text": "", "calls": [("e1", "edit_document", json.dumps({
        "chapter": "1",
        "edits": [{"search": "Start text.", "replace": "Model text."}],
    }))]}
    list_call = {"text": "", "calls": [("l1", "list", "{}")]}

    class _ConcurrentEditProvider(Scripted):
        async def __call__(self, job, provider, config, messages):
            if len(self.requests) == 1:
                # Simulate user editing doc-1 while step 2 runs (bumping revision in DB so _reminders() absorbs it into watched).
                conn = server_db.get_db()
                try:
                    server_content.save_document_content("alice", "book-1", "doc-1", "<p>User mid-run override.</p><p>Keep me.</p>")
                    conn.execute("UPDATE documents SET revision = revision + 1 WHERE username = 'alice' AND book_id = 'book-1' AND id = 'doc-1'")
                    conn.commit()
                finally:
                    conn.close()
            return await super().__call__(job, provider, config, messages)

    provider = _ConcurrentEditProvider([edit_call, list_call, "Finished step 3.", "Saw override."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    def req_tools(prompt, **over):
        base = request(prompt, **over)
        base["config"] = {**base["config"], "documentProtocol": "tools"}
        return base

    async def run_concurrent():
        r1 = book.submit("alice", "book-1", req_tools("Edit then list", userMessageId="u-c1", assistantMessageId="a-c1"))
        await settle(r1)
        assert r1.status == "done", r1.error
        hist2 = [{"id": "u-c1", "role": "user", "content": "Edit then list"}, {"id": "a-c1", "role": "assistant", "content": "Finished step 3."}]
        r2 = book.submit("alice", "book-1", req_tools("Continue", history=hist2, userMessageId="u-c2", assistantMessageId="a-c2"))
        await settle(r2)
        assert r2.status == "done", r2.error

    asyncio.run(run_concurrent())
    # Confirm _reminders() actually fired between step 2 and step 3 (advancing ports.watched).
    assert any("<system-reminder>" in str(m.get("content") or "") for m in provider.requests[2]["messages"])
    turn2_user = provider.requests[-1]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" in turn2_user and "User mid-run override." in turn2_user

    # 2. Cross-chapter copy_paragraphs into active chapter (opaque write) must force Turn 2 resend.
    copy_call = {"text": "", "calls": [("cp1", "copy_paragraphs", json.dumps({
        "from_chapter": "2", "paragraphs": "1", "starts_with": "Copied",
        "to_chapter": "1", "move": False,
    }))]}
    provider2 = Scripted([copy_call, "Copied.", "Read copied."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider2)

    async def run_copy():
        r1 = book.submit("alice", "book-1", req_tools("Copy p1", reviewEdits=False, userMessageId="u-p1", assistantMessageId="a-p1"))
        await settle(r1)
        assert r1.status == "done", r1.error
        hist2 = [{"id": "u-p1", "role": "user", "content": "Copy p1"}, {"id": "a-p1", "role": "assistant", "content": "Copied."}]
        r2 = book.submit("alice", "book-1", req_tools("Review", history=hist2, userMessageId="u-p2", assistantMessageId="a-p2"))
        await settle(r2)
        assert r2.status == "done", r2.error

    asyncio.run(run_copy())
    copy_turn2 = provider2.requests[-1]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" in copy_turn2 and "Copied from chapter two." in copy_turn2

    # 3. update_document followed by polish_chapter (opaque write masked by _RANK) must force Turn 2 resend.
    rewrite_call = {"text": "", "calls": [("w1", "update_document", json.dumps({
        "chapter": "1", "html": "<p>Draft line one.</p><p>Draft line two.</p>",
    }))]}
    polish_call = {"text": "", "calls": [("pol1", "polish_chapter", json.dumps({"chapter": "1"}))]}
    provider3 = Scripted([rewrite_call, polish_call, "<p>Polished line one.</p><p>Polished line two.</p>", "Polished.", "Seen polish."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider3)

    async def run_polish():
        base1 = req_tools("Rewrite and polish", reviewEdits=False, userMessageId="u-pol1", assistantMessageId="a-pol1")
        base1["config"] = {**base1["config"], "polishModel": "grok-4.6-polish"}
        r1 = book.submit("alice", "book-1", base1)
        await settle(r1)
        assert r1.status == "done", r1.error
        assert "Polished line one." in content_of("doc-1")
        hist2 = [{"id": "u-pol1", "role": "user", "content": "Rewrite and polish"}, {"id": "a-pol1", "role": "assistant", "content": "Polished."}]
        base2 = req_tools("Inspect polished", history=hist2, userMessageId="u-pol2", assistantMessageId="a-pol2")
        base2["config"] = {**base2["config"], "polishModel": "grok-4.6-polish"}
        r2 = book.submit("alice", "book-1", base2)
        await settle(r2)
        assert r2.status == "done", r2.error

    asyncio.run(run_polish())
    polish_turn2 = provider3.requests[-1]["messages"][-1]["content"]
    assert "CURRENT ACTIVE DOCUMENT CONTENT" in polish_turn2 and "Polished line one." in polish_turn2
