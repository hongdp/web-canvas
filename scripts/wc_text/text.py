"""Markup parsing, edit application, reply checks: the server reads every reply.

Two kinds of function live here (wc_text/__init__.py). chapter_attribute,
new_chapter_attribute, strip_doc_status and is_blank_content mirror
src/utils/text.ts, which the tab still runs (fixture text.json, written from
the TypeScript). Everything else is Python-owned (2026-12-03): its TypeScript
copy was deleted, and its golden cases are text_server.json.

Regex notes: JavaScript's \\w and \\d are ASCII-only, and the rules here were
first written against them, so they are explicit classes (Python's match CJK
and other scripts); `trim()` is JavaScript's whitespace set (_js_trim). The
browser-only helpers (blob/GIF conversion) exist only in the TypeScript.
"""
import re
from typing import Callable, Dict, List, Optional, Tuple

from .diff import diff_html
from .dom import CLOSES_P
from .jsstr import JS_WS as _JS_WS, js_trim as _js_trim

_W = "A-Za-z0-9_"  # JavaScript \w


# Strip an incomplete `</selection_replace>` suffix from streamed text: the
# stream may be cut, or the preview taken, mid-tag.
def strip_incomplete_end_tag(text: str) -> str:
    target = "</selection_replace>"
    for i in range(len(target), 0, -1):
        prefix = target[:i]
        if text.endswith(prefix):
            return text[: len(text) - len(prefix)]
    return text


def chapter_attribute(opening_tag: str) -> Optional[str]:
    m = re.search(r"\bchapter\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", opening_tag, re.I)
    value = _js_trim((m.group(1) if m and m.group(1) is not None else (m.group(2) if m else "")) or "")
    return value or None


def new_chapter_attribute(opening_tag: str) -> Optional[str]:
    m = re.search(r"\bnew_chapter\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", opening_tag, re.I)
    value = _js_trim((m.group(1) if m and m.group(1) is not None else (m.group(2) if m else "")) or "")
    return value or None


# A tagged block (`<canvas>…</canvas>`) found in a reply, as extract_tagged_block returns it:
#   found      an opening tag was found;
#   closed     a matching closing tag was found (False: the stream was likely truncated);
#   inner      the content between the tags (partial when not closed);
#   before     the text before the opening tag;
#   after      the text after the closing tag ("" when not closed);
#   chapter    the opening tag's `chapter="…"` attribute, when it has one;
#   newChapter its `new_chapter="…"` attribute: the block creates a chapter of that title.
_FENCE_RE = re.compile(r"^\s*```(?:html)?\s*([\s\S]*?)\s*```\s*$", re.I)


# Extract the first `<tag>…</tag>` block from a reply.
#
# Unlike a plain find('<tag>'), this tolerates the variations models emit:
# case differences (`<Canvas>`), attributes (`<canvas foo="bar">`) and
# whitespace in the closing tag (`</canvas >`). It also strips an optional
# ```html / ``` markdown code fence, so a fenced block still parses.
#
# Crucially it reports whether the closing tag was actually seen, so callers
# can refuse to apply a destructive document replacement built from a
# truncated (cut-off) response.
def extract_tagged_block(text: str, tag: str) -> Dict:
    open_match = re.search(rf"<{tag}(?:\s[^>]*)?>", text, re.I)
    if not open_match:
        return {"found": False, "closed": False, "inner": "", "before": text, "after": ""}
    named: Dict[str, str] = {}
    chapter = chapter_attribute(open_match.group(0))
    new_chapter = new_chapter_attribute(open_match.group(0))
    if chapter:
        named["chapter"] = chapter
    if new_chapter:
        named["newChapter"] = new_chapter
    before = text[: open_match.start()]
    rest = text[open_match.end():]
    close_match = re.search(rf"</{tag}\s*>", rest, re.I)
    if not close_match:
        return {"found": True, "closed": False, "inner": rest, "before": before, "after": "", **named}
    inner = rest[: close_match.start()]
    after = rest[close_match.end():]
    fenced = _FENCE_RE.match(inner)
    return {"found": True, "closed": True, "inner": fenced.group(1) if fenced else inner, "before": before, "after": after, **named}


_ELISION_KEYWORD = (r"(?:unchanged|omitted|omit|continues?|rest of (?:the |your )?(?:document|text|content|chapter)|"
                    r"remains? (?:the )?same|same as (?:before|above|previous)|as before|truncat[" + _W + r"]*|abbreviat[" + _W + r"]*|"
                    r"previous content|earlier content)")


# Detect explicit "elision" / lazy-omission markers in a document replacement.
# Asked to re-emit a long document, models often abbreviate unchanged regions
# with placeholders like `<!-- rest unchanged -->` or `[content continues]`.
# Diffing the original against such output silently deletes everything that
# was elided, so callers refuse to apply it.
#
# Only EXPLICIT omission language counts (keywords inside comments, brackets or
# parentheses), or a whole-paragraph ellipsis: never a bare "..." inside prose,
# which is legitimate in fiction.
def has_elision_markers(html: str) -> bool:
    # 1. An HTML comment containing omission language: <!-- ... rest unchanged -->
    if re.search(rf"<!--[\s\S]*?{_ELISION_KEYWORD}[\s\S]*?-->", html, re.I):
        return True
    # 2. A bracketed placeholder: [content continues], [unchanged], [...]
    if re.search(rf"\[[^\]]{{0,60}}?{_ELISION_KEYWORD}[^\]]{{0,40}}?\]", html, re.I):
        return True
    # 3. A parenthetical placeholder: (rest of the document remains the same)
    if re.search(rf"\([^)]{{0,60}}?{_ELISION_KEYWORD}[^)]{{0,40}}?\)", html, re.I):
        return True
    # 4. A paragraph whose entire content is just an ellipsis.
    if re.search(r"<p>\s*(?:\.\.\.|…)\s*</p>", html, re.I):
        return True
    # 5–8. The same shortcuts in Chinese (a live run, 2026-10-10). A long
    #   timeline came back much shorter, with a range of chapters folded into
    #   one line ("chapters 1–9: see the original entry"), and the check let it
    #   through. Fiction uses words like "unchanged" and "slightly" too, so the
    #   short markers count only inside brackets, after a colon, or as a whole
    #   paragraph; the reference phrases ("see the original entry", "omitted
    #   here") count anywhere.
    if _ZH_ELISION_REFERENCE.search(html):
        return True
    if re.search(r"[（(【\[]\s*(?:略|同上|不变|保持不变|未变|省略|下同|内容不变|此处略)[^）)】\]]{0,20}[）)】\]]", html):
        return True
    if re.search(r"<p[^>]*>\s*(?:略|同上|下略|从略|……略|…略)[。.]?\s*</p>", html):
        return True
    if re.search(r"[:：]\s*(?:同上|略|不变|保持不变|见上|未变)[。.；;]?\s*(?=<|$)", html):
        return True
    return False


# Chinese phrases that point at text instead of writing it (has_elision_markers 5).
_ZH_ELISION_REFERENCE = re.compile(r"见原(?:条目|文|稿|版|内容)|见上文|见前文|见上一版|此处省略|以下省略|其余省略|余下省略|中间省略|与(?:前文|原文|上文|原稿|之前)(?:相同|一致)|其余(?:内容)?不变|其余同上")


