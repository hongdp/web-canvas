"""What a fetched page says, read from its HTML (docs/features/attachments_and_web.md §2): its
readable paragraphs and images, its links, a site's bot check or a search engine's challenge,
search results, and the same-origin frame that holds a shell page's content.

Pure: HTML in, plain data out. No browser and no network; server_web fetches the HTML and calls
these.
"""
import logging
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

logger = logging.getLogger("web_canvas.web")

#: Links listed per page (each costs the model a line).
MAX_PAGE_LINKS = 300
#: The src attributes a page's images use, lazy-loading pages included.
# The full-size and lazy-loading addresses (`zoomfile`, `file`, `data-src`...)
# come before `src`, which on such a page is often a placeholder (src="none.gif").
_IMAGE_SRC_ATTRS = ("zoomfile", "file", "data-original", "data-src", "data-lazy-src", "data-lazy", "data-url", "data-echo", "src")
# A page's decoration rather than its pictures: a site's own chrome (logo,
# icons, emoticons, rank badges, buttons, tiny GIFs) is skipped.
_DECORATION_PATH = re.compile(r"/(?:templates?|skins?|themes?|static/(?:image|img)|images/(?:default|common|smilies|icons?|buttons?|face|emot\w*)|"
                              r"smilies|smileys|emoji|emoticons?|icons?|avatars?|badges?|ranks?)/", re.I)
_DECORATION_NAME = re.compile(r"(?:^|[/_.-])(?:logo|icon|favicon|avatar|star_level\d*|rank\w*|banner|button|btn|back|spacer|blank|pixel|"
                              r"none|loading|attachimg|online_member|userinfo|ding\w*|qq|yahoo|msn|forumlink|desktop|mobile)\d*\.(?:gif|png|jpe?g|webp)$", re.I)
