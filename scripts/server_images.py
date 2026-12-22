"""Images as a chapter keeps them (docs/features/attachments_and_web.md): the caps a decode is held
to, a decode's cost read from the header alone (image_decode_cost), and shrink_image.

Pure: bytes in, bytes or a WebError out. No network and no module state; server_web fetches the
bytes (web_images, view_images, a pasted image) and calls these. WebError, which every web
function raises with a reason worded for the model, is defined here: this is the lowest module
that raises it.
"""
import io
import math
from typing import List, Optional, Tuple


class WebError(Exception):
    """A visit or a search that failed, worded for the model."""


#: The longest side an image keeps (the editor shows ~800 px).
IMAGE_MAX_SIDE = 1200
#: Pixels an image may have before it is decoded (a small file can declare a huge canvas).
MAX_IMAGE_PIXELS = 40_000_000
#: The pixel cap for formats the decoder cannot scale down while decoding (PNG, GIF, WebP): they are
#: decoded at full size, ~4 bytes a pixel, so a tiny solid-colour file can declare a huge canvas.
MAX_UNDRAFTED_PIXELS = 16_000_000
#: Bytes ONE decode may take (decode_cost, from the header): a large photo may decode alone. Pasted
#: images also share PASTE_DECODE_MEMORY across their concurrent decodes.
MAX_DECODE_BYTES = 320 * 1024 * 1024
#: Peak bytes per pixel of shrink_image by format and alpha, MEASURED with Pillow 12.2 (peak RSS of a
#: fresh process decoding noise images): PNG RGB 5.6, RGBA 9.6, palette 6.6 (converted to RGB first);
#: WebP 16.1–16.8 / 17.7; JPEG ~7.8 per DRAFTED pixel. Each is rounded up by ~20–30% so another
#: Pillow version or allocator still fits (the backend tests re-measure and hold the table to it).
DECODE_BYTES_PER_PIXEL = {
    ("PNG", False): 8.5, ("PNG", True): 13.0,
    ("GIF", False): 8.5, ("GIF", True): 13.0,
    ("WEBP", False): 21.5, ("WEBP", True): 23.0,
    ("JPEG", False): 9.5,
}
#: A progressive JPEG also holds its coefficients at full size: 2 bytes per sample, and the samples
#: per pixel follow the chroma subsampling (4:2:0 → 1.5, 4:4:4 → 3, CMYK 4:4:4:4 → 4). Measured
#: ~2.8–3.0 bytes per pixel for 4:2:0; this is that rate plus ~20%.
DECODE_BYTES_PER_COEFFICIENT_SAMPLE = 2.4
#: Scans a JPEG may have: each scan of a progressive JPEG is a decode pass, so a crafted file with
#: thousands of tiny scans pins a decode thread for minutes (a normal progressive JPEG has ~10).
MAX_JPEG_SCANS = 100
#: Animated GIFs and WebPs imported into a chapter (web_images, web_save, a pasted page) stay animated
#: (shrink_image with animate=True, ANIMATED_FORMATS); every import used to keep only the first
#: frame as a JPEG. The bounds below are what one animation may
#: cost; past any of them it is kept as that still JPEG, as before, never refused.
#: Frames read: each one is decoded at full size, one at a time.
MAX_ANIMATION_FRAMES = 400
#: Full-size pixels decoded across every frame (the CPU time: ~0.1 s per 10 Mpx, twice when resized).
MAX_ANIMATION_DECODED_PIXELS = 200_000_000
#: Pixels of the resized frames held at once while a too-large animation is re-encoded (RGBA).
MAX_ANIMATION_KEPT_PIXELS = 12_000_000
#: The largest animation kept inline in a chapter, as stored.
MAX_ANIMATION_BYTES = 4 * 1024 * 1024
#: A resized animation smaller than this on its longest side is not worth keeping moving.
MIN_ANIMATION_SIDE = 160
#: Peak bytes an animation's frames add to its first frame's decode_cost, MEASURED on Pillow 12.2
#: at MAX_ANIMATION_KEPT_PIXELS and rounded up (image_decode_cost adds it for any animation).
ANIMATION_EXTRA_BYTES = 160 * 1024 * 1024
#: The formats an import keeps moving, and the type each is stored as.
#: Problem: a GIF pasted from a web page still came in as a JPEG still. Root cause: the fetch asks for
#: image/webp (Accept), and image CDNs answer a .gif address with an animated WebP, which only GIF was
#: kept moving for. Fix: an animated WebP is kept moving too, as WebP (every browser shows it in <img>).
ANIMATED_FORMATS = {"GIF": "image/gif", "WEBP": "image/webp"}