# Validate a whole-chapter (`<canvas>`) replacement before it is applied as a diff.
# Returns a reason when the replacement looks unsafe to apply (it would likely
# destroy content), or None when it is safe:
#   "truncated" — the closing tag never arrived; the response was cut off;
#   "elided"    — the output abbreviates unchanged regions with placeholders.
def validate_canvas_replacement(new_html: str, closing_tag_found: bool) -> Optional[str]:
    if not closing_tag_found:
        return "truncated"
    if has_elision_markers(new_html):
        return "elided"
    return None


# An edit block, as parse_edit_blocks returns it: `search`, the exact text of
# the current document to locate; `replace`, the text to put in its place
# (empty for a deletion); and `chapter`, the chapter the enclosing
# `<edit chapter="…">` names, when it names one (absent: the active chapter).
#
# The opening marker of one Aider-style conflict block.
_EDIT_SEARCH_RE = re.compile(r"<{5,}\s*SEARCH[^\n]*\n", re.I)
# The divider between the SEARCH and REPLACE halves.
_EDIT_DIVIDER_RE = re.compile(r"\n={3,}[^\n]*\n")
# Anything that legitimately ends a REPLACE half. Models finish a block in
# several ways: the canonical marker, a closing </edit> tag, or by starting
# the next block. Accepting only the canonical one meant a whole edit response
# was reclassified as plain chat — raw markup dumped into the chat while the
# document stayed untouched, with no warning (the reply was too long to look
# like an empty acknowledgement). A grok-4.5 reply (2026-07-26) ended its
# block at </edit> with no ">>>>>>> REPLACE" and parsed as zero blocks.
_EDIT_TERMINATOR_RE = re.compile(r"\n?>{5,}\s*REPLACE[^\n]*|\n?</edits?\s*>|\n<{5,}\s*SEARCH", re.I)
_EDIT_WRAPPER_RE = re.compile(r"</?edits?\b[^>]*>", re.I)
_EDIT_SUGAR_RE = re.compile(r"</?edits?(?:\s[^>]*)?>", re.I)


# Parse the search/replace edit blocks of a reply: rather than re-emit the
# whole document, the model emits only the changed regions as SEARCH/REPLACE
# pairs. Returns {blocks, before, after}: the blocks, and the chat text before
# and after the edit region.
#
# Parsing is lenient: conflict markers are matched whether or not they are
# wrapped in `<edit>` tags, a block may end at `>>>>>>> REPLACE`, at
# `</edit>`, or where the next block begins, and the surrounding
# `<edit>`/`<edits>` sugar is stripped from the returned chat text.
#
# A block whose REPLACE half runs to the end of the response with NO
# terminator is dropped: that is a cut-off stream, and applying half a
# replacement would silently truncate the document.
def parse_edit_blocks(text: str) -> Dict:
    blocks: List[Dict] = []
    first_start = -1
    last_end = -1
    # The chapter of the <edit …> wrapper we are inside, tracked across the
    # gaps between blocks: one wrapper may hold several blocks.
    current_chapter: Optional[str] = None
    scanned_to = 0
    pos = 0
    while True:
        m = _EDIT_SEARCH_RE.search(text, pos)
        if not m:
            break
        gap = text[scanned_to:m.start()]
        for tag in _EDIT_WRAPPER_RE.findall(gap):
            current_chapter = None if tag.startswith("</") else chapter_attribute(tag)
        search_start = m.end()
        rest = text[search_start:]
        divider = _EDIT_DIVIDER_RE.search(rest)
        if not divider:
            pos = m.end()
            continue
        search = rest[: divider.start()]
        after_divider_start = divider.end()
        after_divider = rest[after_divider_start:]
        terminator = _EDIT_TERMINATOR_RE.search(after_divider)
        if not terminator:
            pos = m.end()
            continue
        if _js_trim(search):
            block: Dict = {"search": search, "replace": after_divider[: terminator.start()]}
            if current_chapter:
                block["chapter"] = current_chapter
            blocks.append(block)
        if first_start == -1:
            first_start = m.start()
        # When the terminator IS the next block's SEARCH marker, stop short of it
        # so the next search still sees it.
        starts_next = re.search(r"SEARCH", terminator.group(0), re.I) is not None
        last_end = search_start + after_divider_start + (terminator.start() if starts_next else terminator.end())
        if re.search(r"</edits?", terminator.group(0), re.I):
            current_chapter = None
        scanned_to = last_end
        pos = last_end
    if not blocks:
        return {"blocks": blocks, "before": "", "after": ""}
    strip_sugar = lambda s: _js_trim(_EDIT_SUGAR_RE.sub("", s))  # noqa: E731
    return {"blocks": blocks, "before": strip_sugar(text[:first_start]), "after": strip_sugar(text[last_end:])}


# Document markup that must never reach the chat bubble. Order matters: an
# <edit> wrapper contains conflict markers, so wrappers are removed first.
_STRAY_MARKUP_PATTERNS = [
    re.compile(r"<edits?(?:\s[^>]*)?>[\s\S]*?(?:</edits?>|$)", re.I),
    re.compile(r"<{5,}\s*SEARCH[\s\S]*?(?:>{5,}\s*REPLACE[^\n]*|$)", re.I),
    re.compile(r"<canvas(?:\s[^>]*)?>[\s\S]*?(?:</canvas>|$)", re.I),
    re.compile(r"<selection_replace>[\s\S]*?(?:</selection_replace>|$)", re.I),
]
_LONE_MARKUP_TAG_RE = re.compile(r"</?(?:edits?|canvas|selection_replace)(?:\s[^>]*)?>", re.I)


# Remove document markup that no channel consumed, so it can never be shown
# as chat. Returns the cleaned text and how many regions were removed.
def strip_stray_document_markup(text: str) -> Dict:
    removed = 0
    out = text
    for pattern in _STRAY_MARKUP_PATTERNS:
        def repl(_m):
            nonlocal removed
            removed += 1
            return "\n\n"
        out = pattern.sub(repl, out)
    out = _LONE_MARKUP_TAG_RE.sub("", out)
    return {"text": _js_trim(re.sub(r"\n{3,}", "\n\n", out)), "removed": removed}


_CANVAS_OPEN_WITH_ATTRS_RE = re.compile(r"<canvas\s[^>]*>", re.I)
_CANVAS_CLOSE_RE = re.compile(r"</canvas\s*>", re.I)


# Pull every `<canvas chapter="…">` and `<canvas new_chapter="…">` block out
# of `text`. Attribute-less canvases are left in place for the stray pass. A
# block with no closing tag is taken as unclosed (truncated) and ends the scan.
def _take_chapter_canvases(text: str) -> Tuple[List[Dict], str]:
    blocks: List[Dict] = []
    rest = text
    pos = 0
    while True:
        m = _CANVAS_OPEN_WITH_ATTRS_RE.search(rest, pos)
        if not m:
            break
        chapter = chapter_attribute(m.group(0))
        new_chapter = new_chapter_attribute(m.group(0))
        if not chapter and not new_chapter:
            pos = m.end()
            continue
        after = rest[m.end():]
        close = _CANVAS_CLOSE_RE.search(after)
        inner = after[: close.start()] if close else after
        fenced = _FENCE_RE.match(inner)
        block: Dict = {"text": fenced.group(1) if fenced else inner, "closed": bool(close)}
        if new_chapter:
            block["newChapter"] = new_chapter
        else:
            block["chapter"] = chapter
        blocks.append(block)
        tail = after[close.end():] if close else ""
        rest = _js_trim(_js_trim(rest[: m.start()]) + "\n\n" + _js_trim(tail))
        pos = 0
        if not close:
            break
    return blocks, rest


