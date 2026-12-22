"""The agent's view of the internet: an anonymous headless browser
(docs/features/attachments_and_web.md §2).

Configured the standard Playwright way:
- Chromium's own User-Agent — the real major version and platform, without
  the HeadlessChrome marker — so the UA, the client hints and the TLS
  fingerprint agree (never dress Chromium as another browser).
  The full Chromium build in its new headless mode (`channel="chromium"`) is
  used: Playwright's default headless shell announces "HeadlessChrome" in
  Sec-CH-UA, which no UA override reaches (measured 2026-10-10 against
  httpbin.org/headers);
- `domcontentloaded` and a short settle rather than network-idle;
- `page.content()` retried while the page is still navigating
  (a stable_content helper).

Anonymous: one shared browser, a fresh context per call — no cookies, no
storage, no session, no Referer. WEB_PROXY routes everything through a proxy
(e.g. a local Tor at socks5://127.0.0.1:9050). Every request a page makes is
refused when its host resolves to a private, loopback, link-local or reserved
address: the server sits on a LAN beside its own API. The one exception is a
host and port the USER wrote in their message (`lan` below, from the run's
user_urls), for an account named in WEB_LAN_LINK_USERS (none by default:
registration is open, and any account's link would reach the LAN): that
page, and that host's requests, may reach a LAN address — never loopback,
link-local or multicast — with the Basic credentials WEB_LAN_CREDENTIALS
names for it. A link the page or the model came up with does not open a LAN
host.

This module holds the browser, the address rules and the fetching (pages,
images, pasted images). What a page's HTML says is read by server_web_pages;
the image caps and shrink_image are server_images — tests patch a cap or a
parser on the module that owns it.
"""
import asyncio
import base64
import contextlib
import ipaddress
import logging
import os
import re
import socket
import time
import weakref
from collections import OrderedDict
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import quote_plus, unquote, urljoin, urlparse, urlsplit

from fastapi import APIRouter, HTTPException, Request

from server_auth import get_authenticated_username
from server_images import IMAGE_MAX_SIDE, WebError, image_decode_cost, shrink_image
from server_web_pages import content_frame, is_bot_check, is_challenge_page, page_links, parse_search_results, readable_paragraphs

logger = logging.getLogger("web_canvas.web")
router = APIRouter()

WEB_PROXY = os.getenv("WEB_PROXY") or None
NAV_TIMEOUT_MS = 25_000
SETTLE_SECONDS = 1.5
PAGE_CACHE_SECONDS = 600
PAGE_CACHE_ENTRIES = 64
#: Seconds between two visits to the same host (serially, a second apart). Following a page's links means
#: several visits to one site in a row; spaced out they keep the load on the site low.
HOST_INTERVAL_SECONDS = 1.0
MAX_PAGES_PER_USER = 2
MAX_SEARCH_RESULTS = 10
BLOCKED_RESOURCES = {"image", "media", "font"}
#: Image fetch limits shared across web_images, view_images and paste_images (the longest side kept is
#: server_images.IMAGE_MAX_SIDE; stored animations are capped separately at server_images.MAX_ANIMATION_BYTES).
#: 32 MB lets large animated GIFs/WebPs reach shrink_image (first-frame JPEG for view_images, or resized
#: <= 4 MB animation / still fallback for chapters) while pixel, scan and decode-memory caps bound decoding.
MAX_IMAGES_PER_CALL = 20
MAX_IMAGE_BYTES = 32 * 1024 * 1024
# DuckDuckGo's lite page: the html.duckduckgo.com page, Bing, Brave, Mojeek
# and Startpage all answered the headless browser with a challenge page
# (measured 2026-10-10); this one returned results. A challenge is never
# worked around — the search reports that it was refused.
SEARCH_URL = "https://lite.duckduckgo.com/lite/?q="


#: The host:ports of the user's own links this turn: the only ones that may be LAN addresses.
LanHosts = FrozenSet[Tuple[str, Optional[int]]]


# ── Pure parts ───────────────────────────────────────────────────────────────

def is_blocked_address(ip_text: str) -> bool:
    """May the agent's browser NOT reach this address? Private, loopback, link-local, reserved,
    multicast and unspecified ones, and — the same rule as pasted images — the host's own interface
    networks (local_networks): its own public addresses and its LAN's global IPv6 prefix."""
    ip = ipaddress.ip_address(ip_text.split("%")[0])
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return True
    return in_local_networks(ip)


def chromium_user_agent(version: str) -> str:
    """Chromium's own UA for this version and this platform (Linux, as its client hints say), without HeadlessChrome."""
    major = (version or "").split(".")[0] or "138"
    return f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


# ── The browser ──────────────────────────────────────────────────────────────

class _Browser:
    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self.user_agent: Optional[str] = None
        self._lock = asyncio.Lock()
        self._resolved: Dict[str, bool] = {}
        self._lan_resolved: Dict[str, bool] = {}
        self._host_locks: Dict[str, asyncio.Lock] = {}
        self._host_last: Dict[str, float] = {}

    async def host_turn(self, host: str) -> None:
        """Wait until `host` was last visited HOST_INTERVAL_SECONDS ago (one visit at a time per host)."""
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._host_last.get(host, 0.0) + HOST_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._host_last[host] = time.monotonic()
        if len(self._host_last) > 4096:
            self._host_last.clear()
            self._host_locks = {h: l for h, l in self._host_locks.items() if l.locked()}

    async def get(self):
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                from playwright.async_api import async_playwright
                if self._playwright is None:
                    self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True, channel="chromium",
                                                                       proxy={"server": WEB_PROXY} if WEB_PROXY else None)
                self.user_agent = chromium_user_agent(self._browser.version)
                logger.info("Web browser started: Chromium %s%s", self._browser.version, f", via {WEB_PROXY}" if WEB_PROXY else "")
            return self._browser

    async def host_blocked(self, host: str, port: Optional[int] = None, lan: LanHosts = frozenset()) -> bool:
        """Does `host` resolve to an address the agent must not reach? Fail closed; cached per host.
        A host:port in `lan` (the user's own links) may be a LAN address, not loopback or link-local."""
        if not host:
            return True
        if (host, port) in lan:
            return await self._lan_blocked(host)
        if host in self._resolved:
            return self._resolved[host]
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
            blocked = any(is_blocked_address(info[4][0]) for info in infos)
        except (socket.gaierror, ValueError, OSError):
            blocked = True
        if len(self._resolved) > 2048:
            self._resolved.clear()
        self._resolved[host] = blocked
        return blocked

    async def _lan_blocked(self, host: str) -> bool:
        if host in self._lan_resolved:
            return self._lan_resolved[host]
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
            blocked = not infos or not all(paste_address_allowed(info[4][0], named=True) for info in infos)
        except (socket.gaierror, ValueError, OSError):
            blocked = True
        if len(self._lan_resolved) > 256:
            self._lan_resolved.clear()
        self._lan_resolved[host] = blocked
        return blocked

    async def page_html(self, url: str, lan: LanHosts = frozenset(), frames: bool = True) -> Tuple[str, str]:
        """Visit `url` in a fresh context; the final URL and the page's HTML (or, with `frames`, the HTML of
        the same-origin frame that holds a thin page's content: content_frame)."""
        await self.host_turn((urlparse(url).hostname or "").lower())
        browser = await self.get()
        context = await browser.new_context(user_agent=self.user_agent, locale="en-US", viewport={"width": 1280, "height": 900},
                                            accept_downloads=False, service_workers="block", java_script_enabled=True)
        open_lan = set(lan)
        try:
            async def guard(route):
                req = route.request
                parsed = urlparse(req.url)
                if parsed.scheme in ("data", "blob", "about"):
                    return await route.continue_()
                key = host_port(req.url)
                if open_lan and _is_main_navigation(req) and key not in open_lan:
                    open_lan.clear()   # the page left the user's LAN host: what it loads next gets no LAN access
                if parsed.scheme not in ("http", "https") or req.resource_type in BLOCKED_RESOURCES or await self.host_blocked(*key, lan=frozenset(open_lan)):
                    return await route.abort("blockedbyclient")
                auth = WEB_LAN_CREDENTIALS.get(key) if key in open_lan else None
                if auth:
                    return await route.continue_(headers={**req.headers, "authorization": auth})
                await route.continue_()
            await context.route("**/*", guard)
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001 — worded for the model below
                raise WebError(f"the page could not be loaded ({str(exc).splitlines()[0][:200]})")
            await asyncio.sleep(SETTLE_SECONDS)
            html = await _stable_content(page)
            # The URL is read with the snapshot, before the frames are awaited: a navigation that lands
            # while a frame is read must not label this HTML with the next page's address.
            final_url = page.url
            framed = await _same_origin_frames(page) if frames else []
            if not framed:
                return final_url, html
            # Scoring the page against its frames parses each of them: in a worker thread, like the
            # parse in web_read, with the context still open until it returns.
            return await asyncio.to_thread(content_frame, final_url, html, framed)
        finally:
            await context.close()


