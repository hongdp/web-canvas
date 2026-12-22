# read and list: one way to look at the book

Status: built 2026-10-10. Registered in the Decision Log of `docs/design.md`.
Replaces `read_chapter`, `analyze_book` and `list_chapters`
(agentic_chat_loop.md §0.11 and the D7 analyze_book row). `grep` stays a
tool of its own (it searches), and so does `web_read` (a browser, user
decision).

## 1. Why

Two tools read the book. `read_chapter` put text into the conversation,
capped; `analyze_book` read any amount in batches with separate model
calls and returned notes. The model had to choose between them before it
knew how much it was about to read, and in a live run it chose
`analyze_book` for a whole long attachment
when the task needed only chapters 10–20. And nothing listed what could be read:
`list_chapters` listed chapters only, and the request's ATTACHMENTS index
stops at 80 lines, so for an attachment of hundreds of chapters the model
grepped for headings three steps in a row before it could read anything.

## 2. `read`

Arguments: what to read — `chapters` (chapter numbers or titles, `A1` for
an attachment) or `parts` (up to 12 of `{chapter, paragraphs, section}`) —
with `paragraphs` / `section` / `format` as before, plus `task` and
`confirmed`. No chapters and a task: the whole book.

`paragraphs` is a string: "40-60", "45", "81-" (to the end), "-15" (the
first 15) or several, "1,8,10-12". A list written inside the string,
"[70, 71, 72, 88]", is read as its items, with consecutive paragraphs
joined into one range (70–72, 88), so it does not use up the 12 parts.
Note the difference: the string "[3, 10]" is ¶3 and ¶10, while a real
two-number array, `[3, 10]`, is the range 3–10. An empty list, written
either way, is refused.

- **It fits** (every part within the per-chapter cap, the call within its
  cap, attachments within the turn's budget): the text comes back, as
  `read_chapter` returned it. With a `task` too: the text, since the model
  can do the task itself — no extra model call.
- **It does not fit, no `task`**: the first part with where to continue, as
  before, plus the price of the rest: "the rest is ≈N tokens; pass task=…
  to have it read in K batches and get notes". The model sees the cost
  before anything is spent.
- **It does not fit, with a `task`**: read in batches outside the
  conversation, notes back (what `analyze_book` did: sized under each
  price line, and past 200,000 estimated input tokens only with
  `confirmed: true` after asking the user). Chapter ranges are honored as
  well as attachment ranges.

### 2a. How much one read returns (2026-11-29)

The caps follow the model's prompt target: its context window, or its
long-context price line where it has one (`target_prompt_tokens`; grok's is
200,000). `read_caps` in `wc_agent/tools/book_reads.py` gives one call
`READ_WINDOW_SHARE` (0.3) of that target, counted one character per token
(CJK text, the worst case), within 8,000–150,000 characters, and one
chapter a third of that, at least 20,000 (never more than the call). A
target of 128k or more keeps at least the old 60,000 a call: models missing
from the window table (gpt-5.x, a grok outside grok-4) resolve to the
provider's 128k/131k fallback and must not read less than before. The run
sets them once (`RunState.read_call_cap` / `read_chapter_cap`); a test
context keeps the old 60,000 / 20,000.

| Prompt target | One call | One chapter |
|---|---|---|
| 200k (grok, Claude 4.5 and earlier) | 60,000 | 20,000 (unchanged) |
| 1M (Claude 5.x, Gemini, kimi-k3) | 150,000 | 50,000 |
| 128k (gpt-4o, gpt-5.x by fallback) | 60,000 | 20,000 (unchanged) |
| 100k | 30,000 | 20,000 |
| 32k (a local model) | 9,830 | 9,830 |

Attachments stay at 20,000 characters per read and 100,000 per turn
(`ATTACHMENT_READ_CAP`, `ATTACHMENT_RUN_READ_CAP`): the user's requirement
that a file never comes in whole does not depend on the model.

Why: a 1M-window model asking for six chapters got them read in a batch
outside the conversation, a model call that thought for minutes and brought
back notes in place of the text the question needed. A read-for-task batch
also runs at **low** effort now, whatever the turn uses (`ANALYZE_EFFORT` in
`server_runs.py`): it takes notes; the turn's own step reasons on them.

## 3. `list`

- **No arguments**: every chapter with its number, size and summary (what
  `list_chapters` returned, with the same "nothing changed" notes), then
  each attachment: reference, name, size, number of sections.
- **`source: "A1"`**: the attachment's sections with their ¶ spans, 200 per
  call, continued with `from`; `section` ("第60–90章") or `paragraphs`
  narrow it. The model reads a range by those numbers next.
- **`source: "3"`**: a chapter's headings with their ¶ numbers.

## 4. Old names

`read_chapter`, `analyze_book` and `list_chapters` stay as aliases in the
registry: a call by an old name — from history, or a model's habit — runs
the new tool with the same arguments. Only the new names are offered.
Every prompt text, tool description and result note that named the old
tools names the new ones.

## 5. Both loops

`src/agent` and `scripts/wc_agent` change together; the list rendering is a
pure function in `utils/attachments` / `wc_text.attachments` with parity
cases.
