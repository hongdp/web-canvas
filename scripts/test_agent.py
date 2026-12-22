"""The server-side agent loop and tools (wc_agent) against an in-memory book."""
import asyncio
import json
from typing import Any, Dict, List, Optional

import pytest

from wc_agent.registry import Tool, ToolRegistry
from wc_agent.run import AgentRun, StepOutput
from wc_agent.tools.book_reads import BOOK_TOOLS, read_chapter_tool
from wc_agent.tools.chapter_state import similar_chapters, user_edited
from wc_agent.tools.document_writes import DOCUMENT_WRITE_TOOLS
from wc_agent.types import ToolContext, create_run_state
from wc_text.diff import strip_diff_markup
from wc_text.policy import DEFAULT_BUDGETS, DEFAULT_POLICY
from wc_text.stream_handlers import NO_ACTION_RETRY_INSTRUCTION


class FakeBook:
    """Every port over one in-memory book: no editor, no store, every call recorded."""

    def __init__(self, original: str, chapters: Optional[List[Dict[str, Any]]] = None, selected_text: str = "",
                 in_context: Optional[List[str]] = None) -> None:
        self.book: List[Dict[str, Any]] = [{"id": "doc-1", "title": "Chapter 1", "content": original}, *(chapters or [])]
        self.writes: List[Dict[str, str]] = []
        self.snapshots: List[str] = []
        self.opened: List[str] = []
        self.removed: List[str] = []
        self.progress: List[Optional[str]] = []
        self.previews: List[str] = []
        self.selection_previews: List[str] = []
        self.open_id = "doc-1"
        self.moved = False
        self.created = 0
        self.selected_text = selected_text
        book = self

        class Document:
            start_id = "doc-1"
            original = ""

            def chapters(self):
                return [dict(c) for c in book.book]

            def open_id(self):
                return book.open_id

            def user_moved(self):
                return book.moved

            def commit(self, doc_id, html):
                book.writes.append({"id": doc_id, "html": html})
                ch = next((c for c in book.book if c["id"] == doc_id), None)
                if ch:
                    ch["content"] = html

            def open(self, doc_id):
                book.open_id = doc_id
                book.opened.append(doc_id)

            def create(self, title):
                book.created += 1
                doc_id = f"new-{book.created}"
                book.book.append({"id": doc_id, "title": title, "content": "<p></p>"})
                return doc_id

            def move(self, doc_id, index):
                ch = next((c for c in book.book if c["id"] == doc_id), None)
                if ch:
                    book.book.remove(ch)
                    book.book.insert(max(0, min(index, len(book.book))), ch)

            def rename(self, doc_id, title):
                ch = next((c for c in book.book if c["id"] == doc_id), None)
                if ch:
                    ch["title"] = title

            def remove(self, doc_id):
                book.removed.append(doc_id)
                book.book = [c for c in book.book if c["id"] != doc_id]
                if book.open_id == doc_id:
                    book.open_id = book.book[0]["id"] if book.book else ""

            def snapshot(self, doc_id, label):
                book.snapshots.append(doc_id)

        class Editor:
            def preview_document(self, html):
                book.previews.append(html)

            def preview_selection(self, html):
                book.selection_previews.append(html)

            def discard_preview(self):
                pass

        class Selection:
            def range(self):
                return True if book.selected_text else None

            def original_text(self):
                return book.selected_text

        class Images:
            def __init__(self):
                self.registered = []

            def preserve(self, h):
                return h

            def restore(self, h):
                return h

            def register(self, data_url, alt=""):
                self.registered.append({"dataUrl": data_url, "alt": alt})
                return f"{{{{IMAGE_PLACEHOLDER_{len(self.registered) - 1}}}}}"

        class Ui:
            def progress(self, line):
                book.progress.append(line)

            def writing(self, doc_id):
                pass

        document = Document()
        document.original = original
        self.ctx = ToolContext(document, Editor(), Selection(), Images(), Ui(),
                               create_run_state("doc-1", in_context, original))

    def user_edits(self, doc_id: str, html: str) -> None:
        ch = next(c for c in self.book if c["id"] == doc_id)
        ch["content"] = html

    def last_write(self, doc_id: str) -> Optional[str]:
        return next((w["html"] for w in reversed(self.writes) if w["id"] == doc_id), None)


def run_tool(tool: Tool, args: Dict[str, Any], ctx: ToolContext, call: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    inv = {"id": "x", "name": tool.name, "args": args, "source": "native", **(call or {})}
    return asyncio.run(tool.invoke(inv, ctx))


# ── writes ────────────────────────────────────────────────────────────────────

def test_second_edit_matches_text_the_first_wrote():
    fake = FakeBook("<p>alpha</p>")
    update, edit, _ = DOCUMENT_WRITE_TOOLS
    assert run_tool(edit, {"edits": [{"search": "<p>alpha</p>", "replace": "<p>beta</p>"}]}, fake.ctx)["ok"]
    out = run_tool(edit, {"edits": [{"search": "<p>beta</p>", "replace": "<p>gamma</p>"}]}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-1")) == "<p>gamma</p>"
    assert "diff-deletion" in fake.last_write("doc-1")


def test_a_chapter_with_only_a_picture_paragraph_is_rewritten_from_its_text_read():
    pictures = '<p>一。</p><p>二。</p><p><img src="data:image/png;base64,AAA" width="600" style=""> <img src="data:image/png;base64,BBB"></p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-9", "title": "有图", "content": pictures}])
    read = run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert "a rewrite may leave them out" in read["content"] and 'read it with format="html" first' not in read["content"]
    out = run_tool(DOCUMENT_WRITE_TOOLS[0], {"chapter": "2", "html": "<p>一，改。</p><p>二，改。</p><p>[image] [image]</p>"}, fake.ctx)
    assert out["ok"], out
    written = strip_diff_markup(fake.last_write("doc-9"))
    assert "一，改。" in written and "[image]" not in written and "base64,AAA" in written and "base64,BBB" in written


def test_replace_text_across_chapters_in_text_only():
    from wc_agent.tools.document_writes import replace_text_tool
    fake = FakeBook("<p>阿禾来了。</p>", chapters=[{"id": "doc-2", "title": "二", "content": '<p>阿禾和王小明。王小明笑了。</p><p><img alt="阿禾和王小明" src="x.png"></p>'}])
    expected = run_tool(replace_text_tool, {"find": "王", "replace": "李", "chapters": ["2"], "expect": 1}, fake.ctx)
    assert expected["ok"] is False and "there are 2" in expected["content"] and fake.writes == []
    out = run_tool(replace_text_tool, {"find": "阿禾", "replace": "阿棠", "chapters": ["all"]}, fake.ctx)
    assert out["ok"] and out["trace"] == "🔁 replaced 阿禾→阿棠: 2 in 2 chapters"
    assert strip_diff_markup(fake.last_write("doc-1")) == "<p>阿棠来了。</p>"
    assert 'alt="阿禾和王小明"' in fake.last_write("doc-2") and "阿棠和王小明" in strip_diff_markup(fake.last_write("doc-2"))
    regex = run_tool(replace_text_tool, {"find": "王(小.)", "replace": "李$1", "chapters": ["2"], "regex": True, "preview": True}, fake.ctx)
    assert regex["ok"] and "[王小明→李小明]" in regex["content"]


def test_the_running_count_shows_for_the_open_chapter_too():
    from wc_agent.tools.chapter_state import preview_rewrite
    from wc_agent.tools.document_writes import preview_selection_with_count
    fake = FakeBook("<p>old</p>")
    preview_rewrite(fake.ctx, None, "<p>春江潮水连海平</p>")
    assert fake.progress[-1] == '✍️ #1 "Chapter 1" … 7 chars' and fake.previews
    preview_selection_with_count(fake.ctx, "<p>重写后的文字</p>")
    assert fake.progress[-1] == "✍️ the selection … 6 chars"


def test_rewrite_guards_truncated_and_empty():
    fake = FakeBook("<p>alpha</p>")
    update = DOCUMENT_WRITE_TOOLS[0]
    out = run_tool(update, {"html": "<p>cut"}, fake.ctx, {"unclosed": True})
    assert out["ok"] is False and out["effects"]["canvasIssue"] == "truncated"
    assert fake.last_write("doc-1") == "<p>alpha</p>"
    out = run_tool(update, {"html": "   "}, fake.ctx)
    assert out["effects"] == {"producedNothing": True}


def test_edit_on_unread_chapter_is_refused_then_allowed_after_html_read():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}])
    edit = DOCUMENT_WRITE_TOOLS[1]
    out = run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>two</p>", "replace": "<p>TWO</p>"}]}, fake.ctx)
    assert out["ok"] is False and out["retryable"] is True and "not read yet" in out["trace"]
    assert run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)["ok"]
    out = run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>two</p>", "replace": "<p>TWO</p>"}]}, fake.ctx)
    assert out["ok"], out
    assert fake.snapshots == ["doc-2"]
    assert "TWO" in fake.last_write("doc-2")


def test_user_edit_meanwhile_refuses_the_write_and_keeps_their_text():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}])
    edit = DOCUMENT_WRITE_TOOLS[1]
    run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)
    fake.user_edits("doc-2", "<p>two, by the user</p>")
    out = run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>two</p>", "replace": "<p>TWO</p>"}]}, fake.ctx)
    assert out["ok"] is False and "edited by the user meanwhile" in out["trace"]
    assert fake.last_write("doc-2") is None


def test_accepting_the_review_diff_meanwhile_is_not_a_user_edit():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>one</p><p>two</p>"}])
    edit = DOCUMENT_WRITE_TOOLS[1]
    run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)
    assert run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>one</p>", "replace": "<p>ONE</p>"}]}, fake.ctx)["ok"]
    fake.user_edits("doc-2", "<p>ONE</p>\n<p>two</p>")
    out = run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>two</p>", "replace": "<p>TWO</p>"}]}, fake.ctx)
    assert out["ok"], out
    written = fake.last_write("doc-2")
    assert strip_diff_markup(written) == "<p>ONE</p><p>TWO</p>"
    assert "one" not in written


def test_an_accepted_copy_re_spelled_by_the_editor_is_not_a_user_edit():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>one</p><ul><li>two</li></ul>"}])
    edit = DOCUMENT_WRITE_TOOLS[1]
    run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)
    assert run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>one</p>", "replace": "<p>ONE</p>"}]}, fake.ctx)["ok"]
    fake.user_edits("doc-2", "<p>ONE</p><ul><li>two</li></ul>")
    assert user_edited(fake.ctx, "doc-2") is False
    fake.user_edits("doc-2", "<p>ONE</p><ul><li><p>two</p></li></ul><p></p>")
    assert user_edited(fake.ctx, "doc-2") is False
    fake.user_edits("doc-2", "<p><strong>ONE</strong></p><ul><li><p>two</p></li></ul><p></p>")
    assert user_edited(fake.ctx, "doc-2") is True


def test_rejecting_the_review_diff_meanwhile_is_still_a_user_edit():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>one</p><p>two</p>"}])
    edit = DOCUMENT_WRITE_TOOLS[1]
    run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)
    run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>one</p>", "replace": "<p>ONE</p>"}]}, fake.ctx)
    fake.user_edits("doc-2", "<p>one</p><p>two</p>")
    out = run_tool(edit, {"chapter": "2", "edits": [{"search": "<p>two</p>", "replace": "<p>TWO</p>"}]}, fake.ctx)
    assert out["ok"] is False and "edited by the user meanwhile" in out["trace"]


def test_new_chapter_is_created_by_the_write_and_rewrite_answers_differently():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第二章 进城", "content": "<p>two</p>"}])
    update = DOCUMENT_WRITE_TOOLS[0]
    out = run_tool(update, {"new_chapter": "第二章 入城", "html": "<p>new text</p>"}, fake.ctx)
    assert out["ok"] and "Created a NEW chapter" in out["content"] and "rename_chapter" in out["content"]
    assert fake.opened == ["new-1"] and strip_diff_markup(fake.last_write("new-1")) == "<p>new text</p>"
    out = run_tool(update, {"html": "<p>rewritten</p>"}, fake.ctx)
    assert "Rewrote the EXISTING chapter" in out["content"] and "No chapter was added" in out["content"]


def test_a_rewrite_for_a_missing_chapter_is_kept_and_placed_by_an_empty_new_chapter_write():
    """backend_authority.md §6.2: the text is not lost to a wrong number; an empty-html write confirms where it goes."""
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": "<p>two</p>"}])
    update = DOCUMENT_WRITE_TOOLS[0]
    out = run_tool(update, {"chapter": "7", "html": "<h1>第七章</h1><p>很长的正文。</p>"}, fake.ctx)
    assert out["ok"] is False and "There is no chapter #7" in out["content"] and "KEPT" in out["content"]
    assert out["trace"].startswith("📥 kept")
    assert fake.ctx.run.held_text["ref"] == "7"
    out = run_tool(update, {"new_chapter": "第七章", "html": ""}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("new-1")) == "<h1>第七章</h1><p>很长的正文。</p>"
    assert fake.ctx.run.held_text is None
    # Nothing kept any more: an empty html is the old refusal.
    out = run_tool(update, {"new_chapter": "第八章", "html": ""}, fake.ctx)
    assert out["ok"] is False and "empty html" in out["content"]


def test_kept_text_can_go_to_an_existing_chapter_under_the_usual_rules():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": "<p>two</p>"}])
    update = DOCUMENT_WRITE_TOOLS[0]
    run_tool(update, {"chapter": "第九章", "html": "<p>kept</p>"}, fake.ctx)
    assert fake.ctx.run.held_text is not None
    out = run_tool(update, {"chapter": "2", "html": ""}, fake.ctx)
    assert out["ok"] is False and "not rewritten" in out["content"]   # not read: refused, and still kept
    assert fake.ctx.run.held_text is not None
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert run_tool(update, {"chapter": "2", "html": ""}, fake.ctx)["ok"]
    assert strip_diff_markup(fake.last_write("doc-2")) == "<p>kept</p>"


def test_a_cut_off_rewrite_for_a_missing_chapter_is_not_kept():
    fake = FakeBook("<p>alpha</p>")
    out = run_tool(DOCUMENT_WRITE_TOOLS[0], {"chapter": "5", "html": "<p>half"}, fake.ctx, {"unclosed": True})
    assert "KEPT" not in out["content"] and fake.ctx.run.held_text is None


def test_new_chapter_title_of_an_unread_chapter_is_refused():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}])
    out = run_tool(DOCUMENT_WRITE_TOOLS[0], {"new_chapter": "Chapter 2", "html": "<p>x</p>"}, fake.ctx)
    assert out["ok"] is False and "not overwritten" in out["trace"]
    assert fake.last_write("doc-2") is None and fake.created == 0


def test_a_selection_rewrite_inside_a_paragraph_drops_the_tags_line_breaks():
    # <selection_replace>\n…\n</selection_replace>: each break used to become a space.
    fake = FakeBook("<p>她到了。门轴吱呀作响。茶还是温的。</p>", selected_text="门轴吱呀作响。")
    replace = DOCUMENT_WRITE_TOOLS[2]
    out = run_tool(replace, {"html": "\n门轴缓缓合上了。\n"}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-1")) == "<p>她到了。门轴缓缓合上了。茶还是温的。</p>"


def test_trim_tag_layout_keeps_a_plain_space():
    from wc_agent.tools.document_writes import trim_tag_layout
    assert trim_tag_layout("\n  text\n") == "text"
    assert trim_tag_layout(" text ") == " text "
    assert trim_tag_layout("\n<p>a</p>\n<p>b</p>\n") == "<p>a</p>\n<p>b</p>"


def test_selection_rewrite_is_placed_by_text_and_edits_beside_it_apply_locally():
    fake = FakeBook("<p>Keep this. Change this.</p><p>other</p>", selected_text="Change this.")
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    out = run_tool(replace, {"html": "<p>Changed.</p>"}, fake.ctx)
    assert out["ok"], out
    html = fake.last_write("doc-1")
    assert strip_diff_markup(html) == "<p>Keep this. Changed.</p><p>other</p>"
    out = run_tool(edit, {"edits": [{"search": "<p>other</p>", "replace": "<p>others</p>"}]}, fake.ctx)
    assert out["ok"], out
    assert "others" in fake.last_write("doc-1")


def test_rename_and_replace():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第二章 进城", "content": "<h1>第二章 进城</h1><p>old</p>"}])
    update, rename = DOCUMENT_WRITE_TOOLS[0], BOOK_TOOLS[-1]
    run_tool(update, {"new_chapter": "第二章 入城", "html": "<h1>第二章 入城</h1><p>new</p>"}, fake.ctx)
    # Titles may repeat: a plain rename to a taken title goes through, and says how to replace instead.
    out = run_tool(rename, {"chapter": "3", "title": "第二章 进城"}, fake.ctx)
    assert out["ok"] and "replace=true" in out["content"]
    assert strip_diff_markup(fake.last_write("new-1")) == "<h1>第二章 进城</h1><p>new</p>"
    out = run_tool(rename, {"chapter": "3", "title": "第二章 进城", "replace": True}, fake.ctx)
    assert out["ok"], out
    assert fake.removed == ["new-1"]
    assert strip_diff_markup(fake.last_write("doc-2")) == "<h1>第二章 进城</h1><p>new</p>"


def test_similar_chapters_never_pairs_different_numbers():
    chapters = [{"id": "a", "title": "第二章 进城"}, {"id": "b", "title": "第三章 入城"}]
    assert [c["number"] for c in similar_chapters("第二章 入城", "x", chapters)] == [1]


# ── reads ─────────────────────────────────────────────────────────────────────

def test_read_chapter_numbers_paragraphs_and_pages():
    paras = "".join(f"<p>{'段落' * 300}{i}</p>" for i in range(40))
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Long", "content": paras}])
    out = run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert out["ok"] and "¶1 " in out["content"] and "Stopped at ¶" in out["content"]
    out = run_tool(read_chapter_tool, {"chapters": ["2"], "paragraphs": "\"38-\""}, fake.ctx)
    assert "¶38 " in out["content"] and "¶37 " not in out["content"]
    out = run_tool(read_chapter_tool, {"chapters": ["2"], "paragraphs": "-2"}, fake.ctx)
    assert "¶2 " in out["content"] and "¶3 " not in out["content"]


def test_read_repeat_guard_and_in_context():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Two", "content": "<p>two</p>"}], in_context=["doc-2"])
    out = run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert "already in your context" in out["content"]
    fake.ctx.run.step = 3
    assert "¶1 two" in run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)["content"]
    assert "already returned in step 4" in run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)["content"]


def test_grep_finds_across_chapters_with_paragraph_numbers():
    fake = FakeBook("<p>阿青来了</p>", chapters=[{"id": "doc-2", "title": "阿红", "content": "<p>x</p><p>阿青又来了</p>"}])
    out = run_tool(BOOK_TOOLS[1], {"pattern": "阿青|阿红"}, fake.ctx)
    assert '#1 "Chapter 1" ¶1' in out["content"] and '#2 "阿红" ¶2' in out["content"]
    assert "2 match(es) in 2 chapter(s)" in out["content"]
    out = run_tool(BOOK_TOOLS[1], {"pattern": "("}, fake.ctx)
    assert "plain text" in out["content"]


def test_grep_and_read_show_an_image_inside_a_text_paragraph():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "附图页", "content": "<p>山间起了雾。<img src=\"pic\"></p><p>后面。</p>"}])
    out = run_tool(BOOK_TOOLS[1], {"pattern": "image", "chapters": ["2"]}, fake.ctx)
    assert '#2 "附图页" ¶1: 山间起了雾。 [image]' in out["content"]
    assert "¶1 山间起了雾。 [image]" in run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)["content"]


def test_list_chapters_says_when_nothing_changed():
    fake = FakeBook("<p>alpha</p>")
    from wc_agent.types import chapter_outline
    fake.ctx.run.start_outline = chapter_outline(fake.ctx.document.chapters())
    out = run_tool(BOOK_TOOLS[2], {}, fake.ctx)
    assert "No chapter has been added" in out["content"]
    assert "identical to your previous" in run_tool(BOOK_TOOLS[2], {}, fake.ctx)["content"]