def image_format(data: bytes) -> Optional[str]:
    """The image format the bytes' own header names: JPEG, PNG, GIF or WEBP; None for anything else."""
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return None


#: What jpeg_frame answers when it finds no frame header: three components, 4:2:0.
_DEFAULT_SAMPLING = ((2, 2), (1, 1), (1, 1))


def jpeg_frame(data: bytes) -> Tuple[Optional[int], Tuple[Tuple[int, int], ...]]:
    """A JPEG's first SOF marker (0xC0 baseline, 0xC2 progressive…) and each component's (H, V)
    sampling factors, from the markers before the first scan; (None, 4:2:0) when none is found."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None, _DEFAULT_SAMPLING
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            count = data[i + 9]
            factors = tuple((data[i + 11 + 3 * c] >> 4, data[i + 11 + 3 * c] & 0x0F) for c in range(count)
                            if i + 11 + 3 * c < len(data))
            return marker, (factors if len(factors) == count and all(h and v for h, v in factors) else _DEFAULT_SAMPLING)
        if marker == 0xDA:
            return None, _DEFAULT_SAMPLING
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None, _DEFAULT_SAMPLING


def samples_per_pixel(sampling: Tuple[Tuple[int, int], ...]) -> float:
    """Coefficient samples per full-size pixel: Σ(Hi·Vi) / (Hmax·Vmax)."""
    hmax, vmax = max(h for h, _ in sampling), max(v for _, v in sampling)
    return sum(h * v for h, v in sampling) / (hmax * vmax)


def decode_cost(fmt: str, has_alpha: bool, full: Tuple[int, int], decoded: Tuple[int, int],
                progressive: bool = False, sampling: Tuple[Tuple[int, int], ...] = _DEFAULT_SAMPLING) -> int:
    """Estimated peak bytes shrink_image takes for an image: DECODE_BYTES_PER_PIXEL at the size it
    decodes to (a JPEG's drafted size), plus a progressive JPEG's full-size coefficients."""
    per_pixel = DECODE_BYTES_PER_PIXEL[(fmt, has_alpha and fmt != "JPEG")]
    cost = per_pixel * decoded[0] * decoded[1]
    if fmt == "JPEG" and progressive:
        cost += DECODE_BYTES_PER_COEFFICIENT_SAMPLE * samples_per_pixel(sampling) * full[0] * full[1]
    return int(cost)


def jpeg_draft_target(full: Tuple[int, int], max_side: int) -> Tuple[int, int]:
    """The size shrink_image drafts a JPEG to: the thumbnail's real target, each side scaled alike."""
    k = min(1.0, max_side / max(full))
    return max(1, math.ceil(full[0] * k)), max(1, math.ceil(full[1] * k))


def _has_second_frame(im) -> bool:
    """Whether an open GIF or WebP has a second frame. `is_animated`, not seek(1): seeking decodes frame 0
    and grows the canvas to a frame past the screen (Pillow then refuses it as a bomb), so a GIF
    shrink_image imports as a still was refused here (review of PR 178)."""
    return bool(getattr(im, "is_animated", False))


def _decode_plan(im, data: bytes, fmt: str, max_side: int) -> Tuple[bool, int]:
    """What decoding the open image `im` (of `data`, format `fmt`) will take, from its header alone:
    (has_alpha, decode_cost). A JPEG is drafted to the size shrink_image decodes it at. Raises WebError
    past the pixel cap, the scan cap or MAX_DECODE_BYTES — the one set of refusals image_decode_cost
    and shrink_image share."""
    # Problem: a ~150 KB solid-colour 6300x6300 PNG decoded to ~160 MB,
    #   four at once, under the 40-megapixel cap.
    # Root Cause: only JPEG can be scaled down while it decodes
    #   (draft); PNG, GIF and WebP always decode at full size.
    # Fix: those formats get the lower MAX_UNDRAFTED_PIXELS cap.
    limit = MAX_IMAGE_PIXELS if fmt == "JPEG" else MAX_UNDRAFTED_PIXELS
    if im.size[0] * im.size[1] > limit:
        raise WebError(f"the image is {im.size[0]}×{im.size[1]} pixels, over the {limit:,} limit for {fmt}")
    # Problem: under that cap, decodes still took far more than a
    #   pixel count suggests — measured, WebP ~16 bytes a pixel, PNG ~6
    #   (~10 with alpha), a progressive JPEG its full-size coefficients
    #   — and a JPEG with thousands of scans held a thread for minutes.
    # Root Cause: the cost depends on the format, alpha, the size the
    #   image decodes to and, for JPEG, how it was encoded.
    # Fix: estimate the peak from the header with the measured table
    #   (decode_cost) against MAX_DECODE_BYTES, and count a JPEG's
    #   scans (SOS markers; 0xFF in entropy-coded data is always
    #   stuffed, so 0xFFDA is a marker).
    full = im.size
    has_alpha = im.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in im.info
    progressive, sampling = False, _DEFAULT_SAMPLING
    if fmt == "JPEG":
        scans = data.count(b"\xff\xda")
        if scans > MAX_JPEG_SCANS:
            raise WebError(f"the JPEG has more than {MAX_JPEG_SCANS} scans")
        sof, sampling = jpeg_frame(data)
        progressive = sof in (0xC2, 0xC6, 0xCA) or scans > 1
        # Problem: a large JPEG was decoded and copied at full size, and a
        #   wide one (20000x2000) drafted barely at all.
        # Root Cause: exif_transpose ran before thumbnail; and draft was
        #   given a square target, which a wide image already "fits" at
        #   almost full scale.
        # Fix: draft to the thumbnail's real target (each side scaled by
        #   max_side / the longest side), thumbnail, THEN transpose the
        #   small result — the bound is square, so a quarter turn cannot
        #   push it past max_side.
        im.draft("RGB", jpeg_draft_target(full, max_side))
    need = decode_cost(fmt, has_alpha, full, im.size, progressive, sampling)
    if need > MAX_DECODE_BYTES:
        raise WebError(f"decoding the {fmt} image would take ~{need // (1024 * 1024)} MB")
    return has_alpha, need


def image_decode_cost(data: bytes, max_side: int = IMAGE_MAX_SIDE, animate: bool = False) -> int:
    """decode_cost of `data` as shrink_image will decode it, read from its header alone (nothing is
    decoded). Raises WebError for what shrink_image would refuse anyway — not a header-named format,
    unreadable, over its pixel or scan cap, or over MAX_DECODE_BYTES (_decode_plan, which both
    run) — so a doomed image never waits in the decode queue."""
    fmt = image_format(data)
    if fmt is None:
        raise WebError("not a JPEG, PNG, GIF or WebP image")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data), formats=[fmt]) as im:
            _, cost = _decode_plan(im, data, fmt, max_side)
            # Only where shrink_image will animate it: past the cap it is the still, as before.
            if fmt in ANIMATED_FORMATS and animate and cost + ANIMATION_EXTRA_BYTES <= MAX_DECODE_BYTES and _has_second_frame(im):
                cost += ANIMATION_EXTRA_BYTES
    except WebError:
        raise
    except Exception as exc:  # noqa: BLE001 — unreadable: refused, as shrink_image would
        raise WebError(f"the {fmt} image could not be read") from exc
    return cost