async def _stable_content(page, attempts: int = 3, delay: float = 0.3) -> str:
    """page.content(), tolerating a page still mid-navigation (stable_content)."""
    from playwright.async_api import Error as PlaywrightError
    for attempt in range(attempts):
        try:
            return await page.content()
        except PlaywrightError as exc:
            if "navigating and changing the content" not in str(exc) or attempt == attempts - 1:
                raise
            await asyncio.sleep(delay)
    return ""


async def _same_origin_frames(page) -> List[Tuple[str, str]]:
    """The URL and HTML of each frame directly inside the page that has the page's own origin."""
    origin = _origin(page.url)
    out: List[Tuple[str, str]] = []
    for frame in getattr(page, "frames", None) or []:
        if frame.parent_frame is None or frame.parent_frame.parent_frame is not None or _origin(frame.url) != origin:
            continue
        try:
            out.append((frame.url, await frame.content()))
        except Exception:  # noqa: BLE001 — a frame gone or still navigating is not read
            continue
    return out


def _origin(url: str) -> Tuple[str, str, Optional[int]]:
    return (urlparse(url or "").scheme.lower(),) + host_port(url)


_browser = _Browser()
_page_cache: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
_user_slots: Dict[str, asyncio.Semaphore] = {}


def available() -> bool:
    try:
        import bs4  # noqa: F401
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _slot(username: str) -> asyncio.Semaphore:
    if username not in _user_slots:
        _user_slots[username] = asyncio.Semaphore(MAX_PAGES_PER_USER)
    return _user_slots[username]


def _is_main_navigation(req: Any) -> bool:
    """Is this request a navigation of the page's main frame (a redirect or a script's location change)?"""
    try:
        return bool(req.is_navigation_request()) and req.frame.parent_frame is None
    except Exception:  # noqa: BLE001 — a request with no frame (a service worker's) is not a navigation
        return False


def host_port(url: str) -> Tuple[str, Optional[int]]:
    """An address's host (lowercase) and port (its scheme's default when none is written)."""
    parsed = urlparse(url or "")
    try:
        port = parsed.port
    except ValueError:
        port = None
    return (parsed.hostname or "").lower(), port or _DEFAULT_PORTS.get(parsed.scheme.lower())


#: The accounts whose own links may open a LAN page (comma-separated usernames). Empty by default.
WEB_LAN_LINK_USERS = frozenset(u.strip() for u in (os.getenv("WEB_LAN_LINK_USERS") or "").split(",") if u.strip())


def user_lan_hosts(username: str, urls: List[str]) -> LanHosts:
    """The host:ports of the links the user wrote, which may open a LAN page (and only those);
    nothing for an account not named in WEB_LAN_LINK_USERS, and nothing through WEB_PROXY: the
    proxy resolves the name itself, so a check made here would not bind where the request (and
    its credentials) goes."""
    if username not in WEB_LAN_LINK_USERS:
        return frozenset()
    if WEB_PROXY:
        _warn_once("WEB_LAN_LINK_USERS is ignored while WEB_PROXY is set: the proxy resolves the names itself")
        return frozenset()
    return frozenset(host_port(u) for u in urls if re.match(r"^https?://", u or "", re.I) and host_port(u)[0])


def _parse_lan_credentials(raw: str) -> Dict[Tuple[str, Optional[int]], str]:
    """WEB_LAN_CREDENTIALS ("user:password@host:port", comma-separated) as {(host, port): Basic header}.
    Sent only to that host:port, and only while the user's own link opened it."""
    out: Dict[Tuple[str, Optional[int]], str] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        userinfo, at, hostpart = item.rpartition("@")
        key = host_port("http://" + hostpart) if at and ":" in userinfo else ("", None)
        if not key[0]:
            logger.warning("WEB_LAN_CREDENTIALS: an entry is not user:password@host[:port]; ignored")
            continue
        out[key] = "Basic " + base64.b64encode(userinfo.encode("utf-8")).decode("ascii")
    return out


WEB_LAN_CREDENTIALS = _parse_lan_credentials(os.getenv("WEB_LAN_CREDENTIALS") or "")


async def _check_url(url: str, lan: LanHosts = frozenset()) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url if url and "://" not in url else url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WebError("only http and https addresses can be read")
    if await _browser.host_blocked(*host_port(url), lan=lan):
        raise WebError(f"{parsed.hostname} is not on the public internet (or could not be resolved)")
    return url


