"""Attachments and web access (docs/features/attachments_and_web.md):
storage and endpoints, the tools over an attached long text (section reads, grep,
analyze, the per-turn cap), the web tools on a fake browser, the pure parts
behind server_web (server_web_pages, server_images), and a server run that
reads an attachment."""
import asyncio
import base64
import json
from typing import Any, Dict, List

import pytest

import server_attachments
import server_generation
import server_images
import server_runs
import server_web
from test_agent import FakeBook, run_tool
from test_runs import Scripted, book, request, settle  # noqa: F401 — `book` is a fixture
from wc_agent.tools.analyze_book import ATTACHMENT_CHUNK_CHARS
from wc_agent.tools.book_reads import list_tool, read_tool as analyze_book_tool  # read with a task (read_and_list.md)
from wc_agent.tools.book_reads import grep_tool, read_chapter_tool
from wc_agent.tools.web import web_read_tool, web_search_tool
from wc_text.attachments import ATTACHMENT_RUN_READ_CAP, attachment_paragraphs, attachment_sections
from wc_text.diff import strip_diff_markup
from wc_text.web_text import UNTRUSTED_WEB_NOTE

CN = "零一二三四五六七八九"


def cn_number(n: int) -> str:
    """1..99 in Chinese numerals, as chapter headings in a Chinese .txt write them."""
    if n < 10:
        return CN[n]
    tens, ones = divmod(n, 10)
    return f"{'' if tens == 1 else CN[tens]}十{CN[ones] if ones else ''}"


def long_text(chapters: int = 40, paragraphs: int = 50, width: int = 100) -> str:
    """A long text in the shape of a downloaded .txt: headings, then indented paragraphs."""
    out: List[str] = []
    for c in range(1, chapters + 1):
        out.append(f"第{cn_number(c)}章 第{c}回的故事")
        for p in range(1, paragraphs + 1):
            body = f"〔{c}-{p}〕" + ("林舟" if p == 7 else "") + "字" * width
            out.append("　　" + body[:width])
    return "\n".join(out)


class FakeAttachments:
    def __init__(self, items: Dict[str, str]) -> None:
        self.texts = {f"att-{i + 1}": t for i, t in enumerate(items.values())}
        self.meta = []
        for i, (name, text) in enumerate(items.items()):
            paras = attachment_paragraphs(text)
            self.meta.append({"id": f"att-{i + 1}", "ref": f"A{i + 1}", "name": name, "chars": sum(len(p) for p in paras),
                              "paragraphs": len(paras), "sections": attachment_sections(paras)})
        self.reads: List[str] = []
        self.pictures: Dict[str, Dict[int, Dict[str, Any]]] = {}

    def list(self):
        return self.meta

    async def paragraphs(self, attachment_id):
        self.reads.append(attachment_id)
        return attachment_paragraphs(self.texts[attachment_id])

    async def images(self, attachment_id):
        return self.pictures.get(attachment_id, {})

    async def save(self, name, text, images=None):
        attachment_id = f"att-{len(self.meta) + 1}"
        self.texts[attachment_id] = text
        self.pictures[attachment_id] = {i["n"]: i for i in images or []}
        paras = attachment_paragraphs(text)
        entry = {"id": attachment_id, "ref": f"A{len(self.meta) + 1}", "name": name, "chars": sum(len(p) for p in paras),
                 "paragraphs": len(paras), "sections": attachment_sections(paras)}
        self.meta.append(entry)
        return entry


def book_with_long_text() -> FakeBook:
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": "<p>林舟出场。</p>"}])
    fake.ctx.attachments = FakeAttachments({"雾港旧事.txt": long_text()})
    return fake


# ── reading an attachment ─────────────────────────────────────────────────────

def test_a_section_is_read_by_its_heading_in_either_numeral():
    fake = book_with_long_text()
    by_chinese = run_tool(read_chapter_tool, {"chapters": ["A1"], "section": "第三十章"}, fake.ctx)
    assert by_chinese["ok"], by_chinese["content"]
    assert "〔30-1〕" in by_chinese["content"] and "〔31-" not in by_chinese["content"]
    assert by_chinese["trace"].startswith('📖 read A1 "雾港旧事.txt" ¶')
    by_digits = run_tool(read_chapter_tool, {"chapters": ["附件1"], "section": "第30章"}, book_with_long_text().ctx)
    assert by_digits["content"] == by_chinese["content"]


def test_an_unknown_section_names_the_ones_there_are():
    out = run_tool(read_chapter_tool, {"chapters": ["A1"], "section": "第九十九章"}, book_with_long_text().ctx)
    assert not out["ok"]
    assert 'has no section matching "第九十九章"' in out["content"] and '"第一章 第1回的故事"' in out["content"]


def test_section_on_a_chapter_is_refused():
    out = run_tool(read_chapter_tool, {"chapters": ["2"], "section": "第一章"}, book_with_long_text().ctx)
    assert not out["ok"] and "names a part of an attachment" in out["content"]


def test_a_whole_attachment_is_never_read_in_one_go_and_the_turn_is_capped():
    fake = book_with_long_text()
    total = fake.ctx.attachments.meta[0]["chars"]
    assert total > 2 * ATTACHMENT_RUN_READ_CAP / 1.5  # the file is bigger than what one turn may read
    seen = 0
    start = 1
    for _ in range(20):
        out = run_tool(read_chapter_tool, {"chapters": ["A1"], "paragraphs": f"{start}-"}, fake.ctx)
        if not out["ok"]:
            break
        body = out["content"]
        assert len(body) < 21_000  # one read is one part, never the file
        last = max(int(line[1:].split(" ")[0]) for line in body.splitlines() if line.startswith("¶"))
        start = last + 1
        seen = fake.ctx.run.attachment_chars
    assert seen <= ATTACHMENT_RUN_READ_CAP
    assert not out["ok"] and "never read into the conversation" in out["content"] and 'grep chapters=["A1"]' in out["content"]


def test_grep_searches_an_attachment_only_when_named():
    fake = book_with_long_text()
    named = run_tool(grep_tool, {"pattern": "林舟", "chapters": ["A1"], "max_results": 3}, fake.ctx)
    assert "40 match(es) in 1 of the 1 chapter(s) searched; showing the first 3:" in named["content"]
    assert 'A1 "雾港旧事.txt" ¶8: ' in named["content"]
    assert named["trace"].startswith("🔎 grep /林舟/ in A1 → 40 matches")
    whole_book = run_tool(grep_tool, {"pattern": "林舟"}, fake.ctx)
    assert "A1" not in whole_book["content"] and '#2 "第二章" ¶1' in whole_book["content"]


def test_an_attachment_name_resolves_but_a_chapter_wins():
    fake = book_with_long_text()
    out = run_tool(read_chapter_tool, {"chapters": ["雾港旧事.txt"], "paragraphs": "1-2"}, fake.ctx)
    assert out["ok"] and "=== A1" in out["content"]
    out = run_tool(read_chapter_tool, {"chapters": ["第二章"]}, fake.ctx)
    assert "林舟出场" in out["content"]


def test_analyze_book_reads_an_attachment_in_chunks_outside_the_conversation():
    fake = book_with_long_text()
    seen: List[Dict[str, Any]] = []

    class Analyze:
        async def run(self, task, chapters, on_progress):
            seen.extend(chapters)
            return {"notes": "林舟在每一章都出现。", "batches": 2, "total": 2}

    fake.ctx.analyze = Analyze()
    out = run_tool(analyze_book_tool, {"task": "林舟的经历", "chapters": ["A1"]}, fake.ctx)
    assert out["ok"] and "林舟在每一章都出现" in out["content"]
    assert len(seen) == 40 and seen[0]["title"].startswith('A1 "雾港旧事.txt" — 第一章')
    assert all(len(c["content"]) <= ATTACHMENT_CHUNK_CHARS for c in seen)
    assert fake.ctx.run.attachment_chars == 0  # nothing of the file entered the conversation
    assert "A1" in out["trace"]


# ── web tools ─────────────────────────────────────────────────────────────────

class FakeWeb:
    def __init__(self, fail: str = "", pages: Dict[str, Dict[str, Any]] = None) -> None:
        self.fail = fail
        self.calls: List[Any] = []
        self.pages = pages or {}

    async def search(self, query, max_results):
        self.calls.append(("search", query, max_results))
        if self.fail:
            raise server_web.WebError(self.fail)
        return [{"title": "雾港旧事 - 百科", "url": "https://example.org/book-page", "snippet": "一部网络小说。"}]

    async def read(self, url):
        self.calls.append(("read", url))
        if self.fail:
            raise server_web.WebError(self.fail)
        if url in self.pages:
            return {"url": url, **self.pages[url]}
        return {"url": url, "title": "页面", "paragraphs": [f"第{i}段" for i in range(1, 31)]}

    async def images(self, url, numbers):
        self.calls.append(("images", url, numbers))
        if self.fail:
            raise server_web.WebError(self.fail)
        return [{"n": n, "alt": "封面" if n == 1 else "", "dataUrl": f"data:image/jpeg;base64,IMG{n}", "bytes": 40_000 * n} if n <= 2
                else {"n": n, "error": f"the page has no image {n} (it has 2)"} for n in numbers]


def test_web_images_register_placeholders_for_the_write():
    from wc_agent.tools.web import web_images_tool
    fake = book_with_long_text()
    web = FakeWeb()
    fake.ctx.web = web
    out = run_tool(web_images_tool, {"url": "https://example.org/post", "images": [1, 2, 2, 7]}, fake.ctx)
    assert out["ok"] and web.calls[0] == ("images", "https://example.org/post", [1, 2, 7])
    assert fake.ctx.images.registered == [{"dataUrl": "data:image/jpeg;base64,IMG1", "alt": "封面"}, {"dataUrl": "data:image/jpeg;base64,IMG2", "alt": ""}]
    assert "image 1 → {{IMAGE_PLACEHOLDER_0}} (封面), 39 KB" in out["content"] and "image 7: not fetched" in out["content"]
    assert out["trace"] == "🖼️ fetched 2/3 images from example.org"
    assert not run_tool(web_images_tool, {"url": "https://example.org/post", "images": []}, fake.ctx)["ok"]


def test_web_tools_are_offered_only_with_a_browser():
    fake = book_with_long_text()
    assert not web_search_tool.is_available(fake.ctx) and not web_read_tool.is_available(fake.ctx)
    fake.ctx.web = FakeWeb()
    assert web_search_tool.is_available(fake.ctx) and web_read_tool.is_available(fake.ctx)


def test_web_search_and_read_render_text_marked_untrusted():
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb()
    out = run_tool(web_search_tool, {"query": "雾港旧事 小说", "max_results": 50}, fake.ctx)
    assert out["ok"] and UNTRUSTED_WEB_NOTE in out["content"] and "https://example.org/book-page" in out["content"]
    assert fake.ctx.web.calls[0] == ("search", "雾港旧事 小说", 10)
    assert out["trace"] == '🌐 search "雾港旧事 小说" → 1 result'
    page = run_tool(web_read_tool, {"url": "https://example.org/book-page", "paragraphs": "5-6"}, fake.ctx)
    assert page["ok"] and "¶5 第5段\n¶6 第6段" in page["content"] and "¶7" not in page["content"]
    assert page["trace"] == "🌐 read example.org ¶5–6 (0.0k)"


