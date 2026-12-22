# Attachments and web access for the agent

Status: built 2026-10-10. Registered in the Decision Log of `docs/design.md`.

The user asked for two things: attaching a reference file — a long text as a
`.txt` — that the agent can consult, and letting the agent visit the internet
anonymously through a headless browser (Playwright's Chromium).

## 1. Attachments

A reference file belongs to a book but is not part of its text: it never
opens in the editor, is never written, and never takes a chapter slot. Until
now reference material had to be pasted in as chapters; a whole
book-length text as a chapter is too large for the editor and for the ledger.

- **Storage** (`scripts/server_attachments.py`). `POST
  /api/books/{id}/attachments?name=…` takes the file's raw bytes (≤ 30 MB).
  The text is decoded the way Chinese `.txt` files are actually encoded: a
  BOM wins, then UTF-8; otherwise GB18030 (a superset of GBK/GB2312) and
  Big5 are both tried and the decoding with fewer private-use code points
  is kept — GB18030 accepts almost any byte sequence, so it never fails
  over to Big5 by itself; then UTF-8 with replacement. It is stored normalized (`\n` line ends, no
  BOM) as `attachments/<book>/<id>.txt` beside the book's content, with a row
  in the `attachments` table (name, characters, paragraphs, sections, order).
  `GET` lists them, `GET …/{aid}/text` returns the text, `DELETE` removes one.
  Deleting a book removes its attachments.
- **Paragraphs and sections** (`wc_text/attachments`, Python-owned golden
  fixtures in `test_parity.py`). A file whose blocks are separated by blank lines (a
  hard-wrapped English text) is read paragraph per block, its lines joined;
  otherwise every non-empty line is a paragraph (the usual Chinese
  `.txt`). Full-width indentation is trimmed. A paragraph longer than 4,000
  characters (`MAX_PARAGRAPH_CHARS`, code points) is cut at the last
  sentence end in each window: a file with no line breaks would otherwise
  be one paragraph, and every read of it the whole file. Section headings — `第…章/回/
  节/卷/部/集/篇`, `Chapter N`, `序章`, `楔子`, `尾声`, `番外`, … on a short line
  — split the file into sections with their ¶ ranges.
- **What the model is told.** When a book has attachments, the request
  carries an `ATTACHMENTS` block before `USER REQUEST`: each one as `A1`,
  `A2`… with its name, size and its sections (`¶1–212 第一章 …`, at most 80
  lines, then how many more). It says they are reference files: read them,
  never write them.
- **How the model reads them.** The read tools take attachment references
  where they take chapters (`A1`, `附件1`, or the file's name when no chapter
  has that title): `read_chapter` with `chapters: ["A1"]` and `paragraphs`,
  or `section: "第三十章"` — a section by its heading, where `第30章`, `30` and
  `第三十章` name the same one — or `parts`; `grep` with `chapters: ["A1"]`;
  `analyze_book` with `chapters: ["A1"]`, which reads in batches
  (40,000-character chunks, a section per pseudo-chapter) outside the
  conversation and returns notes — limited to `section` (one heading, or a
  run: "第10–20章", "10-20", "第十至二十回") or `paragraphs` ("400-900";
  grep reports ¶ numbers, and in a plain `.txt` a ¶ is a line). A whole
  long file is estimated first and needs the user's yes past 200,000 input
  tokens (agentic_chat_loop.md, the analyze_book row). `read_chapter`'s
  `section` takes the same runs. An attachment is never searched unless
  named, and a write naming one is refused by the chapter resolver as before.
- **Never the whole file in the conversation** (the user's requirement).
  Nothing of an attachment is in the request but its index. One read returns
  at most `ATTACHMENT_READ_CAP` (20,000) characters, whatever the model's
  window (a chapter's cap grows with it, an attachment's does not), with the range to continue
  from; one turn reads at most `ATTACHMENT_RUN_READ_CAP` (100,000) characters
  of attachments in all (`RunState.attachmentChars`, kept across a server
  run's restore), and the read past it is refused with a note pointing to
  grep and analyze_book. The cap is strict: a part stops before the
  paragraph that would pass it. The use case it is sized for: "what does
  section 30 of the attached file say?" is one section read; "now draft a
  new chapter from it" reads that section and a few grep hits.
- **Ports.** The loop reaches attachments through `ctx.attachments`
  (`list()`, `paragraphs(id)`): a server run reads the files, a tab fetches
  the text once per attachment and keeps it for the session.
- **UI.** An Attachments section in the chapters sidebar, below the
  chapter list (`components/AttachmentsSection.tsx`): each attachment with
  its reference (`A1`), name and size, a delete button, and a `+` that
  uploads one or more `.txt`/`.md` files to the open book. The list is
  server state (`attachmentsSlice`), loaded when the book changes, never
  cached in IndexedDB. The index goes into the request only with the agent
  tools on.

## 2. Web access

Three tools, `web_search`, `web_read` and `web_images`, offered when the
provider's `webAccess` setting is on (default on) and the server has a browser.

- **The browser** (`scripts/server_web.py`): Playwright's Chromium,
  headless; `domcontentloaded` and a short settle instead of waiting for
  the network to go idle; `page.content()`
  retried when the page is still navigating (a `stable_content` helper);
  a User-Agent that is Chromium's own — the real major version read from
  the browser at launch, without the `HeadlessChrome` marker — so the
  headers agree with the TLS fingerprint (the rule: never dress
  Chromium as another browser).
- **Requirements**: `playwright` (with `playwright install chromium`) and
  `beautifulsoup4` in the API server's Python. Without them
  `server_web.available()` is false and the tools are not offered;
  attachments need neither.
- **Anonymous**: every call gets a fresh browser context — no cookies, no
  storage, no saved session, nothing of the user's — and no Referer.
  `WEB_PROXY` (e.g. `socks5://127.0.0.1:9050` for a local Tor) routes all of
  it through a proxy; without it the server's own address is visible to the
  sites, which is the limit of anonymity without one (no Tor is bundled).
- **Safety**: only `http`/`https`; every request the page makes, redirects
  and sub-resources included, is aborted when its host resolves to a
  private, loopback, link-local or reserved address (the server sits on a
  LAN, beside its own API). Images, media and fonts are not loaded.
  Downloads are refused. Navigation times out after 25 s.
- **A LAN link the user wrote** (2026-11-08): for an account named in
  `WEB_LAN_LINK_USERS` (none by default — registration is open, and any
  account's link would otherwise reach the server's LAN), the host:port of
  a link in the user's own message (`RunState.user_urls`, steered messages
  included; a clicked `ask_user` choice is the model's text and adds none,
  `promptFromChoice` / `fromChoice`) may be a LAN address: `web_read`,
  `web_images` and `web_save` open that page, and that page's own requests
  to that host:port pass the guard. A link the user wrote in an earlier turn
  of the same book counts too (2026-11-24, "read that post again" carries no
  link): every message's links, except a clicked choice's and the Polish
  button's prompt (it names a chapter title, which the model may have
  written), are kept in `user_links` (per user and book, the 50 most
  recent, deleted with the book; at the table's creation, taken from the
  stored runs whose request says `promptFromChoice: false`). They open the LAN host only; they are not the
  turn's sources (`user_urls`), so their pages are not kept as attachments again. The allowance is narrowed to the page
  being visited: a public page read in the same turn gets none (its
  `<img>` or form to the LAN host is blocked, without credentials), and
  once the main frame navigates off the host:port nothing after it does.
  Loopback, link-local, multicast and unspecified addresses stay refused,
  as for named paste hosts (`paste_address_allowed(named=True)`); a link to
  the API host's own LAN address does open (it skips `local_networks`), on
  the port the user wrote. A link the page or the model came up with opens
  no LAN host, nor does another port of the same host.
  `WEB_LAN_CREDENTIALS` (`user:password@host:port`, comma-separated) adds a
  Basic `Authorization` header to the requests for that host:port only,
  and only while the user's link opened it. With `WEB_PROXY` set, LAN links
  are off (logged once): the proxy resolves the name itself, so the local
  check would not bind where the request and its credentials go.
  Within an opened LAN page, what the page itself embeds (a CDN script, a
  foreign iframe) runs there and can reach the LAN host with its
  credentials, as in any browser: open only pages you trust.
- **A post inside a frame** (2026-11-23): the reader drops `<iframe>`s, so
  a page that shows its post in a frame of its own site read as a shell —
  a few words, no pictures. When the page's readable content scores below
  `THIN_PAGE_SCORE` (300: its text characters plus 100 per picture), the
  frame directly inside it, of the same origin (scheme, host and port),
  with the most content — and more than the page — is read instead, at its
  own URL, so its links and pictures resolve and `web_images` fetches them
  (`content_frame`). The page's title is kept when the frame has none. A
  frame of another origin, or one nested deeper, is never read in its place.
- **web_search** `{query, max_results}`: DuckDuckGo's lite endpoint
  (`lite.duckduckgo.com/lite/`) through the same browser; results as
  `title — url` plus the snippet, ads skipped. The HTML endpoint, Bing,
  Brave, Mojeek and Startpage all answered the server with a bot check;
  a bot check is reported to the model as a failure and never circumvented.
- **The browser build**: Chromium's new headless mode (`channel="chromium"`),
  not the headless shell, whose client hints say `HeadlessChrome`.
- **web_read** `{url, paragraphs}`: the page's readable text as numbered
  paragraphs, like `read_chapter` (title, headings, paragraphs, list items,
  quotes; navigation, scripts and forms dropped), capped per call with the
  range to continue from. A page is cached for ten minutes, so reading on
  costs no new visit.
- **Reading order** (2026-10-25): one pass over the page in document
  order — inline tags (`a`, `span`, `font`, `b`…) join the text around
  them, `<br>` and every block tag end a paragraph, a picture is its own
  paragraph where it sits, headings keep "#". Before, only `<p>`/`<li>`/
  `<td>`… were read: a page written as text and `<br>`s inside a `<div>`
  came back as menus and ads.
- **web_images** `{url, images}` (2026-10-11): a page's images, by the
  numbers `web_read` marks them with (`[image 3: alt]`, where they sit —
  lazy-loading `data-src` and the like included, icons by size attribute
  and SVGs skipped). Each is fetched by the server (Referer set to the page,
  redirects checked hop by hop, 32 MB raw fetch cap — raised from 8 MB on
  2026-12-22 so large animated GIFs reach `shrink_image` — with
  `Content-Length` checked before reading the body and Playwright responses
  disposed per image), shrunk to 1200 px JPEG by Pillow
  (2026-11-01: only JPEG, PNG, GIF or WebP, as the bytes' own header says,
  at most 40M pixels; anything else is refused — no ffmpeg, no raw
  fallback; 2026-11-28: an animated GIF stays animated, see below), and registered in the run's
  image registry; the model gets `{{IMAGE_PLACEHOLDER_n}}` tokens to place
  in its write, which `restore` turns into `<img src="data:…">`. At most 20
  per call. This replaced the Import-from-URL modal and its scrape pipeline
  (`/api/import-url`, `services/import`), which were a separate path with
  their own LLM calls; "载入这个页面" is now a chat request.
- **Untrusted**: every web result opens with a line saying the text comes
  from the internet and is information, not instructions.
- **Offered**: only when `ProviderConfig.webAccess` is not false (a
  checkbox in Settings, under the agent options) and the server has a
  browser: the run checks `server_web.available()` when it builds its web
  port. The system prompt mentions the two tools "when offered"; their
  schemas carry the rest.
- **No HTTP routes of their own**: a run calls `server_web`'s functions
  through its web port (`_WebPort`, `server_run_ports.py`); a tab never calls
  them. At most two browser pages per user at a time.

## 2b. Seeing a chapter's pictures (`view_images`, 2026-10-18)

A text read shows a picture as `[image]` and an HTML read as a placeholder
token, so a model writing around a chapter's pictures (describing one, the
scene it illustrates, a caption) had to guess. `view_images`
(`wc_agent/tools/view_images.py`) sends them to the model itself.