async def web_read(username: str, url: str, lan: LanHosts = frozenset()) -> Dict[str, Any]:
    """A page's title, final URL and readable paragraphs; cached for ten minutes. `lan`: the host:ports
    of the user's own links, which may be LAN addresses."""
    url = await _check_url(url, lan)
    now = time.monotonic()
    hit = _page_cache.get(url)
    if hit and now - hit[0] < PAGE_CACHE_SECONDS:
        return hit[1]
    async with _slot(username):
        # Problem: a public page read in the same turn could send requests (an <img>, a submitted form)
        #   to the user's LAN host with its credentials. Fix: only the page being visited is opened.
        final_url, html = await _browser.page_html(url, lan & {host_port(url)})
    # Problem: each parse of a large page (two here, more in page_html's content_frame) held the
    #   event loop for 0.2-0.8 s, and with it every stream and every run's step dispatch.
    # Root Cause: readable_paragraphs and page_links are synchronous html.parser passes.
    # Fix: they run in a worker thread; the bot check and the cache stay on the loop.
    title, paragraphs, images = await asyncio.to_thread(readable_paragraphs, html, final_url)
    if is_bot_check(html, paragraphs):
        # Reported, never bypassed (attachments_and_web.md §2): the check page is not the page.
        raise WebError(f"{urlparse(final_url).hostname} answered with a bot check (a verification page) instead of the page; "
                       "it was not bypassed. Tell the user; they can open it in their own browser, or paste the text.")
    links = await asyncio.to_thread(page_links, html, final_url)
    page = {"url": final_url, "title": title, "paragraphs": paragraphs, "images": images, "links": links}
    _page_cache[url] = (now, page)
    _page_cache.move_to_end(url)
    while len(_page_cache) > PAGE_CACHE_ENTRIES:
        _page_cache.popitem(last=False)
    logger.info("Web read %s: %s paragraphs", final_url, len(paragraphs))
    return page