def test_a_web_failure_reaches_the_model_as_a_reason():
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(fail="The search engine answered with a bot check; it was not bypassed.")
    out = run_tool(web_search_tool, {"query": "x"}, fake.ctx)
    assert not out["ok"] and "bot check" in out["content"] and out.get("retryable") is False


# ── server_web and its pure parts (server_web_pages, server_images) ───────────

@pytest.mark.parametrize("ip,blocked", [("127.0.0.1", True), ("192.168.1.20", True), ("10.1.2.3", True), ("169.254.169.254", True),
                                        ("::1", True), ("0.0.0.0", True), ("8.8.8.8", False), ("2606:4700::1111", False)])
def test_private_and_local_addresses_are_blocked(ip, blocked):
    assert server_web.is_blocked_address(ip) is blocked


def _resolves_to(monkeypatch, table):
    monkeypatch.setattr(server_web.socket, "getaddrinfo", lambda host, port: [(0, 0, 0, "", (table[host], 0))])
    monkeypatch.setattr(server_web, "WEB_LAN_LINK_USERS", frozenset({"owner", "u"}))


def test_a_lan_host_opens_only_from_a_link_the_user_wrote(monkeypatch):
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20", "me.example": "127.0.0.1", "meta.example": "169.254.169.254"})
    lan = server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1", "http://me.example/x", "http://meta.example/latest"])
    assert ("nas.example", 8080) in lan and ("me.example", 80) in lan
    browser = server_web._Browser()
    assert asyncio.run(browser.host_blocked("nas.example", 8080)) is True              # no link of the user's
    assert asyncio.run(browser.host_blocked("nas.example", 8080, lan=lan)) is False
    assert asyncio.run(browser.host_blocked("nas.example", 9000, lan=lan)) is True     # another port of that host
    assert asyncio.run(browser.host_blocked("me.example", 80, lan=lan)) is True        # loopback: never
    assert asyncio.run(browser.host_blocked("meta.example", 80, lan=lan)) is True      # link-local: never
    assert asyncio.run(browser.host_blocked("nas.example", 8080)) is True              # the LAN answer is not cached as open


def test_a_lan_link_opens_only_for_an_account_named_in_the_setting(monkeypatch):
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20"})
    monkeypatch.setattr(server_web, "_browser", server_web._Browser())
    monkeypatch.setattr(server_web, "WEB_LAN_LINK_USERS", frozenset({"owner"}))
    links = ["http://nas.example:8080/b"]
    assert server_web.user_lan_hosts("someone", links) == frozenset()   # registration is open: not every account
    with pytest.raises(server_web.WebError, match="not on the public internet"):
        asyncio.run(server_web._check_url("http://nas.example:8080/a", server_web.user_lan_hosts("someone", links)))
    assert asyncio.run(server_web._check_url("http://nas.example:8080/a", server_web.user_lan_hosts("owner", links))) == "http://nas.example:8080/a"


def test_lan_credentials_are_parsed_per_host_and_port(monkeypatch):
    warned = []
    monkeypatch.setattr(server_web.logger, "warning", lambda msg, *a: warned.append(msg))
    creds = server_web._parse_lan_credentials("reader:p@ss:w0rd@nas.example:8080, nas.example, viewer:pw@[fd00::10]:9000")
    assert creds[("nas.example", 8080)] == "Basic " + base64.b64encode(b"reader:p@ss:w0rd").decode()
    assert creds[("fd00::10", 9000)] == "Basic " + base64.b64encode(b"viewer:pw").decode()
    assert len(creds) == 2 and len(warned) == 1 and "nas.example" not in warned[0]   # nothing secret logged


def test_a_lan_image_is_fetched_with_that_hosts_credentials_only(monkeypatch):
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20", "cdn.example": "93.184.216.40"})
    monkeypatch.setattr(server_web, "_browser", server_web._Browser())
    monkeypatch.setattr(server_web, "local_networks", lambda: [])
    monkeypatch.setattr(server_web, "WEB_LAN_CREDENTIALS", {("nas.example", 8080): "Basic cmVhZGVyOnB3"})
    sent = []

    class Resp:
        status = 200
        headers = {"content-type": "image/png"}

        async def body(self):
            return b"\x89PNG...."

    class Request:
        async def get(self, url, headers, max_redirects, timeout):
            sent.append((url, dict(headers)))
            return Resp()

    class Context:
        request = Request()
    lan = server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1"])
    asyncio.run(server_web._fetch_image(Context(), "http://nas.example:8080/media/1.png", "http://nas.example:8080/pages/1", lan))
    asyncio.run(server_web._fetch_image(Context(), "https://cdn.example/1.png", "http://nas.example:8080/pages/1", lan))
    assert sent[0][1]["Authorization"] == "Basic cmVhZGVyOnB3" and "Authorization" not in sent[1][1]
    with pytest.raises(server_web.WebError):   # the same host without the user's link
        asyncio.run(server_web._fetch_image(Context(), "http://nas.example:8080/media/1.png", "x"))


def test_web_images_and_view_images_answer_for_each_image_on_its_own(monkeypatch):
    """One entry per image asked for: its data URL, or the reason it has none — a refused address, an
    HTTP status, a network failure — and the browser context is closed either way."""
    Image = pytest.importorskip("PIL.Image")
    import io
    buf = io.BytesIO()
    Image.new("RGB", (30, 20), (200, 30, 30)).save(buf, "PNG")
    bodies = {"https://cdn.example/1.png": (200, buf.getvalue()), "https://cdn.example/2.png": (404, b"gone")}
    contexts = []

    class Resp:
        headers = {"content-type": "image/png"}

        def __init__(self, status, data):
            self.status, self._data = status, data

        async def body(self):
            return self._data

    class Requests:
        async def get(self, url, headers, max_redirects, timeout):
            if url not in bodies:
                raise RuntimeError("connection reset\nand a second line")
            return Resp(*bodies[url])

    class Context:
        request = Requests()

        async def close(self):
            contexts.append("closed")

    class Chromium:
        async def new_context(self, **kwargs):
            contexts.append(kwargs)
            return Context()

    class Browser:
        user_agent = "Chromium/1"

        async def get(self):
            return Chromium()

        async def host_blocked(self, host, port=None, lan=frozenset()):
            return host == "router.example"

        async def page_html(self, url, lan=frozenset(), frames=True):
            return url, "<html><body>" + "".join(
                f"<p>The garden gate was open when the rain started.</p><img src='https://cdn.example/{n}.png' alt='picture {n}' width='800'>"
                for n in (1, 2, 3)) + "</body></html>"

    monkeypatch.setattr(server_web, "_browser", Browser())
    monkeypatch.setattr(server_web, "_page_cache", server_web.OrderedDict())
    monkeypatch.setattr(server_web, "available", lambda: True)
    fetched = asyncio.run(server_web.web_images("alice", "https://site.example.com/post", [1, 2, 3, 9]))
    assert list(fetched[0]) == ["n", "alt", "dataUrl", "bytes"]
    assert (fetched[0]["n"], fetched[0]["alt"]) == (1, "picture 1") and fetched[0]["dataUrl"].startswith("data:image/jpeg;base64,")
    assert fetched[0]["bytes"] == len(base64.b64decode(fetched[0]["dataUrl"].split(",", 1)[1]))
    assert fetched[1:] == [{"n": 2, "error": "the image could not be fetched (HTTP 404)"},
                           {"n": 3, "error": "the image could not be fetched (connection reset)"},
                           {"n": 9, "error": "the page has no image 9 (it has 3)"}]
    viewed = asyncio.run(server_web.view_images("alice", ["https://cdn.example/1.png", "https://router.example/x.png",
                                                          "https://cdn.example/3.png", fetched[0]["dataUrl"], "data:image/png;base64,AAAA"]))
    assert [list(v) for v in viewed[:1] + viewed[3:4]] == [["dataUrl", "bytes"]] * 2
    assert viewed[1] == {"error": "the image's address is not on the public internet"}
    assert viewed[2] == {"error": "the image could not be fetched (connection reset)"}
    assert viewed[4] == {"error": "the image could not be read (not a JPEG, PNG, GIF or WebP image)"}
    options = {"user_agent": "Chromium/1", "locale": "en-US", "accept_downloads": False}
    assert contexts == [options, "closed", options, "closed"]


def test_fetch_image_enforces_32mb_cap_checks_content_length_and_disposes(monkeypatch):
    assert server_web.MAX_IMAGE_BYTES == 32 * 1024 * 1024
    _resolves_to(monkeypatch, {"cdn.example": "93.184.216.40"})
    monkeypatch.setattr(server_web, "_browser", server_web._Browser())
    monkeypatch.setattr(server_web, "local_networks", lambda: [])
    disposed = []
    bodies_read = []

    class Resp:
        def __init__(self, status, headers, data):
            self.status, self.headers, self._data = status, headers, data

        async def body(self):
            bodies_read.append(self.status)
            return self._data

        async def dispose(self):
            disposed.append(self.status)

    queue = [
        Resp(302, {"location": "/final.png"}, b""),
        Resp(200, {"content-type": "image/png", "content-length": f" {server_web.MAX_IMAGE_BYTES + 1} "}, b"\x89PNG"),
        Resp(200, {"content-type": "image/png"}, b"\x89PNG" + b"x" * 100),
    ]

    class Requests:
        async def get(self, url, headers, max_redirects, timeout):
            return queue.pop(0)

    class Context:
        request = Requests()

    with pytest.raises(server_web.WebError, match="larger than 32 MB"):
        asyncio.run(server_web._fetch_image(Context(), "https://cdn.example/start.png", "https://cdn.example/"))
    assert bodies_read == [] and disposed == [302, 200]

    data, ctype = asyncio.run(server_web._fetch_image(Context(), "https://cdn.example/ok.png", "https://cdn.example/"))
    assert ctype == "image/png" and data.startswith(b"\x89PNG")
    assert disposed == [302, 200, 200]

    monkeypatch.setattr(server_web, "MAX_IMAGE_BYTES", 2 * 1024 * 1024)
    queue.append(Resp(200, {"content-type": "image/gif"}, b"GIF89a" + b"x" * (2 * 1024 * 1024)))
    with pytest.raises(server_web.WebError, match="larger than 2 MB"):
        asyncio.run(server_web._fetch_image(Context(), "https://cdn.example/over.gif", "https://cdn.example/"))
    assert disposed == [302, 200, 200, 200]