def test_delete_removes_an_empty_chapter_and_asks_about_one_with_text():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Two", "content": "<p>two</p>"}, {"id": "doc-3", "title": "Empty", "content": "<p></p>"}])
    delete = BOOK_TOOLS[4]
    asked = run_tool(delete, {"chapter": "2"}, fake.ctx)
    assert asked["ok"] and "Delete / Keep" in asked["content"] and fake.removed == []
    assert fake.ctx.run.question["confirm"] == {"action": "delete_chapter", "documentId": "doc-2", "title": "Two", "number": 2,
                                                "chars": 3, "contentHash": hash_content("<p>two</p>")}
    out = run_tool(delete, {"chapter": "3"}, fake.ctx)
    assert out["ok"] and fake.removed == ["doc-3"]
    # A second chapter with text in the same reply joins the same question (one Delete for both).
    fake.book.append({"id": "doc-4", "title": "Four", "content": "<p>four</p>"})
    again = run_tool(delete, {"chapter": "Four"}, fake.ctx)
    assert again["ok"] and "one Delete / Keep for all 2" in again["content"]
    confirm = fake.ctx.run.question["confirm"]
    assert confirm["documentId"] == "doc-2" and [c["documentId"] for c in confirm["chapters"]] == ["doc-2", "doc-4"]
    assert fake.ctx.run.question["question"] == 'Delete these 2 chapters: #2 "Two", #3 "Four"?'
    # Another kind of question is still one at a time.
    fake.ctx.run.question = {"question": "Which outline?", "options": ["A", "B"]}
    fake.book.append({"id": "doc-5", "title": "Five", "content": "<p>five</p>"})
    refused = run_tool(delete, {"chapter": "Five"}, fake.ctx)
    assert refused["ok"] is False and "one question is asked at a time" in refused["content"]


def test_several_chapters_are_deleted_with_one_confirmation():
    """Live: turns that merged chapters deleted several in one reply, and the user pressed Delete once per chapter, a turn each."""
    chapters = [{"id": f"doc-{n}", "title": f"Part {n}", "content": f"<p>part {n}</p>"} for n in (2, 3, 4)]
    h = Harness([calls("", ("d", "delete_chapter", '{"chapters":["2","4"]}')), DONE], extra=[BOOK_TOOLS[4]], chapters=chapters)
    asyncio.run(h.run.start())
    assert [c["documentId"] for c in h.run.paused["confirm"]["chapters"]] == ["doc-2", "doc-4"] and h.fake.removed == []
    asyncio.run(h.run.resume_with_answer("Delete", confirmed=True))
    assert sorted(h.fake.removed) == ["doc-2", "doc-4"]
    told = h.requests[1][-1]["content"]
    assert '#2 "Part 2" was deleted, as the user confirmed.' in told and '#4 "Part 4" was deleted, as the user confirmed.' in told
    assert "2 chapters were deleted" in told
    # Keep leaves them all.
    h2 = Harness([calls("", ("d", "delete_chapter", '{"chapter":"2"}'), ("e", "delete_chapter", '{"chapter":"3"}')), DONE], extra=[BOOK_TOOLS[4]],
                 chapters=[dict(c) for c in chapters])
    asyncio.run(h2.run.start())
    assert len(h2.run.paused["confirm"]["chapters"]) == 2
    asyncio.run(h2.run.resume_with_answer("Keep", confirmed=False))
    assert h2.fake.removed == [] and '#2 "Part 2" was not deleted.' in h2.requests[1][-1]["content"]


def test_deleting_an_empty_and_a_written_chapter_together():
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Empty", "content": "<p></p>"}, {"id": "doc-3", "title": "Three", "content": "<p>three</p>"}])
    out = run_tool(BOOK_TOOLS[4], {"chapters": ["2", "3"]}, fake.ctx)
    assert out["ok"] and fake.removed == ["doc-2"] and out["content"].startswith('Deleted #2 "Empty".')
    # Asked with its number after the empty one went.
    assert fake.ctx.run.question["confirm"]["number"] == 2 and fake.ctx.run.question["confirm"]["documentId"] == "doc-3"
    every = run_tool(BOOK_TOOLS[4], {"chapters": ["1", "2"]}, fake.ctx)
    assert every["ok"] is False and "keeps at least one" in every["content"]


DELETE_TWO = [{"id": "doc-2", "title": "第7章　渡口", "content": "<h1>第7章　渡口</h1><p>seven</p>"},
              {"id": "doc-3", "title": "第8章　雨夜", "content": "<h1>第8章　雨夜</h1><p>eight</p>"}]


def test_the_start_chapter_is_asked_about_and_deleted_at_the_answer():
    # "Merge #12 into #11", asked with #12 open: the start chapter used to be refused outright.
    h = Harness([calls("", ("d", "delete_chapter", '{"chapter":"1"}')), DONE], extra=[BOOK_TOOLS[4]], chapters=[dict(DELETE_TWO[1])])
    asyncio.run(h.run.start())
    assert h.run.paused["confirm"]["documentId"] == "doc-1" and h.fake.removed == []
    asyncio.run(h.run.resume_with_answer("删除", confirmed=True))
    assert h.fake.removed == ["doc-1"] and '#1 "Chapter 1" was deleted, as the user confirmed.' in h.requests[1][-1]["content"]


def test_a_selection_turns_chapter_is_not_deleted():
    fake = FakeBook("<p>alpha beta</p>", chapters=[dict(DELETE_TWO[1])], selected_text="beta")
    out = run_tool(BOOK_TOOLS[4], {"chapter": "1"}, fake.ctx)
    assert out["ok"] is False and "holds the selection" in out["content"] and fake.ctx.run.question is None


def test_a_range_written_as_an_attribute_is_read():
    from wc_agent.tools.book_reads import _parse_range
    assert _parse_range('="60-"') == {"from": 60, "to": None}
    assert _parse_range('= "40-60"') == {"from": 40, "to": 60}


def test_a_paragraph_list_written_as_a_string_is_read_with_runs_joined():
    """Live: paragraphs "[70, 71, …, 94]" was refused three times as not a range."""
    from wc_agent.tools.book_reads import _parse_ranges
    assert _parse_ranges("[70, 71, 72, 73, 74, 75, 88, 89, 90, 91, 92, 93, 94]") == [{"from": 70, "to": 75}, {"from": 88, "to": 94}]
    assert _parse_ranges("[17, 18, 19]") == [{"from": 17, "to": 19}]
    assert _parse_ranges("[45]") == [{"from": 45, "to": 45}]
    assert _parse_ranges("1,8,10-12") == [{"from": 1, "to": 1}, {"from": 8, "to": 8}, {"from": 10, "to": 12}]
    assert _parse_ranges([3, 4, 5, 9]) == [{"from": 3, "to": 5}, {"from": 9, "to": 9}]
    assert _parse_ranges("10-12, 13-") == [{"from": 10, "to": None}]
    assert _parse_ranges("[3, 10]") == [{"from": 3, "to": 3}, {"from": 10, "to": 10}]
    assert _parse_ranges([3, 10]) == [{"from": 3, "to": 10}]  # a real two-number array stays a range
    assert isinstance(_parse_ranges("[]"), str) and isinstance(_parse_ranges([]), str)
    fake = FakeBook("".join(f"<p>P{n}.</p>" for n in range(1, 31)))
    out = run_tool(read_chapter_tool, {"chapters": ["1"], "paragraphs": "[2, 3, 4, 20]"}, fake.ctx)
    assert out["ok"], out
    assert "¶2 P2.\n¶3 P3.\n¶4 P4." in out["content"] and "¶20 P20." in out["content"] and "¶5 " not in out["content"]


def test_a_write_after_a_truncated_rewrite_clears_the_cut_off_warning():
    # Step 1: a whole rewrite cut off at max_tokens; step 2: the same change as edits. The turn is not "cut off".
    cut = StepOutput("<canvas><p>cut off here", [])
    h = Harness([cut, text("<edit><<<<<<< SEARCH\n<p>alpha</p>\n=======\n<p>beta</p>\n>>>>>>> REPLACE\n</edit>\n<doc_status>updated</doc_status>"), DONE],
                policy={"continueAfterWrites": True})
    asyncio.run(h.run.start())
    assert h.summary["effects"]["canvasIssue"] is None and "beta" in h.fake.last_write("doc-1")
    only_cut = Harness([cut, DONE], policy={"continueAfterWrites": True})
    asyncio.run(only_cut.run.start())
    assert only_cut.summary["effects"]["canvasIssue"] == "truncated"


def test_only_the_delete_button_deletes_a_chapter_with_text():
    def harness():
        h = Harness([calls("", ("d", "delete_chapter", '{"chapter":"2"}')), DONE], extra=[BOOK_TOOLS[4]], chapters=[dict(c) for c in DELETE_TWO])
        asyncio.run(h.run.start())
        assert h.summary is None and h.run.paused["confirm"]["documentId"] == "doc-2" and h.fake.removed == []
        return h

    pressed = harness()
    asyncio.run(pressed.run.resume_with_answer("删除 #2「第7章　渡口」。", confirmed=True))
    assert pressed.fake.removed == ["doc-2"]
    told = pressed.requests[1][-1]["content"]
    assert told.startswith("The user answered: 删除") and '#2 "第7章　渡口" was deleted, as the user confirmed.' in told and "#3 is now #2" in told

    # A typed "yes" is not the button.
    typed = harness()
    asyncio.run(typed.run.resume_with_answer("yes, delete it"))
    assert typed.fake.removed == [] and '#2 "第7章　渡口" was not deleted.' in typed.requests[1][-1]["content"]

    # Changed after the question: kept, and the model is told why.
    changed = harness()
    changed.fake.book[1]["content"] = "<h1>第7章　渡口</h1><p>seven, revised</p>"
    asyncio.run(changed.run.resume_with_answer("删除", confirmed=True))
    assert changed.fake.removed == [] and "was NOT deleted: it changed after the question was asked" in changed.requests[1][-1]["content"]


def test_a_deletion_runs_after_the_renames_of_its_reply():
    # The model numbers every call from the index it sees: delete #2 (empty, so at once), rename #3.
    # Deleting first would make #3 the end of a two-chapter book: "There is no chapter #3".
    reply = calls("", ("d", "delete_chapter", '{"chapter":"2"}'), ("r", "rename_chapter", '{"chapter":"3","title":"第7章　雨夜"}'))
    chapters = [{"id": "doc-2", "title": "第7章　渡口", "content": "<p></p>"}, dict(DELETE_TWO[1])]
    h = Harness([reply, DONE], extra=[BOOK_TOOLS[4], BOOK_TOOLS[-1]], chapters=chapters)
    asyncio.run(h.run.start())
    eight = next(c for c in h.fake.book if c["id"] == "doc-3")
    assert h.fake.removed == ["doc-2"]
    assert eight["title"] == "第7章　雨夜" and eight["content"] == "<h1>第7章　雨夜</h1><p>eight</p>"


def test_rename_rewrites_the_leading_heading():
    """The title IS the leading <h1> (titleSync.ts): a rename rewrites it, whatever it read."""
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第8章　雨夜", "content": "<h1>第8章　雨夜</h1><p>x</p>"},
                                            {"id": "doc-3", "title": "第9章", "content": "<h1>序幕</h1><p>y</p>"},
                                            {"id": "doc-4", "title": "No heading", "content": "<p>z</p>"}])
    rename = BOOK_TOOLS[-1]
    out = run_tool(rename, {"chapter": "2", "title": "第7章　雨夜"}, fake.ctx)
    assert out["ok"] and "now reads the new title" in out["content"]
    assert fake.book[1]["content"] == "<h1>第7章　雨夜</h1><p>x</p>" and fake.book[1]["title"] == "第7章　雨夜"
    mismatched = run_tool(rename, {"chapter": "3", "title": "第8章"}, fake.ctx)
    assert mismatched["ok"] and fake.book[2]["content"] == "<h1>第8章</h1><p>y</p>"
    bare = run_tool(rename, {"chapter": "4", "title": "Titled"}, fake.ctx)
    assert bare["ok"] and fake.book[3]["content"] == "<p>z</p>" and fake.book[3]["title"] == "Titled"


# ── the run ───────────────────────────────────────────────────────────────────

def read_tool(execute=None):
    async def default(args, ctx, call):
        return {"ok": True, "content": f"TEXT OF {args.get('chapter')}", "trace": f"read {args.get('chapter')}"}
    return Tool(name="read_chapter", description="Read.", parameters={"type": "object", "properties": {"chapter": {"type": "string"}}},
                kind="read", execute=execute or default)


class Harness:
    def __init__(self, replies, *, write_protocol="markup", budgets=None, policy=None, original="<p>alpha</p>",
                 extra=None, guard=None, chapters=None, carried_plan=None):
        self.fake = FakeBook(original, chapters=chapters)
        self.registry = ToolRegistry([*DOCUMENT_WRITE_TOOLS, read_tool(), *(extra or [])])
        self.requests: List[List[Dict[str, Any]]] = []
        self.corrective: List[Any] = []
        self.paused: List[Any] = []
        self.summary: Optional[Dict[str, Any]] = None
        self.replies = list(replies)
        harness = self

        async def driver(messages, step, final):
            harness.requests.append(messages)
            if not harness.replies:
                raise AssertionError("scripted replies exhausted")
            nxt = harness.replies.pop(0)
            return nxt(messages) if callable(nxt) else nxt

        class Observer:
            def on_corrective(self, failure, attempt, mx):
                harness.corrective.append((failure, attempt, mx))

            def on_step_executed(self, progress):
                pass

            def on_paused(self, reason, progress):
                harness.paused.append(reason)

            def on_asked(self, question, progress):
                harness.paused.append({"reason": "question", **question})

            def on_finish(self, summary):
                harness.summary = summary

        self.run = AgentRun(registry=self.registry, ctx=self.fake.ctx, write_protocol=write_protocol, driver=driver, observer=Observer(),
                            budgets={**DEFAULT_BUDGETS, **(budgets or {})}, policy={**DEFAULT_POLICY, **(policy or {})},
                            initial_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "request"}],
                            guard=guard, carried_plan=carried_plan)


def text(t: str) -> StepOutput:
    return StepOutput(t)


DONE = text("done\n<doc_status>unchanged</doc_status>")


def calls(t: str, *c) -> StepOutput:
    return StepOutput(t, [{"id": i, "name": n, "args": json.loads(a), "argumentsText": a} for i, n, a in c])


def test_markup_turn_applies_a_rewrite_and_ends():
    h = Harness([text("Sure.\n<canvas><p>beta</p></canvas>\n<doc_status>updated</doc_status>")])
    asyncio.run(h.run.start())
    assert h.summary["endReason"] == "writes_done" and h.summary["steps"] == 1
    assert strip_diff_markup(h.fake.last_write("doc-1")) == "<p>beta</p>"


