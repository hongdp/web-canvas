"""Port of src/utils/diff.ts — the block-then-token LCS diff and stripDiffMarkup."""
import random
import re
import string
from typing import Callable, List, Optional, Tuple

from .jsstr import JS_WS_CLASS, js_trim

_TOKEN_RE = re.compile(r"(<[^>]+>|[^\s<]+|\s+)")
_BLOCK_CLOSE_RE = re.compile(r"^</(p|h[1-6]|li|blockquote|pre|ul|ol|div|td|th|tr|table|figure|figcaption|section|article|header|footer)>$", re.I)
MAX_LCS_CELLS = 1_500_000

Item = Tuple[str, str]  # (type, value)


def _is_tag(token: str) -> bool:
    return token.startswith("<") and token.endswith(">")


def _compute_lcs(xs: List[str], ys: List[str]) -> List[Item]:
    m, n = len(xs), len(ys)
    table = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        xi = xs[i - 1]
        row, prev = table[i], table[i - 1]
        for j in range(1, n + 1):
            if xi == ys[j - 1]:
                row[j] = prev[j - 1] + 1
            else:
                a, b = prev[j], row[j - 1]
                row[j] = a if a > b else b
    i, j = m, n
    result: List[Item] = []
    while i > 0 or j > 0:
        if i > 0 and j > 0 and xs[i - 1] == ys[j - 1]:
            result.append(("equal", xs[i - 1])); i -= 1; j -= 1
        elif j > 0 and (i == 0 or table[i][j - 1] >= table[i - 1][j]):
            result.append(("insert", ys[j - 1])); j -= 1
        else:
            result.append(("delete", xs[i - 1])); i -= 1
    result.reverse()
    return result


_TABLE_OPEN_RE = re.compile(r"^<table\b", re.I)
_TABLE_CLOSE_RE = re.compile(r"^</table\s*>$", re.I)


def _group_into_blocks(tokens: List[str]) -> List[List[str]]:
    """groupIntoBlocks: a table is ONE block, from <table to its </table>."""
    blocks: List[List[str]] = []
    current: List[str] = []
    depth = 0
    for tok in tokens:
        if _TABLE_OPEN_RE.match(tok):
            if depth == 0 and current:
                blocks.append(current); current = []
            depth += 1
            current.append(tok)
            continue
        current.append(tok)
        if depth > 0:
            if _TABLE_CLOSE_RE.match(tok):
                depth -= 1
                if depth == 0:
                    blocks.append(current); current = []
            continue
        if _BLOCK_CLOSE_RE.match(tok):
            blocks.append(current); current = []
    if current:
        blocks.append(current)
    return blocks


def _is_table_block(block: List[str]) -> bool:
    return bool(block) and bool(_TABLE_OPEN_RE.match(block[0]))


def _diff_tokens(old: List[str], new: List[str]) -> List[Item]:
    prefix = 0
    while prefix < len(old) and prefix < len(new) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < len(old) - prefix and suffix < len(new) - prefix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1
    middle_old = old[prefix:len(old) - suffix]
    middle_new = new[prefix:len(new) - suffix]
    if len(middle_old) * len(middle_new) > MAX_LCS_CELLS:
        middle = [("delete", v) for v in middle_old] + [("insert", v) for v in middle_new]
    else:
        middle = _compute_lcs(middle_old, middle_new)
    return [("equal", v) for v in old[:prefix]] + middle + [("equal", v) for v in old[len(old) - suffix:]]


def _random_id() -> str:
    alphabet = string.digits + string.ascii_lowercase
    return "diff-" + "".join(random.choice(alphabet) for _ in range(7))


def diff_html(old_html: str, new_html: str, next_id: Optional[Callable[[], str]] = None) -> str:
    """diffHtml. `next_id` replaces the random group id (tests pass a counter)."""
    make_id = next_id or _random_id
    old_tokens = [m.group(0) for m in _TOKEN_RE.finditer(old_html)]
    new_tokens = [m.group(0) for m in _TOKEN_RE.finditer(new_html)]
    old_blocks = _group_into_blocks(old_tokens)
    new_blocks = _group_into_blocks(new_tokens)
    block_diff = _compute_lcs(["".join(b) for b in old_blocks], ["".join(b) for b in new_blocks])

    full: List[Item] = []
    oi = ni = 0
    pending_old: List[List[str]] = []
    pending_new: List[List[str]] = []

    def flush() -> None:
        nonlocal pending_old, pending_new
        if any(_is_table_block(b) for b in pending_old) or any(_is_table_block(b) for b in pending_new):
            full.extend(_diff_region_with_tables(pending_old, pending_new, make_id))
        else:
            full.extend(_diff_region([t for b in pending_old for t in b], [t for b in pending_new for t in b]))
        pending_old, pending_new = [], []

    for kind, _ in block_diff:
        if kind == "equal":
            flush()
            full.extend(("equal", v) for v in old_blocks[oi]); oi += 1; ni += 1
        elif kind == "delete":
            pending_old.append(old_blocks[oi]); oi += 1
        else:
            pending_new.append(new_blocks[ni]); ni += 1
    flush()
    return _render_items(full, make_id)