async def _fetch_image(context, url: str, referer: str, lan: LanHosts = frozenset()) -> Tuple[bytes, str]:
    """The bytes of one image through the browser's own request channel (its headers, its proxy; no cookies),
    following at most 5 redirects, each hop checked like a page's requests."""
    for _ in range(6):
        parsed = urlparse(url)
        key = host_port(url)
        if parsed.scheme not in ("http", "https") or await _browser.host_blocked(*key, lan=lan):
            raise WebError("the image's address is not on the public internet")
        headers = {"Referer": referer, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
        if key in lan and WEB_LAN_CREDENTIALS.get(key):
            headers["Authorization"] = WEB_LAN_CREDENTIALS[key]
        resp = await context.request.get(url, headers=headers,
                                         max_redirects=0, timeout=NAV_TIMEOUT_MS)
        try:
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                url = urljoin(url, resp.headers["location"])
                continue
            if resp.status >= 400:
                raise WebError(f"the image could not be fetched (HTTP {resp.status})")
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            length = (resp.headers.get("content-length") or "").strip()
            if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                raise WebError(f"the image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
            data = await resp.body()
            if len(data) > MAX_IMAGE_BYTES:
                raise WebError(f"the image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
            if not ctype.startswith("image/") and data[:4] not in (b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"\x89PNG", b"GIF8", b"RIFF"):
                raise WebError(f"the address did not return an image ({ctype or 'no content type'})")
            return data, ctype
        finally:
            dispose = getattr(resp, "dispose", None)
            if callable(dispose):
                await dispose()
    raise WebError("the image's address redirects too many times")


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


@contextlib.asynccontextmanager
async def _image_context():
    """A fresh browser context for fetching images through its request channel, closed on the way out."""
    browser = await _browser.get()
    context = await browser.new_context(user_agent=_browser.user_agent, locale="en-US", accept_downloads=False)
    try:
        yield context
    finally:
        await context.close()


async def _fetched_small(context, url: str, referer: str, lan: LanHosts, max_side: int, animate: bool) -> Dict[str, Any]:
    """One image fetched (_fetch_image) and shrunk: {dataUrl, bytes}, or {error} with the reason, worded for the model."""
    try:
        data, ctype = await _fetch_image(context, url, referer, lan)
        small, mime = await asyncio.to_thread(shrink_image, data, ctype, max_side, animate)
        return {"dataUrl": _data_url(small, mime), "bytes": len(small)}
    except WebError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a network failure on one image is that image's to report
        return {"error": f"the image could not be fetched ({str(exc).splitlines()[0][:120]})"}


async def web_images(username: str, url: str, numbers: List[int], lan: LanHosts = frozenset()) -> List[Dict[str, Any]]:
    """Images of a page by their number in its web_read, fetched and shrunk, as data URLs: one entry per number asked."""
    page = await web_read(username, url, lan)
    by_n = {img["n"]: img for img in page.get("images") or []}
    out: List[Dict[str, Any]] = []
    async with _slot(username), _image_context() as context:
        for n in numbers[:MAX_IMAGES_PER_CALL]:
            img = by_n.get(n)
            if img is None:
                out.append({"n": n, "error": f"the page has no image {n} (it has {len(by_n)})"})
                continue
            small = await _fetched_small(context, img["url"], page["url"], lan & {host_port(page["url"])}, IMAGE_MAX_SIDE, True)
            out.append({"n": n, **small} if "error" in small else {"n": n, "alt": img.get("alt") or "", **small})
    logger.info("Web images %s: %d of %d fetched", page["url"], sum(1 for o in out if "dataUrl" in o), len(out))
    return out


#: The longest side of an image shown to a model (view_images): ~800-1,400 tokens on the vision APIs, against
#: ~2,000 at the chapter size, and the text in an image stays legible.
VIEW_IMAGE_MAX_SIDE = 1024
_DATA_URL_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", re.I | re.S)


async def view_images(username: str, srcs: List[str]) -> List[Dict[str, Any]]:
    """A chapter's images as the model will see them (wc_agent view_images): one entry per src, a JPEG data URL
    at most VIEW_IMAGE_MAX_SIDE on its longest side, or the reason it could not be shown.

    An image the chapter holds inline (a data URL) is shrunk here; one it links to is fetched through the
    browser's request channel like a page's images — public addresses only, its own origin as the referrer.
    """
    out: List[Optional[Dict[str, Any]]] = [None] * len(srcs)
    remote: List[int] = []
    for i, src in enumerate(srcs):
        m = _DATA_URL_RE.match(src or "")
        if m:
            try:
                small, mime = await asyncio.to_thread(shrink_image, base64.b64decode(m.group(2)), m.group(1).lower(), VIEW_IMAGE_MAX_SIDE)
                out[i] = {"dataUrl": _data_url(small, mime), "bytes": len(small)}
            except Exception as exc:  # noqa: BLE001 — a broken inline image is that image's to report
                out[i] = {"error": f"the image could not be read ({str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__})"}
        elif urlparse(src or "").scheme in ("http", "https"):
            remote.append(i)
        else:
            out[i] = {"error": "the image has no address the server can fetch"}
    if remote:
        if not available():
            for i in remote:
                out[i] = {"error": "the image is on the web and the server has no browser to fetch it"}
        else:
            async with _slot(username), _image_context() as context:
                for i in remote:
                    parsed = urlparse(srcs[i])
                    out[i] = await _fetched_small(context, srcs[i], f"{parsed.scheme}://{parsed.netloc}/", frozenset(), VIEW_IMAGE_MAX_SIDE, False)
    logger.info("View images: %d of %d shown", sum(1 for o in out if o and "dataUrl" in o), len(srcs))
    return [o or {"error": "not fetched"} for o in out]


# ── Pasted images (the editor's paste: docs/features/attachments_and_web.md §2f) ──
#
# Problem: a fragment copied out of a web page pastes as <img src="http://…">.
#   The app is served over https, so an http image is mixed content the
#   browser refuses, and any remote host can vanish.
# Fix: the editor sends a paste's image addresses here; each is fetched by the
#   server, shrunk like web_images, and comes back as a data URL the chapter
#   keeps inline.
#
# Which addresses: globally routable ones only (ipaddress.is_global, and for
# IPv6 also inside 2000::/3; NAT64, IPv4-compatible, 6to4, Teredo and fec0::/10
# are refused, an IPv4-mapped address is judged as its IPv4), plus exactly the
# LAN hosts named in PASTE_IMAGE_LAN_HOSTS ("host:port", "[v6]:port", or a
# bare host for its scheme's default port). Loopback and link-local (the cloud
# metadata address) are refused even when named, as are non-ASCII or
# non-printable host names and addresses with credentials. So are the host's
# own interface addresses and on-link prefixes (local_networks), unless named:
# "globally routable" is not "outside this LAN".
#
# How it connects: each hop is resolved ONCE and every address must pass; the
# connection goes to a checked address (IPv6/IPv4 interleaved, a short connect
# timeout each), the URL's host replaced by that IP while the Host header and
# TLS SNI/verification keep the name, so a name that answers differently on a
# second lookup (DNS rebinding) reaches nothing the check refused. No
# connection is kept alive (a pooled connection to one IP would carry a second
# name past its certificate check), no cookie is stored, one TLS context
# serves every request. Through WEB_PROXY the checked IP goes to the proxy
# too; only a SOCKS proxy is used, since it carries the SNI name — with any
# other proxy, public images are refused (proxy_warnings says so at startup).
# Named LAN hosts are fetched directly.
#
# Limits: a body with a Content-Encoding other than identity is refused (httpx
# would inflate it before any check), raw bytes are cut at MAX_IMAGE_BYTES as
# they stream, and shrink_image decodes only header-named JPEG/PNG/GIF/WebP
# within its pixel, scan and decode-memory caps. Slots: PASTE_IMAGE_CONCURRENCY
# for the process (FairSlots, round-robin across waiting users), each held
# from the fetch through the decode, and past a cancelled request until its
# decode thread ends; decodes run on a pool of that many threads and share
# PASTE_DECODE_MEMORY by their decode_cost (ByteBudget). An account
# has PASTE_REQUESTS_PER_USER request places (per-account caps assume trusted
# accounts; registration is open); a request that waits past
# PASTE_PLACE_WAIT_S for one, or past PASTE_QUEUE_WAIT_S for its first slot,
# gets 429 with Retry-After (PasteBusy) and the editor retries it. Each image
# has a deadline, and so does a request, counted from its first slot.
#
# The client only ever sees "could not be imported": the reason is logged
# (escaped; the address as scheme, host and path), never returned, so the
# endpoint cannot be used to probe what answers where.

#: Addresses one request may carry. The editor sends batches of 6 (PASTE_IMAGE_BATCH); a tab loaded
#: before that change sends 12, which is still taken (the slots bound how many run at once).
MAX_PASTE_IMAGES = 12
#: Fetch-and-decode slots shared by every paste request in the process.
PASTE_IMAGE_CONCURRENCY = 4
#: Decode memory shared by the pasted images decoding at once (each decode's decode_cost is held
#: until it ends): one large photo may take most of it while the others wait.
PASTE_DECODE_MEMORY = 384 * 1024 * 1024
#: Idle read timeout of one response.
PASTE_IMAGE_TIMEOUT_S = 20.0
#: Connecting to one checked address: short, so a dead one leaves time for the next.
PASTE_CONNECT_TIMEOUT_S = 5.0
#: One image, all its hops: fetched within this.
PASTE_IMAGE_DEADLINE_S = 25.0
#: A request's work, from its first slot. The whole of a request stays under a reverse proxy's usual
#: 60 s timeout: PASTE_PLACE_WAIT_S + PASTE_QUEUE_WAIT_S + this = 53 s.
PASTE_REQUEST_DEADLINE_S = 40.0
#: How long a request may wait for its first fetch slot (the work deadline starts after it); past it, 429.
PASTE_QUEUE_WAIT_S = 10.0
#: How long a request may wait for one of its account's places; past it, 429 (the editor retries).
PASTE_PLACE_WAIT_S = 3.0
#: Paste requests one account may have in flight; past it, 429. Per-account caps assume trusted
#: accounts: registration is open, so many accounts can share the process's slots between them.
PASTE_REQUESTS_PER_USER = 2
#: How often the host's own interface networks are read again (refused unless named).
LOCAL_NETWORKS_REFRESH_S = 300.0
#: A global IPv6 network of the host's is widened to this prefix. /64 by default: on a hosting
#: provider a wider prefix would refuse the neighbouring customers' public sites. At home, with a
#: delegated prefix (often a /56) whose sibling /64s are also this LAN, set PASTE_LOCAL_IPV6_PREFIX=56.
LOCAL_IPV6_PREFIX = int(os.getenv("PASTE_LOCAL_IPV6_PREFIX") or 64)
PASTE_IMAGE_ERROR = "could not be imported"
_DEFAULT_PORTS = {"http": 80, "https": 443}
#: IPv6 ranges refused outright: they embed or translate to an IPv4 address the IPv6 checks do not see.
_IPV6_REFUSED = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "::/96", "2002::/16", "2001::/32", "fec0::/10")]
#: A public IPv6 address must lie here (global unicast); anything else fails closed.
_IPV6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")


def _parse_lan_hosts(raw: str) -> set:
    """PASTE_IMAGE_LAN_HOSTS as {(host, port or None, path prefix or "")}: "host", "host:port",
    "[v6]:port", each optionally followed by a path prefix ("host:port/pics/") that the image's path
    must start with."""
    out = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            parts = urlsplit("//" + item)
            if not parts.hostname:
                raise ValueError("no host")
            prefix = parts.path if parts.path not in ("", "/") else ""
            if prefix and not prefix.endswith("/"):
                prefix += "/"   # "/pics" must not match "/pics-private"
            out.add((parts.hostname.lower(), parts.port, prefix))
        except ValueError:
            logger.warning("PASTE_IMAGE_LAN_HOSTS: %r is not host, host:port or [v6]:port (with an optional path); ignored", item)
    return out


PASTE_IMAGE_LAN_HOSTS = _parse_lan_hosts(os.getenv("PASTE_IMAGE_LAN_HOSTS") or "")
#: Tests swap in httpx.MockTransport instances.
_paste_transport: Any = None
_paste_proxy_transport: Any = None
#: Per event loop (a WeakKeyDictionary: an id() would be reused by the next loop, carrying state over).
_paste_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, FairSlots]" = weakref.WeakKeyDictionary()
_decode_budgets: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, ByteBudget]" = weakref.WeakKeyDictionary()