def test_writes_continue_the_turn_and_a_plain_reply_ends_it():
    h = Harness([text("<canvas><p>beta</p></canvas>"), text("Done.")], policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert h.summary["endReason"] == "answered" and h.summary["steps"] == 2
    assert h.requests[1][-1]["content"].startswith("RESULT OF YOUR DOCUMENT CHANGES")
    assert h.summary["chatText"] == "Done."


def test_protocol_failure_is_retried_by_appending():
    h = Harness([text("I changed it."), text("<canvas><p>beta</p></canvas>\n<doc_status>updated</doc_status>")])
    asyncio.run(h.run.start())
    assert h.corrective == [("undeclared", 1, 3)]
    assert h.requests[1][:2] == h.requests[0] and h.requests[1][-1]["content"] == NO_ACTION_RETRY_INSTRUCTION
    assert h.summary["endReason"] == "writes_done"


def _miss(i):
    return calls("", (i, "edit_document", json.dumps({"edits": [{"search": f"<p>nowhere {i}</p>", "replace": "<p>x</p>"}]})))


def test_failed_writes_are_counted_in_a_row():
    hit = calls("", ("ok", "edit_document", json.dumps({"edits": [{"search": "<p>alpha</p>", "replace": "<p>beta</p>"}]})))
    h = Harness([_miss("m1"), _miss("m2"), hit, _miss("m3"), _miss("m4"), _miss("m5"), text("好了。")], write_protocol="tools",
                budgets={"maxSteps": 0}, policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert len(h.requests) == 7 and h.summary["endReason"] == "answered"


def test_a_turn_stuck_on_failed_writes_still_ends():
    h = Harness([_miss("m1"), _miss("m2"), _miss("m3"), _miss("m4"), text("unused")], write_protocol="tools",
                policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert len(h.requests) == 4 and h.summary["endReason"] == "corrective_exhausted"


def test_read_is_answered_under_its_call_id_with_exact_bytes():
    h = Harness([calls("Reading.", ("c1", "read_chapter", '{"chapter":  "2"}')), text("Answer.\n<doc_status>unchanged</doc_status>")])
    asyncio.run(h.run.start())
    assistant, tool = h.requests[1][2], h.requests[1][3]
    assert assistant["toolCalls"][0]["argumentsText"] == '{"chapter":  "2"}'
    assert tool == {"role": "tool", "toolCallId": "c1", "name": "read_chapter", "content": "TEXT OF 2"}
    assert h.summary["endReason"] == "answered" and h.summary["trace"] == ["read 2"]


def test_step_limit_sends_the_final_step_with_the_note():
    h = Harness([calls("r", ("c1", "read_chapter", '{"chapter":"1"}')), calls("r", ("c2", "read_chapter", '{"chapter":"2"}')), text("done")], budgets={"maxSteps": 2})
    asyncio.run(h.run.start())
    assert h.summary["endReason"] == "step_limit" and h.summary["steps"] == 2
    assert "step budget" in h.requests[1][-1]["content"]


def test_unlimited_steps_when_the_limit_is_zero():
    h = Harness([calls("r", ("c%d" % i, "read_chapter", '{"chapter":"%d"}' % i)) for i in range(8)] + [DONE], budgets={"maxSteps": 0})
    asyncio.run(h.run.start())
    assert h.summary["steps"] == 9 and h.summary["endReason"] == "answered"


def test_guard_pauses_between_steps_and_resume_continues():
    pauses = {"count": 0}

    def guard(run):
        if run.steps_taken == 1 and pauses["count"] == 0:
            pauses["count"] += 1
            return {"reason": "repeating"}
        return None
    h = Harness([calls("r", ("c1", "read_chapter", '{"chapter":"1"}')), DONE], guard=guard)
    asyncio.run(h.run.start())
    assert h.paused == [{"reason": "repeating"}] and h.summary is None and h.run.paused
    asyncio.run(h.run.resume())
    assert h.summary["endReason"] == "answered" and h.summary["steps"] == 2


def test_snapshot_and_restore_continue_from_the_last_completed_step():
    h = Harness([calls("r", ("c1", "read_chapter", '{"chapter":"1"}'))], guard=lambda run: {"reason": "x"} if run.steps_taken == 1 else None)
    asyncio.run(h.run.start())
    snap = json.loads(json.dumps(h.run.snapshot()))
    h2 = Harness([DONE])
    h2.run.restore(snap, lambda doc_id: next((c["content"] for c in h2.fake.book if c["id"] == doc_id), None))
    asyncio.run(h2.run.resume())
    assert h2.summary["steps"] == 2 and h2.summary["trace"] == ["read 1"]
    assert h2.requests[0][2]["toolCalls"][0]["id"] == "c1"


def test_cancel_ends_the_run_without_dropping_created_chapters():
    def stop_after_first(messages):
        h.run.cancel()
        return text("<canvas new_chapter=\"New\"><p>draft")
    h = Harness([stop_after_first])
    asyncio.run(h.run.start())
    assert h.summary["endReason"] == "cancelled"
    assert any(c["title"] == "New" for c in h.fake.book)


def test_empty_created_chapter_is_dropped_at_the_end():
    h = Harness([text("<canvas new_chapter=\"New\"><p>cut"), DONE], policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert not any(c["title"] == "New" for c in h.fake.book) and h.fake.removed == ["new-1"]


def test_markup_model_gets_update_document_natively_beside_its_tag():
    h = Harness([text("x")])
    names = [t.name for t in h.run.offered_tools()]
    assert names == ["update_document", "read_chapter"]
    h2 = Harness([text("x")], write_protocol="tools")
    assert [t.name for t in h2.run.offered_tools()] == ["update_document", "edit_document", "replace_selection", "read_chapter"]


def test_replace_selection_stays_in_tools_without_selection_and_refuses_cleanly():
    from wc_agent.tools.document_writes import replace_selection_tool

    no_sel = Harness([text("x")], write_protocol="tools")
    with_sel = Harness([text("x")], write_protocol="tools")
    with_sel.fake.selected_text = "alpha"
    assert [t.name for t in no_sel.run.offered_tools()] == [t.name for t in with_sel.run.offered_tools()]
    assert "replace_selection" in [t.name for t in no_sel.run.offered_tools()]

    # Preview ignores calls when no selection exists, and execution refuses cleanly without blocking other writes.
    assert replace_selection_tool.preview('{"html":"<p>new</p>"}', no_sel.fake.ctx) is False
    out = run_tool(replace_selection_tool, {"html": "<p>new</p>"}, no_sel.fake.ctx)
    assert out["ok"] is False and out["retryable"] is True
    assert "no selected text" in out["content"].lower()
    assert "edit_document" in out["content"]
    assert no_sel.fake.ctx.run.selection_attempted is False


def test_tags_beside_a_native_write_are_both_applied():
    h = Harness([StepOutput('<canvas chapter="2"><p>tagged</p></canvas>', [{"id": "w1", "name": "update_document", "args": {"html": "<p>native</p>"}, "argumentsText": '{"html":"<p>native</p>"}'}])],
                chapters=[{"id": "doc-2", "title": "Two", "content": "<p></p>"}], policy={"continueAfterWrites": False, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert strip_diff_markup(h.fake.last_write("doc-1")) == "<p>native</p>"
    assert strip_diff_markup(h.fake.last_write("doc-2")) == "<p>tagged</p>"
    assert h.summary["strayMarkup"] == 0


# ── reminders, plan, ask_user ────────────────────────────────────────────────

def test_identical_steps_get_one_nudge_in_their_results():
    read = calls("r", ("c", "read_chapter", '{"chapter":"2"}'))
    h = Harness([read, read, read, read, DONE])
    asyncio.run(h.run.start())
    assert h.summary["steps"] == 5
    assert "<system-reminder>" not in h.requests[2][-1]["content"]
    assert "the same call (read_chapter)" in h.requests[3][-1]["content"]
    assert "<system-reminder>" not in h.requests[4][-1]["content"]
    assert h.run.identical_run_length() == 0  # the closing reply made no call


def test_argument_order_does_not_make_calls_differ():
    a = calls("r", ("c", "read_chapter", '{"chapter":"2","format":"text"}'))
    b = calls("r", ("c", "read_chapter", '{"format":"text","chapter":"2"}'))
    h = Harness([a, b, a, DONE])
    asyncio.run(h.run.start())
    assert "the same call" in h.requests[3][-1]["content"]


def test_long_reasoning_reminder_lands_one_step_later():
    read = calls("r", ("c", "read_chapter", '{"chapter":"2"}'))
    read.usage = {"promptTokens": 1, "completionTokens": 1, "reasoningTokens": 5000}
    later = calls("r", ("c2", "read_chapter", '{"chapter":"3"}'))
    h = Harness([read, later, DONE])
    h.run.long_reasoning_tokens = 1000
    asyncio.run(h.run.start())
    assert "reasoning trace (about 5,000 tokens)" not in h.requests[1][-1]["content"]
    assert "reasoning trace (about 5,000 tokens)" in h.requests[2][-1]["content"]


def test_plan_reminds_and_nudges_an_early_ending():
    from wc_agent.tools.plan import plan_tool
    plan_call = calls("Planning.", ("p", "plan", '{"items":[{"id":"a","title":"写第一章","status":"in_progress"},{"id":"b","title":"写第二章"}]}'))
    # Nothing was written, so "done" would be refused: the items are dropped.
    h = Harness([plan_call, text("写完了。\n<doc_status>unchanged</doc_status>"), calls("", ("p2", "plan", '{"items":[{"id":"a","status":"dropped"},{"id":"b","status":"dropped"}]}')), DONE],
                extra=[plan_tool])
    asyncio.run(h.run.start())
    assert "PLAN (0/2 done)" in h.requests[1][-1]["content"]
    nudge = h.requests[2][-1]["content"]
    assert "Your plan still has 2 unfinished items" in nudge and h.requests[2][-2]["content"] == "写完了。\n<doc_status>unchanged</doc_status>"
    assert h.summary["endReason"] == "answered" and h.summary["steps"] == 4
    assert [i["status"] for i in h.summary["plan"]] == ["dropped", "dropped"]


def test_a_turn_picks_up_the_previous_turns_unfinished_plan_and_is_nudged_to_go_on():
    # 2026-10-13: "continue" after a stopped turn had no plan; one chapter in, the model asked the user to say "continue".
    plan = [{"id": "c5", "title": "写第五章", "status": "done"}, {"id": "c6", "title": "写第六章", "status": "in_progress"}, {"id": "c7", "title": "写第七章", "status": "pending"}]
    h = Harness([text("你回复「继续」我就写。\n<doc_status>unchanged</doc_status>"), DONE, DONE], carried_plan=plan)
    asyncio.run(h.run.start())
    first = h.requests[0][-1]["content"]
    assert first.startswith("request\n\n<system-reminder>") and "Your plan from the previous turn is not finished" in first and "写第七章" in first
    assert "Your plan still has 2 unfinished items" in h.requests[1][-1]["content"]
    assert h.run.ctx.run.plan_baseline == {"c6": 0}
    # A finished plan carries nothing.
    h2 = Harness([DONE], carried_plan=[{"id": "a", "title": "x", "status": "done"}])
    asyncio.run(h2.run.start())
    assert h2.requests[0][-1]["content"] == "request" and h2.run.ctx.run.plan == []


def test_plan_says_when_a_done_chapter_is_still_empty():
    from wc_agent.tools.plan import plan_tool
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": "<p></p>"}])
    out = run_tool(plan_tool, {"items": [{"title": "写第二章", "status": "done"}]}, fake.ctx)
    assert out["ok"] and 'the chapter "第二章" is still empty' in out["content"]


def test_ask_user_waits_for_the_answer():
    from wc_agent.tools.ask_user import ask_user_tool
    h = Harness([calls("", ("q", "ask_user", '{"question":"Which?","options":["A (Recommended)","B"]}')), DONE], extra=[ask_user_tool])
    asyncio.run(h.run.start())
    assert h.summary is None and h.run.paused == {"reason": "question", "question": "Which?", "options": ["A (Recommended)", "B"]}
    asyncio.run(h.run.resume_with_answer("B"))
    assert h.summary["endReason"] == "answered"
    assert h.requests[1][-1] == {"role": "user", "content": "The user answered: B"}


def test_failed_search_names_the_nearest_paragraph():
    fake = FakeBook('<p>她说：“我们走吧。”他没有回头。</p><p>第二段。</p>')
    edit = DOCUMENT_WRITE_TOOLS[1]
    # The matcher forgives quotes alone; a changed punctuation mark makes it miss.
    out = run_tool(edit, {"edits": [{"search": '<p>她说："我们走吧。"他没有回头！</p>', "replace": "<p>x</p>"}]}, fake.ctx)
    assert out["ok"] is False
    assert "Nearest: ¶1 — copy this HTML exactly: <p>她说：“我们走吧。”他没有回头。</p>" in out["content"]
    assert "curly quotes" in out["content"]


def test_plan_refuses_done_on_a_write_item_with_nothing_written():
    from wc_agent.tools.plan import plan_tool
    h = Harness([
        calls("", ("p", "plan", '{"items":[{"id":"w","title":"改写第十四章","status":"in_progress"},{"id":"r","title":"对大纲接缝"}]}')),
        calls("", ("p2", "plan", '{"items":[{"id":"w","status":"done"},{"id":"r","status":"done"}],"merge":true}')),
        text("<canvas><p>written</p></canvas>"),
        calls("", ("p3", "plan", '{"items":[{"id":"w","status":"done"}],"merge":true}')),
        DONE,
    ], policy={"continueAfterWrites": True, "feedBackFailedWrites": True}, extra=[plan_tool])
    asyncio.run(h.run.start())
    refused = next(m["content"] for m in h.requests[2] if m.get("role") == "tool" and m.get("toolCallId") == "p2")
    assert '"改写第十四章" was marked done, but nothing has been written' in refused and "▶ [w] 改写第十四章" in refused and "☑ [r] 对大纲接缝" in refused
    accepted = next(m["content"] for m in h.requests[4] if m.get("role") == "tool" and m.get("toolCallId") == "p3")
    assert "☑ [w] 改写第十四章" in accepted
    assert [i["status"] for i in h.summary["plan"]] == ["done", "done"]


def test_old_read_results_are_elided_when_the_prompt_outgrows_the_window():
    async def big_read(args, ctx, call):
        return {"ok": True, "content": f"TEXT OF {args.get('chapter')} " + "word " * 400, "trace": f"read {args.get('chapter')}"}
    h = Harness([calls("", ("c1", "read_chapter", '{"chapter":"1"}')), calls("", ("c2", "read_chapter", '{"chapter":"2"}')),
                 calls("", ("c3", "read_chapter", '{"chapter":"3"}')), DONE])
    h.registry = ToolRegistry([*DOCUMENT_WRITE_TOOLS, read_tool(big_read)])
    h.run.registry = h.registry
    h.run.prompt_token_limit = 1_000
    asyncio.run(h.run.start())
    assert len(h.requests) == 4
    third = {m.get("toolCallId"): m["content"] for m in h.requests[2] if m.get("role") == "tool"}
    assert third["c1"] == "[This result was elided to keep the conversation within the model's context window: read 1. Read it again if you need its text.]"
    assert "TEXT OF 2" in third["c2"]
    # The trace says what the elision costs the next step.
    assert any(t.startswith("🧹 elided 1 earlier result to stay within the context window (the next step re-reads ≈") and t.endswith("tokens uncached)")
               for t in h.summary["trace"])
    fourth = {m.get("toolCallId"): m["content"] for m in h.requests[3] if m.get("role") == "tool"}
    assert "elided" in fourth["c2"] and "TEXT OF 3" in fourth["c3"]
    snap = h.run.snapshot()
    assert snap["lastResultsStart"] > 0 and all(e["index"] < snap["lastResultsStart"] + 10 for e in snap["elidable"])


def test_a_run_within_its_limit_is_left_alone():
    async def big_read(args, ctx, call):
        return {"ok": True, "content": f"TEXT OF {args.get('chapter')} " + "word " * 400, "trace": f"read {args.get('chapter')}"}
    h = Harness([calls("", ("c1", "read_chapter", '{"chapter":"1"}')), calls("", ("c2", "read_chapter", '{"chapter":"2"}')), DONE])
    h.registry = ToolRegistry([*DOCUMENT_WRITE_TOOLS, read_tool(big_read)])
    h.run.registry = h.registry
    h.run.prompt_token_limit = 100_000
    asyncio.run(h.run.start())
    assert "TEXT OF 1" in next(m["content"] for m in h.requests[2] if m.get("toolCallId") == "c1")
    assert not any(t.startswith("🧹") for t in h.summary["trace"])


def test_a_message_sent_during_a_step_follows_its_results():
    h = Harness([])
    def first(messages):
        h.run.steer("把第二段删掉")
        return calls("", ("c", "read_chapter", '{"chapter":"1"}'))
    h.replies = [first, DONE]
    asyncio.run(h.run.start())
    assert len(h.requests) == 2
    last = h.requests[1][-1]
    assert last["role"] == "user" and "The user sent this message while you were working" in last["content"]
    assert last["content"].endswith("USER MESSAGE:\n把第二段删掉")
    assert h.requests[1][-2]["role"] == "tool"


def test_a_steer_marks_the_timeline_where_it_landed_for_the_chat_to_split_the_bubble():
    h = Harness([])
    def first(messages):
        h.run.steer("把第二段删掉", "user-9")
        return calls("读一下。", ("c", "read_chapter", '{"chapter":"1"}'))
    h.replies = [first, text("删好了。\n<doc_status>unchanged</doc_status>")]
    asyncio.run(h.run.start())
    kinds = [i["type"] for i in h.summary["timeline"]]
    # The step in flight stays before the mark; what the run did after it, after.
    assert kinds == ["text", "tool", "steer", "text"]
    assert h.summary["timeline"][2] == {"type": "steer", "messageIds": ["user-9"], "text": "把第二段删掉"}
    # A snapshot between steps keeps the id with the pending text.
    h2 = Harness([])
    h2.run.steer("稍后", "user-10")
    assert h2.run.snapshot()["pendingSteerIds"] == ["user-10"]


def test_a_message_sent_during_an_ending_reply_keeps_the_turn_going():
    h = Harness([], policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    def first(messages):
        h.run.steer("再写一段结尾")
        return text("写好了。\n<doc_status>unchanged</doc_status>")
    h.replies = [first, text("<canvas><p>结尾</p></canvas>\n<doc_status>updated</doc_status>"), DONE]
    asyncio.run(h.run.start())
    assert len(h.requests) == 3
    assert h.requests[1][-2]["content"] == "写好了。\n<doc_status>unchanged</doc_status>"
    assert h.requests[1][-1]["content"].endswith("USER MESSAGE:\n再写一段结尾")
    assert strip_diff_markup(h.fake.last_write("doc-1")) == "<p>结尾</p>"
    assert h.summary["endReason"] == "answered" and h.summary["steps"] == 3


def test_a_pending_message_survives_a_snapshot():
    h = Harness([DONE])
    h.run.steer("x")
    snap = h.run.snapshot()
    assert snap["pendingSteers"] == ["x"]
    other = Harness([DONE])
    other.run.restore(snap, lambda doc_id: None)
    assert other.run.pending_steers == ["x"]


def test_a_claim_without_a_write_gets_the_editors_facts_once():
    h = Harness([calls("", ("c", "read_chapter", '{"chapter":"1"}')), text("I have rewritten chapter 1 as you asked."),
                 text("I have rewritten it again."), text("Nothing was changed, sorry.")], write_protocol="tools")
    asyncio.run(h.run.start())
    assert len(h.requests) == 3
    nudge = h.requests[2][-1]["content"]
    assert "Editor facts for this turn: 0 writes reached the book," in nudge and "0 plan items left." in nudge
    assert "Either make the write now" in nudge
    assert h.summary["endReason"] == "answered" and "I have rewritten it again." in h.summary["chatText"]


def test_a_claim_after_a_write_is_not_nudged():
    h = Harness([text("<canvas><p>beta</p></canvas>"), text("I have rewritten chapter 1.")], write_protocol="tools",
                policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    asyncio.run(h.run.start())
    assert len(h.requests) == 2 and h.summary["endReason"] == "answered"


def test_html_read_without_an_edit_is_nudged_once_at_the_ending():
    async def html_read(args, ctx, call):
        return {"ok": True, "content": "<p>¶88</p>", "trace": f"read #1 ¶88 ({args.get('format')})"}
    h = Harness([calls("", ("c", "read_chapter", '{"chapter":"1","format":"html"}')), DONE, DONE])
    h.registry = ToolRegistry([*DOCUMENT_WRITE_TOOLS, read_tool(html_read)])
    h.run.registry = h.registry
    asyncio.run(h.run.start())
    assert len(h.requests) == 3
    assert "Your last read of a chapter's HTML (read #1 ¶88 (html)) is the step before an edit" in h.requests[2][-1]["content"]
    assert h.summary["endReason"] == "answered"


# ── tools that save steps (agentic_chat_loop.md §0.11) ──────────────────────

from wc_agent.tools.book_reads import grep_tool  # noqa: E402
from wc_agent.tools.document_writes import edit_paragraphs_tool  # noqa: E402
from wc_agent.tools.plan import plan_tool  # noqa: E402
from wc_text.context_ledger import hash_content  # noqa: E402

_PLAIN = "<h1>第二章</h1><p>阿青推开门。</p><p>屋里没有人。</p><p>她坐了下来。</p>"
_FORMATTED = "<p>阿青推开<em>门</em>。</p><p>屋里没有人。</p>"


def _efficiency_book() -> FakeBook:
    return FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": _PLAIN},
                                              {"id": "doc-3", "title": "第三章", "content": _FORMATTED},
                                              {"id": "doc-4", "title": "第四章", "content": "<p>一。</p><p>二。</p><p>三。</p><p>四。</p><p>五。</p>"}])


def test_read_chapter_parts_read_several_places_in_one_call():
    fake = _efficiency_book()
    out = run_tool(read_chapter_tool, {"parts": [{"chapter": "2", "paragraphs": "2-3"}, {"chapter": "4", "paragraphs": "4-5"}, {"chapter": "4", "paragraphs": "1"}]}, fake.ctx)
    assert out["ok"] and "¶2 阿青推开门。" in out["content"] and "¶4 四。\n¶5 五。" in out["content"] and "¶1 一。" in out["content"]
    assert out["trace"] == '📖 read #2 "第二章" ¶2–3 (0.0k, text), #4 "第四章" ¶4–5 (0.0k, text), #4 "第四章" ¶1–1 (0.0k, text)'
    assert "at most 12 parts" in run_tool(read_chapter_tool, {"parts": [{"chapter": "2"}] * 13}, fake.ctx)["content"]


def test_grep_patterns_are_reported_one_by_one():
    fake = _efficiency_book()
    out = run_tool(grep_tool, {"patterns": ["阿青", "五|六", "不存在"]}, fake.ctx)
    assert "=== /阿青/ ===\n2 match(es) in 2 chapter(s):" in out["content"]
    assert '=== /五|六/ ===\n1 match(es) in 1 chapter(s):\n#4 "第四章" ¶5: 五。' in out["content"]
    assert out["trace"] == "🔎 grep 3 patterns in the whole book → /阿青/ 2, /五|六/ 1, /不存在/ 0 (3 in all)"
    single = run_tool(grep_tool, {"pattern": "五"}, fake.ctx)
    assert single["content"] == '1 match(es) in 1 chapter(s):\n#4 "第四章" ¶5: 五。'


def test_grep_takes_many_cheap_patterns_in_one_call():
    """2026-10-24: 15 exact sentences, one match each, were refused by a 10-pattern cap."""
    fake = _efficiency_book()
    out = run_tool(grep_tool, {"patterns": ["阿青"] + [f"无此{i}" for i in range(14)]}, fake.ctx)
    assert out["ok"] and "=== /无此13/ ===" in out["content"] and "Not shown" not in out["content"]
    assert out["trace"].startswith("🔎 grep 15 patterns in the whole book")


def test_grep_past_its_size_cap_names_the_patterns_left_out(monkeypatch):
    import wc_agent.tools.book_reads as book_reads
    monkeypatch.setattr(book_reads, "GREP_OUTPUT_CAP", 120)
    fake = _efficiency_book()
    out = run_tool(grep_tool, {"patterns": ["阿青", "屋里", "五", "无此"]}, fake.ctx)
    assert out["ok"] and "=== /阿青/ ===" in out["content"]
    assert "send them in the next call:" in out["content"] and "/无此/" in out["content"].split("send them in the next call:")[1]
    assert "not shown (size limit)" in out["trace"]
    # One pattern alone past the cap: its snippets are cut, with how to narrow it.
    monkeypatch.setattr(book_reads, "GREP_OUTPUT_CAP", 40)
    single = run_tool(grep_tool, {"pattern": "。"}, fake.ctx)
    assert single["ok"] and "more snippet(s) not shown" in single["content"]


def test_grep_past_its_pattern_bound_names_the_rest():
    fake = _efficiency_book()
    out = run_tool(grep_tool, {"patterns": [f"无此{i}" for i in range(55)]}, fake.ctx)
    assert "these 5 were left out; send them in the next call: /无此50/" in out["content"]
    assert out["trace"].endswith(" · 5 patterns left for the next call")


def _grep_book() -> FakeBook:
    """Five chapters: one holding a pending change, one the run has a working copy of that the store no longer matches."""
    from wc_text.diff import diff_html
    fake = FakeBook("<p>start</p>", chapters=[
        {"id": "doc-2", "title": "第二章", "content": _PLAIN},
        {"id": "doc-3", "title": "第三章", "content": _FORMATTED},
        {"id": "doc-4", "title": "第四章", "content": "<p>一。</p><p>二。</p><p>三。</p><p>四。</p><p>五。</p>"},
        {"id": "doc-5", "title": "阿青", "content": diff_html("<p>后面。</p>", "<p>屋里没有人。</p><p>后面。</p>")},
    ])
    edit = {"paragraph": 5, "action": "replace", "html": "<p>六。</p>", "starts_with": "五"}
    assert run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [edit]}, fake.ctx)["ok"]
    fake.user_edits("doc-4", "<p>一。</p>")
    return fake


def test_grep_with_several_patterns_over_several_chapters_reads_each_chapter_once(monkeypatch):
    """The result texts are the ones grep gave when it parsed every chapter once per pattern."""
    import wc_agent.tools.book_reads as book_reads
    parsed: List[str] = []
    real = book_reads.chapter_paragraphs
    monkeypatch.setattr(book_reads, "chapter_paragraphs", lambda html: parsed.append(html) or real(html))

    fake = _grep_book()
    listings = []
    chapters = fake.ctx.document.chapters
    fake.ctx.document.chapters = lambda: listings.append(1) or chapters()
    out = run_tool(grep_tool, {"patterns": ["阿青", "屋里|门", "五|六", "不存在", "(", "屋里没有人"]}, fake.ctx)
    assert out["content"] == (
        '=== /阿青/ ===\n3 match(es) in 3 chapter(s):\n#2 "第二章" ¶2: 阿青推开门。\n#3 "第三章" ¶1: 阿青推开门。\n#5 "阿青" (title matches)\n\n'
        '=== /屋里|门/ ===\n5 match(es) in 3 chapter(s):\n#2 "第二章" ¶2: 阿青推开门。\n#2 "第二章" ¶3: 屋里没有人。\n'
        '#3 "第三章" ¶1: 阿青推开门。\n#3 "第三章" ¶2: 屋里没有人。\n#5 "阿青" ¶1: 屋里没有人。\n\n'
        # The run's working copy of #4 is searched, not the text the store holds now.
        '=== /五|六/ ===\n1 match(es) in 1 chapter(s):\n#4 "第四章" ¶5: 六。\n\n'
        '=== /不存在/ ===\nNo matches for /不存在/.\n\n'
        '=== /(/ ===\nNo matches for /(/ (not a valid regular expression; searched as plain text).\n\n'
        '=== /屋里没有人/ ===\n3 match(es) in 3 chapter(s):\n#2 "第二章" ¶3: 屋里没有人。\n#3 "第三章" ¶2: 屋里没有人。\n#5 "阿青" ¶1: 屋里没有人。')
    assert out["trace"] == "🔎 grep 6 patterns in the whole book → /阿青/ 3, /屋里|门/ 5, /五|六/ 1, /不存在/ 0, /(/ 0, /屋里没有人/ 3 (12 in all)"
    # Six patterns, five chapters: five parses, and the book listed a fixed number of times.
    assert len(parsed) == 5 and len(listings) <= 2

    scoped = run_tool(grep_tool, {"patterns": ["阿青", "。"], "chapters": ["2", "5"], "output": "chapters"}, _grep_book().ctx)
    assert scoped["content"] == (
        '=== /阿青/ ===\n2 match(es) in 2 of the 2 chapter(s) searched:\n#2 "第二章" — 1 match\n#5 "阿青" — title matches\n\n'
        '=== /。/ ===\n5 match(es) in 2 of the 2 chapter(s) searched:\n#2 "第二章" — 3 matches\n#5 "阿青" — 2 matches')
    assert scoped["trace"] == "🔎 grep 2 patterns in #2, #5 → /阿青/ 2, /。/ 5 (7 in all)"

    cut = run_tool(grep_tool, {"patterns": ["。", "人"], "max_results": 2, "context": 1}, _grep_book().ctx)
    assert cut["content"] == (
        '=== /。/ ===\n12 match(es) in 4 chapter(s); showing the first 2:\n#2 "第二章" ¶2: …门。\n#2 "第二章" ¶3: …人。\n\n'
        '=== /人/ ===\n3 match(es) in 3 chapter(s); showing the first 2:\n#2 "第二章" ¶3: …有人。\n#3 "第三章" ¶2: …有人。')

    single = run_tool(grep_tool, {"pattern": "屋里"}, _grep_book().ctx)
    assert single["content"] == '3 match(es) in 3 chapter(s):\n#2 "第二章" ¶3: 屋里没有人。\n#3 "第三章" ¶2: 屋里没有人。\n#5 "阿青" ¶1: 屋里没有人。'
    assert single["trace"] == "🔎 grep /屋里/ in the whole book → 3 matches in 3 chapter(s)"


def test_list_sizes_each_chapter_from_one_listing_of_the_book():
    fake = _grep_book()
    listings = []
    chapters = fake.ctx.document.chapters
    fake.ctx.document.chapters = lambda: listings.append(1) or chapters()
    out = run_tool(BOOK_TOOLS[2], {}, fake.ctx)
    assert out["content"] == ('#1 "Chapter 1" (1 paragraphs, 5 chars; open in the editor)\n#2 "第二章" (4 paragraphs, 24 chars)\n'
                              '#3 "第三章" (2 paragraphs, 13 chars)\n#4 "第四章" (5 paragraphs, 14 chars; changed this turn)\n'
                              '#5 "阿青" (2 paragraphs, 10 chars)')
    assert len(listings) == 1


def test_a_plain_chapter_is_rewritten_after_its_whole_text_was_read():
    fake = _efficiency_book()
    update = DOCUMENT_WRITE_TOOLS[0]
    assert run_tool(update, {"chapter": "2", "html": "<p>x</p>"}, fake.ctx)["trace"] == '⛔ rewrite of #2 "第二章" refused — not read yet'
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert run_tool(update, {"chapter": "2", "html": "<p>新的。</p>"}, fake.ctx)["ok"]
    fake2 = _efficiency_book()
    run_tool(read_chapter_tool, {"chapters": ["3"]}, fake2.ctx)
    out = run_tool(update, {"chapter": "3", "html": "<p>x</p>"}, fake2.ctx)
    assert not out["ok"] and "formatting or images a text read does not show" in out["content"]


def test_text_in_context_at_the_start_counts_until_the_chapter_changes():
    fake = _efficiency_book()
    fake.ctx.run.text_seen["doc-2"] = hash_content(_PLAIN)
    fake.user_edits("doc-2", _PLAIN + "<p>用户加的。</p>")
    assert not run_tool(DOCUMENT_WRITE_TOOLS[0], {"chapter": "2", "html": "<p>x</p>"}, fake.ctx)["ok"]


def test_edit_paragraphs_changes_paragraphs_by_number_and_refuses_a_stale_anchor():
    fake = _efficiency_book()
    out = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [
        {"paragraph": 2, "action": "replace", "html": "<p>贰。</p>", "starts_with": "二"},
        {"paragraph": 4, "action": "delete", "starts_with": "¶4 四"},
        {"paragraph": 5, "action": "insert_after", "html": "六。", "starts_with": "五"}]}, fake.ctx)
    assert out["ok"] and out["trace"] == '✏️ edited #4 "第四章" by paragraph (3 changes)'
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>一。</p><p>贰。</p><p>三。</p><p>五。</p><p>六。</p>"
    fake2 = _efficiency_book()
    stale = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 1, "action": "replace", "html": "x", "starts_with": "一"},
                                                                      {"paragraph": 3, "action": "delete", "starts_with": "二"}]}, fake2.ctx)
    # The edit that fits applies; the stale one comes back.
    assert stale["ok"] and "NOT applied (1)" in stale["content"] and "¶3 does not start with what you gave; it now reads: 三。" in stale["content"]
    assert strip_diff_markup(fake2.last_write("doc-4")) == "<p>x</p><p>二。</p><p>三。</p><p>四。</p><p>五。</p>"
    assert stale["trace"] == '✏️ edited #4 "第四章" by paragraph (1 change; 1 not applied)'
    fake3 = _efficiency_book()
    none = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 3, "action": "delete", "starts_with": "二"}]}, fake3.ctx)
    assert not none["ok"] and fake3.last_write("doc-4") is None and "1 anchor out of date" in none["trace"]


