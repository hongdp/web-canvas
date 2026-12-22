/**
 * TypeScript ↔ Python parity fixtures (backend_authority.md phase 2).
 *
 * Every case here is run through the TypeScript implementation and its
 * output recorded in scripts/parity/fixtures/<module>.json; scripts/
 * test_parity.py runs the same inputs through the Python port and must match
 * byte for byte. The TypeScript is the specification.
 *
 * Normally this test CHECKS that the committed fixtures still equal what the
 * TypeScript produces, so a change to a ported function cannot land without
 * regenerating them (and re-running the Python side). To regenerate:
 *   WRITE_FIXTURES=1 npx vitest run src/parity    (npm run parity:fixtures)
 */
import { describe, it, expect } from 'vitest'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'
import { paragraphBlocks, blockText, tableText, pipeTableHtml, chapterParagraphs, chapterChars } from '../../utils/paragraphs'
import { diffHtml, stripDiffMarkup } from '../../utils/diff'
import { resolveDiffMarkupInHtml } from '../../utils/diffResolution'
import { chapterAttribute, newChapterAttribute, stripDocStatus, isBlankContent } from '../../utils/text'
import { supportedReasoningEfforts } from '../../utils/reasoningEffort'
import { hashContent } from '../../utils/contextLedger'
import { resolveDocumentProtocol, type DocumentProtocol } from '../../utils/protocolChoice'
import { leadingH1Text, contentWithRenamedHeading, reviewedH1Text, titleFollowingHeading, headingUnderReview } from '../../utils/titleSync'
import { splitStreamingResponse, ASSISTANT_PLACEHOLDER, INTERRUPTED_NOTICE, RECONNECT_FAILED_NOTICE } from '../../hooks/chat/streamHandlers'

const FIXTURES = resolve(dirname(fileURLToPath(import.meta.url)), '../../../scripts/parity/fixtures')
const WRITE = process.env.WRITE_FIXTURES === '1'

/** Diff group ids are random; both sides compare them renumbered in order of appearance. */
export function normalizeDiffIds(html: string): string {
  const seen = new Map<string, string>()
  return html.replace(/data-diff-id="([^"]*)"/g, (_m, id: string) => {
    if (!seen.has(id)) seen.set(id, `diff-${seen.size + 1}`)
    return `data-diff-id="${seen.get(id)}"`
  })
}

// ── Shared inputs ─────────────────────────────────────────────────────────

const CHAPTER = '<h1>第三章 风起</h1><p>阿青推开门，<strong>风</strong>从巷口灌进来。</p><p>她想：&ldquo;该走了。&rdquo;</p><blockquote><p>门外无人。</p></blockquote><ul><li>一</li><li>二 &amp; 三</li></ul><p><img src="data:image/png;base64,AAAA" alt="x"></p><p>{{IMAGE_PLACEHOLDER_0}}</p><p></p>   loose text here <hr><p>a&nbsp;b<br>c</p>'
const ENGLISH = '<h2>Title</h2><p>The cat sat on the mat.</p><p>It was <em>warm</em>, and &lt;quiet&gt; &quot;outside&quot; &#39;then&#39;.</p>'
/** A table as the editor stores it (docs/features/tables.md), and versions of it. */
const TABLE = '<table><tbody><tr><th><p>name</p></th><th><p>kind</p></th></tr><tr><td><p>apple</p></td><td><p>fruit</p></td></tr><tr><td><p>carrot</p><p>long</p></td><td><p>root | tuber</p></td></tr></tbody></table>'
const TABLE_EDITED = TABLE.replace('<p>fruit</p>', '<p>tree fruit</p>')
const TABLE_ROW_ADDED = TABLE.replace('</tbody>', '<tr><td><p>pear</p></td><td><p>fruit</p></td></tr></tbody>')
const TABLE_ROW_REMOVED = TABLE.replace('<tr><td><p>apple</p></td><td><p>fruit</p></td></tr>', '')
const TABLE_COLUMN_ADDED = '<table><tbody><tr><th><p>name</p></th><th><p>kind</p></th><th><p>color</p></th></tr><tr><td><p>apple</p></td><td><p>fruit</p></td><td><p>red</p></td></tr></tbody></table>'
const ROWS_PENDING = '<table><tbody><tr><td><p>keep</p></td></tr><tr data-diff-row="delete" data-diff-id="d1"><td><p><del class="diff-deletion" data-diff-id="d1">old</del></p></td></tr><tr data-diff-row="insert" data-diff-id="d1"><td><p><ins class="diff-addition" data-diff-id="d1">new</ins></p></td></tr></tbody></table>'
const DIFFED = '<p>before <ins class="diff-addition" data-diff-id="diff-a">added</ins> after</p><p><del class="diff-deletion" data-diff-id="diff-b">gone</del>kept text</p><p><ins class="diff-addition" data-diff-id="diff-c">whole new paragraph</ins></p><ul><li><ins class="diff-addition" data-diff-id="diff-d">new item</ins></li></ul><p>old <del class="diff-deletion" data-diff-id="diff-e">word</del><ins data-diff-id="diff-e" class="diff-addition">term</ins> here</p><p><ins class="diff-addition" data-diff-id="diff-f">X </ins>A<ins class="diff-addition" data-diff-id="diff-f"> Y</ins></p>'
const paras = (changed: boolean) => Array.from({ length: 40 }, (_, i) => `<p>Paragraph ${i} ${i === 20 && changed ? 'CHANGED' : 'same'} text that goes on for a while to make tokens.</p>`).join('')

