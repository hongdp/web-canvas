"""The editor's pasted images (server_web.paste_images, /api/web/paste-images):
which addresses the server fetches, that it connects to an address it
checked, redirects checked per hop, the size, encoding, pixel and time
limits, the shared fetch slots, and that the client only ever sees a fixed
error — on a fake network (httpx.MockTransport) and a fake resolver."""
import asyncio
import base64
import io
import logging
import os

import httpx
import pytest

import server_images
import server_web
from test_runs import book  # noqa: F401 — `book` is a fixture (a logged-in alice)

PUBLIC = "93.184.216.34"
SNIS: list = []   # the TLS name of each request the fake network saw
ADDRESSES = {
    "pics.example": [PUBLIC],
    "two.example": [PUBLIC, "93.184.216.36"],
    "lanpics.example": ["192.0.2.10"],          # a LAN-style host (not globally routable)
    "nas.example": ["198.51.100.20"],
    "v6lan.example": ["fd00::10"],
    "cgnat.example": ["100.64.1.2"],            # CGNAT / tailnet range
    "localhost": ["127.0.0.1"],
    "metadata.example": ["169.254.169.254"],
    "mixed.example": ["93.184.216.35", "203.0.113.5"],
    "nat64.example": ["64:ff9b::a00:1"],        # NAT64 of 10.0.0.1
    "compat.example": ["::a00:1"],              # IPv4-compatible
    "sixtofour.example": ["2002:a00:1::1"],     # 6to4 of 10.0.0.1
    "sitelocal.example": ["fec0::1"],
    "mapped.example": ["::ffff:10.0.0.1"],      # IPv4-mapped private
    "mappedpub.example": ["::ffff:93.184.216.34"],
    "bücher.example": [PUBLIC],                 # resolves fine: only the ASCII rule refuses it
    "siit.example": ["::ffff:0:a00:1"],         # SIIT: is_global on Python 3.12, outside 2000::/3
    "oddv6.example": ["5f00::1"],               # is_global, outside 2000::/3
    "dual.example": ["2606:2800:220:1::1", "2606:2800:220:1::2", PUBLIC],
}


def image(fmt="PNG", w=2400, h=1200) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, fmt)
    return buf.getvalue()


def png(w=2400, h=1200) -> bytes:
    return image("PNG", w, h)


def streamed(body: bytes):
    """A body as a real transport delivers it: streamed (an httpx.Response built from bytes counts as read)."""
    async def gen():
        yield body
    return gen()


@pytest.fixture(autouse=True)
def fresh_paste_state(monkeypatch):
    """Per-loop tables start empty, and the host's own networks are none unless a test names them."""
    import weakref
    monkeypatch.setattr(server_web, "_paste_slots", weakref.WeakKeyDictionary())
    monkeypatch.setattr(server_web, "_decode_budgets", weakref.WeakKeyDictionary())
    monkeypatch.setattr(server_web, "_user_requests", weakref.WeakKeyDictionary())
    monkeypatch.setattr(server_web, "local_networks", lambda: [])