def test_writes_without_review_land_as_text_and_a_new_heading_renames_the_chapter():
    fake = _efficiency_book()
    fake.ctx.run.review_edits = False
    out = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [
        {"paragraph": 1, "action": "insert_before", "html": "<h1>Chapter Four: Morning</h1>", "starts_with": "一"},
        {"paragraph": 2, "action": "replace", "html": "<p>贰。</p>", "starts_with": "二"}]}, fake.ctx)
    assert out["ok"]
    assert fake.last_write("doc-4") == "<h1>Chapter Four: Morning</h1><p>一。</p><p>贰。</p><p>三。</p><p>四。</p><p>五。</p>"
    assert "data-diff" not in fake.last_write("doc-4")
    assert next(c for c in fake.book if c["id"] == "doc-4")["title"] == "Chapter Four: Morning"
    # A body edit under a heading that differs from a title the writer chose leaves the title alone.
    chapter = next(c for c in fake.book if c["id"] == "doc-4")
    chapter["title"] = "My Own Title"
    run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 3, "action": "replace", "html": "<p>叁。</p>", "starts_with": "三"}]}, fake.ctx)
    assert chapter["title"] == "My Own Title"


def test_a_heading_under_review_does_not_rename_and_a_taken_title_may_be_shared():
    reviewed = _efficiency_book()
    run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [
        {"paragraph": 1, "action": "insert_before", "html": "<h1>Chapter Four: Morning</h1>", "starts_with": "一"}]}, reviewed.ctx)
    assert "data-diff" in reviewed.last_write("doc-4")
    assert next(c for c in reviewed.book if c["id"] == "doc-4")["title"] == "第四章"
    direct = _efficiency_book()
    direct.ctx.run.review_edits = False
    run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [
        {"paragraph": 1, "action": "insert_before", "html": "<h1>第三章</h1>", "starts_with": "一"}]}, direct.ctx)
    assert next(c for c in direct.book if c["id"] == "doc-4")["title"] == "第三章"


from wc_text.diff_resolution import resolve_diff_markup_in_html  # noqa: E402


def _chapter(fake: FakeBook, doc_id: str) -> Dict[str, Any]:
    return next(c for c in fake.book if c["id"] == doc_id)


def test_review_off_keeps_a_pending_heading_pending_and_does_not_rename():
    pending = '<h1><ins class="diff-addition" data-diff-id="p1">Chapter Four: Dusk</ins></h1><p>一。</p><p>二。</p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-4", "title": "第四章", "content": pending}])
    fake.ctx.run.review_edits = False
    out = run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 3, "action": "replace", "html": "<p>贰。</p>", "starts_with": "二"}]}, fake.ctx)
    assert out["ok"] and "waiting for the user's review" in out["content"]
    written = fake.last_write("doc-4")
    assert 'data-diff-id="p1"' in written or "Chapter Four: Dusk</ins>" in written
    assert "data-diff" in written and "贰。" in written
    assert _chapter(fake, "doc-4")["title"] == "第四章"


def test_review_off_keeps_an_earlier_pending_deletion():
    pending = '<p><del class="diff-deletion" data-diff-id="p2">Old line.</del><ins class="diff-addition" data-diff-id="p3">New line.</ins></p><p>Other.</p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content": pending}])
    fake.ctx.run.review_edits = False
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Others.</p>", "starts_with": "Other"}]}, fake.ctx)
    written = fake.last_write("doc-2")
    assert "<del" in written
    assert resolve_diff_markup_in_html(written, "reject") == "<p>Old line.</p><p>Other.</p>"
    assert resolve_diff_markup_in_html(written, "accept") == "<p>New line.</p><p>Others.</p>"


def test_review_off_rename_is_reported_and_the_old_title_still_resolves():
    fake = _efficiency_book()
    fake.ctx.run.review_edits = False
    out = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [
        {"paragraph": 1, "action": "insert_before", "html": "<h1>Chapter Four: Morning</h1>", "starts_with": "一"}]}, fake.ctx)
    assert 'now titled "Chapter Four: Morning"' in out["content"]
    again = run_tool(edit_paragraphs_tool, {"chapter": "第四章", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>壹。</p>", "starts_with": "一"}]}, fake.ctx)
    assert again["ok"], again
    assert "壹。" in fake.last_write("doc-4") and len(fake.book) == 4


def test_review_off_selection_rewrite_lands_as_text():
    fake = FakeBook("<p>Keep this. Change this.</p><p>other</p>", selected_text="Change this.")
    fake.ctx.run.review_edits = False
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Changed.</p>"}, fake.ctx)["ok"]
    assert fake.last_write("doc-1") == "<p>Keep this. Changed.</p><p>other</p>"
    assert run_tool(edit, {"edits": [{"search": "<p>other</p>", "replace": "<p>others</p>"}]}, fake.ctx)["ok"]
    assert fake.last_write("doc-1") == "<p>Keep this. Changed.</p><p>others</p>"


def test_review_off_results_do_not_promise_a_review_and_rename_chapter_writes_text():
    from wc_agent.tools.document_writes import rename_chapter_tool, replace_text_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Old Name", "content": "<h1>Old Name</h1><p>A cat sat.</p>"}])
    fake.ctx.run.review_edits = False
    out = run_tool(replace_text_tool, {"find": "cat", "replace": "dog", "chapters": ["2"], "expect": 1}, fake.ctx)
    assert out["ok"] and "applied directly" in out["content"] and "reviews" not in out["content"]
    renamed = run_tool(rename_chapter_tool, {"chapter": "2", "title": "New Name"}, fake.ctx)
    assert renamed["ok"], renamed
    assert fake.last_write("doc-2") == "<h1>New Name</h1><p>A dog sat.</p>"


def test_review_off_snapshots_the_start_chapter_once():
    fake = FakeBook("<p>One.</p><p>Two.</p>")
    run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>Uno.</p>", "starts_with": "One"}]}, fake.ctx)
    assert fake.snapshots == []  # a diff on the start chapter: the tab's version and Reject cover it
    direct = FakeBook("<p>One.</p><p>Two.</p>")
    direct.ctx.run.review_edits = False
    for n, text in ((1, "One"), (2, "Two")):
        run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": n, "action": "replace", "html": "<p>x</p>", "starts_with": text}]}, direct.ctx)
    assert direct.snapshots == ["doc-1"]
    selection = FakeBook("<p>Keep this. Change this.</p>", selected_text="Change this.")
    selection.ctx.run.review_edits = False
    run_tool(DOCUMENT_WRITE_TOOLS[2], {"html": "<p>Changed.</p>"}, selection.ctx)
    assert selection.snapshots == ["doc-1"]


def test_rename_chapter_rewrites_an_earlier_turns_pending_heading_inside_the_change():
    from wc_agent.tools.document_writes import rename_chapter_tool
    pending = '<h1><del class="diff-deletion" data-diff-id="a">Old Name</del><ins class="diff-addition" data-diff-id="b">New Name</ins></h1><p>x</p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Old Name", "content": pending}])
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Custom"}, fake.ctx)
    assert out["ok"] and "still waiting for the user's review" in out["content"], out
    stored = _chapter(fake, "doc-2")
    assert stored["title"] == "Old Name"  # the title follows on Accept
    assert resolve_diff_markup_in_html(stored["content"], "accept") == "<h1>Custom</h1><p>x</p>"
    assert resolve_diff_markup_in_html(stored["content"], "reject") == "<h1>Old Name</h1><p>x</p>"


def test_renaming_after_an_earlier_turn_inserted_the_heading_as_a_diff():
    """Live: a turn inserted each chapter's <h1> (review on), and the next turn's renumbering was refused 51 times."""
    from wc_agent.tools.document_writes import rename_chapter_tool
    first = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Part 2 Chapter 6", "content": "<p>Rain fell.</p>"}])
    assert run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [
        {"paragraph": 1, "action": "insert_before", "starts_with": "Rain", "html": "<h1>Part 2 Chapter 6</h1>"}]}, first.ctx)["ok"]
    inserted = first.last_write("doc-2")
    later = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Part 2 Chapter 6", "content": inserted}])
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Part 2 Chapter 2"}, later.ctx)
    assert out["ok"], out
    stored = _chapter(later, "doc-2")["content"]
    assert resolve_diff_markup_in_html(stored, "accept") == "<h1>Part 2 Chapter 2</h1><p>Rain fell.</p>"
    assert resolve_diff_markup_in_html(stored, "reject") == "<p>Rain fell.</p>"
    # The reviewed content has no heading, so the title takes the new name now: Reject keeps it, Accept needs no change.
    assert _chapter(later, "doc-2")["title"] == "Part 2 Chapter 2"
    assert title_following_heading(stored, resolve_diff_markup_in_html(stored, "accept"), "Part 2 Chapter 2") is None


def test_renaming_with_a_pending_block_ahead_of_the_heading_is_refused_plainly():
    from wc_agent.tools.document_writes import rename_chapter_tool
    content = '<p><ins class="diff-addition" data-diff-id="e">Epigraph.</ins></p><h1>Old</h1><p>Body.</p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Old", "content": content}])
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "New"}, fake.ctx)
    assert not out["ok"] and "accept or reject the heading change first" in out["content"] and out.get("retryable") is False
    assert _chapter(fake, "doc-2") == {"id": "doc-2", "title": "Old", "content": content}


def test_review_off_heading_change_renames_even_a_title_that_differed():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "3. The Storm", "content": "<h1>The Storm</h1><p>Rain.</p>"}])
    fake.ctx.run.review_edits = False
    out = run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [
        {"paragraph": 1, "action": "replace", "html": "<h1>The Great Storm</h1>", "starts_with": "The Storm"}]}, fake.ctx)
    assert out["ok"] and 'now titled "The Great Storm"' in out["content"]
    assert _chapter(fake, "doc-2")["title"] == "The Great Storm"
    # A body edit under an unchanged heading leaves a differing title alone (nothing is migrated).
    other = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "3. The Storm", "content": "<h1>The Storm</h1><p>Rain.</p>"}])
    other.ctx.run.review_edits = False
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Hail.</p>", "starts_with": "Rain"}]}, other.ctx)
    assert _chapter(other, "doc-2")["title"] == "3. The Storm"


def test_a_mode_change_mid_run_rebases_the_chapters():
    from wc_agent.tools.chapter_state import set_review_mode
    on_off = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content": "<p>Alpha.</p><p>Beta.</p>"}])
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>A.</p>", "starts_with": "Alpha"}]}, on_off.ctx)
    set_review_mode(on_off.ctx, False)
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>B.</p>", "starts_with": "Beta"}]}, on_off.ctx)
    # The first, reviewed change is not accepted by the direct write: Reject still restores it.
    assert resolve_diff_markup_in_html(on_off.last_write("doc-2"), "reject").startswith("<p>Alpha.</p>")
    off_on = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content": "<p>Alpha.</p><p>Beta.</p>"}])
    off_on.ctx.run.review_edits = False
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>A.</p>", "starts_with": "Alpha"}]}, off_on.ctx)
    set_review_mode(off_on.ctx, True)
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>B.</p>", "starts_with": "Beta"}]}, off_on.ctx)
    # The direct change stays applied: only the new one is under review.
    assert resolve_diff_markup_in_html(off_on.last_write("doc-2"), "reject") == "<p>A.</p><p>Beta.</p>"


def test_a_mode_change_leaves_a_chapter_the_user_edited_to_be_refused():
    from wc_agent.tools.chapter_state import set_review_mode
    from wc_agent.tools.document_writes import update_document_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content": "<p>Alpha.</p><p>Beta.</p>"}])
    fake.ctx.run.html_shown.add("doc-2")
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>A.</p>", "starts_with": "Alpha"}]}, fake.ctx)
    fake.user_edits("doc-2", fake.last_write("doc-2") + "<p>The user typed this.</p>")
    set_review_mode(fake.ctx, False)
    out = run_tool(update_document_tool, {"chapter": "2", "html": "<p>A stale rewrite.</p>"}, fake.ctx)
    assert not out["ok"] and "edited" in out["content"]
    assert "The user typed this." in _chapter(fake, "doc-2")["content"]


