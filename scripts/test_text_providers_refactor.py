"""The memos in front of hash_content and image_key, the debug log's key masking, the shared
JavaScript helpers, and the provider plumbing around them (the dialect table, the SSL context)."""
import asyncio
import json
import logging
import re
import ssl

import pytest

import server_context
import wc_providers
from wc_providers import common, openai_compat
from wc_providers.gemini import build_gemini_request
from wc_text import context_ledger
from wc_text.context_ledger import hash_content
from wc_text.jsstr import JS_WS, JS_WS_CLASS, js_round

BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _reference_hash(text: str) -> str:
    """FNV-1a over UTF-16 code units, written out independently of the module under test."""
    units = text.encode("utf-16-le")
    codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
    h = 0x811C9DC5
    for code in codes:
        h = ((h ^ code) * 0x01000193) % (1 << 32)
    digits = ""
    while h:
        h, r = divmod(h, 36)
        digits = BASE36[r] + digits
    return f"{digits or '0'}-{len(codes)}"


HASH_SAMPLES = [
    "",
    "a",
    "She opened the door.",
    "她推开门。",
    "第一章" * 700,                                   # two bytes a unit, above the memo's threshold
    "😀 a pair of surrogates " * 400,
    "<p>" + "QUJD" * 40_000 + "</p>",                 # an inline picture's worth of base64
    "x" * (context_ledger._HASH_MEMO_MIN_BYTES // 2 - 1),
    "x" * (context_ledger._HASH_MEMO_MIN_BYTES // 2),
    "x" * (context_ledger._HASH_MEMO_MIN_BYTES // 2 + 1),
    "﻿  mixed\twhitespace\r\n" * 300,
]


@pytest.fixture
def empty_hash_memo():
    context_ledger._hash_memo.clear()
    yield context_ledger._hash_memo
    context_ledger._hash_memo.clear()


@pytest.fixture
def empty_image_key_memo():
    server_context._image_key_memo.clear()
    yield server_context._image_key_memo
    server_context._image_key_memo.clear()


def test_hash_content_is_the_same_value_cold_and_from_the_memo(empty_hash_memo):
    for sample in HASH_SAMPLES:
        expected = _reference_hash(sample)
        assert hash_content(sample) == expected          # computed
        assert hash_content(sample) == expected          # remembered, for the long ones
        assert context_ledger._fnv1a_utf16(sample.encode("utf-16-le")) == expected
    remembered = [s for s in HASH_SAMPLES if len(s) * 2 >= context_ledger._HASH_MEMO_MIN_BYTES]
    assert len(empty_hash_memo) == len(set(remembered))


def test_hash_content_of_an_equal_but_distinct_string_is_a_memo_hit(empty_hash_memo, monkeypatch):
    first = "".join(["She opened ", "the door. "] * 400)
    second = "".join(["She opened the door. "] * 400)
    assert first == second and first is not second
    value = hash_content(first)
    monkeypatch.setattr(context_ledger, "_fnv1a_utf16", lambda units: pytest.fail("the loop ran again"))
    assert hash_content(second) == value == _reference_hash(first)


def test_hash_content_tells_texts_of_one_length_apart(empty_hash_memo):
    a = "a" * 5000
    b = "a" * 4999 + "b"
    assert hash_content(a) != hash_content(b)
    assert hash_content(a) == _reference_hash(a) and hash_content(b) == _reference_hash(b)


def test_hash_content_keeps_no_text_and_stays_bounded(empty_hash_memo, monkeypatch):
    monkeypatch.setattr(context_ledger, "_HASH_MEMO_MAX_ENTRIES", 8)
    texts = [f"{i:04d}" * 600 for i in range(30)]
    for text in texts:
        hash_content(text)
    assert len(empty_hash_memo) == 8
    assert all(isinstance(k, bytes) and len(k) == 16 for k in empty_hash_memo)
    assert all(len(v) < 32 for v in empty_hash_memo.values())
    # the most recent stay, the oldest went — and a dropped one is simply computed again
    assert hash_content(texts[-1]) == _reference_hash(texts[-1])
    assert hash_content(texts[0]) == _reference_hash(texts[0])
    assert len(empty_hash_memo) == 8


def test_hash_content_memo_drops_the_least_recently_used(empty_hash_memo, monkeypatch):
    monkeypatch.setattr(context_ledger, "_HASH_MEMO_MAX_ENTRIES", 2)
    a, b, c = "a" * 5000, "b" * 5000, "c" * 5000
    hash_content(a)
    hash_content(b)
    hash_content(a)            # a is the fresher of the two now
    hash_content(c)            # so b goes
    calls = []
    real = context_ledger._fnv1a_utf16
    monkeypatch.setattr(context_ledger, "_fnv1a_utf16", lambda units: calls.append(len(units)) or real(units))
    hash_content(a)
    assert calls == []
    hash_content(b)
    assert calls == [10000]


@pytest.mark.parametrize("text", ["\ud800", "long " * 2000 + "\udc00"])
def test_hash_content_refuses_a_lone_surrogate_every_time(empty_hash_memo, text):
    for _ in range(2):
        with pytest.raises(UnicodeEncodeError):
            hash_content(text)
    assert len(empty_hash_memo) == 0


# ── image_key ────────────────────────────────────────────────────────────────

def _inline_tag(seed: str, attrs: str = 'alt="x"') -> str:
    return f'<img src="data:image/jpeg;base64,{seed * 2000}" {attrs}>'


def test_image_key_is_the_same_value_cold_and_from_the_memo(empty_image_key_memo):
    tags = [
        "",
        "<img>",
        '<img src="https://example.com/a.jpg">',
        "<img src='https://example.com/a.jpg' alt=\"x\" />",
        _inline_tag("QUJD"),
        _inline_tag("REVG", 'style="width: 60px; height: 60px;" alt=""'),
        "  " + _inline_tag("R0hJ") + "  ",
    ]
    for tag in tags:
        expected = server_context._image_key_of(tag)
        assert re.fullmatch(r"[0-9a-f]{16}", expected)
        assert server_context.image_key(tag) == expected
        assert server_context.image_key(tag) == expected
    assert server_context.image_key(None) == server_context.image_key("")
    assert len(empty_image_key_memo) == 3       # the three inline pictures; short tags are not kept


def test_image_key_from_the_memo_skips_the_work(empty_image_key_memo, monkeypatch):
    tag = _inline_tag("QUJD")
    key = server_context.image_key(tag)
    monkeypatch.setattr(server_context, "_image_key_of", lambda tag: pytest.fail("keyed again"))
    assert server_context.image_key("".join([tag[:100], tag[100:]])) == key


def test_a_re_spelled_inline_picture_keeps_its_key_and_a_thumbnail_does_not(empty_image_key_memo):
    data = "data:image/jpeg;base64," + "QUJD" * 2000
    full = f'<img src="{data}" alt="x">'
    respelled = f"<img alt='x'  src='{data}' />"
    thumbnail = f'<img src="{data}" alt="x" style="width: 60px; height: 60px;">'
    assert server_context.image_key(full) == server_context.image_key(respelled)
    assert server_context.image_key(full) != server_context.image_key(thumbnail)
    assert len(empty_image_key_memo) == 3


def test_image_key_memo_keeps_no_tag_and_stays_bounded(empty_image_key_memo, monkeypatch):
    monkeypatch.setattr(server_context, "_IMAGE_KEY_MEMO_MAX_ENTRIES", 4)
    tags = [_inline_tag(f"{i:04d}") for i in range(12)]
    keys = [server_context.image_key(t) for t in tags]
    assert len(empty_image_key_memo) == 4
    assert all(isinstance(k, bytes) and len(k) == 16 for k in empty_image_key_memo)
    assert set(empty_image_key_memo.values()) == set(keys[-4:])
    assert server_context.image_key(tags[0]) == keys[0] == server_context._image_key_of(tags[0])


def test_registry_keys_are_the_same_with_the_memo_warm(empty_image_key_memo):
    a, b, c = _inline_tag("QUJD"), '<img src="https://example.com/b.jpg">', _inline_tag("REVG")
    keys = [server_context.image_key(a), server_context.image_key(b)]
    registry = server_context.stable_image_registry(keys, [{"content": f"<p>{b}</p><p>{c}</p>"}])
    assert [e["tag"] for e in registry] == ["", b, c]
    expected = [keys[0], server_context._image_key_of(b), server_context._image_key_of(c)]
    assert server_context.registry_keys(registry, keys) == expected      # the empty slot keeps its key
    assert server_context.registry_keys(registry, keys) == expected


# ── the debug log never carries a key ────────────────────────────────────────

def test_masking_covers_the_gemini_key_header():
    masked = common.mask_request_details(
        "https://example.com/v1beta/models/m:streamGenerateContent?alt=sse",
        {"Content-Type": "application/json", "x-goog-api-key": "goog-secret"},
        {"model": "m"},
    )
    assert "goog-secret" not in json.dumps(masked)
    assert masked["headers"] == {"Content-Type": "application/json", "x-goog-api-key": "***"}
    assert masked["body"] == {"model": "m"}


def test_masking_matches_header_names_whatever_their_case():
    headers = {"authorization": "Bearer sk-secret", "X-API-Key": "sk-ant-secret", "X-Goog-Api-Key": "goog-secret"}
    masked = common.mask_request_details("https://example.com/v1?key=url-secret&alt=sse", headers, None)
    assert masked["headers"] == {"authorization": "Bearer ***", "X-API-Key": "***", "X-Goog-Api-Key": "***"}
    assert masked["url"] == "https://example.com/v1?key=***&alt=sse"
    assert headers["X-Goog-Api-Key"] == "goog-secret"       # the request's own headers are untouched


def test_a_debug_gemini_request_logs_no_key():
    config = {"apiKey": "goog-secret", "model": "gemini-3-flash", "debug": True}
    url, headers, body = build_gemini_request(config, [{"role": "user", "content": "hi"}])
    assert headers["x-goog-api-key"] == "goog-secret"
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    # A handler of its own: the app's logging setup stops these records from reaching the root logger.
    log = logging.getLogger("web_canvas.generation")
    handler, level = Keep(), log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        common._debug_log("Gemini", url, headers, body, config)
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    assert len(lines) == 1 and "x-goog-api-key" in lines[0]      # the request was logged
    assert "goog-secret" not in lines[0]


# ── reasoning effort: the levels a request may carry ─────────────────────────

def test_the_resolved_effort_is_one_of_the_five_levels_or_omitted():
    for level in ("minimal", "low", "medium", "high", "xhigh"):
        assert common._reasoning_effort({"reasoningEffort": level}) == level
    for other in (None, "", "default", "max", "LOW", 3):
        assert common._reasoning_effort({"reasoningEffort": other}) is None
    assert common._reasoning_effort({}) is None


# ── JavaScript helpers ───────────────────────────────────────────────────────

def test_js_round_rounds_halves_up_to_an_int():
    assert [js_round(x) for x in (0.5, 1.5, 2.5, -0.5, -1.5, 2.4, 2.6, 3)] == [1, 2, 3, 0, -1, 2, 3, 3]
    assert all(isinstance(js_round(x), int) for x in (0.5, 2.0, 7))


def test_the_whitespace_class_is_javascripts():
    one = re.compile(JS_WS_CLASS)
    assert all(one.fullmatch(ch) for ch in JS_WS)
    assert one.fullmatch("﻿") and one.fullmatch("　") and one.fullmatch(" ")
    assert not one.fullmatch("\x1c")        # whitespace to Python's \s, not to JavaScript's
    assert not one.fullmatch("a") and not one.fullmatch("\\") and not one.fullmatch("-")
    assert re.sub(JS_WS_CLASS + "+", " ", "a﻿\t b") == "a b"


# ── providers ────────────────────────────────────────────────────────────────

def test_grok_runs_on_the_responses_api_and_has_no_chat_completions_dialect(monkeypatch):
    seen = []

    async def responses_api(job, config, messages, provider):
        seen.append(("responses", provider))

    async def chat_completions(job, config, messages, provider):
        seen.append(("chat", provider))

    monkeypatch.setattr(wc_providers.responses, "_stream_responses", responses_api)
    monkeypatch.setattr(wc_providers.openai_compat, "_stream_openai", chat_completions)
    for base_url in ("", "https://api.x.ai/v1", "http://localhost:8090/v1"):
        asyncio.run(wc_providers.dispatch(None, "grok", {"baseUrl": base_url}, []))
    asyncio.run(wc_providers.dispatch(None, "moonshot", {"baseUrl": "https://api.moonshot.ai/v1"}, []))
    assert seen == [("responses", "grok")] * 3 + [("chat", "moonshot")]
    assert "grok" not in openai_compat.DIALECTS
    assert set(wc_providers.CHAT_COMPLETIONS_PROVIDERS) <= set(openai_compat.DIALECTS)


def test_every_provider_call_shares_one_ssl_context(monkeypatch):
    built = []

    class _Response:
        status_code = 200

    class _Stream:
        async def __aenter__(self):
            return _Response()

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def __init__(self, **kwargs):
            built.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, headers=None, json=None):
            return _Stream()

    monkeypatch.setattr(common, "_ssl_context", None)
    monkeypatch.setattr(common.httpx, "AsyncClient", _Client)

    async def call(read_timeout=None):
        async with common._http_stream("https://example.com/v1", {}, {}, read_timeout=read_timeout) as response:
            return response.status_code

    assert asyncio.run(call()) == 200
    assert asyncio.run(call(180.0)) == 200
    assert len(built) == 2                                   # still one client per call
    assert isinstance(built[0]["verify"], ssl.SSLContext)
    assert built[0]["verify"] is built[1]["verify"]
    assert built[0]["verify"].verify_mode == ssl.CERT_REQUIRED and built[0]["verify"].check_hostname
    assert built[0]["timeout"].read == common.HTTP_READ_TIMEOUT and built[0]["timeout"].connect == common.HTTP_CONNECT_TIMEOUT
    assert built[1]["timeout"].read == 180.0
