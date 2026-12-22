"""view_images (2026-10-18): the agent looks at a chapter's pictures — the tool on a fake book,
the four wire formats carrying a result's images, and the compaction weighing them."""
import asyncio

from test_agent import FakeBook, run_tool
from wc_agent.tools.view_images import (VIEW_PER_CALL, VIEW_PER_RUN, chapter_images, probe_local_model, reset_vision_cache_for_tests,
                                        supports_vision, supports_vision_for_config, view_images_tool)
from wc_providers.anthropic import build_anthropic_request
from wc_providers.gemini import build_gemini_request
from wc_providers.openai_compat import build_openai_request
from wc_providers.responses import build_responses_request
from wc_text.run_compaction import IMAGE_TOKENS, plan_elisions, prompt_tokens

PHOTO = "data:image/jpeg;base64,QUJD"


class FakeVision:
    def __init__(self, fail=()):
        self.asked = []
        self.fail = set(fail)

    async def view(self, srcs):
        self.asked.append(list(srcs))
        return [{"error": "HTTP 404"} if s in self.fail else {"dataUrl": f"data:image/jpeg;base64,{s[-1]}"} for s in srcs]


def _book(n_images=3, fail=()):
    body = "<h1>第一章</h1><p>她推开门。</p>" + "".join(f'<p><img src="https://pics.example/{i}"></p><p>第{i}段。</p>' for i in range(1, n_images + 1))
    fake = FakeBook(body)
    fake.ctx.vision = FakeVision(fail)
    return fake


def test_chapter_images_are_numbered_with_the_paragraph_a_read_shows():
    html = '<p>a</p><p><img src="x1"></p><p>b <img src=\'x2\'></p><p><ins class="diff-addition" data-diff-id="d">new</ins></p>'
    assert [{k: i[k] for k in ("n", "paragraph", "src")} for i in chapter_images(html)] == [{"n": 1, "paragraph": 2, "src": "x1"}, {"n": 2, "paragraph": 3, "src": "x2"}]
    assert chapter_images(html)[1]["tag"] == '<img src="x2">'  # as the paragraph split re-spells it


def test_viewing_sends_the_pictures_on_the_result_in_order():
    fake = _book(3)
    out = run_tool(view_images_tool, {}, fake.ctx)
    assert out["ok"] and out["images"] == ["data:image/jpeg;base64,1", "data:image/jpeg;base64,2", "data:image/jpeg;base64,3"]
    assert "has 3 images" in out["content"] and "[Image 2] = image 2 of 3, in ¶5" in out["content"]
    assert out["trace"] == '🖼️ viewed 3 images of #1 "Chapter 1" (#1, #2, #3)'


def test_pictures_are_chosen_by_paragraph_or_by_number_and_failures_are_named():
    fake = _book(4, fail=("https://pics.example/3",))
    out = run_tool(view_images_tool, {"paragraphs": "5-7"}, fake.ctx)
    assert fake.ctx.vision.asked[-1] == ["https://pics.example/2", "https://pics.example/3"]
    assert len(out["images"]) == 1 and "image 3 (¶7, token " in out["content"] and "not shown — HTTP 404" in out["content"]
    out = run_tool(view_images_tool, {"images": [4]}, fake.ctx)
    assert fake.ctx.vision.asked[-1] == ["https://pics.example/4"]
    out = run_tool(view_images_tool, {"images": [9]}, fake.ctx)
    assert out["ok"] is False and "there is no image 9" in out["content"]
    out = run_tool(view_images_tool, {"paragraphs": "1-2"}, fake.ctx)
    assert out["ok"] is False and "Its images are in ¶3, ¶5, ¶7, ¶9" in out["content"]


def test_a_call_and_a_turn_are_capped():
    fake = _book(VIEW_PER_CALL + 2)
    out = run_tool(view_images_tool, {}, fake.ctx)
    assert len(out["images"]) == VIEW_PER_CALL and "2 more of those are not shown" in out["content"]
    fake.ctx.run.images_viewed = VIEW_PER_RUN
    out = run_tool(view_images_tool, {"images": [7]}, fake.ctx)
    assert out["ok"] is False and "image limit" in out["trace"]