def test_a_mode_change_on_a_selection_turn_keeps_the_earlier_hunk_pending():
    from wc_agent.tools.chapter_state import set_review_mode
    fake = FakeBook("<p>Keep this. Change this.</p><p>other</p>", selected_text="Change this.")
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Changed.</p>"}, fake.ctx)["ok"]
    assert "data-diff" in fake.last_write("doc-1")
    set_review_mode(fake.ctx, False)
    assert run_tool(edit, {"edits": [{"search": "<p>other</p>", "replace": "<p>others</p>"}]}, fake.ctx)["ok"]
    written = fake.last_write("doc-1")
    assert resolve_diff_markup_in_html(written, "reject").startswith("<p>Keep this. Change this.</p>")


def test_rename_chapter_allows_a_shared_title_and_fixes_a_mismatched_heading():
    from wc_agent.tools.document_writes import rename_chapter_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Harbor", "content": "<h1>Harbor</h1><p>x</p>"},
                                             {"id": "doc-3", "title": "Hills", "content": "<h1>An old heading</h1><p>y</p>"}])
    shared = run_tool(rename_chapter_tool, {"chapter": "3", "title": "Harbor"}, fake.ctx)
    assert shared["ok"] and _chapter(fake, "doc-3")["title"] == "Harbor"
    assert _chapter(fake, "doc-3")["content"] == "<h1>Harbor</h1><p>y</p>"
    assert "doc-3" in fake.snapshots  # the heading it overwrote read something else: a version keeps it
    same = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Harbor", "content": "<h1>Old heading</h1><p>x</p>"}])
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Harbor"}, same.ctx)
    assert out["ok"] and _chapter(same, "doc-2")["content"] == "<h1>Harbor</h1><p>x</p>"


def test_rename_chapter_refuses_a_chapter_the_user_edited_meanwhile():
    from wc_agent.tools.document_writes import rename_chapter_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Harbor", "content": "<h1>Harbor</h1><p>x</p>"}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    fake.ctx.run.known["doc-2"] = "<h1>Harbor</h1><p>x</p>"
    fake.user_edits("doc-2", "<h1>Harbor</h1><p>x</p><p>New paragraph.</p>")
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Bay"}, fake.ctx)
    assert not out["ok"] and "edited" in out["content"]
    assert _chapter(fake, "doc-2")["title"] == "Harbor" and _chapter(fake, "doc-2")["content"].startswith("<h1>Harbor</h1>")


def test_renaming_the_runs_own_pending_heading_leaves_the_title_to_the_review():
    from wc_agent.tools.document_writes import rename_chapter_tool
    from wc_text.title_sync import reviewed_h1_text
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Old", "content": "<h1>Old</h1><p>Body.</p>"}])
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<h1>New</h1>", "starts_with": "Old"}]}, fake.ctx)
    fake.ctx.run.docs.clear()  # a rebase or a restart: the run's own change is still recognised
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Newer"}, fake.ctx)
    assert out["ok"] and "accepts" in out["content"]
    stored = _chapter(fake, "doc-2")["content"]
    assert _chapter(fake, "doc-2")["title"] == "Old"
    rejected = resolve_diff_markup_in_html(stored, "reject")
    assert reviewed_h1_text(rejected) == _chapter(fake, "doc-2")["title"]
    assert reviewed_h1_text(resolve_diff_markup_in_html(stored, "accept")) == "Newer"


def test_a_repeated_exact_title_is_ambiguous_everywhere():
    from wc_agent.tools.document_writes import rename_chapter_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Harbor", "content": "<p>a</p>"},
                                             {"id": "doc-3", "title": "Harbor", "content": "<p>b</p>"},
                                             {"id": "doc-4", "title": "Shore", "content": "<p>c</p>"}])
    by_title = run_tool(edit_paragraphs_tool, {"chapter": "Harbor", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>x</p>", "starts_with": "a"}]}, fake.ctx)
    assert not by_title["ok"] and "matches 2 chapters" in by_title["content"]
    from wc_text.chapters import resolve_chapter
    # Exact twins beside a longer title: still ambiguous, never the first twin.
    twins = [{"id": "a", "title": "Harbor"}, {"id": "b", "title": "Harbor"}, {"id": "c", "title": "Harbor Town"}]
    assert isinstance(resolve_chapter("Harbor", twins), str) and "matches 2 chapters" in resolve_chapter("Harbor", twins)
    new = run_tool(DOCUMENT_WRITE_TOOLS[0], {"new_chapter": "Harbor", "html": "<p>z</p>"}, fake.ctx)
    assert not new["ok"] and "2 chapters are titled" in new["content"]
    fake.ctx.run.created.add("doc-4")
    replace = run_tool(rename_chapter_tool, {"chapter": "4", "title": "Harbor", "replace": True}, fake.ctx)
    assert not replace["ok"] and "not clear which one" in replace["content"]


def test_renaming_to_what_the_runs_pending_heading_already_reads_succeeds():
    from wc_agent.tools.document_writes import rename_chapter_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<h1>Chapter 2</h1><p>Body.</p>"}])
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<h1>Chapter 3</h1>", "starts_with": "Chapter 2"}]}, fake.ctx)
    out = run_tool(rename_chapter_tool, {"chapter": "2", "title": "Chapter 3"}, fake.ctx)
    assert out["ok"] and "already reads" in out["content"] and not out.get("retryable")


def test_renaming_a_selection_turns_pending_heading_is_refused_and_keeps_the_rewrite():
    from wc_agent.tools.document_writes import rename_chapter_tool
    fake = FakeBook("<h1>Old</h1><p>Keep this. Change this.</p>", selected_text="Change this.")
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Changed.</p>"}, fake.ctx)["ok"]
    assert run_tool(edit, {"edits": [{"search": "<h1>Old</h1>", "replace": "<h1>New</h1>"}]}, fake.ctx)["ok"]
    rewritten = fake.last_write("doc-1")
    same = run_tool(rename_chapter_tool, {"chapter": "1", "title": "New"}, fake.ctx)
    assert same["ok"] and "already reads" in same["content"]
    out = run_tool(rename_chapter_tool, {"chapter": "1", "title": "Newer"}, fake.ctx)
    assert not out["ok"] and "selection" in out["content"]
    assert fake.last_write("doc-1") == rewritten
    assert resolve_diff_markup_in_html(rewritten, "accept") == "<h1>New</h1><p>Keep this. Changed.</p>"


def test_new_chapter_under_an_existing_chapters_old_title_creates_a_new_one():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Harbor", "content": "<h1>Harbor</h1><p>x</p>"}])
    fake.ctx.run.review_edits = False
    run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{"paragraph": 1, "action": "replace", "html": "<h1>Bay</h1>", "starts_with": "Harbor"}]}, fake.ctx)
    assert _chapter(fake, "doc-2")["title"] == "Bay"
    out = run_tool(DOCUMENT_WRITE_TOOLS[0], {"new_chapter": "Harbor", "html": "<p>A new chapter.</p>"}, fake.ctx)
    assert out["ok"], out
    assert _chapter(fake, "doc-2")["content"] == "<h1>Bay</h1><p>x</p>" and fake.created == 1


def test_review_off_wording_follows_a_chapter_kept_as_a_diff():
    from wc_agent.tools.document_writes import replace_text_tool
    pending = '<p><ins class="diff-addition" data-diff-id="p">A cat sat.</ins></p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content": pending}])
    fake.ctx.run.review_edits = False
    out = run_tool(replace_text_tool, {"find": "cat", "replace": "dog", "chapters": ["2"], "expect": 1}, fake.ctx)
    assert out["ok"] and "each a change the user reviews" in out["content"] and "chapter(s), applied directly" not in out["content"]


def test_a_card_is_read_and_edited_entry_by_entry_and_a_slipped_anchor_lands():
    card = "<h1>人物卡</h1><h2>林霜</h2><ul><li><p>身份：港务局引航员，三级。</p></li><li><p>资质：甲等。</p></li></ul>"
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "人物卡", "content": card}])
    read = run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert "¶3 • 身份：港务局引航员，三级。" in read["content"] and 'read it with format="html" first' in read["content"]
    out = run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [
        {"paragraph": 3, "action": "replace", "html": "<p>身份：港务局引航员，四级。</p>", "starts_with": "身份：港务局引杭员"}]}, fake.ctx)
    assert out["ok"]
    assert strip_diff_markup(fake.last_write("doc-2")) == "<h1>人物卡</h1><h2>林霜</h2><ul><li><p>身份：港务局引航员，四级。</p></li><li><p>资质：甲等。</p></li></ul>"


def test_read_takes_a_list_of_scattered_paragraphs():
    fake = _efficiency_book()
    out = run_tool(read_chapter_tool, {"chapters": ["4"], "paragraphs": "1,3-4，5"}, fake.ctx)
    assert out["ok"] and "¶1 一。" in out["content"] and "¶3 三。\n¶4 四。" in out["content"] and "¶5 五。" in out["content"] and "¶2 二。" not in out["content"]


def test_plan_done_on_a_write_marks_the_item_and_starts_the_next():
    fake = _efficiency_book()
    run_tool(plan_tool, {"items": [{"id": "ch2", "title": "改写第二章", "status": "in_progress"}, {"id": "ch4", "title": "改写第四章"}]}, fake.ctx)
    refused = run_tool(DOCUMENT_WRITE_TOOLS[0], {"chapter": "2", "html": "<p>新。</p>", "plan_done": "ch2"}, fake.ctx)
    assert not refused["ok"] and fake.ctx.run.plan[0]["status"] == "in_progress"
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    out = run_tool(DOCUMENT_WRITE_TOOLS[0], {"chapter": "2", "html": "<p>新。</p>", "plan_done": ["ch2"]}, fake.ctx)
    assert out["ok"] and out["trace"].endswith("· 📋 plan 1/2") and "☑ [ch2] 改写第二章\n▶ [ch4] 改写第四章" in out["content"]
    out = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 1, "action": "delete", "starts_with": "一"}], "plan_done": "ch4, nope"}, fake.ctx)
    assert '(plan_done: "nope" is not in the plan.)' in out["content"]
    assert [i["status"] for i in fake.ctx.run.plan] == ["done", "done"]


def test_eight_lookup_only_steps_get_one_reminder():
    reads = [calls("", (f"c{i}", "read_chapter", json.dumps({"chapter": "1", "paragraphs": str(i + 1)}))) for i in range(10)]
    h = Harness([*reads, DONE], budgets={"maxSteps": 0})
    asyncio.run(h.run.start())
    said = [any("only looked things up" in (m.get("content") or "") for m in r) for r in h.requests]
    assert said.index(True) == 8
    assert "The last 8 steps only looked things up and wrote nothing" in h.requests[8][-1]["content"]
    assert sum("only looked things up" in (m.get("content") or "") for m in h.requests[10]) == 1


# ── whole rewrites that would lose text ──────────────────────────────────────

from wc_agent.tools.document_writes import update_document_tool  # noqa: E402


def _timeline_entry(n: int) -> str:
    return f"<p>第{n}章：{'事件' * 20}，人物{n}登场。</p>"


_TIMELINE = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(20))


def test_a_shrinking_rewrite_is_held_once_and_applied_on_confirm():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    shorter = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(14)) + "<p>第21章：新事件。</p>"
    # Even if confirm=True is sent preemptively on the first call, it is held once so the agent double-checks.
    first = run_tool(update_document_tool, {"chapter": "2", "html": shorter, "confirm": True}, fake.ctx)
    assert not first["ok"] and "was NOT applied yet" in first["content"] and "edit_paragraphs" in first["content"]
    assert "Your draft is KEPT" in first["content"] and 'update_document(chapter="2", html="", confirm=true)' in first["content"]
    assert "held — would drop" in first["trace"] and "(confirm to apply)" in first["trace"]
    assert strip_diff_markup(fake.last_write("doc-2") or _TIMELINE) == _TIMELINE

    # Empty html without confirm=True must NOT silently apply the held draft.
    unconfirmed = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": False}, fake.ctx)
    assert not unconfirmed["ok"] and "confirm=true" in unconfirmed["content"]
    assert "doc-2" in fake.ctx.run.pending_rewrites

    # Streaming confirm payload with html="" must NOT paint a blank preview over the open editor.
    fake.previews.clear()
    assert update_document_tool.preview(json.dumps({"chapter": "2", "html": "", "confirm": True}), fake.ctx) is False
    assert fake.previews == []

    # Confirming with empty html + confirm=True (or "true") applies the kept draft without re-sending the text.
    confirmed = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": "true"}, fake.ctx)
    assert confirmed["ok"] and "第21章：新事件" in strip_diff_markup(fake.last_write("doc-2"))
    assert "doc-2" not in fake.ctx.run.pending_rewrites


def test_held_shrinking_rewrite_interactions_with_held_text_and_user_edits():
    # 1. An abandoned pending_rewrite on #2 must NOT hijack held_text placement from a missing chapter.
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    shorter = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(14)) + "<p>第21章：新事件。</p>"
    full_replacement = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(20)) + "<p>第22章：新事件。</p>"
    assert not run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake.ctx)["ok"]
    assert not run_tool(update_document_tool, {"chapter": "9", "html": full_replacement}, fake.ctx)["ok"]
    assert fake.ctx.run.held_text is not None
    placed = run_tool(update_document_tool, {"chapter": "2", "html": ""}, fake.ctx)
    assert placed["ok"] and "第22章：新事件" in strip_diff_markup(fake.last_write("doc-2"))
    assert fake.ctx.run.held_text is None

    # 2. A missing-chapter held_text that triggers rewrite_loss on #2 clears held_text once confirmed.
    fake2 = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake2.ctx)
    assert not run_tool(update_document_tool, {"chapter": "9", "html": shorter}, fake2.ctx)["ok"]
    assert fake2.ctx.run.held_text is not None
    assert not run_tool(update_document_tool, {"chapter": "2", "html": ""}, fake2.ctx)["ok"]
    confirmed = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": True}, fake2.ctx)
    assert confirmed["ok"] and "第21章：新事件" in strip_diff_markup(fake2.last_write("doc-2"))
    assert fake2.ctx.run.held_text is None

    # 3. User editing #2 during the run clears both pending_rewrites and rewrite_loss_warned so a fresh shrink is held again.
    fake3 = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake3.ctx)
    assert not run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake3.ctx)["ok"]
    # Simulate user editing #2 externally.
    fake3.book[1]["content"] = _TIMELINE + "<p>第23章：新事件。</p>"
    meanwhile = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": True}, fake3.ctx)
    assert not meanwhile["ok"] and "edited" in meanwhile["content"]
    assert "doc-2" not in fake3.ctx.run.pending_rewrites
    assert "doc-2" not in fake3.ctx.run.rewrite_loss_warned
    # Re-reading and sending a shrinking rewrite must hold once again instead of silently dropping the user's edit.
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake3.ctx)
    held_again = run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake3.ctx)
    assert not held_again["ok"] and "was NOT applied yet" in held_again["content"]


def test_a_shrinking_rewrite_still_accepts_full_resend_and_guards_stale_confirm():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    shorter = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(14)) + "<p>第21章：新事件。</p>"
    first = run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake.ctx)
    assert not first["ok"]
    # Legacy full-HTML resend still works and clears the held draft.
    second = run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake.ctx)
    assert second["ok"] and "第21章：新事件" in strip_diff_markup(fake.last_write("doc-2"))
    assert "doc-2" not in fake.ctx.run.pending_rewrites
    # Confirming when nothing is held returns a clear non-retryable refusal.
    nothing = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": True}, fake.ctx)
    assert not nothing["ok"] and "no held rewrite" in nothing["content"]

    # If the chapter changes after the draft is held, confirm refuses instead of overwriting newer edits.
    fake2 = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake2.ctx)
    held = run_tool(update_document_tool, {"chapter": "2", "html": shorter}, fake2.ctx)
    assert not held["ok"] and "doc-2" in fake2.ctx.run.pending_rewrites
    fake2.ctx.run.pending_rewrites["doc-2"]["contentHash"] = "stale-hash"
    expired = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": True}, fake2.ctx)
    assert not expired["ok"] and "changed after it was held" in expired["content"]
    assert "doc-2" not in fake2.ctx.run.pending_rewrites


def test_held_shrinking_rewrite_survives_snapshot_restore_and_applies_plan_done():
    from wc_agent.tools.plan import plan_tool
    chapters = [{"id": "doc-2", "title": "时间线", "content": _TIMELINE}]
    h = Harness([DONE], chapters=chapters)
    run_tool(plan_tool, {"items": [{"id": "trim", "title": "Trim chapter 2", "status": "in_progress"}]}, h.fake.ctx)
    run_tool(read_chapter_tool, {"chapters": ["2"]}, h.fake.ctx)
    shorter = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(14)) + "<p>第21章：新事件。</p>"
    held = run_tool(update_document_tool, {"chapter": "2", "html": shorter, "plan_done": ["trim"]}, h.fake.ctx)
    assert not held["ok"]
    assert h.fake.ctx.run.plan[0]["status"] == "in_progress"

    # Snapshot + restore preserves pending_rewrites (e.g. across an API restart).
    snap = h.run.snapshot()
    assert "doc-2" in snap["run"]["pendingRewrites"]
    h2 = Harness([DONE], chapters=chapters)
    h2.run.restore(snap, lambda doc_id: next((c["content"] for c in h2.fake.book if c["id"] == doc_id), None))
    confirmed = run_tool(update_document_tool, {"chapter": "2", "html": "", "confirm": True}, h2.fake.ctx)
    assert confirmed["ok"] and "第21章：新事件" in strip_diff_markup(h2.fake.last_write("doc-2"))
    assert h2.fake.ctx.run.plan[0]["status"] == "done"


def test_agent_loop_confirms_held_shrinking_rewrite_without_resending_html():
    shorter = "<h1>时间线</h1>" + "".join(_timeline_entry(i + 1) for i in range(14)) + "<p>第21章：新事件。</p>"
    h = Harness(
        [
            calls("", ("c1", "update_document", json.dumps({"chapter": "2", "html": shorter}))),
            calls("", ("c2", "update_document", json.dumps({"chapter": "2", "html": "", "confirm": True}))),
            DONE,
        ],
        write_protocol="tools",
        policy={"continueAfterWrites": True, "feedBackFailedWrites": True},
        chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}],
    )
    run_tool(read_chapter_tool, {"chapters": ["2"]}, h.fake.ctx)
    asyncio.run(h.run.start())
    assert h.summary["endReason"] == "answered"
    assert "第21章：新事件" in strip_diff_markup(h.fake.last_write("doc-2"))
    assert any("held — would drop" in t for t in h.summary["trace"])
    assert any('rewrote #2 "时间线"' in t for t in h.summary["trace"])


def test_a_folded_timeline_is_refused_as_elided():
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "时间线", "content": _TIMELINE}])
    run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    folded = "<h1>时间线</h1><p>第1–19章：见原条目。</p>" + "".join(_timeline_entry(i + 20) for i in range(30))
    out = run_tool(update_document_tool, {"chapter": "2", "html": folded}, fake.ctx)
    assert not out["ok"] and "not applied (elided)" in out["trace"]


# ── moving text the book already has (paragraph_moves) ───────────────────────
from wc_agent.tools.paragraph_moves import copy_paragraphs_tool, move_chapter_tool  # noqa: E402
from wc_text.title_sync import title_following_heading  # noqa: E402


def _chapter(fake, doc_id):
    return next(c for c in fake.book if c["id"] == doc_id)


def _titles(fake):
    return [c["title"] for c in fake.book]