interface Case { input: unknown[]; output: unknown }
interface Module { module: string; cases: Record<string, Case[]> }


/** A character card: fields as list entries under each heading. */
const CARD = '<h1>人物卡</h1><p>适用范围：第1–20章</p><h2>林霜</h2><ul><li><p>身份：港务局引航员，三级。</p></li><li><p>资质：甲等。</p></li></ul><h2>沈月</h2><ul>\n<li><p>身份：港务局局长。</p><ul><li>嵌套</li></ul></li>\n</ul>'

const run = <A extends unknown[]>(fn: (...a: A) => unknown, inputs: A[], post: (out: unknown) => unknown = o => o): Case[] =>
  // `undefined` would vanish from the JSON; Python's None is JSON null.
  inputs.map(input => ({ input, output: post(fn(...input)) ?? null }))

const EDIT = (search: string, replace: string, chapter?: string) =>
  `<edit${chapter ? ` chapter="${chapter}"` : ''}>\n<<<<<<< SEARCH\n${search}\n=======\n${replace}\n>>>>>>> REPLACE\n</edit>`
const RESPONSES: string[] = [
  'Just chat, no tags.\n<doc_status>unchanged</doc_status>',
  `Sure.\n<canvas>\n<h1>T</h1><p>a</p>\n</canvas>\n<doc_status>updated</doc_status>`,
  `Rewriting 3.\n<canvas chapter="3"><p>three</p></canvas>\nDone.\n<doc_status>updated</doc_status>`,
  `New chapter.\n<canvas new_chapter="第二章 进城"><p>进城</p></canvas>`,
  `<canvas><p>cut off`,
  `Edit.\n${EDIT('<p>a</p>', '<p>b</p>')}\nAnd more.\n<doc_status>updated</doc_status>`,
  `${EDIT('<p>a</p>', '<p>b</p>', '2')}${EDIT('<p>c</p>', '', '2')}`,
  `<selection_replace>new words</selection_replace>\n${EDIT('<p>x</p>', '<p>y</p>')}`,
  `${EDIT('<p>x</p>', '<p>y</p>')}\n<selection_replace>sel</selection_replace>`,
  `<canvas><p>active</p></canvas>\n${EDIT('<p>o</p>', '<p>p</p>', '1')}`,
  `<canvas><p>active</p></canvas>\n${EDIT('<p>o</p>', '<p>p</p>')}`,
  `<selection_replace>sel</selection_replace><canvas><p>stray</p></canvas>`,
  `<canvas><p>one</p></canvas><canvas chapter="4"><p>four</p></canvas><canvas new_chapter="五"><p>五</p></canvas>`,
  'chat <<<<<<< SEARCH\nunterminated',
  '<<<<<<< SEARCH\n<p>bare</p>\n=======\n<p>markers</p>\n>>>>>>> REPLACE',
  '<edit>\n<<<<<<< SEARCH\n<p>a</p>\n=======\n<p>b</p>\n</edit>\n<edit>\n<<<<<<< SEARCH\n<p>c</p>\n=======\n<p>d</p>\n</edit>',
  '<<<<<<< SEARCH\n<p>a</p>\n=======\n<p>b</p>\n<<<<<<< SEARCH\n<p>c</p>\n=======\n<p>d</p>\n>>>>>>> REPLACE',
  '<<<<<<< SEARCH\n<p>a</p>\n=======\n<p>half',
  '<<<<<<< SEARCH\n   \n=======\n<p>blank search</p>\n>>>>>>> REPLACE',
  'Canvas fenced.\n<canvas>\n```html\n<p>fenced</p>\n```\n</canvas>',
  '<CANVAS data-x="1"><p>caps</p></CANVAS >',
  '我已经把第二章改好了。\n<doc_status>unchanged</doc_status>',
  '你已经把第二章改好了。\n<doc_status>unchanged</doc_status>',
  "I've updated the paragraph.\n<doc_status>unchanged</doc_status>",
  'Here is the text.\n<doc_status>updated</doc_status>',
  'No declaration here.',
  '<edit>broken',
  '',
  'Streaming…\n<doc_sta',
  'Streaming…\n<doc_status>upd',
  'Streaming…\n<doc_status>updated</doc_st',
  'Prose with < less-than and <b>tag</b> end'
]

