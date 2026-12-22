"""The append-only ledger planner (Python-owned) and hash_content, which mirrors src/utils/contextLedger.ts."""
import hashlib
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

MAX_SAFE_INTEGER = 9007199254740991
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _to_base36(n: int) -> str:
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(_B36[r])
    return "".join(reversed(out))


# Problem: hash_content walks every UTF-16 unit in a Python loop (about 25 ms
#   per 100k characters, a second for a chapter holding inline pictures), and
#   it runs over every chapter at each turn start and over every chapter a run
#   has seen at each step — all on the API's event loop.
# Root Cause: the value has to be the FNV-1a the TypeScript computes with
#   charCodeAt, which Python has no C implementation of, and the same
#   unchanged chapters are hashed again and again.
# Fix: remember the result under a blake2b digest of the very bytes that are
#   hashed (about 100 times cheaper than the loop). The memo holds digests and
#   the short result strings only, never chapter text, and is bounded (least
#   recently used entries go first). Short texts skip it: the loop is cheap
#   there and a digest would only add work.
_HASH_MEMO_MIN_BYTES = 4096
_HASH_MEMO_MAX_ENTRIES = 4096
_hash_memo: "OrderedDict[bytes, str]" = OrderedDict()
_hash_memo_lock = threading.Lock()


def _fnv1a_utf16(units: bytes) -> str:
    h = 0x811C9DC5
    for i in range(0, len(units), 2):
        h = ((h ^ (units[i] | (units[i + 1] << 8))) * 0x01000193) & 0xFFFFFFFF
    return f"{_to_base36(h)}-{len(units) // 2}"


def hash_content(text: str) -> str:
    """FNV-1a over UTF-16 code units, as JavaScript's charCodeAt walks a string."""
    # Encoding comes first: a lone surrogate raises here, memo or not.
    units = text.encode("utf-16-le")
    if len(units) < _HASH_MEMO_MIN_BYTES:
        return _fnv1a_utf16(units)
    key = hashlib.blake2b(units, digest_size=16).digest()
    with _hash_memo_lock:
        cached = _hash_memo.get(key)
        if cached is not None:
            _hash_memo.move_to_end(key)
            return cached
    result = _fnv1a_utf16(units)
    with _hash_memo_lock:
        _hash_memo[key] = result
        _hash_memo.move_to_end(key)
        while len(_hash_memo) > _HASH_MEMO_MAX_ENTRIES:
            _hash_memo.popitem(last=False)
    return result