def test_a_chapter_is_split_into_a_new_chapter_right_after_it_without_re_typing():
    """2026-10-24: a request to split a chapter re-typed ~20,000 characters to move text."""
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "3-5", "starts_with": "三", "last_starts_with": "五",
                                          "new_chapter": "第四章（下）"}, fake.ctx)
    assert out["ok"], out
    assert _titles(fake) == ["Chapter 1", "第二章", "第三章", "第四章", "第四章（下）"]
    assert strip_diff_markup(fake.last_write("new-1")) == "<p>三。</p><p>四。</p><p>五。</p>"
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>一。</p><p>二。</p>"
    assert "diff-deletion" in fake.last_write("doc-4")  # the move is reviewable at the source
    assert out["trace"] == '✂️ moved ¶3–5 of #4 "第四章" → new #5 "第四章（下）" (3 ¶)'


def test_a_new_chapter_can_be_placed_anywhere_and_the_source_keeps_its_place():
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1", "starts_with": "一", "new_chapter": "序", "after_chapter": 0}, fake.ctx)
    assert out["ok"], out
    assert _titles(fake) == ["序", "Chapter 1", "第二章", "第三章", "第四章"]
    assert "#1 \"序\"" in out["content"] and "moved down by one" in out["content"]
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>二。</p><p>三。</p><p>四。</p><p>五。</p>"


def test_paragraphs_are_moved_into_another_chapter_after_a_named_paragraph():
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "4-5", "starts_with": "四", "last_starts_with": "五",
                                          "to_chapter": "2", "after_paragraph": 2, "after_starts_with": "阿青"}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-2")) == "<h1>第二章</h1><p>阿青推开门。</p><p>四。</p><p>五。</p><p>屋里没有人。</p><p>她坐了下来。</p>"
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>一。</p><p>二。</p><p>三。</p>"


def test_a_copy_leaves_the_source_as_it_was_and_goes_to_the_end_by_default():
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1-2", "starts_with": "一", "last_starts_with": "二",
                                          "to_chapter": "2", "move": False}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-2")).endswith("<p>她坐了下来。</p><p>一。</p><p>二。</p>")
    assert fake.last_write("doc-4") is None
    assert out["trace"].startswith("📄 copied")


def test_paragraphs_are_moved_within_their_own_chapter():
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1", "starts_with": "一", "to_chapter": "4"}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>二。</p><p>三。</p><p>四。</p><p>五。</p><p>一。</p>"
    nothing = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "2-3", "starts_with": "三", "last_starts_with": "四",
                                              "to_chapter": "4", "after_paragraph": 2, "after_starts_with": "三"}, fake.ctx)
    assert nothing["ok"] is False and "already there" in nothing["content"]


def test_a_range_to_the_chapters_end_needs_no_last_anchor():
    """Live: merging chapters moved each whole chapter, and every move was refused for a missing last_starts_with."""
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1-5", "starts_with": "一", "to_chapter": "2"}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-2")).endswith("<p>一。</p><p>二。</p><p>三。</p><p>四。</p><p>五。</p>")
    short = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1-4", "starts_with": "一", "to_chapter": "2"}, short.ctx)
    assert out["ok"] is False and "last_starts_with is empty" in out["content"]
    assert short.last_write("doc-2") is None and short.last_write("doc-4") is None


def test_a_stale_anchor_changes_nothing_and_shows_what_the_paragraph_reads():
    fake = _efficiency_book()
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "2-3", "starts_with": "二", "last_starts_with": "五",
                                          "new_chapter": "x"}, fake.ctx)
    assert out["ok"] is False and "¶3 does not start with what you gave; it now reads: 三。" in out["content"]
    assert fake.created == 0 and fake.last_write("doc-4") is None


def test_a_move_into_a_chapter_the_user_changed_meanwhile_is_refused():
    fake = _efficiency_book()
    run_tool(read_chapter_tool, {"chapters": ["2"], "format": "html"}, fake.ctx)
    fake.user_edits("doc-2", "<p>用户改过。</p>")
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "4", "paragraphs": "1", "starts_with": "一", "to_chapter": "2"}, fake.ctx)
    assert out["ok"] is False and "edited by the user meanwhile" in out["trace"]
    assert fake.last_write("doc-4") is None


def test_move_chapter_reorders_without_touching_text():
    fake = _efficiency_book()
    out = run_tool(move_chapter_tool, {"chapter": "4", "position": 2}, fake.ctx)
    assert out["ok"] and _titles(fake) == ["Chapter 1", "第四章", "第二章", "第三章"]
    assert "between #2 and #4 moved down by one" in out["content"]
    assert fake.last_write("doc-4") is None
    assert run_tool(move_chapter_tool, {"chapter": "2", "position": 2}, fake.ctx)["content"].endswith("is already at #2.")


def test_edit_paragraphs_deletes_a_range_in_one_edit():
    fake = _efficiency_book()
    out = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 2, "action": "delete", "starts_with": "二",
                                                                     "through": 4, "through_starts_with": "四"}]}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("doc-4")) == "<p>一。</p><p>五。</p>"
    stale = run_tool(edit_paragraphs_tool, {"chapter": "4", "edits": [{"paragraph": 1, "action": "delete", "starts_with": "一",
                                                                       "through": 2, "through_starts_with": "二"}]}, fake.ctx)
    assert stale["ok"] is False and "¶2 (the end of the range) does not start with what you gave" in stale["content"]


def test_moved_paragraphs_keep_their_images_and_list_entries_exactly():
    img = '<p><img src="data:image/png;base64,AAAA" alt="a"></p>'
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "第二章", "content": f"<p>甲。</p>{img}<ul><li><p>乙</p></li><li><p>丙</p></li></ul><p>丁。</p>"}])
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "2", "paragraphs": "2-4", "starts_with": "[image]", "last_starts_with": "丙",
                                          "new_chapter": "第三章"}, fake.ctx)
    assert out["ok"], out
    assert strip_diff_markup(fake.last_write("new-1")) == f"{img}<ul><li><p>乙</p></li><li><p>丙</p></li></ul>"
    assert strip_diff_markup(fake.last_write("doc-2")) == "<p>甲。</p><p>丁。</p>"


def test_a_selection_that_is_gone_does_not_lock_the_chapter_for_the_rest_of_the_turn():
    """2026-10-25: a stale selection (already rewritten last turn) went nowhere, and then edit_paragraphs,
    replace_text and a whole rewrite were all refused for ten steps."""
    from wc_agent.tools.document_writes import replace_text_tool
    fake = FakeBook("<p>甲。</p><p>乙。</p>", selected_text="早已不在这一章里的旧选区。")
    out = run_tool(DOCUMENT_WRITE_TOOLS[2], {"html": "<p>新的。</p>"}, fake.ctx)
    assert out["ok"] is False and "the selection is gone" in out["trace"] and "not blocked" in out["content"]
    assert fake.ctx.run.selection_attempted is False
    edited = run_tool(edit_paragraphs_tool, {"edits": [{"paragraph": 2, "action": "replace", "starts_with": "乙", "html": "<p>丙。</p>"}]}, fake.ctx)
    assert edited["ok"], edited
    replaced = run_tool(replace_text_tool, {"find": "甲", "replace": "丁", "expect": 1, "chapters": ["1"]}, fake.ctx)
    assert replaced["ok"], replaced


def test_replace_text_says_a_locked_chapter_was_not_searched():
    from wc_agent.tools.document_writes import replace_text_tool
    fake = FakeBook("<p>甲。</p>", selected_text="甲。")
    fake.ctx.run.selection_attempted = True  # a selection rewrite landed or is in flight this turn
    out = run_tool(replace_text_tool, {"find": "甲", "replace": "丁", "expect": 1, "chapters": ["1"]}, fake.ctx)
    assert out["ok"] is False and "not searched" in out["trace"] and "selection rewrite" in out["content"]


# ── Tables (docs/features/tables.md) ─────────────────────────────────────────

_TABLE = ("<table><tbody><tr><th><p>name</p></th><th><p>kind</p></th></tr>"
          "<tr><td><p>apple</p></td><td><p>fruit</p></td></tr></tbody></table>")


def _table_book() -> FakeBook:
    return FakeBook("<p>start</p>", chapters=[{"id": "doc-5", "title": "Notes", "content": f"<p>intro</p>{_TABLE}<p>end</p>"}])


def test_a_text_read_shows_a_table_as_one_paragraph_of_rows():
    fake = _table_book()
    out = run_tool(read_chapter_tool, {"chapters": ["2"]}, fake.ctx)
    assert "¶2 [table]\n| name | kind |\n| --- | --- |\n| apple | fruit |\n¶3 end" in out["content"]
    hits = run_tool(grep_tool, {"pattern": "apple"}, fake.ctx)
    assert "¶2" in hits["content"]


def test_edit_paragraphs_rewrites_a_table_from_pipe_rows_as_a_reviewable_row_change():
    fake = _table_book()
    out = run_tool(edit_paragraphs_tool, {"chapter": "2", "edits": [{
        "paragraph": 2, "action": "replace", "starts_with": "[table] | name | kind |",
        "html": "| name | kind |\n| --- | --- |\n| apple | fruit |\n| pear | fruit |"}]}, fake.ctx)
    assert out["ok"], out
    written = fake.last_write("doc-5")
    # The added row is marked as a row; nothing else in the table changed.
    assert '<tr data-diff-row="insert"' in written and written.count("data-diff-row") == 1
    assert strip_diff_markup(written) == (
        "<p>intro</p><table><tbody><tr><th><p>name</p></th><th><p>kind</p></th></tr>"
        "<tr><td><p>apple</p></td><td><p>fruit</p></td></tr><tr><td><p>pear</p></td><td><p>fruit</p></td></tr></tbody></table><p>end</p>")
    assert resolve_diff_markup_in_html(written, "reject") == f"<p>intro</p>{_TABLE}<p>end</p>"


def test_replace_text_that_matches_nothing_quotes_the_nearest_text():
    """Live: misses said only "No … found" — a sentence copied a character off, or split by bold."""
    from wc_agent.tools.document_writes import replace_text_tool
    fake = FakeBook("<p>start</p>", chapters=[{"id": "doc-2", "title": "Two", "content":
                    "<p>The harbor was quiet that morning, and the boats slept.</p><p>She walked to the <strong>end</strong> of the pier.</p>"}])
    near = run_tool(replace_text_tool, {"find": "the harbor was quiet that mornin, and the boats slept", "replace": "x", "chapters": ["all"]}, fake.ctx)
    assert near["ok"] is False and 'Nearest: #2 "Two" ¶1 reads "The harbor was quiet that morning, and the boats slept"' in near["content"]
    split = run_tool(replace_text_tool, {"find": "walked to the end of the pier", "replace": "x", "chapters": ["2"]}, fake.ctx)
    assert '#2 "Two" ¶2 — but formatting' in split["content"] and "edit_paragraphs" in split["content"]
    far = run_tool(replace_text_tool, {"find": "nothing like this at all", "replace": "x", "chapters": ["all"]}, fake.ctx)
    assert "Nearest" not in far["content"] and "formatting" not in far["content"]
    # A short name that is not there gets no guess.
    short = run_tool(replace_text_tool, {"find": "Mira", "replace": "x", "chapters": ["all"]}, fake.ctx)
    assert "Nearest" not in short["content"]


def test_copy_paragraphs_takes_an_open_range_to_the_chapter_end():
    """Live: a long chapter split was refused on an open range, a form read accepts."""
    from wc_agent.tools.paragraph_moves import copy_paragraphs_tool
    fake = FakeBook("".join(f"<p>P{n}.</p>" for n in range(1, 9)))
    out = run_tool(copy_paragraphs_tool, {"from_chapter": "1", "paragraphs": "6-", "starts_with": "P6", "new_chapter": "Tail"}, fake.ctx)
    assert out["ok"], out
    assert "¶6–8" in out["content"]
    new_id = next(c["id"] for c in fake.book if c["title"] == "Tail")
    assert strip_diff_markup(fake.last_write(new_id) or "") .count("<p>") == 3
    head = run_tool(copy_paragraphs_tool, {"from_chapter": "1", "paragraphs": "-2", "starts_with": "P1", "last_starts_with": "P2", "to_chapter": "1", "move": False}, fake.ctx)
    assert head["ok"], head
    past = run_tool(copy_paragraphs_tool, {"from_chapter": "1", "paragraphs": "40-", "starts_with": "x", "new_chapter": "Nope"}, fake.ctx)
    assert past["ok"] is False and "there is no ¶40" in past["content"]
    bad = run_tool(copy_paragraphs_tool, {"from_chapter": "1", "paragraphs": "six", "starts_with": "P6", "new_chapter": "Nope"}, fake.ctx)
    assert bad["ok"] is False and '"81-"' in bad["content"]


def test_a_status_update_for_an_id_not_in_the_plan_names_the_plans_ids():
    """Live: a plan sent without ids got p1, p2…, which the listing never showed; the model guessed "ch9"."""
    from wc_text.plan import apply_plan_update, render_plan
    current = apply_plan_update([], [{"title": "Write chapter 1"}, {"title": "Write chapter 2"}], None)
    assert "[p1] Write chapter 1" in render_plan(current)
    for merge in (True, None):
        out = apply_plan_update(current, [{"id": "ch9", "status": "done"}], merge)
        assert isinstance(out, str) and 'The plan\'s items are: p1 ("Write chapter 1"), p2 ("Write chapter 2")' in out


def test_the_last_anchor_of_a_range_is_taken_under_either_name():
    """edit_paragraphs calls it through_starts_with, copy_paragraphs last_starts_with: each takes both."""
    from wc_agent.tools.paragraph_moves import copy_paragraphs_tool
    fake = FakeBook("".join(f"<p>P{n}.</p>" for n in range(1, 7)))
    cut = run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "delete", "starts_with": "P2", "through": 3, "last_starts_with": "P3"}]}, fake.ctx)
    assert cut["ok"], cut
    fake2 = FakeBook("".join(f"<p>P{n}.</p>" for n in range(1, 7)))
    moved = run_tool(copy_paragraphs_tool, {"from_chapter": "1", "paragraphs": "2-3", "starts_with": "P2", "through_starts_with": "P3", "new_chapter": "Mid"}, fake2.ctx)
    assert moved["ok"], moved


def test_a_joined_deletion_question_shows_the_numbers_the_chapters_have_now():
    """Review of PR 177: call 1 asked about #4, call 2 deleted an empty #2 at once — #4 is #3 by then."""
    fake = FakeBook("<p>alpha</p>", chapters=[{"id": "doc-2", "title": "Empty", "content": "<p></p>"},
                                              {"id": "doc-3", "title": "Three", "content": "<p>three</p>"},
                                              {"id": "doc-4", "title": "Four", "content": "<p>four</p>"}])
    run_tool(BOOK_TOOLS[4], {"chapter": "4"}, fake.ctx)
    run_tool(BOOK_TOOLS[4], {"chapters": ["2", "Three"]}, fake.ctx)
    assert fake.removed == ["doc-2"]
    entries = fake.ctx.run.question["confirm"]["chapters"]
    assert [(e["documentId"], e["number"]) for e in entries] == [("doc-3", 2), ("doc-4", 3)]
    assert fake.ctx.run.question["question"] == 'Delete these 2 chapters: #2 "Three", #3 "Four"?'


def test_deletions_in_one_reply_read_their_numbers_as_the_reply_saw_the_book():
    """Review of PR 177: delete_chapter("3") took an empty #3 away, and delete_chapter("5") in the same
    reply then named the old #6 — deleted unasked because it was empty."""
    chapters = [{"id": "doc-2", "title": "Two", "content": "<p>two</p>"},
                {"id": "doc-3", "title": "Empty three", "content": "<p></p>"},
                {"id": "doc-4", "title": "Four", "content": "<p>four</p>"},
                {"id": "doc-5", "title": "Five", "content": "<p>five</p>"},
                {"id": "doc-6", "title": "Empty six", "content": "<p></p>"}]
    h = Harness([calls("", ("a", "delete_chapter", '{"chapter":"3"}'), ("b", "delete_chapter", '{"chapter":"5"}')), DONE],
                extra=[BOOK_TOOLS[4]], chapters=chapters)
    asyncio.run(h.run.start())
    assert h.fake.removed == ["doc-3"]
    assert h.run.paused["confirm"]["documentId"] == "doc-5" and h.run.paused["confirm"]["number"] == 4
    # The snapshot lives only while its reply runs.
    assert h.run.ctx.run.reply_numbering is None
    # Naming a chapter this reply already deleted says so instead of reaching the one after it.
    fake = FakeBook("<p>alpha</p>", chapters=[dict(c) for c in chapters])
    fake.ctx.run.reply_numbering = [c["id"] for c in fake.ctx.document.chapters()]
    assert run_tool(BOOK_TOOLS[4], {"chapter": "3"}, fake.ctx)["ok"] and fake.removed == ["doc-3"]
    again = run_tool(BOOK_TOOLS[4], {"chapter": "#3"}, fake.ctx)
    assert again["ok"] is False and "#3 was already deleted in this reply." in again["content"] and fake.removed == ["doc-3"]
    # A title is the book as it is now; so is a number without a reply's snapshot.
    fake.ctx.run.reply_numbering = None
    assert run_tool(BOOK_TOOLS[4], {"chapter": "Empty six"}, fake.ctx)["ok"] and fake.removed == ["doc-3", "doc-6"]


def test_every_chapter_number_of_a_reply_means_the_book_as_the_reply_saw_it():
    """Review of PR 179: a move earlier in a reply shifted what a later call's "#2" named."""
    from wc_agent.tools.paragraph_moves import copy_paragraphs_tool, move_chapter_tool
    chapters = [{"id": "doc-2", "title": "Two", "content": "<p>two.</p>"},
                {"id": "doc-3", "title": "Three", "content": "<p>three.</p>"},
                {"id": "doc-4", "title": "Four", "content": "<p>four.</p>"}]
    h = Harness([calls("",
                       ("m", "move_chapter", '{"chapter":"4","position":1}'),
                       ("e", "edit_paragraphs", '{"chapter":"2","edits":[{"paragraph":1,"action":"replace","html":"<p>two, edited.</p>","starts_with":"two"}]}'),
                       ("c", "copy_paragraphs", '{"from_chapter":"3","paragraphs":"1","starts_with":"three","new_chapter":"Copy","after_chapter":3,"move":false}'),
                       ("r", "rename_chapter", '{"chapter":"3","title":"Three renamed"}')), DONE],
                extra=[move_chapter_tool, copy_paragraphs_tool, edit_paragraphs_tool, BOOK_TOOLS[5]], chapters=chapters)
    asyncio.run(h.run.start())
    order = [c["id"] for c in h.fake.book]
    copy_id = next(c["id"] for c in h.fake.book if c["title"] == "Copy")
    # "4" moved first; "2" is still Two, "3" still Three; the copy sits after the chapter that was #3.
    assert order == ["doc-4", "doc-1", "doc-2", "doc-3", copy_id]
    assert "two, edited." in strip_diff_markup(h.fake.last_write("doc-2") or "")
    assert next(c for c in h.fake.book if c["id"] == "doc-3")["title"] == "Three renamed"
    assert next(c for c in h.fake.book if c["id"] == "doc-4")["title"] == "Four"


# ── a cut-off or malformed selection rewrite, and repairing one in the same turn ──
# A selection turn's reply that ended mid-rewrite was applied as the whole rewrite, left the
# chapter with an unclosed paragraph, and every repair the model tried was refused.

import re  # noqa: E402

from wc_text.diff import diff_html  # noqa: E402
from wc_text.invocations import collect_step  # noqa: E402
from wc_text.text import _split_top_level_nodes, is_balanced_html  # noqa: E402

_FOUR = "<p>One.</p><p>Two.</p><p>Three.</p><p>Four.</p>"
#: The tab sends a selection across paragraphs as their HTML (Editor.tsx serializes the slice).
_TWO_AND_THREE = "<p>Two.</p><p>Three.</p>"


def _assert_reviewable(stored: str, confirmed: str, intended: str) -> None:
    """Accept gives what the model intended; Reject gives the confirmed text, exactly as one review
    diff from it would (diff_html joins the text of adjacent removed paragraphs into one deletion)."""
    rejected = resolve_diff_markup_in_html(stored, "reject")
    assert resolve_diff_markup_in_html(stored, "accept") == intended
    assert rejected == resolve_diff_markup_in_html(diff_html(confirmed, intended), "reject")
    assert re.sub(r"<[^>]+>", "", rejected) == re.sub(r"<[^>]+>", "", confirmed)