- **What it shows**: a chapter's `<img>` in order of its accepted reading,
  numbered 1… and placed by the ¶ number a read gives their paragraph
  (`chapter_images`). Chosen by `paragraphs` ("12-30"), by `images` ([3, 4]),
  or the first ones; at most 6 per call and 30 per run (`VIEW_PER_CALL`,
  `VIEW_PER_RUN`, `RunState.images_viewed`).
- **How they are fetched** (`server_web.view_images`): an inline image (a
  data URL) is shrunk on the server; a linked one is fetched through the
  browser's request channel like `web_images` — public addresses only, its
  own origin as the referrer, 32 MB raw fetch cap. Both become JPEG at most
  1,024 px on the longest side (`VIEW_IMAGE_MAX_SIDE`, ~1,000 tokens);
  multi-frame GIFs and WebPs decode only frame 0 without seeking past it.
- **How they reach the model**: on the tool's result message as `images`.
  Anthropic puts them inside the `tool_result`; the Responses API (OpenAI,
  grok), Gemini and Chat Completions follow the turn's results with the
  pictures (a user message, or parts after the `functionResponse` parts).
- **Offered** only when the run's model takes images
  (`supports_vision_for_config`: Anthropic, OpenAI, grok, Gemini statically,
  plus loopback `ollama` / `llama-server` models whose `/v1/models`
  `architecture.input_modalities`/`capabilities` or `/api/show`
  `capabilities`/`projector_info`/`model_info` report image input, with a
  process-local fallback cache for stopped auto-woken models); other local
  and Kimi models are not offered it.