class PasteRefused(Exception):
    """A pasted image the server will not import; the reason is logged, never returned."""


class FairSlots:
    """PASTE_IMAGE_CONCURRENCY fetch-and-decode slots for the whole process, handed out round-robin
    across the users waiting for one: uncontended, one user may use them all (a long paste is not
    slowed for nothing); contended, a freed slot goes to the next waiting USER, not the next waiting
    fetch, so one account's queued images cannot crowd out another's."""

    def __init__(self, size: int) -> None:
        self.free = size
        self.waiting: "OrderedDict[str, List[asyncio.Future]]" = OrderedDict()
        self.last_served: Optional[str] = None

    async def acquire(self, user: str) -> None:
        if self.free > 0 and not self.waiting:
            self.free -= 1
            self.last_served = user
            return
        fut = asyncio.get_running_loop().create_future()
        self.waiting.setdefault(user, []).append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()   # handed over just as it was cancelled: pass it on
            else:
                queue = self.waiting.get(user, [])
                if fut in queue:
                    queue.remove(fut)
                    if not queue:
                        del self.waiting[user]
            raise

    def release(self) -> None:
        while self.waiting:
            if len(self.waiting) > 1 and next(iter(self.waiting)) == self.last_served:
                self.waiting.move_to_end(self.last_served)   # whoever was served last waits behind the others
            user, queue = next(iter(self.waiting.items()))
            fut = queue.pop(0)
            if queue:
                self.waiting.move_to_end(user)   # this user's next turn comes after everyone else's
            else:
                del self.waiting[user]
            if not fut.done():
                fut.set_result(None)
                self.last_served = user
                return
        self.free += 1


def _paste_slot() -> FairSlots:
    """The process-wide fetch-and-decode slots (one set per event loop)."""
    loop = asyncio.get_running_loop()
    if loop not in _paste_slots:
        _paste_slots[loop] = FairSlots(PASTE_IMAGE_CONCURRENCY)
    return _paste_slots[loop]


class ByteBudget:
    """PASTE_DECODE_MEMORY shared by the decodes running at once, first come first served: a decode
    holds its decode_cost until it ends, and a large one waits until enough is free (one larger than
    the whole budget waits for all of it)."""

    def __init__(self, total: int) -> None:
        self.total, self.used = total, 0
        self.waiting: List[Tuple[int, asyncio.Future]] = []

    def _grant(self) -> None:
        while self.waiting and self.used + self.waiting[0][0] <= self.total:
            amount, fut = self.waiting.pop(0)
            if not fut.done():
                self.used += amount
                fut.set_result(None)

    async def acquire(self, amount: int) -> int:
        amount = min(max(0, amount), self.total)
        if not self.waiting and self.used + amount <= self.total:
            self.used += amount
            return amount
        fut = asyncio.get_running_loop().create_future()
        self.waiting.append((amount, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release(amount)
            else:
                self.waiting = [w for w in self.waiting if w[1] is not fut]
                self._grant()
            raise
        return amount

    def release(self, amount: int) -> None:
        self.used -= amount
        self._grant()


def _decode_budget() -> ByteBudget:
    loop = asyncio.get_running_loop()
    if loop not in _decode_budgets:
        _decode_budgets[loop] = ByteBudget(PASTE_DECODE_MEMORY)
    return _decode_budgets[loop]


def _escaped(text: str, limit: int = 200) -> str:
    """Text for one log line: control and other non-printable characters as \\xNN, at most `limit` long."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text[:limit])


def _log_src(src: str) -> str:
    """A pasted address for the log: scheme, host and path only, control characters escaped."""
    try:
        parts = urlsplit(src)
        text = f"{parts.scheme}://{parts.hostname or ''}{parts.path}"
    except ValueError:
        text = "(unparseable address)"
    return _escaped(text)


def _resolve(host: str) -> List[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def wire_path(url: str) -> Optional[str]:
    """The path the request will really carry (httpx normalises "/a/../b" to "/b"), without its query;
    None when a segment is still a dot segment once percent-decoded ("%2e%2e"), or holds an encoded
    slash or backslash ("%2f", "%5c") — what a LAN server may resolve to another directory."""
    import httpx
    path = httpx.URL(url).raw_path.decode("ascii", "replace").split("?", 1)[0]
    if "\\" in path:
        return None   # sent as it is; a server that treats "\\" as a separator resolves "..\\" past the prefix
    for segment in path.split("/"):
        lowered = segment.lower()
        if unquote(segment) in (".", "..") or "%2f" in lowered or "%5c" in lowered:
            return None
    return path


def _named_lan_host(host: str, scheme: str, port: int, path: Optional[str] = "") -> bool:
    """Is host:port named in PASTE_IMAGE_LAN_HOSTS (a bare host: on its scheme's default port), with
    `path` (wire_path: None when unsafe) under the entry's path prefix if it has one?"""
    for name, entry_port, prefix in PASTE_IMAGE_LAN_HOSTS:
        if name != host or (entry_port != port if entry_port is not None else port != _DEFAULT_PORTS.get(scheme)):
            continue
        if not prefix or (path is not None and path.startswith(prefix)):
            return True
    return False


_local_nets: List[Any] = []
_local_nets_at = -1e9


def _iface_is_point_to_point(iface: str) -> bool:
    """A tunnel (WireGuard, tun, PPP, a tailnet): IFF_POINTOPOINT in /sys/class/net/<iface>/flags. Its
    routes (a VPN's 0.0.0.0/1 + 128.0.0.0/1) are not a LAN."""
    try:
        with open(f"/sys/class/net/{iface}/flags") as f:
            return bool(int(f.read().strip(), 16) & 0x10)
    except (OSError, ValueError):
        return False


def parse_proc_route(text: str, point_to_point=_iface_is_point_to_point) -> Tuple[List[Any], List[Any]]:
    """From /proc/net/route: the gateway-less routes of non-tunnel interfaces (candidate on-link
    prefixes; local_networks keeps those holding one of the host's own addresses), and the default
    gateways (a /32 each: the router itself)."""
    onlink: List[Any] = []
    gateways: List[Any] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 8 or point_to_point(parts[0]):
            continue
        dest = ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(parts[1]), "little"))
        gateway = ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(parts[2]), "little"))
        mask = ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(parts[7]), "little"))
        if parts[2] == "00000000" and parts[7] != "00000000":
            onlink.append(ipaddress.ip_network(f"{dest}/{mask}", strict=False))
        elif parts[1] == "00000000" and parts[7] == "00000000" and parts[2] != "00000000":
            gateways.append(ipaddress.ip_network(f"{gateway}/32"))
    return onlink, gateways


