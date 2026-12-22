"""A chapter as numbered paragraphs. The numbering, block text and tables mirror src/utils/paragraphs.ts; the spans
and the edit operations are Python-owned."""
import re
from typing import Dict, List, Optional

from .dom import Element, parse_fragment, serialize
from .jsstr import JS_WS_CLASS, js_round, js_trim as _js_trim

_WS_CLASS = JS_WS_CLASS


def _decode_entities(s: str) -> str:
    return (s.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&"))


def block_text(html: str) -> str:
    """blockText: tags dropped, list items and line breaks kept apart; a table reads as rows (tableText)."""
    if re.match(_WS_CLASS + r"*<table\b", html, re.I):
        return table_text(html)
    return _inline_text(html)


def _inline_text(html: str) -> str:
    out = re.sub(r"<(?:br|hr)\s*/?>", "\n", html, flags=re.I)
    out = re.sub(r"</li>", "\n", out, flags=re.I)
    out = re.sub(r"<[^>]+>", "", out)
    out = _decode_entities(out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    return _js_trim(out)


def top_level_blocks(html: str) -> List[str]:
    """Body children re-serialized; loose text becomes a <p> of its text."""
    blocks: List[str] = []
    for node in parse_fragment(html).children:
        if isinstance(node, Element):
            blocks.append(serialize(node))
        else:
            text = _js_trim(node.data)
            if text:
                blocks.append(f"<p>{text}</p>")
    return blocks


_IMAGE_RE = re.compile(r"<img\b|\{\{IMAGE_PLACEHOLDER_[0-9]+\}\}", re.I)


# ── Tables (docs/features/tables.md) ─────────────────────────────────────────

def table_text(html: str) -> str:
    """Port of tableText: one line per row, "| a | b |", a "| --- |" line under a header row."""
    lines: List[str] = []
    for i, row in enumerate(re.findall(r"<tr\b[^>]*>[\s\S]*?</tr\s*>", html, re.I)):
        cells = re.findall(r"<(td|th)\b[^>]*>([\s\S]*?)</\1\s*>", row, re.I)
        if not cells:
            continue
        lines.append("| " + " | ".join(_cell_text(inner) for _, inner in cells) + " |")
        if i == 0 and all(tag.lower() == "th" for tag, _ in cells):
            lines.append("|" + "|".join(" --- " for _ in cells) + "|")
    return "\n".join(lines)


def _cell_text(inner: str) -> str:
    text = _inline_text(re.sub(r"</p\s*>", "<br>", inner, flags=re.I))
    return re.sub(_WS_CLASS + r"*\n" + _WS_CLASS + "*", " / ", text).replace("|", "\\|")


_PIPE_ROW = re.compile(r"^" + _WS_CLASS + r"*\|.*\|" + _WS_CLASS + r"*$")
_PIPE_RULE = re.compile(r"^" + _WS_CLASS + r"*\|(?:" + _WS_CLASS + r"*:?-{3,}:?" + _WS_CLASS + r"*\|)+" + _WS_CLASS + r"*$")


def _pipe_cells(line: str) -> List[str]:
    return [_js_trim(c).replace("\\|", "|") for c in re.split(r"(?<!\\)\|", _js_trim(line)[1:-1])]


def pipe_table_html(text: str) -> Optional[str]:
    """Port of pipeTableHtml: a pipe table as a table's HTML, or None when the text is not one."""
    lines = [line for line in _js_trim(text).split("\n") if _js_trim(line)]
    if len(lines) < 2 or not all(_PIPE_ROW.match(line) for line in lines):
        return None
    header = _pipe_cells(lines[0]) if _PIPE_RULE.match(lines[1]) else None
    body = [_pipe_cells(line) for line in (lines[2:] if header is not None else lines) if not _PIPE_RULE.match(line)]
    width = max([len(header) if header is not None else 0] + [len(cells) for cells in body])

    def row(cells: List[str], tag: str) -> str:
        return "<tr>" + "".join(f"<{tag}><p>{cells[k] if k < len(cells) else ''}</p></{tag}>" for k in range(width)) + "</tr>"

    return ("<table><tbody>" + (row(header, "th") if header is not None else "")
            + "".join(row(cells, "td") for cells in body) + "</tbody></table>")


def paragraph_blocks(html: str) -> List[str]:
    """Port of paragraphBlocks: the top-level blocks, a list counting each of its items."""
    out: List[str] = []

    def add(node) -> None:
        if isinstance(node, Element):
            out.append(serialize(node))
        else:
            text = _js_trim(node.data)
            if text:
                out.append(f"<p>{text}</p>")
    for node in parse_fragment(html).children:
        if isinstance(node, Element) and node.tag.lower() in ("ul", "ol"):
            for child in node.children:
                add(child)
        else:
            add(node)
    return out


def chapter_paragraphs(html: str) -> List[Dict]:
    out: List[Dict] = []
    number = 0
    for block in paragraph_blocks(html):
        text = _js_trim(re.sub(r"\{\{IMAGE_PLACEHOLDER_[0-9]+\}\}", "", block_text(block)))
        image = bool(_IMAGE_RE.search(block))
        if not text and not image:
            continue
        number += 1
        if re.match(r"<h[1-6]\b", block, re.I):
            kind = "heading"
        elif image and not text:
            kind = "image"
        elif re.match(r"<p\b", block, re.I):
            kind = "paragraph"
        elif re.match(r"<li\b", block, re.I):
            kind = "item"
        elif re.match(r"<table\b", block, re.I):
            kind = "table"
        else:
            kind = "other"
        entry = {"number": number, "html": block, "text": text, "kind": kind}
        if image and text:
            entry["image"] = True  # a text paragraph carrying an image (see ChapterParagraph.image)
        out.append(entry)
    return out


def chapter_chars(html: str) -> int:
    return sum(len(p["text"]) for p in chapter_paragraphs(html))


# One numbered line of a text-format read: "¶12 …", headings marked "#", list
# entries "•". A table keeps its rows on lines of their own, under its number.
def numbered_line(p: Dict) -> str:
    if p["kind"] == "image":
        return f"¶{p['number']} [image]"
    if p["kind"] == "table":
        return f"¶{p['number']} [table]\n{searchable_text(p)}"
    mark = "# " if p["kind"] == "heading" else "• " if p["kind"] == "item" else ""
    return f"¶{p['number']} {mark}{re.sub(r'\n+', ' / ', searchable_text(p))}"


def searchable_text(p: Dict) -> str:
    """The text as grep searches it and the read shows it, with "[image]" when it carries one."""
    if p["kind"] == "image":
        return "[image]"
    return f"{p['text']} [image]" if p.get("image") else p["text"]


_BLOCK_IMAGE_RE = re.compile(r"<img\b[^>]*>|\{\{IMAGE_PLACEHOLDER_[0-9]+\}\}", re.I)


def block_images(html: str) -> List[str]:
    """The image tags of a block, to keep when its text is replaced."""
    return _BLOCK_IMAGE_RE.findall(html)


# ── Paragraphs by position (agentic_chat_loop.md §0.11) ─────────────────────
# Python-owned: the TypeScript of this section and of the edit operations below
# went on 2026-12-03 (the tab never ran it); scripts/parity/fixtures/
# paragraphs_server.json is their golden file.


_WS_RUN = re.compile(_WS_CLASS + "+")
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_OPEN_NAME = re.compile(r"^<([a-zA-Z][\w-]*)")
_PLAIN_BLOCK = re.compile(r"^<(p|h[1-6])>(?:[^<]|<br" + _WS_CLASS + r"*/?>)*</\1>$", re.I)
_BLOCK_HTML = re.compile(r"^" + _WS_CLASS + r"*<(?:p|h[1-6]|blockquote|ul|ol|div|hr|figure|img|pre|table)\b", re.I)
_ACTIONS = ["replace", "insert_before", "insert_after", "delete"]


# The index just past the `>` that closes the tag opening at `start`, quotes
# respected; -1 when it never closes.
def _tag_end(html: str, start: int) -> int:
    quote = None
    for i in range(start + 1, len(html)):
        ch = html[i]
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return i + 1
    return -1


# The chapter's top-level blocks as positions in its HTML ({start, end, html,
# loose}; end exclusive, `loose` for text outside any element) — no parsing and
# re-serializing, so a block cut out and put back is byte for byte what was
# stored. Comments and stray closing tags are skipped; an element that never
# closes runs to the end. `numbered_paragraph_spans` checks the result against
# the DOM's reading before anything relies on it.
def paragraph_spans(html: str) -> List[Dict]:
    out: List[Dict] = []
    i = 0
    n = len(html)
    while i < n:
        if html[i] != "<":
            nxt = html.find("<", i)
            end = n if nxt == -1 else nxt
            if _js_trim(html[i:end]):
                out.append({"start": i, "end": end, "html": html[i:end], "loose": True})
            i = end
            continue
        if html.startswith("<!--", i):
            close = html.find("-->", i + 4)
            i = n if close == -1 else close + 3
            continue
        m = _OPEN_NAME.match(html[i:i + 40])
        close_at = _tag_end(html, i)
        if not m or close_at == -1:
            # A stray `</x>` or a `<` that opens nothing: not a block.
            i = n if close_at == -1 else close_at
            continue
        name = m.group(1).lower()
        if name in _VOID_TAGS or html[close_at - 2] == "/":
            out.append({"start": i, "end": close_at, "html": html[i:close_at], "loose": False})
            i = close_at
            continue
        # Nesting of the same element counts; others cannot close it.
        pattern = re.compile(r"<(/?)" + re.escape(name) + r"(?=[" + _WS_CLASS[1:-1] + r"/>])", re.I)
        depth = 1
        end = n
        pos = close_at
        while True:
            mm = pattern.search(html, pos)
            if not mm:
                break
            at = _tag_end(html, mm.start())
            if at == -1:
                break
            if mm.group(1):
                depth -= 1
            elif html[at - 2] != "/":
                depth += 1
            if depth == 0:
                end = at
                break
            pos = at
        if name in ("ul", "ol"):
            # A list counts its items (paragraph_blocks): their spans, inside it.
            closing = re.search(r"</" + name + _WS_CLASS + r"*>$", html[i:end], re.I)
            inner_end = end - len(closing.group(0)) if closing else end
            for s in paragraph_spans(html[close_at:inner_end]):
                out.append({**s, "start": s["start"] + close_at, "end": s["end"] + close_at})
            i = end
            continue
        out.append({"start": i, "end": end, "html": html[i:end], "loose": False})
        i = end
    return out


# The numbered paragraphs with their positions — or None when the position
# reading and the DOM reading (`chapter_paragraphs`, what read_chapter and grep
# number) disagree, so nothing is ever cut at a wrong place.
def numbered_paragraph_spans(html: str):
    numbered = chapter_paragraphs(html)
    out: List[Dict] = []
    for span in paragraph_spans(html):
        block = f"<p>{_js_trim(span['html'])}</p>" if span["loose"] else span["html"]
        text = _js_trim(re.sub(r"\{\{IMAGE_PLACEHOLDER_[0-9]+\}\}", "", block_text(block)))
        if not text and not _IMAGE_RE.search(block):
            continue
        p = numbered[len(out)] if len(out) < len(numbered) else None
        if p is None or p["text"] != text:
            return None
        out.append({**span, "number": p["number"], "text": text, "kind": p["kind"]})
    return out if len(out) == len(numbered) else None


# A chapter whose text view IS its HTML: every block a bare <p> or heading
# holding only text and line breaks — nothing a text read would hide (an image,
# a tag inside, an attribute, a list). Such a chapter may be rewritten by a
# model that has seen its whole text (agentic_chat_loop.md §0.11).
def is_plain_chapter_html(html: str) -> bool:
    spans = paragraph_spans(html)
    if numbered_paragraph_spans(html) is None:
        return False
    return all(not s["loose"] and _PLAIN_BLOCK.match(_js_trim(s["html"])) for s in spans)


_BR = "<br" + _WS_CLASS + r"*/?>"
_IMAGE_ONLY_BLOCK = re.compile(r"^<p>(?:" + _WS_CLASS + "|" + _BR + r")*(?:<img\b[^>]*>(?:" + _WS_CLASS + "|" + _BR + r")*)+</p>$", re.I)
_IMAGE_MARKER_PARAGRAPH = re.compile(r"<p>(?:" + _WS_CLASS + r"|\[image\])*\[image\](?:" + _WS_CLASS + r"|\[image\])*</p>")


# A chapter a model may rewrite whole from its text read: plain, or plain but
# for paragraphs that hold only images. The rewrite cannot carry those images
# (the text read shows them as [image]), and does not need to: the write puts
# back every image it dropped near where it stood (reinsert_missing_images).
# Problem: a text read of a chapter ending in a paragraph of three pictures
#   was refused as "not read yet" AFTER the model had written the whole
#   chapter (the rewrite thrown away), then read its HTML and wrote it
#   again (2026-10-12).
def is_text_rewritable_html(html: str) -> bool:
    """Plain, or plain but for paragraphs that hold only images."""
    spans = paragraph_spans(html)
    if numbered_paragraph_spans(html) is None:
        return False
    return all(not s["loose"] and (_PLAIN_BLOCK.match(_js_trim(s["html"])) or _IMAGE_ONLY_BLOCK.match(_js_trim(s["html"]))) for s in spans)


def strip_image_marker_paragraphs(html: str) -> str:
    """Paragraphs that are only the text read's [image] markers: what a rewrite from that read may copy, never text."""
    return _IMAGE_MARKER_PARAGRAPH.sub("", html)


def _squash(s: str) -> str:
    return _js_trim(_WS_RUN.sub(" ", s))


# The anchor as the model may copy it from a text read: "¶12 # Title" is
# "Title", "¶4 • Name: …" is "Name: …".
def _anchor_of(s: str) -> str:
    out = re.sub(r"^¶\d+" + _WS_CLASS + "*", "", _squash(s))
    out = re.sub(r"^\[table\]" + _WS_CLASS + "*", "", out)
    out = re.sub(r"^#" + _WS_CLASS + "+", "", out)
    return re.sub(r"^•" + _WS_CLASS + "*", "", out)


# Edit distance between two short strings (anchors are a sentence at most).
def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i]
        for j in range(1, len(b) + 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if a[i - 1] == b[j - 1] else 1)))
        prev = cur
    return prev[len(b)]