def _fake_browser(monkeypatch, requests):
    """A _Browser whose page, once navigated, makes `requests` ((url, is_main_navigation) after the page's own);
    returns it and what the guard did with each request: ("sent", authorization) or ("blocked", None)."""
    monkeypatch.setattr(server_web, "local_networks", lambda: [])
    monkeypatch.setattr(server_web, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(server_web, "HOST_INTERVAL_SECONDS", 0)

    async def page_content(page):   # the real one imports playwright, which CI does not install
        return await page.content()
    monkeypatch.setattr(server_web, "_stable_content", page_content)
    outcome: Dict[str, Any] = {}
    guard: List[Any] = []

    class Route:
        def __init__(self, url, navigation):
            main = type("Frame", (), {"parent_frame": None})()
            self.request = type("Req", (), {"url": url, "resource_type": "document", "headers": {"accept": "*/*"}, "frame": main,
                                            "is_navigation_request": lambda self, n=navigation: n})()

        async def continue_(self, headers=None):
            outcome[self.request.url] = ("sent", (headers or {}).get("authorization"))

        async def abort(self, reason):
            outcome[self.request.url] = ("blocked", None)

    class Page:
        url = ""

        async def goto(self, url, wait_until, timeout):
            Page.url = url
            for u, navigation in [(url, True)] + requests:
                await guard[0](Route(u, navigation))

        async def content(self):
            return "<html><body><p>text</p></body></html>"

    class Context:
        async def route(self, pattern, fn):
            guard.append(fn)

        async def new_page(self):
            return Page()

        async def close(self):
            pass

    class Browser:
        async def new_context(self, **kwargs):
            return Context()
    browser = server_web._Browser()

    async def get():
        return Browser()
    monkeypatch.setattr(browser, "get", get)
    return browser, outcome


def test_the_browser_sends_lan_credentials_to_that_host_only_and_blocks_other_lan_hosts(monkeypatch):
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20", "router.example": "192.168.1.1", "cdn.example": "93.184.216.40"})
    monkeypatch.setattr(server_web, "WEB_LAN_CREDENTIALS", {("nas.example", 8080): "Basic cmVhZGVyOnB3"})
    browser, outcome = _fake_browser(monkeypatch, [("https://cdn.example/a.css", False), ("http://router.example/admin", False)])
    lan = server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1"])
    asyncio.run(browser.page_html("http://nas.example:8080/pages/1", lan))
    assert outcome == {"http://nas.example:8080/pages/1": ("sent", "Basic cmVhZGVyOnB3"),
                       "https://cdn.example/a.css": ("sent", None),
                       "http://router.example/admin": ("blocked", None)}


def test_a_public_page_read_in_the_same_turn_gets_no_lan_access(monkeypatch):
    """The turn's LAN host opens for its own page only: a public page's <img> or form to it is blocked, without credentials."""
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20", "site.example.com": "93.184.216.41"})
    monkeypatch.setattr(server_web, "WEB_LAN_CREDENTIALS", {("nas.example", 8080): "Basic cmVhZGVyOnB3"})
    browser, outcome = _fake_browser(monkeypatch, [("http://nas.example:8080/delete?id=1", False)])
    monkeypatch.setattr(server_web, "_browser", browser)
    monkeypatch.setattr(server_web, "_page_cache", server_web.OrderedDict())
    lan = server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1", "https://site.example.com/post"])
    asyncio.run(server_web.web_read("owner", "https://site.example.com/post", lan))
    assert outcome["http://nas.example:8080/delete?id=1"] == ("blocked", None)


def test_a_lan_page_that_navigates_away_hands_no_lan_access_to_the_next_page(monkeypatch):
    _resolves_to(monkeypatch, {"nas.example": "192.168.1.20", "site.example.com": "93.184.216.41"})
    monkeypatch.setattr(server_web, "WEB_LAN_CREDENTIALS", {("nas.example", 8080): "Basic cmVhZGVyOnB3"})
    browser, outcome = _fake_browser(monkeypatch, [("https://site.example.com/landing", True), ("http://nas.example:8080/media/1", False)])
    lan = server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1"])
    asyncio.run(browser.page_html("http://nas.example:8080/pages/1", lan))
    assert outcome["https://site.example.com/landing"] == ("sent", None)
    assert outcome["http://nas.example:8080/media/1"] == ("blocked", None)


_SHELL = "<html><head><title>A post</title></head><body><p>Back to the list</p><iframe src='/frames/1/post.html'></iframe></body></html>"
_POST = ("<html><body><p>The garden gate was open when the rain started.</p>"
         + "".join(f"<img src='img/{n}.jpg' width='800' height='600'>" for n in range(1, 6)) + "</body></html>")


def test_a_page_whose_post_is_in_a_same_origin_frame_is_read_from_that_frame():
    url, html = server_web.content_frame("http://nas.example:8080/pages/1", _SHELL,
                                         [("http://nas.example:8080/frames/1/post.html", _POST)])
    title, paragraphs, images = server_web.readable_paragraphs(html, url)
    assert url == "http://nas.example:8080/frames/1/post.html"
    assert title == "A post"   # the frame has no title of its own
    assert "The garden gate was open when the rain started." in paragraphs
    assert [i["url"] for i in images] == [f"http://nas.example:8080/frames/1/img/{n}.jpg" for n in range(1, 6)]


def test_a_page_with_its_own_content_or_a_foreign_frame_is_read_as_itself():
    long_page = "<html><body>" + "<p>The garden gate was open when the rain started.</p>" * 10 + "</body></html>"
    assert server_web.content_frame("https://site.example.com/a", long_page,
                                    [("https://site.example.com/f", _POST)]) == ("https://site.example.com/a", long_page)
    assert server_web.content_frame("https://site.example.com/a", _SHELL, []) == ("https://site.example.com/a", _SHELL)
    empty = "<html><body><p>ad</p></body></html>"
    assert server_web.content_frame("https://site.example.com/a", _SHELL,
                                    [("https://site.example.com/f", empty)]) == ("https://site.example.com/a", _SHELL)


def test_only_the_pages_own_origin_frames_directly_inside_it_are_offered():
    def frame(url, parent):
        return type("Frame", (), {"url": url, "parent_frame": parent, "content": lambda self, u=url: _async(u)})()

    async def _async(value):
        return value
    main = frame("http://nas.example:8080/pages/1", None)
    own = frame("http://nas.example:8080/frames/1/post.html", main)
    page = type("Page", (), {"url": main.url, "frames": [main, own,
                                                          frame("http://nas.example:9090/x", main),
                                                          frame("https://nas.example:8080/x", main),
                                                          frame("http://cdn.example/x", main),
                                                          frame("http://nas.example:8080/inner", own)]})()
    assert asyncio.run(server_web._same_origin_frames(page)) == [(own.url, own.url)]


def test_a_search_page_is_never_read_from_a_frame(monkeypatch):
    _resolves_to(monkeypatch, {"site.example.com": "93.184.216.41"})
    browser, _ = _fake_browser(monkeypatch, [])

    async def frames(page):
        return [("https://site.example.com/frames/1/post.html", _POST)]
    monkeypatch.setattr(server_web, "_same_origin_frames", frames)
    assert asyncio.run(browser.page_html("https://site.example.com/a"))[0] == "https://site.example.com/frames/1/post.html"
    assert asyncio.run(browser.page_html("https://site.example.com/a", frames=False))[0] == "https://site.example.com/a"


def test_a_navigation_while_the_frames_are_read_does_not_relabel_the_snapshot(monkeypatch):
    """The final URL is the one the HTML snapshot was taken at, not where the page went while its frames were read."""
    _resolves_to(monkeypatch, {"site.example.com": "93.184.216.41"})
    browser, _ = _fake_browser(monkeypatch, [])
    offered: List[Any] = []

    async def frames(page):   # the main frame commits a navigation while a frame's content is awaited
        await asyncio.sleep(0)
        type(page).url = "https://site.example.com/after-redirect"
        return list(offered)
    monkeypatch.setattr(server_web, "_same_origin_frames", frames)
    assert asyncio.run(browser.page_html("https://site.example.com/a")) == \
        ("https://site.example.com/a", "<html><body><p>text</p></body></html>")
    offered.append(("https://site.example.com/f", "<html><body><p>ad</p></body></html>"))   # a frame too thin to be read
    assert asyncio.run(browser.page_html("https://site.example.com/a"))[0] == "https://site.example.com/a"


def test_lan_links_are_off_behind_a_proxy(monkeypatch):
    """The proxy resolves the name itself: the local check would not bind where the credentials go."""
    monkeypatch.setattr(server_web, "WEB_LAN_LINK_USERS", frozenset({"owner"}))
    monkeypatch.setattr(server_web, "WEB_PROXY", "socks5://127.0.0.1:9050")
    assert server_web.user_lan_hosts("owner", ["http://nas.example:8080/pages/1"]) == frozenset()


def test_the_runs_web_port_opens_lan_hosts_from_the_users_links_only(monkeypatch):
    import server_runs
    seen = []

    async def fake_read(username, url, lan=frozenset()):
        seen.append(lan)
        return {"url": url}
    monkeypatch.setattr(server_web, "web_read", fake_read)
    monkeypatch.setattr(server_web, "WEB_LAN_LINK_USERS", frozenset({"u"}))
    urls = ["http://nas.example:8080/pages/1"]
    port = server_runs._WebPort("u", lambda: urls)
    asyncio.run(port.read("http://nas.example:8080/pages/1"))
    urls.append("https://site.example.com/a")   # a steered message's link counts from then on
    asyncio.run(port.read("https://site.example.com/a"))
    assert seen == [frozenset({("nas.example", 8080)}), frozenset({("nas.example", 8080), ("site.example.com", 443)})]
    asyncio.run(server_runs._WebPort("other", lambda: urls).read("http://nas.example:8080/pages/1"))
    assert seen[-1] == frozenset()


def test_the_user_agent_is_chromiums_own_without_headless():
    ua = server_web.chromium_user_agent("140.0.7339.16")
    assert "Chrome/140.0.0.0" in ua and "Headless" not in ua and "X11; Linux x86_64" in ua


def test_readable_paragraphs_drop_navigation_and_scripts():
    pytest.importorskip("bs4")
    html = """<html><head><title> 雾港旧事 </title><script>var x=1</script></head><body>
      <nav><a href="/">首页</a><a href="/a">分类</a></nav>
      <h1>第一章</h1><p>林舟睁开眼。</p><p>天亮了。</p><div><p>他起身。</p></div>
      <footer>版权所有</footer></body></html>"""
    title, paras, images = server_web.readable_paragraphs(html)
    assert title == "雾港旧事"
    assert paras == ["# 第一章", "林舟睁开眼。", "天亮了。", "他起身。"]
    assert images == []


def test_readable_paragraphs_number_the_images_where_they_sit():
    pytest.importorskip("bs4")
    html = """<html><body><h1>文章</h1><p>第一段。</p>
      <img src="/img/a.jpg" alt=" 封面 "><p>第二段。<img data-src="//cdn.example.org/b.webp"></p>
      <img data-lazy="https://site.example.org/c.png"><img src="/icons/like.png" width="16" height="16"><img src="/logo.svg">
      <img src="data:image/gif;base64,R0lG"><img src="/img/a.jpg"></body></html>"""
    _, paras, images = server_web.readable_paragraphs(html, "https://site.example.org/articles/1")
    assert paras == ["# 文章", "第一段。", "[image 1: 封面]", "第二段。", "[image 2]", "[image 3]"]
    assert images == [{"n": 1, "url": "https://site.example.org/img/a.jpg", "alt": "封面"}, {"n": 2, "url": "https://cdn.example.org/b.webp", "alt": ""},
                      {"n": 3, "url": "https://site.example.org/c.png", "alt": ""}]


def test_shrink_image_bounds_the_longest_side_and_flattens_alpha():
    Image = pytest.importorskip("PIL.Image")
    import io
    buf = io.BytesIO()
    Image.new("RGBA", (3000, 1500), (255, 0, 0, 128)).save(buf, "PNG")
    small, mime = server_web.shrink_image(buf.getvalue(), "image/png")
    assert mime == "image/jpeg" and len(small) < len(buf.getvalue())
    with Image.open(io.BytesIO(small)) as im:
        assert im.size == (1200, 600) and im.mode == "RGB"
    with pytest.raises(server_web.WebError):
        server_web.shrink_image(b"not an image" * 200_000, "application/octet-stream")


def test_shrink_image_reads_only_the_four_web_formats_by_their_header():
    Image = pytest.importorskip("PIL.Image")
    import io
    for fmt in ("JPEG", "PNG", "GIF", "WEBP"):
        buf = io.BytesIO()
        Image.new("RGB", (40, 30), (0, 128, 255)).save(buf, fmt)
        assert server_images.image_format(buf.getvalue()) == fmt
        small, mime = server_web.shrink_image(buf.getvalue(), "application/octet-stream")
        assert mime == "image/jpeg" and small[:3] == b"\xff\xd8\xff"
    buf = io.BytesIO()
    Image.new("RGB", (40, 30)).save(buf, "BMP")
    # A streaming manifest, a playlist, an SVG, a BMP: refused whatever the Content-Type says.
    for body in (b'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><BaseURL>http://192.0.2.1/</BaseURL></Period></MPD>',
                 b"#EXTM3U\n#EXTINF:1,\nhttp://192.0.2.1/x.ts\n", b'<svg xmlns="http://www.w3.org/2000/svg"/>', buf.getvalue()):
        assert server_images.image_format(body) is None
        with pytest.raises(server_web.WebError, match="not a JPEG"):
            server_web.shrink_image(body, "image/png")


def test_shrink_image_refuses_a_header_that_lies_and_a_pixel_bomb():
    Image = pytest.importorskip("PIL.Image")
    import io
    with pytest.raises(server_web.WebError, match="could not be read"):
        server_web.shrink_image(b"\x89PNG\r\n\x1a\n" + b"garbage" * 100, "image/png")
    buf = io.BytesIO()
    Image.new("1", (8000, 6000)).save(buf, "PNG")  # 48M pixels in a few KB
    assert len(buf.getvalue()) < 100_000
    with pytest.raises(server_web.WebError, match="pixels"):
        server_web.shrink_image(buf.getvalue(), "image/png")


def animated_gif(w: int, h: int, frames: int, duration: int = 70) -> bytes:
    """An invented animation: a square that moves one step a frame."""
    from PIL import Image, ImageDraw
    import io
    out = []
    for i in range(frames):
        im = Image.new("RGB", (w, h), (20, 40, 60))
        ImageDraw.Draw(im).rectangle((i * w // (frames + 1), h // 4, i * w // (frames + 1) + w // 5, h // 2), fill=(250, 200, 0))
        out.append(im.convert("P", palette=Image.Palette.ADAPTIVE))
    buf = io.BytesIO()
    out[0].save(buf, "GIF", save_all=True, append_images=out[1:], duration=duration, loop=0)
    return buf.getvalue()


def test_shrink_image_keeps_an_animated_gif_moving_for_a_chapter_and_still_for_a_model():
    Image = pytest.importorskip("PIL.Image")
    import io
    data = animated_gif(300, 200, 6)
    moving, mime = server_web.shrink_image(data, "image/gif", animate=True)
    assert (moving, mime) == (data, "image/gif")      # it fits: kept as it came, every frame read by Pillow
    still, mime = server_web.shrink_image(data, "image/gif")
    assert mime == "image/jpeg"                        # view_images and every other caller: the first frame
    with Image.open(io.BytesIO(still)) as im:
        assert im.size == (300, 200)
    one = io.BytesIO()
    Image.new("RGB", (40, 30), (0, 128, 255)).save(one, "GIF")
    assert server_web.shrink_image(one.getvalue(), "", animate=True)[1] == "image/jpeg"   # not animated


def test_shrink_image_resizes_a_large_animation_frame_by_frame():
    Image = pytest.importorskip("PIL.Image")
    import io
    data = animated_gif(1600, 800, 5, duration=120)
    moving, mime = server_web.shrink_image(data, "image/gif", animate=True)
    assert mime == "image/gif"
    with Image.open(io.BytesIO(moving)) as im:
        assert im.size == (1200, 600) and im.n_frames == 5
        assert im.info.get("duration") == 120 and im.info.get("loop") == 0


def test_shrink_image_keeps_an_animation_past_its_bounds_as_a_still(monkeypatch):
    pytest.importorskip("PIL.Image")
    data = animated_gif(300, 200, 6)
    monkeypatch.setattr(server_images, "MAX_ANIMATION_FRAMES", 5)
    assert server_web.shrink_image(data, "", animate=True)[1] == "image/jpeg"
    monkeypatch.setattr(server_images, "MAX_ANIMATION_FRAMES", 400)
    monkeypatch.setattr(server_images, "MAX_ANIMATION_DECODED_PIXELS", 300 * 200 * 5)
    assert server_web.shrink_image(data, "", animate=True)[1] == "image/jpeg"
    monkeypatch.setattr(server_images, "MAX_ANIMATION_DECODED_PIXELS", 200_000_000)
    monkeypatch.setattr(server_images, "MAX_ANIMATION_BYTES", len(data) - 1)   # too big to keep, and resizing would not shrink it
    monkeypatch.setattr(server_images, "MIN_ANIMATION_SIDE", 1000)
    assert server_web.shrink_image(data, "", animate=True)[1] == "image/jpeg"


def test_an_animation_with_a_broken_later_frame_is_kept_as_its_first_frame():
    Image = pytest.importorskip("PIL.Image")
    import io
    data = animated_gif(300, 200, 6)
    broken = data[:len(data) * 2 // 3] + b"\x00" * 50 + b";"
    small, mime = server_web.shrink_image(broken, "", animate=True)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(small)) as im:
        assert im.size == (300, 200)


def oversized_frame_gif(screen: int, frame: int, frames: int, tall: int = 1) -> bytes:
    """A GIF whose frames after the first declare an extent past its logical screen (hand-built: Pillow writes none)."""
    import struct
    def lzw_solid(n: int) -> bytes:
        # Minimum code size 2: clear (4), then single-pixel codes of colour 0, re-cleared before codes grow past 3 bits.
        bits, out, acc, nb = [], bytearray(), 0, 0
        codes = [4]
        for k in range(n):
            codes.append(0)
            if (k + 1) % 2 == 0:
                codes.append(4)
        codes.append(5)
        for c in codes:
            acc |= c << nb
            nb += 3
            while nb >= 8:
                out.append(acc & 0xFF); acc >>= 8; nb -= 8
        if nb:
            out.append(acc & 0xFF)
        blocks = b"".join(bytes([len(out[i:i + 255])]) + bytes(out[i:i + 255]) for i in range(0, len(out), 255))
        return b"\x02" + blocks + b"\x00"
    gif = b"GIF89a" + struct.pack("<HHBBB", screen, screen, 0x80, 0, 0) + b"\x00\x00\x00\xff\xff\xff"
    gif += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    for i in range(frames):
        w = screen if i == 0 else frame
        gif += b"\x21\xf9\x04\x00\x05\x00\x00\x00"
        # A later frame may claim `tall` rows while its data holds one: Pillow sizes the canvas from the claim.
        gif += b"\x2c" + struct.pack("<HHHHB", 0, 0, w, 1 if i == 0 else tall, 0) + lzw_solid(w)
    return gif + b";"


def test_a_gif_whose_later_frame_reaches_past_its_screen_is_kept_still():
    Image = pytest.importorskip("PIL.Image")
    import io
    data = oversized_frame_gif(200, 3000, 3)
    with Image.open(io.BytesIO(data)) as im:
        im.seek(1)
        assert im.size[0] == 3000          # Pillow grew the canvas: the case the bounds must see
    small, mime = server_web.shrink_image(data, "", animate=True)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(small)) as im:
        assert im.size == (200, 200)       # the declared screen, not the grown canvas


def test_the_decode_estimate_does_not_refuse_a_gif_whose_second_frame_claims_a_huge_canvas():
    pytest.importorskip("PIL.Image")
    data = oversized_frame_gif(200, 20000, 2, tall=20000)   # 400M pixels: Pillow refuses it as a bomb once seeked
    assert server_web.image_decode_cost(data, server_web.IMAGE_MAX_SIDE, True) >= server_images.ANIMATION_EXTRA_BYTES
    assert server_web.shrink_image(data, "", animate=True)[1] == "image/jpeg"


def test_a_transparent_animation_too_large_to_animate_is_still_imported_as_a_still():
    Image = pytest.importorskip("PIL.Image")
    import io
    frames = [Image.new("RGBA", (4000, 4000), (255, 0, 0, 0)), Image.new("RGBA", (4000, 4000), (0, 0, 255, 255))]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buf.getvalue()
    assert server_web.image_decode_cost(data, server_web.IMAGE_MAX_SIDE, True) == server_web.image_decode_cost(data)
    assert server_web.shrink_image(data, "", animate=True)[1] == "image/jpeg"


def test_image_decode_cost_reserves_an_animation_only_when_it_will_be_kept_moving():
    pytest.importorskip("PIL.Image")
    data = animated_gif(300, 200, 6)
    still = server_web.image_decode_cost(data)
    assert server_web.image_decode_cost(data, server_web.IMAGE_MAX_SIDE, True) == still + server_images.ANIMATION_EXTRA_BYTES


def animated_webp(w: int, h: int, frames: int, duration: int = 70) -> bytes:
    """The same invented animation as an animated WebP (what an image CDN answers for a .gif when asked for image/webp)."""
    from PIL import Image
    import io
    with Image.open(io.BytesIO(animated_gif(w, h, frames, duration))) as im:
        out = []
        for i in range(frames):
            im.seek(i)
            out.append(im.convert("RGBA"))
    buf = io.BytesIO()
    out[0].save(buf, "WEBP", save_all=True, append_images=out[1:], duration=duration, loop=0)
    return buf.getvalue()


def test_an_animated_webp_stays_animated_for_a_chapter_and_still_for_a_model():
    Image = pytest.importorskip("PIL.Image")
    import io
    data = animated_webp(126, 224, 6)
    assert server_web.shrink_image(data, "image/webp", animate=True) == (data, "image/webp")
    assert server_web.shrink_image(data, "image/webp")[1] == "image/jpeg"
    assert server_web.image_decode_cost(data, server_web.IMAGE_MAX_SIDE, True) == server_web.image_decode_cost(data) + server_images.ANIMATION_EXTRA_BYTES
    big = animated_webp(1600, 800, 4, duration=120)
    moving, mime = server_web.shrink_image(big, "", animate=True)
    assert mime == "image/webp"
    with Image.open(io.BytesIO(moving)) as im:
        assert im.format == "WEBP" and im.size == (1200, 600) and im.n_frames == 4 and im.info.get("loop") == 0
        im.load()                                      # a WebP reports a frame's duration once it is decoded
        assert im.info.get("duration") == 120
    one = io.BytesIO()
    Image.new("RGB", (40, 30), (0, 128, 255)).save(one, "WEBP")
    assert server_web.shrink_image(one.getvalue(), "", animate=True)[1] == "image/jpeg"   # a still WebP: as before
    assert server_web.image_decode_cost(one.getvalue(), server_web.IMAGE_MAX_SIDE, True) == server_web.image_decode_cost(one.getvalue())


def _large_synthetic_gif(w: int = 800, h: int = 600, frames: int = 16) -> bytes:
    """A genuine multi-frame Pillow GIF (> 8 MB) built from synthetic per-frame bytes."""
    import io
    import os
    from PIL import Image
    palette = [i % 256 for i in range(768)]
    imgs = []
    for _ in range(frames):
        im = Image.frombytes("P", (w, h), os.urandom(w * h))
        im.putpalette(palette)
        imgs.append(im)
    buf = io.BytesIO()
    imgs[0].save(buf, "GIF", save_all=True, append_images=imgs[1:], duration=80, loop=0)
    return buf.getvalue()


def test_shrink_image_still_path_decodes_only_frame_zero_of_an_animated_gif(monkeypatch):
    from PIL import GifImagePlugin, Image
    import io
    data = animated_gif(300, 200, 10)
    seeks = []
    real_seek = GifImagePlugin.GifImageFile._seek

    def spy(self, frame, update_image=True):
        seeks.append(frame)
        return real_seek(self, frame, update_image)

    monkeypatch.setattr(GifImagePlugin.GifImageFile, "_seek", spy)
    still, mime = server_web.shrink_image(data, "image/gif", server_web.VIEW_IMAGE_MAX_SIDE, animate=False)
    assert mime == "image/jpeg" and seeks == [0]
    with Image.open(io.BytesIO(still)) as im:
        assert im.size == (300, 200)


def test_large_animated_gif_over_8mb_works_in_view_images_and_web_images(monkeypatch):
    from PIL import GifImagePlugin, Image
    import io
    data = _large_synthetic_gif(800, 600, 16)
    assert 8 * 1024 * 1024 < len(data) < server_web.MAX_IMAGE_BYTES
    disposed = []

    class Resp:
        status = 200
        headers = {"content-type": "image/gif", "content-length": str(len(data))}

        async def body(self):
            return data

        async def dispose(self):
            disposed.append(1)

    class Requests:
        async def get(self, url, headers, max_redirects, timeout):
            return Resp()

    class Context:
        request = Requests()

        async def close(self):
            pass

    class Chromium:
        async def new_context(self, **kwargs):
            return Context()

    class Browser:
        user_agent = "Chromium/1"

        async def get(self):
            return Chromium()

        async def host_blocked(self, host, port=None, lan=frozenset()):
            return False

        async def page_html(self, url, lan=frozenset(), frames=True):
            return url, "<html><body><p>Paragraph text.</p><img src='https://cdn.example/large.gif' width='800'></body></html>"

    monkeypatch.setattr(server_web, "_browser", Browser())
    monkeypatch.setattr(server_web, "_page_cache", server_web.OrderedDict())
    monkeypatch.setattr(server_web, "available", lambda: True)

    seeks = []
    real_seek = GifImagePlugin.GifImageFile._seek
    monkeypatch.setattr(GifImagePlugin.GifImageFile, "_seek", lambda self, frame, update_image=True: seeks.append(frame) or real_seek(self, frame, update_image))
    viewed = asyncio.run(server_web.view_images("alice", ["https://cdn.example/large.gif"]))
    assert seeks == [0]
    assert viewed[0]["dataUrl"].startswith("data:image/jpeg;base64,")
    assert viewed[0]["bytes"] < 1024 * 1024
    with Image.open(io.BytesIO(base64.b64decode(viewed[0]["dataUrl"].split(",", 1)[1]))) as im:
        assert max(im.size) <= server_web.VIEW_IMAGE_MAX_SIDE

    monkeypatch.setattr(GifImagePlugin.GifImageFile, "_seek", real_seek)
    fetched = asyncio.run(server_web.web_images("alice", "https://site.example.com/post", [1]))
    assert fetched[0]["dataUrl"].startswith("data:image/gif;base64,")
    assert fetched[0]["bytes"] <= server_images.MAX_ANIMATION_BYTES
    with Image.open(io.BytesIO(base64.b64decode(fetched[0]["dataUrl"].split(",", 1)[1]))) as im:
        assert im.format == "GIF" and im.n_frames == 16
    assert len(disposed) == 2


def test_a_model_is_shown_a_gif_as_a_still():
    from wc_agent.tools.web import stills_for_model

    class Vision:
        def __init__(self):
            self.asked = []

        async def view(self, srcs):
            self.asked.append(srcs)
            return [{"dataUrl": "data:image/jpeg;base64,U1RJTEw="} for _ in srcs]

    class Ctx:
        vision = Vision()

    urls = ["data:image/png;base64,UE5H", "data:image/gif;base64,R0lG", "data:image/webp;base64,UklG"]
    assert asyncio.run(stills_for_model(Ctx(), urls)) == ["data:image/png;base64,UE5H", "data:image/jpeg;base64,U1RJTEw=", "data:image/jpeg;base64,U1RJTEw="]
    assert Ctx.vision.asked == [["data:image/gif;base64,R0lG", "data:image/webp;base64,UklG"]]


LITE_HTML = """<html><body><table>
<tr class="result-sponsored"><td><a class="result-link" href="https://ads.example/x">Ad</a></td></tr>
<tr class="result-sponsored"><td class="result-snippet">buy now</td></tr>
<tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fbook&rut=1">雾港旧事 小说</a></td></tr>
<tr><td class="result-snippet">  一部 网络小说  </td></tr>
<tr><td><a class="result-link" href="https://example.com/b">第二个</a></td></tr>
<tr><td class="result-snippet">second</td></tr>
</table></body></html>"""


def test_search_results_are_parsed_with_ads_skipped_and_redirects_unwrapped():
    pytest.importorskip("bs4")
    results = server_web.parse_search_results(LITE_HTML, 8)
    assert results == [{"title": "雾港旧事 小说", "url": "https://example.org/book", "snippet": "一部 网络小说"},
                       {"title": "第二个", "url": "https://example.com/b", "snippet": "second"}]
    assert len(server_web.parse_search_results(LITE_HTML, 1)) == 1


def test_a_bot_check_is_recognized():
    assert server_web.is_challenge_page('<div class="anomaly-modal">x</div>')
    assert not server_web.is_challenge_page(LITE_HTML)


def test_a_site_bot_check_is_told_from_a_page_that_mentions_one():
    assert server_web.is_bot_check("<title>Just a moment...</title><div id=challenge-platform></div>", ["Just a moment..."])
    assert not server_web.is_bot_check("<p>an ordinary page</p>", ["an ordinary page"])
    # A long article that embeds a captcha in its comment form is the page, not a check.
    assert not server_web.is_bot_check('<div class="g-recaptcha"></div>', ["正文" * 1000])


def test_page_links_are_absolute_deduplicated_and_marked_same_site():
    pytest.importorskip("bs4")
    html = ('<a href="/c1">第一章</a><a href="c1#top">again</a><a href="https://m.book.example.com/c2">第二章</a>'
            '<a href="https://other.example.net/x">外站</a><a href="javascript:void(0)">js</a><a href="mailto:a@b.c">mail</a><a href="#">top</a>')
    links = server_web.page_links(html, "https://book.example.com/index.html")
    assert [(l["url"], l["text"], l["sameSite"]) for l in links] == [
        ("https://book.example.com/c1", "第一章", True), ("https://m.book.example.com/c2", "第二章", True), ("https://other.example.net/x", "外站", False)]
    assert [l["n"] for l in links] == [1, 2, 3]
    # On a table of contents, the site menu goes behind the chapter links.
    toc = server_web.page_links('<nav><a href="/">首页</a><a href="/top">排行</a></nav><ul><li><a href="/c1">第一章</a></li></ul>',
                                "https://book.example.com/b/")
    assert [(l["n"], l["text"], l["chrome"]) for l in toc] == [(1, "第一章", False), (2, "首页", True), (3, "排行", True)]


def test_a_long_link_list_is_paged():
    from wc_agent.tools.web import LISTED_LINKS, render_links
    page = {"links": [{"n": i, "url": f"https://site.example.com/{i}", "text": f"第{i}章", "sameSite": True} for i in range(1, 151)]}
    first = render_links(page, "site")
    assert f"L{LISTED_LINKS} 第{LISTED_LINKS}章" in first and f"L{LISTED_LINKS + 1} " not in first
    assert f"pass links_from={LISTED_LINKS + 1}" in first
    last = render_links(page, "site", 121)
    assert "L121 第121章" in last and "L150 第150章" in last and "links_from" not in last


def test_visits_to_one_host_are_spaced_but_other_hosts_are_not(monkeypatch):
    clock = {"t": 100.0}
    slept: List[float] = []

    async def fake_sleep(seconds):
        slept.append(round(seconds, 3))
        clock["t"] += seconds
    monkeypatch.setattr(server_web.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(server_web.asyncio, "sleep", fake_sleep)
    browser = server_web._Browser()

    async def visits():
        await browser.host_turn("a.example")
        clock["t"] += 0.25
        await browser.host_turn("a.example")
        await browser.host_turn("b.example")
    asyncio.run(visits())
    assert slept == [server_web.HOST_INTERVAL_SECONDS - 0.25]


# ── storage and endpoints ─────────────────────────────────────────────────────

def test_decode_text_handles_the_encodings_chinese_txt_files_come_in():
    text = "第一章 开端\n　　林舟睁开眼。"
    assert server_attachments.decode_text(text.encode("utf-8")) == text
    assert server_attachments.decode_text(b"\xef\xbb\xbf" + text.encode("utf-8")) == text
    assert server_attachments.decode_text(text.encode("gb18030")) == text
    assert server_attachments.decode_text("第一章 開端\n　　林舟睜開眼。".encode("big5")) == "第一章 開端\n　　林舟睜開眼。"


def test_upload_list_read_and_delete_through_the_endpoints(book):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server

    client = TestClient(api_server.app)
    client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
    headers = {"x-csrf-token": "tok-1", "content-type": "application/octet-stream"}
    raw = long_text(3, 4, 20).encode("gb18030")
    res = client.post("/api/books/book-1/attachments?name=雾港旧事.txt", content=raw, headers=headers)
    assert res.status_code == 200, res.text
    meta = res.json()["attachment"]
    assert meta["ref"] == "A1" and meta["name"] == "雾港旧事.txt" and meta["paragraphs"] == 15 and len(meta["sections"]) == 3

    second = client.post("/api/books/book-1/attachments?name=notes.md", content="# 设定\n\n林舟：主角".encode(), headers=headers).json()["attachment"]
    assert second["ref"] == "A2"
    listed = client.get("/api/books/book-1/attachments").json()["attachments"]
    assert [a["ref"] for a in listed] == ["A1", "A2"]

    text = client.get(f"/api/books/book-1/attachments/{meta['id']}/text").json()["text"]
    assert text.startswith("第一章 第1回的故事") and len(attachment_paragraphs(text)) == 15

    assert client.post("/api/books/book-1/attachments?name=x.pdf", content=b"%PDF", headers=headers).status_code == 400
    assert client.post("/api/books/nope/attachments?name=x.txt", content=b"abc", headers=headers).status_code == 404
    assert client.post("/api/books/book-1/attachments?name=x.txt", content=b"  \n", headers=headers).status_code == 400

    assert client.delete(f"/api/books/book-1/attachments/{meta['id']}", headers={"x-csrf-token": "tok-1"}).status_code == 200
    listed = client.get("/api/books/book-1/attachments").json()["attachments"]
    assert [(a["ref"], a["name"]) for a in listed] == [("A1", "notes.md")]
    assert client.get(f"/api/books/book-1/attachments/{meta['id']}/text").status_code == 404


# ── a server run ──────────────────────────────────────────────────────────────

def test_a_server_run_lists_and_reads_an_attachment_but_never_sends_it_whole(book, monkeypatch):  # noqa: F811
    server_attachments.store_attachment("alice", "book-1", "雾港旧事.txt", long_text().encode("utf-8"))
    monkeypatch.setattr(server_web, "available", lambda: False)
    provider = Scripted([
        {"text": "", "calls": [("c1", "read_chapter", json.dumps({"chapters": ["A1"], "section": "第三十章"}, ensure_ascii=False))]},
        "第三十章讲的是第30回的故事。\n<doc_status>unchanged</doc_status>",
    ])
    monkeypatch.setattr(server_generation, "_dispatch_provider", provider)

    async def main():
        run = book.submit("alice", "book-1", request("第三十章讲了什么？"))
        await settle(run)
        return run
    run = asyncio.run(main())
    assert run.status == "done", run.error
    first = provider.requests[0]
    last_user = first["messages"][-1]["content"]
    assert 'ATTACHMENTS' in last_user and 'A1 "雾港旧事.txt"' in last_user
    whole = json.dumps(first["messages"], ensure_ascii=False)
    assert "〔30-1〕" not in whole and len(whole) < 60_000
    tools = [t.get("name") or t.get("function", {}).get("name") for t in (first["config"].get("tools") or [])]
    assert "read" in tools and "list" in tools and "read_chapter" not in tools and "web_search" not in tools
    second = json.dumps(provider.requests[1]["messages"], ensure_ascii=False)
    assert "〔30-1〕" in second and "〔31-1〕" not in second


# ── analyze_book on part of an attachment, and what it costs ─────────────────

class _AnalyzeSpy:
    def __init__(self, plan=None):
        self.seen = []
        self._plan = plan

    async def run(self, task, chapters, on_progress):
        self.seen.extend(chapters)
        return {"notes": "笔记。", "batches": 1, "total": 1, "stopped": False}


class _AnalyzeSpyWithPlan(_AnalyzeSpy):
    def plan(self, task, chapters):
        return self._plan


def test_analyze_reads_only_the_sections_or_paragraphs_named():
    fake = book_with_long_text()
    spy = _AnalyzeSpy()
    fake.ctx.analyze = spy
    # Eleven sections (~55k characters): more than one read, so it is read for the task.
    out = run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"], "section": "第十–二十章"}, fake.ctx)
    assert out["ok"] and "A1 第十–二十章" in out["trace"]
    titles = [c["title"].split(" — ")[1].split(" (")[0] for c in spy.seen]
    assert titles[0] == "第十章 第10回的故事" and titles[-1] == "第二十章 第20回的故事" and len(titles) == 11
    spy2 = _AnalyzeSpy()
    fake.ctx.analyze = spy2
    out = run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"], "paragraphs": "52-500"}, fake.ctx)
    text = "\n".join(c["content"] for c in spy2.seen)
    assert out["ok"] and "A1 ¶52–500" in out["trace"] and "〔2-1〕" in text and "〔1-50〕" not in text and "〔11-1〕" not in text
    assert "has no section matching" in run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"], "section": "第九十九章"}, fake.ctx)["content"]
    assert "names a part of an attachment" in run_tool(analyze_book_tool, {"task": "t", "chapters": ["2"], "section": "第一章"}, fake.ctx)["content"]


def test_analyze_asks_first_past_the_token_line():
    fake = book_with_long_text()
    spy = _AnalyzeSpyWithPlan({"calls": 11, "inputTokens": 1_500_000, "batchChars": 140_000})
    fake.ctx.analyze = spy
    first = run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"]}, fake.ctx)
    assert not first["ok"] and "1500000 input tokens in 11 model calls" in first["content"] and "ask_user" in first["content"]
    assert first["trace"] == "📚 read for a task: A1 ≈ 1500k tokens in 11 calls — asks first" and spy.seen == []
    assert run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"], "confirmed": True}, fake.ctx)["ok"] and spy.seen


def test_batches_stay_under_groks_price_line_for_chinese_text():
    from wc_agent.polish import ANALYZE_CONFIRM_TOKENS, plan_analysis
    chapters = [{"id": f"c{i}", "title": f"第{i}章", "content": "字" * 100_000} for i in range(20)]
    plan = plan_analysis("t", chapters, "grok")
    assert plan["batchChars"] == 140_000 and plan["calls"] == 20
    assert plan["inputTokens"] > ANALYZE_CONFIRM_TOKENS and plan["inputTokens"] / plan["calls"] < 200_000



# ── list (read_and_list.md §3) ────────────────────────────────────────────────

def test_list_shows_chapters_and_attachments_then_an_attachments_sections():
    fake = book_with_long_text()
    out = run_tool(list_tool, {}, fake.ctx)
    assert '#2 "第二章"' in out["content"] and 'A1 "雾港旧事.txt" — ' in out["content"] and "40 sections" in out["content"]
    assert out["trace"] == "📚 list chapters and 1 attachment"
    page = run_tool(list_tool, {"source": "A1", "from": 39}, fake.ctx)
    assert "39. ¶1939–1989 第三十九章 第39回的故事" in page["content"] and page["trace"] == "📚 list A1 sections 39–40 of 40"
    run = run_tool(list_tool, {"source": "A1", "section": "第十–十二章"}, fake.ctx)
    assert "1. ¶460–510 第十章 第10回的故事" in run["content"] and "第十三章" not in run["content"]
    assert run_tool(list_tool, {"source": "A1", "paragraphs": "1-60"}, fake.ctx)["trace"] == "📚 list A1 sections 1–2 of 2"


def test_list_shows_a_chapters_headings_and_answers_to_list_chapters():
    from wc_agent.registry import ToolRegistry
    from wc_agent.tools.book_reads import read_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "大纲", "content": "<h1>大纲</h1><p>a</p><h2>第一卷</h2><p>b</p>"}])
    assert "¶1 # 大纲\n¶3 # 第一卷" in run_tool(list_tool, {"source": "2"}, fake.ctx)["content"]
    registry = ToolRegistry([read_tool, list_tool])
    assert registry.get("list_chapters") is list_tool and registry.get("read_chapter") is read_tool and registry.get("analyze_book") is read_tool


