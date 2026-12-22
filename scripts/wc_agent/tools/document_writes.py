"""The write tools: update_document, edit_document, replace_selection,
edit_paragraphs, replace_text and rename_chapter, over the server's document
port (formerly src/agent/tools/documentWrites.ts, the name agentic_chat_loop.md uses).
The chapter state they share is in chapter_state.

There is no editor here: a selection rewrite is always placed by its text in
the stored chapter, and edits beside a selection read the stored chapter.
"""
import asyncio
import math
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from wc_text.chapters import cite_chapter
from wc_text.context_ledger import hash_content
from wc_text.diff import diff_html, strip_diff_markup
from wc_text.diff_resolution import resolve_diff_markup_in_html
from wc_text.document_tools import DOCUMENT_TOOLS
from wc_text.edit_hints import nearest_hint
from wc_text.image_preservation import reinsert_missing_images
from wc_text.jsstr import js_trim
from wc_text.llm_context import html_to_plain_text
from wc_text.text_replace import nearest_text_in, replace_in_html_text
from wc_text.paragraphs import (anchor_matches, apply_paragraph_edits, chapter_chars, is_text_rewritable_html, numbered_paragraph_spans, rewrite_loss,
                                rewrite_loss_note, strip_image_marker_paragraphs)
from wc_text.text import (apply_edit_blocks, apply_edit_blocks_locally, close_unclosed_elements, is_balanced_html, is_blank_content,
                          strip_blank_paragraphs, strip_incomplete_end_tag, trim_incomplete_html_tail, validate_canvas_replacement)
from wc_text.title_sync import content_with_renamed_heading, heading_under_review, leading_h1_text, reviewed_h1_text
from wc_text.tool_call_stream import partial_string_argument

from ..registry import Tool
from ..types import ToolContext, result
from .chapter_state import (Target, applies_directly, commit_doc, commit_html, commit_local, doc_state, edited_meanwhile, forget_chapter,
                            is_new_chapter_ref, open_for_writing, open_if_created, preview_rewrite, remove_chapter, resolve_target, review_phrase,
                            seen_enough_to_rewrite, similar_chapters, snapshot_once, stored_content, title_key, touch, user_edited)
from .selection_anchor import anchor_at, find_placement, record_placement
from .plan import PLAN_DONE_PARAMETER, plan_done_arg, with_plan_done


def _schema_of(name: str) -> Dict[str, Any]:
    tool = next(t for t in DOCUMENT_TOOLS if t["name"] == name)
    # Every write may finish plan items (agentic_chat_loop.md §0.11).
    params = {**tool["parameters"], "properties": {**tool["parameters"]["properties"], "plan_done": PLAN_DONE_PARAMETER}}
    return {"name": tool["name"], "description": tool["description"], "parameters": params}


def _beside_cut_off(tool: str, call: Dict[str, Any], target: Target) -> Optional[Dict[str, Any]]:
    """A write to the selection's chapter that came in the same reply as a cut-off selection rewrite
    (`besideCutOff`, wc_text/invocations.py) is held back with it: it was written to go with the
    whole rewrite. Writes to other chapters in that reply are applied as usual."""
    if not call.get("besideCutOff") or not target["isStart"]:
        return None
    return result(False, f"Not applied: this {tool} for {cite_chapter(target)} came in the same reply as the selection rewrite that was cut off. "
                         "Send it again together with the whole selection rewrite.",
                  f"⚠️ {tool} beside the cut-off selection rewrite — not applied", retryable=False)


def _unseen(target: Target) -> Dict[str, Any]:
    return result(False,
                  f"You have not seen the current HTML of {cite_chapter(target)} in this turn, so SEARCH text cannot be copied from it. "
                  f"Call read with chapters=[{target['number']}] and format=\"html\" first.",
                  f"⛔ edit of {cite_chapter(target)} refused — not read yet", retryable=True)


_SCALAR_RE_TEMPLATE = r'"{key}"\s*:\s*(?:"((?:[^"\\]|\\.)*)"|(-?\d+)\s*[,}}])'


def _complete_scalar_argument(text: str, key: str) -> Optional[Union[str, int]]:
    import json
    m = re.search(_SCALAR_RE_TEMPLATE.format(key=re.escape(key)), text)
    if not m:
        return None
    if m.group(1) is not None:
        try:
            return json.loads(f'"{m.group(1)}"')
        except ValueError:
            return None
    return int(m.group(2))


def _chapter_arg(raw: Optional[Dict[str, Any]]) -> Any:
    return raw.get("chapter") if raw else None


def _rewrite_target(raw: Optional[Dict[str, Any]]) -> Any:
    if raw and isinstance(raw.get("new_chapter"), str) and js_trim(raw["new_chapter"]):
        return {"create": js_trim(raw["new_chapter"])}
    return _chapter_arg(raw)


def _html_arg(raw: Optional[Dict[str, Any]]) -> str:
    return raw["html"] if raw and isinstance(raw.get("html"), str) else ""


# ── update_document ──────────────────────────────────────────────────────────

def _update_preview(text: str, ctx: ToolContext) -> bool:
    """Paint the call's partial rewrite; False while the arguments have not opened a non-empty html string yet."""
    partial = partial_string_argument(text, "html")
    if not partial:
        return False
    html_at = text.find('"html"')

    def before(key: str) -> bool:
        at = text.find(f'"{key}"')
        return at != -1 and at < html_at

    created = _complete_scalar_argument(text, "new_chapter") if before("new_chapter") else None
    if isinstance(created, str) and js_trim(created):
        ref: Any = {"create": js_trim(created)}
    else:
        ref = _complete_scalar_argument(text, "chapter") if before("chapter") else None
    preview_rewrite(ctx, ref, trim_incomplete_html_tail(partial))
    return True


async def _update_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    out = await _update_write(args, ctx, call)
    plan_done = list(args.get("planDone") or [])
    extra_plan = out.pop("_heldPlanDone", None) or []
    for item in extra_plan:
        if item not in plan_done:
            plan_done.append(item)
    return with_plan_done(ctx, out, plan_done)


_MISSING_CHAPTER = ("There is no chapter #", "No chapter is titled ")


def _hold_missing(ctx: ToolContext, chapter: Any, html: str, refusal: str, closed: bool) -> Optional[Dict[str, Any]]:
    """Keep a whole rewrite written for a chapter that does not exist (backend_authority.md §6.2).

    Problem: a model that wrote a whole chapter under a number or title the
      book does not have (#7 of 6, a title it misremembered) lost all of it to
      the refusal, and wrote it again — thousands of tokens for one wrong name.
    Fix: the text is kept on the run; the model is told so, and confirms where
      it goes with an empty-html update_document — new_chapter="title" for a
      new chapter, or a chapter's number — which writes the kept text there.
    """
    if is_new_chapter_ref(chapter) or not closed or not js_trim(html) or not refusal.startswith(_MISSING_CHAPTER):
        return None
    ctx.run.held_text = {"ref": str(chapter), "html": html}
    chars = chapter_chars(html)
    return result(False,
                  f"{refusal.splitlines()[0]} Your text ({chars} characters) is KEPT — do not send it again. "
                  'To put it in a new chapter, call update_document with new_chapter="<its title>" and html=""; '
                  'to put it in an existing chapter, call update_document with chapter="<its number>" and html="". The kept text is written there.',
                  f'📥 kept {chars} chars written for missing chapter "{chapter}"', retryable=True)