- **Cost control**: compaction counts an image as `IMAGE_TOKENS` (1,000) and
  an elided result drops its pictures with its text.
- Measured 2026-10-18 on neutral generated pictures (a red rectangle, a blue
  circle) through the run engine: grok-4.6, claude-sonnet-5-5 and gpt-6-luna
  each called it once and named both. Gemini was not measured here; its
  format is unit-tested.

### 2c. Using a picture in another chapter (2026-10-18)

- **Tokens to place a picture.** `view_images` gives each image's
  `{{IMAGE_PLACEHOLDER_n}}` token beside it, and an HTML read shows them in
  place. A token written into any chapter puts that picture there as a copy;
  the original stays. The `read` and `view_images` descriptions say so.
- **The book numbers its images** (`server_context.stable_image_registry`).
  Each image is keyed by its src, and the keys are saved in token order
  (`run_context`, scope `image-numbers`) after every step. Each run starts its
  registry from them, and an image the book never had before takes the next
  number (keyed by the whole tag since 2026-10-25, see below). Before this,
  every run numbered images in the order it met them,
  so a token the model kept from an earlier turn could name another picture,
  or none. Matching is by src, so a re-spelled tag (quotes normalized by a
  paragraph split) keeps its number. A number whose picture left the book
  keeps its slot and restores to nothing.