def anchor_matches(text: str, anchor: str) -> bool:
    """The paragraph starts with the anchor, a slip or two allowed in a long one."""
    # A slip or two is allowed in a long anchor. A model copying Chinese lines
    # writes a rare character as a look-alike now and then (four of six anchors
    # in one call had such a slip), and an anchor is there to catch a paragraph
    # that MOVED, which a one-character difference does not mean.
    own = _squash(text)
    # The anchor loses a leading "•" (_anchor_of: the text read's list marker), so
    # a paragraph whose own text starts with one is compared without it too.
    # Problem: an outline whose list entries begin with a typed "•" read as
    #   "¶33 • • <entry>…"; every anchor the model gave lost its "•" and none
    #   matched "• <entry>…" — four edits refused in a row (2026-10-13).
    bare = re.sub(r"^•" + _WS_CLASS + "*", "", own, count=1)
    if bare != own and anchor_matches(bare, anchor):
        return True
    t = own
    if t.startswith(anchor):
        return True
    k = 2 if len(anchor) >= 16 else 1 if len(anchor) >= 6 else 0
    if k == 0:
        return False
    for length in range(len(anchor) - k, len(anchor) + k + 1):
        if 0 < length <= len(t) and _levenshtein(anchor, t[:length]) <= k:
            return True
    return False