# Classify a COMPLETE reply into the action to perform. Pure: the caller
# decides how to apply it (diffing, editor writes, warnings).
#
# Priority (the Canvas Markup Protocol): selection_replace > localized edits >
# whole-chapter canvas > plain chat. The result:
#   kind           "selection" | "edits" | "canvas" | "chat";
#   chatText       the conversational text outside the action tags (before + after joined);
#   selectionText  kind "selection": the replacement text for the user's selection;
#   selectionClosed kind "selection": whether the closing tag arrived (guards truncation);
#   editBlocks     kind "edits" (and edits beside a selection): the SEARCH/REPLACE blocks;
#   canvasText     kind "canvas": the whole replacement chapter HTML;
#   canvasClosed   kind "canvas": whether the closing tag arrived (guards truncation);
#   canvasChapter / canvasNewChapter
#                  kind "canvas": the chapter its `chapter="…"` names, or the
#                  title its `new_chapter="…"` creates;
#   extraCanvases  further `<canvas chapter="…">` blocks (full rewrites of OTHER
#                  chapters written in the same reply) and, when every `<edit>`
#                  names another chapter, the attribute-less canvas that rewrites
#                  the active one (`chapter` absent). A second attribute-less
#                  canvas is still stray;
#   strayMarkup    the number of document-markup regions removed from chatText
#                  because no channel took them (a second channel's block, or
#                  markup too broken to parse). Never shown raw: the bubble
#                  reports the count instead.
def parse_assistant_response(full_text: str) -> Dict:
    # The status trailer is protocol; it never reaches the bubble or the document.
    full_text = strip_doc_status(full_text)
    result: Dict = {"kind": "chat", "chatText": full_text, "selectionText": "", "selectionClosed": False, "editBlocks": [],
                    "canvasText": "", "canvasClosed": False, "extraCanvases": [], "strayMarkup": 0}

    def join_around(before: str, after: str) -> str:
        text = _js_trim(before)
        if _js_trim(after):
            text += ("\n\n" if text else "") + _js_trim(after)
        return text

    selection = extract_tagged_block(full_text, "selection_replace")
    parsed_edits = parse_edit_blocks(full_text)
    canvas = extract_tagged_block(full_text, "canvas")

    if selection["found"]:
        result["kind"] = "selection"
        result["selectionText"] = selection["inner"]
        # Problem: a reply that ended inside its <selection_replace> (no closing
        #   tag, or only part of one) was applied as a complete rewrite: half a
        #   sentence replaced the whole selection.
        # Root Cause: only the whole-chapter canvas reported whether its closing
        #   tag arrived; the selection channel took whatever followed the tag.
        # Fix: report it here too; the run refuses an unclosed selection rewrite
        #   the way it refuses a cut-off canvas (wc_text/invocations.py marks it).
        result["selectionClosed"] = selection["closed"]
        # Problem: a selection rewrite that came with an <edit> for text OUTSIDE
        #   the selection showed that edit raw in the chat bubble, unapplied.
        # Root Cause: the channels were exclusive — once <selection_replace> was
        #   found, everything around it was chat. The protocol forbids putting
        #   surrounding text in the tag, so a model that also smooths what follows
        #   has no other way to say it.
        # Fix: parse edits out of what surrounds the selection; the run applies
        #   them after the selection (wc_text/invocations.py).
        rest = join_around(selection["before"], selection["after"])
        rest_edits = parse_edit_blocks(rest)
        result["editBlocks"] = rest_edits["blocks"]
        result["chatText"] = join_around(rest_edits["before"], rest_edits["after"]) if rest_edits["blocks"] else rest
    elif parsed_edits["blocks"]:
        result["kind"] = "edits"
        result["editBlocks"] = parsed_edits["blocks"]
        result["chatText"] = join_around(parsed_edits["before"], parsed_edits["after"])
    elif canvas["found"]:
        result["kind"] = "canvas"
        result["canvasText"] = canvas["inner"]
        result["canvasClosed"] = canvas["closed"]
        if canvas.get("newChapter"):
            result["canvasNewChapter"] = canvas["newChapter"]
        elif canvas.get("chapter"):
            result["canvasChapter"] = canvas["chapter"]
        result["chatText"] = join_around(canvas["before"], canvas["after"])

    # Rewrites of other chapters ride along with whichever channel led.
    extra, rest = _take_chapter_canvases(result["chatText"])
    result["extraCanvases"] = extra
    result["chatText"] = rest

    # Problem: edits won over a canvas, so a reply that rewrote the active
    #   chapter AND edited the outline (`<edit chapter="1">`) lost the rewrite
    #   as stray — silently: the model had to read the chapter to find its
    #   text missing, and wrote all 4k characters again (2026-10-06).
    # Fix: the channels only collide on the same chapter. When every edit
    #   names a chapter, the attribute-less canvas rewrites the active one
    #   alongside them. An unnamed edit may target the active chapter, so then
    #   the old precedence stands (and the run reports what was dropped).
    if result["kind"] == "edits" and all(b.get("chapter") for b in result["editBlocks"]):
        own = extract_tagged_block(result["chatText"], "canvas")
        if own["found"] and not own.get("chapter") and not own.get("newChapter"):
            result["extraCanvases"].append({"text": own["inner"], "closed": own["closed"]})
            result["chatText"] = join_around(own["before"], own["after"])

    # Whatever no channel took is dropped from the bubble and counted.
    stray = strip_stray_document_markup(result["chatText"])
    result["chatText"] = stray["text"]
    result["strayMarkup"] = stray["removed"]
    return result


# ── Edit application ────────────────────────────────────────────────────────

# The result of applying edit blocks to a document:
#   html         the document after every matched edit was applied;
#   failed       edits whose SEARCH could not be located (left unapplied);
#   underReview  (apply_edit_blocks_locally) of `failed`: edits that WERE
#                located but change text still under review in a way that
#                cannot be applied (deleted text, across a pending change's
#                edge). Saying "not found" for these sends a model re-reading
#                and re-copying a SEARCH that was right all along.
_FUZZY_ESCAPE = set(".*+?^${}()|[]\\")


# Build a regex pattern from `search` where characters models commonly
# normalize are matched as equivalence classes instead of literally:
# whitespace runs ⇔ `&nbsp;`, straight ⇔ curly quotes, `&` ⇔ `&amp;`.
# Everything else is escaped and matched exactly (tags included).
def _build_fuzzy_pattern(search: str) -> str:
    out: List[str] = []
    i = 0
    n = len(search)

    def is_ws(idx: int) -> bool:
        return search[idx] in _JS_WS or search.startswith("&nbsp;", idx)

    while i < n:
        if is_ws(i):
            out.append(r"(?:\s|&nbsp;)+")
            while i < n and is_ws(i):
                i += 6 if search.startswith("&nbsp;", i) else 1
            continue
        ch = search[i]
        if ch in "'‘’" or search.startswith("&#39;", i) or search.startswith("&apos;", i):
            out.append("(?:'|‘|’|&#39;|&apos;)")
            i += 5 if search.startswith("&#39;", i) else 6 if search.startswith("&apos;", i) else 1
            continue
        if ch in '"“”' or search.startswith("&quot;", i):
            out.append('(?:"|“|”|&quot;)')
            i += 6 if search.startswith("&quot;", i) else 1
            continue
        if ch == "&":
            out.append("(?:&amp;|&)")
            i += 5 if search.startswith("&amp;", i) else 1
            continue
        out.append("\\" + ch if ch in _FUZZY_ESCAPE else ch)
        i += 1
    return "".join(out)