# ── read with a task (read_and_list.md §2) ────────────────────────────────────

def _book_with_long_chapter() -> FakeBook:
    long = "".join(f"<p>{'长' * 1000}{i}</p>" for i in range(30))
    return FakeBook("<p>序章。</p>", chapters=[{"id": "doc-2", "title": "第一章", "content": "<p>一</p>"}, {"id": "doc-3", "title": "第三章", "content": long}])


def test_read_with_a_task_returns_text_when_it_fits_and_notes_when_it_does_not():
    fake = _book_with_long_chapter()
    spy = _AnalyzeSpy()
    fake.ctx.analyze = spy
    small = run_tool(analyze_book_tool, {"task": "t", "chapters": ["2"]}, fake.ctx)
    assert spy.seen == [] and "¶1 一" in small["content"]
    big = run_tool(analyze_book_tool, {"task": "t", "chapters": ["3"], "paragraphs": "1-25"}, fake.ctx)
    assert [c["title"] for c in spy.seen] == ["第三章 (¶1–25)"] and big["trace"] == "📚 read #3 ¶1–25 for a task — 1 part, 1 model call"
    whole = run_tool(analyze_book_tool, {"task": "t"}, fake.ctx)
    assert whole["trace"].startswith("📚 read the book for a task — 3 parts")


