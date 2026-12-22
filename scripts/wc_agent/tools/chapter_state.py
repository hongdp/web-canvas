"""The chapter state every write tool works through.

Which chapter a reference names (targets, with the numbers of the reply being
executed), the run's working copy of a chapter (DocState) against what the
store holds, whether the user changed a chapter meanwhile, and how a change is
committed: as a diff for review, or as text when review is off. The tools
themselves are in document_writes, book_reads, paragraph_moves, web_save,
polish_chapter and view_images.
"""
import re
from typing import Any, Dict, List, Optional, Union

from wc_text.chapters import cite_chapter, resolve_chapter
from wc_text.context_ledger import hash_content
from wc_text.diff import diff_html, strip_diff_markup
from wc_text.diff_resolution import resolve_diff_markup_in_html
from wc_text.jsstr import js_trim
from wc_text.llm_context import html_to_plain_text
from wc_text.paragraphs import is_text_rewritable_html
from wc_text.text import balanced_write, is_blank_content
from wc_text.title_sync import title_following_heading

from ..types import DocState, ToolContext, result
from .selection_anchor import follow_placement

Target = Dict[str, Any]  # {id, title, number, isStart}


# ── Targets ──────────────────────────────────────────────────────────────────

def is_new_chapter_ref(ref: Any) -> bool:
    return isinstance(ref, dict) and isinstance(ref.get("create"), str) and js_trim(ref["create"]) != ""


def title_key(title: str) -> str:
    return re.sub(r"\s+", "", title)


_CHAPTER_MARKER_RE = re.compile(r"^(第[零〇一二三四五六七八九十百千两\d]+[章节回卷部集篇]|chapter\s*\d+|ch\.?\s*\d+|序章|楔子|尾声|后记)", re.I)


def _loose_key(title: str) -> str:
    # JS: lowercased, whitespace/punctuation/symbols removed (\p{P}\p{S}).
    return "".join(ch for ch in title.lower() if not (ch.isspace() or _is_punct_or_symbol(ch)))


def _is_punct_or_symbol(ch: str) -> bool:
    import unicodedata
    return unicodedata.category(ch)[0] in ("P", "S")


def _bigrams(text: str) -> List[str]:
    return [text[i:i + 2] for i in range(len(text) - 1)]


def _title_similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0
    pool = list(y)
    shared = 0
    for g in x:
        if g in pool:
            shared += 1
            pool.remove(g)
    return 2 * shared / (len(x) + len(y))