# Reduce an HTML fragment to comparable plain text: tags stripped, common
# entities decoded, quotes straightened, whitespace collapsed. Used for the
# last-resort block-level text match.
def _html_to_comparable_text(html: str) -> str:
    out = re.sub(r"<[^>]*>", " ", html)
    out = re.sub(r"&nbsp;", " ", out, flags=re.I)
    out = re.sub(r"&amp;", "&", out, flags=re.I)
    out = re.sub(r"&#39;|&apos;|[‘’]", "'", out, flags=re.I)
    out = re.sub(r"&quot;|[“”]", '"', out, flags=re.I)
    out = re.sub(r"&lt;", "<", out, flags=re.I)
    out = re.sub(r"&gt;", ">", out, flags=re.I)
    out = re.sub(r"\s+", " ", out)
    return _js_trim(out)


# Closing tags that end a top-level block, for the block-text fallback.
_EDIT_BLOCK_SPLIT_RE = re.compile(r"</(?:p|h[1-6]|blockquote|pre|ul|ol|table|figure|div)>", re.I)


# Every contiguous run of whole blocks whose text, as `normalize` reads it,
# equals the SEARCH's — at most `limit` of them, in document order.
def _block_text_runs(haystack: str, search: str, normalize: Callable[[str], str], limit: int) -> List[Tuple[int, int]]:
    search_text = normalize(search)
    if not search_text:
        return []
    # Split the haystack into block segments, each ending at a closing block tag.
    segments: List[Tuple[int, int, str]] = []
    seg_start = 0
    for m in _EDIT_BLOCK_SPLIT_RE.finditer(haystack):
        end = m.end()
        segments.append((seg_start, end, normalize(haystack[seg_start:end])))
        seg_start = end
    if seg_start < len(haystack):
        segments.append((seg_start, len(haystack), normalize(haystack[seg_start:])))
    runs: List[Tuple[int, int]] = []
    for i in range(len(segments)):
        if len(runs) >= limit:
            break
        if not segments[i][2]:
            continue
        acc = ""
        for j in range(i, len(segments)):
            if segments[j][2]:
                acc = acc + " " + segments[j][2] if acc else segments[j][2]
            if acc == search_text:
                runs.append((segments[i][0], segments[j][1]))
                break
            if len(acc) > len(search_text):
                break
    return runs


# Comparable text with every quote mark removed, not just straightened.
def _quote_blind_text(html: str) -> str:
    return _js_trim(re.sub(r"\s+", " ", re.sub(r"[\"'“”‘’「」『』]", "", _html_to_comparable_text(html))))


# Last-resort match (level 5): if the SEARCH's *plain text* equals the plain
# text of a contiguous run of whole blocks (paragraphs/headings/lists), replace
# those whole blocks. This survives the model dropping or altering inline tags
# (<strong>, <em>, attributes) in its SEARCH copy, and can never produce
# unbalanced HTML because only complete blocks are swapped.
#
# Problem: a 31-paragraph SEARCH that was verbatim except for four closing
#   quotes (”) the model left out was skipped whole — "1 suggested change
#   could not be located". The quotes were balanced in the document; the copy
#   simply dropped them, near the end of each paragraph.
# Root Cause: quotes were treated as an equivalence class (“ ” " are one
#   character), which covers a SUBSTITUTED quote but not a MISSING one.
# Fix: a second pass that ignores quote marks entirely. Still whole blocks
#   only, and only when exactly ONE run matches — it is the more lenient pass,
#   so an ambiguous hit is left unapplied rather than guessed.
def _replace_by_block_text(haystack: str, search: str, replace: str) -> Optional[str]:
    def splice(run: Tuple[int, int]) -> str:
        return haystack[: run[0]] + replace + haystack[run[1]:]
    exact = _block_text_runs(haystack, search, _html_to_comparable_text, 1)
    if exact:
        return splice(exact[0])
    quote_blind = _block_text_runs(haystack, search, _quote_blind_text, 2)
    return splice(quote_blind[0]) if len(quote_blind) == 1 else None


# The shortest excerpt, in comparable characters, the excerpt level will place.
# A short fragment recurs too easily for a heuristic to know which was meant.
MIN_EXCERPT_CHARS = 8
# The window used to spot a REPLACE that re-states text left over in the block.
DUPLICATION_WINDOW = 10
# The outer wrapper a model puts around SEARCH/REPLACE text.
_OUTER_OPEN_RE = re.compile(r"^<(p|h[1-6])(?:\s[^>]*)?>", re.I)
_OUTER_CLOSE_RE = re.compile(r"</(p|h[1-6])>$", re.I)
# Block boundaries, for measuring what is left of the block around a match.
_BLOCK_OPEN_RE = re.compile(r"<(?:p|h[1-6]|li|blockquote)(?:\s[^>]*)?>", re.I)
_BLOCK_CLOSE_RE = re.compile(r"</(?:p|h[1-6]|li|blockquote)>", re.I)
VOID_TAGS = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area", "base", "embed", "param", "track"}
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)>")


# True when every non-void tag in `html` is closed, in order.
def _is_balanced_html(html: str) -> bool:
    stack: List[str] = []
    for m in _TAG_RE.finditer(html):
        name = m.group(2).lower()
        if name in VOID_TAGS or m.group(3) == "/":
            continue
        if m.group(1):
            if not stack or stack.pop() != name:
                return False
        else:
            stack.append(name)
    return not stack


def is_balanced_html(html: str) -> bool:
    """Every non-void tag closed, in order (the check the local edit path relies on)."""
    return _is_balanced_html(html)


_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
# Where a browser stops looking for an open <p> to close ("button scope").
_P_SCOPE_EDGES = {"table", "td", "th", "caption", "button", "object", "template"}
# The HTML5 "formatting elements": ended at a block boundary, a browser reopens them where the next
# text goes ("reconstruct the active formatting elements"). Other inline elements (span, mark, sub,
# sup, ins, del) are not reopened.
_FORMATTING_TAGS = {"a", "b", "big", "code", "em", "font", "i", "nobr", "s", "small", "strike", "strong", "tt", "u"}
# Start tags a browser inserts without reopening formatting elements in front of them.
_NO_REOPEN_STARTS = CLOSES_P | {"li", "dd", "dt", "form", "hr", "listing", "plaintext", "textarea", "meta", "link", "base",
                                "style", "script", "title"}
# Elements whose markers stop the reopening (or tables, which move text around): with formatting
# waiting to be reopened, a write that opens one of them is not repaired at all.
_REOPEN_BARRIERS = {"applet", "marquee", "object", "template", "table", "caption", "colgroup", "col", "tbody", "thead",
                    "tfoot", "tr", "td", "th"}
# Elements whose direct text is not inside any paragraph-like block: a formatting element reopened
# there would wrap text between blocks.
_BLOCK_CONTAINERS = {"blockquote", "div", "ul", "ol", "dl", "section", "article", "aside", "header", "footer", "nav", "main",
                     "figure", "details", "fieldset", "hgroup", "menu", "form", "address"}