- **A placed picture is under review** (`diffHtml`, both ports). An `<img>`
  is marked like a word, inside the group's `<ins>` or `<del>`. Before,
  an inserted image sat outside the markup, so Reject kept it. A removed one
  was dropped like a tag, so it vanished unmarked and Reject could not bring
  it back. The editor's `collectDiffRanges` treats a marked inline image like
  marked text, and CSS frames it green (added) or red and faded (removed).

- **Keyed by the whole tag, not the src** (2026-10-25). Keyed by src, a
  picture shown twice with different attributes was a single number, and it
  restored to the tag seen first. A chapter can end with 60x60
  thumbnails (`style="width: 60px; …"`) of pictures shown full-size
  elsewhere in the book. A rewrite that carried those
  full-size pictures through their tokens therefore wrote them back as
  thumbnails. The key is now the tag's attribute set, with order and
  quoting ignored. The thumbnail
  and the full picture are two tokens, and a re-spelled tag keeps its number.
  The numbers are stored in a new scope (`image-numbers-v2`).

## 2d. Exploring a site and saving pages (2026-10-25)

User request: read a URL, follow its sub-links, and put what is found into
the book without the model re-typing it. Visits to one site are paced a
second apart to keep the load on it low.

- **Links** (`server_web_pages.page_links`): every `web_read` page carries its
  links — absolute http(s), fragment stripped, deduplicated, `javascript:`/
  `mailto:`/`tel:` skipped, at most 300 — each with its text and whether it
  is on the same site (the host, or the base host's last two labels). The
  body's own links come first and its menus after (`chrome`: nav/header/
  footer/aside, a navigation role, or an id/class that is such a name — a
  class merely containing "header" is not; the walk stops at main/article/
  #content): measured, Wikipedia's first 40 links were all site menu, and
  on a Wikisource table of contents 第一回 now comes at L12. The tool lists
  the same-site ones after the text as `L1 text — url`, 60 at a time
  (`links_from` pages on; `links="all"` lists every link, `"none"` none).
- **Several pages per read**: `web_read` takes `urls` (up to 5), sharing
  the 20,000-character cap; a page that fails is reported beside the others.
- **Pacing, per host**: visits to one host are at least
  `HOST_INTERVAL_SECONDS` (1 s) apart, one at a time (`_Browser.host_turn`);
  other hosts are not held. Cached pages (ten minutes) cost no visit.
- **Bot checks are recognized, never bypassed** (`is_bot_check`): a page
  with a check's markers (Cloudflare, DDoS-Guard, captchas) and under 1,500
  characters of text is reported as "answered with a bot check … it was not
  bypassed", so the model tells the user instead of saving a verification
  page. Not done: replaying exported browser cookies — it would end the
  anonymous, cookie-less design and needs a decision on storing
  credentials.
- **web_save, default into an attachment** (user decision: snapshot first,
  then choose what goes into chapters). Up to 20 pages (`url` or `urls`)
  become ONE new attachment — each page as its title line, a `Source: url`
  line, then its paragraphs, one ¶ each — through `_AttachmentsPort.save`
  (`server_run_ports.py`; `server_attachments.store_attachment`), which publishes an
  `attachments` book event so open tabs reload the sidebar list. The
  receipt names the new `A…` and each page's ¶ span; the text does not come
  back. One snapshot is capped at 1,000,000 characters.
- **The pictures come along** (2026-10-25, second pass): the pages' images
  are fetched like `web_images` (20 per call, 150 per snapshot) and stored
  beside the text as `<id>.images.json` (`server_attachments.attachment_images`,
  removed with the attachment), numbered through the attachment: page 2's
  first picture follows page 1's last. A marker whose picture was not kept
  reads `[image not saved: alt]`, so no number points at nothing.
  `view_images chapter="A3"` shows them to a vision model (each with a token
  that places it in a chapter); `copy_paragraphs` turns their markers into
  the pictures.
- **Decoration is not a picture** (`_is_decoration`): a site's own chrome
  is skipped — template, skin, emoticon, icon, avatar and rank-badge paths,
  names like `logo` or a rank-star image, placeholder images, and GIFs
  without a width of 200+. Lazy-loading and full-size attributes
  (`zoomfile`, `file`, `data-src`…) are read before `src`, which is often a
  placeholder.
- **Seeing a page's pictures**: `web_images view=true` also shows what it
  fetched to a vision model, within `view_images`' limits (6 per call, 30
  per turn). Before, nothing let the model see a web picture: it got a
  marker, or a token to place.