def test_a_cut_read_says_what_the_rest_would_cost():
    fake = _book_with_long_chapter()
    fake.ctx.analyze = _AnalyzeSpyWithPlan({"calls": 1, "inputTokens": 31_000, "batchChars": 140_000})
    out = run_tool(analyze_book_tool, {"chapters": ["3"]}, fake.ctx)
    assert out["ok"] and "Continue with chapters=[3]" in out["content"]
    assert ('[Not all of it fit in one read. To have all of it read and get notes, call read again with the same arguments and task="what the notes are for": '
            "1 batch outside the conversation, ≈31k input tokens.]") in out["content"]


def test_a_task_read_without_a_model_says_to_read_in_parts():
    fake = _book_with_long_chapter()
    out = run_tool(analyze_book_tool, {"task": "t"}, fake.ctx)
    assert not out["ok"] and "read it part by part" in out["content"]



# ── the read caps follow the model's window (read_and_list.md §2a) ───────────

def test_read_caps_follow_the_prompt_target():
    from wc_agent.tools.book_reads import read_caps
    assert read_caps(0) == (60_000, 20_000)            # no window known: the old caps
    assert read_caps(200_000) == (60_000, 20_000)      # grok's price line, a 200k Claude: unchanged
    assert read_caps(1_000_000) == (150_000, 50_000)   # a 1M window: capped, not 300k
    assert read_caps(2_097_152) == (150_000, 50_000)
    assert read_caps(128_000) == (60_000, 20_000)      # a fallback window (gpt-5.x, an unlisted grok): never less than before
    assert read_caps(131_072) == (60_000, 20_000)
    assert read_caps(100_000) == (30_000, 20_000)
    assert read_caps(32_768) == (9_830, 9_830)         # a small local model gets less than before
    assert read_caps(1_000) == (8_000, 8_000)