@pytest.fixture
def net(monkeypatch):
    """A fake network. `routes` maps "host/path" (by the Host header) to (status, headers, body);
    `seen` records (connected host, Host header, path) for every request."""
    routes, seen = {}, []
    snis = SNIS
    snis.clear()

    async def handler(request: httpx.Request) -> httpx.Response:
        name = request.headers["host"]
        seen.append((request.url.host, name, request.url.path))
        snis.append(request.extensions.get("sni_hostname"))
        status, headers, body = routes.get(f"{name}{request.url.path}", (404, {}, b""))
        return httpx.Response(status, headers=headers, content=streamed(body))

    resolved = []

    def resolve(host):
        resolved.append(host)
        if host not in ADDRESSES:
            raise OSError("unknown host")
        return ADDRESSES[host]

    monkeypatch.setattr(server_web, "_paste_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(server_web, "_resolve", resolve)
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", set())
    monkeypatch.setattr(server_web, "WEB_PROXY", None)
    return routes, seen, resolved


async def until(condition, timeout=5.0):
    """Poll `condition` until it holds (a generous bound, so a slow machine only waits longer)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.002)


def _place(user):
    return server_web._user_requests[asyncio.get_running_loop()][user]


def targets(host, scheme="http", port=None):
    return asyncio.run(server_web.paste_targets(host, scheme, port))


def use_handler(monkeypatch, handler):
    monkeypatch.setattr(server_web, "_paste_transport", httpx.MockTransport(handler))


# ── which addresses ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("host", ["lanpics.example", "nas.example", "v6lan.example", "cgnat.example", "localhost",
                                  "metadata.example", "mixed.example", "unknown.example", "", "nat64.example",
                                  "compat.example", "sixtofour.example", "sitelocal.example", "mapped.example",
                                  "siit.example", "oddv6.example"])
def test_only_globally_routable_hosts_are_fetched_by_default(net, host):
    with pytest.raises(server_web.PasteRefused):
        targets(host)


def test_a_non_ascii_host_is_refused_before_it_is_resolved(net):
    _, _, resolved = net
    with pytest.raises(server_web.PasteRefused):
        targets("bücher.example")
    assert resolved == []


def test_a_public_host_yields_every_checked_address_in_order(net):
    assert targets("pics.example") == ([PUBLIC], False)
    assert targets("two.example") == ([PUBLIC, "93.184.216.36"], False)
    assert targets("mappedpub.example") == (["::ffff:93.184.216.34"], False)   # judged as its IPv4


def test_a_lan_host_is_fetched_only_when_named_with_its_port(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS",
                        server_web._parse_lan_hosts("lanpics.example:9100, nas.example, [fd00::10]:9100, v6lan.example:9000"))
    assert server_web.PASTE_IMAGE_LAN_HOSTS >= {("lanpics.example", 9100, ""), ("nas.example", None, ""), ("fd00::10", 9100, "")}
    assert targets("lanpics.example", "http", 9100) == (["192.0.2.10"], True)
    with pytest.raises(server_web.PasteRefused):
        targets("lanpics.example", "http", 3000)
    assert targets("nas.example", "http", None) == (["198.51.100.20"], True)   # bare host: its scheme's default port
    assert targets("nas.example", "https", 443)[1] is True
    with pytest.raises(server_web.PasteRefused):
        targets("nas.example", "http", 9100)
    assert targets("v6lan.example", "http", 9000) == (["fd00::10"], True)


def test_loopback_and_link_local_are_refused_even_when_named(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("localhost,metadata.example"))
    for host in ("localhost", "metadata.example"):
        with pytest.raises(server_web.PasteRefused):
            targets(host)


# ── what comes back ───────────────────────────────────────────────────────────

def test_pasted_images_come_back_shrunk_and_every_failure_reads_the_same(net):
    routes, _, _ = net
    routes["pics.example/a.png"] = (200, {"content-type": "image/png"}, png())
    routes["pics.example/b.jpg"] = (200, {"content-type": "text/html"}, b"<html>login</html>")
    srcs = ["http://pics.example/a.png", "http://pics.example/b.jpg", "http://localhost/x.png",
            "http://pics.example/images/default/attachimg.gif"]
    out = asyncio.run(server_web.paste_images(srcs))
    assert [o["src"] for o in out] == srcs
    assert out[0]["dataUrl"].startswith("data:image/jpeg;base64,")
    from PIL import Image
    with Image.open(io.BytesIO(base64.b64decode(out[0]["dataUrl"].split(",", 1)[1]))) as im:
        assert max(im.size) == server_web.IMAGE_MAX_SIDE
    # Not an image, a refused host, a 404: the client cannot tell them apart.
    assert [o.get("error") for o in out[1:]] == [server_web.PASTE_IMAGE_ERROR] * 3


def test_the_format_comes_from_the_bytes_not_the_content_type(net):
    routes, _, _ = net
    routes["pics.example/real.bin"] = (200, {"content-type": "text/plain"}, png(10, 10))
    routes["pics.example/fake.png"] = (200, {"content-type": "image/png"}, b'<?xml version="1.0"?><MPD><BaseURL>http://x/</BaseURL></MPD>')
    real, fake = asyncio.run(server_web.paste_images(["http://pics.example/real.bin", "http://pics.example/fake.png"]))
    assert "dataUrl" in real
    assert fake["error"] == server_web.PASTE_IMAGE_ERROR


def test_a_pasted_animated_gif_stays_animated(net):
    from test_attachments_web import animated_gif
    routes, _, _ = net
    data = animated_gif(300, 200, 6)
    routes["pics.example/moving.gif"] = (200, {"content-type": "image/gif"}, data)
    out = asyncio.run(server_web.paste_images(["http://pics.example/moving.gif"]))
    assert out[0]["dataUrl"] == "data:image/gif;base64," + base64.b64encode(data).decode()


def test_a_pasted_gif_a_cdn_sends_as_an_animated_webp_stays_animated(net):
    """Live: a .gif address answered with an animated WebP (the fetch asks for image/webp) came in as a JPEG still."""
    from test_attachments_web import animated_webp
    routes, _, _ = net
    data = animated_webp(126, 224, 6)
    routes["pics.example/moving.gif"] = (200, {"content-type": "image/webp"}, data)
    out = asyncio.run(server_web.paste_images(["http://pics.example/moving.gif"]))
    assert out[0]["dataUrl"] == "data:image/webp;base64," + base64.b64encode(data).decode()


def test_a_pasted_animated_gif_over_8mb_is_imported_within_the_animation_cap(net):
    from PIL import Image
    from test_attachments_web import _large_synthetic_gif
    routes, _, _ = net
    data = _large_synthetic_gif(800, 600, 16)
    assert 8 * 1024 * 1024 < len(data) < server_web.MAX_IMAGE_BYTES
    routes["pics.example/large.gif"] = (200, {"content-type": "image/gif", "content-length": str(len(data))}, data)
    out = asyncio.run(server_web.paste_images(["http://pics.example/large.gif"]))
    assert "dataUrl" in out[0] and out[0]["dataUrl"].startswith("data:image/gif;base64,")
    assert out[0]["bytes"] <= server_images.MAX_ANIMATION_BYTES
    with Image.open(io.BytesIO(base64.b64decode(out[0]["dataUrl"].split(",", 1)[1]))) as im:
        assert im.format == "GIF" and im.n_frames == 16 and max(im.size) < 800


def test_an_image_that_does_not_decode_is_a_failure(net):
    routes, _, _ = net
    good = png(10, 10)
    routes["pics.example/broken.png"] = (200, {}, good[:33] + b"\x00" * 200)   # a valid header, then garbage
    out = asyncio.run(server_web.paste_images(["http://pics.example/broken.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR


# ── how it connects ───────────────────────────────────────────────────────────

def test_the_connection_goes_to_the_checked_address_even_if_the_name_rebinds(net, monkeypatch):
    routes, seen, _ = net
    routes["rebind.example/a.png"] = (200, {}, png(10, 10))
    answers = [[PUBLIC], ["127.0.0.1"]]
    monkeypatch.setattr(server_web, "_resolve", lambda host: answers.pop(0))
    out = asyncio.run(server_web.paste_images(["http://rebind.example/a.png"]))
    assert "dataUrl" in out[0]
    assert seen == [(PUBLIC, "rebind.example", "/a.png")]
    assert answers == [["127.0.0.1"]]   # resolved once; the second answer was never used


def test_the_next_checked_address_is_tried_when_one_does_not_answer(net, monkeypatch):
    tried = []

    async def handler(request):
        tried.append(request.url.host)
        if request.url.host == PUBLIC:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, content=streamed(png(10, 10)))

    use_handler(monkeypatch, handler)
    out = asyncio.run(server_web.paste_images(["http://two.example/a.png"]))
    assert "dataUrl" in out[0] and tried == [PUBLIC, "93.184.216.36"]


def test_connections_are_not_kept_alive(monkeypatch):
    monkeypatch.setattr(server_web, "_paste_transport", None)
    monkeypatch.setattr(server_web, "WEB_PROXY", None)
    clients = server_web._paste_clients(httpx, "ua")
    assert clients["direct"]._transport._pool._max_keepalive_connections == 0
    asyncio.run(clients["direct"].aclose())


def test_a_redirect_to_a_private_address_is_refused_before_it_is_followed(net):
    routes, seen, _ = net
    routes["pics.example/r.jpg"] = (302, {"location": "http://nas.example/secret.jpg"}, b"")
    routes["pics.example/ok.jpg"] = (301, {"location": "/real.jpg"}, b"")
    routes["pics.example/real.jpg"] = (200, {}, png(10, 10))
    bad, good = asyncio.run(server_web.paste_images(["http://pics.example/r.jpg", "http://pics.example/ok.jpg"]))
    assert bad["error"] == server_web.PASTE_IMAGE_ERROR
    assert all(name != "nas.example" for _, name, _ in seen)
    assert "dataUrl" in good


def test_public_images_go_through_web_proxy_pinned_and_named_lan_hosts_directly(net, monkeypatch):
    routes, seen, _ = net
    routes["lanpics.example:9100/a.png"] = (200, {}, png(10, 10))
    proxied = []

    async def via_proxy(request):
        proxied.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx.Response(200, content=streamed(png(10, 10)))

    monkeypatch.setattr(server_web, "WEB_PROXY", "socks5://proxy.example:9050")
    monkeypatch.setattr(server_web, "_paste_proxy_transport", httpx.MockTransport(via_proxy))
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("lanpics.example:9100"))
    out = asyncio.run(server_web.paste_images(["https://pics.example/p.png", "http://lanpics.example:9100/a.png"]))
    assert all("dataUrl" in o for o in out)
    # The checked IP goes to the proxy, so its own lookup cannot rebind the name; Host and SNI keep it.
    assert proxied == [(PUBLIC, "pics.example", "pics.example")]
    assert seen == [("192.0.2.10", "lanpics.example:9100", "/a.png")]   # pinned, direct


# ── limits ────────────────────────────────────────────────────────────────────

def test_an_encoded_body_is_refused_rather_than_inflated(net):
    routes, _, _ = net
    routes["pics.example/enc.png"] = (200, {"content-encoding": "br"}, png(10, 10))
    out = asyncio.run(server_web.paste_images(["http://pics.example/enc.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR


def test_a_declared_length_over_the_cap_is_refused_before_the_body_is_read(net, monkeypatch):
    monkeypatch.setattr(server_web, "MAX_IMAGE_BYTES", 1000)
    small = png(10, 10)
    read = []

    async def body():
        read.append(1)
        yield small

    async def handler(request):
        return httpx.Response(200, headers={"content-length": " 5000 "}, content=body())

    use_handler(monkeypatch, handler)
    out = asyncio.run(server_web.paste_images(["http://pics.example/declared.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR
    assert read == []


def test_an_undeclared_body_is_cut_off_at_the_cap(net, monkeypatch):
    monkeypatch.setattr(server_web, "MAX_IMAGE_BYTES", 1000)

    async def endless():
        for _ in range(100):
            yield b"\x89PNG" + b"x" * 400

    use_handler(monkeypatch, lambda request: httpx.Response(200, content=endless()))
    out = asyncio.run(server_web.paste_images(["http://pics.example/stream.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR


def test_a_slow_image_is_given_up_at_its_deadline(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_DEADLINE_S", 0.2)

    async def trickle():
        for _ in range(50):
            await asyncio.sleep(0.05)
            yield b"x"

    use_handler(monkeypatch, lambda request: httpx.Response(200, content=trickle()))
    out = asyncio.run(server_web.paste_images(["http://pics.example/slow.png"]))
    assert out == [{"src": "http://pics.example/slow.png", "error": server_web.PASTE_IMAGE_ERROR}]


def test_the_log_names_scheme_host_and_path_only(net):
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    log = logging.getLogger("web_canvas.web")
    handler, level = Keep(), log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        asyncio.run(server_web.paste_images(["http://pics.example/a\x01b.png?token=private#frag"]))
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    line = next(m for m in lines if "not imported" in m)
    assert "http://pics.example/a\\x01b.png" in line
    assert "private" not in line and "frag" not in line and "\x01" not in line


def test_the_endpoint_imports_and_caps_a_request(book, net):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server

    routes, _, _ = net
    routes["pics.example/c.png"] = (200, {"content-type": "image/png"}, png(20, 20))
    client = TestClient(api_server.app)
    client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
    headers = {"x-csrf-token": "tok-1"}
    res = client.post("/api/web/paste-images", json={"srcs": ["http://pics.example/c.png", 7]}, headers=headers)
    assert res.status_code == 200, res.text
    images = res.json()["images"]
    assert len(images) == 1 and images[0]["dataUrl"].startswith("data:image/jpeg;base64,")
    too_many = ["http://pics.example/c.png"] * (server_web.MAX_PASTE_IMAGES + 1)
    assert client.post("/api/web/paste-images", json={"srcs": too_many}, headers=headers).status_code == 400
    assert client.post("/api/web/paste-images", json={"srcs": []}).status_code == 403  # no CSRF token


# ── round three: proxy-free connection details, fairness, decode cap ─────────

def test_addresses_are_tried_interleaving_the_families():
    assert server_web._interleave_families(["2606::1", "2606::2", "93.0.0.1", "93.0.0.2"]) == ["2606::1", "93.0.0.1", "2606::2", "93.0.0.2"]
    assert server_web._interleave_families(["93.0.0.1", "2606::1", "2606::2"]) == ["93.0.0.1", "2606::1", "2606::2"]


def test_a_dead_address_costs_only_the_connect_timeout(monkeypatch):
    monkeypatch.setattr(server_web, "_paste_transport", None)
    monkeypatch.setattr(server_web, "WEB_PROXY", None)
    clients = server_web._paste_clients(httpx, "ua")
    assert clients["direct"].timeout.connect == server_web.PASTE_CONNECT_TIMEOUT_S < server_web.PASTE_IMAGE_TIMEOUT_S
    asyncio.run(clients["direct"].aclose())


def test_the_tls_name_is_the_hosts_while_the_connection_goes_to_its_checked_ip(net):
    routes, seen, _ = net
    routes["pics.example/s.png"] = (200, {}, png(10, 10))
    out = asyncio.run(server_web.paste_images(["https://pics.example/s.png"]))
    assert "dataUrl" in out[0]
    assert seen == [(PUBLIC, "pics.example", "/s.png")] and SNIS == ["pics.example"]


def test_an_address_with_credentials_is_refused_unfetched(net):
    _, seen, _ = net
    out = asyncio.run(server_web.paste_images(["http://user:pw@pics.example/a.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR and seen == []


def test_a_redirect_chain_stops_after_six_requests(net):
    routes, seen, _ = net
    for i in range(7):
        routes[f"pics.example/r{i}"] = (302, {"location": f"/r{i + 1}"}, b"")
    routes["pics.example/r7"] = (200, {}, png(10, 10))
    out = asyncio.run(server_web.paste_images(["http://pics.example/r0"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR and len(seen) == 6


def test_no_cookie_is_carried_from_one_image_to_the_next(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    good = png(10, 10)
    cookies = []

    async def handler(request):
        cookies.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "session=abc; Path=/"}, content=streamed(good))

    use_handler(monkeypatch, handler)
    out = asyncio.run(server_web.paste_images(["http://pics.example/1.png", "http://pics.example/2.png"]))
    assert all("dataUrl" in o for o in out)
    assert cookies == [None, None]


def test_the_endpoint_needs_a_login_and_fetches_nothing_without_one(book, net):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server

    _, seen, _ = net
    client = TestClient(api_server.app)
    client.cookies.update({"csrf_token": "tok-1"})
    res = client.post("/api/web/paste-images", json={"srcs": ["http://pics.example/c.png"]}, headers={"x-csrf-token": "tok-1"})
    assert res.status_code == 401 and seen == []


def test_a_large_jpeg_is_scaled_while_it_decodes_and_turned_after_shrinking(monkeypatch):
    from PIL import Image, JpegImagePlugin
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6   # orientation: rotate 90° clockwise to display
    Image.new("RGB", (3000, 1000), (10, 120, 200)).save(buf, "JPEG", exif=exif)
    drafts = []
    real_draft = JpegImagePlugin.JpegImageFile.draft

    def spy(self, mode, size):
        out = real_draft(self, mode, size)
        drafts.append(self.size)
        return out

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy)
    from PIL import ImageOps
    turned = []
    real_turn = ImageOps.exif_transpose
    monkeypatch.setattr(ImageOps, "exif_transpose", lambda im, **kw: turned.append(im.size) or real_turn(im, **kw))
    small, mime = server_web.shrink_image(buf.getvalue(), "", 300)
    assert drafts and max(drafts[0]) < 3000            # decoded at a reduced scale
    assert turned and max(turned[0]) <= 300            # turned after shrinking, not at full size
    with Image.open(io.BytesIO(small)) as im:
        assert im.size == (100, 300)                    # turned upright, within the bound


# ── round four: waiting instead of refusing, fair shares, bounded memory ─────
# Timing-sensitive behaviour is driven by events; elapsed time only stands in
# for "a deadline passed", with wide margins.

def test_a_format_that_cannot_be_drafted_has_the_lower_pixel_cap(monkeypatch):
    monkeypatch.setattr(server_images, "MAX_UNDRAFTED_PIXELS", 100 * 100)
    with pytest.raises(server_web.WebError):
        server_web.shrink_image(png(200, 200), "")
    small, _ = server_web.shrink_image(image("JPEG", 200, 200), "")   # JPEG keeps MAX_IMAGE_PIXELS
    assert small


def test_an_image_over_the_pixel_budget_is_a_failure(net):
    routes, _, _ = net
    big = server_images.MAX_UNDRAFTED_PIXELS
    side = int(big ** 0.5) + 10
    from PIL import Image
    buf = io.BytesIO()
    Image.new("1", (side, side)).save(buf, "PNG")   # a tiny file declaring a canvas over the cap
    routes["pics.example/big.png"] = (200, {}, buf.getvalue())
    routes["pics.example/ok.png"] = (200, {}, png(50, 50))
    big_out, ok = asyncio.run(server_web.paste_images(["http://pics.example/big.png", "http://pics.example/ok.png"]))
    assert big_out["error"] == server_web.PASTE_IMAGE_ERROR and "dataUrl" in ok


def test_a_request_is_given_up_at_its_deadline_even_when_each_image_is_in_time(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_REQUEST_DEADLINE_S", 0.3)
    good = png(10, 10)

    async def handler(request):
        if request.url.path != "/0.png":
            await asyncio.sleep(2)   # each within its own 30 s deadline; the request's ends first
        return httpx.Response(200, content=streamed(good))

    use_handler(monkeypatch, handler)
    out = asyncio.run(server_web.paste_images([f"http://pics.example/{i}.png" for i in range(3)]))
    assert "dataUrl" in out[0]
    assert [o.get("error") for o in out[1:]] == [server_web.PASTE_IMAGE_ERROR] * 2


def test_a_users_third_request_waits_for_a_place_instead_of_being_refused(net, monkeypatch):
    good = png(10, 10)

    async def main():
        go = asyncio.Event()
        order = []

        async def handler(request):
            order.append(request.url.path)
            if request.url.path.startswith("/held"):
                await go.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        held = [asyncio.ensure_future(server_web.paste_images([f"http://pics.example/held-{i}.png"], "alice")) for i in range(2)]
        await until(lambda: len(order) == 2)                       # both places taken, both fetching
        third = asyncio.ensure_future(server_web.paste_images(["http://pics.example/third.png"], "alice"))
        await until(lambda: _place("alice")._waiters)              # the third waits for a place
        assert not third.done() and "/third.png" not in order   # waiting for a place, not refused
        go.set()
        results = await asyncio.gather(*held, third)
        assert all("dataUrl" in o for out in results for o in out)
        assert order.index("/third.png") == 2

    asyncio.run(main())


def test_a_request_that_waits_past_the_place_limit_is_busy(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_PLACE_WAIT_S", 0.1)
    good = png(10, 10)

    async def main():
        go = asyncio.Event()

        entered = []

        async def handler(request):
            entered.append(request.url.path)
            await go.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        held = [asyncio.ensure_future(server_web.paste_images([f"http://pics.example/h{i}.png"], "alice")) for i in range(2)]
        await until(lambda: len(entered) == 2)
        with pytest.raises(server_web.PasteBusy):
            await server_web.paste_images(["http://pics.example/late.png"], "alice")
        go.set()
        await asyncio.gather(*held)

    asyncio.run(main())


def _blocking_shrink(monkeypatch, state):
    """A shrink_image that blocks until `go` is set; state["started"](n) waits until n decodes began."""
    import threading
    go, cond = threading.Event(), threading.Condition()

    def started(n, timeout=5.0):
        with cond:
            return cond.wait_for(lambda: state["log"].count("decode") >= n, timeout)

    state["started"] = started
    lock = cond

    def shrink(data, ctype, *a):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["log"].append("decode")
            cond.notify_all()
        go.wait(5)
        with lock:
            state["now"] -= 1
        return b"x", "image/jpeg"

    monkeypatch.setattr(server_web, "shrink_image", shrink)
    return go


def test_a_fetched_body_holds_its_slot_until_it_is_decoded(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 2)
    monkeypatch.setattr(server_web, "_decode_pool", None)
    state = {"now": 0, "peak": 0, "log": []}
    go = _blocking_shrink(monkeypatch, state)
    good = png(10, 10)

    def handler(request):
        state["log"].append("fetch")
        return httpx.Response(200, content=streamed(good))

    use_handler(monkeypatch, handler)

    async def main():
        run = asyncio.ensure_future(server_web.paste_images([f"http://pics.example/{i}.png" for i in range(3)]))
        assert await asyncio.to_thread(state["started"], 2)   # both slots are decoding
        await asyncio.sleep(0.1)                               # a third fetch, were one allowed, would start now
        assert state["log"].count("fetch") == 2   # the third waits: two bodies are still being decoded
        go.set()
        return await run

    assert all("dataUrl" in o for o in asyncio.run(main()))
    server_web._decode_pool.shutdown(wait=True)


def test_decodes_stay_capped_when_a_request_gives_up_mid_decode(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 2)
    monkeypatch.setattr(server_web, "_decode_pool", None)
    monkeypatch.setattr(server_web, "PASTE_REQUEST_DEADLINE_S", 0.1)
    state = {"now": 0, "peak": 0, "log": []}
    go = _blocking_shrink(monkeypatch, state)
    good = png(10, 10)
    use_handler(monkeypatch, lambda request: httpx.Response(200, content=streamed(good)))

    async def main():
        await server_web.paste_images([f"http://pics.example/{i}.png" for i in range(4)], "alice")   # gives up at 0.1 s
        assert await asyncio.to_thread(state["started"], 2)
        later = asyncio.ensure_future(server_web.paste_images(["http://pics.example/n.png"], "bob"))
        await asyncio.sleep(0.1)                           # bob's decode, were a slot free, would start now
        assert state["now"] == 2 and state["peak"] == 2   # the abandoned decodes still hold both slots
        go.set()
        return await later

    assert "dataUrl" in asyncio.run(main())[0]
    server_web._decode_pool.shutdown(wait=True)
    assert state["peak"] == 2


def test_the_endpoint_answers_429_with_retry_after_when_busy(book, net, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server

    async def busy(srcs, username=""):
        raise server_web.PasteBusy()

    monkeypatch.setattr(server_web, "paste_images", busy)
    client = TestClient(api_server.app)
    client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
    res = client.post("/api/web/paste-images", json={"srcs": ["http://pics.example/c.png"]}, headers={"x-csrf-token": "tok-1"})
    assert res.status_code == 429 and res.headers["retry-after"] == "5"


def test_control_characters_never_reach_the_log(net, monkeypatch):
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    def resolve(host):
        raise OSError("lookup failed\x1b[2J\x07")

    monkeypatch.setattr(server_web, "_resolve", resolve)
    log = logging.getLogger("web_canvas.web")
    handler, level = Keep(), log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        out = asyncio.run(server_web.paste_images(["http://ok.example/a.png", "http://evil\x1bc.example/b.png"]))
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    assert [o["error"] for o in out] == [server_web.PASTE_IMAGE_ERROR] * 2
    joined = "\n".join(lines)
    assert "\x1b" not in joined and "\x07" not in joined
    assert "\\x1b[2J\\x07" in joined   # the resolver's text, escaped


def test_a_non_printable_host_is_refused_before_it_is_resolved(net):
    _, _, resolved = net
    with pytest.raises(server_web.PasteRefused):
        targets("evil\x1bc.example")
    assert resolved == []


def test_an_http_proxy_is_refused_for_public_images(net, monkeypatch):
    routes, seen, _ = net
    routes["lanpics.example:9100/a.png"] = (200, {}, png(10, 10))
    proxied = []

    async def via_proxy(request):   # a proxy that would answer, were it used
        proxied.append(request.url.path)
        return httpx.Response(200, content=streamed(png(10, 10)))

    monkeypatch.setattr(server_web, "WEB_PROXY", "http://proxy.example:3128")
    monkeypatch.setattr(server_web, "_paste_proxy_transport", httpx.MockTransport(via_proxy))
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("lanpics.example:9100"))
    public, lan = asyncio.run(server_web.paste_images(["https://pics.example/p.png", "http://lanpics.example:9100/a.png"]))
    assert public["error"] == server_web.PASTE_IMAGE_ERROR and "dataUrl" in lan
    assert proxied == []
    assert [name for _, name, _ in seen] == ["lanpics.example:9100"]


class _RecordingHttpx:
    """httpx with AsyncClient recorded (and, with `fail_proxy`, failing when given a proxy)."""

    def __init__(self, fail_proxy=False):
        self.calls, self.fail_proxy = [], fail_proxy
        self.Timeout, self.Limits = httpx.Timeout, httpx.Limits

    def AsyncClient(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_proxy and "proxy" in kwargs:
            raise ImportError("no socksio")
        return object()


def test_the_proxied_client_gets_the_configured_proxy(monkeypatch):
    monkeypatch.setattr(server_web, "WEB_PROXY", "socks5://proxy.example:9050")
    monkeypatch.setattr(server_web, "_paste_proxy_transport", None)
    fake = _RecordingHttpx()
    clients = server_web._paste_clients(fake, "ua")
    assert clients["public"] is not None
    assert [c.get("proxy") for c in fake.calls] == [None, "socks5://proxy.example:9050"]


def test_a_proxied_client_that_cannot_be_made_fails_closed(net, monkeypatch):
    monkeypatch.setattr(server_web, "WEB_PROXY", "socks5://proxy.example:9050")
    monkeypatch.setattr(server_web, "_paste_proxy_transport", None)
    assert server_web._paste_clients(_RecordingHttpx(fail_proxy=True), "ua")["public"] is None
    real = server_web._paste_clients
    monkeypatch.setattr(server_web, "_paste_clients", lambda h, ua: {**real(h, ua), "public": None})
    out = asyncio.run(server_web.paste_images(["http://pics.example/a.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR


def test_one_tls_context_serves_every_request(monkeypatch):
    monkeypatch.setattr(server_web, "_paste_transport", None)
    monkeypatch.setattr(server_web, "WEB_PROXY", None)
    a, b = server_web._paste_clients(httpx, "ua"), server_web._paste_clients(httpx, "ua")
    ctx = server_web._ssl_context()
    assert a["direct"]._transport._pool._ssl_context is ctx is b["direct"]._transport._pool._ssl_context
    asyncio.run(a["direct"].aclose())
    asyncio.run(b["direct"].aclose())


# ── round five: fair slots, early 429, bounded decodes, one proxy rule ──────

def test_a_single_user_may_use_every_free_slot(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 2)
    good = png(10, 10)

    async def main():
        go, both = asyncio.Event(), asyncio.Event()
        active = [0]

        async def handler(request):
            active[0] += 1
            if active[0] == 2:
                both.set()
            await go.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        run = asyncio.ensure_future(server_web.paste_images([f"http://pics.example/{i}.png" for i in range(2)], "alice"))
        await asyncio.wait_for(both.wait(), 2)   # uncontended: both slots, at once
        go.set()
        assert all("dataUrl" in o for o in await run)

    asyncio.run(main())


def test_freed_slots_go_round_robin_across_waiting_users(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    good = png(10, 10)

    async def main():
        gates, order = {}, []

        async def handler(request):
            order.append(request.url.path)
            gate = gates.setdefault(request.url.path, asyncio.Event())
            await gate.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        slots = server_web._paste_slot()
        alice = asyncio.ensure_future(server_web.paste_images([f"http://pics.example/a{i}.png" for i in range(3)], "alice"))
        await until(lambda: order == ["/a0.png"] and len(slots.waiting.get("alice", [])) == 2)
        bob = asyncio.ensure_future(server_web.paste_images(["http://pics.example/b0.png"], "bob"))
        await until(lambda: "bob" in slots.waiting)
        for step in range(4):
            await until(lambda: len(order) == step + 1)            # the next fetch has started ...
            gates[order[step]].set()                               # ... and is let through
        await asyncio.gather(alice, bob)
        assert order == ["/a0.png", "/b0.png", "/a1.png", "/a2.png"]   # bob ahead of alice's queued images

    asyncio.run(main())


def test_a_request_that_gets_no_slot_in_time_is_busy_not_failed(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    monkeypatch.setattr(server_web, "PASTE_QUEUE_WAIT_S", 0.1)
    good = png(10, 10)

    async def main():
        go = asyncio.Event()

        async def handler(request):
            await go.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        holder = asyncio.ensure_future(server_web.paste_images(["http://pics.example/held.png"], "alice"))
        await until(lambda: server_web._paste_slot().free == 0)
        with pytest.raises(server_web.PasteBusy):
            await server_web.paste_images(["http://pics.example/late.png"], "bob")
        assert server_web._paste_slot().waiting == {}   # its queued fetch left the queue
        go.set()
        assert "dataUrl" in (await holder)[0]

    asyncio.run(main())


def test_a_jpeg_with_too_many_scans_is_refused(monkeypatch):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (1, 2, 3)).save(buf, "JPEG", progressive=True)
    data = buf.getvalue()
    scans = data.count(b"\xff\xda")
    assert scans > 1
    monkeypatch.setattr(server_images, "MAX_JPEG_SCANS",scans - 1)
    with pytest.raises(server_web.WebError):
        server_web.shrink_image(data, "")
    monkeypatch.setattr(server_images, "MAX_JPEG_SCANS",scans)
    assert server_web.shrink_image(data, "")[0]


def test_a_decode_is_budgeted_by_its_bytes_alpha_counting_double(monkeypatch):
    from PIL import Image

    def encoded(mode):
        buf = io.BytesIO()
        Image.new(mode, (100, 100)).save(buf, "PNG")
        return buf.getvalue()

    monkeypatch.setattr(server_images, "MAX_DECODE_BYTES", 100 * 100 * 9)
    assert server_web.shrink_image(encoded("RGB"), "")[0]          # 7 bytes a pixel: within
    with pytest.raises(server_web.WebError):
        server_web.shrink_image(encoded("RGBA"), "")                # 11 bytes a pixel: over


@pytest.mark.parametrize("proxy", ["socks5://p.example:1080", "socks5h://p.example:1080", "socks4://p.example:1080",
                                   "socks4a://p.example:1080", "http://p.example:3128", "https://p.example:3128",
                                   "SOCKS5://p.example:1080"])
def test_the_startup_warning_and_the_refusal_follow_one_rule(proxy):
    refused = not server_web._proxy_carries_sni(proxy)
    says_refused = any("not a SOCKS proxy" in w for w in server_web.proxy_warnings(proxy))
    assert says_refused == refused
    if not refused:
        # An accepted scheme is one httpx can build a client for (given socksio): never "unknown scheme".
        try:
            asyncio.run(httpx.AsyncClient(proxy=proxy).aclose())
        except ImportError:
            pass   # socksio missing: proxy_warnings says so


# ── round six: measured decode budgets, real-target drafts, smooth palettes ──

_MEASURE = """
import io, sys
sys.path.insert(0, sys.argv[1])
import server_images
from PIL import Image
server_images.MAX_DECODE_BYTES = 10 ** 12
data = open(sys.argv[2], "rb").read()
Image.open(io.BytesIO(data)).size

def status(key):
    for line in open("/proc/self/status"):
        if line.startswith(key):
            return int(line.split()[1]) * 1024

open("/proc/self/clear_refs", "w").write("5")   # reset the peak (VmHWM) to the current RSS
base = status("VmRSS:")
server_images.shrink_image(data, "")
print(status("VmHWM:") - base)
"""


@pytest.mark.parametrize("fmt,mode,save", [
    ("WEBP", "RGB", {}), ("PNG", "RGBA", {}), ("JPEG", "RGB", {"progressive": True}),
    ("JPEG", "RGB", {"progressive": True, "subsampling": 0}), ("JPEG", "CMYK", {"progressive": True, "subsampling": 0}),
])
def test_the_decode_budget_covers_what_a_decode_really_takes(tmp_path, fmt, mode, save):
    """Measures shrink_image's peak memory in a fresh process and checks image_decode_cost does not
    underestimate it — nor overestimate it more than 2.5 times (a table that drifted far is wrong too)."""
    if not os.path.exists("/proc/self/clear_refs"):
        pytest.skip("peak-memory reset is Linux-only")
    import subprocess
    import sys
    from PIL import Image
    side = 2500
    im = Image.effect_noise((side, side), 64).convert("RGB")
    if mode == "RGBA":
        im = im.convert("RGBA")
        im.putalpha(Image.effect_noise((side, side), 64))
    if mode == "CMYK":
        im = im.convert("CMYK")
    path = tmp_path / f"probe.{fmt.lower()}"
    im.save(path, fmt, **save)
    out = subprocess.run([sys.executable, "-c", _MEASURE, os.path.dirname(server_images.__file__), str(path)],
                         capture_output=True, text=True, check=True)
    measured = int(out.stdout.strip().splitlines()[-1])
    estimate = server_web.image_decode_cost(path.read_bytes())
    assert estimate / 2.5 < measured <= estimate, (fmt, mode, save, measured, estimate)


def test_jpeg_frames_report_their_sampling():
    from PIL import Image

    def frame(mode, **save):
        buf = io.BytesIO()
        Image.new(mode, (64, 64)).save(buf, "JPEG", **save)
        return server_images.jpeg_frame(buf.getvalue())

    assert frame("RGB") == (0xC0, ((2, 2), (1, 1), (1, 1)))
    assert frame("RGB", progressive=True)[0] == 0xC2
    assert server_images.samples_per_pixel(frame("RGB")[1]) == 1.5
    assert server_images.samples_per_pixel(frame("RGB", subsampling=0)[1]) == 3
    assert server_images.samples_per_pixel(frame("CMYK")[1]) == 4


def test_a_wide_jpeg_drafts_to_the_thumbnails_real_target(monkeypatch):
    from PIL import Image, JpegImagePlugin
    buf = io.BytesIO()
    Image.new("RGB", (8000, 800), (10, 120, 200)).save(buf, "JPEG")
    sizes = []
    real_draft = JpegImagePlugin.JpegImageFile.draft

    def spy(self, mode, size):
        out = real_draft(self, mode, size)
        sizes.append(self.size)
        return out

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy)
    small, _ = server_web.shrink_image(buf.getvalue(), "", 400)
    assert sizes and sizes[0][0] <= 1000          # scaled 1/8, not left near full width by a square target
    with Image.open(io.BytesIO(small)) as im:
        assert im.size == (400, 40)


def test_a_progressive_jpeg_is_budgeted_for_its_full_size_coefficients_by_its_sampling():
    from PIL import Image

    def cost(**save):
        buf = io.BytesIO()
        Image.new("RGB", (1000, 1000)).save(buf, "JPEG", **save)
        return server_web.image_decode_cost(buf.getvalue(), 1000)

    drafted = server_images.DECODE_BYTES_PER_PIXEL[("JPEG", False)] * 1000 * 1000
    per_sample = server_images.DECODE_BYTES_PER_COEFFICIENT_SAMPLE * 1000 * 1000
    assert cost() == int(drafted)
    assert cost(progressive=True) == int(drafted + 1.5 * per_sample)            # 4:2:0
    assert cost(progressive=True, subsampling=0) == int(drafted + 3 * per_sample)   # 4:4:4


def test_one_large_decode_may_run_alone(monkeypatch):
    from PIL import Image
    buf = io.BytesIO()
    Image.effect_noise((3000, 2000), 64).convert("RGB").save(buf, "WEBP")   # an ordinary photo-sized WebP
    data = buf.getvalue()
    assert 96 * 1024 * 1024 < server_web.image_decode_cost(data) <= server_images.MAX_DECODE_BYTES
    assert server_web.shrink_image(data, "")[0]


def test_the_decode_memory_is_shared_first_come_first_served():
    async def main():
        budget = server_web.ByteBudget(100)
        assert await budget.acquire(70) == 70
        order = []

        async def take(name, amount):
            got = await budget.acquire(amount)
            order.append(name)
            return got

        big = asyncio.ensure_future(take("big", 60))
        small = asyncio.ensure_future(take("small", 10))
        await until(lambda: len(budget.waiting) == 2)
        assert order == []                     # the small one waits behind the big one: no starvation
        budget.release(70)
        await asyncio.gather(big, small)
        assert order == ["big", "small"] and budget.used == 70
        budget.release(60)
        budget.release(10)
        assert await budget.acquire(500) == 100   # larger than the whole: waits for all of it, takes all

    asyncio.run(main())


def test_pasted_images_wait_for_decode_memory(net, monkeypatch):
    import threading
    monkeypatch.setattr(server_web, "PASTE_DECODE_MEMORY", 100)
    monkeypatch.setattr(server_web, "_decode_pool", None)
    monkeypatch.setattr(server_web, "image_decode_cost", lambda data, *a: 80)
    state = {"now": 0, "peak": 0}
    lock, go = threading.Lock(), threading.Event()

    first = threading.Event()

    def shrink(data, ctype, *a):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        first.set()
        go.wait(5)
        with lock:
            state["now"] -= 1
        return b"x", "image/jpeg"

    monkeypatch.setattr(server_web, "shrink_image", shrink)
    good = png(10, 10)
    use_handler(monkeypatch, lambda request: httpx.Response(200, content=streamed(good)))

    async def main():
        run = asyncio.ensure_future(server_web.paste_images([f"http://pics.example/{i}.png" for i in range(3)]))
        assert await asyncio.to_thread(first.wait, 5)
        await asyncio.sleep(0.1)     # a second decode, were memory free, would start now
        assert state["now"] == 1     # 80 of 100: the next decode waits for memory, not for a slot
        go.set()
        return await run

    assert all("dataUrl" in o for o in asyncio.run(main()))
    assert state["peak"] == 1
    server_web._decode_pool.shutdown(wait=True)


def test_the_hosts_own_networks_are_refused_unless_named(net, monkeypatch):
    import ipaddress
    monkeypatch.setattr(server_web, "local_networks", lambda: [ipaddress.ip_network("2606:2800:220:1::/64"),
                                                               ipaddress.ip_network("93.184.216.34/32")])
    with pytest.raises(server_web.PasteRefused):
        targets("pics.example")          # the server's own public address
    with pytest.raises(server_web.PasteRefused):
        targets("dual.example")          # a device on the server's own /64
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("pics.example"))
    assert targets("pics.example") == ([PUBLIC], True)


def test_the_hosts_networks_are_read_from_proc():
    route = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
             "eth0\t00000000\t0102000A\t0003\t0\t0\t100\t00000000\n"     # default route: skipped
             "eth0\t0002000A\t00000000\t0001\t0\t0\t100\t00FFFFFF\n"     # 10.0.2.0/24 on-link
             "eth0\t0000080A\t0102000A\t0003\t0\t0\t100\t0000FFFF\n")    # 10.8.0.0/16 via a gateway: not on-link
    fib = "Main:\n  +-- 10.0.2.0/24 2 0 2\n     |-- 10.0.2.15\n        /32 host LOCAL\n"
    inet6 = "20010db8000000000000000000000015 02 40 00 00   eth0\n"
    onlink, gateways = server_web.parse_proc_route(route, point_to_point=lambda iface: False)
    assert [str(n) for n in onlink] == ["10.0.2.0/24"]
    assert [str(n) for n in gateways] == ["10.0.2.1/32"]
    assert [str(n) for n in server_web.parse_proc_fib_trie(fib)] == ["10.0.2.15/32"]
    assert [str(n) for n in server_web.parse_proc_if_inet6(inet6, point_to_point=lambda iface: False)] == ["2001:db8::/64"]


def test_the_hosts_networks_are_read_again_after_a_while(monkeypatch):
    import ipaddress
    monkeypatch.undo()   # the real local_networks, not the autouse stub
    reads = []
    monkeypatch.setattr(server_web, "_proc_local_networks", lambda: reads.append(1) or [ipaddress.ip_network("10.9.9.0/24")])
    monkeypatch.setattr(server_web, "_local_nets_at", -1e9)
    clock = [1000.0]
    monkeypatch.setattr(server_web.time, "monotonic", lambda: clock[0])
    assert [str(n) for n in server_web.local_networks()] == ["10.9.9.0/24"]
    server_web.local_networks()
    clock[0] += server_web.LOCAL_NETWORKS_REFRESH_S
    server_web.local_networks()
    assert len(reads) == 2


def test_a_palette_image_shrinks_smoothly_not_by_nearest_neighbour():
    from PIL import Image
    stripes = Image.new("P", (400, 400))
    stripes.putpalette([0, 0, 0, 255, 255, 255] + [0] * 762)
    stripes.putdata([(x // 1) % 2 for y in range(400) for x in range(400)])   # one-pixel black/white columns
    buf = io.BytesIO()
    stripes.save(buf, "PNG")
    small, _ = server_web.shrink_image(buf.getvalue(), "", 100)
    with Image.open(io.BytesIO(small)) as im:
        values = list(im.convert("L").tobytes())
    assert all(60 < v < 200 for v in values)   # averaged to grey; nearest-neighbour keeps pure black or white


def test_a_request_whose_client_went_away_is_cancelled_and_frees_its_slots(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)

    async def main():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def handler(request):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return httpx.Response(200)

        use_handler(monkeypatch, handler)
        gone = {"now": False}

        async def is_disconnected():
            return gone["now"]

        run = asyncio.ensure_future(server_web.run_until_disconnected(
            server_web.paste_images(["http://pics.example/a.png", "http://pics.example/b.png"], "alice"), is_disconnected, 0.02))
        await started.wait()
        gone["now"] = True
        with pytest.raises(server_web.HTTPException) as err:
            await run
        assert err.value.status_code == 499 and cancelled.is_set()
        assert server_web._paste_slot().free == 1 and server_web._paste_slot().waiting == {}

    asyncio.run(main())


def test_a_request_fits_under_a_reverse_proxys_sixty_seconds():
    total = server_web.PASTE_PLACE_WAIT_S + server_web.PASTE_QUEUE_WAIT_S + server_web.PASTE_REQUEST_DEADLINE_S
    assert total < 60 and server_web.PASTE_IMAGE_DEADLINE_S <= server_web.PASTE_REQUEST_DEADLINE_S


def test_a_request_cancelled_while_queued_leaves_the_queue_and_fetches_nothing(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    good = png(10, 10)

    async def main():
        go = asyncio.Event()
        fetched = []

        async def handler(request):
            fetched.append(request.url.path)
            await go.wait()
            return httpx.Response(200, content=streamed(good))

        use_handler(monkeypatch, handler)
        holder = asyncio.ensure_future(server_web.paste_images(["http://pics.example/held.png"], "alice"))
        await until(lambda: fetched == ["/held.png"])
        queued = asyncio.ensure_future(server_web.paste_images([f"http://pics.example/q{i}.png" for i in range(3)], "bob"))
        await until(lambda: len(server_web._paste_slot().waiting.get("bob", [])) == 3)   # bob's images are queued
        queued.cancel()                            # bob's client went away
        await asyncio.gather(queued, return_exceptions=True)
        assert server_web._paste_slot().waiting == {}
        go.set()
        await holder
        assert fetched == ["/held.png"]            # none of bob's images was fetched

    asyncio.run(main())


def test_the_request_deadline_runs_from_its_first_slot_not_its_wait_in_the_queue(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    monkeypatch.setattr(server_web, "PASTE_REQUEST_DEADLINE_S", 0.3)
    good = png(10, 10)
    use_handler(monkeypatch, lambda request: httpx.Response(200, content=streamed(good)))

    async def main():
        slots = server_web._paste_slot()
        await slots.acquire("someone")              # the only slot, held by the test itself
        run = asyncio.ensure_future(server_web.paste_images(["http://pics.example/second.png"], "bob"))
        while not slots.waiting:                     # bob's image is queued
            await asyncio.sleep(0.005)
        await asyncio.sleep(1.0)                     # over three times bob's deadline, all of it in the queue
        slots.release()
        return await run

    assert "dataUrl" in asyncio.run(main())[0]


def test_a_tab_from_before_the_batch_change_may_still_send_twelve(book, net):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server

    routes, _, _ = net
    for i in range(12):
        routes[f"pics.example/{i}.png"] = (200, {}, png(10, 10))
    client = TestClient(api_server.app)
    client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
    res = client.post("/api/web/paste-images", json={"srcs": [f"http://pics.example/{i}.png" for i in range(12)]},
                      headers={"x-csrf-token": "tok-1"})
    assert res.status_code == 200 and len(res.json()["images"]) == 12


def test_a_new_event_loop_starts_with_fresh_tables(net):
    async def touch():
        server_web._paste_slot().free -= 1   # leave a slot taken
        return server_web._paste_slot()

    first = asyncio.run(touch())
    second = asyncio.run(touch())
    assert first is not second and second.free == server_web.PASTE_IMAGE_CONCURRENCY - 1


def test_a_chapters_revision_can_be_read_without_its_content(book):  # noqa: F811
    from fastapi.testclient import TestClient
    import api_server
    import server_documents

    created = server_documents.create_document("alice", "book-1", "第一章", "<p>很长的正文</p>")
    server_documents.write_document("alice", "book-1", created["id"], content="<p>改过的正文</p>")
    client = TestClient(api_server.app)
    client.cookies.update({"web_canvas_session": "sess-1", "csrf_token": "tok-1"})
    res = client.get(f"/api/books/book-1/documents/{created['id']}/revision")
    assert res.status_code == 200 and res.json() == {"revision": 2}
    assert client.get("/api/books/book-1/documents/nope/revision").status_code == 404
    anonymous = TestClient(api_server.app)
    assert anonymous.get(f"/api/books/book-1/documents/{created['id']}/revision").status_code == 401


# ── round eight: which networks are the host's, retryable images ─────────────

def test_a_tunnels_routes_are_not_a_lan():
    import ipaddress
    route = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
             "wg0\t00000000\t00000000\t0001\t0\t0\t0\t00000080\n"       # 0.0.0.0/1 on a tunnel
             "wg0\t00000080\t00000000\t0001\t0\t0\t0\t00000080\n"       # 128.0.0.0/1 on a tunnel
             "eth0\t0002000A\t00000000\t0001\t0\t0\t100\t00FFFFFF\n")
    onlink, _ = server_web.parse_proc_route(route, point_to_point=lambda iface: iface == "wg0")
    assert [str(n) for n in onlink] == ["10.0.2.0/24"]
    inet6 = "20010db8000000000000000000000015 05 40 00 80   wg0\n"
    # The tunnel's own address is still the host's (refused), as itself alone: its /64 is not a LAN.
    assert [str(n) for n in server_web.parse_proc_if_inet6(inet6, point_to_point=lambda iface: iface == "wg0")] == ["2001:db8::15/128"]
    # A gateway-less route that holds none of the host's own addresses is not its LAN either.
    own = [ipaddress.ip_network("10.0.2.15/32")]
    kept = server_web.combine_ipv4_networks([ipaddress.ip_network("10.0.2.0/24"), ipaddress.ip_network("203.0.113.0/24")], [], own)
    assert [str(n) for n in kept] == ["10.0.2.15/32", "10.0.2.0/24"]


def test_a_global_ipv6_network_is_widened_only_as_far_as_configured(monkeypatch):
    import ipaddress
    monkeypatch.undo()
    monkeypatch.setattr(server_web, "_proc_local_networks", lambda: [ipaddress.ip_network("2001:db8:0:5::15/128"),
                                                                     server_web.ExactAddress("2001:db8:0:7::15/128"),
                                                                     ipaddress.ip_network("192.0.2.0/24")])
    monkeypatch.setattr(server_web, "_local_nets_at", -1e9)
    assert server_web.LOCAL_IPV6_PREFIX == 64        # a hosting provider's neighbours stay reachable
    assert [str(n) for n in server_web.local_networks()] == ["2001:db8:0:5::/64", "2001:db8:0:7::15/128", "192.0.2.0/24"]
    monkeypatch.setattr(server_web, "LOCAL_IPV6_PREFIX", 56)   # a home LAN with a delegated /56
    monkeypatch.setattr(server_web, "_local_nets_at", -1e9)
    nets = [str(n) for n in server_web.local_networks()]
    assert nets == ["2001:db8::/56", "2001:db8:0:7::15/128", "192.0.2.0/24"]   # a tunnel address is never widened
    assert server_web.in_local_networks(ipaddress.ip_address("2001:db8:0:9::1"))   # a sibling /64


def test_psutils_ipv6_netmasks_keep_their_prefix(monkeypatch):
    import socket
    import sys
    import types
    fake = types.SimpleNamespace(net_if_addrs=lambda: {"eth0": [
        types.SimpleNamespace(family=socket.AF_INET6, address="2001:db8::15%eth0", netmask="ffff:ffff:ffff:ffff::"),
        types.SimpleNamespace(family=socket.AF_INET, address="192.0.2.15", netmask="255.255.255.0"),
    ]})
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert [str(n) for n in server_web._probe_local_networks()] == ["2001:db8::/64", "192.0.2.0/24"]


def test_the_last_resort_probe_keeps_an_ipv6_address_as_its_64_and_warns(monkeypatch):
    import builtins
    import socket
    real_import = builtins.__import__

    def no_psutil(name, *a, **kw):
        if name == "psutil":
            raise ImportError(name)
        return real_import(name, *a, **kw)

    class Probe:
        def __init__(self, family, kind):
            self.family = family

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def connect(self, addr):
            if self.family == socket.AF_INET:
                raise OSError("no IPv4 route")

        def getsockname(self):
            return ("2001:db8:0:7::15", 0, 0, 0)

    warnings = []
    monkeypatch.setattr(builtins, "__import__", no_psutil)
    monkeypatch.setattr(server_web.socket, "socket", Probe)
    monkeypatch.setattr(server_web, "_warned", set())
    monkeypatch.setattr(server_web.logger, "warning", lambda msg, *a: warnings.append(msg))
    assert [str(n) for n in server_web._probe_local_networks()] == ["2001:db8:0:7::/64"]
    server_web._probe_local_networks()
    assert len(warnings) == 1   # once


def test_the_agents_browser_refuses_the_hosts_own_networks_too(monkeypatch):
    import ipaddress
    monkeypatch.setattr(server_web, "local_networks", lambda: [ipaddress.ip_network("2001:db8::/56"),
                                                               ipaddress.ip_network("93.184.216.34/32")])
    assert server_web.is_blocked_address("93.184.216.34")
    assert server_web.is_blocked_address("2001:db8:0:9::1")
    assert not server_web.is_blocked_address("93.184.216.35")
    browser = server_web._Browser()
    monkeypatch.setattr(server_web.socket, "getaddrinfo", lambda host, port: [(0, 0, 0, "", ("93.184.216.34", 0))])
    assert asyncio.run(browser.host_blocked("own.example")) is True


def test_a_lan_host_entry_may_be_limited_to_a_path(net, monkeypatch):
    routes, seen, _ = net
    routes["lanpics.example:9100/pics/a.png"] = (200, {}, png(10, 10))
    routes["lanpics.example:9100/admin/b.png"] = (200, {}, png(10, 10))
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("lanpics.example:9100/pics/"))
    ok, other = asyncio.run(server_web.paste_images(["http://lanpics.example:9100/pics/a.png",
                                                     "http://lanpics.example:9100/admin/b.png"]))
    assert "dataUrl" in ok and other["error"] == server_web.PASTE_IMAGE_ERROR
    assert [path for _, _, path in seen] == ["/pics/a.png"]


def test_an_image_the_decoder_would_refuse_never_waits_for_decode_memory(net, monkeypatch):
    routes, _, _ = net
    monkeypatch.setattr(server_images, "MAX_UNDRAFTED_PIXELS", 100 * 100)
    routes["pics.example/big.png"] = (200, {}, png(200, 200))
    budgets = []
    real = server_web._decode_budget
    monkeypatch.setattr(server_web, "_decode_budget", lambda: budgets.append(1) or real())
    with pytest.raises(server_web.WebError):
        server_web.image_decode_cost(png(200, 200))
    out = asyncio.run(server_web.paste_images(["http://pics.example/big.png"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR and budgets == []


def test_images_still_queued_at_the_deadline_are_marked_retryable(net, monkeypatch):
    monkeypatch.setattr(server_web, "PASTE_IMAGE_CONCURRENCY", 1)
    monkeypatch.setattr(server_web, "PASTE_REQUEST_DEADLINE_S", 0.3)

    async def handler(request):
        await asyncio.sleep(5)   # the first image holds the only slot past the deadline
        return httpx.Response(200)

    use_handler(monkeypatch, handler)
    out = asyncio.run(server_web.paste_images(["http://pics.example/a.png", "http://pics.example/b.png"]))
    assert out[0] == {"src": "http://pics.example/a.png", "error": server_web.PASTE_IMAGE_ERROR}   # tried: final
    assert out[1].get("retry") is True                                                              # never tried


# ── round nine: a LAN entry's path prefix holds on the wire ──────────────────

@pytest.mark.parametrize("path", ["/pics/../admin/x.png", "/pics/%2e%2e/admin/x.png", "/pics/%2E%2e/x.png",
                                  "/pics/a%2fb.png", "/pics/a%5Cb.png", "/pics-private/x.png",
                                  "/pics/x\\..\\..\\admin/y.png", "/pics/..\\admin/x.png"])
def test_a_path_prefix_cannot_be_escaped(net, monkeypatch, path):
    _, seen, _ = net
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("lanpics.example:9100/pics"))
    out = asyncio.run(server_web.paste_images([f"http://lanpics.example:9100{path}"]))
    assert out[0]["error"] == server_web.PASTE_IMAGE_ERROR and seen == []


def test_a_path_prefix_lets_its_own_paths_through(net, monkeypatch):
    routes, seen, _ = net
    routes["lanpics.example:9100/pics/sub/a.png"] = (200, {}, png(10, 10))
    monkeypatch.setattr(server_web, "PASTE_IMAGE_LAN_HOSTS", server_web._parse_lan_hosts("lanpics.example:9100/pics"))
    assert server_web.PASTE_IMAGE_LAN_HOSTS == {("lanpics.example", 9100, "/pics/")}
    out = asyncio.run(server_web.paste_images(["http://lanpics.example:9100/pics/sub/a.png?size=large"]))
    assert "dataUrl" in out[0]