def test_a_chapter_without_pictures_says_so_and_the_tool_needs_a_vision_model():
    fake = FakeBook("<p>只有文字。</p>")
    assert not view_images_tool.is_available(fake.ctx)
    fake.ctx.vision = FakeVision()
    assert view_images_tool.is_available(fake.ctx)
    assert run_tool(view_images_tool, {}, fake.ctx)["content"] == '#1 "Chapter 1" has no images.'
    assert supports_vision("anthropic", "claude-opus-5-5") and supports_vision("grok", "grok-4.6")
    assert not supports_vision("ollama", "qwen3:14b") and not supports_vision("moonshot", "kimi-k3")


# ── the wire formats ─────────────────────────────────────────────────────────

CALL = {"role": "assistant", "content": "", "toolCalls": [{"id": "c1", "name": "view_images", "argumentsText": "{}"}]}
RESULT = {"role": "tool", "toolCallId": "c1", "name": "view_images", "content": "Shown below", "images": [PHOTO]}
TURN = [{"role": "system", "content": "sys"}, {"role": "user", "content": "看图"}, CALL, RESULT, {"role": "user", "content": "next"}]


def test_anthropic_puts_the_pictures_inside_the_tool_result():
    _, _, body = build_anthropic_request({"apiKey": "k", "model": "claude-sonnet-5-5"}, TURN)
    block = body["messages"][2]["content"][0]
    assert block["type"] == "tool_result" and block["content"][0] == {"type": "text", "text": "Shown below"}
    assert block["content"][2] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}


def test_responses_follow_the_outputs_with_a_user_message_of_pictures():
    _, _, body = build_responses_request({"apiKey": "k", "model": "grok-4.6", "baseUrl": "https://api.x.ai/v1"}, TURN)
    kinds = [i.get("type") or i.get("role") for i in body["input"]]
    assert kinds == ["system", "user", "function_call", "function_call_output", "user", "user"]
    assert body["input"][4]["content"][1] == {"type": "input_image", "image_url": PHOTO}


def test_gemini_puts_the_pictures_after_the_function_responses():
    _, _, body = build_gemini_request({"apiKey": "k", "model": "gemini-4-argon", "baseUrl": "https://g"}, TURN)
    parts = body["contents"][2]["parts"]
    assert "functionResponse" in parts[0] and parts[2] == {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}}


def test_chat_completions_follow_the_tool_messages_with_a_user_message_of_pictures():
    _, _, body = build_openai_request({"apiKey": "k", "model": "m", "baseUrl": "https://x"}, TURN, "openai")
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user", "user"]
    assert body["messages"][4]["content"][1] == {"type": "image_url", "image_url": {"url": PHOTO}}


def test_compaction_weighs_pictures_and_drops_them_with_an_elided_result():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}, CALL, RESULT, CALL, {**RESULT, "toolCallId": "c2"}]
    assert prompt_tokens(messages) >= 2 * IMAGE_TOKENS
    plan = plan_elisions(messages, [{"index": 3, "trace": "viewed"}], 2_000, 5)
    assert plan["elided"] == ["viewed"] and "images" not in plan["messages"][3]
    assert plan["messages"][5]["images"] == [PHOTO]


# ── through the run engine: tokens to copy a picture, and numbers that hold across turns ──

import json  # noqa: E402
import re  # noqa: E402

import server_content  # noqa: E402
import server_context  # noqa: E402
import server_generation  # noqa: E402
import server_web  # noqa: E402
from test_runs import Scripted, book, content_of, request, settle  # noqa: E402,F401
from wc_text.diff_resolution import resolve_diff_markup_in_html  # noqa: E402

A = '<img src="https://pics.example/a.jpg">'
B = '<img src="https://pics.example/b.jpg">'
C = '<img src="https://pics.example/c.jpg">'


