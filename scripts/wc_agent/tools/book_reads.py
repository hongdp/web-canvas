"""read, grep, list, open_chapter, delete_chapter (read_and_list.md: read and
list replace read_chapter, analyze_book and list_chapters, which stay as
aliases). Formerly src/agent/tools/bookReads.ts, the name agentic_chat_loop.md uses."""
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from wc_text.attachments import (ATTACHMENT_RUN_READ_CAP, LIST_SECTION_LINES, attachment_budget_note, find_attachment_range,
                                 render_attachment_part, render_section_list, resolve_attachment_ref)
from wc_text.chapters import cite_chapter, resolve_chapter
from wc_text.context_ledger import hash_content
from wc_text.diff import strip_diff_markup
from wc_text.jsstr import js_trim
from wc_text.llm_context import html_to_plain_text
from wc_text.paragraphs import chapter_paragraphs, is_plain_chapter_html, is_text_rewritable_html, numbered_line, searchable_text
from wc_text.pending_changes import pending_changes, render_pending_changes
from wc_text.text import is_blank_content

from ..registry import Tool
from ..types import ToolContext, chapter_outline, result
from .chapter_state import forget_chapter, remove_chapter, resolve_as_numbered, stored_content, user_edited
from .document_writes import rename_chapter_tool

#: The read caps of a run with no window given (and of a 200k-token prompt target: grok, older Claude).
READ_CHAPTER_CAP = 20_000
READ_CALL_CAP = 60_000
#: One read of an attachment, whatever the model (attachments_and_web.md §1: never the file whole).
ATTACHMENT_READ_CAP = 20_000
#: The share of the model's prompt target one read call may fill, counted one character per token (CJK, the
#: worst case), and the bounds of that cap (read_and_list.md §2a).
READ_WINDOW_SHARE = 0.3
MIN_READ_CALL_CAP = 8_000
MAX_READ_CALL_CAP = 150_000
#: A prompt target from this size up keeps at least the old caps: it is mostly a provider's fallback window
#: (gpt-5.x and grok models missing from MODEL_CONTEXT_TOKENS resolve to 128k/131k) and read 60,000 before.
OLD_CAPS_FROM_TOKENS = 128_000


