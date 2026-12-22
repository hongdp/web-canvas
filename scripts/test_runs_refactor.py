"""The run engine's bookkeeping around a step (server_runs): how often a native
tool call is previewed while it streams, what a finished run keeps in memory,
and what each step writes to the `runs` row."""
import asyncio
import json
from typing import Any, Dict, List

import server_db
import server_events
import server_generation
import server_runs
from test_runs import Scripted, book, content_of, events_of, request, settle  # noqa: F401 — `book` is a fixture
from wc_text.diff import strip_diff_markup


class Streamed(Scripted):
    """A reply's tool calls as the events a provider sends: `events` are (index, id, name, text)
    argument deltas in order, `replay` the provider's final arguments for a call, as (index, arguments)."""

    async def __call__(self, job, provider, config, messages):
        reply = self.replies[0] if self.replies and isinstance(self.replies[0], dict) else {}
        for index, call_id, name, text in reply.get("events", []):
            job.note_tool_call(index, call_id, name, text)
        for index, arguments in reply.get("replay", []):
            job.replace_tool_call_arguments(index, arguments)
        return await super().__call__(job, provider, config, messages)


def _run_events(events: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    return [e for e in events if e.get("type") == "run" and e["kind"] == kind]


def _run_to_the_end(book, prompt="写第一章", **over):  # noqa: F811
    async def main():
        queue = server_events.hub.subscribe("alice", "book-1")
        run = book.submit("alice", "book-1", request(prompt, **over))
        await settle(run)
        return run, events_of(queue)
    return asyncio.run(main())


# ── a native tool call's live preview ─────────────────────────────────────────

def test_a_call_opened_by_a_name_only_event_is_previewed_when_its_arguments_arrive(book, monkeypatch):  # noqa: F811
    """As two of the providers' readers send a call: the name first, with no arguments, then the whole call in one delta."""
    args = json.dumps({"html": "<p>新的正文。</p>"}, ensure_ascii=False)
    provider = Streamed([{"text": "", "events": [(0, "c1", "update_document", ""), (0, None, None, args)]}, "写完了。"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    # However long the gap allowed between two previews: the first one with arguments always runs.
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    previews = [e for e in _run_events(events, "preview") if e.get("html")]
    assert [e["html"] for e in previews] == ["<p>新的正文。</p>"] and previews[0]["documentId"] == "doc-1"
    assert strip_diff_markup(content_of("doc-1")) == "<p>新的正文。</p>"


def test_a_chunk_before_the_html_key_does_not_start_the_clock(book, monkeypatch):  # noqa: F811
    """As Chat Completions readers send a call: `{"` (or the chapter first), then the rest. The chunk that
    opens no html string paints nothing, so the next one is still the call's first preview."""
    args = json.dumps({"html": "<p>alpha beta</p>"})
    provider = Streamed([{"text": "", "events": [(0, "c1", "update_document", ""), (0, None, None, args[:2]), (0, None, None, args[2:])]}, "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    assert _writing_lines(events) == ['✍️ #1 "Chapter 1" … 10 chars']
    assert [e["html"] for e in _run_events(events, "preview") if e.get("html")] == ["<p>alpha beta</p>"]
    assert strip_diff_markup(content_of("doc-1")) == "<p>alpha beta</p>"


def test_a_selection_chunk_before_the_html_key_does_not_start_the_clock(book, monkeypatch):  # noqa: F811
    args = json.dumps({"html": "<p>alpha beta</p>"})
    provider = Streamed([{"text": "", "events": [(0, "c1", "replace_selection", ""), (0, None, None, args[:2]), (0, None, None, args[2:])]}, "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book, selectedText="alpha")
    assert run.status == "done", run.error
    assert [line for line in (e.get("line") for e in _run_events(events, "progress")) if line and "the selection" in line] == [
        "✍️ the selection … 10 chars"]


def _in_pieces(text: str, size: int) -> List[str]:
    return [text[i:i + size] for i in range(0, len(text), size)]


def _writing_lines(events: List[Dict[str, Any]]) -> List[str]:
    return [e["line"] for e in _run_events(events, "progress") if e.get("line") and "chars" in e["line"]]


def test_a_call_streamed_in_small_deltas_is_previewed_once_per_interval_and_written_whole(book, monkeypatch):  # noqa: F811
    html = "<p>" + "新的正文。" * 40 + "</p>"
    args = json.dumps({"html": html}, ensure_ascii=False)
    # The first delta with arguments opens the "html" string; the rest arrive seven characters at a time.
    pieces = [args[:12], *_in_pieces(args[12:], 7)]
    deltas = [(0, "c1", "update_document", "")] + [(0, None, None, piece) for piece in pieces]
    provider = Streamed([{"text": "", "events": deltas}, "写完了。"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    # One preview, for the first delta that carried arguments. The rest fell inside the interval.
    assert len(pieces) > 30 and len(_writing_lines(events)) == 1
    assert strip_diff_markup(content_of("doc-1")) == html
    # The step's write ended the preview: the tab converges on the store.
    last = _run_events(events, "preview")[-1]
    assert (last["documentId"], last["html"], last.get("settled")) == ("doc-1", None, True)


def test_with_no_interval_every_delta_of_a_call_is_previewed(book, monkeypatch):  # noqa: F811
    html = "<p>" + "新的正文。" * 40 + "</p>"
    pieces = _in_pieces(json.dumps({"html": html}, ensure_ascii=False), 7)
    provider = Streamed([{"text": "", "events": [(0, "c1", "update_document", "")] + [(0, None, None, p) for p in pieces]}, "写完了。"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 0.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    # Every delta from the one that opens the "html" string on.
    opening = next(i for i in range(len(pieces)) if '"html": "' in "".join(pieces[: i + 1]))
    assert len(_writing_lines(events)) == len(pieces) - opening
    assert strip_diff_markup(content_of("doc-1")) == html


def test_the_final_arguments_of_a_call_are_previewed_inside_the_interval(book, monkeypatch):  # noqa: F811
    first = json.dumps({"html": "<p>alpha beta</p>"})
    final = json.dumps({"html": "<p>alpha beta gamma delta</p>"})
    provider = Streamed([{"text": "", "events": [(0, "c1", "update_document", first)], "replay": [(0, final)]}, "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    assert _writing_lines(events) == ['✍️ #1 "Chapter 1" … 10 chars', '✍️ #1 "Chapter 1" … 22 chars']
    assert strip_diff_markup(content_of("doc-1")) == "<p>alpha beta gamma delta</p>"


def test_each_call_of_a_reply_is_previewed_on_its_own_clock(book, monkeypatch):  # noqa: F811
    one = json.dumps({"chapter": "1", "html": "<p>alpha beta</p>"})
    two = json.dumps({"chapter": "2", "html": "<p>gamma</p>"})
    provider = Streamed([{"text": "", "events": [(0, "c1", "update_document", one), (1, "c2", "update_document", two)]}, "Done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    monkeypatch.setattr(server_runs, "TOOL_PREVIEW_THROTTLE_S", 3600.0)
    run, events = _run_to_the_end(book)
    assert run.status == "done", run.error
    assert _writing_lines(events) == ['✍️ #1 "Chapter 1" … 10 chars', '✍️ #2 "Chapter 2" … 5 chars']
    assert strip_diff_markup(content_of("doc-1")) == "<p>alpha beta</p>"


# ── what a finished run keeps ─────────────────────────────────────────────────

def test_a_finished_run_lets_go_of_the_book_and_is_still_listed_and_followed_by_the_next_turn(book, monkeypatch):  # noqa: F811
    import gc
    import weakref
    provider = Scripted(["<canvas><p>one</p></canvas>\n<doc_status>updated</doc_status>", "第一轮写完了。", "好的。\n<doc_status>unchanged</doc_status>"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        provider.gate = asyncio.Event()
        first = book.submit("alice", "book-1", request("A"))
        while first.ports is None or first.agent is None:
            await asyncio.sleep(0.001)
        held = (weakref.ref(first.ports), weakref.ref(first.agent))
        provider.gate.set()
        await settle(first)
        assert first.status == "done", first.error
        assert first.ports is None and first.agent is None
        gc.collect()
        assert held[0]() is None and held[1]() is None, "the run's copy of the book and its messages are freed"
        # Everything a tab asks of a finished run answers from the run itself.
        assert first.summary()["status"] == "done" and first.detail()["result"]["record"]["steps"] == 2
        assert [r.id for r in book.listed("alice", "book-1")] == [first.id] and book.active("alice", "book-1") == []
        assert book.get("alice", first.id) is first
        # …and nothing that would continue it does anything.
        assert not book.resume(first) and not book.answer(first, "yes") and not book.steer(first, "more") and not book.remove(first)
        book.stop(first)
        book.set_view(first, "doc-2")
        assert first.status == "done" and not book.queue_is_held("alice", "book-1")
        second = book.submit("alice", "book-1", request("B", history=[
            {"id": "u-A", "role": "user", "content": "A"}, {"id": "a-A", "role": "assistant", "content": "第一轮写完了。"}]))
        await settle(second)
        return first, second
    first, second = asyncio.run(main())
    assert second.status == "done", second.error
    assert second.ports is None and second.agent is None
    assert strip_diff_markup(content_of("doc-1")) == "<p>one</p>"
    # The second turn replayed the first from its stored transcript.
    assert provider.requests[2]["messages"][: len(provider.requests[1]["messages"])] == provider.requests[1]["messages"]


def test_a_stopped_a_failed_and_a_removed_run_let_go_too(book, monkeypatch):  # noqa: F811
    refused = {"raise": server_generation.ProviderError("xAI API error (401): bad key", status=401)}
    ask = {"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]}
    provider = Scripted([refused, "<canvas><p>never</p></canvas>", ask])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        failed = book.submit("alice", "book-1", request("A"))
        await settle(failed)
        provider.gate = asyncio.Event()
        stopped = book.submit("alice", "book-1", request("B"))
        await asyncio.sleep(0.01)
        book.stop(stopped)
        await settle(stopped)
        provider.gate = None
        book.set_queue_held("alice", "book-1", False)
        paused = book.submit("alice", "book-1", request("C"))
        await settle(paused)
        assert paused.status == "paused" and paused.ports is not None and paused.agent is not None
        assert book.remove(paused)
        return failed, stopped, paused
    failed, stopped, paused = asyncio.run(main())
    assert (failed.status, stopped.status, paused.status) == ("error", "stopped", "stopped")
    for run in (failed, stopped, paused):
        assert run.ports is None and run.agent is None
        assert run.summary()["status"] == run.status and run.result["content"]
    assert "bad key" in failed.result["content"] and "Stopped" in stopped.result["content"] and "Removed" in paused.result["content"]


def test_http_a_finished_run_is_listed_and_read_with_its_result(book, monkeypatch):  # noqa: F811
    import api_server
    from fastapi.testclient import TestClient
    from test_runs import _wait_for
    provider = Scripted(["<canvas><p>via http</p></canvas>", "ok", "ok"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    with TestClient(api_server.app) as client:
        client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
        headers = {"x-csrf-token": "tok-1", "x-client-id": "tab-1"}
        run_id = client.post("/api/books/book-1/runs", json=request("A"), headers=headers).json()["run"]["id"]
        _wait_for(client, run_id, ("done",))
        run = server_runs.engine.get("alice", run_id)
        assert run.ports is None and run.agent is None
        listed = client.get("/api/books/book-1/runs").json()["runs"]
        assert [r["id"] for r in listed] == [run_id] and listed[0]["result"]["record"]["steps"] == 2
        alone = client.get(f"/api/books/book-1/runs/{run_id}").json()["run"]
        assert alone["status"] == "done" and alone["result"]["content"] == listed[0]["result"]["content"]
        assert client.post(f"/api/books/book-1/runs/{run_id}/resume", headers=headers).status_code == 409
        assert client.post(f"/api/books/book-1/runs/{run_id}/answer", json={"answer": "yes"}, headers=headers).status_code == 409
        assert client.post(f"/api/books/book-1/runs/{run_id}/steer", json={"text": "more"}, headers=headers).status_code == 409
        assert client.post(f"/api/books/book-1/runs/{run_id}/view", json={"documentId": "doc-2"}, headers=headers).status_code == 200
        assert client.post(f"/api/books/book-1/runs/{run_id}/stop", headers=headers).status_code == 200
        assert client.delete(f"/api/books/book-1/runs/{run_id}", headers=headers).status_code == 409
        next_id = client.post("/api/books/book-1/runs", json=request("B"), headers=headers).json()["run"]["id"]
        assert _wait_for(client, next_id, ("done",))["status"] == "done"


# ── what a step writes to the run's row ───────────────────────────────────────

def _run_row(run_id: str) -> Dict[str, Any]:
    conn = server_db.get_db()
    try:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    return dict(row)


def _rows_at_each_step(engine, monkeypatch, die_after: int = 0) -> List[Dict[str, Any]]:
    """The run's row as each finished step left it (read when the step's event goes out). With
    `die_after`, the run's task is cancelled right there, as a process that dies after that step."""
    rows: List[Dict[str, Any]] = []
    publish = engine.publish

    def spy(run, kind, payload):
        publish(run, kind, payload)
        if kind == "step":
            rows.append(_run_row(run.id))
            if die_after and len(rows) == die_after:
                raise asyncio.CancelledError()
    monkeypatch.setattr(engine, "publish", spy)
    return rows


async def _dead(run) -> None:
    try:
        await run.task
    except asyncio.CancelledError:
        pass


async def _restarted(monkeypatch, run_id: str):
    fresh = server_runs.RunEngine()
    monkeypatch.setattr(server_runs, "engine", fresh)
    await fresh.recover()
    return fresh, fresh.get("alice", run_id)


THREE_STEPS = [{"text": "", "calls": [("c1", "read", '{"chapters":["2"]}')]}, {"text": "", "calls": [("c2", "grep", '{"pattern":"two"}')]},
               "<canvas><p>after restart</p></canvas>", "done."]


def test_a_step_updates_the_runs_progress_and_leaves_the_stored_request_as_it_was(book, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(list(THREE_STEPS), by_step=True))
    rows = _rows_at_each_step(book, monkeypatch)

    async def main():
        run = book.submit("alice", "book-1", request())
        launched = _run_row(run.id)
        await settle(run)
        return run, launched
    run, launched = asyncio.run(main())
    assert run.status == "done", run.error
    # The three steps that acted; the reply that ended the turn goes straight to the finished row.
    assert [json.loads(r["snapshot"])["stepsTaken"] for r in rows] == [1, 2, 3]
    assert [json.loads(r["record"])["steps"] for r in rows] == [1, 2, 3]
    assert all(r["status"] == "running" and r["pause"] is None and r["error"] is None and r["result"] is None for r in rows)
    assert [r["updated_at"] for r in rows] == sorted(r["updated_at"] for r in rows) and rows[0]["updated_at"] >= launched["updated_at"]
    # The first step after the build writes the request (the build completed it); the later ones do not write
    # it again. A key sealed anew never gives the same token twice, so equal text is a request left alone.
    sealed = [json.loads(r["request"])["config"]["apiKeySealed"] for r in rows]
    assert sealed[0] != json.loads(launched["request"])["config"]["apiKeySealed"]
    assert rows[1]["request"] == rows[0]["request"] and rows[2]["request"] == rows[0]["request"]
    assert all("apiKey" not in json.loads(r["request"])["config"] for r in rows)
    # Finished: the full row again, its key dropped.
    done = _run_row(run.id)
    assert done["status"] == "done" and done["snapshot"] is None and "apiKeySealed" not in json.loads(done["request"])["config"]


def test_a_run_restarted_after_two_steps_resumes_from_the_row_those_steps_left(book, monkeypatch):  # noqa: F811
    provider = Scripted(list(THREE_STEPS), by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    rows = _rows_at_each_step(book, monkeypatch, die_after=2)

    async def main():
        run = book.submit("alice", "book-1", request())
        await _dead(run)
        assert run.status == "running" and len(rows) == 2 and len(provider.requests) == 2
        fresh, revived = await _restarted(monkeypatch, run.id)
        assert revived is not run and revived.snapshot["stepsTaken"] == 2 and revived.request["config"]["apiKey"] == "k"
        await settle(revived)
        return revived
    revived = asyncio.run(main())
    assert revived.status == "done", revived.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>after restart</p>"
    assert revived.record["steps"] == 4 and revived.record["trace"][0].startswith("📖 read")
    # The third step was sent once, after the restart, with both earlier steps' results under their call ids.
    assert len(provider.requests) == 4
    third = provider.requests[2]["messages"]
    assert [m["toolCallId"] for m in third if m.get("role") == "tool"] == ["c1", "c2"]
    assert third[: len(provider.requests[1]["messages"])] == provider.requests[1]["messages"]
    assert provider.requests[2]["config"]["apiKey"] == "k"


class GatedAt(Scripted):
    """Scripted by step, holding the call of each step in `gates` until its event is set."""

    def __init__(self, replies, gates: Dict[int, asyncio.Event]) -> None:
        super().__init__(replies, by_step=True)
        self.gates = gates
        self.held: List[int] = []

    async def __call__(self, job, provider, config, messages):
        step = (job.meta or {}).get("step") or 0
        if step in self.gates:
            self.held.append(step)
            await self.gates[step].wait()
        return await super().__call__(job, provider, config, messages)


async def _steer_while_held(engine, provider: GatedAt, run, step: int, text: str) -> Dict[str, Any]:
    """Send `text` to the run while its call of `step` is in flight; the row as the steer left it."""
    while step not in provider.held:
        await asyncio.sleep(0.001)
    assert engine.steer(run, text, "u-steer")
    row = _run_row(run.id)
    provider.gates[step].set()
    return row


def test_a_steer_is_kept_in_the_row_and_leaves_the_stored_request_as_it_was(book, monkeypatch):  # noqa: F811
    rows = _rows_at_each_step(book, monkeypatch)

    async def main():
        provider = GatedAt(list(THREE_STEPS), {1: asyncio.Event()})
        monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
        run = book.submit("alice", "book-1", request())
        steered = await _steer_while_held(book, provider, run, 1, "标题改成《初雪》")
        assert len(rows) == 1
        await settle(run)
        return provider, steered, run
    provider, steered, run = asyncio.run(main())
    snapshot = json.loads(steered["snapshot"])
    assert snapshot["pendingSteers"] == ["标题改成《初雪》"] and snapshot["pendingSteerIds"] == ["u-steer"] and snapshot["stepsTaken"] == 1
    assert steered["request"] == rows[0]["request"] and steered["updated_at"] >= rows[0]["updated_at"]
    assert steered["record"] == rows[0]["record"] and steered["status"] == "running"
    assert run.status == "done", run.error
    assert provider.requests[2]["messages"][-1]["content"].endswith("USER MESSAGE:\n标题改成《初雪》")


def test_the_stored_request_holds_what_the_build_added_after_the_first_step(book, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(list(THREE_STEPS), by_step=True))
    rows = _rows_at_each_step(book, monkeypatch)

    async def main():
        run = book.submit("alice", "book-1", request())
        launched = _run_row(run.id)
        await settle(run)
        return run, launched
    run, launched = asyncio.run(main())
    assert run.status == "done", run.error
    # With the agent tools on there is no label to show, and the request says so from the first step on.
    assert "attachmentsText" not in json.loads(launched["request"])
    assert [json.loads(r["request"])["attachmentsText"] for r in rows] == ["", "", ""]


def _label_request() -> Dict[str, Any]:
    """A turn with the agent tools off: the chapter its prompt names rides along, and the bubble says so."""
    req = request("照着 Chapter 2 写")
    return {**req, "config": {**req["config"], "agentTools": False}}


LABEL = "[Attached Context: Chapter 2 (auto)]"
#: With the tools off a write ends the turn; a message sent meanwhile keeps it going, so its step is recorded.
LABEL_TURN = ["<canvas><p>one</p></canvas>\n<doc_status>updated</doc_status>", "ok\n<doc_status>unchanged</doc_status>"]


def test_the_stored_request_carries_the_attachments_label_after_the_first_step(book, monkeypatch):  # noqa: F811
    rows = _rows_at_each_step(book, monkeypatch)

    async def main():
        provider = GatedAt(list(LABEL_TURN), {0: asyncio.Event()})
        monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
        run = book.submit("alice", "book-1", _label_request())
        launched = _run_row(run.id)
        steered = await _steer_while_held(book, provider, run, 0, "and a title")
        await settle(run)
        return run, launched, steered
    run, launched, steered = asyncio.run(main())
    assert run.status == "done", run.error
    assert "attachmentsText" not in json.loads(launched["request"])
    assert json.loads(steered["request"])["attachmentsText"] == LABEL
    assert len(rows) == 1 and rows[0]["request"] == steered["request"]
    assert run.result["content"].startswith(LABEL)


def test_a_restart_whose_rebuild_fails_still_ends_the_bubble_with_its_label(book, monkeypatch):  # noqa: F811
    from test_runs import message_row
    _rows_at_each_step(book, monkeypatch, die_after=1)

    async def main():
        provider = GatedAt(list(LABEL_TURN), {0: asyncio.Event()})
        monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
        run = book.submit("alice", "book-1", _label_request())
        await _steer_while_held(book, provider, run, 0, "and a title")
        await _dead(run)
        assert run.status == "running"
        # The book lost its chapters while the process was down: the rebuilt run cannot start.
        conn = server_db.get_db()
        try:
            conn.execute("DELETE FROM documents WHERE username = 'alice' AND book_id = 'book-1'")
            conn.commit()
        finally:
            conn.close()
        fresh, revived = await _restarted(monkeypatch, run.id)
        await settle(revived)
        return revived
    revived = asyncio.run(main())
    assert revived.status == "error" and revived.error == "The book has no chapters."
    assert message_row("a-照着 Chapter 2 写")["content"] == f"{LABEL}\n\n⚠️ Error during stream: The book has no chapters."


def test_a_review_switch_carried_by_an_answer_is_written_to_the_stored_request(book, monkeypatch):  # noqa: F811
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]},
                         "<canvas><p>Rewritten.</p></canvas>", "Done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    rows = _rows_at_each_step(book, monkeypatch)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        paused = _run_row(run.id)
        assert book.answer(run, "Yes", review_edits=False)
        answered = _run_row(run.id)
        await settle(run)
        return run, paused, answered
    run, paused, answered = asyncio.run(main())
    assert run.status == "done", run.error
    assert paused["status"] == "paused" and json.loads(paused["request"]).get("reviewEdits", True) is True
    assert answered["status"] == "running" and json.loads(answered["request"])["reviewEdits"] is False
    # The steps after the answer leave that request in place.
    assert len(rows) == 1 and rows[0]["request"] == answered["request"]
    assert content_of("doc-1") == "<p>Rewritten.</p>"


def test_each_step_leaves_the_bubble_and_the_run_with_the_same_record(book, monkeypatch):  # noqa: F811
    from test_runs import message_row
    monkeypatch.setattr(server_generation, "_dispatch_provider", Scripted(list(THREE_STEPS), by_step=True))
    bubbles: List[Dict[str, Any]] = []
    rows = _rows_at_each_step(book, monkeypatch)
    publish = book.publish

    def spy(run, kind, payload):
        publish(run, kind, payload)
        if kind == "step":
            bubbles.append(dict(message_row("a-写第一章")))
    monkeypatch.setattr(book, "publish", spy)

    async def main():
        run = book.submit("alice", "book-1", request())
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert len(bubbles) == 3
    for row, bubble in zip(rows, bubbles):
        record = json.loads(bubble["agent"])
        assert bubble["content"] == "Thinking..."
        assert record.pop("run") == {"id": run.id, "status": "running"}
        assert record == json.loads(row["record"])


# ── what a finished run's row keeps ───────────────────────────────────────────

EARLIER = [{"id": "u-A", "role": "user", "content": "A"}, {"id": "a-A", "role": "assistant", "content": "第一轮写完了。"}]
PICTURE = "data:image/png;base64,AAAA"


def test_a_finished_row_keeps_no_conversation_and_reads_back_as_before(book, monkeypatch):  # noqa: F811
    provider = Scripted(["<canvas><p>new</p></canvas>", "done."])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        provider.gate = asyncio.Event()
        run = book.submit("alice", "book-1", request("B", history=list(EARLIER), images=[PICTURE], selectedText="alpha"))
        await asyncio.sleep(0.01)
        live = json.loads(_run_row(run.id)["request"])
        provider.gate.set()
        await settle(run)
        return run, live
    run, live = asyncio.run(main())
    assert run.status == "done", run.error
    # While it can continue, the row holds what a rebuild reads.
    assert live["history"] == EARLIER and live["images"] == [PICTURE]
    done = json.loads(_run_row(run.id)["request"])
    assert "history" not in done and "images" not in done
    assert (done["prompt"], done["userMessageId"], done["assistantMessageId"], done["selectedText"], done["clientId"]) == (
        "B", "u-B", "a-B", "alpha", "tab-1")
    # The run in memory keeps its request; read back from its row (gone from memory), it answers as before.
    assert run.request["history"] == EARLIER and run.request["images"] == [PICTURE]
    stored = server_runs._stored_run("alice", run.id)
    assert stored.summary() | {"result": stored.result} == json.loads(json.dumps(run.summary() | {"result": run.result}, ensure_ascii=False))


def test_a_paused_row_keeps_the_conversation_and_resumes_from_it_after_a_restart(book, monkeypatch):  # noqa: F811
    provider = Scripted([{"text": "", "calls": [("q1", "ask_user", '{"question":"Rewrite it?","options":["Yes","No"]}')]},
                         "<canvas><p>Rewritten.</p></canvas>", "Done."], by_step=True)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request("B", history=list(EARLIER), images=[PICTURE]))
        await settle(run)
        assert run.status == "paused"
        paused = json.loads(_run_row(run.id)["request"])
        fresh, revived = await _restarted(monkeypatch, run.id)
        assert revived is not run and fresh.answer(revived, "Yes")
        await settle(revived)
        return revived, paused
    revived, paused = asyncio.run(main())
    assert paused["history"] == EARLIER and paused["images"] == [PICTURE]
    assert revived.status == "done", revived.error
    assert strip_diff_markup(content_of("doc-1")) == "<p>Rewritten.</p>"
    # The rebuilt run sent the earlier turn and the picture the row kept.
    after = json.dumps(provider.requests[-1]["messages"], ensure_ascii=False)
    assert "第一轮写完了。" in after and PICTURE in after
    done = json.loads(_run_row(revived.id)["request"])
    assert "history" not in done and "images" not in done