class Capturing(Scripted):
    """Keeps every tool result the model was sent."""

    def __init__(self, replies):
        super().__init__(replies)
        self.results = []

    async def __call__(self, job, provider, config, messages):
        self.results = [m for m in messages if m.get("role") == "tool"]
        return await super().__call__(job, provider, config, messages)


def _fake_view(monkeypatch):
    async def view(username, srcs):
        return [{"dataUrl": "data:image/jpeg;base64,QUJD"} for _ in srcs]
    monkeypatch.setattr(server_web, "view_images", view)


def _run(engine, replies, monkeypatch, prompt="看图"):
    provider = Capturing(replies)
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = engine.submit("alice", "book-1", request(prompt))
        await settle(run)
        return run
    return asyncio.run(main()), provider


def test_a_viewed_picture_is_copied_into_another_chapter_by_its_token_and_reject_takes_it_out(book, monkeypatch):
    _fake_view(monkeypatch)
    server_content.save_document_content("alice", "book-1", "doc-1", f"<p>开头。</p><p>{A}</p>")
    view = {"text": "", "calls": [("v1", "view_images", json.dumps({"chapter": "1"}))]}
    read = {"text": "", "calls": [("r1", "read", json.dumps({"chapters": ["2"]}))]}
    write = {"text": "", "calls": [("w1", "update_document", json.dumps(
        {"chapter": "2", "html": "<p>扩写。</p><p>{{IMAGE_PLACEHOLDER_0}}</p>"}, ensure_ascii=False))]}
    run, provider = _run(book, [view, read, write, "好了。"], monkeypatch)
    assert run.status == "done", run.error
    shown = provider.results[0]
    assert shown["images"] == ["data:image/jpeg;base64,QUJD"] and "its token: {{IMAGE_PLACEHOLDER_0}}" in shown["content"]
    stored = content_of("doc-2")
    assert A in stored and '<ins class="diff-addition"' in stored
    assert A not in resolve_diff_markup_in_html(stored, "reject")
    assert A in content_of("doc-1")  # a copy: the original stays


def test_a_picture_keeps_its_number_when_the_book_gains_one_before_it(book, monkeypatch):
    """Numbers per run followed the order images were met: a new first picture renumbered every other one."""
    _fake_view(monkeypatch)
    server_content.save_document_content("alice", "book-1", "doc-1", f"<p>{A}</p>")
    server_content.save_document_content("alice", "book-1", "doc-2", f"<p>{B}</p>")
    view = lambda ch: {"text": "", "calls": [("v", "view_images", json.dumps({"chapter": ch}))]}  # noqa: E731
    run, provider = _run(book, [view("2"), "好。"], monkeypatch, "一")
    assert "its token: {{IMAGE_PLACEHOLDER_1}}" in provider.results[0]["content"]
    server_content.save_document_content("alice", "book-1", "doc-1", f"<p>{C}</p><p>{A}</p>")
    run, provider = _run(book, [view("1"), "好。"], monkeypatch, "二")
    content = provider.results[-1]["content"]   # the first turn's result is replayed ahead of it
    assert "image 1 of 2, in ¶1 — its token: {{IMAGE_PLACEHOLDER_2}}" in content   # C, new: the next number
    assert "image 2 of 2, in ¶2 — its token: {{IMAGE_PLACEHOLDER_0}}" in content   # A, as before
    assert len(server_context.load_image_numbers("alice", "book-1")) == 3


def test_a_number_whose_picture_left_the_book_keeps_its_slot():
    keys = [server_context.image_key(A), server_context.image_key(B)]
    registry = server_context.stable_image_registry(keys, [{"content": f"<p>{B}</p><p>{C}</p>"}])
    assert [e["tag"] for e in registry] == ["", B, C]
    assert server_context.registry_keys(registry, keys) == [keys[0], keys[1], server_context.image_key(C)]