def read_caps(prompt_tokens: int) -> Tuple[int, int]:
    """(call cap, chapter cap) in characters for a model whose prompt may use `prompt_tokens`.

    Problem: one read returned at most 60,000 characters and 20,000 per chapter for every model, so a
    1M-window model asking for six chapters got them read in batches outside the conversation (notes,
    minutes of extra calls) while a 32k local model was handed more than its window. Root cause: fixed
    caps. Fix: the caps follow the model's prompt target (the window, or its long-context price line).
    """
    if prompt_tokens <= 0:
        return READ_CALL_CAP, READ_CHAPTER_CAP
    call = max(MIN_READ_CALL_CAP, min(MAX_READ_CALL_CAP, int(prompt_tokens * READ_WINDOW_SHARE)))
    if prompt_tokens >= OLD_CAPS_FROM_TOKENS:
        call = max(call, READ_CALL_CAP)
    return call, min(call, max(READ_CHAPTER_CAP, call // 3))
SNIPPET_RADIUS = 60
DEFAULT_SEARCH_RESULTS = 20
MAX_SEARCH_RESULTS = 50
RECENT_STEPS = 1
DEFAULT_CONTEXT = SNIPPET_RADIUS
MAX_CONTEXT = 300


def _full_write(ctx: ToolContext, number: int) -> str:
    return f'<canvas chapter="{number}">…</canvas>' if ctx.run.write_protocol == "markup" else f'update_document with chapter="{number}"'


def _fail(name: str, message: str) -> Dict[str, Any]:
    return result(False, message, f"{name}: {message.splitlines()[0] if message else ''}", retryable=True)


def accepted_html(ctx: ToolContext, doc_id: str) -> str:
    working = ctx.run.docs.get(doc_id)
    if working:
        return working.html
    return strip_diff_markup(stored_content(ctx, doc_id))


def accepted_html_of(ctx: ToolContext, doc_id: str, stored: str) -> str:
    """accepted_html for a chapter whose stored content the caller already holds (no book listing)."""
    working = ctx.run.docs.get(doc_id)
    return working.html if working else strip_diff_markup(stored)


_ATTACHMENT_REF = re.compile(r"^\s*(?:A|附件)\s*\d+\s*$", re.I)


def resolve_ref(ref: Any, chapters: List[Dict[str, Any]], attachments: List[Dict[str, Any]], ctx: Optional[ToolContext] = None) -> Dict[str, Any]:
    """A chapter or an attachment (docs/features/attachments_and_web.md §1): "A1" is an attachment,
    anything else a chapter first and an attachment's name second. {"chapter"}, {"attachment"} or {"error"}."""
    if attachments and _ATTACHMENT_REF.match(str(ref)):
        att = resolve_attachment_ref(ref, attachments)
        if att is not None:
            return {"attachment": att}
    # A number means the book as the running reply saw it (resolve_as_numbered).
    r = resolve_as_numbered(ref, ctx, chapters) if ctx is not None else resolve_chapter(ref, chapters)
    if not isinstance(r, str):
        return {"chapter": r}
    att = resolve_attachment_ref(ref, attachments) if attachments else None
    return {"attachment": att} if att is not None else {"error": r}


def attachment_list(ctx: ToolContext) -> List[Dict[str, Any]]:
    return ctx.attachments.list() if ctx.attachments is not None else []


def _chapter_refs(raw: Dict[str, Any]) -> List[Any]:
    if isinstance(raw.get("chapters"), list):
        return raw["chapters"]
    if raw.get("chapters") is not None:
        return [raw["chapters"]]
    if raw.get("chapter") is not None:
        return [raw["chapter"]]
    return []


# ── read_chapter ─────────────────────────────────────────────────────────────

def _parse_ranges(raw: Any) -> Union[List[Optional[Dict[str, Any]]], str]:
    """A ¶ argument such as "1,8,10-12" as several ranges; one range, or none, is a list of one.

    A list written as a string ("[70, 71, 72, 88]") is read as its comma-separated items, so
    "[3, 10]" is ¶3 and ¶10, while a real two-number array, [3, 10], stays the range 3-10. Consecutive
    single paragraphs are joined into one range: a live read sent thirteen numbers that way and was
    refused three times ("not \"[70\""), and as thirteen parts it would have passed MAX_READ_PARTS.
    An empty one ("[]") is refused like an empty array, not read as the whole chapter.
    """
    if isinstance(raw, str):
        bracketed = re.fullmatch(r"\s*[\[［【(（]\s*(.*?)\s*[\]］】)）]\s*", raw, re.S)
        if bracketed:
            raw = bracketed.group(1) or []
    if isinstance(raw, str) and re.search(r"[,，、]", raw):
        parts: Optional[List[Any]] = [js_trim(p) for p in re.split(r"[,，、]", raw) if js_trim(p)]
    elif isinstance(raw, list) and len(raw) > 2:
        parts = raw
    else:
        parts = None
    if parts is None:
        one = _parse_range(raw)
        return one if isinstance(one, str) else [one]
    out: List[Optional[Dict[str, Any]]] = []
    for part in parts:
        r = _parse_range(part)
        if isinstance(r, str):
            return r
        prev = out[-1] if out else None
        if r is not None and prev is not None and prev["to"] is not None and r["from"] == prev["to"] + 1:
            prev["to"] = r["to"]
            continue
        out.append(r)
    return out


def _parse_range(raw: Any) -> Union[Dict[str, Any], None, str]:
    import json
    if raw is None or raw == "":
        return None
    if isinstance(raw, list) and 1 <= len(raw) <= 2 and all(_is_intlike(n) for n in raw):
        a = int(raw[0])
        b = int(raw[1]) if len(raw) == 2 else None
        if a >= 1 and (b is None or b >= a):
            return {"from": a, "to": b if b is not None else a}
        return f"paragraph range {json.dumps(raw, ensure_ascii=False)} is not valid"
    value = re.sub(r'^["\'“”「」]+|["\'“”「」]+$', "", re.sub(r"^=\s*", "", js_trim(str(raw))))
    head = re.match(r"^\s*(?:-|–|~)\s*¶?(\d+)\s*$", value)
    if head:
        to = int(head.group(1))
        return {"from": 1, "to": to} if to >= 1 else f"paragraph range {json.dumps(raw, ensure_ascii=False)} is not valid"
    m = re.match(r"^\s*¶?(\d+)\s*(?:(-|–|~)\s*¶?(\d+)?)?\s*$", value)
    if not m:
        return f'paragraphs must look like "40-60", "45", "81-" or "-15", not {json.dumps(raw, ensure_ascii=False)}'
    start = int(m.group(1))
    to: Optional[int] = int(m.group(3)) if m.group(3) is not None else (None if m.group(2) else start)
    if start < 1 or (to is not None and to < start):
        return f"paragraph range {json.dumps(raw, ensure_ascii=False)} is not valid"
    return {"from": start, "to": to}


def _is_intlike(n: Any) -> bool:
    if isinstance(n, bool):
        return False
    if isinstance(n, (int, float)):
        return float(n).is_integer()
    if isinstance(n, str):
        return bool(re.fullmatch(r"\s*-?\d+\s*", n))
    return False


MAX_READ_PARTS = 12


def _read_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if raw is None:
        return "its arguments could not be parsed"
    fmt = "html" if raw.get("format") == "html" else "text"
    task = js_trim(raw["task"]) if isinstance(raw.get("task"), str) and js_trim(raw["task"]) else None
    extra: Dict[str, Any] = {"confirmed": raw.get("confirmed") is True}
    if task:
        extra["task"] = task
    parts = raw.get("parts")
    if isinstance(parts, list) and parts:
        if len(parts) > MAX_READ_PARTS:
            return f"at most {MAX_READ_PARTS} parts in one call ({len(parts)} were given)"
        items = []
        for i, part in enumerate(parts):
            p = part if isinstance(part, dict) else None
            if p is not None:
                ref = p.get("chapter")
                if ref is None:
                    chs = p.get("chapters")
                    ref = chs[0] if isinstance(chs, list) and chs else chs
            else:
                ref = part
            if ref is None or ref == "":
                return f"part {i + 1} names no chapter"
            ranges = _parse_ranges(p.get("paragraphs") if p else None)
            if isinstance(ranges, str):
                return f"part {i + 1}: {ranges}"
            section = p.get("section") if p and isinstance(p.get("section"), str) and js_trim(p["section"]) else None
            items.extend({"ref": ref, "range": rng, "section": section} for rng in ranges)
        if len(items) > MAX_READ_PARTS:
            return f"at most {MAX_READ_PARTS} parts in one call ({len(items)} were given; each paragraph range counts)"
        return {"items": items, "format": fmt, **extra}
    refs = _chapter_refs(raw)
    if not refs and not task:
        return 'no chapter was named (pass "chapters": [numbers from the CHAPTER INDEX], or "parts"; or a task, to read the whole book for it)'
    ranges = _parse_ranges(raw.get("paragraphs"))
    if isinstance(ranges, str):
        return ranges
    section = raw.get("section") if isinstance(raw.get("section"), str) and js_trim(raw["section"]) else None
    items = [{"ref": ref, "range": rng, "section": section} for ref in refs for rng in ranges]
    if len(items) > MAX_READ_PARTS:
        return f"at most {MAX_READ_PARTS} parts in one call ({len(items)} were given; each paragraph range counts)"
    return {"items": items, "format": fmt, **extra}


async def _fits_in_one_read(items: List[Dict[str, Any]], fmt: str, ctx: ToolContext) -> bool:
    """Whether the request fits in one read: measured without reading; a bad reference counts as fitting."""
    chapters = ctx.document.chapters()
    attachments = attachment_list(ctx)
    resolved = [(item, resolve_ref(item["ref"], chapters, attachments, ctx)) for item in items]
    total = 0
    attachment_total = 0
    for item, r in resolved:
        size = 0
        rng = item.get("range")
        if "chapter" in r:
            paras = chapter_paragraphs(accepted_html(ctx, r["chapter"]["id"]))
            start = rng["from"] if rng else 1
            to = min(rng["to"] if rng and rng.get("to") is not None else len(paras), len(paras))
            size = sum((len(p["html"]) if fmt == "html" else len(p["text"]) + 6) for p in paras if start <= p["number"] <= to)
        elif "attachment" in r:
            paras = await ctx.attachments.paragraphs(r["attachment"]["id"])
            span = find_attachment_range(r["attachment"]["sections"], item["section"]) if item.get("section") else None
            start = span["from"] if span else (rng["from"] if rng else 1)
            to = min(span["to"] if span else (rng["to"] if rng and rng.get("to") is not None else len(paras)), len(paras))
            size = sum(len(paras[n - 1]) + 6 for n in range(start, to + 1))
            attachment_total += size
        if size > (ATTACHMENT_READ_CAP if "attachment" in r else ctx.run.read_chapter_cap):
            return False
        total += size
    return total <= ctx.run.read_call_cap and attachment_total <= ATTACHMENT_RUN_READ_CAP - ctx.run.attachment_chars


async def _read_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    from .analyze_book import read_for_task, rest_of_read_note
    items, fmt, task = args["items"], args["format"], args.get("task")
    # More than one read returns, with a task: batches outside the conversation (read_and_list.md §2).
    if task and (not items or not await _fits_in_one_read(items, fmt, ctx)):
        return await read_for_task(task, items, args.get("confirmed", False), ctx)
    fits = True if task else await _fits_in_one_read(items, fmt, ctx)
    out = await _read_items(items, fmt, ctx)
    if not fits:
        # Cut short with no task: say what reading all of it would cost, before anything is spent.
        note = await rest_of_read_note(items, ctx)
        if note:
            return {**out, "content": f"{out['content']}\n\n{note}"}
    return out


async def _read_items(items: List[Dict[str, Any]], fmt: str, ctx: ToolContext) -> Dict[str, Any]:
    chapters = ctx.document.chapters()
    attachments = attachment_list(ctx)
    resolved: List[Dict[str, Any]] = []
    errors: List[str] = []
    for item in items:
        r = resolve_ref(item["ref"], chapters, attachments, ctx)
        if "error" in r:
            errors.append(r["error"])
            continue
        key = ("a", r["attachment"]["id"]) if "attachment" in r else ("c", r["chapter"]["id"])
        if item.get("section") and "attachment" not in r:
            errors.append(f'section="{item["section"]}" names a part of an attachment; for a chapter, pass paragraphs instead.')
            continue
        if not any(x["key"] == key and x["range"] == item["range"] and x.get("section") == item.get("section") for x in resolved):
            resolved.append({**r, "key": key, "range": item["range"], "section": item.get("section")})
    if not resolved:
        return _fail("read", "\n".join(errors))

    parts: List[str] = []
    traces: List[str] = []
    budget = ctx.run.read_call_cap
    skipped: List[str] = []
    for entry in resolved:
        rng = entry["range"]
        if "attachment" in entry:
            # A reference file: text only, never written (attachments_and_web.md §1).
            att = entry["attachment"]
            paras = await ctx.attachments.paragraphs(att["id"])
            if entry.get("section"):
                # A section by its heading: "第三十章" and "第30章" are the same chapter.
                sec = find_attachment_range(att["sections"], entry["section"])
                if sec is None:
                    sample = ", ".join(f'"{s["title"]}"' for s in att["sections"][:6])
                    errors.append(f'{att["ref"]} "{att["name"]}" has no section matching "{entry["section"]}".'
                                  + (f" Its sections begin {sample}…; grep chapters=[\"{att['ref']}\"] for a heading." if sample else " It has no section headings; grep it instead."))
                    continue
                rng = {"from": sec["from"], "to": sec["to"]}
            start = rng["from"] if rng else 1
            if start > len(paras):
                errors.append(f'{att["ref"]} "{att["name"]}" has {len(paras)} paragraphs; there is no ¶{start}.')
                continue
            # Never the whole file: the turn's reads of attachments are capped (§1, user requirement).
            left = ATTACHMENT_RUN_READ_CAP - ctx.run.attachment_chars
            if left <= 0:
                errors.append(attachment_budget_note(att["ref"], ctx.run.attachment_chars))
                continue
            if budget <= 0:
                skipped.append(f'{att["ref"]}{f" ¶{start}" if rng else ""}')
                continue
            out = render_attachment_part(att, paras, start, rng["to"] if rng else None, min(ATTACHMENT_READ_CAP, budget, left))
            if out["last"] < start:
                # Not even its first paragraph fits in what the turn has left.
                errors.append(attachment_budget_note(att["ref"], ctx.run.attachment_chars))
                continue
            budget -= out["used"]
            ctx.run.attachment_chars += out["used"]
            parts.append(out["content"])
            traces.append(f'{att["ref"]} "{att["name"]}" ¶{start}–{out["last"]} ({out["used"] / 1000:.1f}k, attachment)')
            continue
        chapter = entry["chapter"]
        if user_edited(ctx, chapter["id"]):
            forget_chapter(ctx, chapter["id"])
        html = accepted_html(ctx, chapter["id"])
        paras = chapter_paragraphs(html)
        total_chars = sum(len(p["text"]) for p in paras)

        if fmt == "text" and not rng and chapter["id"] in ctx.run.in_context and chapter["id"] not in ctx.run.docs and ctx.run.step <= RECENT_STEPS:
            parts.append(f"=== {cite_chapter(chapter)} is already in your context in full (it is the active chapter or in REFERENCED CHAPTERS). ===")
            traces.append(f"{cite_chapter(chapter)} (already in context)")
            continue
        start = rng["from"] if rng else 1
        to = min(rng["to"] if rng and rng["to"] is not None else len(paras), len(paras))
        if start > len(paras):
            errors.append(f"{cite_chapter(chapter)} has {len(paras)} paragraphs; there is no ¶{start}.")
            continue
        key = f"{chapter['id']}|{fmt}|{start}-{to}|{hash_content(html)}"
        earlier = ctx.run.reads.get(key)
        if earlier is not None and ctx.run.step - earlier <= RECENT_STEPS:
            parts.append(f"=== {cite_chapter(chapter)} ¶{start}–¶{to} was already returned in step {earlier + 1} of this turn and has not changed since. ===")
            traces.append(f"{cite_chapter(chapter)} (repeat)")
            continue
        if budget <= 0:
            skipped.append(f"{cite_chapter(chapter)}{f' ¶{start}–{to}' if rng else ''}")
            continue

        cap = min(ctx.run.read_chapter_cap, budget)
        lines: List[str] = []
        used = 0
        last = start - 1
        for p in paras[start - 1:to]:
            line = ctx.images.preserve(p["html"]) if fmt == "html" else numbered_line(p)
            if lines and used + len(line) > cap:
                break
            lines.append(line)
            used += len(line)
            last = p["number"]
        budget -= used
        whole = start == 1 and last == len(paras)
        part_chars = sum(len(p["text"]) for p in paras[start - 1:last])
        span = "" if whole else f", ¶{start}–¶{last} of {len(paras)} ({part_chars} characters)"
        range_to = rng["to"] if rng and rng["to"] is not None else ""
        more = (f'\n[Stopped at ¶{last} to stay under {cap} characters. Continue with chapters=[{chapter["number"]}], paragraphs="{last + 1}-{range_to}", format="{fmt}".]'
                if last < to else "")
        stored = stored_content(ctx, chapter["id"])
        pending = render_pending_changes(pending_changes(stored))
        # A text read hides formatting; a whole rewrite of this chapter needs its HTML (a live run with character cards as lists).
        formatted = ("\n[This chapter has formatting a text read does not show (lists, emphasis, images, table markup…): to rewrite it whole, read it with format=\"html\" first; edit_paragraphs works from these ¶ numbers.]"
                     if fmt == "text" and not is_text_rewritable_html(html) else
                     "\n[Its [image] paragraphs are pictures: a rewrite may leave them out — they are put back where they stood — and must not write \"[image]\". "
                     "To see what a picture shows, call view_images with its ¶ numbers, when that tool is offered.]"
                     if fmt == "text" and not is_plain_chapter_html(html) else "")
        parts.append(f"=== {cite_chapter(chapter)} — {len(paras)} paragraphs, {total_chars} characters{span}, {fmt} ===\n" + "\n".join(lines) + more + (f"\n\n{pending}" if pending else "") + formatted)
        traces.append(f"{cite_chapter(chapter)}{'' if whole else f' ¶{start}–{last}'} ({used / 1000:.1f}k, {fmt})")

        ctx.run.reads[key] = ctx.run.step
        ctx.run.read_ids[chapter["id"]] = None
        if whole:
            # The whole current text, seen: enough to rewrite a plain chapter (§0.11).
            ctx.run.text_seen[chapter["id"]] = hash_content(html)
        if fmt == "html":
            ctx.run.html_shown.add(chapter["id"])
            ctx.run.known.setdefault(chapter["id"], stored)
    if skipped:
        parts.append(f"[Not returned — this call reached its {ctx.run.read_call_cap}-character limit: {', '.join(skipped)}. Ask for them in another call.]")
    if errors:
        parts.append("\n".join(errors))
    # A read that returned nothing (¶60 of a 55-paragraph chapter) names its error, not an empty list.
    trace = f"📖 read {', '.join(traces)}" if traces else f"⚠️ read: {(errors[0] if errors else 'nothing was read').splitlines()[0]}"
    return result(not errors, "\n\n".join(parts), trace, retryable=bool(errors) and not traces)


read_tool = Tool(
    name="read",
    aliases=["read_chapter", "analyze_book"],
    description=(
        "Read chapters of the book, or attachments. Find chapters in the CHAPTER INDEX and pass their numbers. "
        'Format "text" (default) returns numbered paragraphs ("¶12 …"), for reading content and consistency — an image is "[image]", on its own line or at the end of the paragraph that carries it (grep finds it by that word, and a replaced paragraph keeps its image); a table is one ¶, "[table]" followed by its rows as "| a | b |" lines; '
        '"html" returns the chapter\'s HTML without numbers, for SEARCH edits — not needed for edit_paragraphs, nor to rewrite a chapter of plain paragraphs whose whole text you have seen; '
        'its images are {{IMAGE_PLACEHOLDER_n}} tokens, and a token written into any chapter puts that picture there too (a copy — the original stays). '
        'Pass paragraphs (e.g. "40-60", or "81-" for the rest) to read only part of a chapter — after grep found a ¶ number, read around it instead of the whole chapter. '
        f'To look at several places at once, pass parts (up to {MAX_READ_PARTS}), e.g. [{{"chapter":"3","paragraphs":"10-16"}},{{"chapter":"8","paragraphs":"30-36"}}]: one call, one step. '
        "A long chapter comes back in parts, each ending at a whole paragraph, with the range to continue from. "
        "If no title tells you where something is, use grep. "
        'Attachments (A1, A2… in ATTACHMENTS) are read the same way: chapters=["A1"] with a paragraph range (¶ numbers, which grep reports; in a plain .txt a ¶ is a line), or with section (a heading such as "第三十章" — 第30章 is the same chapter — or a run, "第10–20章"). '
        "A turn reads at most 100,000 characters of attachments. "
        'More than fits in one read (a long part, or many chapters): you get the first part, where to continue, and what reading the rest would cost. Pass task="what you need from it" to have all of it read in batches outside the conversation and get notes back — with no chapters named, the whole book. '
        "That costs a model call per batch; past 200,000 input tokens it is not started until you ask the user with ask_user and call again with confirmed: true. "
        "To see what can be read and where, use list."),
    parameters={"type": "object", "properties": {
        "chapters": {"type": "array", "description": "Chapter numbers from the CHAPTER INDEX (or exact titles), or attachment references (A1).", "items": {"type": "string"}},
        "format": {"type": "string", "description": '"text" (default, numbered paragraphs) or "html" (for SEARCH edits).'},
        "paragraphs": {"type": "string", "description": 'Optional paragraph range, e.g. "40-60", "45", "81-" (to the end) or "-15" (the first 15), or several: "1,8,10-12". Default: the whole chapter.'},
        "section": {"type": "string", "description": 'Attachments only: a section by its heading, e.g. "第三十章" (第30章 is the same chapter), or a run, "第10–20章".'},
        "task": {"type": "string", "description": 'Only when you need more than one read returns: what the notes are for, e.g. "list every promise Mara makes and whether it is kept". When what you asked for fits, you get the text instead.'},
        "confirmed": {"type": "boolean", "description": "true only after the user agreed to a task-read past 200,000 input tokens."},
        "parts": {"type": "array", "description": "Instead of chapters/paragraphs: several places to read in one call, each a chapter and an optional paragraph range.",
                  "items": {"type": "object", "properties": {
                      "chapter": {"type": "string", "description": "A chapter number from the CHAPTER INDEX (or its exact title)."},
                      "paragraphs": {"type": "string", "description": "Optional range, as in paragraphs above."},
                      "section": {"type": "string", "description": "Attachments only: a section by its heading."}}, "required": ["chapter"]}},
    }},
    kind="read", parse=_read_parse, execute=_read_execute,
)

#: Kept for callers and tests that know the old name.
read_chapter_tool = read_tool


# ── grep ─────────────────────────────────────────────────────────────────────

def _compile_pattern(pattern: str):
    try:
        return re.compile(pattern, re.I), False
    except re.error:
        return re.compile(re.escape(pattern), re.I), True


#: A bound on one call's searching, not its size: the size is GREP_OUTPUT_CAP's.
MAX_GREP_PATTERNS = 50
#: Characters one grep result may carry. A result stays in the conversation and is sent again every step,
#: so its size is what needs a ceiling — not how many patterns produced it (2026-10-24: 15 exact
#: sentences, one match each, were refused by a 10-pattern cap though they came to two thousand characters).
GREP_OUTPUT_CAP = 20_000


def _grep_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    listed = [p for p in raw.get("patterns") if isinstance(p, str) and js_trim(p)] if raw and isinstance(raw.get("patterns"), list) else []
    single = raw.get("pattern") if raw and isinstance(raw.get("pattern"), str) else (raw.get("query") if raw and isinstance(raw.get("query"), str) else "")
    patterns = list(dict.fromkeys(listed if listed else ([single] if js_trim(single) else [])))
    if not patterns:
        return "the pattern was empty"
    # Problem: 15 patterns in one call (the model locating the passages it would expand) refused the whole
    #   call — nothing searched, a step spent, and the same 15 sent again as 9 + 8 (2026-10-24).
    # Fix: the size of the result is capped (GREP_OUTPUT_CAP), not the count; past MAX_GREP_PATTERNS the
    #   rest are named as not searched, to send next.
    extra = patterns[MAX_GREP_PATTERNS:]
    patterns = patterns[:MAX_GREP_PATTERNS]

    def num(v: Any, fallback: int, cap: int) -> int:
        return max(0, min(cap, int(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else fallback
    return {"patterns": patterns, "extra": extra, "refs": _chapter_refs(raw) if raw else [], "output": "chapters" if raw and raw.get("output") == "chapters" else "snippets",
            "context": num(raw.get("context") if raw else None, DEFAULT_CONTEXT, MAX_CONTEXT),
            "maxResults": max(1, num(raw.get("max_results") if raw else None, DEFAULT_SEARCH_RESULTS, MAX_SEARCH_RESULTS))}


def _searchable_chapters(ctx: ToolContext, chapters: List[Dict[str, Any]], book_now: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], List[Tuple[int, str]]]]:
    """Each chapter to search with its (¶ number, searchable text) pairs, read from `book_now`.

    Problem: a grep with P patterns parsed every chapter P times and listed the whole book once per
      chapter per pattern (a SQLite connection and a SELECT each on the server), all on the event loop:
      15 patterns over 60 chapters measured 900 parses and 902 listings, 1.2 s.
    Root cause: the search loop derived a chapter's paragraphs inside the per-pattern loop, through
      accepted_html, which lists the book to find one chapter.
    Fix: the paragraphs are derived once per call, from the one listing the call already made; every
      pattern searches the same prepared text.
    """
    stored: Dict[str, str] = {}
    for c in book_now:
        stored.setdefault(c["id"], c["content"])
    return [(chapter, [(para["number"], searchable_text(para))
                       for para in chapter_paragraphs(accepted_html_of(ctx, chapter["id"], stored.get(chapter["id"], "")))])
            for chapter in chapters]


def _search_pattern(pattern: str, scope: List[Tuple[Dict[str, Any], List[Tuple[int, str]]]], output: str, context: int, max_results: int, scoped: bool,
                    attached: Optional[List[Any]] = None) -> Dict[str, Any]:
    regex, literal = _compile_pattern(pattern)
    hits: List[str] = []
    per_chapter: List[str] = []
    total = 0
    for att, paras in attached or []:
        # A reference file named in `chapters` (attachments_and_web.md §1); never searched otherwise.
        label = f'{att["ref"]} "{att["name"]}"'
        count = 0
        for n, text in enumerate(paras, start=1):
            for m in regex.finditer(text):
                if not m.group(0):
                    continue
                count += 1
                if output == "snippets" and len(hits) < max_results:
                    start = max(0, m.start() - context)
                    end = min(len(text), m.end() + context)
                    hits.append(f'{label} ¶{n}: {"…" if start > 0 else ""}{re.sub(r"\s+", " ", text[start:end])}{"…" if end < len(text) else ""}')
        if count:
            per_chapter.append(f'{label} — {count} match{"" if count == 1 else "es"}')
            total += count
    for chapter, paragraphs in scope:
        count = 0
        for number, text in paragraphs:
            for m in regex.finditer(text):
                if not m.group(0):
                    continue
                count += 1
                if output == "snippets" and len(hits) < max_results:
                    start = max(0, m.start() - context)
                    end = min(len(text), m.end() + context)
                    snippet = re.sub(r"\s+", " ", text[start:end])
                    hits.append(f'#{chapter["number"]} "{chapter["title"]}" ¶{number}: {"…" if start > 0 else ""}{snippet}{"…" if end < len(text) else ""}')
        title_hit = any(m.group(0) for m in regex.finditer(chapter["title"]))
        if count == 0 and title_hit:
            if output == "snippets" and len(hits) < max_results:
                hits.append(f'#{chapter["number"]} "{chapter["title"]}" (title matches)')
            per_chapter.append(f'#{chapter["number"]} "{chapter["title"]}" — title matches')
            total += 1
        elif count > 0:
            per_chapter.append(f'#{chapter["number"]} "{chapter["title"]}" — {count} match{"" if count == 1 else "es"}')
            total += count
    # "2 match(es) in 2 chapter(s) in 2 chapter(s)" read as a stutter: the scope is
    # said as what was searched, "in 2 of the 3 chapter(s) searched".
    searched = len(scope) + len(attached or [])
    scope_note = f" in the {searched} chapter(s) searched" if scoped else ""
    literal_note = " (not a valid regular expression; searched as plain text)" if literal else ""
    if total == 0:
        head = f"No matches for /{pattern}/{scope_note}{literal_note}."
    else:
        where = f"in {len(per_chapter)} of the {searched} chapter(s) searched" if scoped else f"in {len(per_chapter)} chapter(s)"
        head = f"{total} match(es) {where}{literal_note}" + (f"; showing the first {len(hits)}" if output == "snippets" and total > len(hits) else "") + ":"
    return {"pattern": pattern, "head": head, "lines": per_chapter if output == "chapters" else hits, "total": total, "chapterCount": len(per_chapter)}


async def _grep_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    patterns, refs, output, context, max_results = args["patterns"], args["refs"], args["output"], args["context"], args["maxResults"]
    all_chapters = ctx.document.chapters()
    scope = [{**c, "number": i + 1} for i, c in enumerate(all_chapters)]
    attachments_scope: List[Dict[str, Any]] = []
    if refs:
        picked: List[Dict[str, Any]] = []
        known = attachment_list(ctx)
        for ref in refs:
            r = resolve_ref(ref, all_chapters, known, ctx)
            if "error" in r:
                return _fail("grep", r["error"])
            if "attachment" in r:
                if not any(a["id"] == r["attachment"]["id"] for a in attachments_scope):
                    attachments_scope.append(r["attachment"])
            elif not any(c["id"] == r["chapter"]["id"] for c in picked):
                picked.append(scope[r["chapter"]["number"] - 1])
        scope = picked
    attached = [(a, await ctx.attachments.paragraphs(a["id"])) for a in attachments_scope]
    # Listed again: reading the attachments may have waited, and the text searched is the book's as it is now.
    prepared = _searchable_chapters(ctx, scope, ctx.document.chapters())
    results = [_search_pattern(p, prepared, output, context, max_results, bool(refs), attached) for p in patterns]

    skipped: List[str] = []
    extra = args.get("extra") or []
    if extra:
        skipped.append(f"Not searched — a call searches at most {MAX_GREP_PATTERNS} patterns, so these {len(extra)} were left out; "
                       f"send them in the next call: {', '.join('/' + x + '/' for x in extra)}")
    labels = [f"#{c['number']}" for c in scope] + [a["ref"] for a, _ in attached]
    where = "in the whole book" if not refs else (f"in {', '.join(labels)}" if len(labels) <= 4 else f"in {len(labels)} chapters")
    left_over = f" · {len(extra)} patterns left for the next call" if extra else ""
    if len(results) == 1:
        r = results[0]
        across = f" in {r['chapterCount']} chapter(s)" if r["chapterCount"] > 1 or (not refs and r["chapterCount"]) else ""
        lines, cut = _fit_lines(r["lines"], GREP_OUTPUT_CAP - len(r["head"]))
        return result(True, "\n".join([r["head"], *lines, *cut, *skipped]),
                      f"🔎 grep /{r['pattern']}/ {where} → {r['total']} match{'' if r['total'] == 1 else 'es'}{across}" + left_over)
    blocks: List[str] = []
    shown: List[Dict[str, Any]] = []
    used = 0
    for r in results:
        head = f"=== /{r['pattern']}/ ===\n{r['head']}"
        block = "\n".join([head, *r["lines"]])
        if used + len(block) > GREP_OUTPUT_CAP:
            if blocks:
                break
            lines, cut = _fit_lines(r["lines"], GREP_OUTPUT_CAP - len(head))
            block = "\n".join([head, *lines, *cut])
        blocks.append(block)
        shown.append(r)
        used += len(block) + 2
    left = [r["pattern"] for r in results[len(shown):]]
    if left:
        skipped.append(f"Not shown — this call's results reached {GREP_OUTPUT_CAP:,} characters, so these {len(left)} were left out; "
                       f"send them in the next call: {', '.join('/' + x + '/' for x in left)}")
    total = sum(r["total"] for r in shown)
    content = "\n\n".join(blocks + skipped)
    each = ", ".join("/" + r["pattern"] + "/ " + str(r["total"]) for r in shown)
    over = f" · {len(left)} not shown (size limit)" if left else ""
    return result(True, content, f"🔎 grep {len(shown)} patterns {where} → {each} ({total} in all)" + left_over + over)


def _fit_lines(lines: List[str], room: int) -> Tuple[List[str], List[str]]:
    """As many snippet lines as fit in `room` characters, and a note for the rest."""
    kept: List[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        kept.append(line)
        used += len(line) + 1
    rest = len(lines) - len(kept)
    note = [f"… {rest} more snippet(s) not shown: the result is capped at {GREP_OUTPUT_CAP:,} characters. "
            "Narrow it with chapters, a lower max_results, output=\"chapters\" or a more specific pattern."] if rest else []
    return kept, note


grep_tool = Tool(
    name="grep",
    description=(
        "Search the book like grep: a regular expression (case-insensitive) over every chapter's text, or only the chapters you name. "
        'Use it to locate where a name, phrase, object or event appears before reading — e.g. "阿青|阿红", "第[一二三]次", "outline". '
        f"To check several things at once, pass patterns (up to {MAX_GREP_PATTERNS}): each is searched and reported on its own — one call, one step; one result carries at most {GREP_OUTPUT_CAP:,} characters, and what does not fit is named for the next call. "
        'output "snippets" (default) returns each match with its chapter number, paragraph number (¶) and surrounding text — read around it with read paragraphs="…", or change it with edit_paragraphs; output "chapters" returns only the chapters that match, with counts. '
        'Chapter titles are searched too. An attachment (A1…) is searched only when named in chapters.'),
    parameters={"type": "object", "properties": {
        "pattern": {"type": "string", "description": "A JavaScript regular expression, matched case-insensitively. Plain words work as they are."},
        "patterns": {"type": "array", "description": f"Instead of pattern: up to {MAX_GREP_PATTERNS} expressions, each searched and reported separately.", "items": {"type": "string"}},
        "chapters": {"type": "array", "description": "Optional: limit the search to these chapters (numbers from the CHAPTER INDEX, or titles), or search attachments (A1).", "items": {"type": "string"}},
        "output": {"type": "string", "description": '"snippets" (default) or "chapters".'},
        "context": {"type": "integer", "description": f"Characters of text on each side of a match in snippets. Default {DEFAULT_CONTEXT}, at most {MAX_CONTEXT}."},
        "max_results": {"type": "integer", "description": f"Snippets to return per pattern. Default {DEFAULT_SEARCH_RESULTS}, at most {MAX_SEARCH_RESULTS}."},
    }},
    kind="read", parse=_grep_parse, execute=_grep_execute,
)


# ── list ─────────────────────────────────────────────────────────────────────

def _list_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    raw = raw or {}
    rng = _parse_range(raw.get("paragraphs"))
    if isinstance(rng, str):
        return rng
    source = raw.get("source") if raw.get("source") is not None else raw.get("chapter")
    section = js_trim(raw["section"]) if isinstance(raw.get("section"), str) and js_trim(raw["section"]) else None
    start = raw.get("from")
    start = max(1, int(start)) if isinstance(start, (int, float)) and not isinstance(start, bool) else 1
    out: Dict[str, Any] = {"range": rng, "from": start}
    if source is not None and source != "":
        out["source"] = source
    if section:
        out["section"] = section
    return out


async def _list_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    """The list tool (read_and_list.md §3)."""
    if "source" in args:
        r = resolve_ref(args["source"], ctx.document.chapters(), attachment_list(ctx), ctx)
        if "error" in r:
            return _fail("list", r["error"])
        if "attachment" in r:
            att = r["attachment"]
            sections = att["sections"]
            extra = ""
            rng, section = args.get("range"), args.get("section")
            if rng:
                to = rng["to"] if rng.get("to") is not None else att["paragraphs"]
                sections = [s for s in sections if s["to"] >= rng["from"] and s["from"] <= to]
                extra = f' paragraphs="{rng["from"]}-{rng["to"] if rng.get("to") is not None else ""}"'
            elif section:
                span = find_attachment_range(att["sections"], section)
                if span is None:
                    return _fail("list", f'{att["ref"]} has no section matching "{section}".')
                sections = [s for s in sections if s["to"] >= span["from"] and s["from"] <= span["to"]]
                extra = f' section="{section}"'
            first = min(args["from"], max(1, len(sections)))
            last = min(len(sections), first - 1 + LIST_SECTION_LINES)
            return result(True, render_section_list(att, sections, args["from"], LIST_SECTION_LINES, extra),
                          f"📚 list {att['ref']} sections {first}–{last} of {len(sections)}" if sections else f"📚 list {att['ref']} (no sections)")
        chapter = r["chapter"]
        paras = chapter_paragraphs(accepted_html(ctx, chapter["id"]))
        heads = [p for p in paras if p["kind"] == "heading"]
        content = (f"=== {cite_chapter(chapter)} — {len(paras)} paragraphs ===\n" + "\n".join(f"¶{p['number']} # {p['text']}" for p in heads)
                   if heads else f"{cite_chapter(chapter)} has no headings: {len(paras)} paragraphs. Read a range by ¶, or grep it.")
        return result(True, content, f"📚 list {cite_chapter(chapter)} headings")
    lines = []
    for i, c in enumerate(ctx.document.chapters()):
        html = accepted_html_of(ctx, c["id"], c["content"])
        chars = len(html_to_plain_text(html))
        paras = len(chapter_paragraphs(html))
        marks = [m for m in [
            "open in the editor" if c["id"] == ctx.document.open_id() else "",
            "created this turn" if c["id"] in ctx.run.created else "",
            "changed this turn" if c["id"] in ctx.run.touched else "",
        ] if m]
        lines.append(f'#{i + 1} "{c["title"]}" ({paras} paragraphs, {chars} chars{"; " + "; ".join(marks) if marks else ""})')
    listing = "\n".join(lines)
    notes: List[str] = []
    if ctx.run.last_list == listing:
        notes.append("This is identical to your previous list result: nothing has changed since then.")
    if ctx.run.start_outline is not None and ctx.run.start_outline == chapter_outline(ctx.document.chapters()):
        write = '<canvas new_chapter="its title">…</canvas>' if ctx.run.write_protocol == "markup" else "update_document with new_chapter"
        notes.append("No chapter has been added, removed or renamed in this turn: this is the CHAPTER INDEX of your request, with sizes. "
                     f"Listing changes nothing in the book. A new chapter appears here only after you write it, with {write}.")
    ctx.run.last_list = listing
    atts = attachment_list(ctx)
    files = ("" if not atts else "\n\nATTACHMENTS (read them like chapters; list source=\"A1\" shows a file's sections):\n"
             + "\n".join(f'{a["ref"]} "{a["name"]}" — {a["chars"]} characters, {a["paragraphs"]} paragraphs, {len(a["sections"])} sections' for a in atts))
    content = (f"{listing}\n\n" + "\n".join(notes) if notes else listing) + files
    return result(True, content, f"📚 list chapters and {len(atts)} attachment{'' if len(atts) == 1 else 's'}" if atts else "📚 list chapters")


list_tool = Tool(
    name="list",
    aliases=["list_chapters"],
    description=("What can be read, and where. With no arguments: every chapter with its number and size, then each attachment (A1…) with its size and number of sections. "
                 "The CHAPTER INDEX and ATTACHMENTS in the request already have this as of the start of the turn; call it when chapters were added, removed or renamed during the turn, or when you need sizes. "
                 f'source="A1": that attachment\'s sections, each with its ¶ span ({LIST_SECTION_LINES} per call, continue with from=), to read one by those numbers next; narrow it with section="第10–20章" or paragraphs. '
                 'source="3": a chapter\'s headings with their ¶ numbers. '
                 "It changes nothing in the book: a new chapter is added by writing it (new_chapter)."),
    parameters={"type": "object", "properties": {
        "source": {"type": "string", "description": "Optional: an attachment (A1) or a chapter (its number) to list the parts of."},
        "section": {"type": "string", "description": 'With an attachment: only the sections in this run, e.g. "第10–20章".'},
        "paragraphs": {"type": "string", "description": 'With an attachment: only the sections overlapping this ¶ range, e.g. "400-900".'},
        "from": {"type": "integer", "description": "With an attachment: the section number to start from (to continue a long list)."},
    }},
    kind="read", parse=_list_parse, execute=_list_execute,
)


# ── open_chapter ─────────────────────────────────────────────────────────────

async def _open_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    target = resolve_as_numbered(args["chapter"], ctx, ctx.document.chapters())
    if isinstance(target, str):
        return _fail("open_chapter", target)
    if ctx.selection.range() is not None and not ctx.run.selection_applied and target["id"] != ctx.document.open_id():
        return result(False, "The user has text selected in the open chapter; finish with the selection before showing another chapter.",
                      f"open {cite_chapter(target)}: refused (selection pending)", retryable=False)
    if target["id"] == ctx.document.open_id():
        return result(True, f"{cite_chapter(target)} is already open.", f"📂 {cite_chapter(target)} already open")
    if ctx.document.user_moved():
        return result(True, f"{cite_chapter(target)} was NOT opened: the user is working in another chapter. Tell them it is #{target['number']} in the chapter list. Writing and reading it need no opening.",
                      f"📂 left {cite_chapter(target)} for the user to open")
    ctx.document.open(target["id"])
    return result(True, f"{cite_chapter(target)} is now open in the editor for the user to see. To rewrite it whole, write it now: {_full_write(ctx, target['number'])}."
                  + ("" if target["id"] in ctx.run.html_shown else ' Only edits to parts of it need its HTML first (read, format "html").'),
                  f"📂 open {cite_chapter(target)}")


open_chapter_tool = Tool(
    name="open_chapter",
    description="ONLY to show a chapter to the user, when they ask to see it. Never call it to prepare a write or a read: every write names its chapter directly (`chapter`), and read reads any chapter. Opening a chapter changes nothing you can write or read.",
    parameters={"type": "object", "properties": {"chapter": {"type": "string", "description": "Its number in the CHAPTER INDEX, or its exact title."}}, "required": ["chapter"]},
    kind="navigate", parse=lambda raw: {"chapter": raw["chapter"]} if raw and raw.get("chapter") is not None else "no chapter was named",
    execute=_open_execute,
)


# ── delete_chapter ───────────────────────────────────────────────────────────

def _deletion_entry(target: Dict[str, Any], content: str) -> Dict[str, Any]:
    chars = len(html_to_plain_text(content))
    return {"documentId": target["id"], "title": target["title"], "number": target["number"],
            "chars": chars, "contentHash": hash_content(content)}


def _deletion_question(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One Delete / Keep question for every chapter with text this reply deletes.

    Problem: a turn that merged chapters deleted several of them in one reply; each chapter with text
      was its own question, one question is asked at a time, so the second was refused and the user
      pressed Delete once per chapter, a turn each.
    Fix: the chapters a reply deletes are asked about together, in one question, and one Delete
      deletes them all. The first chapter's fields stay at the top (a question stored before this
      change has only those); `chapters` lists every one.
    """
    first = entries[0]
    if len(entries) == 1:
        text = f'Delete #{first["number"]} "{first["title"]}" ({first["chars"]:,} characters)?'
    else:
        listed = ", ".join(f'#{e["number"]} "{e["title"]}"' for e in entries)
        text = f"Delete these {len(entries)} chapters: {listed}?"
    confirm = {"action": "delete_chapter", **first}
    if len(entries) > 1:
        confirm["chapters"] = entries
    return {"question": text, "options": [], "confirm": confirm}


def _deletion_entries(confirm: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The chapters a deletion question asks about (one, in a question with no `chapters`)."""
    return list(confirm.get("chapters") or [{k: v for k, v in confirm.items() if k != "action"}])


def _ask_to_delete(ctx: ToolContext, targets: List[Tuple[Dict[str, Any], str]]) -> Dict[str, Any]:
    """Chapters with text go only on the user's confirmation, all of a reply's in one question."""
    pending = ctx.run.question
    asking_deletion = bool(pending and (pending.get("confirm") or {}).get("action") == "delete_chapter")
    if pending and not asking_deletion:
        names = ", ".join(cite_chapter(t) for t, _ in targets)
        return result(False, f"{names} was not deleted: the user is already being asked something this turn, and one question is asked at a time. Ask about this deletion after their answer.",
                      f"🗑 delete {names} not asked — a question is already pending", retryable=False)
    entries = _deletion_entries(pending["confirm"]) if asking_deletion else []
    known = {e["documentId"] for e in entries}
    entries += [_deletion_entry(t, content) for t, content in targets if t["id"] not in known]
    # Numbers as the book stands now: a call between two asks may have deleted an empty chapter
    # ahead of one asked about earlier, which then shows (and sorts) by a number it no longer has.
    position = {c["id"]: i + 1 for i, c in enumerate(ctx.document.chapters())}
    entries = sorted(({**e, "number": position.get(e["documentId"], e["number"])} for e in entries), key=lambda e: e["number"])
    ctx.run.question = _deletion_question(entries)
    names = ", ".join(cite_chapter(t) for t, _ in targets)
    together = (f" It is asked together with the other {len(entries) - len(targets)} chapter(s) this reply deletes: one Delete / Keep for all {len(entries)}."
                if len(entries) > len(targets) else "")
    return result(True, f"{names} {'has' if len(targets) == 1 else 'have'} text, so the user is asked to confirm: they see Delete / Keep buttons, and this turn ends here.{together} "
                  "If they press Delete, the chapters are deleted before their answer reaches you and the chapters after them move up; otherwise they stay.",
                  f"🗑 asked to delete {names}")


def _moved_up_note(number: int, total_before: int) -> str:
    after = total_before - number
    return (f" The {after} chapter(s) after it moved up by one: #{number + 1} is now #{number}, and so on. The CHAPTER INDEX in your request still shows the old numbers."
            if after > 0 else "")


async def _settle_one(ctx: ToolContext, entry: Dict[str, Any], confirmed: bool) -> Tuple[str, Optional[int]]:
    """One chapter of a confirmed deletion: what happened, and its number if it was deleted."""
    chapters = ctx.document.chapters()
    index = next((i for i, c in enumerate(chapters) if c["id"] == entry["documentId"]), -1)
    cited = f'"{entry["title"]}"'
    if index == -1:
        return f"{cited} is no longer in the book.", None
    current = {**chapters[index], "number": index + 1}
    if not confirmed:
        return f"{cite_chapter(current)} was not deleted.", None
    now = next((c for c in ctx.document.chapters() if c["id"] == current["id"]), None)
    if not now or hash_content(now["content"]) != entry["contentHash"]:
        return f"{cite_chapter(current)} was NOT deleted: it changed after the question was asked. Ask again if it should still go.", None
    if len(chapters) <= 1 or (current["id"] == ctx.document.start_id and ctx.selection.original_text()):
        return f"{cite_chapter(current)} was not deleted.", None
    remove_chapter(ctx, current["id"])
    return f"{cite_chapter(current)} was deleted, as the user confirmed.", current["number"]


async def settle_deletion(ctx: ToolContext, confirm: Dict[str, Any], confirmed: bool) -> str:
    """The answer to a deletion question, for the model: each chapter deleted (Delete pressed, text unchanged since asked) or why not."""
    entries = _deletion_entries(confirm)
    total_before = len(ctx.document.chapters())
    # Last chapter first, so each one's number is still the one the model knows when it goes.
    settled = [(entry, *await _settle_one(ctx, entry, confirmed)) for entry in sorted(entries, key=lambda e: -int(e.get("number") or 0))]
    settled.reverse()
    deleted = [number for _, _, number in settled if number is not None]
    lines = [line for _, line, _ in settled]
    if len(deleted) == 1:
        at = next(i for i, (_, _, number) in enumerate(settled) if number is not None)
        lines[at] += _moved_up_note(deleted[0], total_before)
    elif deleted:
        lines.append(f"{len(deleted)} chapters were deleted, and the chapters after each moved up. The CHAPTER INDEX in your request still shows the old numbers.")
    return " ".join(lines)


async def _delete_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    chapters = ctx.document.chapters()
    targets: List[Dict[str, Any]] = []
    for ref in args["chapters"]:
        target = resolve_as_numbered(ref, ctx, chapters)
        if isinstance(target, str):
            return _fail("delete_chapter", target)
        if all(t["id"] != target["id"] for t in targets):
            targets.append(target)
    names = ", ".join(cite_chapter(t) for t in targets)

    def refuse(content: str, why: str) -> Dict[str, Any]:
        return result(False, content, f"🗑 delete {names} refused — {why}", retryable=False)
    if len(targets) >= len(chapters):
        return refuse("That is every chapter of the book; a book keeps at least one." if len(targets) > 1 else "It is the only chapter of the book.",
                      "every chapter" if len(targets) > 1 else "the only chapter")
    # The start chapter is asked about like any other (the deletion lands at the answer,
    # settle_deletion); only a selection turn's chapter is off limits.
    start = next((t for t in targets if t["id"] == ctx.document.start_id), None)
    if start and ctx.selection.original_text():
        return refuse(f"{cite_chapter(start)} holds the selection this turn rewrites; it cannot be deleted during the turn.", "it holds the selection")
    ask: List[Tuple[Dict[str, Any], str]] = []
    now_gone: List[Dict[str, Any]] = []
    for target in targets:
        if target["id"] == ctx.document.start_id:
            ask.append((target, stored_content(ctx, target["id"])))
            continue
        own = target["id"] in ctx.run.created and not user_edited(ctx, target["id"])
        if not own:
            now = next((c for c in ctx.document.chapters() if c["id"] == target["id"]), None)
            if not now:
                return refuse(f"{cite_chapter(target)} could not be loaded, so it is not known to be empty. Nothing was deleted.", "not loaded")
            if not is_blank_content(now["content"]):
                ask.append((target, now["content"]))
                continue
        now_gone.append(target)
    # Empty and own chapters go now, last first so the numbers above stay right.
    for target in sorted(now_gone, key=lambda t: -t["number"]):
        remove_chapter(ctx, target["id"])
    parts: List[str] = []
    if now_gone:
        parts.append("Deleted " + ", ".join(cite_chapter(t) for t in now_gone) + "."
                     + (_moved_up_note(now_gone[0]["number"], len(chapters)) if len(now_gone) == 1 else
                        " The chapters after them moved up; the CHAPTER INDEX in your request still shows the old numbers."))
    if ask:
        # Ask with the numbers the chapters have now, after the ones deleted above.
        current = ctx.document.chapters()
        renumbered = [({**t, "number": next((i + 1 for i, c in enumerate(current) if c["id"] == t["id"]), t["number"])}, content) for t, content in ask]
        asked = _ask_to_delete(ctx, renumbered)
        if not parts:
            return asked
        return result(asked["ok"], " ".join([*parts, asked["content"]]), f"🗑 deleted {', '.join(cite_chapter(t) for t in now_gone)}; {asked['trace'].removeprefix('🗑 ')}")
    return result(True, parts[0], f"🗑 deleted {names}")


def _delete_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if not raw:
        return "no chapter was named"
    many = raw.get("chapters")
    refs = [c for c in many if c is not None and js_trim(str(c))] if isinstance(many, list) else []
    if raw.get("chapter") is not None and js_trim(str(raw["chapter"])):
        refs.insert(0, raw["chapter"])
    return {"chapters": refs} if refs else "no chapter was named"


delete_chapter_tool = Tool(
    name="delete_chapter",
    description=("Delete chapters — one (chapter) or several at once (chapters). One you created in this turn, or an empty one, is deleted at once. A chapter with text is deleted only if the user confirms: "
                 "every chapter with text this reply deletes is put to them in ONE question with Delete / Keep buttons, the turn ends there, and their answer tells you what happened — do not also ask with ask_user, and never empty a chapter to get around this. "
                 "Deleting renumbers the chapters after it. It runs after every other call of the same reply, so number those calls from the CHAPTER INDEX as you see it."),
    parameters={"type": "object", "properties": {
        "chapter": {"type": "string", "description": "Its number in the CHAPTER INDEX, or its exact title."},
        "chapters": {"type": "array", "items": {"type": "string"}, "description": "Instead of chapter: several chapters to delete together (numbers from the CHAPTER INDEX, or titles)."},
    }, "required": []},
    kind="write", run_last=True, renumbers=True, parse=_delete_parse,
    execute=_delete_execute,
)

BOOK_TOOLS = [read_tool, grep_tool, list_tool, open_chapter_tool, delete_chapter_tool, rename_chapter_tool]