# New content as blocks: HTML as it is, bare text as one paragraph per
# blank-line-separated part — a part that is a pipe table becomes a table.
def as_blocks(html: str) -> str:
    if _BLOCK_HTML.match(html):
        return _js_trim(html)
    parts = [_js_trim(p) for p in re.split(r"\n" + _WS_CLASS + r"*\n", html)]
    return "".join(pipe_table_html(p) or "<p>" + p.replace("\n", "<br>") + "</p>" for p in parts if p)


def as_items(html: str) -> str:
    """Content beside or in place of a list entry stays an entry."""
    return _js_trim(html) if re.match(_WS_CLASS + r"*<li\b", html, re.I) else f"<li>{as_blocks(html)}</li>"


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# Apply edits addressed by paragraph number (edit_paragraphs). Each edit is
# checked on its own: one whose anchor no longer matches (allowing a slip,
# anchor_matches), whose number is past the end, that replaces an image, or
# that replaces a paragraph twice is left out and reported; the rest apply.
# Problem: all-or-nothing threw away two good edits for four mistyped
#   anchors after a 3½-minute step.
# Numbers are the chapter's before the call; splices go back to front so
# none moves another, and everything else keeps its bytes. A list entry
# stays a list entry (as_items).
def apply_paragraph_edits(html: str, edits: List[Dict]) -> Dict:
    """Each edit checked on its own; the ones that fit apply, the rest are reported."""
    spans = numbered_paragraph_spans(html)
    if spans is None:
        return {"ok": False, "error": "this chapter's HTML could not be split into paragraphs reliably; use edit_document with SEARCH text from its HTML instead", "stale": []}
    if not edits:
        return {"ok": False, "error": "no edits were given", "stale": []}
    stale: List[Dict] = []
    errors: List[str] = []
    removed = set()
    valid: List[Dict] = []
    for e in edits:
        n = e["paragraph"]
        span = spans[n - 1] if _is_int(n) and 1 <= n <= len(spans) else None
        if e["action"] not in _ACTIONS:
            errors.append(f'¶{n}: unknown action "{e["action"]}"')
            continue
        if span is None:
            errors.append(f"¶{n}: the chapter has {len(spans)} paragraphs")
            continue
        if (e["action"] == "replace" or e["action"].startswith("insert")) and not _js_trim(e.get("html") or ""):
            errors.append(f"¶{n}: {e['action']} needs html")
            continue
        anchor = _anchor_of(e.get("startsWith") or "")
        if not anchor:
            errors.append(f"¶{n}: starts_with is empty — give the first words of the paragraph as you read them")
            continue
        if not anchor_matches(span["text"], anchor) and not (span["kind"] == "image" and re.match(r"^\[?image\]?$", anchor, re.I)):
            stale.append({"number": span["number"], "text": "[image]" if span["kind"] == "image" else span["text"]})
            continue
        if e["action"] == "replace" and span["kind"] == "image":
            errors.append(f"¶{n} is an image: delete it, or insert next to it")
            continue
        if e["action"] in ("replace", "delete"):
            if n in removed:
                errors.append(f"¶{n} is replaced or deleted twice")
                continue
            removed.add(n)
        valid.append(e)
    # A Python slice counts code points, so the 160-character cut never splits a
    # character. (The TypeScript cut UTF-16 units and needed a surrogate-safe
    # slice: a lone surrogate failed the request's UTF-8 encoding, 2026-10-11.)
    skipped = errors + [f"¶{s['number']} does not start with what you gave; it now reads: {s['text'][:160] + '…' if len(s['text']) > 160 else s['text']}" for s in stale]
    if not valid:
        return {"ok": False, "error": "nothing was applied:\n" + "\n".join(skipped), "stale": stale}
    # Splices back to front. At one position a later paragraph's operation is
    # applied first, and within a paragraph its replacement before its
    # insert_before, so the result reads in paragraph order.
    rank = {"insert_after": 0, "replace": 1, "delete": 1, "insert_before": 2}
    splices = []
    for order, e in enumerate(valid):
        span = spans[e["paragraph"] - 1]
        at = span["end"] if e["action"] == "insert_after" else span["start"]
        to = span["end"] if e["action"] in ("replace", "delete") else at
        text = "" if e["action"] == "delete" else as_items(e.get("html") or "") if span["kind"] == "item" else as_blocks(e.get("html") or "")
        # A replaced paragraph's inline image stays with the new text: the model
        # rewrites words, and the picture was never in the words it saw.
        images = block_images(html[span["start"]:span["end"]]) if e["action"] == "replace" else []
        if images and not block_images(text):
            closing = re.compile(r"(</(?:p|h[1-6]|li|blockquote|div)>)\s*$", re.I)
            text = closing.sub(lambda m: "".join(images) + m.group(1), text, count=1) if closing.search(text) else f"{text}<p>{''.join(images)}</p>"
        splices.append({"at": at, "to": to, "text": text, "paragraph": e["paragraph"], "rank": rank[e["action"]], "order": order})
    splices.sort(key=lambda s: (-s["at"], -s["paragraph"], s["rank"], -s["order"]))
    out = html
    for s in splices:
        out = out[:s["at"]] + s["text"] + out[s["to"]:]
    return {"ok": True, "html": out, "paragraphsBefore": len(spans), "paragraphsAfter": len(chapter_paragraphs(out)),
            "firstChanged": min(e["paragraph"] for e in valid), "applied": len(valid), "skipped": skipped, "stale": stale}