def _selection_harness(replies, selected: str, original: str = _FOUR) -> Harness:
    h = Harness(replies, original=original, extra=[edit_paragraphs_tool],
                policy={"continueAfterWrites": True, "feedBackFailedWrites": True})
    h.fake.selected_text = selected
    return h


def test_a_selection_rewrite_cut_off_mid_paragraph_writes_nothing_and_edit_paragraphs_works_after_it():
    def after_cut_off(messages):
        # Nothing reached the chapter, and the result says why.
        assert h.fake.writes == [] and h.fake.book[0]["content"] == _FOUR
        assert h.fake.ctx.run.selection_attempted is False
        said = messages[-1]["content"]
        # What happened, and both ways out: the whole rewrite closed, or the paragraphs in parts.
        assert "ended before its closing </selection_replace> tag" in said and "not applied" in said and "nothing was written" in said
        assert "closed with </selection_replace>" in said and "in parts with edit_paragraphs" in said and "not blocked" in said
        return calls("", ("e1", "edit_paragraphs", '{"chapter":"1","edits":[{"paragraph":2,"action":"replace","html":"<p>Two, again.</p>","starts_with":"Two"}]}'))
    h = _selection_harness([text("Here is the rewrite.\n<selection_replace>\n<p>Half a sen"), after_cut_off, DONE], _TWO_AND_THREE)
    asyncio.run(h.run.start())
    assert h.corrective == []  # not also judged "malformed" or "undeclared"
    assert {"type": "tool", "line": "⚠️ selection rewrite cut off — not applied", "ok": False} in h.summary["timeline"]
    _assert_reviewable(h.fake.book[0]["content"], _FOUR, "<p>One.</p><p>Two, again.</p><p>Three.</p><p>Four.</p>")
    # A later write landed: the turn is not reported as cut off.
    assert h.summary["effects"]["canvasIssue"] is None


def test_a_cut_off_selection_rewrite_is_reported_when_nothing_follows():
    h = _selection_harness([text("<selection_replace>\n<p>Half a sen"), DONE], _TWO_AND_THREE)
    asyncio.run(h.run.start())
    assert h.fake.writes == [] and h.summary["effects"]["canvasIssue"] == "truncated"


def test_a_partly_arrived_closing_tag_is_still_cut_off_and_the_rewrite_can_be_sent_again():
    def resend(messages):
        assert h.fake.writes == [] and "ended before its closing </selection_replace> tag" in messages[-1]["content"]
        return text("<selection_replace><p>Two and three, merged.</p></selection_replace>\n<doc_status>updated</doc_status>")
    h = _selection_harness([text("<selection_replace><p>Two and three, mer</p></selection_rep"), resend, DONE], _TWO_AND_THREE)
    asyncio.run(h.run.start())
    _assert_reviewable(h.fake.book[0]["content"], _FOUR, "<p>One.</p><p>Two and three, merged.</p><p>Four.</p>")


def test_a_cut_off_native_selection_rewrite_is_not_applied_and_does_not_lock_the_chapter():
    fake = FakeBook(_FOUR, selected_text="Two.")
    replace = DOCUMENT_WRITE_TOOLS[2]
    out = run_tool(replace, None, fake.ctx)  # arguments that never parsed: the stream was cut
    assert out["ok"] is False and "cut off" in out["content"] and out["effects"] == {"canvasIssue": "truncated"}
    assert fake.writes == [] and fake.ctx.run.selection_attempted is False
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 4, "action": "delete", "starts_with": "Four"}]}, fake.ctx)["ok"]
    assert run_tool(replace, {"html": "<p>Two, rewritten.</p>"}, fake.ctx)["ok"]
    # The rewrite is placed in the stored chapter: the paragraph deleted before it stays deleted.
    _assert_reviewable(fake.book[0]["content"], _FOUR, "<p>One.</p><p>Two, rewritten.</p><p>Three.</p>")


def test_writes_to_the_chapter_beside_a_cut_off_selection_rewrite_are_held_back_with_it():
    reply = ("<edit>\n<<<<<<< SEARCH\n<p>Four.</p>\n=======\n<p>Four!</p>\n>>>>>>> REPLACE\n</edit>\n"
             "<edit chapter=\"2\">\n<<<<<<< SEARCH\n<p>two</p>\n=======\n<p>deux</p>\n>>>>>>> REPLACE\n</edit>\n"
             "<selection_replace><p>Half")
    lookup = lambda name: {"kind": "write", "markupForm": True}  # noqa: E731
    invocations = collect_step(reply, [], lookup, 0, {"markupProtocol": True})["invocations"]
    assert [(i["name"], i.get("unclosed"), i.get("besideCutOff")) for i in invocations] == [
        ("replace_selection", True, None), ("edit_document", None, True), ("edit_document", None, True)]
    whole = collect_step('<canvas chapter="1"><p>Whole.</p></canvas>\n' + reply, [], lookup, 0, {"markupProtocol": True})["invocations"]
    assert [(i["name"], i.get("besideCutOff")) for i in whole][-1] == ("update_document", True)
    fake = FakeBook(_FOUR, chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}], selected_text="Two.")
    fake.ctx.run.html_shown.update({"doc-1", "doc-2"})
    tools = {t.name: t for t in DOCUMENT_WRITE_TOOLS}
    results = [asyncio.run(tools[i["name"]].invoke(i, fake.ctx)) for i in [*invocations, whole[-1]]]
    assert [r["ok"] for r in results] == [False, False, True, False]
    assert "came in the same reply as the selection rewrite that was cut off" in results[1]["content"]
    assert "came in the same reply as the selection rewrite that was cut off" in results[3]["content"]
    # The selection's chapter is untouched; another chapter's edit in that reply applies.
    assert fake.book[0]["content"] == _FOUR and strip_diff_markup(fake.book[1]["content"]) == "<p>deux</p>"
    closed = collect_step(reply + "</p></selection_replace>", [], lookup, 0, {"markupProtocol": True})["invocations"]
    assert [(i.get("unclosed"), i.get("besideCutOff")) for i in closed] == [(False, None), (None, None), (None, None)]


def test_a_closed_selection_rewrite_that_leaves_its_paragraph_open_is_stored_balanced():
    replace = DOCUMENT_WRITE_TOOLS[2]
    # Two selected paragraphs, a rewrite whose last <p> never closes.
    fake = FakeBook(_FOUR, selected_text=_TWO_AND_THREE)
    assert run_tool(replace, {"html": "<p>Half a sen"}, fake.ctx)["ok"]
    stored = fake.book[0]["content"]
    assert is_balanced_html(stored)
    nodes = _split_top_level_nodes(stored)
    assert len(nodes) == 3 and nodes[0] == "<p>One.</p>" and nodes[2] == "<p>Four.</p>"
    _assert_reviewable(stored, _FOUR, "<p>One.</p><p>Half a sen</p><p>Four.</p>")
    # One whole paragraph, an inline element left open in it, and a selection inside a paragraph.
    single = FakeBook(_FOUR, selected_text="Two.")
    assert run_tool(replace, {"html": "<p>Deux <strong>bold"}, single.ctx)["ok"]
    assert resolve_diff_markup_in_html(single.book[0]["content"], "accept") == "<p>One.</p><p>Deux <strong>bold</strong></p><p>Three.</p><p>Four.</p>"
    inline = FakeBook("<p>She came. The door creaked. Tea was warm.</p><p>Next.</p>", selected_text="The door creaked.")
    assert run_tool(replace, {"html": "<p>The door shut."}, inline.ctx)["ok"]
    assert resolve_diff_markup_in_html(inline.book[0]["content"], "accept") == "<p>She came. The door shut. Tea was warm.</p><p>Next.</p>"
    # An edit beside the rewrite whose REPLACE leaves its block open is closed the same way.
    _, edit, _ = DOCUMENT_WRITE_TOOLS
    single.ctx.run.html_shown.add("doc-1")
    assert run_tool(edit, {"edits": [{"search": "<p>Four.</p>", "replace": "<p>Four, open"}]}, single.ctx)["ok"]
    assert is_balanced_html(single.book[0]["content"])
    assert resolve_diff_markup_in_html(single.book[0]["content"], "accept").endswith("<p>Three.</p><p>Four, open</p>")


def test_a_write_through_the_working_copy_that_leaves_a_block_open_is_stored_balanced():
    fake = FakeBook(_FOUR)
    out = run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Two A.<p>Two B.", "starts_with": "Two"}]}, fake.ctx)
    assert out["ok"] and is_balanced_html(fake.book[0]["content"])
    assert resolve_diff_markup_in_html(fake.book[0]["content"], "accept") == "<p>One.</p><p>Two A.</p><p>Two B.</p><p>Three.</p><p>Four.</p>"
    rewrite = FakeBook("<p>alpha</p>")
    assert run_tool(DOCUMENT_WRITE_TOOLS[0], {"html": "<p>beta</p><p>gamma"}, rewrite.ctx)["ok"]
    assert strip_diff_markup(rewrite.book[0]["content"]) == "<p>beta</p><p>gamma</p>"


def test_close_unclosed_elements_closes_like_a_browser_and_keeps_every_other_byte():
    from wc_text.text import balanced_write, close_unclosed_elements
    assert close_unclosed_elements(_FOUR) == _FOUR
    assert close_unclosed_elements("<p>a</p><p>half<p>c</p>") == "<p>a</p><p>half</p><p>c</p>"
    assert close_unclosed_elements("<p>a <em>b</p>") == "<p>a <em>b</em></p>"
    assert close_unclosed_elements("<p>a</p></p><p>b</p>") == "<p>a</p><p>b</p>"
    assert close_unclosed_elements("<ul><li>a<li>b</ul>") == "<ul><li>a</li><li>b</li></ul>"
    assert close_unclosed_elements("<p>x \n<p>y\n") == "<p>x</p> \n<p>y</p>\n"
    # A chapter already stored unbalanced is not rewritten by a write that did not break it.
    assert balanced_write("<p>broken", "<p>broken, edited") == "<p>broken, edited"
    assert balanced_write("<p>ok</p>", "<p>ok</p><p>new") == "<p>ok</p><p>new</p>"


_REVIEWED = "<p>One.</p><p>Two.</p><p>Three.</p><p>Four.</p><p>Five.</p><p>Six.</p>"


def test_edit_paragraphs_after_a_selection_rewrite_keeps_every_pending_change_reviewable():
    # An earlier turn's change is still pending in ¶6.
    original = diff_html(_REVIEWED, _REVIEWED.replace("<p>Six.</p>", "<p>Six, later.</p>"))
    fake = FakeBook(original, selected_text="Two.")
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Two, rewritten.</p>"}, fake.ctx)["ok"]
    # ¶ numbers are the read's: the chapter as if its changes were accepted.
    read = run_tool(read_chapter_tool, {"parts": [{"chapter": "1", "paragraphs": "1-6"}]}, fake.ctx)
    assert "¶2 Two, rewritten." in read["content"] and "¶6 Six, later." in read["content"]
    out = run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [
        {"paragraph": 2, "action": "replace", "html": "<p>Two A.</p><p>Two B.</p>", "starts_with": "Two, rewritten"},
        {"paragraph": 2, "action": "insert_after", "html": "<p>Two C.</p>", "starts_with": "Two, rewritten"},
        {"paragraph": 4, "action": "delete", "starts_with": "Four", "through": 5, "through_starts_with": "Five"}]}, fake.ctx)
    assert out["ok"] and "NOT applied" not in out["content"], out
    intended = "<p>One.</p><p>Two A.</p><p>Two B.</p><p>Two C.</p><p>Three.</p><p>Six, later.</p>"
    stored = fake.book[0]["content"]
    # Nothing pending was accepted: the earlier turn's "Six." comes back on Reject with the rest.
    _assert_reviewable(stored, _REVIEWED, intended)
    # A stale number is still caught by its anchor.
    stale = run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "delete", "starts_with": "Two, rewritten"}]}, fake.ctx)
    assert stale["ok"] is False and fake.book[0]["content"] == stored
    # An edit beside the selection, then paragraph edits again: neither drops the other.
    run_tool(read_chapter_tool, {"chapters": ["1"], "format": "html"}, fake.ctx)
    assert run_tool(edit, {"edits": [{"search": "<p>One.</p>", "replace": "<p>One!</p>"}]}, fake.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 5, "action": "replace", "html": "<p>Three!</p>", "starts_with": "Three"}]}, fake.ctx)["ok"]
    _assert_reviewable(fake.book[0]["content"], _REVIEWED, intended.replace("One.", "One!").replace("Three.", "Three!"))


def test_edit_paragraphs_after_a_selection_rewrite_without_review_lands_as_text():
    fake = FakeBook(_FOUR, selected_text="Two.")
    fake.ctx.run.review_edits = False
    assert run_tool(DOCUMENT_WRITE_TOOLS[2], {"html": "<p>Two, rewritten.</p>"}, fake.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 3, "action": "insert_after", "html": "Three and a half.", "starts_with": "Three"}]}, fake.ctx)["ok"]
    assert fake.book[0]["content"] == "<p>One.</p><p>Two, rewritten.</p><p>Three.</p><p>Three and a half.</p><p>Four.</p>"


def test_edits_copied_from_the_read_of_a_fresh_selection_rewrite_apply():
    fake = FakeBook(_FOUR, selected_text="Two.")
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Half a sen</p>"}, fake.ctx)["ok"]
    html_read = run_tool(read_chapter_tool, {"chapters": ["1"], "format": "html"}, fake.ctx)
    assert "<p>Half a sen</p>\n<p>Three.</p>" in html_read["content"]
    # A SEARCH as the read shows it, across the block holding the fresh diff: the stored HTML has
    # markup there, so it is matched in the accepted view and diffed from the confirmed text.
    across = run_tool(edit, {"edits": [{"search": "<p>Half a sen</p>\n<p>Three.</p>", "replace": "<p>Half a sentence, finished.</p><p>Three, too.</p>"}]}, fake.ctx)
    assert across["ok"], across
    # A paragraph break after text inside the new wording.
    breaks = run_tool(edit, {"edits": [{"search": "finished.", "replace": "finished.</p><p>And one more."}]}, fake.ctx)
    assert breaks["ok"], breaks
    stored = fake.book[0]["content"]
    assert is_balanced_html(stored)
    intended = "<p>One.</p><p>Half a sentence, finished.</p><p>And one more.</p><p>Three, too.</p><p>Four.</p>"
    _assert_reviewable(stored, _FOUR, intended)
    assert resolve_diff_markup_in_html(stored, "reject") == _FOUR


def test_a_selection_rewrite_into_fewer_paragraphs_rejects_to_the_same_text():
    """diff_html cannot mark a removed paragraph break: Reject joins the selected paragraphs' text.
    Every word comes back (and with paragraph edits after it, the review base stays the turn's text)."""
    fake = FakeBook(_FOUR, selected_text=_TWO_AND_THREE)
    assert run_tool(DOCUMENT_WRITE_TOOLS[2], {"html": "<p>Half a sen</p>"}, fake.ctx)["ok"]
    stored = fake.book[0]["content"]
    assert resolve_diff_markup_in_html(stored, "reject") == "<p>One.</p><p>Two.Three.</p><p>Four.</p>"
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "insert_after", "html": "<p>Two and a half.</p>", "starts_with": "Half"}]}, fake.ctx)["ok"]
    _assert_reviewable(fake.book[0]["content"], _FOUR, "<p>One.</p><p>Half a sen</p><p>Two and a half.</p><p>Four.</p>")


def test_an_empty_or_unplaceable_selection_rewrite_writes_nothing_and_keeps_the_runs_earlier_write():
    fake = FakeBook(_FOUR, selected_text="Two.")
    replace = DOCUMENT_WRITE_TOOLS[2]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 4, "action": "delete", "starts_with": "Four"}]}, fake.ctx)["ok"]
    written = fake.book[0]["content"]
    empty = run_tool(replace, {"html": "  "}, fake.ctx)
    assert empty["effects"] == {"producedNothing": True} and fake.ctx.run.selection_attempted is False
    fake.selected_text = "Not in the chapter."
    gone = run_tool(replace, {"html": "<p>Elsewhere.</p>"}, fake.ctx)
    # A placement that failed used to reset the chapter to the turn's text, dropping the delete above.
    assert gone["effects"] == {"selectionGone": True} and fake.book[0]["content"] == written
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>Uno.</p>", "starts_with": "One"}]}, fake.ctx)["ok"]
    _assert_reviewable(fake.book[0]["content"], _FOUR, "<p>Uno.</p><p>Two.</p><p>Three.</p>")


# ── a selection rewritten again, cut off more than once, and the run's notes ──

def _p4(html: str, starts: str = "Four") -> Dict[str, Any]:
    return {"chapter": "1", "edits": [{"paragraph": 4, "action": "replace", "html": html, "starts_with": starts}]}


def test_a_selection_rewritten_again_keeps_the_runs_other_writes_on_its_chapter():
    replace = DOCUMENT_WRITE_TOOLS[2]
    fake = FakeBook(_FOUR, selected_text="Two.")
    assert run_tool(replace, {"html": "<p>Two, first.</p>"}, fake.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, _p4("<p>Four, fixed.</p>"), fake.ctx)["ok"]
    again = run_tool(replace, {"html": "<p>Two, second.</p>"}, fake.ctx)
    assert again["ok"], again
    # The paragraph repair stays; the second rewrite replaced the first; Reject gives the turn's text.
    _assert_reviewable(fake.book[0]["content"], _FOUR, "<p>One.</p><p>Two, second.</p><p>Three.</p><p>Four, fixed.</p>")
    assert resolve_diff_markup_in_html(fake.book[0]["content"], "reject") == _FOUR
    # A paragraph deleted before the first rewrite stays deleted through the second.
    deleted = FakeBook(_FOUR, selected_text="Two.")
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 4, "action": "delete", "starts_with": "Four"}]}, deleted.ctx)["ok"]
    assert run_tool(replace, {"html": "<p>Two, first.</p>"}, deleted.ctx)["ok"]
    assert run_tool(replace, {"html": "<p>Two, second.</p>"}, deleted.ctx)["ok"]
    _assert_reviewable(deleted.book[0]["content"], _FOUR, "<p>One.</p><p>Two, second.</p><p>Three.</p>")
    # A selection inside a paragraph, rewritten twice.
    inline = FakeBook("<p>She came. The door creaked. Tea was warm.</p><p>Next.</p>", selected_text="The door creaked.")
    assert run_tool(replace, {"html": "<p>The door shut.</p>"}, inline.ctx)["ok"]
    assert run_tool(replace, {"html": "<p>The door shut, then creaked.</p>"}, inline.ctx)["ok"]
    assert resolve_diff_markup_in_html(inline.book[0]["content"], "accept") == "<p>She came. The door shut, then creaked. Tea was warm.</p><p>Next.</p>"


def test_a_selection_rewritten_again_without_review_lands_as_text_with_the_other_writes():
    replace = DOCUMENT_WRITE_TOOLS[2]
    fake = FakeBook(_FOUR, selected_text="Two.")
    fake.ctx.run.review_edits = False
    assert run_tool(replace, {"html": "<p>Two, first.</p>"}, fake.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, _p4("<p>Four, fixed.</p>"), fake.ctx)["ok"]
    assert run_tool(replace, {"html": "<p>Two, second.</p>"}, fake.ctx)["ok"]
    assert fake.book[0]["content"] == "<p>One.</p><p>Two, second.</p><p>Three.</p><p>Four, fixed.</p>"