def test_a_big_window_reads_a_long_chapter_whole_even_with_a_task():
    from wc_agent.tools.book_reads import read_caps
    fake = _book_with_long_chapter()
    spy = _AnalyzeSpy()
    fake.ctx.analyze = spy
    fake.ctx.run.read_call_cap, fake.ctx.run.read_chapter_cap = read_caps(1_000_000)
    out = run_tool(analyze_book_tool, {"task": "t", "chapters": ["2", "3"]}, fake.ctx)
    assert spy.seen == [] and out["ok"]                # the text, no batch outside the conversation
    assert "Stopped at" not in out["content"] and "长29" in out["content"]


def test_a_big_window_reads_100k_of_chapters_in_one_call():
    from wc_agent.tools.book_reads import read_caps
    chapters = [{"id": f"doc-{i}", "title": f"第{i}章", "content": "".join(f"<p>{'长' * 1000}{i}-{j}</p>" for j in range(18))} for i in range(2, 8)]
    fake = FakeBook("<p>序章。</p>", chapters=chapters)                 # six chapters of 18,000+ characters: ≈110k
    spy = _AnalyzeSpy()
    fake.ctx.analyze = spy
    fake.ctx.run.read_call_cap, fake.ctx.run.read_chapter_cap = read_caps(1_000_000)
    out = run_tool(analyze_book_tool, {"task": "t", "chapters": [str(n) for n in range(2, 8)]}, fake.ctx)
    assert spy.seen == [] and out["ok"] and "Not returned" not in out["content"] and "长7-17" in out["content"]


def test_a_big_window_sends_a_30k_attachment_part_to_batches():
    from wc_agent.tools.book_reads import read_caps
    fake = book_with_long_text()
    spy = _AnalyzeSpy()
    fake.ctx.analyze = spy
    fake.ctx.run.read_call_cap, fake.ctx.run.read_chapter_cap = read_caps(1_000_000)
    paras = asyncio.run(fake.ctx.attachments.paragraphs(fake.ctx.attachments.meta[0]["id"]))
    end, size = 0, 0
    while size < 30_000:
        size += len(paras[end]) + 6
        end += 1
    run_tool(analyze_book_tool, {"task": "t", "chapters": ["A1"], "paragraphs": f"1-{end}"}, fake.ctx)
    assert spy.seen                                    # over an attachment's 20k: notes, not a cut read