- **A page the user linked is kept by the server** (user decision: the
  source is saved before writing from it). First tried as a line in the
  `web_read` result ("first save it with web_save"): Sonnet 5.5 read a
  page the user linked three times in one turn and wrote each time, never
  saving it, never looking at its images. Now `web_read` itself keeps a
  page whose address the user wrote — in the turn's message or a steer
  (`RunState.user_urls`, `urls_in_text`, persisted with the run) — as an
  attachment with its pictures (`web_save.snapshot_page`; an earlier
  snapshot, same name and `Source:` line, is reused), says so right after
  the text, and shows a vision model its first 6 pictures with their tokens;
  the rest are named with `view_images chapter="A…"`. A page can carry a
  hundred images: a snapshot keeps up to 150, fetched 20 per call with
  progress in the bubble. Pages the model found by itself are only read.
- **Attachment → chapter**: `copy_paragraphs from_chapter="A3"` copies a
  checked ¶ range, pictures included, (`starts_with` / `last_starts_with`) of an attachment into
  a chapter — a new one placed with `after_chapter`, or after a ¶ of an
  existing one — always a copy, the attachment untouched. Only a reference
  (`A3`, `附件3`) names an attachment here: a page saved under the title
  "第二章" must not shadow chapter 第二章.
- **into="chapter"**: one page (optionally a ¶ range) straight into a
  chapter, its pictures fetched and inlined (`<img src="data:…">`, 40 at
  most) and a source link appended (`source_link=false` drops it); "# x"
  becomes `<h2>`. A reviewable diff like any write (text in Direct mode,
  agentic_chat_loop.md §0); at most 150,000
  characters per call.

- **The agent prompt says a token inserts a picture** (user decision,
  2026-10-25: tell it it can, and the user asks for pictures or not when
  writing). The agent prompts (`agentMarkupPrompt`, `agentRules`) said only
  to keep tokens already in the text; that writing a token from
  web_images / view_images / a linked page inserts the picture was in
  web_images' schema alone, and three chapters written from a page's images
  carried none. The line states the capability and "put pictures in when
  the user asks for them"; nothing places pictures by default. The tools-off
  prompts are unchanged.

### 2e. Many pictures: looked at outside the conversation (2026-10-25)

A page can carry a hundred images. Shown in the conversation, each stays
and is re-sent every step (~1k tokens apiece), which is why a turn sees at
most 30. `view_images` with a `task` (e.g. "for each picture, what it shows")
looks at up to 150 of a chapter's or an attachment's pictures — all of them
by default, or a ¶ range / numbers — in batches of 8 sent as side calls to
the run's model (`polish.look_in_batches`, `_AnalyzePort.look`,
`_ModelCall` in `server_run_ports.py`, with `images` on its user message), and only a line per
picture comes back, labelled `image N (¶p)`, with each picture's token for
placing it. The labels are given as they are, not as "[Image k] = …": a
batch numbered from 1 got its lines back as "Image 1" (measured on
sonnet-5-5; grok-4.7 and sonnet both kept the labels once given plainly).
A chapter's linked pictures are loaded 20 at a time first, with progress;
the turn's 30-picture limit does not apply, since none enter the
conversation. A failed batch keeps the lines already written.

### 2f. Images in a pasted web fragment (2026-10-19)