def _diff_region(old: List[str], new: List[str]) -> List[Item]:
    if old and new:
        return _diff_tokens(old, new)
    if old:
        return [("delete", v) for v in old]
    return [("insert", v) for v in new]


def _diff_region_with_tables(old_blocks: List[List[str]], new_blocks: List[List[str]], make_id: Callable[[], str]) -> List[Item]:
    """diffRegionWithTables: tables pair up in order when both sides hold as many."""
    def split(blocks: List[List[str]]):
        between: List[List[str]] = [[]]
        tables: List[str] = []
        for block in blocks:
            if _is_table_block(block):
                tables.append("".join(block)); between.append([])
            else:
                between[-1].extend(block)
        return between, tables

    o_between, o_tables = split(old_blocks)
    n_between, n_tables = split(new_blocks)
    out: List[Item] = []
    if len(o_tables) == len(n_tables):
        for i in range(len(o_tables)):
            out.extend(_diff_region(o_between[i], n_between[i]))
            out.append(("raw", _diff_table(o_tables[i], n_tables[i], make_id)))
        out.extend(_diff_region(o_between[len(o_tables)], n_between[len(n_tables)]))
        return out
    for i, tokens in enumerate(o_between):
        out.extend(("delete", v) for v in tokens)
        if i < len(o_tables):
            out.append(("raw", _mark_table(o_tables[i], "delete", make_id())))
    for i, tokens in enumerate(n_between):
        out.extend(("insert", v) for v in tokens)
        if i < len(n_tables):
            out.append(("raw", _mark_table(n_tables[i], "insert", make_id())))
    return out


def _render_items(full: List[Item], make_id: Callable[[], str]) -> str:
    out: List[str] = []
    idx = 0
    while idx < len(full):
        kind, value = full[idx]
        if kind in ("equal", "raw"):
            out.append(value); idx += 1
            continue
        diff_id = make_id()
        deleted: List[str] = []
        inserted: List[str] = []
        while idx < len(full) and full[idx][0] in ("delete", "insert"):
            k, v = full[idx]
            (deleted if k == "delete" else inserted).append(v)
            idx += 1
        # An <img> is content, not structure: marked like text (diff.ts isMarkedContent).
        deleted_text = "".join(t for t in deleted if _is_marked_content(t))
        if deleted_text:
            out.append(f'<del class="diff-deletion" data-diff-id="{diff_id}">{deleted_text}</del>')
        out.append(_mark_content(inserted, "insert", diff_id))
    return "".join(out)


def _mark_content(tokens: List[str], op: str, diff_id: str) -> str:
    """markContent: tags as they are, each run of text and images wrapped in <ins>/<del>."""
    tag = "ins" if op == "insert" else "del"
    cls = "diff-addition" if op == "insert" else "diff-deletion"
    out: List[str] = []
    run: List[str] = []

    def flush() -> None:
        if run:
            out.append(f'<{tag} class="{cls}" data-diff-id="{diff_id}">{"".join(run)}</{tag}>')
            run.clear()

    for token in tokens:
        if _is_marked_content(token):
            run.append(token)
        else:
            flush(); out.append(token)
    flush()
    return "".join(out)


# ── Tables (diff.ts) ─────────────────────────────────────────────────────────

_ROW_RE = re.compile(r"(<tr\b[^>]*>)([\s\S]*?)</tr\s*>", re.I)
_CELL_RE = re.compile(r"(<(td|th)\b[^>]*>)([\s\S]*?)(</\2\s*>)", re.I)
_JS_WS_RUN = re.compile(JS_WS_CLASS + "+")
_ROW_MARKER_RE = re.compile(r'\s+data-diff-(?:row|id)="[^"]*"', re.I)
_EMPTIED_TABLE_RE = re.compile(r"<table\b[^>]*>\s*(?:<tbody\b[^>]*>\s*</tbody>\s*)?</table\s*>", re.I)


def _parse_table(html: str):
    """parseTable: (open, rows) with rows as (open, [(open, inner, close)]), or None."""
    m = re.match(r"<table\b[^>]*>", html, re.I)
    if not m:
        return None
    body = re.sub(r"</table\s*>\s*$", "", html[m.end():], flags=re.I)
    if re.search(r"<table\b", body, re.I):
        return None
    rows = []

    def take_row(rm):
        cells = []

        def take_cell(cm):
            cells.append((cm.group(1), cm.group(3), cm.group(4)))
            return ""

        left = _CELL_RE.sub(take_cell, rm.group(2))
        rows.append((rm.group(1), [] if left.strip() else cells))
        return "\u0000" if left.strip() else ""

    rest = _ROW_RE.sub(take_row, body)
    if re.sub(r"</?(?:tbody|thead|tfoot)\b[^>]*>", "", rest, flags=re.I).strip():
        return None
    if not rows or any(not cells for _, cells in rows):
        return None
    return m.group(0), rows


def _clean_row_open(open_tag: str) -> str:
    return _ROW_MARKER_RE.sub("", open_tag)