const MODULES: Module[] = [
  {
    module: 'text',
    cases: {
      chapter_attribute: run(chapterAttribute, [['<canvas chapter="3">'], ["<edit chapter='第二章'>"], ['<canvas new_chapter="x">'], ['<canvas>'], ['<canvas chapter="  ">'], ['<canvas CHAPTER = "4" >']]),
      new_chapter_attribute: run(newChapterAttribute, [['<canvas new_chapter="第二章 进城">'], ["<canvas new_chapter=' 尾声 '>"], ['<canvas new_chapter="">'], ['<canvas chapter="3">']]),
      strip_doc_status: run(stripDocStatus, RESPONSES.map(r => [r] as [string])),
      is_blank_content: run(isBlankContent, [[''], ['<p></p>'], ['<p>&nbsp; </p>'], ['<p>x</p>'], ['<p><img src="a"></p>'], ['<h1></h1><p>\n</p>']])
    }
  },
  {
    module: 'paragraphs',
    cases: {
      block_text: run(blockText, [['<p>a&nbsp;b<br>c</p>'], ['<ul><li>x</li><li>y &amp; z</li></ul>'], ['<p>  tail \t\n</p>'], ['plain'],
        [TABLE], ['<table><tr><td>a</td><th>b</th></tr><tr><td></td><td>c<br>d</td></tr></table>'], ['<table></table>']]),
      table_text: run(tableText, [[TABLE], [TABLE_COLUMN_ADDED], ['<table><tbody><tr><th>x</th><td>y</td></tr></tbody></table>']]),
      pipe_table_html: run(pipeTableHtml, [['| a | b |\n| --- | :---: |\n| 1 | 2 \\| x |\n| 3 |'], ['| a | b |\n| c | d |'], ['| only one |'], ['a | b\nc | d'], ['| a |\n\n| b |']]),
      chapter_paragraphs: run(chapterParagraphs, [[CHAPTER], [ENGLISH], ['<p>{{IMAGE_PLACEHOLDER_3}}</p>'], ['<h1>标题</h1><p>一。</p><p></p><p><img src="x"></p><ul><li>a</li><li>b</li></ul>loose'], [DIFFED], [`<p>x</p>${TABLE}`]]),
      chapter_chars: run(chapterChars, [[CHAPTER], [ENGLISH], ['']]),
      paragraph_blocks: run(paragraphBlocks, [[CARD], ['<ol><li>a</li>x<li>b</li></ol><p>c</p>'], ['<ul></ul>']])
    }
  },
  {
    module: 'diff',
    cases: {
      diff_html: run(diffHtml, [
        ['<p>Hello</p>', '<p>Hello</p>'], ['<p>Hello</p>', '<p>Hello world</p>'], ['<p>Hello world</p>', '<p>Hello</p>'],
        ['<p>foo bar</p>', '<p>foo baz</p>'], ['', '<p>Hello</p>'], ['<p>Hello</p>', ''], ['', ''], ['<p>old</p>', '<p>new</p>'],
        ['<p>a b</p>', '<p>a  b</p>'], ['<p>你好世界</p>', '<p>你好中国</p>'], ['<p>AAA BBB CCC</p>', '<p>AAA ZZZ CCC</p>'],
        ['<p>one</p><p>two</p><p>three</p>', '<p>one</p><p>TWO</p><p>three</p>'], ['<p>one</p><p>two</p>', '<p>one</p><p>new</p><p>two</p>'],
        ['<p>one</p><p>two</p><p>three</p>', '<p>one</p><p>three</p>'], [paras(false), paras(true)],
        // An <img> is marked like a word: placed (an image copied from another chapter), removed, moved (2026-10-18).
        ['<p>one</p>', '<p>one</p><p><img src="https://p/1.jpg"></p><p>two</p>'], ['<p>a <img src="x"> b</p>', '<p>a b</p>'],
        ['<p><img src="x"></p><p>t</p>', '<p>t</p><p><img src="x" alt="m"></p>'],
        [CHAPTER, CHAPTER.replace('风从巷口灌进来', '雨从檐角落下来').replace('<li>一</li>', '<li>壹</li>')],
        ['<h1>T</h1><p>x</p>', '<h2>T</h2><p>x</p>'], ['<p>a</p>', '<p>a</p><ul><li>b</li></ul>'],
        // Tables diff by row (diffTable): a cell edited, rows added and removed, a column added, the table added or removed whole.
        [TABLE, TABLE_EDITED], [TABLE, TABLE_ROW_ADDED], [TABLE, TABLE_ROW_REMOVED], [TABLE, TABLE_COLUMN_ADDED],
        ['<p>a</p>', `<p>a</p>${TABLE}`], [`<p>a</p>${TABLE}<p>b</p>`, '<p>a</p><p>b</p>'], [`<p>x</p>${TABLE}`, `<p>y</p>${TABLE_EDITED}`],
        [TABLE, '<table><tr><th>name</th><th>kind</th></tr><tr><td>apple</td><td>fruit</td></tr></table>'],
        [TABLE, '<table><caption>c</caption><tr><td>x</td></tr></table>'],
        // Rows of two widths, or a row change beside a rowspan: the old table removed and the new one added.
        ['<table><tr><td rowspan="2">a</td><td>b</td></tr><tr><td>c</td></tr></table>', '<table><tr><td rowspan="2">a</td><td>b</td></tr><tr><td>c</td></tr><tr><td>d</td><td>e</td></tr></table>'],
        ['<table><tr><td colspan="2">a</td></tr><tr><td>b</td><td>c</td></tr></table>', '<table><tr><td colspan="2">a</td></tr><tr><td>b</td><td>z</td></tr></table>']
      ], o => normalizeDiffIds(o as string)),
      strip_diff_markup: run(stripDiffMarkup, [[DIFFED], ['<p>plain</p>'], [''], ['<p><ins>not a diff</ins> <del>either</del></p>'],
        ['<p><ins class="diff-addition">pasted, no id</ins> <del class="diff-deletion">kept</del></p>'],
        ['<p><ins class="diff-addition" data-diff-id="d1">real</ins><del class="diff-deletion" data-diff-id="d2">gone</del></p>'],
        [ROWS_PENDING], [ROWS_PENDING.replace(/<tr><td><p>keep<\/p><\/td><\/tr>|<tr data-diff-row="insert"[\s\S]*?<\/tr>/g, '')]])
    }
  },
  {
    module: 'diff_resolution',
    cases: {
      resolve_diff_markup_in_html: run(resolveDiffMarkupInHtml, [[DIFFED, 'accept'], [DIFFED, 'reject'], ['<p>plain</p>', 'accept'],
        ['<blockquote><p><ins class="diff-addition" data-diff-id="d">q</ins></p></blockquote><p>after</p>', 'reject'],
        ['<ul><li><p><del class="diff-deletion" data-diff-id="d">gone</del></p></li></ul>', 'accept'],
        [ROWS_PENDING, 'accept'], [ROWS_PENDING, 'reject'], [ROWS_PENDING.replace('<tr><td><p>keep</p></td></tr>', ''), 'accept']])
    }
  },
  {
    module: 'context_ledger',
    cases: {
      hash_content: run(hashContent, [[''], ['abc'], [CHAPTER], ['😀 emoji'], ['x'.repeat(5000)]])
    }
  },
  {
    module: 'protocol_choice',
    cases: {
      resolve_document_protocol: run(resolveDocumentProtocol, [['grok', undefined], ['grok', 'tools'], ['ollama', 'auto' as DocumentProtocol], ['runpod', 'markup'], ['openai', undefined], ['gemini', 'auto' as DocumentProtocol], ['weird', undefined], ['moonshot', undefined], ['fireworks', undefined]])
    }
  },
  {
    module: 'title_sync',
    cases: {
      leading_h1_text: run(leadingH1Text, [['<h1>第一章 启程</h1><p>x</p>'], ['  <h1 class="t">A &amp; <em>B</em><del>gone</del></h1>'], ['<p>no heading</p><h1>late</h1>'], ['<h1>   </h1>'], ['<h1>unclosed'], ['']]),
      reviewed_h1_text: run(reviewedH1Text, [
        ['<h1>Plain</h1><p>x</p>'],
        ['<h1><ins class="diff-addition" data-diff-id="a">New</ins></h1><p>x</p>'],
        ['<h1><del class="diff-deletion" data-diff-id="b">Old</del><ins class="diff-addition" data-diff-id="c">New</ins></h1>'],
        ['<h1><ins class="diff-addition" data-diff-id="a">Added</ins></h1><h1>The Storm</h1><p>x</p>'],
        ['<h1>Keep <ins class="diff-addition" data-diff-id="a">more</ins>words</h1>'],
        ['<h1>   </h1><h1>Second</h1>'],
        ['<h1><ins class="diff-addition" data-diff-id="a">New</ins></h1><p><ins class="diff-addition" data-diff-id="b">An epigraph.</ins></p><h1>Old</h1><p>x</p>'],
        ['<p><ins class="diff-addition" data-diff-id="a">Inserted.</ins></p><p>Kept.</p><h1>Late</h1>'],
        ['<p><ins class="diff-addition" data-diff-id="a"><img src="data:image/png;base64,AA"></ins></p><H1>Upper</H1>'],
        ['<h1><ins>Plain styling</ins></h1>'],
        ['<h1><ins></ins></h1><h1>Second</h1>'],
        ['<p><ins class="diff-addition" data-diff-id="a">Added</ins>&nbsp;</p><h1>After a spaced insert</h1>'],
        [`<p><ins class="diff-addition" data-diff-id="i"><img src="data:image/png;base64,${'A'.repeat(6000)}"></ins></p><h1>Below a big picture</h1>`],
        ['<p><ins>Typed underline.</ins></p><h1>Later</h1>'],
        ['<p>none</p>'],
        ['']
      ]),
      title_following_heading: run(titleFollowingHeading, [
        ['<p>x</p>', '<h1><ins data-diff-id="p">New</ins></h1><p>x</p>', 'Old title'],
        ['<h1><ins data-diff-id="p">New</ins></h1><p>x</p>', '<h1>New</h1><p>x</p>', 'Old title'],
        ['<h1><ins data-diff-id="p">New</ins></h1><p><ins data-diff-id="p">Epigraph.</ins></p><h1>Old</h1>', '<h1>Old</h1>', 'Old'],
        ['<h1><ins data-diff-id="p">New</ins></h1><p><ins data-diff-id="p">Epigraph.</ins></p><h1>Old</h1>', '<h1>New</h1><p>Epigraph.</p><h1>Old</h1>', 'Old'],
        ['<h1>New</h1><p>x</p>', '<h1><del data-diff-id="p">Old</del><ins data-diff-id="p">New</ins></h1><p>x</p>', 'New'],
        ['<h1>Same</h1><p>x</p>', '<h1>Same</h1><p>y</p>', 'A different title'],
        ['<h1>Gone</h1>', '<p>no heading</p>', 'Gone'],
        ['<h1>A</h1>', '<h1>B</h1>', 'B']
      ]),
      heading_under_review: run(headingUnderReview, [
        ['<h1><ins data-diff-id="p">New</ins></h1><p>x</p>'], ['<h1><del data-diff-id="p">Old</del><ins data-diff-id="p">New</ins></h1>'], ['<h1>Plain</h1><p><ins data-diff-id="p">y</ins></p>'], ['<p>none</p>'],
        ['<h1>Same <ins class="diff-addition" data-diff-id="a"></ins>text</h1>'], ['<h1 data-diff-id="x">Marked</h1>'], ['<h1>Text <ins>underlined</ins> <del>struck</del></h1>'],
        ['<del class="diff-deletion" data-diff-id="r">Old</del><h1 style="text-align: center"><ins class="diff-addition" data-diff-id="r">New</ins></h1><p>x</p>'],
        ['<del class="diff-deletion" data-diff-id="d">First paragraph, deleted.</del><p>Second paragraph.</p>'],
        [`<p><ins class="diff-addition" data-diff-id="i"><img src="data:image/png;base64,${'A'.repeat(6000)}"></ins></p><h1>Below a big picture</h1>`]
      ]),
      content_with_renamed_heading: run(contentWithRenamedHeading, [['<h1>Old</h1><p>x</p>', 'New & <Better>'], ['<h1>Same</h1>', 'Same'], ['<p>none</p>', 'T'], ['<h1>Old</h1>', '   '], ['<h1><ins class="diff-addition" data-diff-id="d">Old</ins></h1>', 'New'], ['<h1>Old $& $1</h1>', 'N$&'], ['\n  <h1 id="h">Old</h1><h1>Old</h1>', 'New'], ['<h1></h1><p>body</p>', 'Filled'], ['<h1>Old</h1><p>x</p>', 'Price $& and $1 and $$']])
    }
  },
  {
    module: 'stream_handlers',
    cases: {
      constants: run(() => ({ ASSISTANT_PLACEHOLDER, INTERRUPTED_NOTICE, RECONNECT_FAILED_NOTICE }), [[]]),
      split_streaming_response: run(splitStreamingResponse, [...RESPONSES, 'Hi <canv', 'Lead\n<canvas chapter="2">partial', '<selection_replace>half', 'a\n<edit>\n<<<<<<< SEARCH\nx'].map(r => [r] as [string]))
    }
  },
  {
    module: 'reasoning_effort',
    cases: {
      supported_reasoning_efforts: run(supportedReasoningEfforts, [
        ['grok', 'grok-4.20-0309-reasoning'], ['grok', 'grok-4.7'], ['grok', 'grok-4.5'], ['grok', 'grok-3-mini'], ['grok', 'grok-3'],
        ['moonshot', 'kimi-k3'], ['moonshot', 'kimi-k2.6'], ['moonshot', 'kimi-k2.7-code'],
        ['fireworks', 'accounts/fireworks/models/glm-5p3-flash'], ['fireworks', 'accounts/example/deployments/abc123'],
        ['ollama', 'muse-glimmer-1.5-30b'], ['runpod', 'muse-glimmer-1.5-30b'],
        ...['gpt-5', 'gpt-5-mini', 'gpt-5-2025-08-07', 'gpt-5-codex', 'gpt-5.1', 'gpt-5.1-codex', 'gpt-5.10', 'gpt-5.2', 'gpt-5.6-luna', 'gpt-6.1-sol', 'o3', 'o4-mini', 'gpt-4o', 'gpt-4.1'].map(m => ['openai', m] as [string, string]), ['gemini', 'gemini-2.5-flash'], ['gemini', 'gemini-1.5-pro'], ['gemini', 'gemini-3.8-flash'], ['gemini', 'gemini-3.1-pro-preview'], ['gemini', 'gemini-flash-latest'], ['gemini', 'gemini-10-flash'], ['gemini', 'gemma-4-31b-it'], ['ollama', 'x'], ['nope', 'y'],
        ...['claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-opus-5', 'claude-fable-5-1', 'claude-opus-4-8', 'claude-opus-4-7', 'claude-opus-4-6',
          'claude-sonnet-4-6', 'claude-opus-4-5-20251101', 'claude-haiku-4-5-20251001', 'claude-3-7-sonnet-latest', 'claude-3-5-sonnet'].map(m => ['anthropic', m] as [string, string])
      ])
    }
  }
]