def _animated(im, data: bytes, max_side: int, fmt: str = "GIF") -> Optional[bytes]:
    """An animated GIF or WebP as a chapter keeps it (in its own format), or None to keep its first frame as a still instead
    (a later frame that does not decode included: the first one may still be good).

    `im` is the image open at frame 0. Every frame is decoded once by Pillow (counted against
    MAX_ANIMATION_FRAMES / MAX_ANIMATION_DECODED_PIXELS); one that fits max_side and
    MAX_ANIMATION_BYTES is kept as it came — Pillow has read it to the end, and only a browser
    decodes it, inside an <img> — and a larger one is resized frame by frame and written again.
    """
    full = im.size
    durations: List[int] = []
    pixels = 0
    try:
        for i in range(MAX_ANIMATION_FRAMES + 1):
            try:
                im.seek(i)
            except EOFError:
                break
            if i == MAX_ANIMATION_FRAMES:
                return None
            # Pillow grows the canvas to a frame that reaches past the declared screen, and every
            # bound here was checked against the screen: a 182 KB GIF of 20 frames declaring
            # 13000x13000 took 2 GB and 29 s (review of PR 178). Such a GIF is kept still.
            if im.size != full:
                return None
            pixels += full[0] * full[1]
            if pixels > MAX_ANIMATION_DECODED_PIXELS:
                return None
            im.load()
            durations.append(int(im.info.get("duration") or 100))
    finally:
        im.seek(0)
    if len(durations) < 2:
        return None
    if max(full) <= max_side and len(data) <= MAX_ANIMATION_BYTES:
        return data
    n = len(durations)
    # When the wire file already exceeds MAX_ANIMATION_BYTES, scale dimensions by the square root of
    # the byte budget too (pixel count ~ k^2), so an oversized GIF/WebP within MAX_ANIMATION_KEPT_PIXELS
    # actually shrinks to fit instead of re-encoding at the same size and falling back to a still.
    by_bytes = math.sqrt(0.85 * MAX_ANIMATION_BYTES / len(data)) if len(data) > MAX_ANIMATION_BYTES else 1.0
    k = min(1.0, max_side / max(full), math.sqrt(MAX_ANIMATION_KEPT_PIXELS / (n * full[0] * full[1])), by_bytes)
    size = (max(1, int(full[0] * k)), max(1, int(full[1] * k)))
    if max(size) < MIN_ANIMATION_SIDE:
        return None
    from PIL import Image
    loop = im.info.get("loop")
    frames = []
    try:
        for i in range(n):
            im.seek(i)
            frames.append(im.convert("RGBA").resize(size, Image.Resampling.LANCZOS))
    finally:
        im.seek(0)
    buf = io.BytesIO()
    extra = {"loop": loop} if loop is not None else {}
    if fmt == "WEBP":
        frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:], duration=durations, quality=80, **extra)
    else:
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=durations, disposal=2, **extra)
    out = buf.getvalue()
    return out if len(out) <= MAX_ANIMATION_BYTES else None


