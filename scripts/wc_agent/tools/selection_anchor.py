"""Where a landed selection rewrite sits in its chapter, so a rewrite sent again replaces exactly it.

Problem: a selection rewrite sent again after one had landed replaced the FIRST occurrence of the
  earlier rewrite's text anywhere in the chapter. When that text also occurred earlier in the
  chapter (a phrase the rewrite shared with another paragraph), that other paragraph was rewritten,
  the selection kept the stale first rewrite, and the result said the selection was rewritten.
Root Cause: only the text of the placement was kept (RunState.selection_written), not where it
  landed — and the run's other writes on the chapter between the two rewrites (paragraphs inserted,
  deleted or replaced before it) move every offset and paragraph number.
Fix: the placement is recorded as the run's accepted reading of the chapter split into top-level
  nodes (each kept as a hash), the range of nodes the rewrite lies in, and its offsets inside them
  (record_placement). Every later write to the chapter carries the record forward
  (follow_placement, from chapter_state.commit_html): the placement's nodes must be there unchanged
  and certainly the same ones — a node found once before and once after the write is; a repeated
  one only when every optimal alignment of the node sequences (longest common subsequence) puts it
  in the same place. Otherwise (its paragraph was edited, or identical paragraphs make it impossible
  to tell which one it is) the place is lost, and a rewrite sent again writes nothing
  (find_placement returns None). The record is plain JSON, so it travels
  in the run snapshot like selection_written.
"""
import hashlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from wc_text.text import _split_top_level_nodes

# The alignment (needed only where the placement's node is repeated in the chapter) is a dynamic
# program over the nodes that differ, after the common head and tail are set aside. Past this many
# cells the place is not looked for: nothing is written, as for any place that is not certain.
_MAX_CELLS = 250_000
# A node repeated more often than this in the chapter is not told apart from its copies.
_MAX_EQUAL_NODES = 24


class _TooFar(Exception):
    pass


def _node_hash(node: str) -> str:
    return hashlib.sha256(node.encode("utf-8", "surrogatepass")).hexdigest()[:20]


def _hashes(nodes: Sequence[str]) -> List[str]:
    return [_node_hash(n) for n in nodes]


def _lcs(u: Sequence[str], v: Sequence[str]) -> int:
    """Length of the longest common subsequence (a common head and tail count whole)."""
    n, m = len(u), len(v)
    head = 0
    while head < n and head < m and u[head] == v[head]:
        head += 1
    tail = 0
    while tail < n - head and tail < m - head and u[n - 1 - tail] == v[m - 1 - tail]:
        tail += 1
    a, b = u[head:n - tail], v[head:m - tail]
    if not a or not b:
        return head + tail
    if len(a) * len(b) > _MAX_CELLS:
        raise _TooFar()
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0]
        for k, y in enumerate(b):
            cur.append(prev[k] + 1 if x == y else (prev[k + 1] if prev[k + 1] > cur[k] else cur[k]))
        prev = cur
    return head + tail + prev[-1]


def _certain_match(old: List[str], index: int, new: List[str]) -> Optional[int]:
    """The position in `new` that old[index] takes in EVERY optimal alignment of the two, or None when
    some optimal alignment puts it elsewhere or leaves it out (it was changed or removed)."""
    positions = [q for q, h in enumerate(new) if h == old[index]]
    if not positions or len(positions) > _MAX_EQUAL_NODES:
        return None
    # A node found once before the write and once after it is that node, wherever it moved — and
    # no alignment is needed (the common case, and the only cheap one on a long chapter).
    if len(positions) == 1 and old.count(old[index]) == 1:
        return positions[0]
    before, after = old[:index], old[index + 1:]
    scores = [(_lcs(before, new[:q]) + 1 + _lcs(after, new[q + 1:]), q) for q in positions]
    best = max(s for s, _ in scores)
    winners = [q for s, q in scores if s == best]
    if len(winners) != 1 or _lcs(before + after, new) >= best:
        return None
    return winners[0]


def anchor_at(html: str, start: int, end: int) -> Optional[Dict[str, Any]]:
    """The record of a placement known to sit at html[start:end] (`html`: the accepted reading)."""
    if not 0 <= start < end <= len(html):
        return None
    nodes = _split_top_level_nodes(html)
    offset, first, first_offset = 0, None, 0
    for k, node in enumerate(nodes):
        node_end = offset + len(node)
        if first is None and start < node_end:
            first, first_offset = k, offset
        if first is not None and end <= node_end:
            return {"nodes": _hashes(nodes), "first": first, "last": k + 1, "start": start - first_offset, "end": end - first_offset}
        offset = node_end
    return None


def record_placement(before: str, after: str, written: str) -> Optional[Dict[str, Any]]:
    """Where `written` was just placed, inferred from the chapter's accepted reading before and after
    the write: the one occurrence of it in `after` such that `after` is `before` with something
    replaced by it there (the text ahead of it and the text after it both kept from `before`). None
    when no occurrence, or more than one, explains the change — where text repeats around a write,
    the change can sit at more than one spot (a paragraph deleted between two identical ones)."""
    if not written:
        return None
    limit = min(len(before), len(after))
    head = 0
    while head < limit and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < limit and before[len(before) - 1 - tail] == after[len(after) - 1 - tail]:
        tail += 1
    kept = len(after) - len(written)  # the characters of `after` around the occurrence
    if kept > len(before):
        return None
    explaining = []
    i = after.find(written)
    while i != -1 and i <= head:
        if kept - i <= tail:
            explaining.append(i)
        i = after.find(written, i + 1)
    if len(explaining) != 1:
        return None
    return anchor_at(after, explaining[0], explaining[0] + len(written))


def _locate(anchor: Dict[str, Any], nodes: List[str]) -> Optional[int]:
    """Where the anchor's first node is among `nodes` (a reading of the chapter after a write), when
    every node of the placement is there unchanged and certainly in that place."""
    try:
        old: List[str] = list(anchor["nodes"])
        first, last = int(anchor["first"]), int(anchor["last"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 0 <= first < last <= len(old):
        return None
    new = _hashes(nodes)
    if new == old:
        return first
    try:
        places = [_certain_match(old, k, new) for k in range(first, last)]
    except _TooFar:
        return None
    if any(p is None for p in places) or any(p != places[0] + i for i, p in enumerate(places)):
        return None
    return places[0]


def follow_placement(anchor: Optional[Dict[str, Any]], after: str) -> Optional[Dict[str, Any]]:
    """The anchor carried through one write: `after` is the chapter's accepted reading once it was
    stored. Followed write by write, each step's alignment covers only what that write changed — a
    paragraph copied over another one and the placement's own paragraph edited in a LATER write are
    told apart, which a single comparison at the end could not do. None once the place is lost."""
    if not anchor:
        return None
    nodes = _split_top_level_nodes(after)
    at = _locate(anchor, nodes)
    if at is None:
        return None
    return {**anchor, "nodes": _hashes(nodes), "first": at, "last": at + int(anchor["last"]) - int(anchor["first"])}


def find_placement(anchor: Optional[Dict[str, Any]], current: str, written: Optional[str]) -> Optional[Tuple[int, int]]:
    """The (start, end) of the recorded placement in `current` (the chapter's accepted reading now),
    holding `written` byte for byte — or None when its place cannot be identified with certainty."""
    if not anchor or not written:
        return None
    nodes = _split_top_level_nodes(current)
    at = _locate(anchor, nodes)
    if at is None:
        return None
    offset = sum(len(n) for n in nodes[:at])
    span = (offset + int(anchor["start"]), offset + int(anchor["end"]))
    return span if current[span[0]:span[1]] == written else None