def parse_proc_fib_trie(text: str) -> List[Any]:
    """The host's own IPv4 addresses (the "/32 host LOCAL" leaves) from /proc/net/fib_trie."""
    nets: List[Any] = []
    last = None
    for line in text.splitlines():
        token = line.strip()
        if token.startswith("|-- "):
            last = token[4:]
        elif token == "/32 host LOCAL" and last:
            nets.append(ipaddress.ip_network(f"{last}/32"))
    return nets


class ExactAddress(ipaddress.IPv6Network):
    """One of the host's own addresses that stands for itself alone (never widened): a tunnel's."""


def parse_proc_if_inet6(text: str, point_to_point=_iface_is_point_to_point) -> List[Any]:
    """The host's IPv6 addresses, each with its prefix, from /proc/net/if_inet6. On a tunnel (point-to-
    point) interface only the address itself: still the host's own, but its prefix is not a LAN."""
    nets: List[Any] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and len(parts[0]) == 32:
            addr = ":".join(parts[0][k:k + 4] for k in range(0, 32, 4))
            if len(parts) >= 6 and point_to_point(parts[5]):
                nets.append(ExactAddress(f"{addr}/128"))
            else:
                nets.append(ipaddress.ip_network(f"{addr}/{int(parts[2], 16)}", strict=False))
    return nets


def combine_ipv4_networks(onlink: List[Any], gateways: List[Any], own: List[Any]) -> List[Any]:
    """The host's own addresses, its default gateways, and the on-link prefixes holding one of its own
    addresses (a gateway-less route that holds none is not this host's LAN)."""
    return own + gateways + [n for n in onlink if any(a.network_address in n for a in own)]


def _proc_local_networks() -> List[Any]:
    """The host's own addresses, the on-link prefixes that hold one of them, its default gateways and
    its IPv6 networks, read from /proc (Linux)."""
    with open("/proc/net/route") as f:
        onlink, gateways = parse_proc_route(f.read())
    own: List[Any] = []
    try:
        with open("/proc/net/fib_trie") as f:
            own = parse_proc_fib_trie(f.read())
    except OSError:
        pass
    nets = combine_ipv4_networks(onlink, gateways, own)
    try:
        with open("/proc/net/if_inet6") as f:
            nets += parse_proc_if_inet6(f.read())
    except OSError:
        pass
    return nets


def _mask_prefix(mask: str) -> int:
    """A netmask in either family's notation ("255.255.255.0", "ffff:ffff:ffff:ffff::") as a length."""
    return bin(int(ipaddress.ip_address(mask))).count("1")