#: A whole rewrite keeps at least this share of a chapter's text unless the
#: model insists (a long timeline came back much shorter, with a range of
#: chapters folded into one line). Measured over earlier whole rewrites:
#: nearly all kept 95% or more; the ones below were a chapter split into
#: several, which a second send still allows.
REWRITE_KEEP_RATIO = 0.85


def rewrite_loss(old_html: str, new_html: str) -> Optional[Dict[str, int]]:
    """What a whole rewrite would drop, or None."""
    before = chapter_chars(old_html)
    if before < 200:
        return None
    after = chapter_chars(new_html)
    lost_headings = max(0, len(re.findall(r"<h[1-6][\s>]", old_html, re.I)) - len(re.findall(r"<h[1-6][\s>]", new_html, re.I)))
    lost_items = max(0, len(re.findall(r"<li[\s>]", old_html, re.I)) - len(re.findall(r"<li[\s>]", new_html, re.I)))
    if after >= before * REWRITE_KEEP_RATIO and lost_headings == 0 and lost_items < 2:
        return None
    return {"before": before, "after": after, "lostHeadings": lost_headings, "lostItems": lost_items}


def rewrite_loss_note(cite: str, loss: Dict[str, int], chapter_number: Optional[int] = None) -> str:
    """What the model is told when a rewrite is held back for what it would drop."""
    pct = js_round((1 - loss["after"] / loss["before"]) * 100)
    dropped = [x for x in [
        f"{loss['lostHeadings']} heading{'' if loss['lostHeadings'] == 1 else 's'}" if loss["lostHeadings"] > 0 else "",
        f"{loss['lostItems']} list item{'' if loss['lostItems'] == 1 else 's'}" if loss["lostItems"] > 0 else "",
    ] if x]
    target_arg = f'chapter="{chapter_number}", ' if chapter_number is not None else ""
    return (f"The rewrite of {cite} was NOT applied yet: it would take the chapter from {loss['before']} to {loss['after']} characters"
            + (f" (−{pct}%)" if pct > 0 else "") + (f", dropping {' and '.join(dropped)}" if dropped else "") + ". "
            "Your draft is KEPT — do NOT send the full text again. "
            f'Double-check that you did not drop content by mistake: if this shorter rewrite is intentional, reply by calling update_document({target_arg}html="", confirm=true) to apply the kept draft immediately. '
            "Otherwise (to add to the chapter or update part of it without dropping text), keep its text and use edit_paragraphs (by ¶ number) or edit_document / <edit> blocks instead.")