def test_a_re_spelled_tag_is_the_picture_the_book_already_numbered(book, monkeypatch):
    _fake_view(monkeypatch)
    server_content.save_document_content("alice", "book-1", "doc-1", "<p><img src='https://pics.example/a.jpg' alt=\"x\"></p>")
    run, provider = _run(book, [{"text": "", "calls": [("v", "view_images", json.dumps({}))]}, "好。"], monkeypatch)
    assert "its token: {{IMAGE_PLACEHOLDER_0}}" in provider.results[-1]["content"]
    assert len(server_context.load_image_numbers("alice", "book-1")) == 1


def test_a_full_size_picture_is_not_written_back_as_its_thumbnail(book, monkeypatch):
    """2026-10-25: a small thumbnail of a picture sits in an earlier chapter, the full-size picture in a later one;
    keyed by src, the full picture's token restored to the thumbnail and a rewrite shrank every picture."""
    thumb = '<img src="https://pics.example/a.jpg" style="width: 60px; height: 60px; object-fit: cover;">'
    server_content.save_document_content("alice", "book-1", "doc-1", f"<h2>Index</h2><div>{thumb}</div>")
    server_content.save_document_content("alice", "book-1", "doc-2", f"<p>正文。</p><p>{A}</p>")
    read = {"text": "", "calls": [("r1", "read", json.dumps({"chapters": ["2"], "format": "html"}))]}
    run, provider = _run(book, [read, "好。"], monkeypatch)
    shown = provider.results[-1]["content"]
    token = re.search(r"\{\{IMAGE_PLACEHOLDER_(\d+)\}\}", shown).group(0)
    write = {"text": "", "calls": [("w1", "update_document", json.dumps({"chapter": "2", "html": f"<p>改写。</p><p>{token}</p>"}, ensure_ascii=False))]}
    run, provider = _run(book, [read, write, "好。"], monkeypatch, "改写")
    assert run.status == "done", run.error
    stored = content_of("doc-2")
    assert A in stored and "60px" not in stored


# ── local ollama / llama.cpp vision capability probing ───────────────────────

import httpx  # noqa: E402
import pytest  # noqa: E402
from wc_agent.tools import view_images as view_images_mod  # noqa: E402


class _FakeStreamResponse:
    def __init__(self, status_code, chunks, delay_s=0.0):
        self.status_code = status_code
        self._chunks = chunks
        self._delay_s = delay_s

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield chunk


class _FakeAsyncClient:
    """Drop-in replacement for httpx.AsyncClient that records kwargs and serves scripted streaming responses."""

    def __init__(self, routes, recorded_kwargs, calls):
        self._routes = routes
        self._recorded_kwargs = recorded_kwargs
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, json=None, **kwargs):
        self._calls.append((method, url, json))
        handler = self._routes.get((method, url))
        outcome = handler(json) if callable(handler) else handler
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, _FakeStreamResponse):
            return outcome
        if outcome is None:
            return _FakeStreamResponse(404, [])
        status, body = outcome
        raw = json_mod.dumps(body).encode("utf-8") if body is not None else b""
        return _FakeStreamResponse(status, [raw])


json_mod = json


def _patch_probe_client(monkeypatch, routes):
    recorded_kwargs = []
    calls = []

    def factory(**kwargs):
        recorded_kwargs.append(kwargs)
        return _FakeAsyncClient(routes, recorded_kwargs, calls)

    monkeypatch.setattr(view_images_mod.httpx, "AsyncClient", factory)
    return recorded_kwargs, calls


def test_local_vision_probe_detects_llama_cpp_modalities_and_capabilities(monkeypatch):
    reset_vision_cache_for_tests()
    url = "http://127.0.0.1:8001/v1"
    routes = {
        ("GET", f"{url}/models"): (200, {
            "data": [
                {"id": "local-vision-model", "architecture": {"input_modalities": ["text", "image"]}},
                {"id": "local-text-model", "architecture": {"input_modalities": ["text"]}},
            ],
            "models": [
                {"name": "cap-vision", "capabilities": ["completion", "multimodal"]},
                {"name": "cap-text", "capabilities": ["completion"]},
            ],
        }),
    }
    recorded_kwargs, calls = _patch_probe_client(monkeypatch, routes)
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": url, "model": "local-vision-model"})) is True
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": url, "model": "local-text-model"})) is False
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": url, "model": "cap-vision"})) is True
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": url, "model": "cap-text"})) is False
    assert all(k.get("trust_env") is False and k.get("follow_redirects") is False for k in recorded_kwargs)
    assert all(m == "GET" for m, _, _ in calls)