def test_a_big_window_still_reads_an_attachment_in_20k_parts():
    from wc_agent.tools.book_reads import read_caps
    fake = book_with_long_text()
    fake.ctx.run.read_call_cap, fake.ctx.run.read_chapter_cap = read_caps(1_000_000)
    out = run_tool(read_chapter_tool, {"chapters": ["A1"]}, fake.ctx)
    assert out["ok"] and len(out["content"]) < 21_000 and fake.ctx.run.attachment_chars <= 20_000


# ── exploring links, saving pages (attachments_and_web.md §3) ─────────────────

TOC = {"title": "目录", "paragraphs": ["# 雾港旧事", "作者：某某"],
       "links": [{"n": 1, "url": "https://book.example.com/c1", "text": "第一章 开局", "sameSite": True},
                 {"n": 2, "url": "https://ads.example.net/x", "text": "广告", "sameSite": False},
                 {"n": 3, "url": "https://book.example.com/c2", "text": "第二章 重逢", "sameSite": True}]}
C1 = {"title": "第一章 开局", "paragraphs": ["# 第一章 开局", "林舟醒来。", "[image 1: 地图]", "他看见了天。"], "links": []}
C2 = {"title": "第二章 重逢", "paragraphs": ["# 第二章 重逢", "船笛响了。"], "links": []}
PAGES = {"https://book.example.com/": TOC, "https://book.example.com/c1": C1, "https://book.example.com/c2": C2}


def test_web_read_lists_same_site_links_and_reads_several_pages():
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    out = run_tool(web_read_tool, {"url": "https://book.example.com/"}, fake.ctx)
    assert out["ok"]
    assert "L1 第一章 开局 — https://book.example.com/c1" in out["content"] and "L3 第二章 重逢" in out["content"]
    assert "ads.example.net" not in out["content"] and "1 links to other sites not listed" in out["content"]
    every = run_tool(web_read_tool, {"url": "https://book.example.com/", "links": "all"}, fake.ctx)
    assert "L2 广告 — https://ads.example.net/x" in every["content"]
    both = run_tool(web_read_tool, {"urls": ["https://book.example.com/c1", "https://book.example.com/c2"]}, fake.ctx)
    assert both["ok"] and "林舟醒来" in both["content"] and "船笛响了" in both["content"]
    assert both["trace"].startswith("🌐 read book.example.com") and both["trace"].count("book.example.com") == 2
    assert not run_tool(web_read_tool, {"urls": [f"https://site.example.com/{i}" for i in range(6)]}, fake.ctx)["ok"]


def test_web_read_reports_one_failed_page_among_several():
    fake = book_with_long_text()

    class Flaky(FakeWeb):
        async def read(self, url):
            if url.endswith("/c2"):
                raise server_web.WebError("book.example.com answered with a bot check (a verification page) instead of the page; it was not bypassed.")
            return await super().read(url)
    fake.ctx.web = Flaky(pages=PAGES)
    out = run_tool(web_read_tool, {"urls": ["https://book.example.com/c1", "https://book.example.com/c2"]}, fake.ctx)
    assert out["ok"] and "林舟醒来" in out["content"] and "bot check" in out["content"] and "not bypassed" in out["content"]


def test_web_save_snapshots_pages_into_one_attachment_by_default():
    from wc_agent.tools.web_save import web_save_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    out = run_tool(web_save_tool, {"urls": ["https://book.example.com/c1", "https://book.example.com/c2"], "name": "雾港旧事 全文"}, fake.ctx)
    assert out["ok"], out["content"]
    assert 'attachment A2 "雾港旧事 全文"' in out["content"] and 'copy_paragraphs from_chapter="A2"' in out["content"]
    assert fake.writes == []  # no chapter touched
    paras = attachment_paragraphs(fake.ctx.attachments.texts["att-2"])
    assert paras[:6] == ["第一章 开局", "Source: https://book.example.com/c1", "第一章 开局", "林舟醒来。", "[image 1: 地图]", "他看见了天。"]
    # The page's picture is kept beside the text, under the attachment's own number.
    assert fake.ctx.attachments.pictures["att-2"][1]["dataUrl"] == "data:image/jpeg;base64,IMG1"
    # The receipt's spans are the attachment's own ¶ numbers.
    assert "¶1–6: 第一章 开局" in out["content"] and "¶7–10: 第二章 重逢" in out["content"] and paras[6] == "第二章 重逢"
    assert fake.ctx.attachments.meta[1]["sections"][0]["title"] == "第一章 开局"
    assert out["trace"] == "💾 saved 2 page(s) → A2 雾港旧事 全文, 1 image(s)"
    assert 'view_images chapter="A2"' in out["content"]


def test_web_save_into_a_chapter_inlines_the_pictures_after_a_given_chapter():
    from wc_agent.tools.web_save import web_save_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    out = run_tool(web_save_tool, {"url": "https://book.example.com/c1", "paragraphs": "2-4", "after_chapter": 0, "new_chapter": "摘录 第一章"}, fake.ctx)
    assert out["ok"], out["content"]
    assert fake.book[0]["title"] == "摘录 第一章"
    written = strip_diff_markup(fake.last_write("new-1"))
    assert written.startswith("<p>林舟醒来。</p>") and '<img src="data:image/jpeg;base64,IMG1" alt="封面">' in written
    assert 'Source: <a href="https://book.example.com/c1">' in written and "第一章 开局" not in written
    assert out["trace"] == "💾 saved book.example.com ¶2–4 → new #1 \"摘录 第一章\", 1 image(s)"


def test_web_save_into_an_existing_chapter_after_a_paragraph():
    from wc_agent.tools.web_save import web_save_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    wrong = run_tool(web_save_tool, {"url": "https://book.example.com/c2", "to_chapter": "2", "after_paragraph": 1, "after_starts_with": "别的"}, fake.ctx)
    assert not wrong["ok"] and fake.writes == []
    out = run_tool(web_save_tool, {"url": "https://book.example.com/c2", "to_chapter": "2", "after_paragraph": 1,
                                   "after_starts_with": "林舟出场", "source_link": False}, fake.ctx)
    assert out["ok"], out["content"]
    assert strip_diff_markup(fake.last_write("doc-2")) == "<p>林舟出场。</p><h2>第二章 重逢</h2><p>船笛响了。</p>"


def test_copy_paragraphs_copies_from_an_attachment_and_leaves_it_alone():
    from wc_agent.tools.paragraph_moves import copy_paragraphs_tool
    from wc_agent.tools.web_save import web_save_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    run_tool(web_save_tool, {"urls": ["https://book.example.com/c1"]}, fake.ctx)
    before = fake.ctx.attachments.texts["att-2"]
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "A2", "paragraphs": "4-6", "starts_with": "林舟醒来", "last_starts_with": "他看见",
                                          "new_chapter": "摘录 第一章", "after_chapter": 1}, fake.ctx)
    assert out["ok"], out["content"]
    assert [c["title"] for c in fake.book][:2][1] == "摘录 第一章"
    assert strip_diff_markup(fake.last_write("new-1")) == '<p>林舟醒来。</p><p><img src="data:image/jpeg;base64,IMG1" alt="封面"></p><p>他看见了天。</p>'
    assert "1 picture(s)" in out["content"]
    assert fake.ctx.attachments.texts["att-2"] == before and "attachments are never written" in out["content"]
    wrong = run_tool(copy_paragraphs_tool, {"from_chapter": "A2", "paragraphs": "4", "starts_with": "别的", "to_chapter": "2"}, fake.ctx)
    assert not wrong["ok"] and "Nothing was changed" in wrong["content"]


def test_a_saved_page_named_like_a_chapter_does_not_shadow_it():
    from wc_agent.tools.paragraph_moves import copy_paragraphs_tool
    fake = book_with_long_text()
    fake.ctx.attachments.meta[0]["name"] = "第二章"
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "第二章", "paragraphs": "1", "starts_with": "林舟出场", "new_chapter": "副本", "move": False}, fake.ctx)
    assert out["ok"] and "attachment" not in out["content"]


def test_images_across_saved_pages_are_numbered_through_the_attachment():
    from wc_agent.tools.web_save import web_save_tool
    pages = {"https://site.example.com/1": {"title": "一", "paragraphs": ["甲", "[image 2: 二]"]},
             "https://site.example.com/2": {"title": "二", "paragraphs": ["[image 1]", "乙", "[image 9: 坏]"]}}
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=pages)
    out = run_tool(web_save_tool, {"urls": list(pages)}, fake.ctx)
    paras = attachment_paragraphs(fake.ctx.attachments.texts["att-2"])
    assert paras == ["一", "Source: https://site.example.com/1", "甲", "[image 1: 二]", "二", "Source: https://site.example.com/2", "[image 2]", "乙", "[image not saved: 坏]"]
    assert [i["dataUrl"][-4:] for i in fake.ctx.attachments.pictures["att-2"].values()] == ["IMG2", "IMG1"]
    assert "1 picture(s) could not be fetched" in out["content"]
    text_only = run_tool(web_save_tool, {"urls": list(pages), "images": False, "name": "纯文字"}, fake.ctx)
    assert text_only["ok"] and "[image not saved: 二]" in fake.ctx.attachments.texts["att-3"] and fake.ctx.attachments.pictures["att-3"] == {}


def test_view_images_shows_an_attachments_saved_pictures():
    from wc_agent.tools.view_images import view_images_tool
    from wc_agent.tools.web_save import web_save_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    fake.ctx.vision = object()
    run_tool(web_save_tool, {"url": "https://book.example.com/c1"}, fake.ctx)
    out = run_tool(view_images_tool, {"chapter": "A2"}, fake.ctx)
    assert out["ok"], out["content"]
    assert out["images"] == ["data:image/jpeg;base64,IMG1"] and "in ¶5" in out["content"] and "IMAGE_PLACEHOLDER" in out["content"]
    assert not run_tool(view_images_tool, {"chapter": "A1"}, fake.ctx)["ok"]  # an uploaded file has none


def test_web_images_can_show_what_it_fetched():
    from wc_agent.tools.web import web_images_tool
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb()
    blind = run_tool(web_images_tool, {"url": "https://example.org/post", "images": [1], "view": True}, fake.ctx)
    assert "images" not in blind and "does not take images" in blind["content"]
    fake.ctx.vision = object()
    out = run_tool(web_images_tool, {"url": "https://example.org/post", "images": [1, 2], "view": True}, fake.ctx)
    assert out["images"] == ["data:image/jpeg;base64,IMG1", "data:image/jpeg;base64,IMG2"]
    assert "[Image 1] = image 1, [Image 2] = image 2" in out["content"] and fake.ctx.run.images_viewed == 2
    plain = run_tool(web_images_tool, {"url": "https://example.org/post", "images": [1]}, fake.ctx)
    assert "images" not in plain