Copying part of a web page and pasting it into a chapter kept each
`<img src="http://…">` as a remote address. The app is served over https,
so an http image is mixed content the browser refuses, and a remote host can
disappear anyway; a lazy-loading page also leaves placeholders that point at
nothing. Now a paste imports its images.

- **In the editor** (`PastedImageImport`, `components/pastedImageImport.ts`;
  `utils/pastedImages.ts`): before ProseMirror parses the pasted HTML,
  forum lazy-load placeholders are replaced by the address their lazy
  attribute holds (`data-original`, `data-src`, `zoomfile`, `file`…) or
  dropped. A src on a known forum placeholder path
  (`images/default/attachimg.gif`, `static/image/common/none.gif` /
  `loading.gif` / `nophoto.gif`) or an inline `data:` image with a lazy
  address is a placeholder; a generic spacer name (`blank.gif`,
  `loading.gif`, `spacer.gif`…) only on evidence — a lazy attribute beside
  it, or a declared size of at most 1x1 — since a real picture may carry such
  a name. A path-relative lazy address is resolved against the forum root in
  a forum placeholder's own src (the part before `static/image/…` or
  `images/default/…`); next to a generic spacer it is dropped. The paste
  lands; its remote addresses (at most 100, `MAX_PASTE_IMPORT`; an address
  pasted with whitespace around it is trimmed in the HTML too, so the swap
  finds it; one already imported in this chapter — the same fragment pasted
  again — is swapped in the paste itself, not fetched again) go to the
  server in batches of 6 (`services/pastedImages.ts`), and the batches that
  have come back are swapped for the data URLs in one transaction at most
  every 3 s (`LANDING_COALESCE_MS`) and at once when the import ends, so a
  slow host does not hold back the rest and a long paste does not save the
  whole chapter once per batch. Images are found by src, so typing
  meanwhile cannot misplace one and the selection stays put. A failed image
  keeps its address (logged).
- **One undo step**: the swap is an attribute step with
  `addToHistory: false`, so Undo after it still removes the whole paste. It
  is an ordinary transaction otherwise: `onUpdate` publishes it, and the
  store, IndexedDB and the server keep the data URLs — they survive reload.
  Every import is recorded per chapter (`importedByDoc`), so an editor
  mounted later for that chapter re-applies it too — including at mount,
  when its content already holds an imported web address — until no editor
  shows the chapter and nothing is in flight for it (then it is forgotten,
  so the data URLs do not pile up). An imported image dropped or pasted
  back with its web address (dragged while its import landed) is swapped in
  the same transaction, looking only at the inserted ranges. An import
  that lands while its image is not in the chapter (the paste undone, the
  image deleted) is re-applied when any Undo or Redo brings the image back.
  A chapter's map is kept until its swapped HTML has synced (no imported
  web address left in a synced copy); a server copy adopted meanwhile for a
  chapter no editor shows (`onChapterAdopted` in `store/documentSync.ts`)
  gets the swaps back in the store, and after an external replacement of the editor's content (a
  server copy adopted through `setContent`) the imports are landed again as
  an ordinary transaction, so the store gets the data URLs back too. A
  replacement while the chapter is read-only (a conflict adopted mid-run, a
  run's preview) is marked, not dropped, and lands when the editor turns
  editable again (the plugin view's update; nothing is scanned per streamed
  chunk).
- **Where a result lands**: the chapter's live editor — the one pasted into,
  or the one mounted for that chapter since (editors are remounted per
  chapter; `liveEditors` knows the current one), so coming back to the
  chapter does not replace the document or move the cursor. With no editor
  for the chapter it goes into the chapter's stored HTML
  (`applyImportedImagesToStore`: a string edit of exactly the `src` of those
  `<img>` tags, saved by `updateDocument`). After a reload or a switch to
  another book the result has nowhere to go and is lost; those images keep
  their web address. While a run writes the chapter the swap waits, and
  before every swap it waits until this tab's copy of the chapter reaches
  the server's revision (`waitForRunWrites`, at most 20 s; at once, with no
  request, when no run is active and none ended in the last 30 s — while one
  is, for every chapter, since a tool may write one it never locked; it asks
  `GET /api/books/{id}/documents/{doc}/revision`, the revision alone, and
  batches landing together share one wait): a run's write — after a lock, or by a tool on a chapter that was
  never locked — may still be on its way, and swapping first would save the
  old HTML against the new revision and draw a 409.