# The context ledger: what has already been sent to the model, in the order it
# was sent (docs/features/cache_first_context.md). The planner below is
# Python-owned since 2026-12-03 (its TypeScript went; the tab never ran it):
# scripts/parity/fixtures/context_ledger_server.json is its golden file.
#
# Problem: an ordinary chat turn spent 42.87s before its first token, all of
#   it prefill, because every attached reference chapter is rebuilt into the
#   final user message each turn — and because the attachment order is a score
#   recomputed from the new prompt, an UNCHANGED set of chapters was emitted in
#   a different order turn over turn. The same engine replays an identical
#   prefix in 0.2s.
# Fix: chapters live in an append-only block ahead of the history. Score
#   decides admission; insertion order decides position, forever. When
#   something must leave the middle, keep the longest valid prefix and re-send
#   only the suffix.
#
# The planner is pure: it plans, it does not render. Rendering lives in
# dynamic_context.py.
#
# A ledger entry is {id, hash, chars, text?, stale?}: `hash` fingerprints the
# exact bytes sent (an edited chapter shows as a new hash), `chars` prices
# losing it, `text` is the exact block sent — kept so an entry renders the
# SAME bytes every turn even after its chapter changed (with append-updates an
# old copy stays in place, and only bytes that never change stay cached;
# absent on plans made without a renderer) — and `stale` marks a copy a later
# entry with the same id replaces (metadata only: the replacing entry's header
# is what tells the model this copy is outdated).
#
# Options: `render(id, kind)` draws a chapter's block, kind "fresh" (a first
# copy) or "update" (a newer version of one above); supplying it turns on
# append-updates and makes every new entry carry its bytes. `maxStaleChars`:
# outdated copies may hold at most this many chars before the ledger is
# consolidated (cut at the first outdated copy, re-sent clean); default the
# larger of 20k chars and 30% of the ledger. `keepIds`: entries kept as they
# are — position and bytes — whatever else would drop them: a pinned chapter
# the writer has open (pinned_context.md §2.1). Opening one used to drop it
# from the ledger and closing it re-added it, two cache misses for a look at
# the outline. Never appended by this.
#
# Plan this turn's ledger. `desired_ids` is what the selector wants attached,
# in the order it would like NEW entries appended; entries already in the
# ledger keep their old position regardless of where they appear here. The
# head of the ledger survives up to the first entry that must leave. That cut
# point is what makes a chapter switch cheap when the chapter was near the
# end and expensive when it was near the front. A drop's reason is
# "now-active" (it became the active document; the volatile tail holds it),
# "edited" (its content changed since it was sent) or "user-removed" (the
# selection no longer includes it).
#
# Append-updates (with `render`). An EDITED chapter used to be a cut:
# everything after its old position was re-sent — measured on a real turn,
# 4,224 of 46,312 prompt tokens cached (9%) after the writer revised the
# outline mid-ledger. Now its old copy stays where it is, byte for byte, and
# the new version is appended with a header saying it replaces the copy above
# (append, never mutate — the same rule Manus and Codex follow for their
# context). It is taken only when it is cheaper: when what sits after the old
# copy is larger than the chapter itself. Outdated copies are consolidated (a
# cut at the first of them) once they pass a budget, so the ledger cannot
# grow without bound.
def plan_ledger_turn(current: Dict, desired_ids: List[str], docs: List[Dict], active_document_id: Optional[str],
                     options: Optional[Dict] = None) -> Dict:
    options = options or {}
    by_id = {d["id"]: d for d in docs}
    desired = set(desired_ids)
    keep = set(options.get("keepIds") or [])
    render: Optional[Callable[[str, str], str]] = options.get("render")
    entries: List[Dict] = current.get("entries", [])

    def drop_reason(entry: Dict) -> Optional[str]:
        if entry["id"] in keep and entry["id"] in by_id:
            return None
        if entry["id"] == active_document_id:
            return "now-active"
        doc = by_id.get(entry["id"])
        # A chapter that vanished from the book is treated as user-removed: the
        # user deleted it, and the bytes cannot be re-sent either way.
        if not doc:
            return "user-removed"
        if entry["id"] not in desired:
            return "user-removed"
        # An outdated copy is judged by its chapter, not its bytes: it stays
        # while the chapter stays, whatever the chapter says now.
        if entry.get("stale"):
            return None
        if doc["hash"] != entry["hash"]:
            return "edited"
        return None

    def chars_from(i: int) -> int:
        return sum(e["chars"] for e in entries[i:])

    # 1. Walk to the cut. An edited chapter becomes an append-update when that
    #    re-sends less than cutting would.
    cut = len(entries)
    updates: List[int] = []
    for i, entry in enumerate(entries):
        reason = drop_reason(entry)
        if reason is None:
            continue
        if reason == "edited" and render and chars_from(i + 1) > (by_id.get(entry["id"], {}).get("chars") or 0):
            updates.append(i)
            continue
        cut = i
        break

    # 2. Consolidate when outdated copies pass the budget: cut at the first of
    #    them, and everything after is re-sent clean.
    ledger_chars = chars_from(0)
    budget = options["maxStaleChars"] if options.get("maxStaleChars") is not None else max(20_000, int(ledger_chars * 0.3))

    def outdated(i: int) -> bool:
        return bool(entries[i].get("stale")) or i in updates

    def stale_before(limit: int) -> int:
        return sum(e["chars"] for i, e in enumerate(entries[:limit]) if outdated(i))

    if stale_before(cut) > budget:
        first = next((i for i in range(len(entries)) if outdated(i)), -1)
        if first != -1 and first < cut:
            cut = first
    active_updates = [i for i in updates if i < cut]

    kept = [({**e, "stale": True} if i in active_updates else e) for i, e in enumerate(entries[:cut])]
    cached_prefix_chars = sum(e["chars"] for e in kept)
    kept_stale_ids = {e["id"] for e in kept if e.get("stale")}

    # A block for `doc_id`, marked as a newer version when an older copy of it
    # sits in the kept prefix.
    def entry_for(doc_id: str, doc: Dict) -> Dict:
        kind = "update" if doc_id in kept_stale_ids else "fresh"
        if render:
            return {"id": doc_id, "hash": doc["hash"], "chars": doc["chars"], "text": render(doc_id, kind)}
        return {"id": doc_id, "hash": doc["hash"], "chars": doc["chars"]}

    # 3. Everything from the cut on: survivors keep their relative order but
    #    move, so they are re-sent; the rest are dropped with their reason.
    #    Outdated copies past the cut are simply gone — what is re-sent is
    #    re-sent current.
    drops: List[Dict] = []
    resent_ids: List[str] = []
    tail: List[Dict] = []
    for entry in entries[cut:]:
        if entry.get("stale"):
            continue
        reason = drop_reason(entry)
        if reason is not None:
            drops.append({"id": entry["id"], "reason": reason})
            continue
        tail.append(entry_for(entry["id"], by_id[entry["id"]]))
        resent_ids.append(entry["id"])

    # 4. Append-updates, then new admissions, after everything that survived.
    present = {e["id"] for e in kept if not e.get("stale")} | {e["id"] for e in tail}
    updated_ids: List[str] = []
    for i in active_updates:
        doc_id = entries[i]["id"]
        if doc_id in present:
            continue
        tail.append(entry_for(doc_id, by_id[doc_id]))
        updated_ids.append(doc_id)
        present.add(doc_id)
    appended_ids: List[str] = []
    for doc_id in desired_ids:
        if doc_id in present or doc_id == active_document_id:
            continue
        doc = by_id.get(doc_id)
        if not doc:
            continue
        tail.append(entry_for(doc_id, doc))
        appended_ids.append(doc_id)
        present.add(doc_id)

    all_entries = kept + tail
    return {
        "ledger": {"entries": all_entries},
        "cachedPrefixCount": len(kept),
        "cachedPrefixChars": cached_prefix_chars,
        "resentIds": resent_ids,
        "appendedIds": appended_ids,
        "drops": drops,
        "resendChars": sum(e["chars"] for e in tail),
        "updatedIds": updated_ids,
        "staleChars": sum(e["chars"] for e in all_entries if e.get("stale")),
    }