def test_decoration_is_not_listed_as_a_pages_picture():
    pytest.importorskip("bs4")
    html = ('<body><img src="templates/basic/images/logo.png"><img src="https://ads.example.net/ad.gif">'
            '<img src="images/default/star_level2.gif"><img src="images/smilies/default/lol.gif"><img src="images/default/attachimg.gif">'
            '<p>正文一段</p><p>正文二段</p><p>正文三段</p>'
            '<img src="images/default/attachimg.gif" file="https://img.example.com/attachments/1.jpg" alt="IMG_1.JPG">'
            '<img src="https://img.example.com/attachments/2.jpg"><img src="https://img.example.com/big.gif" width="480"></body>')
    _, paragraphs, images = server_web.readable_paragraphs(html, "https://site.example.com/page?id=1")
    assert [i["url"] for i in images] == ["https://img.example.com/attachments/1.jpg", "https://img.example.com/attachments/2.jpg", "https://img.example.com/big.gif"]
    assert "[image 1: IMG_1.JPG]" in paragraphs


def test_a_saved_pages_pictures_are_stored_and_removed_with_it(book):  # noqa: F811
    import os
    pics = [{"n": 1, "alt": "图", "dataUrl": "data:image/jpeg;base64,AAA", "src": "https://site.example.com/1.jpg"}]
    saved = server_attachments.store_attachment("alice", "book-1", "页面", "甲\n\n[image 1: 图]\n".encode(), pics)
    assert server_attachments.attachment_images("alice", "book-1", saved["id"])[1]["dataUrl"] == "data:image/jpeg;base64,AAA"
    sidecar = server_attachments._images_path("alice", "book-1", saved["id"])
    assert os.path.exists(sidecar)
    assert server_attachments.delete_attachment("alice", "book-1", saved["id"]) and not os.path.exists(sidecar)
    plain = server_attachments.store_attachment("alice", "book-1", "上传.txt", "乙".encode())
    assert server_attachments.attachment_images("alice", "book-1", plain["id"]) == {}


def test_a_page_the_user_linked_is_kept_as_an_attachment_and_its_pictures_shown():
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    fake.ctx.vision = object()
    fake.ctx.run.user_urls = ["https://book.example.com/c1/#top"]  # as the user pasted it
    out = run_tool(web_read_tool, {"url": "https://book.example.com/c1"}, fake.ctx)
    assert out["ok"] and 'kept in the book as attachment A2 "第一章 开局" with its 1 picture(s)' in out["content"]
    assert out["images"] == ["data:image/jpeg;base64,IMG1"] and "[Image 1] = A2 image 1 (this page's [image 1])" in out["content"]
    assert out["trace"] == "🌐 read book.example.com (0.0k) → saved as A2 with 1 picture(s), viewed 1 image(s)" and fake.ctx.run.images_viewed == 1
    assert attachment_paragraphs(fake.ctx.attachments.texts["att-2"])[4] == "[image 1: 地图]"
    # Read again (this turn or a later one): the same attachment, not a second copy.
    again = run_tool(web_read_tool, {"url": "https://book.example.com/c1"}, fake.ctx)
    assert "already kept in the book as attachment A2" in again["content"] and len(fake.ctx.attachments.meta) == 2
    assert "→ already in A2 with 1 picture(s)" in again["trace"]
    # A page the model found by itself is only read.
    other = run_tool(web_read_tool, {"url": "https://book.example.com/c2"}, fake.ctx)
    assert "kept in the book" not in other["content"] and "images" not in other and len(fake.ctx.attachments.meta) == 2


def test_a_linked_page_with_many_pictures_shows_the_first_and_says_how_to_see_the_rest():
    many = {"title": "附图页", "paragraphs": ["正文"] + [f"[image {n}]" for n in range(1, 101)]}

    class PictureWeb(FakeWeb):
        async def images(self, url, numbers):
            self.calls.append(("images", url, numbers))
            return [{"n": n, "alt": "", "dataUrl": f"data:image/jpeg;base64,P{n}"} for n in numbers]
    fake = book_with_long_text()
    fake.ctx.web = PictureWeb(pages={"https://site.example.com/pictures": many})
    fake.ctx.vision = object()
    fake.ctx.run.user_urls = ["https://site.example.com/pictures"]
    out = run_tool(web_read_tool, {"url": "https://site.example.com/pictures"}, fake.ctx)
    assert len(fake.ctx.attachments.pictures["att-2"]) == 100
    assert [c[2][0] for c in fake.ctx.web.calls if c[0] == "images"] == [1, 21, 41, 61, 81]  # 20 per fetch
    assert len(out["images"]) == 6 and '94 more picture(s) not shown here: view_images chapter="A2"' in out["content"]
    assert any("saving pictures 21–40 of 100" in (line or "") for line in fake.progress)


def test_without_vision_a_linked_page_is_kept_but_nothing_is_shown():
    fake = book_with_long_text()
    fake.ctx.web = FakeWeb(pages=PAGES)
    fake.ctx.run.user_urls = ["https://book.example.com/c1"]
    out = run_tool(web_read_tool, {"url": "https://book.example.com/c1"}, fake.ctx)
    assert "attachment A2" in out["content"] and "images" not in out and "1 more picture(s) not shown" in out["content"]


def test_the_addresses_a_message_names_are_found():
    from wc_agent.types import urls_in_text
    assert urls_in_text("https://site.example.com/page?id=1001 请读一下这个页面，另见 https://site.example.com/b。还有https://site.example.com/b") == [
        "https://site.example.com/page?id=1001", "https://site.example.com/b"]



class FakeLook:
    def __init__(self) -> None:
        self.calls: List[Any] = []

    async def look(self, task, items, on_progress):
        self.calls.append((task, [i["label"] for i in items]))
        on_progress(0, 1)
        on_progress(1, 1)
        return {"lines": [f"{i['label']}: 一张图" for i in items], "batches": (len(items) + 7) // 8, "total": (len(items) + 7) // 8, "stopped": False}


def test_view_images_with_a_task_looks_at_every_picture_outside_the_conversation():
    from wc_agent.tools.view_images import view_images_tool
    many = {"title": "附图页", "paragraphs": ["正文"] + [f"[image {n}]" for n in range(1, 41)]}

    class PictureWeb(FakeWeb):
        async def images(self, url, numbers):
            return [{"n": n, "alt": "", "dataUrl": f"data:image/jpeg;base64,P{n}"} for n in numbers]
    fake = book_with_long_text()
    fake.ctx.web = PictureWeb(pages={"https://site.example.com/pictures": many})
    fake.ctx.vision = object()
    fake.ctx.run.user_urls = ["https://site.example.com/pictures"]
    run_tool(web_read_tool, {"url": "https://site.example.com/pictures"}, fake.ctx)
    assert fake.ctx.run.images_viewed == 6
    fake.ctx.run.images_viewed = 30  # the turn's in-conversation limit is spent: a task is not held by it
    fake.ctx.analyze = FakeLook()
    out = run_tool(view_images_tool, {"chapter": "A2", "task": "描述每张图片"}, fake.ctx)
    assert out["ok"], out["content"]
    assert "images" not in out  # nothing enters the conversation but the lines
    task, labels = fake.ctx.analyze.calls[0]
    assert task == "描述每张图片" and len(labels) == 40 and labels[0] == "image 1 (¶4)"
    assert "Looked at 40 of A2" in out["content"] and "image 40 (¶43): 一张图" in out["content"]
    assert "image 1 (¶4) — token {{IMAGE_PLACEHOLDER_" in out["content"]
    assert out["trace"] == '🖼️ looked at 40 pictures of A2 "附图页" (5 batch(es))'


def test_a_stop_while_looking_at_pictures_reads_as_stopped():
    """A Stop ends the batch in flight with an error too: the outcome carries both, and it showed as a failure."""
    from wc_agent.tools.view_images import view_images_tool
    imgs = "".join(f'<p>段{n}</p><p><img src="https://img.example.com/{n}.jpg"></p>' for n in range(1, 3))
    fake = FakeBook(imgs)

    class Vision:
        async def view(self, srcs):
            return [{"dataUrl": "data:image/jpeg;base64,AA=="} for _ in srcs]

    class StoppedLook:
        async def look(self, task, items, on_progress):
            return {"lines": ["image 1 (¶2): 一张图"], "batches": 1, "total": 2, "stopped": True, "failed": "stopped"}
    fake.ctx.vision = Vision()
    fake.ctx.analyze = StoppedLook()
    out = run_tool(view_images_tool, {"task": "描述"}, fake.ctx)
    assert "Stopped by the user after batch 1 of 2" in out["content"] and ": stopped." not in out["content"]
    assert out["trace"].endswith("(stopped)")


def test_view_images_with_a_task_on_a_chapter_loads_its_pictures_first():
    from wc_agent.tools.view_images import view_images_tool
    imgs = "".join(f'<p>段{n}</p><p><img src="https://img.example.com/{n}.jpg"></p>' for n in range(1, 4))
    fake = FakeBook(imgs)
    loaded: List[Any] = []

    class Vision:
        async def view(self, srcs):
            loaded.append(list(srcs))
            return [{"dataUrl": f"data:image/jpeg;base64,{s[-5:]}"} if not s.endswith("2.jpg") else {"error": "404"} for s in srcs]
    fake.ctx.vision = Vision()
    fake.ctx.analyze = FakeLook()
    out = run_tool(view_images_tool, {"task": "描述"}, fake.ctx)
    assert out["ok"] and loaded == [["https://img.example.com/1.jpg", "https://img.example.com/2.jpg", "https://img.example.com/3.jpg"]]
    assert fake.ctx.analyze.calls[0][1] == ["image 1 (¶2)", "image 3 (¶6)"] and "image 2: 404" in out["content"]
    fake.ctx.analyze = None
    assert not run_tool(view_images_tool, {"task": "描述"}, fake.ctx)["ok"]


def test_look_in_batches_sends_eight_pictures_a_call_and_keeps_partial_lines_on_failure():
    from wc_agent.polish import look_in_batches
    sent: List[Any] = []

    async def transport(system, user, images=None):
        sent.append(images)
        if len(sent) == 3:
            raise RuntimeError("429")
        return "\n".join(f"image {i}: x" for i in range(len(images)))
    items = [{"label": f"image {n}", "dataUrl": f"d{n}"} for n in range(1, 21)]
    out = asyncio.run(look_in_batches("t", items, transport))
    assert [len(b) for b in sent] == [8, 8, 4] and len(out["lines"]) == 16
    assert out["failed"] == "429" and out["batches"] == 2 and out["total"] == 3


def test_a_page_written_as_text_and_brs_in_a_div_is_read_in_order():
    pytest.importorskip("bs4")
    html = ('<body><div class="links">首页</div><div class="body-text">雨下了一整夜，<b>小镇</b>很安静。<br/>清晨的渡口没有人。<br>'
            '<img src="https://img.example.com/a.jpg" alt="渡口"><br><font color="red">后来</font>，船终于来了。<!-- 注释 --></div>'
            '<h2>后记</h2><p>全文完<img src="https://img.example.com/b.jpg"></p></body>')
    _, paragraphs, images = server_web.readable_paragraphs(html, "https://blog.example.com/p.html")
    assert paragraphs == ["首页", "雨下了一整夜，小镇很安静。", "清晨的渡口没有人。", "[image 1: 渡口]", "后来，船终于来了。", "# 后记", "全文完", "[image 2]"]
    assert [i["url"] for i in images] == ["https://img.example.com/a.jpg", "https://img.example.com/b.jpg"]