async def _update_write(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    html, chapter, arguments_lost = args["html"], args["chapter"], args["argumentsLost"]
    confirm = bool(args.get("confirm"))
    plan_done = list(args.get("planDone") or [])
    target = resolve_target(chapter, ctx)
    if isinstance(target, str):
        held = _hold_missing(ctx, chapter, html, target, not arguments_lost and call.get("unclosed") is not True)
        return held or result(False, target, f"⚠️ rewrite: {target.splitlines()[0]}", retryable=True)
    held_back = _beside_cut_off("rewrite", call, target)
    if held_back:
        return held_back
    kept = (
        ctx.run.held_text
        if not js_trim(html) and not arguments_lost and not confirm
        else None
    )
    if kept:
        # The confirmation of §6.2: the text written for the missing chapter goes here.
        out = await _update_body(kept["html"], chapter, False, ctx, call, target, confirm=confirm, plan_done=plan_done, from_held=True)
        if out["ok"]:
            ctx.run.held_text = None
        return out
    return await _update_body(html, chapter, arguments_lost, ctx, call, target, confirm=confirm, plan_done=plan_done)


async def _update_body(html: str, chapter: Any, arguments_lost: bool, ctx: ToolContext, call: Dict[str, Any], target: Target,
                       confirm: bool = False, plan_done: Optional[List[str]] = None, from_held: bool = False) -> Dict[str, Any]:
    ctx.ui.progress(None)
    if ctx.document.open_id() != target["id"]:
        ctx.editor.discard_preview()

    def body() -> Dict[str, Any]:
        if user_edited(ctx, target["id"]):
            return edited_meanwhile(ctx, target)
        closed = not arguments_lost and call.get("unclosed") is not True
        if target["isStart"] and ctx.run.selection_attempted:
            return result(False, f"{cite_chapter(target)} has a selection rewrite in this turn; a full rewrite would overwrite it.",
                          "⚠️ rewrite skipped: it would overwrite the selection rewrite", retryable=False)

        pending = ctx.run.pending_rewrites.get(target["id"])
        held_plan_done: List[str] = []
        confirmed_held = False
        is_new_ref = is_new_chapter_ref(chapter)

        if not arguments_lost and not js_trim(html):
            if pending is not None and confirm:
                st = doc_state(ctx, target)
                if hash_content(st.html) != pending["contentHash"]:
                    ctx.run.pending_rewrites.pop(target["id"], None)
                    ctx.run.rewrite_loss_warned.discard(target["id"])
                    ctx.editor.discard_preview()
                    return result(
                        False,
                        f"The held rewrite of {cite_chapter(target)} was NOT applied because the chapter changed after it was held. Read it again if you still want to rewrite it.",
                        f"⚠️ held rewrite of {cite_chapter(target)} expired (chapter changed)",
                        retryable=True,
                    )
                ctx.run.pending_rewrites.pop(target["id"], None)
                if pending.get("fromHeld"):
                    ctx.run.held_text = None
                candidate = pending["candidate"]
                is_new_ref = bool(pending.get("isNewChapterRef")) or is_new_ref
                held_plan_done = list(pending.get("planDone") or [])
                confirmed_held = True
            elif confirm:
                ctx.editor.discard_preview()
                return result(
                    False,
                    f"There is no held rewrite waiting for confirmation on {cite_chapter(target)}. Send the html to rewrite it.",
                    f"⚠️ rewrite confirm of {cite_chapter(target)}: nothing held",
                    retryable=False,
                )
            elif closed:
                if pending is not None:
                    return result(
                        False,
                        f'update_document had an empty html argument; nothing was written. If you meant to apply the held rewrite of {cite_chapter(target)}, call update_document(chapter="{target["number"]}", html="", confirm=true).',
                        "⚠️ rewrite: empty (pass confirm=true to apply held draft)",
                        retryable=True,
                    )
                return result(False, "update_document had an empty html argument; nothing was written.", "⚠️ rewrite: empty", effects={"producedNothing": True})

        if not confirmed_held:
            st = doc_state(ctx, target)
            if not seen_enough_to_rewrite(ctx, target["id"], st.html) and not is_blank_content(st.html):
                if is_new_chapter_ref(chapter):
                    return result(False,
                                  f'A chapter titled "{target["title"]}" already exists as #{target["number"]} and has text you have not read in this turn, so it was NOT overwritten and no chapter was added. '
                                  f"To rewrite it, read it first (read with chapters=[{target['number']}]); to add a new chapter, give it a title no chapter has.",
                                  f'⛔ new_chapter "{target["title"]}" is #{target["number"]}, not read — not overwritten', retryable=True)
                how = (f"Read it (read with chapters=[{target['number']}]; text format is enough for this chapter), then write it."
                       if is_text_rewritable_html(st.html) else
                       f'It has formatting or images a text read does not show: read its HTML (read with chapters=[{target["number"]}] and format="html"), then write it.')
                return result(False, f"You have not seen the whole current text of {cite_chapter(target)} in this turn, so it was not rewritten. " + how,
                              f"⛔ rewrite of {cite_chapter(target)} refused — not read yet", retryable=True)
            candidate = strip_blank_paragraphs(strip_image_marker_paragraphs(ctx.images.restore(html)))
            issue = validate_canvas_replacement(candidate, closed)
            if issue:
                commit_doc(ctx, target, st)
                return result(False,
                              "The rewrite was cut off before it finished, so it was not applied." if issue == "truncated"
                              else "The rewrite abbreviated unchanged parts of the document, so applying it would have deleted content. It was not applied.",
                              f"⚠️ rewrite of {cite_chapter(target)} not applied ({issue})", retryable=False, effects={"canvasIssue": issue})
            # Problem: holding back a shrinking rewrite and discarding its HTML forced the
            #   model to re-emit the entire chapter (or fall back to many small deletes) just
            #   to confirm an intentional trim.
            # Fix: keep the validated draft in ctx.run.pending_rewrites so the model can
            #   double-check and confirm with a tiny update_document(chapter=..., html="",
            #   confirm=true) call (while still allowing a fresh resend if it sends new html).
            loss = None if (target["id"] in ctx.run.created or target["id"] in ctx.run.rewrite_loss_warned) else rewrite_loss(st.html, candidate)
            if loss:
                ctx.run.rewrite_loss_warned.add(target["id"])
                commit_doc(ctx, target, st)
                ctx.editor.discard_preview()
                ctx.run.pending_rewrites[target["id"]] = {
                    "candidate": candidate,
                    "contentHash": hash_content(st.html),
                    "isNewChapterRef": is_new_ref,
                    "planDone": list(plan_done or []),
                    "fromHeld": from_held,
                }
                pct = math.floor((1 - loss["after"] / loss["before"]) * 100 + 0.5)
                return result(False, rewrite_loss_note(cite_chapter(target), loss, chapter_number=target["number"]),
                              f"⏸ rewrite of {cite_chapter(target)} held — would drop {pct}% (confirm to apply)", retryable=True)
            old_pending = ctx.run.pending_rewrites.pop(target["id"], None)
            if old_pending and old_pending.get("fromHeld"):
                ctx.run.held_text = None

        open_if_created(ctx, target)
        chars_before = chapter_chars(st.html)
        reinserted = reinsert_missing_images(candidate, st.original)
        st.html = reinserted["html"]
        st.dirty = True
        commit_doc(ctx, target, st)
        ctx.run.html_shown.add(target["id"])
        ctx.run.opaque_writes.discard(target["id"])
        touch(ctx, target, "rewrite", 1, 0)
        chars = chapter_chars(st.html)
        effects = {"reinsertedImages": reinserted["reinserted"]}
        if is_new_ref and target["id"] in ctx.run.created:
            chapters = ctx.document.chapters()
            similar = similar_chapters(target["title"], target["id"], chapters)
            hint = ""
            if similar:
                names = ", ".join(f'#{c["number"]} "{c["title"]}"' for c in similar)
                hint = (f" Note: {names} {'has a similar title' if len(similar) == 1 else 'have similar titles'}. "
                        f"If you meant to rewrite #{similar[0]['number']} rather than add a chapter, do not write it again: call rename_chapter with chapter=\"{target['number']}\", title=\"{similar[0]['title']}\" and replace=true — "
                        f"the text you just wrote takes #{similar[0]['number']}'s place ({review_phrase(ctx, 'as a change the user reviews', 'applied directly')}) and #{target['number']} is removed. If a new chapter is what you meant, ignore this.")
            out = result(True, f"Created a NEW chapter {cite_chapter(target)} at the end of the book and wrote it ({chars} characters). The book now has {len(chapters)} chapters.{hint}",
                         f"➕ wrote new {cite_chapter(target)} ({chars} chars)", effects=effects)
        else:
            prefix = f'A chapter titled "{target["title"]}" already existed as #{target["number"]}, so your new_chapter text rewrote it. ' if is_new_ref else ""
            out = result(True, f"{prefix}Rewrote the EXISTING chapter {cite_chapter(target)}: it had {chars_before} characters and now has {chars}. No chapter was added.",
                         f"✏️ rewrote {cite_chapter(target)} ({chars} chars)", effects=effects)
        if held_plan_done:
            out["_heldPlanDone"] = held_plan_done
        return out

    return body()


update_document_tool = Tool(
    **_schema_of("update_document"), kind="write", markup_form=True, native_on_markup=True,
    parse=lambda raw: {
        "html": _html_arg(raw),
        "chapter": _rewrite_target(raw),
        "confirm": bool(raw and (raw.get("confirm") is True or raw.get("confirm") == "true")),
        "argumentsLost": raw is None,
        "planDone": plan_done_arg(raw),
    },
    preview=_update_preview, execute=_update_execute,
)


# ── edit_document ────────────────────────────────────────────────────────────

def _edit_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if raw is None:
        return "its arguments could not be parsed"
    items = raw.get("edits") if isinstance(raw.get("edits"), list) else []
    edits = [{"search": e["search"], "replace": e["replace"] if isinstance(e.get("replace"), str) else ""}
             for e in items if isinstance(e, dict) and isinstance(e.get("search"), str)]
    return {"edits": edits, "chapter": _chapter_arg(raw), "planDone": plan_done_arg(raw)} if edits else 'it contained no usable edit (each needs a "search" string)'


async def _edit_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    return with_plan_done(ctx, await _edit_write(args, ctx, call), args.get("planDone") or [])


async def _edit_write(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    edits: List[Dict[str, str]] = args["edits"]
    target = resolve_target(args["chapter"], ctx)
    if isinstance(target, str):
        return result(False, target, f"⚠️ edit: {target.splitlines()[0]}", retryable=True)
    held_back = _beside_cut_off("edit", call, target)
    if held_back:
        return held_back
    if target["id"] not in ctx.run.html_shown:
        return _unseen(target)

    def report(failed: List[Dict[str, str]], chars: Optional[int] = None, under_review: Optional[List[Dict[str, str]]] = None,
               haystack: str = "") -> Dict[str, Any]:
        under_review = under_review or []
        applied = len(edits) - len(failed)
        if applied > 0 or failed:
            touch(ctx, target, "edits", applied, len(failed))
        not_found = [f for f in failed if f not in under_review]
        listing = lambda blocks: "\n".join(f"- {b['search']}" for b in blocks)  # noqa: E731
        # The closest paragraph, as exact HTML, and what kept the two apart (wc_text.edit_hints).
        near = lambda blocks: "\n".join(l for b in blocks for l in (f"- {b['search']}", nearest_hint(haystack, b["search"]) if haystack else "") if l)  # noqa: E731
        if not failed:
            content = f"Applied {applied} edit(s) to {cite_chapter(target)}." + ("" if chars is None else f" It now has {chars} characters.")
        else:
            content = f"Applied {applied} of {len(edits)} edit(s) to {cite_chapter(target)}."
            if not_found:
                content += f" These SEARCH texts were not found in its current HTML — copy them exactly from the document, or read it again:\n{near(not_found)}"
            if under_review:
                content += ("\nThese were found, but they change text that is still under review — text a pending change deletes, or across the edge of a pending change — so they were not applied. "
                            f"Change only text that lies wholly inside the new wording, or wholly outside any pending change:\n{listing(under_review)}")
        trace = (f"✏️ edited {cite_chapter(target)} ({applied} change{'' if applied == 1 else 's'})" if not failed
                 else f"⚠️ edited {cite_chapter(target)}: {applied} of {len(edits)} located")
        return result(not failed, content, trace, effects={"failedEdits": len(failed)})

    if target["isStart"] and ctx.run.selection_attempted:
        if not ctx.run.selection_applied:
            return {**report(edits), "retryable": False}
        current = stored_content(ctx, target["id"])
        local = apply_edit_blocks_locally(ctx.images.preserve(current), edits)
        if local["failed"]:
            # Problem: in a selection turn the edits were matched against the stored HTML, markup
            #   included, while every read shows the model the chapter as if its pending changes were
            #   accepted. A SEARCH copied from that read for a block holding a pending change was "not
            #   found", and a REPLACE adding paragraph breaks inside the fresh rewrite was refused as
            #   "under review" — the model could not repair a bad selection rewrite in the same turn.
            # Root Cause: the local splice keeps pending hunks byte-identical and so cannot match or
            #   split across them; the working copy that reads the accepted view was off limits here.
            # Fix: when the local splice leaves edits out, the batch is tried on the working copy
            #   (doc_state: the accepted view, the turn's confirmed text as its review base), the way
            #   every other chapter is edited. Whichever applies more edits is kept; the result is one
            #   diff from the confirmed text to the corrected proposal, so Reject still restores it.
            st = doc_state(ctx, target)
            accepted = ctx.images.preserve(st.html)
            whole = apply_edit_blocks(accepted, edits)
            if len(whole["failed"]) < len(local["failed"]):
                st.html = strip_blank_paragraphs(ctx.images.restore(whole["html"]))
                st.dirty = True
                commit_doc(ctx, target, st)
                return report(whole["failed"], chapter_chars(st.html), [], accepted)
        if len(local["failed"]) < len(edits):
            commit_local(ctx, target, ctx.images.restore(local["html"]))
        return report(local["failed"], None, local["underReview"], ctx.images.preserve(current))

    def body() -> Dict[str, Any]:
        if user_edited(ctx, target["id"]):
            return edited_meanwhile(ctx, target)
        st = doc_state(ctx, target)
        before = ctx.images.preserve(st.html)
        out = apply_edit_blocks(before, edits)
        if len(out["failed"]) < len(edits):
            st.html = strip_blank_paragraphs(ctx.images.restore(out["html"]))
            st.dirty = True
        commit_doc(ctx, target, st)
        return report(out["failed"], chapter_chars(st.html), [], before)

    return body()


edit_document_tool = Tool(**_schema_of("edit_document"), kind="write", markup_form=True, parse=_edit_parse, execute=_edit_execute)


# ── replace_selection ────────────────────────────────────────────────────────

_BLOCK_START_RE = re.compile(r"^\s*<(?:p|h[1-6]|blockquote|ul|ol|li|div)\b", re.I)
# One paragraph. Its "</p>" may be missing: a rewrite whose HTML left the paragraph open is still one
# paragraph, and inside a paragraph its text is placed without the tags (not refused as block structure).
#
# Problem: one pattern for both forms, with a lazy body and an optional "</p>", took quadratic time on
#   a long run of whitespace inside an unclosed paragraph (seconds for a degenerate reply), on the
#   API's event loop.
# Root Cause: at every position of the run the lazy body let "\s*$" consume the rest of the run and
#   fail at the text after it.
# Fix: two patterns with greedy bodies. Each fails in one step per position, so both are linear; the
#   open form's trailing whitespace is dropped with rstrip, which is what the lazy body left out.
_SINGLE_P_RE = re.compile(r"^\s*<p(?:\s[^>]*)?>((?:(?!</?p\b)[\s\S])*)</p>\s*$", re.I)
_OPEN_P_RE = re.compile(r"^\s*<p(?:\s[^>]*)?>((?:(?!</?p\b)[\s\S])*)$", re.I)


def _single_paragraph_text(html: str) -> Optional[str]:
    """What one paragraph holds, closed or left open; None for anything else."""
    closed = _SINGLE_P_RE.search(html)
    if closed:
        return closed.group(1)
    left_open = _OPEN_P_RE.search(html)
    return left_open.group(1).rstrip() if left_open else None


def align_selection_blocks(base: str, search: str, replace: str) -> Optional[Dict[str, str]]:
    if not js_trim(search) or _BLOCK_START_RE.search(search):
        return {"search": search, "replace": replace}
    if f"<p>{search}</p>" in base:
        return {"search": f"<p>{search}</p>", "replace": replace}
    single = _single_paragraph_text(replace)
    if single is not None:
        return {"search": search, "replace": single}
    return None if _BLOCK_START_RE.search(replace) else {"search": search, "replace": replace}


_LEADING_LAYOUT_RE = re.compile(r"^[ \t]*\r?\n\s*")
_TRAILING_LAYOUT_RE = re.compile(r"\s*\r?\n[ \t]*$")


def trim_tag_layout(text: str) -> str:
    """The rewrite without the line breaks that only lay out its tag."""
    return _TRAILING_LAYOUT_RE.sub("", _LEADING_LAYOUT_RE.sub("", text, count=1), count=1)


def preview_selection_with_count(ctx: ToolContext, html: str) -> None:
    """A selection rewrite's live preview, with its running character count."""
    ctx.ui.progress(f"✍️ the selection … {len(html_to_plain_text(html)):,} chars")
    ctx.editor.preview_selection(html)


def _selection_preview(text: str, ctx: ToolContext) -> bool:
    """Paint the call's partial selection rewrite; False while the arguments have not opened the html string yet."""
    if ctx.selection.range() is None:
        return False
    partial = partial_string_argument(text, "html")
    if partial is not None:
        preview_selection_with_count(ctx, _LEADING_LAYOUT_RE.sub("", trim_incomplete_html_tail(partial), count=1))
    return partial is not None


def _selection_left_open(ctx: ToolContext) -> None:
    """Nothing of the selection rewrite was written: the chapter is open to the other tools again.

    Problem: the lock that keeps other writes off a chapter whose selection was rewritten stayed on
      when the rewrite never landed — the selection was stale, from a turn that had already rewritten
      it — so every other way to change the chapter was refused for the rest of the turn, and
      replace_text skipped it as "0 found" (2026-10-25: ten steps, nothing written).
    Fix: nothing was written, so nothing needs protecting. Said for a selection that is gone, a
      rewrite that was cut off, and an empty one alike.
    """
    if not ctx.run.selection_applied:
        ctx.run.selection_attempted = False


def _cut_off_selection(ctx: ToolContext, markup: bool) -> Dict[str, Any]:
    """The result of a selection rewrite that was cut off (nothing was written).

    Problem: the result asked for "the whole selection rewrite again" every time, without saying
      that the reply had ended before its closing tag. A rewrite too long for one reply was re-sent
      and cut off again until the step limit, and the result also said the other write tools work
      on the chapter when an earlier selection rewrite of the turn had landed — then most of them
      refuse it.
    Root Cause: one fixed text for every state of the run.
    Fix: say what happened (the reply ended before </selection_replace>, or the call's arguments were
      cut) and give both ways out — send it again closed, or in parts with edit_paragraphs; from the
      second cut-off of the run on (selection_cut_offs) ask only for the parts. The last sentence
      says what is true of the chapter now: open to every write tool when nothing of the selection
      landed, otherwise that the earlier rewrite stands and which tools change the rest.
    """
    ctx.run.selection_cut_offs += 1
    ended = ("The reply ended before its closing </selection_replace> tag" if markup
             else "The replace_selection call was cut off before its arguments ended")
    if ctx.run.selection_cut_offs < 2:
        ask = ("Send it again, complete" + (" and closed with </selection_replace>" if markup else "")
               + "; if it is too long for one reply, change the selected paragraphs in parts with edit_paragraphs instead. ")
    else:
        ask = (f"A selection rewrite has now been cut off {ctx.run.selection_cut_offs} times in this turn, so do not send the whole rewrite again: "
               "change the selected paragraphs in parts with edit_paragraphs, a few paragraphs per call. ")
    state = ("The chapter is not blocked: the other write tools work on it too." if not ctx.run.selection_attempted else
             "Your earlier selection rewrite in this turn stays applied; edit_paragraphs and edit_document work on this chapter, "
             "a whole rewrite of it (update_document) does not.")
    return result(False, f"{ended}, so the selection rewrite was not applied and nothing was written. {ask}{state}",
                  "⚠️ selection rewrite cut off — not applied", retryable=False, effects={"canvasIssue": "truncated"})


async def _selection_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    ctx.run.selection_attempted = True
    ctx.ui.progress(None)
    # Problem: a reply that ended inside its <selection_replace> — a chat line, the tag, "<p>" and half
    #   a sentence — was applied as the whole rewrite: the selected paragraphs were replaced by that
    #   fragment, and the model spent the rest of the turn failing to repair it.
    # Root Cause: update_document refused a cut-off rewrite (validate_canvas_replacement), but the
    #   selection channel never learned whether its closing tag arrived, and a native call whose
    #   arguments were cut read as an empty one.
    # Fix: an unclosed tag (`unclosed`, wc_text/invocations.py) or arguments that never parsed
    #   (`argumentsLost`) write nothing; the half rewrite's live preview is discarded, the chapter is
    #   left open to the other tools, and the model is told what happened and how to get it written
    #   (_cut_off_selection).
    if call.get("unclosed") is True or args.get("argumentsLost"):
        _selection_left_open(ctx)
        ctx.editor.discard_preview()
        return _cut_off_selection(ctx, markup=call.get("unclosed") is True)
    cleaned = trim_tag_layout(strip_incomplete_end_tag(args["html"]))
    if not js_trim(cleaned):
        _selection_left_open(ctx)
        return result(False, "replace_selection had an empty html argument; nothing was written.", "⚠️ selection rewrite: empty", effects={"producedNothing": True})
    target = resolve_target(None, ctx)

    def gone() -> Dict[str, Any]:
        _selection_left_open(ctx)
        return result(False, "The selected text is no longer where it was (it may have been rewritten already), so nothing was written. "
                             "Change the chapter with edit_paragraphs or the other write tools instead; they are not blocked.",
                      "⚠️ selection rewrite: the selection is gone", retryable=False, effects={"selectionGone": True})
    if not ctx.selection.original_text():
        _selection_left_open(ctx)
        return result(False, "There is no selected text in this turn, so replace_selection cannot be used. "
                             "Change the chapter with edit_document, edit_paragraphs, or update_document instead.",
                      "⚠️ replace_selection: no text is selected", retryable=True)
    if isinstance(target, str):
        return gone()
    restored = strip_blank_paragraphs(ctx.images.restore(cleaned))
    # Server-side there is no editor: the rewrite is placed in the stored chapter by its text.
    # Problem: it was always placed in the turn's original text, so a change this run had already
    #   stored in the chapter (edit_paragraphs before the selection rewrite, or after a cut-off one)
    #   was overwritten by the placement, and a placement that failed reset the chapter to the turn's
    #   original — undoing the run's own writes, a selection rewrite that had landed included, while
    #   the result said nothing was written.
    # Root Cause: both were written for the tab's loop, where the stored copy could hold a
    #   half-streamed preview; on the server it holds only what the run wrote.
    # Fix: the first placement starts from the stored chapter, and a failed one writes nothing.
    if ctx.run.selection_applied:
        return _rewrite_again(ctx, target, restored)
    stored = stored_content(ctx, target["id"])
    base = ctx.images.preserve(stored)
    aligned = align_selection_blocks(base, ctx.images.preserve(ctx.selection.original_text()), ctx.images.preserve(restored))
    aligned = _closed_rewrite(aligned) if aligned else None
    placed = apply_edit_blocks_locally(base, [aligned]) if aligned else None
    if placed and not placed["failed"]:
        commit_local(ctx, target, ctx.images.restore(placed["html"]))
        ctx.run.selection_applied = True
        written = ctx.images.restore(aligned["replace"])
        ctx.run.selection_written = written
        ctx.run.selection_anchor = record_placement(strip_diff_markup(stored), strip_diff_markup(stored_content(ctx, target["id"])), written)
        touch(ctx, target, "selection", 1, 0)
        return result(True, "The selection was rewritten.", "✏️ rewrote the selection")
    return gone()


def _closed_rewrite(aligned: Dict[str, str]) -> Dict[str, str]:
    """A selection rewrite with what its HTML left open closed, before it is placed.

    Problem: a rewrite whose HTML left its last paragraph open ("<p>Two, new.") was spliced in as
      written and only then closed with the chapter (balanced_write). When this run had deleted the
      paragraph right after the selection (review on), the open <p> ran into that pending deletion,
      the changed span read as touching text under review, and the rewrite was refused as "the
      selected text is no longer where it was".
    Root Cause: the open element was closed where the browser would close it in the whole chapter —
      after the next block — instead of at the end of the rewrite.
    Fix: a rewrite that replaces a balanced piece of the chapter is closed on its own first
      (close_unclosed_elements), so the splice is balanced and touches only the selection. A piece
      that is itself unbalanced (a selection across a tag's edge) keeps the rewrite as written.
    """
    if is_balanced_html(aligned["search"]) and not is_balanced_html(aligned["replace"]):
        return {**aligned, "replace": strip_blank_paragraphs(close_unclosed_elements(aligned["replace"]))}
    return aligned


def _rewrite_again(ctx: ToolContext, target: Target, restored: str) -> Dict[str, Any]:
    """A selection rewrite sent again after one had landed in this run: it replaces that one.

    Problem: it was placed in the turn's original text and committed over the stored chapter, so
      every other write the run had stored there since the turn began — edit_paragraphs or
      edit_document repairs, a paragraph deleted before the first rewrite — was silently dropped,
      while both results said the writes had been applied. Then, located by its text alone, it
      replaced the first occurrence of the earlier rewrite's text anywhere in the chapter: when that
      text also stood in another paragraph, the other paragraph was rewritten instead.
    Root Cause: the selected text is no longer in the stored chapter once the first rewrite landed,
      and the earlier rewrite was remembered only by its text, not by where it landed.
    Fix: the earlier rewrite is found where it landed (RunState.selection_anchor, find_placement:
      its paragraphs, unchanged, followed through the run's other writes) in the run's working copy
      of the chapter (doc_state: the stored chapter as if its changes were accepted, diffed from the
      turn's confirmed text) and replaced there, so the run's other writes stay and Reject still
      restores the confirmed text. If that place cannot be identified with certainty (that text was
      changed since, or identical paragraphs leave it open which one it was), nothing is written and
      the result says how to change the chapter instead.
    """
    st = doc_state(ctx, target)
    current = st.html
    span = find_placement(ctx.run.selection_anchor, current, ctx.run.selection_written)
    fitted = _fit_at(current, span, restored) if span else None
    if fitted is None:
        return result(False, "This rewrite could not be put in place of your earlier selection rewrite in this turn (that text was changed since, "
                             "or the new one does not fit where it stands), so nothing was written. "
                             "Change the chapter with edit_paragraphs or edit_document instead.",
                      "⚠️ selection rewrite: could not replace the earlier one — not applied", retryable=False)
    start, end, replace = fitted
    before = strip_diff_markup(stored_content(ctx, target["id"]))
    st.html = current[:start] + replace + current[end:]
    st.dirty = True
    commit_doc(ctx, target, st)
    ctx.run.selection_written = replace
    # Recorded where it was put, when the chapter stored exactly that; otherwise inferred from the change.
    after = strip_diff_markup(stored_content(ctx, target["id"]))
    placed_here = after == st.html and after[start:start + len(replace)] == replace
    ctx.run.selection_anchor = (anchor_at(after, start, start + len(replace)) if placed_here
                                else record_placement(before, after, replace))
    touch(ctx, target, "selection", 1, 0)
    return result(True, "The selection was rewritten.", "✏️ rewrote the selection")


def _fit_at(html: str, span: Tuple[int, int], replace: str) -> Optional[Tuple[int, int, str]]:
    """The earlier rewrite at `span`, aligned with the new one as the first placement aligns a
    selection (align_selection_blocks, judged on that place alone): (start, end, replacement), or
    None when the new rewrite does not fit there (paragraphs in place of text inside a paragraph)."""
    start, end = span
    search = html[start:end]
    aligned = align_selection_blocks(html[max(0, start - 3):end + 4], search, replace)
    if aligned is None:
        return None
    if aligned["search"] != search:  # the earlier rewrite's whole bare paragraph
        start, end = start - 3, end + 4
    return start, end, _closed_rewrite(aligned)["replace"]


# Problem: gating replace_selection on `ctx.selection.range() is not None` added and removed it from
#   the `tools` array on every selection transition, busting 100% of the conversation's prompt-cache
#   prefix (including live summaries meant to hit the cache) on both the selection turn and the turn
#   after it.
# Root Cause: `is_available` depended on per-turn selection state rather than stable session capability.
# Fix: keep replace_selection offered unconditionally under the tools protocol (its schema already says
#   to use it only when CURRENT SELECTED TEXT is present, and `_selection_execute` cleanly refuses when
#   nothing is selected).
replace_selection_tool = Tool(
    **_schema_of("replace_selection"), kind="write", markup_form=True,
    parse=lambda raw: {"html": _html_arg(raw), "argumentsLost": raw is None}, preview=_selection_preview, execute=_selection_execute,
)

DOCUMENT_WRITE_TOOLS = [update_document_tool, edit_document_tool, replace_selection_tool]



# ── edit_paragraphs ──────────────────────────────────────────────────────────
# Edits by ¶ number, each guarded by a `starts_with` anchor (agentic_chat_loop.md §0.11).

_PARAGRAPH_ACTIONS = ["replace", "insert_before", "insert_after", "delete"]


def _paragraph_number(raw: Any) -> Optional[int]:
    m = re.match(r"^\s*¶?\s*(\d+)\s*$", str(raw if raw is not None else ""))
    return int(m.group(1)) if m else None


def _paragraphs_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if raw is None:
        return "its arguments could not be parsed"
    items = raw.get("edits") if isinstance(raw.get("edits"), list) else []
    if not items:
        return 'no edits were given (pass "edits": [{paragraph, action, html, starts_with}])'
    edits: List[Dict[str, Any]] = []
    for i, item in enumerate(items):
        e = item if isinstance(item, dict) else {}
        paragraph = _paragraph_number(e.get("paragraph"))
        if paragraph is None:
            return f"edit {i + 1} has no paragraph number"
        action = js_trim(str(e.get("action") or "")).lower()
        if action not in _PARAGRAPH_ACTIONS:
            return f"edit {i + 1}: action must be one of {', '.join(_PARAGRAPH_ACTIONS)}"
        starts = e.get("starts_with") if isinstance(e.get("starts_with"), str) else (e.get("startsWith") if isinstance(e.get("startsWith"), str) else "")
        edit: Dict[str, Any] = {"paragraph": paragraph, "action": action, "startsWith": starts}
        if isinstance(e.get("html"), str):
            edit["html"] = e["html"]
        through = _paragraph_number(e.get("through"))
        if action == "delete" and through is not None and through != paragraph:
            if through < paragraph:
                return f"edit {i + 1}: through (¶{through}) comes before paragraph (¶{paragraph})"
            # last_starts_with is copy_paragraphs' name for the same anchor: taken too.
            last = next((e[k] for k in ("through_starts_with", "last_starts_with") if isinstance(e.get(k), str) and js_trim(e[k])), "")
            if not js_trim(last):
                return f"edit {i + 1}: a range delete needs through_starts_with, the first words of ¶{through}"
            edit["through"] = through
            edit["throughStartsWith"] = last
        edits.append(edit)
    return {"chapter": _chapter_arg(raw), "edits": edits, "planDone": plan_done_arg(raw)}


_EMPTY_LIST = re.compile(r"<(ul|ol)\b[^>]*>\s*</\1>", re.I)


def drop_empty_lists(html: str) -> str:
    """A list whose every entry was deleted or moved leaves no empty <ul></ul> behind."""
    return _EMPTY_LIST.sub("", html)


_IMAGE_ANCHOR = re.compile(r"^\[?image\]?$", re.I)


def own_anchor(span: Dict[str, Any]) -> str:
    """An anchor that matches this paragraph as it is now (for paragraphs the model did not name)."""
    return "[image]" if span["kind"] == "image" else span["text"][:24]


def anchor_ok(span: Dict[str, Any], anchor: str) -> bool:
    """Whether a ¶ starts with the words the model gave for it (an image answers to "[image]")."""
    anchor = js_trim(anchor)
    if not anchor:
        return False
    return anchor_matches(span["text"], anchor) or (span["kind"] == "image" and bool(_IMAGE_ANCHOR.match(anchor)))


def _expand_range_deletes(html: str, edits: List[Dict[str, Any]]) -> Union[List[Dict[str, Any]], str]:
    """A delete with `through` becomes one delete per ¶, once its last ¶ reads as the model said.

    Problem: removing a long passage took one edit per paragraph, each with its own anchor.
    Fix: `through` (+ `through_starts_with`) deletes a whole range; the paragraphs between the two
      anchored ends are taken as they are (own_anchor's rule).
    """
    if not any("through" in e for e in edits):
        return edits
    spans = numbered_paragraph_spans(html)
    if spans is None:
        return edits  # apply_paragraph_edits reports it
    out: List[Dict[str, Any]] = []
    for e in edits:
        if "through" not in e:
            out.append(e)
            continue
        first, last = e["paragraph"], e["through"]
        if last > len(spans):
            return f"¶{first}–{last}: the chapter has {len(spans)} paragraphs"
        end = spans[last - 1]
        if not anchor_ok(end, e["throughStartsWith"]):
            shown = "[image]" if end["kind"] == "image" else end["text"][:160]
            return f"¶{last} (the end of the range) does not start with what you gave; it now reads: {shown}"
        out.append({"paragraph": first, "action": "delete", "startsWith": e["startsWith"]})
        for span in spans[first:last]:
            out.append({"paragraph": span["number"], "action": "delete", "startsWith": own_anchor(span)})
    return out


async def _paragraphs_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    return with_plan_done(ctx, await _paragraphs_write(args, ctx), args.get("planDone") or [])


async def _paragraphs_write(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    chapter, edits = args["chapter"], args["edits"]
    if is_new_chapter_ref(chapter):
        return result(False, "edit_paragraphs changes an existing chapter; write a new one with update_document.", "⚠️ edit_paragraphs: not a new chapter", retryable=True)
    target = resolve_target(chapter, ctx)
    if isinstance(target, str):
        return result(False, target, f"⚠️ edit_paragraphs: {target.splitlines()[0]}", retryable=True)
    # Problem: edit_paragraphs was refused on a chapter whose selection had been rewritten this turn, so a
    #   selection rewrite that came out wrong could only be repaired with SEARCH text — which could not
    #   match a block carrying the fresh diff.
    # Root Cause: the working copy (doc_state) of that chapter started from the turn's original text and
    #   would have diffed the selection rewrite away.
    # Fix: the working copy now starts from, and follows, the stored chapter (chapter_state.doc_state,
    #   commit_local), so paragraph edits there are diffed from the turn's confirmed text like anywhere
    #   else. Only a selection rewrite still being placed (never seen between calls) is waited for.
    if target["isStart"] and ctx.run.selection_attempted and not ctx.run.selection_applied:
        return result(False, f"{cite_chapter(target)} has a selection rewrite in this turn; change other parts of it with edit_document.",
                      "⚠️ edit_paragraphs: beside a selection rewrite", retryable=True)

    async def write() -> Dict[str, Any]:
        if user_edited(ctx, target["id"]):
            return edited_meanwhile(ctx, target)
        st = doc_state(ctx, target)
        expanded = _expand_range_deletes(st.html, edits)
        if isinstance(expanded, str):
            return result(False, f"edit_paragraphs on {cite_chapter(target)}: {expanded}. Nothing was applied.",
                          f"⚠️ edit_paragraphs on {cite_chapter(target)}: range delete not applied", retryable=True)
        outcome = apply_paragraph_edits(st.html, [e if "html" not in e else {**e, "html": ctx.images.restore(e["html"])} for e in expanded])
        if not outcome["ok"]:
            stale = len(outcome["stale"])
            return result(False, f"edit_paragraphs on {cite_chapter(target)}: {outcome['error']}",
                          f"⚠️ edit_paragraphs on {cite_chapter(target)}: nothing applied"
                          + (f" ({stale} anchor{'' if stale == 1 else 's'} out of date)" if stale else ""), retryable=True)
        st.html = drop_empty_lists(strip_blank_paragraphs(outcome["html"]))
        st.dirty = True
        commit_doc(ctx, target, st)
        touch(ctx, target, "edits", outcome["applied"], 0)
        shift = outcome["paragraphsAfter"] - outcome["paragraphsBefore"]
        moved = (f" Paragraphs after ¶{outcome['firstChanged']} moved by {'+' if shift > 0 else ''}{shift}: take their new numbers from grep or a read before editing them again."
                 if shift else "")
        n = outcome["applied"]
        left = len(outcome["skipped"])
        rest = (f"\nNOT applied ({left}) — redo these with numbers and anchors from a fresh read:\n" + "\n".join(outcome["skipped"])) if left else ""
        return result(True, f"Applied {n} paragraph edit(s) to {cite_chapter(target)}. It now has {outcome['paragraphsAfter']} paragraphs and {chapter_chars(st.html)} characters." + moved + rest,
                      f"✏️ edited {cite_chapter(target)} by paragraph ({n} change{'' if n == 1 else 's'}{f'; {left} not applied' if left else ''})")

    return await write()


edit_paragraphs_tool = Tool(
    name="edit_paragraphs",
    description=(
        "Change paragraphs of a chapter by their ¶ numbers — the numbers grep and text reads show — with no HTML read and no SEARCH text. "
        'Each edit: paragraph (its ¶ number), action ("replace", "insert_before", "insert_after" or "delete"), html (the new paragraph(s) for replace and inserts; plain text becomes <p> paragraphs, a blank line separating them), '
        "and starts_with: the first words of that paragraph as you read it. Numbers refer to the chapter as it was before this call. "
        "An edit whose starts_with no longer matches (the paragraph moved or changed) is not applied — the others are — and you get that paragraph's current text. A list entry is a paragraph of its own and stays a list entry. A table is ONE paragraph: replace it whole, with its HTML or with its rows in the pipe format a text read shows (\"| a | b |\" lines, \"| --- |\" under a header row) — the pipe rows become a <table>. "
        "A whole range goes in one edit: action \"delete\" with through (the last ¶) and through_starts_with. "
        "To move or copy paragraphs elsewhere, use copy_paragraphs — never delete and re-type them. "
        "For changes to most of a chapter, rewrite it instead."),
    parameters={"type": "object", "properties": {
        "chapter": {"type": "string", "description": "The chapter's position in the CHAPTER INDEX (#n — never a number from its title), or its exact title (default: the active chapter)."},
        "edits": {"type": "array", "description": "The changes, in any order.", "items": {"type": "object", "properties": {
            "paragraph": {"type": "integer", "description": "The ¶ number, as grep or read showed it."},
            "action": {"type": "string", "description": '"replace", "insert_before", "insert_after" or "delete".'},
            "html": {"type": "string", "description": "The new paragraph(s): HTML blocks, or plain text. Not used by delete."},
            "starts_with": {"type": "string", "description": "The first few words of that paragraph as you read it."},
            "through": {"type": "integer", "description": "delete only: delete from paragraph through this ¶ (a whole range in one edit)."},
            "through_starts_with": {"type": "string", "description": "With through: the first words of the range's last ¶."},
        }, "required": ["paragraph", "action", "starts_with"]}},
        "plan_done": PLAN_DONE_PARAMETER,
    }, "required": ["edits"]},
    kind="write", parse=_paragraphs_parse, execute=_paragraphs_execute,
)


# ── replace_text ─────────────────────────────────────────────────────────────

def _replace_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if not raw:
        return "its arguments could not be parsed"
    find = raw.get("find") if isinstance(raw.get("find"), str) else ""
    if not find:
        return "find was empty"
    if not isinstance(raw.get("replace"), str):
        return "replace is required (an empty string deletes the text)"
    chapters = raw.get("chapters")
    items = chapters if isinstance(chapters, list) else ([] if chapters is None else [chapters])
    if not items:
        return 'no chapters were named (pass "chapters": ["3", "4"] or ["all"])'
    every = any(isinstance(c, str) and js_trim(c).lower() == "all" for c in items)
    expect = raw.get("expect")
    expect = expect if isinstance(expect, int) and not isinstance(expect, bool) and expect >= 0 else None
    return {"find": find, "replace": raw["replace"], "chapters": "all" if every else items,
            "regex": raw.get("regex") is True or raw.get("regex") == "true", "expect": expect,
            "preview": raw.get("preview") is True or raw.get("preview") == "true"}


async def _nearest_find_hint(ctx: ToolContext, targets: List[Target], find: str) -> str:
    """Where the text closest to a find that matched nothing is (wc_text.text_replace.nearest_text_in).
    Searched off the event loop: a whole book is parsed, and the API process serves every run and stream."""
    sources = [(target, doc_state(ctx, target).html) for target in targets]
    found = await asyncio.to_thread(nearest_text_in, sources, find)
    if not found:
        return ""
    target, near = found
    if near["split"]:
        return (f"\nThe text is there — {cite_chapter(target)} ¶{near['number']} — but formatting (bold, italics, a link…) splits it in the stored HTML, "
                "and replace_text matches within one run of text. Change that paragraph with edit_paragraphs instead.")
    return f'\nNearest: {cite_chapter(target)} ¶{near["number"]} reads "{near["text"]}" — copy it exactly as find if that is the text you meant.'


async def _replace_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    """Find and replace across chapters, in their text only."""
    find, replace, regex, expect, preview = args["find"], args["replace"], args["regex"], args["expect"], args["preview"]
    book = ctx.document.chapters()
    refs = list(range(1, len(book) + 1)) if args["chapters"] == "all" else args["chapters"]
    targets: List[Target] = []
    problems: List[str] = []
    for ref in refs:
        t = resolve_target(ref, ctx)
        if isinstance(t, str):
            problems.append(t.splitlines()[0])
        elif not any(x["id"] == t["id"] for x in targets):
            targets.append(t)
    if not targets:
        return result(False, f"replace_text: {' '.join(problems) or 'no chapter matched'}", "⚠️ replace_text: no chapter", retryable=True)

    planned: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for target in targets:
        if target["isStart"] and ctx.run.selection_attempted:
            skipped.append(f"{cite_chapter(target)}: it has a selection rewrite in this turn")
            continue
        if user_edited(ctx, target["id"]):
            forget_chapter(ctx, target["id"])
            skipped.append(f"{cite_chapter(target)}: the user changed it while you worked — read it again")
            continue
        st = doc_state(ctx, target)
        outcome = replace_in_html_text(st.html, find, replace, regex)
        if outcome.get("error"):
            return result(False, f"replace_text: {outcome['error']}. Nothing was changed.", f"⚠️ replace_text: {outcome['error']}", retryable=True)
        if outcome["count"] > 0:
            planned.append({"target": target, "html": outcome["html"], "count": outcome["count"], "samples": outcome["samples"]})
    total = sum(p["count"] for p in planned)
    report = "\n".join(f"{cite_chapter(p['target'])}: {p['count']}\n" + "\n".join(f"  {x}" for x in p["samples"]) for p in planned)
    notes = "\n".join(f"Not searched — {x}" for x in [*problems, *skipped])
    label = f"{find[:20] + '…' if len(find) > 20 else find}→{replace[:20] + '…' if len(replace) > 20 else replace}"

    if preview or (expect is not None and expect != total):
        why = ("Preview only: nothing was changed." if preview else
               f"You expected {expect} replacement(s); there are {total}, so nothing was changed. Narrow find (or use regex), or pass the right expect.")
        body = f"{why}\n{total} match(es) in {len(planned)} chapter(s)" + (f":\n{report}" if report else ".") + (f"\n{notes}" if notes else "")
        trace = (f"🔍 replace_text preview {label}: {total} in {len(planned)} chapter(s)" if preview else
                 f"⚠️ replace_text {label}: {total} found, {expect} expected — nothing changed")
        # A chapter skipped (locked, edited meanwhile) is not a chapter without the text: say so.
        if skipped or problems:
            trace += f" ({len(skipped) + len(problems)} chapter(s) not searched)"
        return result(preview, body, trace, retryable=not preview)
    if total == 0:
        hint = "" if regex else await _nearest_find_hint(ctx, [t for t in targets if not any(s.startswith(cite_chapter(t) + ":") for s in skipped)], find)
        return result(False, f'No "{find}" in the {len(targets) - len(skipped) - len(problems)} chapter(s) searched; nothing was changed.' + hint + (f"\n{notes}" if notes else ""),
                      f"⚠️ replace_text {label}: not found" + (f" ({len(skipped) + len(problems)} chapter(s) not searched)" if skipped or problems else ""), retryable=True)
    for p in planned:
        st = doc_state(ctx, p["target"])
        st.html = p["html"]
        st.dirty = True
        commit_doc(ctx, p["target"], st)
        touch(ctx, p["target"], "edits", p["count"], 0)
    not_searched = len(skipped) + len(problems)
    return result(True, f"Replaced {total} occurrence(s) in {len(planned)} chapter(s), {review_phrase(ctx, 'each a change the user reviews', 'applied directly')}:\n{report}" + (f"\n{notes}" if notes else ""),
                  f"🔁 replaced {label}: {total} in {len(planned)} chapter{'' if len(planned) == 1 else 's'}" + (f" ({not_searched} not searched)" if not_searched else ""))


replace_text_tool = Tool(
    name="replace_text",
    description=("Find and replace text across chapters in one call — renaming a character, a place, a term, or fixing one exact phrase or sentence wherever it is — in the text only, never in markup, links or images. No read is needed first. "
                 "A find matches within one run of text: a sentence that bold or italics split is not found (the result says so and where). "
                 "Each chapter changed becomes a change the user reviews. A short name can sit inside longer words (王 in 王小明): run it with preview first, or pass expect (the number of replacements you intend; if the count differs nothing is changed and you get the matches). "
                 "For changes that need judgement occurrence by occurrence, use edit_paragraphs instead."),
    parameters={"type": "object", "properties": {
        "find": {"type": "string", "description": "The text to find (exactly as it reads), or a regular expression when regex is true."},
        "replace": {"type": "string", "description": "The replacement text. With regex, $1, $2… insert groups and $& the whole match."},
        "chapters": {"type": "array", "description": 'The chapters to change: positions from the CHAPTER INDEX or exact titles; ["all"] for every chapter.', "items": {"type": "string"}},
        "regex": {"type": "boolean", "description": "Optional: find is a regular expression (JavaScript syntax)."},
        "expect": {"type": "integer", "description": "Optional: the total number of replacements you intend; a different count changes nothing."},
        "preview": {"type": "boolean", "description": "Optional: only list the matches; change nothing."},
    }, "required": ["find", "replace", "chapters"]},
    kind="write", parse=_replace_parse, execute=_replace_execute,
)

# ── rename_chapter ───────────────────────────────────────────────────────────

def _rename_parse(raw: Optional[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    if raw is None or raw.get("chapter") is None:
        return "no chapter was named"
    title = js_trim(raw["title"]) if isinstance(raw.get("title"), str) else ""
    if not title:
        return "the new title was empty"
    return {"chapter": raw["chapter"], "title": title, "replace": raw.get("replace") is True or raw.get("replace") == "true"}


def _rename_heading(ctx: ToolContext, target: Target, title: str) -> bool:
    """The chapter's leading <h1> takes the new title: the title IS that heading (titleSync.ts).
    A heading under review is rewritten inside its pending change; False when there is none to rewrite."""
    if user_edited(ctx, target["id"]):
        return False
    stored = stored_content(ctx, target["id"])
    if heading_under_review(stored):
        # A pending heading (this run's or an earlier turn's) is rewritten in the run's working copy and
        # stays part of the one change the user reviews.
        st = doc_state(ctx, target)
        rewritten = content_with_renamed_heading(st.html, title)
        if rewritten is None:
            return False
        st.html = rewritten
        st.dirty = True
        commit_doc(ctx, target, st)
        return True
    renamed = content_with_renamed_heading(stored, title)
    if renamed is None:
        return False
    # The heading read something other than the old title: rewriting it loses that text, so keep a version.
    if leading_h1_text(stored) != js_trim(target["title"]):
        snapshot_once(ctx, target, True)
    st = ctx.run.docs.get(target["id"])
    if st:
        def follow(html: str) -> str:
            return content_with_renamed_heading(html, title) or html
        st.original, st.review_base, st.html = follow(st.original), follow(st.review_base), follow(st.html)
        commit_html(ctx, target["id"], (st.html if applies_directly(ctx, st.original) else diff_html(st.review_base, st.html)) if st.dirty else st.original)
    else:
        commit_html(ctx, target["id"], renamed)
    return True


async def _rename_execute(args: Dict[str, Any], ctx: ToolContext, call: Dict[str, Any]) -> Dict[str, Any]:
    title, replace = args["title"], args["replace"]
    source = resolve_target(args["chapter"], ctx)
    if isinstance(source, str):
        write = f'<canvas new_chapter="{title}">…</canvas>' if ctx.run.write_protocol == "markup" else f'update_document with new_chapter="{title}"'
        return result(False, f"rename_chapter only renames a chapter that exists, and nothing was renamed. {source}\nTo add a new chapter titled \"{title}\", write it: {write}.",
                      f"⚠️ rename: {source.splitlines()[0]}", retryable=True)
    chapters = ctx.document.chapters()
    holders = [i for i, c in enumerate(chapters) if c["id"] != source["id"] and title_key(c["title"]) == title_key(title)]
    holder_index = holders[0] if holders else -1
    if replace and len(holders) > 1:
        return result(False, f'{len(holders)} other chapters are titled "{title}", so it is not clear which one {cite_chapter(source)} should replace; nothing changed. '
                             "Rename that one first so its title is unique, then call again.",
                      f"⚠️ rename of {cite_chapter(source)} refused — the title is ambiguous", retryable=True)

    if holder_index == -1 or not replace:
        # Titles may repeat (titleSync.ts: a title IS the leading heading), so a title another chapter
        # has is no refusal; replace=true is the one way to make this chapter take that one's place.
        if user_edited(ctx, source["id"]):
            return edited_meanwhile(ctx, source)
        pending = heading_under_review(stored_content(ctx, source["id"]))
        if pending and source["id"] not in ctx.run.created:
            # A heading change still under review — this run's or an earlier turn's (every pending change is
            # the assistant's): rewrite it there and leave the title. Accept makes the title follow
            # (titleFollowingHeading); Reject keeps the old heading and the old title.
            # Problem: refusing an earlier turn's pending heading failed 51 renames in one live turn, after the
            # previous turn had inserted each chapter's <h1> as a diff; only the user could unblock it.
            # Fix: the rewrite stays inside the one pending change, so Reject still restores what was there.
            stored = stored_content(ctx, source["id"])
            # A heading that is itself a pending insertion: the reviewed content has no leading <h1>, so the
            # title does not follow one yet — it takes the new name now, and Reject keeps it (review of PR 165).
            inserted = reviewed_h1_text(stored) is None
            renamed_now = ""
            if inserted and source["title"] != title:
                renamed_now = f' The chapter is titled "{title}" now: the heading is new, so Reject removes it and leaves that title.'
            accepted = resolve_diff_markup_in_html(stored, "accept")
            if reviewed_h1_text(accepted) == js_trim(title):
                if renamed_now:
                    ctx.document.rename(source["id"], title)
                    touch(ctx, {**source, "title": title}, "renamed", 0, 0)
                return result(True, f"The first heading of {cite_chapter(source)} — your change, still waiting for the user's review — already reads \"{title}\". "
                                    + (renamed_now.strip() if renamed_now else "The title follows it when the user accepts the change."),
                              f'🏷 {cite_chapter(source)}: pending heading already "{title}"')
            if source["isStart"] and ctx.run.selection_attempted:
                # Kept as it was when the working copy of a selection turn's chapter started from the turn's
                # text (it now follows the stored chapter, chapter_state.doc_state); lifting it is a
                # separate change.
                return result(False, f"{cite_chapter(source)} has a selection rewrite in this turn and its heading change is still under review, "
                                     "so it was not renamed. Ask the user to accept or reject the changes first.",
                              f"⚠️ rename of {cite_chapter(source)} refused — selection rewrite under review", retryable=False)
            if not _rename_heading(ctx, source, title):
                # Nothing to rewrite in place (e.g. a pending block ahead of the heading): the plain refusal, as before.
                return result(False, f"{cite_chapter(source)} was not renamed: its first heading has a change still waiting for the user's review, "
                                     "and a chapter's title is that heading. Ask the user to accept or reject the heading change first, or rename it after.",
                              f"⚠️ rename of {cite_chapter(source)} refused — its heading is under review", retryable=False)
            touch(ctx, source, "edits", 1, 0)
            if renamed_now:
                ctx.document.rename(source["id"], title)
                touch(ctx, {**source, "title": title}, "renamed", 0, 0)
            return result(True,
                          f"The first heading of {cite_chapter(source)} — your change, still waiting for the user's review — now reads \"{title}\". "
                          + (renamed_now.strip() if renamed_now else "The title follows it when the user accepts the change."),
                          f'🏷 {cite_chapter(source)}: pending heading → "{title}"', retryable=False)
        if source["title"] != title:
            ctx.document.rename(source["id"], title)
            touch(ctx, {**source, "title": title}, "renamed", 0, 0)
        heading_moved = _rename_heading(ctx, source, title)
        note = " Its first heading now reads the new title too." if heading_moved else ""
        shared = ""
        if holder_index != -1:
            other = chapters[holder_index]
            shared = (f' #{holder_index + 1} "{other["title"]}" has the same title.'
                      + (f" If {cite_chapter(source)} was meant as a rewrite of it, call rename_chapter again with replace=true: its text takes "
                         f"#{holder_index + 1}'s place and {cite_chapter(source)} is removed." if source["id"] in ctx.run.created else ""))
        if source["title"] == title:
            return result(True, f"{cite_chapter(source)} already has that title.{note}{shared}", f"✏️ {cite_chapter(source)} already so titled")
        return result(True, f'Renamed #{source["number"]} from "{source["title"]}" to "{title}".{note}{shared}',
                      f'🏷 renamed #{source["number"]} "{source["title"]}" → "{title}"')

    holder = {**chapters[holder_index], "number": holder_index + 1}
    holder_target: Target = {"id": holder["id"], "title": holder["title"], "number": holder["number"], "isStart": holder["id"] == ctx.document.start_id}

    def refuse(content: str, why: str) -> Dict[str, Any]:
        return result(False, content, f"⚠️ {cite_chapter(source)} did not replace #{holder['number']} — {why}", retryable=False)

    if source["id"] not in ctx.run.created or user_edited(ctx, source["id"]):
        return refuse(f"Only a chapter you created in this turn can take another chapter's place; {cite_chapter(source)} was not, so nothing changed. To rewrite #{holder['number']}, write to it.", "not created this turn")
    if holder_target["isStart"] and ctx.run.selection_attempted:
        return refuse(f"#{holder['number']} has a selection rewrite in this turn; replacing its text would overwrite it.", "it has a selection rewrite")

    if user_edited(ctx, holder["id"]):
        return edited_meanwhile(ctx, holder_target)
    text = doc_state(ctx, source).html
    if is_blank_content(text):
        return refuse(f"{cite_chapter(source)} is empty: there is no text to move.", "it is empty")

    was_open = ctx.document.open_id() == source["id"]
    st = doc_state(ctx, holder_target)
    st.html = content_with_renamed_heading(text, holder["title"]) or text
    st.dirty = True
    commit_doc(ctx, holder_target, st)
    ctx.run.html_shown.add(holder["id"])
    touch(ctx, holder_target, "rewrite", 1, 0)

    remove_chapter(ctx, source["id"])
    if was_open:
        open_for_writing(ctx, holder["id"])

    holder_now = next((i for i, c in enumerate(ctx.document.chapters()) if c["id"] == holder["id"]), -1) + 1
    after = len(chapters) - source["number"]
    return result(True,
                  f'#{holder_now} "{holder["title"]}" now has the text of {cite_chapter(source)} ({chapter_chars(st.html)} characters), {review_phrase(ctx, "as a change the user reviews", "applied directly")}; {cite_chapter(source)} was removed.'
                  + (f" The {after} chapter(s) after #{source['number']} moved up by one." if after > 0 else ""),
                  f'🔀 #{source["number"]} "{source["title"]}" → replaced #{holder_now} "{holder["title"]}"')


rename_chapter_tool = Tool(
    name="rename_chapter",
    description="Rename an existing chapter. Rename only a chapter the user asked you to rename, or one you added in this turn. "
                "It never adds a chapter: a new chapter is added by writing it (new_chapter).",
    parameters={"type": "object", "properties": {
        "chapter": {"type": "string", "description": "The chapter to rename: its number in the CHAPTER INDEX, or its exact title."},
        "title": {"type": "string", "description": "The new title."},
        "replace": {"type": "boolean", "description": "Only for a chapter you added in this turn, when another chapter already has this title because that is the one you meant to rewrite: true moves this chapter's text into it (in place, as a change the user reviews) and removes this chapter, so nothing is written again."},
    }, "required": ["chapter", "title"]},
    kind="write", run_last=True, parse=_rename_parse, execute=_rename_execute,
)