def test_local_vision_probe_supports_ipv6_loopback_and_blank_model_sole_entry(monkeypatch):
    reset_vision_cache_for_tests()
    routes = {
        ("GET", "http://[::1]:8001/v1/models"): (200, {
            "data": [{"id": "sole-vision", "architecture": {"input_modalities": ["text", "image"]}}],
        }),
    }
    _patch_probe_client(monkeypatch, routes)
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://[::1]:8001/v1", "model": ""})) is True


def test_local_vision_probe_falls_through_to_ollama_api_show(monkeypatch):
    reset_vision_cache_for_tests()
    base = "http://127.0.0.1:11434/v1"
    routes = {
        ("GET", f"{base}/models"): (200, {
            "data": [{"id": "vl-model"}, {"id": "text-model"}, {"id": "legacy-vl"}, {"id": "proj-vl"}],
        }),
        ("POST", "http://127.0.0.1:11434/api/show"): lambda body: (
            (200, {"capabilities": ["completion", "vision", "tools"]}) if body == {"name": "vl-model"} else
            (200, {"capabilities": ["completion", "tools"]}) if body == {"name": "text-model"} else
            (200, {"model_info": {"clip.vision.block_count": 24}}) if body == {"name": "legacy-vl"} else
            (200, {"projector_info": {"general.architecture": "clip"}}) if body == {"name": "proj-vl"} else
            (404, {"error": "not found"})
        ),
    }
    _, calls = _patch_probe_client(monkeypatch, routes)
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "", "model": "vl-model"})) is True
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": base, "model": "text-model"})) is False
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": base, "model": "legacy-vl"})) is True
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": base, "model": "proj-vl"})) is True
    assert ("POST", "http://127.0.0.1:11434/api/show", {"name": "vl-model"}) in calls


@pytest.mark.parametrize("bad_url", [
    "http://198.51.100.2:11434/v1",
    "http://example.com:8001/v1",
    "http://user:pass@127.0.0.1:8001/v1",
    "ftp://127.0.0.1:8001/v1",
    "http://127.0.0.1:8001/v1?x=1",
    "http://127.0.0.1:8001/v1#frag",
    "http://127.0.0.1:99999/v1",
    "http://127.0.0.1:8001/v1\x01",
    "http://127.0.0.1:8001/v1 bad",
])
def test_local_vision_probe_rejects_non_loopback_and_malformed_urls_without_network(monkeypatch, bad_url):
    reset_vision_cache_for_tests()
    _, calls = _patch_probe_client(monkeypatch, {})
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": bad_url, "model": "local-vision-model"})) is False
    assert calls == []


def test_local_vision_probe_skips_network_for_cloud_and_other_providers(monkeypatch):
    reset_vision_cache_for_tests()
    _, calls = _patch_probe_client(monkeypatch, {})
    assert asyncio.run(supports_vision_for_config("anthropic", {"model": "claude-sonnet-5-5"})) is True
    assert asyncio.run(supports_vision_for_config("moonshot", {"model": "kimi-k3"})) is False
    assert calls == []