# "/" right before ">" closes a tag only after the tag name, whitespace or a quoted value; right after
# an unquoted value it belongs to the value (<a href=https://example.com/>).
_SELF_CLOSING_END_RE = re.compile(r"(?:^<[a-zA-Z][a-zA-Z0-9]*|[\s\"'])/>$")


def _self_closing(m: "re.Match[str]") -> bool:
    return m.group(3) == "/" and bool(_SELF_CLOSING_END_RE.search(m.group(0)))


class _NotRepairable(Exception):
    """A repair a browser would make differently from what close_unclosed_elements models."""


# Close what a model's HTML left open, the way a browser reads it: a block
# start tag closes an open <p> (and a heading an open heading, an <li> the
# open entry of its list), an end tag closes the elements still open inside
# it, a stray end tag is dropped, and whatever is open at the end is closed
# there. Only closing tags are added (and stray ones dropped), plus the start
# tags of formatting elements reopened byte for byte (below): every other byte
# stays where it was, so text and pending diff markup are untouched. Balanced
# HTML comes back as it is; so does HTML whose repair would need more of the
# browser's parser than this models (see _NotRepairable).
def close_unclosed_elements(html: str) -> str:
    if _is_balanced_html(html):
        return html
    try:
        return _close_unclosed(html)
    except _NotRepairable:
        return html


def _close_unclosed(html: str) -> str:
    # Problem: a write that splits a paragraph inside text an <em> (or <strong>, <a>, …) already
    #   covered ("…came early.</p><p> We stayed…</em>") had that element ended for good at the
    #   split, and its later end tag dropped as stray: the text after the split lost its formatting,
    #   with no diff marking it, so neither Accept nor Reject brought it back. A browser (and the
    #   editor) keeps that text formatted.
    # Root Cause: the repair closed every inline element at a block boundary and never reopened it;
    #   a browser reopens the formatting elements in the next block ("reconstruct the active
    #   formatting elements").
    # Fix: a formatting element ended at a block boundary (or by an ancestor's end tag) is reopened,
    #   with its start tag's own bytes, where the next text or inline element goes — the browser's
    #   step — but only while an end tag for it still follows that nothing else would take: a split
    #   inside existing formatting, not an <em> the write itself left open (that one is not meant to
    #   run on and stays closed there). What would need more of the parser (a table, text straight
    #   inside a container) is not repaired (_NotRepairable).
    matches = list(_TAG_RE.finditer(html))
    out: List[str] = []
    # (name, start tag, order of creation): the open elements, and the formatting elements waiting
    # to be reopened.
    stack: List[Tuple[str, str, int]] = []
    waiting: List[Tuple[str, str, int]] = []
    strays: Dict[str, List[int]] = {}

    def ends_left(name: str, index: int) -> int:
        """End tags of `name` among matches[index:] that no start tag after them takes."""
        if name not in strays:
            counts = [0] * (len(matches) + 1)
            unmatched = 0
            for j in range(len(matches) - 1, -1, -1):
                t = matches[j]
                if t.group(2).lower() == name and not _self_closing(t):
                    if t.group(1):
                        unmatched += 1
                    elif unmatched:
                        unmatched -= 1
                counts[j] = unmatched
            strays[name] = counts
        return strays[name][index]

    def close(names: List[str]) -> None:
        # Closing tags go before the whitespace that ends the text they close.
        last = out[-1] if out else ""
        kept = last.rstrip(_JS_WS)
        if out:
            out[-1] = kept
        out.append("".join(f"</{n}>" for n in names) + last[len(kept):])

    def end_inside(closed: List[Tuple[str, str, int]], index: int) -> None:
        """`closed` (outermost first) ended by a boundary at matches[index]: its formatting
        elements wait to be reopened when an end tag for each still follows."""
        close([n for n, _, _ in reversed(closed)])
        for el in closed:
            if el[0] not in _FORMATTING_TAGS:
                continue
            owed = sum(1 for n, _, _ in stack if n == el[0]) + sum(1 for n, _, _ in waiting if n == el[0])
            if ends_left(el[0], index + 1) > owed:
                waiting.append(el)

    def reopen(text_only_space: bool) -> None:
        if not waiting:
            return
        top = stack[-1][0] if stack else None
        if top is None or top in _BLOCK_CONTAINERS:
            if text_only_space:
                # Layout between blocks: the browser's wrapper around it would hold no text.
                return
            raise _NotRepairable()
        for el in sorted(waiting, key=lambda e: e[2]):
            out.append(el[1])
            stack.append(el)
        waiting.clear()

    created = 0
    pos = 0
    for index, m in enumerate(matches):
        text = html[pos:m.start()]
        if text:
            reopen(not text.strip(_JS_WS))
        out.append(text)
        pos = m.end()
        name = m.group(2).lower()
        if not m.group(1) and waiting and name in _REOPEN_BARRIERS:
            raise _NotRepairable()
        if name in VOID_TAGS or _self_closing(m):
            if name not in _NO_REOPEN_STARTS:
                reopen(False)
            out.append(m.group(0))
            continue
        if not m.group(1):
            if name in CLOSES_P or name == "li":
                # An open <p> in scope is closed with what is open inside it ("<p>a <em>b<p>c").
                at = next((i for i in range(len(stack) - 1, -1, -1) if stack[i][0] == "p" or stack[i][0] in _P_SCOPE_EDGES), -1)
                if at != -1 and stack[at][0] == "p":
                    closed = stack[at:]
                    del stack[at:]
                    end_inside(closed, index)
            if name in _HEADING_TAGS and stack and stack[-1][0] in _HEADING_TAGS:
                close([stack.pop()[0]])
            if name == "li":
                at = next((i for i in range(len(stack) - 1, -1, -1) if stack[i][0] in ("li", "ul", "ol")), -1)
                if at != -1 and stack[at][0] == "li":
                    closed = stack[at:]
                    del stack[at:]
                    end_inside(closed, index)
            if name == "a":
                # A new link ends one still waiting to be reopened (the browser's "a" rule).
                waiting[:] = [el for el in waiting if el[0] != "a"]
            if name not in _NO_REOPEN_STARTS:
                reopen(False)
            created += 1
            stack.append((name, m.group(0), created))
            out.append(m.group(0))
            continue
        latest_waiting = max((el for el in waiting if el[0] == name), key=lambda e: e[2], default=None)
        latest_open = max((el for el in stack if el[0] == name), key=lambda e: e[2], default=None)
        if latest_waiting and (latest_open is None or latest_waiting[2] > latest_open[2]):
            # Its element was ended at a boundary and nothing reopened it yet: the browser drops
            # both the element and this end tag.
            waiting.remove(latest_waiting)
            continue
        if latest_open is None:
            continue  # a stray end tag: dropped, as a browser ignores it
        at = stack.index(latest_open)
        inside = stack[at + 1:]
        del stack[at:]
        if inside:
            end_inside(inside, index)
        out.append(m.group(0))
    tail = html[pos:]
    if tail:
        reopen(not tail.strip(_JS_WS))
    out.append(tail)
    if stack:
        close([n for n, _, _ in reversed(stack)])
    return "".join(out)


# A write's HTML with the elements it left open closed (close_unclosed_elements),
# when the chapter it was made from was balanced. A chapter already stored
# unbalanced is left as it was: closing its elements would also rewrite text
# this write did not touch.
def balanced_write(before: str, after: str) -> str:
    if _is_balanced_html(after) or not _is_balanced_html(before):
        return after
    return close_unclosed_elements(after)