def shrink_image(data: bytes, content_type: str, max_side: int = IMAGE_MAX_SIDE,
                 animate: bool = False) -> Tuple[bytes, str]:
    """An image small enough to live inline in a chapter: at most `max_side` (IMAGE_MAX_SIDE) on its longest side, as JPEG
    — or, with `animate`, an animated GIF or WebP kept moving (_animated) where its bounds allow.

    Returns (bytes, mime type); raises WebError for anything else.

    Problem: a fetched "image" is whatever the remote server sent. The old
    fallback handed bytes Pillow refused to ffmpeg's `-i pipe:0`, which reads
    a playlist or DASH manifest and fetches the addresses inside it — from the
    API server, past the browser's private-address check.
    Root Cause: the decoder was chosen by trying, not by the data's format.
    Fix: the bytes' own header picks one of four formats, Pillow opens only
    that format, the pixel count is checked before decoding, and anything else
    is refused. No external decoder, no bytes passed through as they came.
    (`content_type` is the server's claim and decides nothing.)
    """
    fmt = image_format(data)
    if fmt is None:
        raise WebError("not a JPEG, PNG, GIF or WebP image")
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise WebError("the server has no image resizer (install Pillow)") from exc
    try:
        with Image.open(io.BytesIO(data), formats=[fmt]) as im:
            # The caps and the cost, and a JPEG's draft (their reasons are in _decode_plan).
            has_alpha, need = _decode_plan(im, data, fmt, max_side)
            # `Image.open` starts at frame 0, so `animate=False` (view_images) decodes only frame 0
            # without seeking past it. When `animate=True`, check `is_animated` rather than `n_frames`:
            # `n_frames` parses every frame, and a crafted GIF can hold hundreds of thousands of them.
            if fmt in ANIMATED_FORMATS and animate and need + ANIMATION_EXTRA_BYTES <= MAX_DECODE_BYTES and getattr(im, "is_animated", False):
                try:
                    moving = _animated(im, data, max_side, fmt)
                except Exception:  # noqa: BLE001 — a broken later frame: the still below
                    moving = None
                if moving is not None:
                    return moving, ANIMATED_FORMATS[fmt]
                # Frame 0 reopened: a canvas grown by a later frame stays grown after seek(0).
                im.close()
                im = Image.open(io.BytesIO(data), formats=[fmt])
            # Pillow shrinks palette and 1-bit images with nearest-neighbour (aliased): give them colour first.
            if im.mode in ("P", "PA", "1"):
                im = im.convert("RGBA" if has_alpha else "RGB")
            # Thumbnail first, THEN transpose the small result (the draft's comment in _decode_plan).
            im.thumbnail((max_side, max_side))
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P", "PA"):
                rgba = im.convert("RGBA")
                flat = Image.new("RGB", im.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.split()[-1])
                im = flat
            elif im.mode != "RGB":
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except WebError:
        raise
    except Exception as exc:  # noqa: BLE001 — a broken or hostile file: refused, never passed on
        raise WebError(f"the {fmt} image could not be read") from exc