def test_local_vision_probe_uses_cache_when_stopped_loading_or_swapped_and_refreshes_when_up(monkeypatch):
    reset_vision_cache_for_tests()
    routes = {
        ("GET", "http://127.0.0.1:8001/v1/models"): (200, {
            "data": [{"id": "local-vision-model", "architecture": {"input_modalities": ["text", "image"]}}],
        }),
    }
    _patch_probe_client(monkeypatch, routes)
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is True

    # Another model temporarily occupies the same shared port — keeps cached True without clobbering.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (200, {
            "data": [{"id": "other-text-model", "architecture": {"input_modalities": ["text"]}}],
        }),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is True

    # Non-200 (e.g. 302/429 during swap) — keeps cached True without clobbering.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (302, None),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is True

    # Server stopped (ConnectError) — localhost canonicalizes to the same cache key as 127.0.0.1.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://localhost:8001/v1/models"): httpx.ConnectError("connection refused"),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://localhost:8001/v1", "model": "local-vision-model"})) is True

    # Server booting (503 Loading Model) — keeps cached True without overwriting it.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (503, {"error": {"message": "Loading model"}}),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is True

    # Server restarted in text-only mode — live probe refreshes cache to False.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (200, {
            "data": [{"id": "local-vision-model", "architecture": {"input_modalities": ["text"]}}],
        }),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is False


def test_local_vision_probe_caps_payload_size_and_wall_clock_deadline(monkeypatch):
    reset_vision_cache_for_tests()
    monkeypatch.setattr(view_images_mod, "_LOCAL_VISION_MAX_BYTES", 64)
    monkeypatch.setattr(view_images_mod, "_LOCAL_VISION_PROBE_TIMEOUT_S", 0.05)

    # Oversized stream is cut off cleanly and returns False (or cached value).
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): _FakeStreamResponse(200, [b"x" * 40, b"y" * 40]),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is False

    # Slow-trickle stream is cut off by wall-clock deadline.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): _FakeStreamResponse(200, [b"{", b"}"], delay_s=0.1),
    })
    assert asyncio.run(supports_vision_for_config("ollama", {"baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"})) is False


def test_run_engine_offers_view_images_to_multimodal_local_ollama_model(book, monkeypatch):
    reset_vision_cache_for_tests()
    _fake_view(monkeypatch)
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (200, {
            "data": [{"id": "local-vision-model", "architecture": {"input_modalities": ["text", "image"]}}],
        }),
    })
    server_content.save_document_content("alice", "book-1", "doc-1", f"<p>开头。</p><p>{A}</p>")
    provider = Capturing([{"text": "", "calls": [("v1", "view_images", json.dumps({"chapter": "1"}))]}, "好。"])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)
    req = request("看图")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model"}

    async def main():
        run = book.submit("alice", "book-1", req)
        await settle(run)
        return run

    run = asyncio.run(main())
    assert run.status == "done", run.error
    assert provider.results and provider.results[0]["images"] == ["data:image/jpeg;base64,QUJD"]


def test_probe_local_model_extracts_context_window_from_models_and_ollama_show(monkeypatch):
    reset_vision_cache_for_tests()
    url = "http://127.0.0.1:8001/v1"
    _patch_probe_client(monkeypatch, {
        ("GET", f"{url}/models"): (200, {
            "data": [
                {
                    "id": "local-vision-model",
                    "architecture": {"input_modalities": ["text", "image"]},
                    # n_ctx must win over n_ctx_train (server launch flag vs training max).
                    "meta": {"n_ctx": 98304, "n_ctx_train": 1048576},
                },
                {
                    "id": "compat-len-model",
                    "architecture": {"input_modalities": ["text"]},
                    "context_length": 65536,
                },
                {
                    "id": "bad-bool-ctx",
                    "architecture": {"input_modalities": ["text"]},
                    "meta": {"n_ctx": True},
                    "context_length": -1,
                },
            ],
        }),
    })
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": url, "model": "local-vision-model"})) == {
        "vision": True, "contextWindow": 98304,
    }
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": url, "model": "compat-len-model"})) == {
        "vision": False, "contextWindow": 65536,
    }
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": url, "model": "bad-bool-ctx"})) == {
        "vision": False, "contextWindow": None,
    }

    # Stock Ollama /api/show path: reads model_info["*.context_length"] and ignores *.vision.*.
    base = "http://127.0.0.1:11434/v1"
    _patch_probe_client(monkeypatch, {
        ("GET", f"{base}/models"): (200, {"data": [{"id": "vl-model"}]}),
        ("POST", "http://127.0.0.1:11434/api/show"): (200, {
            "capabilities": ["completion", "vision"],
            "model_info": {
                "clip.vision.context_length": 4096,
                "llama.context_length": 65536,
            },
        }),
    })
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": base, "model": "vl-model"})) == {
        "vision": True, "contextWindow": 65536,
    }