# True when `index` falls inside a tag (`<a title="…|…">`), not in text.
def _is_inside_tag(html: str, index: int) -> bool:
    if index <= 0:
        return False
    return html.rfind("<", 0, index) > html.rfind(">", 0, index)


# Every place `needle` occurs: exact occurrences, or failing that, fuzzy ones.
def _find_all_matches(haystack: str, needle: str) -> List[Tuple[int, int]]:
    exact: List[Tuple[int, int]] = []
    i = haystack.find(needle)
    while i != -1:
        exact.append((i, i + len(needle)))
        i = haystack.find(needle, i + 1)
    if exact:
        return exact
    try:
        pattern = re.compile(_build_fuzzy_pattern(needle))
    except re.error:
        return []
    return [(m.start(), m.end()) for m in pattern.finditer(haystack) if m.end() > m.start()]


# Excerpt match (level 6): SEARCH is wrapped in block tags (`<p>…</p>`) but
# quotes only PART of the block — the model edited one sentence and put the
# paragraph's tags around it.
#
# Problem: reported as "2 suggested changes could not be located". Replaying
#   the turn showed both SEARCHes in the document VERBATIM — each was the tail
#   of a paragraph, wrapped in `<p>…</p>`. Levels 1–4 look for the tags too,
#   and `<p>tail` is not in the document; level 5 compares whole blocks, and
#   the text is only part of one. The protocol asks SEARCH to start at a block
#   boundary, which is likely what invites a `<p>` in front of a sentence.
# Fix: drop the wrapper from both halves and place the excerpt in its own
#   span, leaving the rest of the block where it was.
#
# Every guard below ends in "leave it unapplied", which is the old outcome:
# - the excerpt must occur exactly ONCE (two hits: no telling which), and not
#   inside a tag;
# - REPLACE must be wrapped the same way, or not at all — anything else would
#   change the block's type in mid-block;
# - REPLACE must not re-state text left over in the block: if it does, the
#   model rewrote the WHOLE block from a misremembered copy, and an in-place
#   swap would duplicate the rest;
# - the result must be balanced HTML (a multi-paragraph REPLACE cannot land
#   inside <strong>).
def _replace_by_unwrapped_excerpt(haystack: str, search: str, replace: str) -> Optional[str]:
    open_m = _OUTER_OPEN_RE.search(search)
    close_m = _OUTER_CLOSE_RE.search(search)
    if not open_m and not close_m:
        return None
    needle = search[(open_m.end() if open_m else 0):(close_m.start() if close_m else len(search))]
    if len(_html_to_comparable_text(needle)) < MIN_EXCERPT_CHARS:
        return None
    payload = _js_trim(replace)
    r_open = _OUTER_OPEN_RE.search(payload)
    if r_open:
        if not open_m or r_open.group(1).lower() != open_m.group(1).lower():
            return None
        payload = payload[r_open.end():]
    r_close = _OUTER_CLOSE_RE.search(payload)
    if r_close:
        if not close_m or r_close.group(1).lower() != close_m.group(1).lower():
            return None
        payload = payload[: r_close.start()]
    hits = _find_all_matches(haystack, needle)
    if len(hits) != 1:
        return None
    start, end = hits[0]
    if _is_inside_tag(haystack, start):
        return None
    # What stays of the enclosing block(s) once the excerpt is swapped out.
    block_start = 0
    for bo in _BLOCK_OPEN_RE.finditer(haystack):
        if bo.start() >= start:
            break
        block_start = bo.end()
    close_after = _BLOCK_CLOSE_RE.search(haystack[end:])
    block_end = end + close_after.start() if close_after else len(haystack)
    leftover = _html_to_comparable_text(haystack[block_start:start] + " " + haystack[end:block_end])
    payload_text = _html_to_comparable_text(payload)
    for i in range(0, len(leftover) - DUPLICATION_WINDOW + 1):
        if leftover[i:i + DUPLICATION_WINDOW] in payload_text:
            return None
    result = haystack[:start] + payload + haystack[end:]
    return result if _is_balanced_html(result) else None


# Locate `search` in `haystack` and return the string with it replaced by
# `replace`, or None when it cannot be found. Tries progressively fuzzier
# matches so a model that does not reproduce the document byte for byte still
# applies: exact ⇒ trimmed ⇒ whitespace-insensitive ⇒ entity/quote-insensitive
# ⇒ whole-block plain-text match ⇒ excerpt wrapped in tags it does not span.
def _apply_one_edit(haystack: str, search: str, replace: str) -> Optional[str]:
    # 1. Exact substring.
    idx = haystack.find(search)
    if idx != -1:
        return haystack[:idx] + replace + haystack[idx + len(search):]
    trimmed = _js_trim(search)
    if not trimmed:
        return None
    # 2. Trimmed exact substring.
    idx = haystack.find(trimmed)
    if idx != -1:
        return haystack[:idx] + replace + haystack[idx + len(trimmed):]
    # 3+4. Fuzzy regex: whitespace runs ⇔ &nbsp;, curly ⇔ straight quotes,
    # & ⇔ &amp; — the substitutions models most often make when copying HTML.
    # A malformed pattern falls through to the block-text match.
    try:
        m = re.search(_build_fuzzy_pattern(trimmed), haystack)
        if m:
            return haystack[: m.start()] + replace + haystack[m.end():]
    except re.error:
        pass
    # 5. Whole-block plain-text match (tolerates dropped/altered inline tags).
    by_block = _replace_by_block_text(haystack, trimmed, replace)
    if by_block is not None:
        return by_block
    # 6. Part of a block, wrapped as if it were the whole block.
    return _replace_by_unwrapped_excerpt(haystack, trimmed, replace)


# Apply a list of search/replace edits to a document, in order: each edit runs
# against the result of the previous one. Edits whose SEARCH cannot be located
# are collected in `failed` and skipped rather than applied destructively, so
# unmatched content is never lost.
def apply_edit_blocks(original_html: str, blocks: List[Dict]) -> Dict:
    html = original_html
    failed: List[Dict] = []
    for block in blocks:
        result = _apply_one_edit(html, block["search"], block["replace"])
        if result is None:
            failed.append(block)
        else:
            html = result
    return {"html": html, "failed": failed}


_DIFF_MARKUP_RE = re.compile(r'class="[^"]*diff-(?:addition|deletion)')


# Split HTML into its top-level nodes, each balanced on its own — a
# `<ul>…</ul>` stays whole instead of breaking at a `</p>` inside a `<li>`.
# Joining the result gives back the input exactly.
def _split_top_level_nodes(html: str) -> List[str]:
    nodes: List[str] = []
    depth = 0
    start = 0
    for m in _TAG_RE.finditer(html):
        name = m.group(2).lower()
        if name in VOID_TAGS or m.group(3) == "/":
            continue
        if m.group(1):
            depth = max(0, depth - 1)
            if depth == 0:
                nodes.append(html[start:m.end()])
                start = m.end()
        else:
            depth += 1
    if start < len(html):
        nodes.append(html[start:])
    return nodes


# A pending diff element's opening tag, or any closing </ins>/</del>.
_DIFF_ELEMENT_EDGE_RE = re.compile(r'<(?:ins|del)\b[^>]*class="[^"]*diff-(?:addition|deletion)[^"]*"[^>]*>|</(?:ins|del)>', re.I)


