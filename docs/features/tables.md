# Tables

Status: built (2026-11-25).

A chapter may hold tables: the editor shows and edits them, the agent reads,
writes and edits them, and a change to one is reviewable and reversible like
any other change.

## 1. Why

A comparison or an analysis is often a table. The editor had no table node,
so a table pasted from a web page or a chat came in flattened: every cell its
own paragraph, rows separated by blank `&nbsp;` paragraphs, and no way to put
the grid back. The agent's text read glued a table's cells together
("NameAge…"), and the diff dropped a removed row's tags, so its text landed
outside the table and Reject could not bring the row back.

## 2. The editor

- `@tiptap/extension-table`'s nodes, registered through
  `CanvasTableExtensions` (`components/editorExtensions.ts`). They write only
  what carries meaning into the stored HTML: `<table><tbody><tr><th|td><p>…`,
  with `colspan` / `rowspan` / `colwidth` only when set — no `<colgroup>`, no
  inline min-width, no `colspan="1"` on every cell. Stored HTML is what the
  model reads and what diffs compare.
- Column resizing is off; a wide table scrolls on its own
  (`styles/editor.css`).
- The toolbar inserts a 3×3 table with a header row; inside a table it adds a
  row below or a column to the right and deletes the row, column or table.
- A pasted data table stays a table (the table node parses it). A web page
  laid out with nested HTML tables (e.g., an outer wrapper table around inner
  card or two-column container cells) is taken apart on paste instead —
  `unwrapLayoutTables` (`utils/convert.ts`), each cell's content in reading
  order. A table is layout when it holds another table, has one row or one
  column, or has a cell with more than 3 non-empty blocks or 300 characters.
  Before the editor had tables these flattened by accident; once table nodes
  were supported, pasted layout containers landed as one giant cell. `normalizeBrParagraphs`
  splits a cell full of `<br>` into paragraphs INSIDE the cell — it used to
  replace the cell itself, which moved the text out of the row.

## 3. Reading (agent)

A table is ONE ¶, of kind `table` (`utils/paragraphs` `chapterParagraphs`,
mirrored in `wc_text/paragraphs.py`). Its text is its rows as a pipe table —
`tableText`:

```
¶7 [table]
| name | kind |
| --- | --- |
| apple | fruit |
```

A cell's paragraphs and breaks read as " / ", and a "|" in a cell as `\|`.
grep searches those lines, and an anchor (`starts_with`) may be the
`[table]` line or the first row. `htmlToPlainText` / `html_to_plain_text`
(export, context sizes, polish) and `htmlToMarkdown` give the same rows;
markdown needs a header row, so the export gives a header-less table one.

## 4. Writing (agent)

- HTML everywhere a chapter's HTML is written (`<canvas>`, `<edit>`,
  `update_document`): the prompts list `<table>/<tr>/<th>/<td>` among the
  tags, and say never pipes or tab-separated lines.
- `edit_paragraphs` replaces a table ¶ whole, with HTML or with its rows in
  the pipe format the read shows: `as_blocks` (`wc_text/paragraphs.py`) turns a blank-line-separated part
  that is a pipe table into a `<table>` (`pipeTableHtml`). A `| --- |` line
  under the first row makes it the header; short rows are filled with empty
  cells. A markdown import (`markdownToHtml`) reads pipe tables the same way.

## 5. Review: diffing a table

`diffHtml` (mirrored in `wc_text/diff.py`) groups a table into ONE block, so
the block LCS compares whole tables. A changed table is diffed by row
(`diffTable`):

- rows line up by their cells' text (not their markup — a model's bare
  `<td>x</td>` matches the editor's `<td><p>x</p></td>`);
- a changed run that replaces as many rows, cell for cell, is diffed inside
  the cells (ordinary `<ins>` / `<del>`);
- any other run shows its old rows removed and its new rows added. A row
  carries `data-diff-row="delete" | "insert"` and the change's `data-diff-id`;
  its text is marked like any;
- when the rows of the two versions do not all span one width (a column
  added or removed), or a changed row would take a `rowspan` cell with it,
  the old table is shown removed and the new one added, as TWO tables. Rows
  of two widths in one table are padded by the editor's table plugin
  (prosemirror-tables `fixTables`, on the first transaction — `setContent`
  is one), so Reject of an added column would leave an empty column;
- tables pair up in order when a changed region holds as many on both sides;
  otherwise each is shown removed or added whole.

A table the parser cannot read as rows and cells (a caption, a nested table,
text between rows) falls back to the token marking, as before.

Accept / Reject (`collectDiffRanges` + `applyDiffRanges`, and the string
`resolveDiffMarkupInHtml` / `resolve_diff_markup_in_html`) remove the rows
they discard WHOLE — the table too once no row is left — and clear the marker
on the rows they keep. A table cell is never removed: its last emptied block
is cleared instead, so a row never loses a column. `stripDiffMarkup` (what
the model reads of a pending change) drops removed rows and unmarks added
ones.

## 6. Not done

- Merged cells are kept (`colspan` / `rowspan`) but a text read does not show
  them; a pipe table cannot write them.
- Tables flattened before this change stay flattened: the agent can rebuild
  one from its cells (read the ¶ range, then `edit_paragraphs` with pipe rows).