def test_probe_local_model_preserves_cached_context_window_when_stopped_and_refreshes(monkeypatch):
    reset_vision_cache_for_tests()
    url = "http://127.0.0.1:8001/v1"
    _patch_probe_client(monkeypatch, {
        ("GET", f"{url}/models"): (200, {
            "data": [{
                "id": "local-vision-model",
                "architecture": {"input_modalities": ["text", "image"]},
                "meta": {"n_ctx": 98304},
            }],
        }),
    })
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": url, "model": "local-vision-model"})) == {
        "vision": True, "contextWindow": 98304,
    }

    # Stopped server keeps both cached vision and contextWindow across localhost/127.0.0.1.
    _patch_probe_client(monkeypatch, {
        ("GET", "http://localhost:8001/v1/models"): httpx.ConnectError("connection refused"),
    })
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": "http://localhost:8001/v1", "model": "local-vision-model"})) == {
        "vision": True, "contextWindow": 98304,
    }

    # Restarted with a smaller context window and text-only: live probe refreshes both fields.
    _patch_probe_client(monkeypatch, {
        ("GET", f"{url}/models"): (200, {
            "data": [{
                "id": "local-vision-model",
                "architecture": {"input_modalities": ["text"]},
                "meta": {"n_ctx": 49152},
            }],
        }),
    })
    assert asyncio.run(probe_local_model("ollama", {"baseUrl": url, "model": "local-vision-model"})) == {
        "vision": False, "contextWindow": 49152,
    }


def test_run_engine_prefers_probed_context_window_over_missing_or_stale_client_value(book, monkeypatch):
    reset_vision_cache_for_tests()
    _patch_probe_client(monkeypatch, {
        ("GET", "http://127.0.0.1:8001/v1/models"): (200, {
            "data": [{
                "id": "local-vision-model",
                "architecture": {"input_modalities": ["text", "image"]},
                "meta": {"n_ctx": 98304},
            }],
        }),
    })
    observed = {}
    base_provider = Capturing(["好。"])

    async def spy(job, provider, config, messages):
        run = book.get("alice", job.meta["runId"])
        observed["prompt_token_limit"] = run.agent.prompt_token_limit
        observed["read_call_cap"] = run.agent.ctx.run.read_call_cap
        observed["batch_chars"] = run.agent.ctx.analyze.plan("t", [{"id": "d", "title": "T", "content": "<p>abc</p>"}])["batchChars"]
        return await base_provider(job, provider, config, messages)

    monkeypatch.setattr(server_generation, "_dispatch_provider", spy)
    req = request("看图")
    req["provider"] = "ollama"
    req["config"] = {"apiKey": "ollama-no-key", "baseUrl": "http://127.0.0.1:8001/v1", "model": "local-vision-model", "maxOutputTokens": 8192}
    # Stale client window (e.g. from before a server restart with larger --ctx-size).
    req["contextWindowTokens"] = 16384

    async def main():
        run = book.submit("alice", "book-1", req)
        await settle(run)
        return run

    run = asyncio.run(main())
    assert run.status == "done", run.error
    # Prompt limit reflects probed 98304 - 8192 = 90112, not stale 16384 - 8192 = 8192.
    assert observed["prompt_token_limit"] == 98304 - 8192
    assert observed["read_call_cap"] == int(98304 * 0.3)
    # Dynamic analyze batch size scales from the probed 98304 window rather than the static 20k fallback.
    assert observed["batch_chars"] > 200_000
