"""Find-and-replace in a chapter's text, never its markup (Python-owned; formerly src/utils/textReplace.ts)."""
import heapq
import re
from typing import Any, Dict, List, Optional, Tuple

from .paragraphs import chapter_paragraphs

SAMPLE_LIMIT = 3
_CONTEXT_CHARS = 12
_TAG_RE = re.compile(r"(<[^>]*>)")


def escape_html_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _sample(text: str, at: int, length: int, replacement: str) -> str:
    before = text[max(0, at - _CONTEXT_CHARS):at]
    after = text[at + length:at + length + _CONTEXT_CHARS]
    return f"…{before}[{text[at:at + length]}→{replacement}]{after}…"


def expand_replacement(template: str, match: str, groups: list) -> str:
    """A replacement template expanded for one match: $$, $&, $n / $nn (two digits when that group exists)."""
    out = []
    i = 0
    while i < len(template):
        c = template[i]
        if c != "$" or i + 1 >= len(template):
            out.append(c)
            i += 1
            continue
        n = template[i + 1]
        if n == "$":
            out.append("$")
            i += 2
            continue
        if n == "&":
            out.append(match)
            i += 2
            continue
        pair = template[i + 1:i + 3]
        two = int(pair) if len(pair) == 2 and pair.isascii() and pair.isdigit() else -1
        if 1 <= two <= len(groups):
            out.append(groups[two - 1] or "")
            i += 3
            continue
        one = int(n) if n.isascii() and n.isdigit() else -1
        if 1 <= one <= len(groups):
            out.append(groups[one - 1] or "")
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def replace_in_html_text(html: str, find: str, replacement: str, regex: bool = False) -> Dict[str, Any]:
    if not find:
        return {"html": html, "count": 0, "samples": [], "error": "find was empty"}
    if regex:
        try:
            pattern = re.compile(find)
        except re.error:
            return {"html": html, "count": 0, "samples": [], "error": "invalid regular expression (check brackets, parentheses and escapes)"}
        if pattern.search("") is not None:
            return {"html": html, "count": 0, "samples": [], "error": "the pattern matches empty text; it would insert the replacement everywhere"}
    else:
        pattern = re.compile(re.escape(escape_html_text(find)))
        literal = escape_html_text(replacement)
    count = 0
    samples = []
    parts = _TAG_RE.split(html)
    for i in range(0, len(parts), 2):
        text = parts[i]
        if not text:
            continue

        def one(m: "re.Match[str]", text: str = text) -> str:
            nonlocal count
            out = expand_replacement(replacement, m.group(0), list(m.groups())) if regex else literal
            count += 1
            if len(samples) < SAMPLE_LIMIT:
                samples.append(_sample(text, m.start(), len(m.group(0)), out))
            return out
        parts[i] = pattern.sub(one, text)
    return {"html": "".join(parts), "count": count, "samples": samples}


# ── A find that is not there (replace_text) ─────────────────────────────────
#
# Problem: replace_text answered a find it could not match with "No … in the
#   N chapter(s) searched" only — live misses were mostly a whole sentence the
#   model copied with a punctuation mark or a character off, or one that a
#   <strong> splits in the stored HTML (a find matches within one run of
#   text). The model could only guess again.
# Fix: say where the nearest text is and quote it exactly, as a failed SEARCH
#   does (edit_hints) — or, when the text is there but formatting splits it,
#   say so and name the tool that can change it.

NEAREST_MIN_SCORE = 0.6
_NEAREST_MIN_FIND = 6


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


_NEAREST_PARAGRAPHS = 3
_NEAREST_MAX_STARTS = 60


def _bigram_counts(text: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for i in range(len(text) - 1):
        g = text[i:i + 2]
        out[g] = out.get(g, 0) + 1
    return out


def _dice(wanted: Dict[str, int], wanted_len: int, window: str) -> float:
    """edit_hints.text_similarity with the find's bigrams counted once."""
    if wanted_len < 2 or len(window) < 2:
        return 0.0
    seen = _bigram_counts(window)
    shared = sum(min(n, seen.get(g, 0)) for g, n in wanted.items())
    return 2 * shared / ((wanted_len - 1) + (len(window) - 1))


def nearest_text_in(sources: List[Tuple[Any, str]], find: str) -> Optional[Tuple[Any, Dict[str, Any]]]:
    """The text closest to `find` across several chapters' HTML: (its source key, {"number", "text", "score", "split"}) — or None.

    Problem: run chapter by chapter, the window search took ~0.15–0.3 s a chapter in English (its
      start bigrams occur every few characters), so a whole-book replace_text that matched nothing
      blocked the API process for tens of seconds (review of PR 177).
    Fix: the paragraphs are ranked by bigram overlap across ALL the sources first, and only the
      best few are window-searched, from at most _NEAREST_MAX_STARTS starts each — the ones whose
      opening characters agree with the find most.
    """
    wanted = _squash(find)
    if len(wanted) < _NEAREST_MIN_FIND:
        return None
    lowered = wanted.lower()
    wanted_grams = _bigram_counts(lowered)
    paragraphs: List[Tuple[Any, int, str, str]] = []
    for key, html in sources:
        for p in chapter_paragraphs(html):
            if p["kind"] == "image":
                continue
            text = _squash(p["text"])
            if wanted in text:
                return key, {"number": p["number"], "text": wanted, "score": 1.0, "split": True}
            paragraphs.append((key, p["number"], text, text.lower()))
    # Compared case-blind (a model writes "the" for "The"); quoted as the chapter has it.
    grams = {lowered[i:i + 2] for i in range(len(lowered) - 1)}
    ranked = heapq.nlargest(_NEAREST_PARAGRAPHS, paragraphs, key=lambda p: sum(1 for g in grams if g in p[3]))
    head = lowered[:8]
    head_grams = [head[i:i + 2] for i in range(len(head) - 1)]
    best: Optional[Tuple[Any, Dict[str, Any]]] = None
    for key, number, text, low in ranked:
        # Starts ranked by how much of the find's opening agrees there; the best few are tried.
        starts = [i for i in range(len(low) - 1) if low[i:i + 2] in head_grams[:3]] or list(range(0, len(low), max(1, len(wanted) // 4)))
        if len(starts) > _NEAREST_MAX_STARTS:
            starts = heapq.nlargest(_NEAREST_MAX_STARTS, starts, key=lambda i: sum(1 for k, g in enumerate(head_grams) if low[i + k:i + k + 2] == g))
        for i in starts:
            for size in range(max(2, len(wanted) - 2), len(wanted) + 3):
                window = text[i:i + size]
                if len(window) < size:
                    break
                score = _dice(wanted_grams, len(lowered), window.lower())
                if best is None or score > best[1]["score"]:
                    best = (key, {"number": number, "text": window, "score": score, "split": False})
    return best if best and best[1]["score"] >= NEAREST_MIN_SCORE else None
