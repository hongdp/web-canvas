"""The app's pure text logic (backend_authority.md phase 2). Two kinds of
module live here, and which kind decides how a change is made.

Mirrored: text, paragraphs, diff, diff_resolution, context_ledger,
protocol_choice, title_sync, stream_handlers and reasoning_effort each port a
TypeScript file the frontend still has (src/utils/*.ts and
src/hooks/chat/streamHandlers.ts) and must agree with it byte for byte:
their `scripts/parity/fixtures/*.json` hold inputs and outputs produced by
the TypeScript (src/parity/__tests__/parity.test.ts), and test_parity.py runs
the same inputs through these modules. For them the TypeScript is the
specification; a difference is a bug here, not a choice. A change goes into
both sides, then `npm run parity:fixtures`. In text, context_ledger,
paragraphs, reasoning_effort and stream_handlers only the functions the tab
runs are mirrored; their server-only rest is Python-owned, with a golden
`<module>_server.json` (stream_handlers: `run_notes.json`).

Python-owned: every other module with a fixture. Its TypeScript no longer
exists, so the module is the specification and its fixture is a golden file
(`PYTHON_OWNED` in test_parity.py): after an intended change,
`python3 scripts/test_parity.py --rewrite-python-owned`, and review the diff.
dom and jsstr are helpers of both kinds and have no fixture of their own.

Known difference in the mirrored modules: lengths and slices count code
points here and UTF-16 units in JavaScript, so a truncation boundary can move
by one next to an astral character (an emoji). `context_ledger.hash_content`
is exact.
"""