# The ledger's chapters, once each, in the order they first appear.
def ledger_chapter_ids(ledger: Dict) -> List[str]:
    return list(dict.fromkeys(e["id"] for e in ledger.get("entries", [])))


def _parse_ms(raw: Optional[str]) -> int:
    """Date.parse of an ISO timestamp in milliseconds; 0 when missing or unparseable."""
    if not raw:
        return 0
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


# Order new admissions from most stable to least stable, so the chapters most
# likely to change next sit at the END of the ledger — where invalidating them
# costs nothing but themselves.
#
# Removing an entry re-sends everything after it, so position is a bet on how
# long a chapter will stay untouched. `updatedAt` (an ISO timestamp; missing
# sorts as "very old") is the honest signal: a chapter finished last week is
# stable; the outline the writer revises after every session is not.
#
# This replaces an earlier book-distance heuristic that was exactly wrong for
# this app's main workflow. A permanently pinned outline is usually chapter
# zero — far from wherever the writer is working — so distance sorted it
# FIRST, the most expensive slot, while it is in fact the most frequently
# edited document in the book. Book distance survives only as a tie-break.
def order_admissions_by_stability(ids: List[str], docs: List[Dict], book_order: List[str], active_document_id: Optional[str]) -> List[str]:
    by_id = {d["id"]: d for d in docs}
    active_idx = book_order.index(active_document_id) if active_document_id in book_order else -1

    def distance(doc_id: str) -> int:
        idx = book_order.index(doc_id) if doc_id in book_order else -1
        if idx == -1 or active_idx == -1:
            return MAX_SAFE_INTEGER
        return abs(idx - active_idx)

    # Oldest edit first — it is the least likely to be invalidated; then
    # farthest from the writing frontier, for the same reason.
    return sorted(ids, key=lambda i: (_parse_ms(by_id.get(i, {}).get("updatedAt")), -distance(i)))