def test_a_selection_rewrite_whose_earlier_text_was_changed_writes_nothing():
    replace = DOCUMENT_WRITE_TOOLS[2]
    fake = FakeBook(_FOUR, selected_text="Two.")
    assert run_tool(replace, {"html": "<p>Two, first.</p>"}, fake.ctx)["ok"]
    edit = {"chapter": "1", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Two, edited.</p>", "starts_with": "Two, first"}]}
    assert run_tool(edit_paragraphs_tool, edit, fake.ctx)["ok"]
    stored, writes = fake.book[0]["content"], len(fake.writes)
    out = run_tool(replace, {"html": "<p>Two, second.</p>"}, fake.ctx)
    assert out["ok"] is False and "nothing was written" in out["content"] and "edit_paragraphs" in out["content"]
    assert fake.book[0]["content"] == stored and len(fake.writes) == writes


def test_a_selection_rewritten_again_after_a_restart_finds_the_first_rewrite():
    pause_after_two = lambda run: {"reason": "x"} if run.steps_taken == 2 else None  # noqa: E731
    h = _selection_harness([text("<selection_replace><p>Two, first.</p></selection_replace>\n<doc_status>updated</doc_status>"),
                            calls("", ("e1", "edit_paragraphs", json.dumps(_p4("<p>Four, fixed.</p>"))))], "Two.")
    h.run.guard = pause_after_two
    asyncio.run(h.run.start())
    assert h.paused == [{"reason": "x"}]
    snap = json.loads(json.dumps(h.run.snapshot()))
    h2 = _selection_harness([text("<selection_replace><p>Two, second.</p></selection_replace>\n<doc_status>updated</doc_status>"), DONE], "Two.")
    h2.fake.book[0]["content"] = h.fake.book[0]["content"]
    h2.run.restore(snap, lambda doc_id: next((c["content"] for c in h2.fake.book if c["id"] == doc_id), None))
    asyncio.run(h2.run.resume())
    assert "✏️ rewrote the selection" in h2.summary["trace"]
    _assert_reviewable(h2.fake.book[0]["content"], _FOUR, "<p>One.</p><p>Two, second.</p><p>Three.</p><p>Four, fixed.</p>")


_SHUT_AROUND = "<p>The door shut.</p><p>She came. The door creaked. Tea was warm.</p><p>The door shut.</p>"


def test_a_selection_rewritten_again_replaces_its_own_place_when_its_text_repeats_elsewhere():
    replace = DOCUMENT_WRITE_TOOLS[2]
    # The first rewrite's text stands before AND after the selection too, as whole paragraphs.
    for review in (True, False):
        fake = FakeBook(_SHUT_AROUND, selected_text="The door creaked.")
        fake.ctx.run.review_edits = review
        assert run_tool(replace, {"html": "<p>The door shut.</p>"}, fake.ctx)["ok"]
        # A paragraph inserted ahead of it moves every offset and ¶ number in between.
        assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 1, "action": "insert_before", "html": "<p>Next.</p>", "starts_with": "The door"}]}, fake.ctx)["ok"]
        again = run_tool(replace, {"html": "<p>The door shut, then creaked.</p>"}, fake.ctx)
        assert again["ok"], again
        intended = "<p>Next.</p><p>The door shut.</p><p>She came. The door shut, then creaked. Tea was warm.</p><p>The door shut.</p>"
        if review:
            _assert_reviewable(fake.book[0]["content"], _SHUT_AROUND, intended)
        else:
            assert fake.book[0]["content"] == intended
    # The same phrase earlier in the selection's own paragraph, and a third rewrite after the second.
    same = FakeBook("<p>The door shut. She came. The door creaked.</p><p>Next.</p>", selected_text="The door creaked.")
    for html in ("The door shut.", "The door shut, then creaked.", "Tea was warm."):
        assert run_tool(replace, {"html": html}, same.ctx)["ok"]
    _assert_reviewable(same.book[0]["content"], "<p>The door shut. She came. The door creaked.</p><p>Next.</p>",
                       "<p>The door shut. She came. Tea was warm.</p><p>Next.</p>")


def test_a_selection_rewrite_whose_paragraph_was_replaced_by_a_copy_writes_nothing():
    replace = DOCUMENT_WRITE_TOOLS[2]
    # The rewrite reads like ¶1; then its own paragraph is edited: ¶1 is NOT the place to rewrite.
    fake = FakeBook(_FOUR, selected_text="<p>Two.</p>")
    assert run_tool(replace, {"html": "<p>One.</p>"}, fake.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Two, edited.</p>", "starts_with": "One"}]}, fake.ctx)["ok"]
    stored, writes = fake.book[0]["content"], len(fake.writes)
    out = run_tool(replace, {"html": "<p>Two, second.</p>"}, fake.ctx)
    assert out["ok"] is False and "nothing was written" in out["content"] and "edit_paragraphs" in out["content"]
    assert fake.book[0]["content"] == stored and len(fake.writes) == writes
    # A copy of the rewrite written over ¶3, then the rewrite's paragraph edited: which of the two is the
    # rewrite can no longer be told from the text, so nothing is written either.
    copied = FakeBook(_FOUR, selected_text="Two.")
    assert run_tool(replace, {"html": "<p>Two, first.</p>"}, copied.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 3, "action": "replace", "html": "<p>Two, first.</p>", "starts_with": "Three"}]}, copied.ctx)["ok"]
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 2, "action": "replace", "html": "<p>Two, edited.</p>", "starts_with": "Two, first"}]}, copied.ctx)["ok"]
    stored = copied.book[0]["content"]
    assert run_tool(replace, {"html": "<p>Two, second.</p>"}, copied.ctx)["ok"] is False
    assert copied.book[0]["content"] == stored


def test_where_a_selection_rewrite_landed_survives_a_restart():
    pause_after_two = lambda run: {"reason": "x"} if run.steps_taken == 2 else None  # noqa: E731
    insert = {"chapter": "1", "edits": [{"paragraph": 1, "action": "insert_before", "html": "<p>Next.</p>", "starts_with": "The door"}]}
    h = _selection_harness([text("<selection_replace><p>The door shut.</p></selection_replace>\n<doc_status>updated</doc_status>"),
                            calls("", ("e1", "edit_paragraphs", json.dumps(insert)))], "The door creaked.", original=_SHUT_AROUND)
    h.run.guard = pause_after_two
    asyncio.run(h.run.start())
    snap = json.loads(json.dumps(h.run.snapshot()))
    assert snap["run"]["selectionAnchor"] is not None
    h2 = _selection_harness([text("<selection_replace><p>The door shut, then creaked.</p></selection_replace>\n<doc_status>updated</doc_status>"), DONE],
                            "The door creaked.", original=_SHUT_AROUND)
    h2.fake.book[0]["content"] = h.fake.book[0]["content"]
    h2.run.restore(snap, lambda doc_id: next((c["content"] for c in h2.fake.book if c["id"] == doc_id), None))
    asyncio.run(h2.run.resume())
    assert "✏️ rewrote the selection" in h2.summary["trace"]
    _assert_reviewable(h2.fake.book[0]["content"], _SHUT_AROUND,
                       "<p>Next.</p><p>The door shut.</p><p>She came. The door shut, then creaked. Tea was warm.</p><p>The door shut.</p>")


def test_a_selection_rewrite_applied_as_text_stays_applied_when_review_is_switched_on():
    from wc_agent.tools.chapter_state import set_review_mode
    replace = DOCUMENT_WRITE_TOOLS[2]
    fake = FakeBook(_FOUR, selected_text="Two.")
    fake.ctx.run.review_edits = False
    assert run_tool(replace, {"html": "<p>Two, direct.</p>"}, fake.ctx)["ok"]
    direct = "<p>One.</p><p>Two, direct.</p><p>Three.</p><p>Four.</p>"
    assert fake.book[0]["content"] == direct
    set_review_mode(fake.ctx, True)
    assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 3, "action": "replace", "html": "<p>Three!</p>", "starts_with": "Three"}]}, fake.ctx)["ok"]
    # Only the write made after the switch is pending: Reject keeps the rewrite applied as text.
    _assert_reviewable(fake.book[0]["content"], direct, direct.replace("Three.", "Three!"))


def test_a_selection_rewrite_left_open_lands_beside_a_paragraph_this_run_deleted():
    replace = DOCUMENT_WRITE_TOOLS[2]
    for selected in ("<p>Two.</p>", "Two."):
        fake = FakeBook(_FOUR, selected_text=selected)
        assert run_tool(edit_paragraphs_tool, {"chapter": "1", "edits": [{"paragraph": 3, "action": "delete", "starts_with": "Three"}]}, fake.ctx)["ok"]
        deleted = fake.book[0]["content"]
        out = run_tool(replace, {"html": "<p>Two, new."}, fake.ctx)
        assert out["ok"], out
        stored = fake.book[0]["content"]
        assert is_balanced_html(stored)
        assert resolve_diff_markup_in_html(stored, "accept") == "<p>One.</p><p>Two, new.</p><p>Four.</p>"
        # The rewrite added only its own change: Reject gives what it gave before it.
        assert resolve_diff_markup_in_html(stored, "reject") == resolve_diff_markup_in_html(deleted, "reject")


def _cut_off_replies(said: List[str], count: int):
    def cut(n):
        def reply(messages):
            if n:
                said.append(messages[-1]["content"])
            return text(f"<selection_replace>\n<p>Half a sen{'t' * n}")
        return reply

    def last(messages):
        said.append(messages[-1]["content"])
        return DONE
    return [cut(n) for n in range(count)] + [last]


def test_a_selection_rewrite_cut_off_again_is_asked_for_in_parts():
    said: List[str] = []
    h = _selection_harness(_cut_off_replies(said, 3), _TWO_AND_THREE)
    asyncio.run(h.run.start())
    assert h.fake.writes == [] and h.fake.ctx.run.selection_cut_offs == 3
    first, *later = said
    assert "closed with </selection_replace>" in first and "do not send the whole rewrite again" not in first
    assert len(later) == 2
    for result_text in later:
        assert "do not send the whole rewrite again" in result_text and "in parts with edit_paragraphs" in result_text
        assert "closed with </selection_replace>" not in result_text
    assert "cut off 2 times" in later[0] and "cut off 3 times" in later[1]
    assert h.summary["effects"]["canvasIssue"] == "truncated" and h.summary["effects"]["canvasIssueAfterWrites"] is False


def test_the_cut_off_count_survives_a_restart():
    said: List[str] = []
    replies = _cut_off_replies(said, 1)
    h = _selection_harness(replies[:1], _TWO_AND_THREE)
    h.run.guard = lambda run: {"reason": "x"} if run.steps_taken == 1 else None
    asyncio.run(h.run.start())
    snap = json.loads(json.dumps(h.run.snapshot()))
    h2 = _selection_harness([text("<selection_replace>\n<p>Half again"), replies[-1]], _TWO_AND_THREE)
    h2.run.restore(snap, lambda doc_id: next((c["content"] for c in h2.fake.book if c["id"] == doc_id), None))
    asyncio.run(h2.run.resume())
    assert h2.fake.ctx.run.selection_cut_offs == 2 and "do not send the whole rewrite again" in said[-1]


def test_a_cut_off_after_a_landed_selection_rewrite_names_only_the_tools_that_work():
    fake = FakeBook(_FOUR, selected_text="Two.")
    update, _, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Deux.</p>"}, fake.ctx)["ok"]
    out = run_tool(replace, None, fake.ctx)
    assert out["ok"] is False and "not blocked" not in out["content"]
    assert "stays applied" in out["content"] and "edit_paragraphs" in out["content"] and "update_document" in out["content"]
    assert "replace_selection call was cut off" in out["content"]
    assert fake.ctx.run.selection_applied is True
    fake.ctx.run.html_shown.add("doc-1")
    assert run_tool(update, {"chapter": "1", "html": "<p>Whole.</p>"}, fake.ctx)["ok"] is False
    assert run_tool(edit_paragraphs_tool, _p4("<p>Four, fixed.</p>"), fake.ctx)["ok"]


def test_the_cut_off_note_stays_beside_another_chapters_write_and_knows_the_turn_wrote():
    from wc_text.stream_handlers import build_completion_warnings
    reply = "<edit chapter=\"2\">\n<<<<<<< SEARCH\n<p>two</p>\n=======\n<p>deux</p>\n>>>>>>> REPLACE\n</edit>\n<selection_replace><p>Half a sen"
    for go_on in (True, False):
        h = Harness([text(reply), DONE], original=_FOUR, chapters=[{"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}],
                    policy={"continueAfterWrites": go_on, "feedBackFailedWrites": True})
        h.fake.selected_text = "Two."
        h.fake.ctx.run.html_shown.update({"doc-1", "doc-2"})
        asyncio.run(h.run.start())
        assert strip_diff_markup(h.fake.book[1]["content"]) == "<p>deux</p>" and h.fake.book[0]["content"] == _FOUR
        assert h.summary["effects"]["canvasIssue"] == "truncated" and h.summary["effects"]["canvasIssueAfterWrites"] is True
    # An earlier step's rewrite landed, then the next one was cut off.
    h = _selection_harness([text("<selection_replace><p>Two, first.</p></selection_replace>\n<doc_status>updated</doc_status>"),
                            text("<selection_replace><p>Two, sec"), DONE], "Two.")
    asyncio.run(h.run.start())
    assert h.summary["effects"]["canvasIssue"] == "truncated" and h.summary["effects"]["canvasIssueAfterWrites"] is True
    note = build_completion_warnings({"canvasIssue": "truncated", "canvasIssueAfterWrites": True})
    assert "unchanged" not in note and "were kept" in note
    assert "your document is unchanged" in build_completion_warnings({"canvasIssue": "truncated"})


def test_a_local_write_keeps_the_review_base_a_mode_change_adopted():
    from wc_agent.tools.chapter_state import set_review_mode
    fake = FakeBook(_FOUR, selected_text="Two.")
    fake.ctx.run.review_edits = False
    _, edit, replace = DOCUMENT_WRITE_TOOLS
    assert run_tool(replace, {"html": "<p>Two, direct.</p>"}, fake.ctx)["ok"]
    one = {"chapter": "1", "edits": [{"paragraph": 1, "action": "replace", "html": "<p>One, direct.</p>", "starts_with": "One"}]}
    assert run_tool(edit_paragraphs_tool, one, fake.ctx)["ok"]
    set_review_mode(fake.ctx, True)
    run_tool(read_chapter_tool, {"chapters": ["1"], "format": "html"}, fake.ctx)
    assert run_tool(edit, {"edits": [{"search": "<p>Four.</p>", "replace": "<p>Four!</p>"}]}, fake.ctx)["ok"]
    three = {"chapter": "1", "edits": [{"paragraph": 3, "action": "replace", "html": "<p>Three!</p>", "starts_with": "Three"}]}
    assert run_tool(edit_paragraphs_tool, three, fake.ctx)["ok"]
    # The writes applied as text before the switch are not pending again: Reject keeps them.
    assert resolve_diff_markup_in_html(fake.book[0]["content"], "reject") == "<p>One, direct.</p><p>Two, direct.</p><p>Three.</p><p>Four.</p>"
    assert resolve_diff_markup_in_html(fake.book[0]["content"], "accept") == "<p>One, direct.</p><p>Two, direct.</p><p>Three!</p><p>Four!</p>"


_ITALIC = "<p>Intro.</p><p><em>The harbor was quiet that morning, and the boats slept.</em></p><p>End.</p>"


def test_a_paragraph_split_inside_formatting_keeps_the_formatting_on_both_sides():
    """Expected values are a browser's (jsdom's) own parse of the unbalanced write."""
    from wc_text.text import apply_edit_blocks_locally, balanced_write, close_unclosed_elements
    split = {"search": "that morning,", "replace": "that morning,</p><p>"}
    for tag in ("em", "strong"):
        orig = _ITALIC.replace("em>", f"{tag}>")
        want = f"<p>Intro.</p><p><{tag}>The harbor was quiet that morning,</{tag}></p><p><{tag}> and the boats slept.</{tag}></p><p>End.</p>"
        assert balanced_write(orig, orig.replace("that morning,", "that morning,</p><p>")) == want
        assert resolve_diff_markup_in_html(apply_edit_blocks_locally(orig, [split])["html"], "accept") == want
        # Through the working copy (commit_doc), in a turn without a selection.
        fake = FakeBook(orig)
        fake.ctx.run.html_shown.add("doc-1")
        assert run_tool(DOCUMENT_WRITE_TOOLS[1], {"edits": [split]}, fake.ctx)["ok"]
        assert resolve_diff_markup_in_html(fake.book[0]["content"], "accept") == want
        # (diff_html cannot mark a paragraph break added inside unchanged text: Reject keeps the split.)
        rejected = resolve_diff_markup_in_html(fake.book[0]["content"], "reject")
        assert re.sub(r"<[^>]+>", "", rejected) == re.sub(r"<[^>]+>", "", orig) and rejected.count(f"<{tag}>") == 2
    # Nested formatting, a link (its start tag reopened byte for byte), an end tag closing an outer
    # element first, and a list entry: each as the browser reads it.
    assert close_unclosed_elements("<p><em><strong>a</p><p>b</strong> c</em></p>") == "<p><em><strong>a</strong></em></p><p><em><strong>b</strong> c</em></p>"
    assert close_unclosed_elements('<p><a href="x">a</p><p>b</a></p>') == '<p><a href="x">a</a></p><p><a href="x">b</a></p>'
    assert close_unclosed_elements("<p><em><strong>a</em>b</strong></p>") == "<p><em><strong>a</strong></em><strong>b</strong></p>"
    assert close_unclosed_elements("<p><em>a</p><ul><li>b</em></li></ul>") == "<p><em>a</em></p><ul><li><em>b</em></li></ul>"
    assert close_unclosed_elements("<p><em>a</p><p>b</p><p>c</em></p>") == "<p><em>a</em></p><p><em>b</em></p><p><em>c</em></p>"
    # An end tag before any text takes the element away, as in a browser; mark is not a formatting element.
    assert close_unclosed_elements("<p><em>a</p><p></em>b</p>") == "<p><em>a</em></p><p>b</p>"
    assert close_unclosed_elements("<p><mark>a</p><p>b</mark></p>") == "<p><mark>a</mark></p><p>b</p>"
    # Layout between the blocks is left bare (a browser wraps it in an element that holds no text).
    assert close_unclosed_elements("<p><em>a b.</p>\n<p> c.</em></p>") == "<p><em>a b.</em></p>\n<p><em> c.</em></p>"
    # An <em> the write itself left open (no end tag follows for it) still does not run on.
    assert close_unclosed_elements("<p>a <em>b</p><p>c</p>") == "<p>a <em>b</em></p><p>c</p>"
    # What this does not model is left as written.
    table = "<p><em>a</p><table><tr><td>b</em></td></tr></table>"
    assert close_unclosed_elements(table) == table


def test_an_unquoted_attribute_value_ending_in_a_slash_does_not_close_its_tag():
    from wc_text.text import balanced_write, close_unclosed_elements
    link = "<p><a href=https://example.com/>link</a> more</p>"
    assert close_unclosed_elements(link + "<p>next") == link + "<p>next</p>"
    assert balanced_write("<p>x</p>", link) == link
    assert close_unclosed_elements("<p>a<br/>b<span/>c<img src=a.png />") == "<p>a<br/>b<span/>c<img src=a.png /></p>"


def test_one_paragraph_closed_or_left_open_is_read_in_linear_time():
    """A selection rewrite that is one paragraph gives its text, with or without the closing tag."""
    import time

    from wc_agent.tools.document_writes import align_selection_blocks

    def placed(replace):
        aligned = align_selection_blocks("<p>One. Two. Three.</p>", "Two.", replace)
        return aligned and aligned["replace"]

    assert placed("<p>Deux.</p>") == "Deux."
    assert placed("<p>Deux.") == "Deux."
    assert placed("  <p class=\"a\">Deux. </p>\n") == "Deux. "
    assert placed("<p>Deux. \n ") == "Deux."
    assert placed("Deux.") == "Deux."
    # Two paragraphs, or one followed by a partly written closing tag, are block structure: not placed inline.
    assert placed("<p>Deux.</p><p>Trois.</p>") is None
    assert placed("<p>Deux.</p") is None
    # A long run of whitespace inside an unclosed paragraph used to take seconds.
    started = time.perf_counter()
    assert placed("<p>" + " " * 50000 + "x") == " " * 50000 + "x"
    assert placed("<p>" + " " * 50000 + "</p><p>x</p>") is None
    assert time.perf_counter() - started < 2