def similar_chapters(title: str, exclude_id: str, chapters: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    key = _loose_key(title)
    m = _CHAPTER_MARKER_RE.search(js_trim(title))
    marker = re.sub(r"\s+", "", m.group(1)).lower() if m else None
    out = []
    for i, c in enumerate(chapters):
        if c["id"] == exclude_id:
            continue
        other = _loose_key(c["title"])
        if not other or not key:
            continue
        om = _CHAPTER_MARKER_RE.search(js_trim(c["title"]))
        other_marker = re.sub(r"\s+", "", om.group(1)).lower() if om else None
        if marker is not None and other_marker is not None and marker != other_marker:
            continue
        similar = ((marker is not None and marker == other_marker)
                   or (min(len(key), len(other)) >= 2 and (other in key or key in other))
                   or _title_similarity(key, other) >= 0.6)
        if similar:
            out.append({"number": i + 1, "title": c["title"]})
    return out[:3]


def open_for_writing(ctx: ToolContext, doc_id: str) -> None:
    selection_pending = ctx.selection.range() is not None and not ctx.run.selection_applied
    if not selection_pending and not ctx.document.user_moved() and ctx.document.open_id() != doc_id:
        ctx.document.open(doc_id)


def _renamed_chapter(title: Any, ctx: ToolContext) -> Optional[Target]:
    """The chapter a write without review renamed from this title, while no chapter has the title now."""
    if not isinstance(title, str):
        return None
    doc_id = ctx.run.renamed_from.get(title_key(js_trim(title)))
    # Checked before the book is listed: almost no reference is a renamed chapter's old title, and this
    # runs for every write and every streamed preview.
    if doc_id is None:
        return None
    chapters = ctx.document.chapters()
    if any(title_key(c["title"]) == title_key(js_trim(title)) for c in chapters):
        return None
    index = next((i for i, c in enumerate(chapters) if c["id"] == doc_id), -1)
    if index < 0:
        return None
    return {"id": doc_id, "title": chapters[index]["title"], "number": index + 1, "isStart": doc_id == ctx.document.start_id}


def claim_new_chapter(title: str, ctx: ToolContext) -> Union[Target, str]:
    # Only a chapter this run created answers to its old title here: a new_chapter named like an EXISTING
    # chapter's old title is a new chapter, never a write over the one its heading renamed.
    renamed = _renamed_chapter(title, ctx)
    if renamed is not None and renamed["id"] in ctx.run.created:
        return renamed
    chapters = ctx.document.chapters()
    same = [i for i, c in enumerate(chapters) if title_key(c["title"]) == title_key(title)]
    if len(same) > 1:
        return (f'{len(same)} chapters are titled "{js_trim(title)}" — name the one you mean by its number instead:\n'
                + "\n".join(f'#{i + 1} "{chapters[i]["title"]}"' for i in same))
    for index, chapter in enumerate(chapters):
        if title_key(chapter["title"]) == title_key(title):
            if chapter["id"] not in ctx.run.created and is_blank_content(chapter["content"]):
                ctx.run.html_shown.add(chapter["id"])
                ctx.run.in_context.add(chapter["id"])
                ctx.run.known.setdefault(chapter["id"], chapter["content"])
                open_for_writing(ctx, chapter["id"])
            return {"id": chapter["id"], "title": chapter["title"], "number": index + 1, "isStart": chapter["id"] == ctx.document.start_id}
    doc_id = ctx.document.create(js_trim(title))
    after = ctx.document.chapters()
    number = next((i for i, c in enumerate(after) if c["id"] == doc_id), -1) + 1
    ctx.run.created.add(doc_id)
    ctx.run.html_shown.add(doc_id)
    ctx.run.in_context.add(doc_id)
    ctx.run.known[doc_id] = after[number - 1]["content"] if number > 0 else ""
    ctx.run.touched[doc_id] = {"documentId": doc_id, "titleAtRun": js_trim(title), "kind": "created", "changes": 0, "failed": 0}
    open_for_writing(ctx, doc_id)
    return {"id": doc_id, "title": js_trim(title), "number": number, "isStart": False}


_NUMBER_REF = re.compile(r"^\s*#?\s*\d+\s*$")


def resolve_as_numbered(ref: Any, ctx: ToolContext, chapters: List[Dict[str, Any]]) -> Union[Dict[str, Any], str]:
    """A chapter reference whose NUMBER means the book as the running reply saw it (RunState.reply_numbering).

    Problem: a reply's calls run in order (deletions last), and one that inserts, moves or deletes a chapter
      shifts the numbers after it — so a later call of the same reply, written before any result came back,
      named the chapter that had moved into its number: delete_chapter("5") after an empty #3 went deleted
      the old #6 unasked; an edit or a rename landed on the wrong chapter (review of PR 177 / 179).
    Fix: a number resolves through the reply's snapshot to the chapter it named, then to that chapter's
      position now. A chapter this reply already deleted is named as such; a number past the reply's book
      (a chapter it created) and every title resolve against the book as it is now.
    """
    seen = ctx.run.reply_numbering
    numeric = isinstance(ref, (int, float)) and not isinstance(ref, bool) and float(ref).is_integer()
    if seen and (numeric or (isinstance(ref, str) and _NUMBER_REF.match(ref))):
        n = int(ref) if numeric else int(re.sub(r"[#\s]", "", ref))
        if 1 <= n <= len(seen):
            index = next((i for i, c in enumerate(chapters) if c["id"] == seen[n - 1]), -1)
            if index == -1:
                return f"#{n} was already deleted in this reply."
            return {**chapters[index], "number": index + 1}
    return resolve_chapter(ref, chapters)


def position_as_seen(position: Optional[int], ctx: ToolContext) -> Optional[int]:
    """An after_chapter POSITION (0 = first) as the running reply meant it: after the chapter that was
    #position then, wherever it is now. 0, a position past the reply's book, or a chapter gone: as given."""
    seen = ctx.run.reply_numbering
    if not seen or position is None or position <= 0 or position > len(seen):
        return position
    index = next((i for i, c in enumerate(ctx.document.chapters()) if c["id"] == seen[position - 1]), -1)
    return position if index == -1 else index + 1


def resolve_target(ref: Any, ctx: ToolContext) -> Union[Target, str]:
    if is_new_chapter_ref(ref):
        return claim_new_chapter(ref["create"], ctx)
    chapters = ctx.document.chapters()
    if ref is None or ref == "":
        index = next((i for i, c in enumerate(chapters) if c["id"] == ctx.document.start_id), -1)
        if index == -1:
            return "The chapter this turn started on no longer exists."
        return {"id": chapters[index]["id"], "title": chapters[index]["title"], "number": index + 1, "isStart": True}
    renamed = _renamed_chapter(ref, ctx)
    if renamed is not None:
        return renamed
    resolved = resolve_as_numbered(ref, ctx, chapters)
    if isinstance(resolved, str):
        return resolved
    return {"id": resolved["id"], "title": resolved["title"], "number": resolved["number"], "isStart": resolved["id"] == ctx.document.start_id}


def stored_content(ctx: ToolContext, doc_id: str) -> str:
    return next((c["content"] for c in ctx.document.chapters() if c["id"] == doc_id), "")


def _selection_turn(ctx: ToolContext) -> bool:
    return bool(ctx.selection.original_text())


def doc_state(ctx: ToolContext, target: Target) -> DocState:
    """The run's working copy of a chapter, started from what is stored.

    Problem: the start chapter of a selection turn started from the turn's original text, so once
      the selection rewrite had landed a working copy of it would have diffed the rewrite away — and
      edit_paragraphs (and every other tool going through here) had to refuse that chapter for the
      rest of the turn. A repair of a bad selection rewrite by paragraph number was impossible.
    Root Cause: a leftover from the tab's loop, where the stored copy could hold a half-streamed
      preview. On the server the preview never reaches the store: stored is what the run wrote.
    Fix: every chapter starts from its stored content, and a selection turn's local writes
      (commit_local) rebase the copy on what they stored. Its review base is still the rejected
      reading of the text confirmed when the turn began (_turn_review_base), so nothing pending is
      accepted unasked.
    """
    st = ctx.run.docs.get(target["id"])
    if st is None:
        original = stored_content(ctx, target["id"])
        st = DocState(original=original, review_base=_turn_review_base(ctx, target["id"], original),
                      html=strip_diff_markup(original), dirty=False)
        ctx.run.docs[target["id"]] = st
        ctx.run.known[target["id"]] = original
    return st


def _rejected(html: str) -> str:
    base = strip_diff_markup(html)
    return html if base == html else resolve_diff_markup_in_html(html, "reject")


def _turn_review_base(ctx: ToolContext, doc_id: str, stored: str) -> str:
    """The confirmed text a chapter's writes are diffed from: its rejected reading when the run first
    holds it. For a selection turn's chapter, which only this run writes, that is the turn's original
    even after the run's own local writes: re-reading it from a stored diff would bake in what
    diff_html cannot express (the text of several removed paragraphs joined into one deletion)."""
    if doc_id == ctx.document.start_id and _selection_turn(ctx):
        return _rejected(ctx.document.original)
    return _rejected(stored)


def user_edited(ctx: ToolContext, doc_id: str) -> bool:
    if doc_id == ctx.document.start_id and _selection_turn(ctx):
        return False
    known = ctx.run.known.get(doc_id)
    if known is None:
        return False
    stored = stored_content(ctx, doc_id)
    if stored == known:
        return False
    if not _review_resolved(known, stored):
        return True
    _adopt_reviewed(ctx, doc_id, stored)
    return False


def _accepted_text_key(html: str) -> str:
    return re.sub(r"\s+", "", html_to_plain_text(strip_diff_markup(html)))


_INLINE_TAG = re.compile(r"<(strong|b|em|i|u|s|code|a|mark)\b", re.IGNORECASE)
_INLINE_ALIAS = {"b": "strong", "i": "em"}


def _inline_key(html: str) -> str:
    return ",".join(
        _INLINE_ALIAS.get(m.group(1).lower(), m.group(1).lower())
        for m in _INLINE_TAG.finditer(strip_diff_markup(html))
    )


def _review_resolved(known: str, stored: str) -> bool:
    """Accepting a pending diff, or the editor re-spelling the same reading,
    is not an edit: same text, same inline
    formatting."""
    return _accepted_text_key(known) == _accepted_text_key(stored) and _inline_key(known) == _inline_key(stored)


def _adopt_reviewed(ctx: ToolContext, doc_id: str, stored: str) -> None:
    ctx.run.known[doc_id] = stored
    _rebase(ctx, doc_id, stored)


def _rebase(ctx: ToolContext, doc_id: str, stored: str, review_base: Optional[str] = None) -> None:
    """The run's working copy of a chapter (if it has one) starts over from `stored`, diffed from
    `review_base` (default: the rejected reading of `stored`)."""
    st = ctx.run.docs.get(doc_id)
    if st is None:
        return
    st.original = stored
    st.review_base = _rejected(stored) if review_base is None else review_base
    st.html = strip_diff_markup(stored)


def forget_chapter(ctx: ToolContext, doc_id: str) -> None:
    ctx.run.docs.pop(doc_id, None)
    ctx.run.html_shown.discard(doc_id)
    ctx.run.known.pop(doc_id, None)
    ctx.run.pending_rewrites.pop(doc_id, None)
    ctx.run.rewrite_loss_warned.discard(doc_id)
    ctx.run.opaque_writes.discard(doc_id)


def remove_chapter(ctx: ToolContext, doc_id: str) -> None:
    """Delete a chapter from the book and from everything the run holds about it."""
    ctx.document.remove(doc_id)
    forget_chapter(ctx, doc_id)
    ctx.run.created.discard(doc_id)
    ctx.run.in_context.discard(doc_id)
    ctx.run.touched.pop(doc_id, None)


def edited_meanwhile(ctx: ToolContext, target: Target) -> Dict[str, Any]:
    forget_chapter(ctx, target["id"])
    return result(False,
                  f"The user edited {cite_chapter(target)} while you were working, so your copy of it is out of date and this change was NOT applied. "
                  f"Read it again (read with chapters=[{target['number']}] and format=\"html\") and make the change on its current text, keeping the user's edits.",
                  f"⚠️ {cite_chapter(target)} was edited by the user meanwhile — not written", retryable=True)


def snapshot_once(ctx: ToolContext, target: Target, direct: bool) -> None:
    """The version kept before the run first changes a chapter.

    The start chapter is skipped while its write lands as a diff: the tab saved a
    version when the request was sent, and Reject undoes the rest. A write that
    lands as text has no Reject, and that tab version is stale for a queued run,
    a steer, or a step after the user edited — so a direct
    write snapshots the start chapter too, once per run.
    """
    if target["id"] in ctx.run.created or target["id"] in ctx.run.snapshotted or (target["isStart"] and not direct):
        return
    ctx.document.snapshot(target["id"], f'Auto-save before the assistant changed "{target["title"]}"')
    ctx.run.snapshotted.add(target["id"])


def commit_doc(ctx: ToolContext, target: Target, st: DocState) -> None:
    if st.dirty:
        # Problem: a write whose HTML left a block open (a rewrite ending "<p>text", a REPLACE or a
        #   new paragraph missing its "</p>") was stored that way, and everything after the open
        #   block read as part of it. Root Cause: neither the edit splice nor diff_html closes
        #   elements. Fix: what the write left open is closed as a browser would (balanced_write).
        st.html = balanced_write(st.original, st.html)
        snapshot_once(ctx, target, applies_directly(ctx, st.original))
    if applies_directly(ctx, st.original):
        before = stored_content(ctx, target["id"])
        commit_html(ctx, target["id"], st.html if st.dirty else st.original)
        if st.dirty:
            _title_follows_heading(ctx, target, before, st.html)
        return
    if st.dirty and not ctx.run.review_edits:
        _note_kept_for_review(ctx, target)
    commit_html(ctx, target["id"], diff_html(st.review_base, st.html) if st.dirty else st.original)


def set_review_mode(ctx: ToolContext, review_edits: bool) -> None:
    """Switch a paused run's review mode (a resume or an answer carrying the chat input's switch).

    Problem: each chapter's working copy keeps the text from the run's first touch, so a mode
      change mid-run would turn on→off accept the run's earlier hunks unasked on the next write
      (its original had no markup), and off→on re-mark plain writes as rejectable.
    Fix: every chapter the run holds is rebased on its stored text — the run's own pending hunks
      then count as markup to keep (applies_directly), and plain writes as the reviewed base.
    """
    if ctx.run.review_edits == review_edits:
        return
    ctx.run.review_edits = review_edits
    for doc_id in list(ctx.run.docs):
        stored = stored_content(ctx, doc_id)
        known = ctx.run.known.get(doc_id)
        # A chapter the user edited during the pause is left as the run knew it, so the next
        # write to it is refused as edited meanwhile instead of overwriting their text.
        if known is None or known == stored or _review_resolved(known, stored):
            _adopt_reviewed(ctx, doc_id, stored)


def commit_local(ctx: ToolContext, target: Target, marked: str) -> None:
    """A selection turn's write, already marked up as a diff against the stored chapter
    (apply_edit_blocks_locally): with review off it lands accepted, as commit_doc's writes do."""
    # Problem: a selection rewrite that landed as text (review off) before the chapter had a working
    #   copy left set_review_mode nothing to rebase; when review was then switched on, the next write
    #   through doc_state (edit_paragraphs) created the copy with the turn's text as its review base,
    #   and the rewrite already applied as text became a pending change that Reject would undo.
    # Root Cause: the working copy was created lazily, by the first write that went through it.
    # Fix: every local write first makes sure the chapter has its working copy (doc_state, with the
    #   turn's confirmed text as its review base, as it would have been made later), so a mode change
    #   always finds it and rebases it on what was stored. Only selection turns write here.
    doc_state(ctx, target)
    # Decided on the stored chapter, not the turn's start text: after a mode change the run's
    # earlier selection hunks are pending there, and must not be accepted unasked.
    if applies_directly(ctx, stored_content(ctx, target["id"])):
        snapshot_once(ctx, target, True)
        before = stored_content(ctx, target["id"])
        written = resolve_diff_markup_in_html(marked, "accept")
        commit_html(ctx, target["id"], written)
        _title_follows_heading(ctx, target, before, written)
    else:
        if not ctx.run.review_edits:
            _note_kept_for_review(ctx, target)
        commit_html(ctx, target["id"], marked)
    # The working copy follows: the next write through doc_state (edit_paragraphs) starts from
    # what was just stored, selection rewrite included, still diffed from the review base it has.
    # Problem: the base was recomputed here as the turn's confirmed text, so after a mode change
    #   (set_review_mode, off→on) a local write threw away the base that change had adopted, and the
    #   next working-copy write re-marked the writes already applied as text as pending — Reject would
    #   have undone them. Root Cause: the base was always derived again instead of kept.
    # Fix: keep the working copy's own review base: doc_state set it to the turn's confirmed text, and
    #   only set_review_mode replaces it, on purpose.
    _rebase(ctx, target["id"], stored_content(ctx, target["id"]), doc_state(ctx, target).review_base)


def applies_directly(ctx: ToolContext, original: str) -> bool:
    """A write lands as text, with no diff: the writer turned review off and the chapter holds no
    change still waiting for review.

    Problem: the accepted reading a write starts from (DocState.html) has an earlier turn's pending
      hunks already applied, so committing it as text accepted them — a pending deletion dropped,
      a pending addition made permanent — with no Accept from the writer.
    Fix: a chapter with pending markup keeps the diff for this write too, and the result says so.
    """
    return not ctx.run.review_edits and strip_diff_markup(original) == original


def _note_kept_for_review(ctx: ToolContext, target: Target) -> None:
    ctx.run.kept_for_review = True
    note = (f"{cite_chapter(target)} has changes still waiting for the user's review, so this change was added to them "
            "as a diff for review instead of being applied directly.")
    if note not in ctx.run.notes:
        ctx.run.notes.append(note)


def review_phrase(ctx: ToolContext, reviewed: str, direct: str) -> str:
    """Result wording that matches what this call did (tool descriptions stay fixed for the cache): the
    review wording when review is on, or when any chapter it wrote was kept as a diff (applies_directly)."""
    return reviewed if ctx.run.review_edits or ctx.run.kept_for_review else direct


def _title_follows_heading(ctx: ToolContext, target: Target, before: str, after: str) -> None:
    """A write applied without review that changed the chapter's leading <h1> renames the chapter:
    the title is the reviewed leading heading (title_following_heading, the rule titleSync.ts
    applies on the client when the change is accepted). An untouched heading never touches it."""
    chapters = ctx.document.chapters()
    current = next((c for c in chapters if c["id"] == target["id"]), None)
    if current is None:
        return
    heading = title_following_heading(before, after, current["title"])
    if heading is None:
        return
    ctx.document.rename(target["id"], heading)
    ctx.run.renamed_from[title_key(current["title"])] = target["id"]
    prev = ctx.run.touched.get(target["id"])
    touch(ctx, {**target, "title": prev["titleAtRun"] if prev else current["title"]}, "renamed", 0, 0)
    ctx.run.notes.append(f'Its first heading changed, so the chapter is now titled "{heading}" (it was "{current["title"]}").')


def commit_html(ctx: ToolContext, doc_id: str, html: str) -> None:
    ctx.document.commit(doc_id, html)
    stored = ctx.run.known[doc_id] = stored_content(ctx, doc_id)
    # A landed selection rewrite is followed through every write to its chapter, so a rewrite sent
    # again replaces it where it is (selection_anchor; the selection's writes record it afresh).
    if ctx.run.selection_anchor is not None and doc_id == ctx.document.start_id:
        ctx.run.selection_anchor = follow_placement(ctx.run.selection_anchor, strip_diff_markup(stored))


_RANK = {"created": 4, "rewrite": 3, "polished": 2, "selection": 1, "edits": 0, "renamed": -1}


def touch(ctx: ToolContext, target: Target, kind: str, changes: int, failed: int) -> None:
    prev = ctx.run.touched.get(target["id"])
    if target["id"] in ctx.run.created:
        next_kind = "created"
    elif prev and _RANK[prev["kind"]] > _RANK[kind]:
        next_kind = prev["kind"]
    else:
        next_kind = kind
    ctx.run.touched[target["id"]] = {
        "documentId": target["id"], "titleAtRun": target["title"], "kind": next_kind,
        "changes": (prev["changes"] if prev else 0) + changes, "failed": (prev["failed"] if prev else 0) + failed,
    }


def open_if_created(ctx: ToolContext, target: Target) -> None:
    if target["id"] in ctx.run.created:
        open_for_writing(ctx, target["id"])


def seen_enough_to_rewrite(ctx: ToolContext, doc_id: str, accepted_html: str) -> bool:
    """The HTML this run, or the whole current text of a plain chapter (§0.11)."""
    if doc_id in ctx.run.html_shown:
        return True
    seen = ctx.run.text_seen.get(doc_id)
    return seen is not None and seen == hash_content(accepted_html) and is_text_rewritable_html(accepted_html)


def preview_rewrite(ctx: ToolContext, chapter_ref: Any, html: str) -> None:
    open_before = ctx.document.open_id()
    target = resolve_target(chapter_ref, ctx)
    chars = f"{len(html_to_plain_text(html)):,}"
    if isinstance(target, str):
        name = chapter_ref["create"] if is_new_chapter_ref(chapter_ref) else str(chapter_ref)
        ctx.ui.progress(f'✍️ "{name}" … {chars} chars')
        return
    if not user_edited(ctx, target["id"]):
        open_if_created(ctx, target)
    # The running count shows whether or not the text paints on screen.
    ctx.ui.progress(f"✍️ {cite_chapter(target)} … {chars} chars")
    if ctx.document.open_id() != target["id"] or user_edited(ctx, target["id"]):
        return
    if open_before != target["id"]:
        return
    ctx.editor.preview_document(html)