/**
 * Fixtures whose TypeScript is gone (backend_authority.md phase 4, 2026-10-17):
 * the agent loop lives only in Python now, so wc_agent / wc_text are the
 * specification for these modules. Their fixtures stay as golden files that
 * scripts/test_parity.py checks; an intended change to the Python rewrites
 * them with `python3 scripts/test_parity.py --rewrite-python-owned`.
 *
 * The last five hold the server-only functions of modules whose other
 * functions the tab still runs (2026-12-03): the ledger planner, the
 * reasoning request fields, the paragraph edit operations, the completion
 * warnings and the loop's notes, and the markup parsing, edit matching and
 * reply checks of text (text_server). Their TypeScript went; the functions
 * the tab runs stay above, in `<module>.json`. A golden file's "module" is
 * its file name, and test_parity.py's FUNCTIONS is keyed by it.
 */
const PYTHON_OWNED = ['freshness', 'policy', 'chapters', 'invocations', 'reminders', 'run_compaction',
  'llm_context', 'pending_changes', 'image_preservation', 'polish', 'chapter_index', 'dynamic_context', 'context_selection', 'context_window', 'provider_profile', 'tool_call_stream', 'edit_hints', 'plan', 'conversation_summary', 'turn_transcripts', 'text_replace', 'web_text', 'retry_policy', 'system_prompt', 'document_tools', 'attachments',
  'context_ledger_server', 'reasoning_effort_server', 'paragraphs_server', 'run_notes', 'text_server']

describe('python-owned fixtures', () => {
  for (const module of PYTHON_OWNED) {
    it(`${module}: the golden file is present`, () => {
      expect(existsSync(resolve(FIXTURES, `${module}.json`))).toBe(true)
      expect(MODULES.some(m => m.module === module)).toBe(false)
    })
  }
})

describe('parity fixtures', () => {
  for (const mod of MODULES) {
    it(`${mod.module}: the committed fixtures equal the TypeScript output`, () => {
      const path = resolve(FIXTURES, `${mod.module}.json`)
      const json = JSON.stringify(mod, null, 1) + '\n'
      if (WRITE) {
        mkdirSync(FIXTURES, { recursive: true })
        writeFileSync(path, json)
        return
      }
      expect(existsSync(path), `${path} missing — run: npm run parity:fixtures`).toBe(true)
      // Both sides through JSON: an `undefined` input is null in the file.
      expect(JSON.parse(readFileSync(path, 'utf8'))).toEqual(JSON.parse(json))
    })
  }
})