# The pending diff element `index` lies inside — an insertion, a deletion — or None.
def _pending_diff_at(html: str, index: int) -> Optional[str]:
    inside = None
    for m in _DIFF_ELEMENT_EDGE_RE.finditer(html):
        if m.start() >= index:
            break
        tok = m.group(0)
        inside = None if tok.startswith("</") else ("ins" if tok.lower().startswith("<ins") else "del")
    return inside


_WORD_CH = re.compile(rf"[{_W}]")


def _is_w(s: str, i: int) -> bool:
    return 0 <= i < len(s) and bool(_WORD_CH.match(s[i]))


# Diff only the characters an edit changed inside `old_part` → `new_part`. The
# span is widened so it never cuts a word, a tag or an entity apart. None when
# the change overlaps pending diff markup, sits inside a pending deletion, or
# is not balanced on its own (it splits or joins blocks).
#
# A change inside a pending INSERTION is applied to that inserted text as is.
#   Problem: it used to be refused, to keep a diff from nesting inside a diff
#     — and reported as "SEARCH not found". A selection rewrite that came out
#     with a stray English word could not be corrected in the same turn: the
#     model re-read, re-copied a SEARCH that was right, and failed again
#     (2026-10-06).
#   Fix: inserted text is a proposal nobody has accepted yet; correcting it
#     changes the proposal. The review still shows one diff (confirmed text →
#     corrected proposal) and reject-all still returns the confirmed text, so
#     nothing nests.
def _diff_changed_span(old_part: str, new_part: str) -> Optional[str]:
    mx = min(len(old_part), len(new_part))
    start = 0
    while start < mx and old_part[start] == new_part[start]:
        start += 1
    tail = 0
    while tail < mx - start and old_part[len(old_part) - 1 - tail] == new_part[len(new_part) - 1 - tail]:
        tail += 1
    # Latin text is diffed in whole words, as diff_html would; CJK has no word
    # boundaries, so a character is the unit there (the ASCII word class _W excludes it).
    while start > 0 and _is_w(old_part, start - 1) and (_is_w(old_part, start) or _is_w(new_part, start)):
        start -= 1
    while (tail > 0 and _is_w(old_part, len(old_part) - tail)
           and (_is_w(old_part, len(old_part) - tail - 1) or _is_w(new_part, len(new_part) - tail - 1))):
        tail -= 1
    # Never start inside a tag or an entity: move back to its first character.
    if old_part.rfind("<", 0, start) > old_part.rfind(">", 0, start):
        start = old_part.rfind("<", 0, start)
    amp = old_part.rfind("&", 0, start)
    if amp != -1 and re.fullmatch(r"&[a-zA-Z0-9#]*", old_part[amp:start]):
        start = amp
    # Never end inside one either: the shared suffix must start on a boundary.
    suffix = old_part[len(old_part) - tail:]
    gt = suffix.find(">")
    if gt != -1 and (suffix.find("<") == -1 or gt < suffix.find("<")):
        tail -= gt + 1
    semi = re.match(r"^[a-zA-Z0-9#]*;", old_part[len(old_part) - tail:])
    if semi and re.search(r"&[a-zA-Z0-9#]*$", old_part[: len(old_part) - tail]):
        tail -= len(semi.group(0))
    old_mid = old_part[start:len(old_part) - tail]
    new_mid = new_part[start:len(new_part) - tail]
    if _DIFF_MARKUP_RE.search(old_mid) or _DIFF_MARKUP_RE.search(new_mid):
        return None
    if not _is_balanced_html(old_mid) or not _is_balanced_html(new_mid):
        return None
    inside = _pending_diff_at(old_part, start)
    if inside == "del":
        return None
    # Balanced and free of diff markup, so it cannot cross the insertion's edge.
    replacement = new_mid if inside == "ins" else diff_html(old_mid, new_mid)
    return old_part[:start] + replacement + old_part[len(old_part) - tail:]


# Apply edit blocks to a document that already carries pending diff markup,
# marking up ONLY the top-level blocks each edit changes.
#
# The edits path folds every pending diff into its base before diffing, which
# is right for a NEW turn. Inside one turn it is not: after a selection rewrite
# has just been placed, folding would mark the freshly rewritten passage as
# already accepted. Here everything an edit does not touch stays
# byte-identical — pending hunks and the selection's diff included.
#
# Each edit is diffed at the span it changed, not as a whole block.
#
# Problem: a block that already carried markup was refused outright, and two
#   ordinary cases produce one — a selection that ends mid-paragraph leaves its
#   fresh diff sharing a block with untouched text, and an earlier edit in the
#   same batch marks its block. Worse, for Chinese a whole-block diff marks the
#   ENTIRE paragraph (no word boundaries), so a second fix in that paragraph
#   always landed inside the first one's diff. Both surfaced as "could not be
#   located" (user-reported: 1 of several continuity edits after a selection
#   rewrite).
# Fix: diff only the changed span; refuse only when that span itself touches
#   pending markup (see _diff_changed_span). A change that splits or joins
#   blocks is not balanced as a span, and falls back to a whole-block diff
#   where the block carries no markup.
def apply_edit_blocks_locally(html: str, blocks: List[Dict]) -> Dict:
    current = html
    failed: List[Dict] = []
    under_review: List[Dict] = []
    for block in blocks:
        nxt = _apply_one_edit(current, block["search"], strip_blank_paragraphs(block["replace"]))
        if nxt is None:
            failed.append(block)
            continue
        # Problem: a selection rewrite whose HTML left its last <p> open was
        #   stored with that paragraph unclosed; every node after it then read as
        #   one block carrying pending markup, so later edits there were refused
        #   as "under review" and the chapter stayed malformed.
        # Root Cause: the REPLACE text was spliced in as written; nothing checked
        #   that the chapter was still balanced afterwards.
        # Fix: every splice made here (replace_selection, and edit_document in a
        #   selection turn) closes what the model's HTML left open, the way a
        #   browser would, before the changed nodes are diffed.
        nxt = balanced_write(current, nxt)
        before = _split_top_level_nodes(current)
        after = _split_top_level_nodes(nxt)
        head = 0
        while head < len(before) and head < len(after) and before[head] == after[head]:
            head += 1
        tail = 0
        while (tail < len(before) - head and tail < len(after) - head
               and before[len(before) - 1 - tail] == after[len(after) - 1 - tail]):
            tail += 1
        old_part = "".join(before[head:len(before) - tail])
        new_part = "".join(after[head:len(after) - tail])
        replacement = _diff_changed_span(old_part, new_part)
        if replacement is None:
            replacement = None if _DIFF_MARKUP_RE.search(old_part) else diff_html(old_part, new_part)
        if replacement is None:
            failed.append(block)
            under_review.append(block)
            continue
        current = "".join(before[:head]) + replacement + "".join(before[len(before) - tail:])
    return {"html": current, "failed": failed, "underReview": under_review}


# Clean up model-written HTML:
# 1. remove blank `<p>` tags that hold only whitespace or &nbsp;;
# 2. collapse whitespace (newlines included) between block-level tags, so that
#    `</p>\n<p>` does not produce an extra blank line in the editor.
def strip_blank_paragraphs(html: str) -> str:
    out = re.sub(r"<p>\s*(<br\s*/?>)?\s*</p>", "", html, flags=re.I)
    out = re.sub(r"<p>(\s|&nbsp;)+</p>", "", out, flags=re.I)
    return re.sub(r"(</(p|h[1-6]|blockquote|ul|ol|li|div)>)\s+(<(p|h[1-6]|blockquote|ul|ol|li|div)[\s>])", r"\1\3", out, flags=re.I)