def _row_key(row) -> str:
    """rowKey: the cells' text, whitespace as JavaScript's \\s reads it."""
    return "\u0001".join(js_trim(_JS_WS_RUN.sub(" ", re.sub(r"<[^>]+>", " ", inner))) for _, inner, _ in row[1])


def _table_html(open_tag: str, rows: List[str]) -> str:
    return f"{open_tag}<tbody>{''.join(rows)}</tbody></table>"


def _tokens(html: str) -> List[str]:
    return [m.group(0) for m in _TOKEN_RE.finditer(html)]


def _mark_row(row, op: str, diff_id: str) -> str:
    open_tag = re.sub(r"^<tr\b", f'<tr data-diff-row="{op}" data-diff-id="{diff_id}"', _clean_row_open(row[0]), flags=re.I)
    cells = "".join(o + _mark_content(_tokens(inner), op, diff_id) + c for o, inner, c in row[1])
    return f"{open_tag}{cells}</tr>"


def _mark_table(html: str, op: str, diff_id: str) -> str:
    table = _parse_table(html)
    if table is None:
        return _mark_content(_tokens(html), op, diff_id)
    return _table_html(table[0], [_mark_row(row, op, diff_id) for row in table[1]])


def _pair_row(old_row, new_row, make_id: Callable[[], str]) -> str:
    cells = []
    for k, (o, inner, c) in enumerate(new_row[1]):
        before = old_row[1][k][1]
        cells.append(o + (inner if before == inner else diff_html(before, inner, make_id)) + c)
    return f"{_clean_row_open(new_row[0])}{''.join(cells)}</tr>"


def _diff_table(old_html: str, new_html: str, make_id: Callable[[], str]) -> str:
    """diffTable: rows line up by their text; a run replacing as many rows cell for cell is diffed in the cells."""
    o = _parse_table(old_html)
    n = _parse_table(new_html)

    def whole() -> str:
        return _mark_table(old_html, "delete", make_id()) + _mark_table(new_html, "insert", make_id())

    if o is None or n is None:
        return whole()
    # Rows of two widths in one table are padded by the editor's table plugin
    # (diff.ts diffTable): the old table removed and the new one added instead.
    if len({_row_width(r) for r in o[1] + n[1]}) > 1:
        return whole()
    rows: List[str] = []
    marked = False
    deleted: list = []
    inserted: list = []

    def flush() -> None:
        nonlocal marked
        if len(deleted) == len(inserted) and all(len(d[1]) == len(i[1]) for d, i in zip(deleted, inserted)):
            rows.extend(_pair_row(d, i, make_id) for d, i in zip(deleted, inserted))
        elif deleted or inserted:
            marked = True
            diff_id = make_id()
            rows.extend(_mark_row(d, "delete", diff_id) for d in deleted)
            rows.extend(_mark_row(i, "insert", diff_id) for i in inserted)
        deleted.clear(); inserted.clear()

    oi = ni = 0
    for kind, _ in _compute_lcs([_row_key(r) for r in o[1]], [_row_key(r) for r in n[1]]):
        if kind == "equal":
            flush()
            rows.append(_pair_row(o[1][oi], n[1][ni], make_id)); oi += 1; ni += 1
        elif kind == "delete":
            deleted.append(o[1][oi]); oi += 1
        else:
            inserted.append(n[1][ni]); ni += 1
    flush()
    if marked and (_has_rowspan(o) or _has_rowspan(n)):
        return whole()
    return _table_html(n[0], rows)


def _span_of(open_tag: str, name: str) -> int:
    m = re.search(rf"\b{name}\s*=\s*[\"']?([0-9]+)", open_tag, re.I)
    value = int(m.group(1)) if m else 1
    return value if value > 0 else 1


def _row_width(row) -> int:
    return sum(_span_of(o, "colspan") for o, _, _ in row[1])


def _has_rowspan(table) -> bool:
    return any(_span_of(o, "rowspan") > 1 for _, cells in table[1] for o, _, _ in cells)


def _is_marked_content(token: str) -> bool:
    """isMarkedContent: text, or an image — what the review markup carries."""
    return not _is_tag(token) or bool(re.match(r"<img\b", token, re.I))


def strip_diff_markup(html: str) -> str:
    """stripDiffMarkup: the accepted reading — insertions kept, deletions dropped."""
    if not html or "data-diff-id" not in html:
        return html or ""
    # Review markup carries data-diff-id (stripDiffMarkup); a pasted one with only the class is text.
    # A table row the change removes goes whole; one it adds stays, unmarked.
    html = re.sub(r'<tr\b[^>]*\bdata-diff-row="delete"[^>]*>[\s\S]*?</tr\s*>', "", html, flags=re.I)
    html = re.sub(r'<tr\b[^>]*\bdata-diff-row="insert"[^>]*>', lambda m: _clean_row_open(m.group(0)), html, flags=re.I)
    html = _EMPTIED_TABLE_RE.sub("", html)
    out = re.sub(r'<del\b[^>]*\bdata-diff-id\b[^>]*>[\s\S]*?</del>', "", html, flags=re.I)
    out = re.sub(r'<ins\b[^>]*\bdata-diff-id\b[^>]*>([\s\S]*?)</ins>', r"\1", out, flags=re.I)
    return out
