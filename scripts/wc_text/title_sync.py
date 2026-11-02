"""Port of src/utils/titleSync.ts — a chapter's title and its leading <h1>."""
import re
from typing import Optional

from .dom import Element, parse_fragment
from .jsstr import js_replace, js_trim

_LEADING_H1 = re.compile(r"^\s*<h1[^>]*>([\s\S]{0,2000}?)</h1>", re.I)


def _dom_text(html: str) -> str:
    """convert.htmlToPlainText: <del> removed, then the body's textContent."""
    body = parse_fragment(html)

    def strip_del(el: Element) -> None:
        el.children = [c for c in el.children if not (isinstance(c, Element) and c.tag == "del")]
        for c in el.children:
            if isinstance(c, Element):
                strip_del(c)
    strip_del(body)
    return body.text_content()


def leading_h1_text(html: str) -> Optional[str]:
    m = _LEADING_H1.search(html[:4096])
    if not m:
        return None
    text = js_trim(_dom_text(m.group(1)))
    return text or None


# Pending review markup is an <ins>/<del> carrying data-diff-id (titleSync.ts); a plain one is styling.
_INS_BLOCK = re.compile(r"<ins\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]*?</ins>", re.I)
_DEL_SPAN = re.compile(r"<del\b[^>]*\bdata-diff-id\b[^>]*>([\s\S]*?)</del>", re.I)
_INS_OPEN = re.compile(r"<ins\b[^>]*\bdata-diff-id\b", re.I)
_IMG_OPEN = re.compile(r"<img\b", re.I)
_BLOCK_OPEN = re.compile(r"^\s*<([a-z][a-z0-9]*)\b[^>]*>", re.I)
_LEADING_DIFF_THEN_H1 = re.compile(r"^\s*(?:<(ins|del)\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]{0,2000}?</\1>\s*)+<h1\b", re.I)
_TAG = re.compile(r"<[^>]*>")
_NBSP = re.compile(r"&nbsp;|&#160;", re.I)


def _rejected_reading(html: str) -> str:
    return _DEL_SPAN.sub(lambda m: m.group(1), _INS_BLOCK.sub("", html))


def _all_pending(inner: str) -> bool:
    if not _INS_OPEN.search(inner):
        return False
    rest = _rejected_reading(inner)
    return not _IMG_OPEN.search(rest) and js_trim(_NBSP.sub("", _TAG.sub("", rest))) == ""


def reviewed_h1_text(html: str) -> Optional[str]:
    """Port of titleSync.ts reviewedH1Text: the leading <h1> as the user has accepted it
    (pending <ins> left out, pending <del> still read); up to 8 leading blocks that are all
    pending addition are skipped, however long (a picture's data URL)."""
    rest = html
    for _ in range(8):
        m = _LEADING_H1.search(rest[:4096])
        if m:
            text = js_trim(_dom_text(_rejected_reading(m.group(1))))
            if text:
                return text
            if not _INS_OPEN.search(m.group(1)):
                return None
            rest = rest[m.end():]
            continue
        opening = _BLOCK_OPEN.search(rest[:1024])
        if not opening or not _INS_OPEN.search(rest[opening.end():opening.end() + 256]):
            return None
        close = re.compile(rf"</{re.escape(opening.group(1))}\s*>", re.I).search(rest, opening.end())
        if not close:
            return None
        if not _all_pending(rest[opening.end():close.start()]):
            return None
        rest = rest[close.end():]
    return None


_DIFF_MARK = re.compile(r"data-diff", re.I)
_H1_OPEN = re.compile(r"<h1[^>]*>", re.I)


def heading_under_review(html: str) -> bool:
    """Port of titleSync.ts headingUnderReview: the leading heading carries a change still under review
    (its two readings differ, or its <h1> holds diff markup at all)."""
    if _LEADING_DIFF_THEN_H1.search(html[:4096]):
        return True
    m = _LEADING_H1.search(html[:4096])
    if m and _DIFF_MARK.search(m.group(0)):
        return True
    return leading_h1_text(html) != reviewed_h1_text(html)


def title_following_heading(prev_content: str, next_content: str, current_title: Optional[str]) -> Optional[str]:
    """Port of titleSync.ts titleFollowingHeading: the title is the reviewed leading <h1> once it changes."""
    next_h1 = reviewed_h1_text(next_content)
    if not next_h1:
        return None
    if next_h1 == current_title:
        return None
    if next_h1 == reviewed_h1_text(prev_content):
        return None
    return next_h1


def _escape_html_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def content_with_renamed_heading(content: str, new_title: str) -> Optional[str]:
    title = js_trim(new_title)
    if not title:
        return None
    m = _LEADING_H1.search(content[:4096])
    if not m:
        return None
    if "data-diff" in m.group(0):
        return None
    if js_trim(_dom_text(m.group(1))) == title:
        return None
    opening = _H1_OPEN.search(m.group(0))
    rewritten = m.group(0)[:opening.end()] + _escape_html_text(title) + "</h1>"
    return rewritten + content[len(m.group(0)):]