# ── Status declaration ──────────────────────────────────────────────────────

# The model's own declaration of what it did to the document.
#
# Every reply ends with `<doc_status>updated|unchanged</doc_status>` (see
# wc_text/system_prompt.py). This is the ONLY reliable read on intent: the run
# cannot know whether a request warranted an edit, and matching prose in two
# languages only ever approximated it. A declaration that disagrees with the
# emitted markup is the failure worth catching. parse_doc_status returns None
# when the model omitted the trailer.
_DOC_STATUS_RE = re.compile(r"<doc_status>\s*(updated|unchanged)\s*</doc_status>", re.I)
_TRAILER_OPEN = "<doc_status>"
_TRAILER_CLOSE = "</doc_status>"


def parse_doc_status(full_text: str) -> Optional[str]:
    m = _DOC_STATUS_RE.search(full_text or "")
    return m.group(1).lower() if m else None


def _is_partial_trailer(tail: str) -> bool:
    t = tail.lower()
    if _TRAILER_OPEN.startswith(t):
        return True
    m = re.match(r"^<doc_status>\s*([a-z]*)(</?[a-z_]*)?$", t)
    if not m:
        return False
    word, close = m.group(1), m.group(2)
    if word and not "updated".startswith(word) and not "unchanged".startswith(word):
        return False
    if close and not _TRAILER_CLOSE.startswith(close):
        return False
    return True


def strip_doc_status(text: str) -> str:
    out = _DOC_STATUS_RE.sub("", text or "", count=1)
    lt = out.rfind("<")
    if lt != -1 and lt < len(out) - 1 and _is_partial_trailer(out[lt:]):
        out = out[:lt]
    return out.rstrip(_JS_WS)


# First-person claims of having written: the model asserts it changed the
# document. Detecting the CLAIM is the point — whether an edit was warranted is
# the model's call, but "I updated it" with no markup is always a broken turn.
#
# Deliberately narrow. Used ONLY to catch a reply that declares "unchanged"
# while telling the user it changed something (and, in claims_own_write, the
# run's claim audit) — a model describing what the USER did ("you have already
# fixed this paragraph") must stay out of it. The broader prose heuristic this
# replaced is gone: with the declaration mandatory, an undeclared reply is a
# protocol failure on its own. The lookbehind on the last pattern is
# load-bearing: "you have already fixed chapter 2", in Chinese, is the model
# describing the USER's edit, not claiming its own.
_SELF_CLAIM_PATTERNS = [
    re.compile(r"\bi(?:'ve| have)?\s+(?:just\s+)?(?:updated|rewritten|rewrote|revised|edited|expanded|added|inserted|removed|deleted|replaced|continued|drafted)\b", re.I),
    re.compile(r"\bhere(?:'s| is)\s+the\s+(?:updated|revised|rewritten|new)\b", re.I),
    re.compile(r"我已(?:经)?[^。！？；\n]{0,10}?(?:更新|改写|重写|修改|润色|扩写|续写|写好|写完|写入|改好|补上|添加|删除|替换)"),
    re.compile(r"(?<![你您])已(?:经)?(?:帮你|为你|把|将)[^。！？；\n]{0,10}?(?:更新|改写|重写|修改|润色|扩写|续写|写好|写完|写入|改好|补上|添加|删除|替换)"),
]


# A first-person claim of having written or changed the book (the run's claim
# audit, agentic_chat_loop.md §0.8).
def claims_own_write(text: str) -> bool:
    return any(p.search(text or "") for p in _SELF_CLAIM_PATTERNS)


# Did this reply FAIL to deliver a document update it should have delivered?
# Asked only when no document action was parsed out of the FULL reply text
# (parse_assistant_response(...)["kind"] == "chat"; wc_text/policy.py
# detect_step_failure checks that). The failure modes are about the model's
# own output, not about what the user asked for:
#   "malformed"  — edit markup the parser rejected: the model tried to edit and
#                  got the shape wrong;
#   "claimed"    — the model declared an update, or claims in the first person
#                  to have written, while emitting no document markup at all;
#   "undeclared" — no `<doc_status>` declaration at all.
#
# Problem / Root Cause / Fix:
# - Problem: a write request comes back as a one-line acknowledgement with no
#   <canvas>/<edit>/<selection_replace> tags, so nothing reaches the editor
#   while the chat bubble reads like a success.
# - Root cause: tag compliance is probabilistic. Measured against grok-4.5
#   (2026-07-25, n=37 across conditions), the failure occurs with the system
#   prompt preset disabled and with no chat history, and the success rate for
#   an identical prompt drifted between 22% and 65% inside one hour — no
#   prompt wording moved it beyond the noise.
# - Fix: recover instead of instructing harder. The run gives the model a
#   corrective step (detect_step_failure, MAX_NO_ACTION_RETRIES) and, if that
#   also comes back empty-handed, warns the user rather than reporting success.
#
# Deliberately NOT a guess at user intent. An earlier version retried any
# short reply, so ordinary conversation ("does this read well?") burned three
# extra generations and ended in a warning about a failure that never
# happened. Whether an edit is warranted is the model's call; what can be
# judged is whether the model's own claim matches its own output.
def detect_failed_document_update(full_text: str) -> Optional[str]:
    text = _js_trim(full_text or "")
    if not text:
        return None
    if re.search(r"<edits?\b|<{5,}\s*SEARCH", text, re.I):
        return "malformed"
    # An unclosed action tag: the model started the markup and never finished.
    if re.search(r"<(?:canvas|selection_replace)\b", text, re.I):
        return "malformed"
    declared = parse_doc_status(text)
    # Declared an update and emitted nothing — the failure this exists for.
    if declared == "updated":
        return "claimed"
    # "unchanged" is normally authoritative, and deliberately so: it silences
    # prose that only DESCRIBES an edit. But a first-person claim of having
    # written, next to a declaration of having written nothing, is the model
    # contradicting itself — and that contradiction is exactly what the user
    # sees as "it said it wrote and it didn't".
    if declared == "unchanged":
        return "claimed" if any(p.search(text) for p in _SELF_CLAIM_PATTERNS) else None
    # No declaration at all. The protocol requires one on EVERY reply, including
    # replies that change nothing, precisely so that "no markup" is never
    # ambiguous: without it a model that silently skipped the work is
    # indistinguishable from one that deliberately answered in chat.
    return "undeclared"


# Drop a trailing partial HTML tag or entity from a mid-stream fragment.
#
# A streamed rewrite is previewed in the editor as it arrives, so the tail is
# routinely cut mid-token (`<p>The sleek ta`, `<h`, `&nbs`). Feeding that to
# the DOM parser makes the last element flicker between garbage states;
# trimming to the last complete construct keeps the live preview stable.
# Unclosed *elements* are fine — the parser closes them.
def trim_incomplete_html_tail(html: str) -> str:
    out = html
    last_lt = out.rfind("<")
    if last_lt != -1 and out.find(">", last_lt) == -1:
        out = out[:last_lt]
    last_amp = out.rfind("&")
    if last_amp != -1 and out.find(";", last_amp) == -1 and len(out) - last_amp <= 10:
        out = out[:last_amp]
    return out


def is_blank_content(html: str) -> bool:
    if re.search(r"<(img|video|audio|iframe)\b", html, re.I):
        return False
    return not re.sub(r"&nbsp;|\s", "", re.sub(r"<[^>]+>", "", html))