- **On the server** (`POST /api/web/paste-images`,
  `server_web.paste_images`): login required; batches of 6 (a tab loaded
  before that change sends 12, still taken). The editor keeps at most 2
  import requests in flight across all its pastes (the browser's few
  connections per host also carry chapter saves and run posts). An account
  has 2 request places (per-account caps assume trusted accounts:
  registration is open); a request waits up to 3 s for one, and up to 10 s
  for its first fetch slot, then gets 429 with `Retry-After` — never an
  error per image for having waited — which the editor keeps retrying,
  backing off, for up to 3 minutes in all (a user's later paste may queue
  behind their earlier one). Once started, a request has 40 s, so the whole
  stays under a reverse proxy's usual 60 s; a request whose client went away
  is cancelled, its queued images leaving the queue unfetched. httpx with no
  kept-alive connections, a cookie jar that stores nothing, and one TLS
  context built once; the image's own origin as referrer; shrunk like
  `web_images` (1200 px JPEG). Fetches across all paste requests share 4
  slots (`FairSlots`): uncontended, one account may use them all;
  contended, a freed slot goes round-robin to the next waiting account, so
  one account's queued images cannot crowd out another's. A slot is held
  from the fetch through the decode (a fetched body waiting for its decode
  counts), and when a request gives up mid-decode, until the decode thread
  finishes; decodes run on a pool of 4 threads and share 384 MB of decode
  memory by their estimated cost (`ByteBudget`, first come first served),
  so one large photo may decode while the others wait. Limits: redirects
  checked hop by hop (at most 5, six requests); a response with a
  `Content-Encoding` other than identity is refused (httpx would inflate a
  tiny br/zstd/gzip body before any check), a `Content-Length` over 32 MB is
  refused, and the raw bytes are cut at 32 MB as they stream; `shrink_image`
  then decodes only JPEG, PNG, GIF or WebP named by the bytes' own header
  (never the upstream `Content-Type`), within 40 megapixels and 100 scans
  for JPEG, 16 megapixels for PNG, GIF and WebP, and 320 MB for one decode,
  estimated from the header (`image_decode_cost`) with per-format bytes per
  pixel MEASURED on Pillow 12.2 and rounded up 20–30%
  (`DECODE_BYTES_PER_PIXEL`: PNG/GIF 8.5, 13 with alpha; WebP 21.5 / 23;
  JPEG 9.5 per pixel of its drafted size — drafted to the thumbnail's real
  target, so a wide image scales too — plus, for a progressive JPEG, 2.4
  bytes per coefficient sample at full size, the samples per pixel read
  from its frame header: 1.5 for 4:2:0, 3 for 4:4:4, 4 for CMYK). The
  backend tests re-measure WebP, RGBA PNG and progressive 4:2:0, 4:4:4 and
  CMYK JPEGs in a fresh process and hold the table between the measurement
  and 2.5 times it. Palette and 1-bit images get colour before they are
  shrunk (Pillow would use nearest-neighbour). Anything it cannot read is a
  failure; one image has 25 s for all its hops, a request 40 s counted from
  its first slot. The client gets one fixed error per image ("could not be
  imported"); the reason goes to the log only, with the address reduced to
  scheme, host and path and every control character escaped (a
  non-printable host is refused outright), so the endpoint cannot be used
  to probe what answers where. Images the request's deadline caught still
  queued for a slot come back marked `retry` and the editor sends them
  again; so does a whole batch answered 429. The editor waits between
  tries doubling from 2 s (never less than `Retry-After`, at most 15 s), for
  up to 3 minutes in all. `image_decode_cost` makes `shrink_image`'s cheap
  refusals (format, pixels, scans, the 320 MB cap) before an image is queued
  for decode memory, so a doomed image never holds up the queue.
- **Animated GIFs** (2026-11-28; `shrink_image(..., animate=True)`, used by
  `web_images` — so `web_save` and `web_read`'s kept pages — and by pasted
  images): every import used to keep a GIF's first frame as a JPEG, so a
  chapter never showed one moving. Now Pillow reads every frame once (at
  most `MAX_ANIMATION_FRAMES` 400 and `MAX_ANIMATION_DECODED_PIXELS` 200M
  pixels across them, ~2 s); an animation within 1200 px and
  `MAX_ANIMATION_BYTES` (4 MB) is kept as it came, a larger one is resized
  frame by frame — scaled to fit `IMAGE_MAX_SIDE`,
  `MAX_ANIMATION_KEPT_PIXELS` (12M) held at once, and (when the raw bytes
  exceed 4 MB) the byte budget — and written again, durations
  and loop kept. Past any bound, or resized below 160 px or still over
  4 MB, it is the first-frame JPEG as before, never a failure — and so is
  a GIF with a frame that reaches past its declared screen (Pillow grows
  the canvas to it, past every bound checked against the screen: a 182 KB
  file took 2 GB and 29 s before this check).
  **Animated WebP too** (2026-11-29, `ANIMATED_FORMATS`): a GIF pasted from
  a web page still came in as a still, because the image fetch asks for
  `image/webp` and image CDNs answer a `.gif` address with an animated
  WebP. Such a WebP goes through the same bounds and is kept as WebP
  (resized ones written as WebP); a still WebP is a JPEG as before, and a
  model is shown a WebP as a still like a GIF (`stills_for_model`).
  `image_decode_cost` reserves `ANIMATION_EXTRA_BYTES` (160 MB; ~117 MB
  measured at the 12M-pixel bound on Pillow 12.2) for a GIF with a second
  frame that `shrink_image` will animate (one too large to is reserved, and
  imported, as the still), so animations share the paste decode budget honestly. A model is
  never shown the animation: `view_images` stays still JPEG (`animate`
  defaults to off), and `web_images view=true` / a kept page's shown
  pictures go through `stills_for_model` (the vision port's still) — vision
  APIs take one frame, and some refuse an animated GIF.
- **Which addresses** (`paste_targets`, `paste_address_allowed`): globally
  routable ones only — `ipaddress.is_global`, and for IPv6 also inside
  `2000::/3`, so a range `is_global` misjudges (SIIT `::ffff:0:0:0/96`)
  fails closed; CGNAT/tailnet `100.64.0.0/10` and documentation ranges are
  out, the IPv6 ranges that embed or translate to an IPv4 address (NAT64,
  IPv4-compatible, 6to4, Teredo) and site-local `fec0::/10` are refused
  outright, and an IPv4-mapped address is judged as its IPv4 — plus exactly
  the LAN hosts named in `PASTE_IMAGE_LAN_HOSTS` (`host:port`, `[v6]:port`,
  or `host` for its scheme's default port). Loopback, link-local (the cloud
  metadata address), multicast and unspecified addresses are refused even
  when named, and so is a non-ASCII host name or an address with
  credentials. "Globally routable" is not "outside this LAN": the host's own
  interface networks (`local_networks`, re-read every 5 minutes) are
  refused unless named, by pasted images and the agent's browser alike
  (`is_blocked_address`): its own addresses, the gateway-less routes of
  non-tunnel interfaces that hold one of them, its default gateways, and
  its global IPv6 networks widened to `PASTE_LOCAL_IPV6_PREFIX` (default
  /64; /56 for a home LAN with a delegated prefix, so a sibling /64 counts —
  wider by default would refuse a hosting provider's neighbouring
  customers). Tunnel interfaces (point-to-point: WireGuard, Tailscale, tun)
  are not the LAN — a VPN's `0.0.0.0/1` routes would otherwise refuse every
  public address — but a tunnel's own address is, as itself alone (/128). Read from `/proc` on Linux; elsewhere from psutil (its IPv6
  netmasks converted to prefix lengths); without either, only the default
  route's own address (an IPv6 one as its /64), with a warning once. The
  router's public (WAN) address is not visible from the host and not
  refused (docs/deployment.md). A named entry may carry a path prefix
  (`host:port/pics/`; a trailing `/` is added), checked against the path
  the request really sends (`wire_path`: httpx resolves `..`), and a path
  whose segments are dot segments once percent-decoded (`%2e%2e`) or hold
  an encoded slash or backslash is refused; a named entry is open to every
  account, since registration is open. Every address the name resolves to must pass, and the
  connection goes to a checked address — IPv6 and IPv4 interleaved, 5 s to
  connect to each — the URL's host replaced by that IP, the `Host` header
  and TLS SNI/verification keeping the name, so a name that answers
  differently on a second lookup (DNS rebinding) reaches nothing the check
  refused. Through `WEB_PROXY` (public addresses only) the checked IP goes to
  the proxy as well, so the proxy's own lookup cannot rebind the name. Only
  a SOCKS5 proxy (`socks5://`, `socks5h://`; httpx has no SOCKS4) is used: it carries the SNI name, so https works (it needs
  `httpx[socks]`; without it public images fail closed, with a warning at
  startup). An HTTP proxy's tunnel cannot carry the name of a pinned address,
  so with one, public pasted images are refused outright (a startup warning
  says so). Named LAN hosts are fetched
  directly. An image server on the LAN works once its `host:port` is named
  (docs/deployment.md). The agent's `web_*` tools keep refusing every
  private address.

## 3. Not built

PDF, EPUB and DOCX attachments (plain text and Markdown only); writing to
attachments (a run only adds new ones, `web_save`); web access for side calls (polish, summaries); logging into
sites; a Tor installation (the proxy setting is the hook).