def _probe_local_networks() -> List[Any]:
    """Where /proc is not there: psutil's interface addresses with their netmasks, else the address
    the default route leaves from (one address — an IPv6 one kept as its /64 — and a multi-homed
    host's others missed; local_networks warns)."""
    nets: List[Any] = []
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family in (socket.AF_INET, socket.AF_INET6) and a.address:
                    host = a.address.split("%")[0]
                    try:
                        nets.append(ipaddress.ip_network(f"{host}/{_mask_prefix(a.netmask)}" if a.netmask else host, strict=False))
                    except ValueError:
                        nets.append(ipaddress.ip_network(host))
        return nets
    except ImportError:
        pass
    for family, probe in ((socket.AF_INET, "10.255.255.255"), (socket.AF_INET6, "fd00::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 1))   # UDP: no packet is sent; the kernel only picks the source address
                addr = sock.getsockname()[0].split("%")[0]
                nets.append(ipaddress.ip_network(f"{addr}/64" if ":" in addr else addr, strict=False))
        except OSError:
            pass
    _warn_once("local networks: no /proc and no psutil; only the default route's own address is known "
               "(pip install psutil to know every interface)" if nets else
               "local networks: none could be found; the host's own addresses are NOT refused")
    return nets


_warned: set = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def _widen(net: Any) -> Any:
    """A global IPv6 network widened to LOCAL_IPV6_PREFIX (its delegated prefix); others as they are."""
    if isinstance(net, ExactAddress):
        return net
    if net.version == 6 and net.subnet_of(_IPV6_GLOBAL_UNICAST) and net.prefixlen > LOCAL_IPV6_PREFIX:
        return net.supernet(new_prefix=LOCAL_IPV6_PREFIX)
    return net


def local_networks() -> List[Any]:
    """The host's own interface networks, re-read every LOCAL_NETWORKS_REFRESH_S. "Globally routable"
    is not "outside this LAN": the server's own public addresses, its router, and a LAN device's
    global IPv6 address in the host's delegated prefix are all is_global."""
    global _local_nets, _local_nets_at
    now = time.monotonic()
    if now - _local_nets_at >= LOCAL_NETWORKS_REFRESH_S:
        try:
            nets = _proc_local_networks()
        except OSError:
            nets = _probe_local_networks()
        _local_nets = list(dict.fromkeys(_widen(n) for n in nets if not (n.is_loopback or n.is_link_local)))
        _local_nets_at = now
    return _local_nets


def in_local_networks(ip: Any) -> bool:
    return any(ip.version == net.version and ip in net for net in local_networks())


def paste_address_allowed(addr: str, named: bool) -> bool:
    """May a pasted image's connection go to `addr`? Globally routable, or a named LAN host; never
    loopback, link-local, multicast, unspecified, or an IPv6 range that hides an IPv4 address.
    A public IPv6 address must also lie in 2000::/3 (global unicast), so a range is_global misjudges
    (SIIT ::ffff:0:0:0/96 is is_global on Python 3.12) fails closed instead of open."""
    ip = ipaddress.ip_address(addr.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return paste_address_allowed(str(ip.ipv4_mapped), named)
        if any(ip in net for net in _IPV6_REFUSED):
            return False
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    if named:
        return True
    if ip.version == 6 and ip not in _IPV6_GLOBAL_UNICAST:
        return False
    if in_local_networks(ip):
        return False   # the host itself, its router, or a device on its own links
    return ip.is_global


async def paste_targets(host: str, scheme: str, port: Optional[int], path: Optional[str] = "") -> Tuple[List[str], bool]:
    """The checked addresses a pasted image's hop may connect to (in resolver order), and whether
    the host is a named LAN host. Every address the name resolves to must pass. Raises PasteRefused."""
    host = (host or "").lower().strip("[]")
    if not host or not host.isascii() or not host.isprintable():
        raise PasteRefused("host is empty, not ASCII or not printable")
    port = port or _DEFAULT_PORTS.get(scheme, 0)
    named = _named_lan_host(host, scheme, port, path)
    try:
        addresses = await asyncio.to_thread(_resolve, host)
    except (socket.gaierror, ValueError, OSError, UnicodeError) as exc:
        raise PasteRefused(f"{host} did not resolve ({exc})")
    addresses = list(dict.fromkeys(a.split("%")[0] for a in addresses))
    if not addresses:
        raise PasteRefused(f"{host} did not resolve")
    for addr in addresses:
        if not paste_address_allowed(addr, named):
            raise PasteRefused(f"{host} resolves to {addr}, not a public address nor a named LAN host")
    return addresses, named


def _interleave_families(addresses: List[str]) -> List[str]:
    """The checked addresses alternating IPv6 and IPv4, starting with the resolver's first family
    (a dead family no longer costs every address of it before the other is tried)."""
    first_v6 = ":" in addresses[0]
    a = [x for x in addresses if (":" in x) == first_v6]
    b = [x for x in addresses if (":" in x) != first_v6]
    out = []
    for i in range(max(len(a), len(b))):
        out += a[i:i + 1] + b[i:i + 1]
    return out


def _pinned_url(url: str, ip: str) -> str:
    """`url` with its host replaced by the checked address."""
    parsed = urlparse(url)
    netloc = f"[{ip}]" if ":" in ip else ip
    if parsed.port:
        netloc += f":{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


async def _read_capped(resp) -> bytes:
    """A response body as it came on the wire, cut at MAX_IMAGE_BYTES; an encoded body is refused."""
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoding not in ("", "identity"):
        raise PasteRefused(f"Content-Encoding {encoding[:40]}")
    length = (resp.headers.get("content-length") or "").strip()
    if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
        raise PasteRefused(f"Content-Length {length} over the cap")
    chunks, total = [], 0
    async for chunk in resp.aiter_raw():
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            raise PasteRefused(f"body over {MAX_IMAGE_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _get_once(client, url: str, parsed, ip: Optional[str]):
    """One GET of one hop: ("redirect", location) or ("body", bytes)."""
    headers = {"Referer": f"{parsed.scheme}://{parsed.netloc}/", "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
               "Accept-Encoding": "identity"}
    extensions = {}
    target = url
    if ip is not None:
        target = _pinned_url(url, ip)
        headers["Host"] = parsed.netloc.rsplit("@", 1)[-1]
        if parsed.scheme == "https":
            extensions["sni_hostname"] = parsed.hostname
    async with client.stream("GET", target, headers=headers, extensions=extensions) as resp:
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            return "redirect", resp.headers["location"]
        if resp.status_code >= 400:
            raise PasteRefused(f"HTTP {resp.status_code}")
        return "body", await _read_capped(resp)


async def _fetch_pasted_image(clients: Dict[str, Any], url: str) -> bytes:
    """One pasted image's bytes, following at most 5 redirects, every hop checked and pinned."""
    import httpx
    for _ in range(6):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            raise PasteRefused("unsupported address")
        addresses, named = await paste_targets(parsed.hostname or "", parsed.scheme, parsed.port, wire_path(url))
        proxied = bool(WEB_PROXY) and not named
        client = clients["public"] if proxied else clients["direct"]
        if client is None:
            raise PasteRefused("WEB_PROXY is set but no proxied client could be made")
        outcome, last_exc = None, None
        for ip in _interleave_families(addresses):
            try:
                outcome = await _get_once(client, url, parsed, ip)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc   # that address did not answer: the next checked one may
        if outcome is None:
            raise PasteRefused(f"no checked address answered ({type(last_exc).__name__})")
        if outcome[0] == "redirect":
            url = urljoin(url, outcome[1])
            continue
        return outcome[1]
    raise PasteRefused("too many redirects")


def _no_cookies():
    """A cookie jar that stores nothing: a pasted image's request never carries another's cookie."""
    from http.cookiejar import CookieJar, DefaultCookiePolicy

    class Refuse(DefaultCookiePolicy):
        def set_ok(self, cookie, request):
            return False

        def return_ok(self, cookie, request):
            return False

    return CookieJar(policy=Refuse())


async def _first_of(event: asyncio.Event, task) -> None:
    """Returns when `event` is set or `task` is done, whichever comes first."""
    waiter = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait({waiter, task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()


_ssl_ctx: Any = None


def _ssl_context():
    """The TLS context for pasted images, built once (loading the CA bundle is slow; the first call
    runs off the event loop): httpx would rebuild it for every client, that is every request."""
    global _ssl_ctx
    if _ssl_ctx is None:
        import ssl
        try:
            import certifi
            _ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


def _proxy_carries_sni(proxy: str) -> bool:
    """Can pastes go through this proxy pinned? A SOCKS5 proxy carries the TLS name (httpx speaks only
    SOCKS5 — socks4:// is refused when the client is made); an HTTP proxy's CONNECT tunnel does not
    (httpcore verifies the certificate against the pinned IP), so every https image would fail —
    any other proxy is refused for pastes outright."""
    return proxy.lower().startswith(("socks5://", "socks5h://"))


def proxy_warnings(proxy: Optional[str]) -> List[str]:
    """What the startup log says about WEB_PROXY for pasted images — by the same rule the clients use."""
    if not proxy:
        return []
    if not _proxy_carries_sni(proxy):
        return ["WEB_PROXY is not a SOCKS proxy: pasted images from public addresses are refused "
                "(an HTTP proxy's tunnel cannot carry the TLS name of a pinned address)"]
    try:
        import socksio  # noqa: F401
    except ImportError:
        return ["WEB_PROXY is a SOCKS proxy but socksio is not installed (pip install 'httpx[socks]'): "
                "pasted images from public addresses will be refused"]
    return []


for _warning in proxy_warnings(WEB_PROXY):
    logger.warning(_warning)


def _paste_clients(httpx, ua: str) -> Dict[str, Any]:
    common = dict(follow_redirects=False, trust_env=False, headers={"User-Agent": ua}, verify=_ssl_context(),
                  timeout=httpx.Timeout(PASTE_IMAGE_TIMEOUT_S, connect=PASTE_CONNECT_TIMEOUT_S),
                  limits=httpx.Limits(max_keepalive_connections=0))
    common_jar = _no_cookies   # a CookieJar itself: httpx keeps it (a Cookies object it would copy into a default jar)
    direct = httpx.AsyncClient(transport=_paste_transport, cookies=common_jar(), **common)
    if not WEB_PROXY:
        return {"direct": direct, "public": direct}
    if not _proxy_carries_sni(WEB_PROXY):
        return {"direct": direct, "public": None}   # refused: see _proxy_carries_sni; warned at startup
    try:
        public = httpx.AsyncClient(transport=_paste_proxy_transport, cookies=common_jar(),
                                   **({} if _paste_proxy_transport else {"proxy": WEB_PROXY}), **common)
    except Exception as exc:  # noqa: BLE001 — e.g. a SOCKS proxy without socksio: public images fail closed
        logger.warning("Pasted images: no client through WEB_PROXY (%s); public images are refused", exc)
        public = None
    return {"direct": direct, "public": public}


class PasteBusy(Exception):
    """Not started in time: no place for the account within PASTE_PLACE_WAIT_S, or no fetch slot
    within PASTE_QUEUE_WAIT_S. Answered 429 with Retry-After; the editor retries."""


#: Event loop → user → that user's request places.
_user_requests: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()
_decode_pool: Optional[Any] = None


def _user_semaphore(table, username: str, size: int) -> asyncio.Semaphore:
    per_loop = table.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault(username, asyncio.Semaphore(size))


def _decoder():
    """The decode threads, PASTE_IMAGE_CONCURRENCY of them for the whole process: a decode keeps its
    thread until it finishes, even when the request that wanted it has given up, so the cap holds."""
    global _decode_pool
    if _decode_pool is None:
        from concurrent.futures import ThreadPoolExecutor
        _decode_pool = ThreadPoolExecutor(max_workers=PASTE_IMAGE_CONCURRENCY, thread_name_prefix="paste-decode")
    return _decode_pool


async def paste_images(srcs: List[str], username: str = "") -> List[Dict[str, Any]]:
    """Pasted image addresses as data URLs (IMAGE_MAX_SIDE, JPEG): one entry per src, {src, dataUrl} or
    {src, error} with the fixed PASTE_IMAGE_ERROR (the reason goes to the log).

    One user has PASTE_REQUESTS_PER_USER request places: a further request waits briefly for one
    (PASTE_PLACE_WAIT_S), then raises PasteBusy (429; the editor retries it) rather than hold the
    browser's connection. So does a request that gets no fetch slot within PASTE_QUEUE_WAIT_S."""
    place = _user_semaphore(_user_requests, username, PASTE_REQUESTS_PER_USER)
    try:
        await asyncio.wait_for(place.acquire(), PASTE_PLACE_WAIT_S)
    except asyncio.TimeoutError:
        raise PasteBusy()
    try:
        return await _paste_images(srcs, username)
    finally:
        place.release()


async def _paste_images(srcs: List[str], username: str) -> List[Dict[str, Any]]:
    import httpx
    await asyncio.to_thread(_ssl_context)   # the CA bundle loads off the event loop (once)
    clients = _paste_clients(httpx, _browser.user_agent or chromium_user_agent(""))
    srcs = srcs[:MAX_PASTE_IMAGES]
    started = asyncio.Event()   # the request's deadline runs from its first slot, not its wait in the queue
    got_slot: Dict[int, bool] = {}

    async def one(index: int, src: str) -> Dict[str, Any]:
        try:
            # A slot (round-robin across waiting users), held from the fetch through the decode (a
            # fetched body waiting for its decode counts against the cap) — and, when the request
            # gives up mid-decode, until the decode thread finishes, not before.
            slots = _paste_slot()
            await slots.acquire(username)
            got_slot[index] = True
            handed_off = False
            try:
                started.set()
                data = await asyncio.wait_for(_fetch_pasted_image(clients, src), PASTE_IMAGE_DEADLINE_S)
                estimate = await asyncio.to_thread(image_decode_cost, data, IMAGE_MAX_SIDE, True)   # refuses a doomed image first
                budget = _decode_budget()
                cost = await budget.acquire(estimate)
                try:
                    decode = asyncio.get_running_loop().run_in_executor(_decoder(), shrink_image, data, "", IMAGE_MAX_SIDE, True)
                except BaseException:
                    budget.release(cost)
                    raise

                def finished(_done, cost=cost):
                    budget.release(cost)
                    slots.release()

                decode.add_done_callback(finished)
                handed_off = True
                small, out_mime = await asyncio.shield(decode)
            finally:
                if not handed_off:
                    slots.release()
            return {"src": src, "dataUrl": _data_url(small, out_mime), "bytes": len(small)}
        except asyncio.TimeoutError:
            reason = f"over the {PASTE_IMAGE_DEADLINE_S:.0f} s deadline"
        except Exception as exc:  # noqa: BLE001 — PasteRefused, WebError, network errors: logged, not returned
            reason = (str(exc).splitlines() or [type(exc).__name__])[0][:200] or type(exc).__name__
        logger.info("Pasted image not imported (%s): %s", _log_src(src), _escaped(reason))
        return {"src": src, "error": PASTE_IMAGE_ERROR}

    tasks = [asyncio.ensure_future(one(i, s)) for i, s in enumerate(srcs)]
    gathered = asyncio.ensure_future(asyncio.gather(*tasks))
    try:
        try:
            await asyncio.wait_for(asyncio.shield(_first_of(started, gathered)), PASTE_QUEUE_WAIT_S)
        except asyncio.TimeoutError:
            gathered.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)   # let each leave the slot queue
            raise PasteBusy()   # nothing started: a retry later does better than an error per image
        await asyncio.wait_for(gathered, PASTE_REQUEST_DEADLINE_S)
    except asyncio.CancelledError:
        # The client went away (run_until_disconnected): the images still queued or fetching stop too.
        gathered.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    except asyncio.TimeoutError:
        logger.info("Pasted images: the request passed its deadline (queue %s s, work %s s)", PASTE_QUEUE_WAIT_S, PASTE_REQUEST_DEADLINE_S)
        gathered.cancel()
    finally:
        for c in {id(c): c for c in clients.values() if c is not None}.values():
            await c.aclose()
    # An image the deadline caught still waiting for a slot was never tried: the editor sends it again.
    out = [t.result() if t.done() and not t.cancelled() else
           {"src": src, "error": PASTE_IMAGE_ERROR, **({} if got_slot.get(i) else {"retry": True})}
           for i, (t, src) in enumerate(zip(tasks, srcs))]
    logger.info("Pasted images: %d of %d imported", sum(1 for o in out if "dataUrl" in o), len(out))
    return out


async def web_search(username: str, query: str, max_results: int = 8) -> List[Dict[str, str]]:
    query = (query or "").strip()
    if not query:
        raise WebError("the query was empty")
    async with _slot(username):
        _, html = await _browser.page_html(SEARCH_URL + quote_plus(query), frames=False)
    if is_challenge_page(html):
        raise WebError("the search engine refused this search with a bot check; try again later, or read a page you know the address of")
    results = parse_search_results(html, max(1, min(MAX_SEARCH_RESULTS, int(max_results or 8))))
    logger.info("Web search %r: %s results", query, len(results))
    return results


# ── The endpoint (the editor's paste; search, read and images are called by server runs) ──

async def run_until_disconnected(work, is_disconnected, poll_s: float = 1.0):
    """Await `work`, cancelling it when the client has gone (the tab closed, a proxy timed out): the
    fetches and decodes it holds go back to the requests still waiting for them."""
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_s)
            if done:
                return task.result()
            if await is_disconnected():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise HTTPException(status_code=499, detail="The client went away.")
    finally:
        if not task.done():
            task.cancel()


@router.post("/api/web/paste-images")
async def paste_images_endpoint(request: Request):
    username = get_authenticated_username(request)
    body = await request.json()
    srcs = [s.strip() for s in (body.get("srcs") or []) if isinstance(s, str) and s.strip()]
    if len(srcs) > MAX_PASTE_IMAGES:
        raise HTTPException(status_code=400, detail=f"At most {MAX_PASTE_IMAGES} images per request.")
    try:
        return {"images": await run_until_disconnected(paste_images(srcs, username), request.is_disconnected)}
    except PasteBusy:
        raise HTTPException(status_code=429, detail="Pasted images are still being imported; try again shortly.",
                            headers={"Retry-After": "5"})