_DROP = ["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "iframe", "button", "select"]
# Tags that run inside a paragraph: their text joins the text around them.
_INLINE = {"a", "span", "font", "b", "strong", "i", "em", "u", "s", "small", "big", "sub", "sup", "label", "abbr", "cite", "code",
           "mark", "q", "time", "del", "ins", "kbd", "var", "wbr", "nobr", "tt"}


def _image_source(el, base_url: str) -> str:
    """An <img>'s address (lazy-loading attributes included), absolute, or '' when it has none worth fetching."""
    for attr in _IMAGE_SRC_ATTRS:
        raw = el.get(attr)
        if isinstance(raw, list):
            raw = raw[0] if raw else ""
        raw = (raw or "").strip()
        if not raw or raw.startswith(("data:", "blob:", "javascript:")):
            continue
        url = urljoin(base_url, raw) if base_url else raw
        if urlparse(url).scheme not in ("http", "https") or urlparse(url).path.lower().endswith(".svg"):
            continue
        return url
    return ""


def _is_decoration(url: str, el) -> bool:
    """A site's own chrome — template images, icons, smilies, a GIF without a picture's size — not a picture of the page."""
    path = urlparse(url).path
    if _DECORATION_PATH.search(path) or _DECORATION_NAME.search(path):
        return True
    if path.lower().endswith(".gif"):
        # Animated ad banners and badges; a GIF that is the page's picture says its size.
        try:
            w = int(str(el.get("width") or "0").rstrip("px") or 0)
        except ValueError:
            w = 0
        return w < 200
    return False


def _is_tiny(el) -> bool:
    """An icon-sized image by its own attributes (a page's images with no size attributes are kept)."""
    try:
        w, h = int(str(el.get("width") or "").rstrip("px") or 0), int(str(el.get("height") or "").rstrip("px") or 0)
    except ValueError:
        return False
    return (0 < w <= 48) or (0 < h <= 48)


def readable_paragraphs(html: str, base_url: str = "") -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """A page's title, readable text as paragraphs, and its images.

    Headings marked "#"; navigation, scripts and forms dropped. An image is a
    paragraph of its own where it sits — "[image 3]" or "[image 3: alt]" — and
    an entry {n, url, alt} in the image list, which web_images fetches by number.
    """
    from bs4 import BeautifulSoup, Comment
    soup = BeautifulSoup(html or "", "html.parser")
    title = re.sub(r"\s+", " ", soup.title.get_text()).strip() if soup.title else ""
    for tag in soup(_DROP):
        tag.decompose()
    body = soup.body or soup
    out: List[str] = []
    images: List[Dict[str, Any]] = []
    seen_urls: Dict[str, int] = {}
    markers = 0
    buf: List[str] = []

    def flush() -> None:
        text = re.sub(r"\s+", " ", "".join(buf)).strip()
        buf.clear()
        if len(text) >= 2 and not (out and out[-1].lstrip("# ") == text):
            out.append(text)

    def image(el) -> None:
        nonlocal markers
        url = _image_source(el, base_url)
        if not url or _is_tiny(el) or _is_decoration(url, el) or url in seen_urls:
            return
        alt = re.sub(r"\s+", " ", str(el.get("alt") or el.get("title") or "")).strip()[:120]
        images.append({"n": len(images) + 1, "url": url, "alt": alt})
        seen_urls[url] = len(images)
        out.append(f"[image {len(images)}: {alt}]" if alt else f"[image {len(images)}]")
        markers += 1

    # One pass in document order (2026-10-25). Problem: only <p>/<li>/<td>… were read, so a page
    #   written as text and <br>s straight inside a <div> (its whole text)
    #   came back as the site's menus and ads, and the model said the page had no text.
    # Fix: inline tags are transparent, <br> and every block tag end a paragraph, a picture is its
    #   own paragraph where it sits; headings keep their "#".
    def visit(node) -> None:
        for child in node.children:
            name = getattr(child, "name", None)
            if name is None:
                if not isinstance(child, Comment):
                    buf.append(str(child))
            elif name == "br":
                flush()
            elif name == "img":
                flush()
                image(child)
            elif name in _INLINE:
                visit(child)
            elif re.fullmatch(r"h[1-6]", name):
                flush()
                text = re.sub(r"\s+", " ", child.get_text(" ", strip=True)).strip()
                if len(text) >= 2:
                    out.append(f"# {text}")
                for img in child.find_all("img"):
                    image(img)
            else:
                flush()
                visit(child)
                flush()

    try:
        visit(body)
        flush()
    except RecursionError:  # a pathologically deep page: its lines, as the fallback below
        out, markers = [], 0
    if len(out) - markers < 3:
        lines = [re.sub(r"\s+", " ", line).strip() for line in body.get_text("\n").split("\n")]
        out = [line for line in lines if len(line) >= 2] + [p for p in out if p.startswith("[image ")]
    return title, out, images


_CHROME_NAME = re.compile(r"(?:site|page|main|top|global|mw|vector)?[-_]?(?:nav|navbar|navigation|menu|header|footer|sidebar|banner|"
                          r"breadcrumbs?|toolbar|panel|sitenotice|site-notice|cookies?|share|social)(?:[-_](?:menu|bar|container|wrapper|inner|links?|area))?",
                          re.I)
_CHROME_ROLES = ("navigation", "banner", "contentinfo", "complementary", "menu", "menubar")
_CONTENT_IDS = ("content", "main", "main-content", "maincontent", "mw-content-text", "bodycontent", "article", "chapter", "chaptercontent")


def _in_chrome(a) -> bool:
    """Whether a link sits in the page's menus, banners or sidebars rather than its content.

    By tag, role, or an id/class that IS such a name (a class merely
    containing "header" — Wikipedia's <html> carries dozens — is not); the
    walk stops at the content's own container (main, article, #content).
    """
    for tag in a.parents:
        name = getattr(tag, "name", None)
        if name in (None, "html", "body", "[document]"):
            return False
        attrs = tag.attrs or {}
        if name in ("main", "article") or attrs.get("role") == "main" or str(attrs.get("id") or "").lower() in _CONTENT_IDS:
            return False
        if name in ("nav", "header", "footer", "aside") or attrs.get("role") in _CHROME_ROLES:
            return True
        if any(_CHROME_NAME.fullmatch(str(n)) for n in [attrs.get("id") or "", *(attrs.get("class") or [])] if n):
            return True
    return False


def page_links(html: str, base_url: str) -> List[Dict[str, Any]]:
    """The page's links: {n, url, text, sameSite, chrome}. Absolute http(s) only, fragment-free, each once.

    The body's own links come first, in page order; those in its navigation,
    header, footer and sidebars (`chrome`) after them — on a table of
    contents the chapter links must not sit behind a site menu.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    base_host = (urlparse(base_url).hostname or "").lower()
    base_site = ".".join(base_host.split(".")[-2:])
    out: List[Dict[str, Any]] = []
    seen = {base_url.split("#")[0]}
    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or url in seen:
            continue
        seen.add(url)
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True) or a.get("title") or "").strip()[:80]
        host = parsed.hostname.lower()
        chrome = not text or _in_chrome(a)
        out.append({"url": url, "text": text, "sameSite": host == base_host or host.endswith("." + base_site) or host == base_site, "chrome": chrome})
    ordered = [l for l in out if not l["chrome"]] + [l for l in out if l["chrome"]]
    return [{"n": i + 1, **l} for i, l in enumerate(ordered[:MAX_PAGE_LINKS])]


_BOT_CHECK_MARKERS = ("cf-browser-verification", "challenge-platform", "cf_chl_", "just a moment...", "attention required! | cloudflare",
                      "verify you are human", "ddos-guard", "please enable cookies", "checking your browser", "are you a robot",
                      "g-recaptcha", "h-captcha", "hcaptcha.com", "unusual traffic")


def is_bot_check(html: str, paragraphs: List[str]) -> bool:
    """A site's bot check (Cloudflare, DDoS-Guard, a captcha) instead of the page: little text and a check's markers."""
    low = (html or "").lower()
    if not any(m in low for m in _BOT_CHECK_MARKERS):
        return False
    return sum(len(p) for p in paragraphs) < 1500


def _unwrap_redirect(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        return unquote(target) if target else href
    return href


def is_challenge_page(html: str) -> bool:
    """A search engine's bot check instead of results."""
    low = (html or "").lower()
    return "anomaly-modal" in low or "please complete the following challenge" in low or "unusual traffic" in low


def parse_search_results(html: str, limit: int) -> List[Dict[str, str]]:
    """DuckDuckGo results — the lite page's table, or the html page's blocks: title, real URL (redirect unwrapped), snippet. Ads skipped."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    results: List[Dict[str, str]] = []

    def add(link, snippet_text: str) -> bool:
        href = _unwrap_redirect(link.get("href") or "")
        if not href.startswith(("http://", "https://")) or urlparse(href).netloc.endswith("duckduckgo.com"):
            return False
        results.append({"title": re.sub(r"\s+", " ", link.get_text(" ", strip=True)), "url": href,
                        "snippet": re.sub(r"\s+", " ", snippet_text).strip()})
        return len(results) >= limit

    for link in soup.select("a.result-link"):
        row = link.find_parent("tr")
        if row is not None and "result-sponsored" in (row.get("class") or []):
            continue
        snippet = ""
        sibling = row.find_next_sibling("tr") if row is not None else None
        while sibling is not None and not sibling.select_one("a.result-link"):
            cell = sibling.select_one("td.result-snippet")
            if cell is not None:
                snippet = cell.get_text(" ", strip=True)
                break
            sibling = sibling.find_next_sibling("tr")
        if add(link, snippet):
            return results
    for block in soup.select("div.result"):
        if "result--ad" in (block.get("class") or []):
            continue
        link = block.select_one("a.result__a")
        snippet = block.select_one(".result__snippet")
        if link is not None and add(link, snippet.get_text(" ", strip=True) if snippet else ""):
            return results
    return results


#: A page whose readable content scores below this is a shell around its content (a frame holds the post).
THIN_PAGE_SCORE = 300
#: What one image counts for in that score: a picture post may have no text at all.
IMAGE_SCORE = 100


def _content_score(html: str, base_url: str) -> int:
    _, paragraphs, images = readable_paragraphs(html, base_url)
    text = sum(len(p) for p in paragraphs if not p.startswith("[image "))
    return text + IMAGE_SCORE * len(images)


def content_frame(url: str, html: str, frames: List[Tuple[str, str]]) -> Tuple[str, str]:
    """The page, or the same-origin frame that holds its content when the page itself is only a shell.

    Problem: a forum or archive page can show its post in an <iframe> of its own site; the reader drops
      iframes, so web_read returned the shell's few words and none of the post's pictures.
    Fix: when the page scores below THIN_PAGE_SCORE, the same-origin frame with the most content (and
      more than the page) is read instead, at its own URL so its links and pictures resolve; the page's
      title is kept when the frame has none. A frame of another origin is never read in its place.
    """
    if not frames:
        return url, html
    own = _content_score(html, url)
    if own >= THIN_PAGE_SCORE:
        return url, html
    best_url, best_html, best = url, html, own
    for frame_url, frame_html in frames:
        score = _content_score(frame_html, frame_url)
        if score > best:
            best_url, best_html, best = frame_url, frame_html, score
    if best_url == url:
        return url, html
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(best_html, "html.parser")
    title = BeautifulSoup(html, "html.parser").title
    if not (soup.title and soup.title.get_text().strip()) and title and title.get_text().strip():
        head = soup.head or soup
        if soup.title:
            soup.title.decompose()
        new = soup.new_tag("title")
        new.string = title.get_text()
        head.insert(0, new)
        best_html = str(soup)
    logger.info("Web read %s: the content is in its frame %s", url, best_url)
    return best_url, best_html
