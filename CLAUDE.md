# CLAUDE.md

Guidance for AI assistants (Claude Code and others) working in this repository.

## What This Project Is

**Web Canvas** (npm package name `web_canvas`) is an
LLM-powered document editing workspace inspired by OpenAI/Google Canvas. A
rich-text document editor ("the canvas") sits side-by-side with a chat
assistant, letting writers draft, structure, and refine multi-chapter
books/documentation collaboratively with an LLM. It also has an AI
image-generation pipeline. (The roleplay "game master" mode was removed on
2026-10-12.)

The authoritative product/engineering principles live in **`SKILL.md`** and the
architecture/decision record in **`docs/design.md`**. This file summarizes them
for day-to-day work — when they conflict, `SKILL.md` and `docs/design.md` win,
and you should update them alongside your changes (see Documentation Rules
below).

## Tech Stack

- **Frontend**: React 19 + TypeScript, Vite 8, Zustand 5 (state).
- **Editor engine**: TipTap 3 / ProseMirror (`@tiptap/react`, `starter-kit`).
- **Icons**: `lucide-react`. Styling is plain CSS (`src/index.css`) with CSS
  variables for theming (dark/light). There is no Tailwind dependency — do not
  add Tailwind classes.
- **Backend**: a Python **FastAPI** server (`scripts/api_server.py`) for auth,
  per-user storage, books/documents/versions CRUD, generation jobs, the
  agent's runs and its web access (a headless browser on the server). It
  binds to `127.0.0.1:3000`; Vite proxies `/api/*` to it.
- **Tests**: Vitest (`jsdom`), see `vitest.config.ts`.
- **Lint/Types**: ESLint flat config (`eslint.config.js`), `tsc -b` for type
  checking.

## Repository Layout

```
src/
  App.tsx                 # Root component: layout modes, resizing, editor loop (~620 lines)
  main.tsx                # Entry point
  index.css               # CSS entry: ordered @imports of src/styles/* (order is load-bearing)
  styles/                 # Section stylesheets (tokens, base, editor, chat, responsive, ...)
  types/                  # Shared TypeScript types, imported from their file (no barrel)
    document.ts  llm.ts  chat.ts
  store/
    useAppStore.ts        # Slice assembly + auto-save subscription (3 s debounce, SYNCABLE_KEYS)
    types.ts              # AppState = intersection of slice interfaces
    slices/               # documentsSlice, booksSlice, settingsSlice, authSlice,
                          #   versionsSlice, chatSlice, uiSlice, attachmentsSlice
    defaults.ts           # Mock documents, default provider configs/prompts
    settingsPersistence.ts# Versioned cookie/localStorage settings + migrations
    serverSync.ts         # initializeStoreFromServer / performSync; the book-settings body and
                          #   how a loaded book's settings are applied (shared with switchBook)
    syncRuntime.ts        # Module-level isInitialized/saveTimeout (single owner), withAutoSavePaused
    persistence.ts        # localStorage / IndexedDB wrappers + documents envelope
    documentSync.ts       # Chapter revisions: unsynced flag, server copies, 409 conflicts
    contentLoader.ts      # Lazy chapter text for server books (metadata first, content on demand)
    editorChange.ts       # The editor's own HTML written to its chapter (App's onChange)
    versionMerge.ts       # Version snapshots reconciled between the browser and the server
    bookEvents.ts         # SSE subscription: other tabs'/devices' writes, live; run.* → runEvents;
                          #   resyncBook (one pass per book in flight)
    runEvents.ts          # Emitter the chat hook subscribes to for a server run's events
    __tests__/            # Store tests: persistence, sync, slices; storeTestKit.ts (shared stubs)
  components/             # React UI components
    Editor.tsx            # TipTap editor host (fragile editor↔store sync — see SKILL.md)
    EditorToolbar.tsx     # The toolbar and the selection bubble's content, on their own editor state
    editorExtensions.ts   # TipTap node and mark definitions (DiffAddition/Deletion, CustomImage, tables)
    pastedImageImport.ts  # PastedImageImport: the paste extension and its per-chapter import state
    selectionPublisher.ts # The editor's settled selection → the store's selectedText (debounced;
                          #   a run's silent preview transactions never change it)
    AppHeader.tsx  CanvasHeader.tsx  VersionHistorySidebar.tsx
    CanvasFooter.tsx      # Chapter characters, session tokens, last turn's cache reuse, chapter name
    CanvasBanners.tsx     # The bars above the chapter (sync notice, Review Changes) as one pinned
                          #   block; publishes its height (utils/stickyStack.ts)
    ChatPanel.tsx  ChatMessageRow.tsx   # The chat list; one memoized row per message
    chatRows.ts  chatScroll.ts          # Rows with a steered turn shown split; scrolling to the newest
    AgentTurnSummary.tsx  RunControls.tsx  StreamingStatus.tsx   # Under a bubble: timeline and changed
                          #   chapters; queue / pause / question controls; the live status line
    ChaptersSidebar.tsx  BookManagerModal.tsx   # Chapters and file import; the account's books
    SettingsModal.tsx  AuthForm.tsx
    ImageGenerationModal.tsx  imageGen/   # Image-gen modal + step components
    AttachmentsSection.tsx  # The book's reference files in the sidebar (A1, A2…; add / remove)
  hooks/
    useChatLLM.ts         # The chat as a renderer of server runs: posts each turn (and the
                          #   Polish button) to /api/books/{id}/runs, renders run.* events
    chat/                 # Extracted chat-flow modules: streamHandlers, serverRunEvents
                          #   (pure reducers), selectionReplace, runRequest (the run POST body)
    useDiffHandlers.ts  useModelFetcher.ts  useImageUpload.ts
  services/
    llm.ts                # streamLLM: every generation is a backend job (no in-browser transport)
    remoteGeneration.ts   # The job transport behind streamLLM: start, SSE reader, re-attach
    serverRuns.ts         # The run API client (start, list, get; stop / resume / start / remove
                          #   actions; steer, answer, view) and its typed ApiError
    attachments.ts        # Attachment list / upload / remove (reading them is the server run's)
    pastedImages.ts       # A paste's image import: batches to /api/web/paste-images, landing results
    imageGen.ts  imageGenModels.ts
  utils/
    convert.ts  export.ts  chapterImport.ts    # Markdown / HTML / text conversion, export, file import
    text.ts  paragraphs.ts  diff.ts  diffResolution.ts  contextLedger.ts
    protocolChoice.ts  titleSync.ts  reasoningEffort.ts   # only what the tab runs; their pure text
                          #   functions mirrored in scripts/wc_text (see Testing)
    providers.ts          # The provider registry: one row per provider (defaults, labels, discovery)
    runDefaults.ts        # The Settings form's run defaults (the server's wc_text/policy.py applies them)
    pastedImages.ts       # The synchronous part of a paste's image import (placeholders, remote srcs)
    layoutMode.ts  layoutPrefs.ts  scrollMemory.ts  stickyStack.ts   # Layout for a viewport; persisted
                          #   panel sizes; per-chapter scroll position; a pinned block's height as a
                          #   CSS variable (publishHeightVar)
    dateFormat.ts  numberInput.ts  runInFlight.ts   # Small pure helpers
  i18n/                   # en.ts / zh.ts translation bundles + index.ts hook
  parity/__tests__/       # TS↔Python parity cases; checks fixtures are current, or writes them
  __tests__/              # App.test.ts (what re-renders for a store write), startScript.test.ts
scripts/
  start-server.js         # Orchestrator: spawns Python API + Vite (npm run dev)
  api_server.py           # FastAPI app entry: books/documents/versions routes
  server_config.py  server_db.py  server_content.py   # Backend helper modules
  server_auth.py  server_migration.py
  server_events.py      # Per-book event hub behind /api/books/{id}/events (SSE)
  server_runs.py        # Server-side agent runs: the engine, CHAT_TOOLS, /api/books/{id}/runs*
  server_run_store.py   # A run's row (Run), its stored request with the sealed key, user_links
  server_run_ports.py   # A run's ports: ServerPorts over the document store, the side ports
                        #   (model calls, polish, analyze, attachments, vision, web)
  server_context.py     # Request assembly for a run; ledger + seen record per book (run_context)
  server_documents.py   # Revision-checked write / create / delete / snapshot + their events
  server_secrets.py     # Seals a live run's provider key at rest (run_secret.key beside the DB)
  server_attachments.py # A book's reference files: decode, store, /api/books/{id}/attachments*
  server_web.py         # Anonymous headless Chromium for the agent's web tools (no LAN): the browser,
                        #   the address rules, fetching; POST /api/web/paste-images
  server_web_pages.py   # What a fetched page's HTML says (pure): paragraphs, links, bot checks, results
  server_images.py      # Image decode caps and shrink_image (pure); WebError
  server_generation.py  # Generation jobs: registry, SSE readers, retries, the journal, /api/generate*
  wc_providers/         # The providers' wire formats, one module per API family: common (errors,
                        #   the HTTP seam tests patch, message helpers), openai_compat (Chat
                        #   Completions with a Dialect row per provider), responses, anthropic, gemini
  server_static.py      # --serve-dist: the built frontend from the API process (installable release)
  release.sh            # npm run release (see Releases below)
  wc_agent/             # The agent loop (the only one since phase 4): async run, registry, every tool;
                        #   tools/chapter_state.py is the chapter state every write tool works through
  conftest.py             # pytest setup: a throwaway DB and storage directory, set before any import
  test_api_server.py      # pytest — patch state on the OWNING module (see docstring)
  test_agent.py  test_runs.py   # pytest — the tools/loop on a fake book; the engine on a scripted provider
  wc_text/                # The pure text logic in Python (backend_authority.md §4.2): the modules
                          #   mirrored from the TypeScript (see Testing) and the Python-only rest;
                          #   dom.py for browser-style HTML
  test_parity.py          # pytest — every scripts/parity/fixtures/*.json case, byte-exact
  parity/fixtures/        # <module>.json: mirrored functions, written from the TypeScript by src/parity
                          #   (npm run parity:fixtures); PYTHON_OWNED ones (incl. *_server.json,
                          #   run_notes.json) are golden files the Python is checked against
docs/
  design.md               # Architecture + Decision Log (register new design docs here)
  features/               # Per-feature design specs
public/                   # PWA manifest, service worker (sw.js), icons
packaging/windows/        # The Windows installer's launcher and Inno Setup script
.github/workflows/        # ci.yml (both suites, lint, type-check, build); windows-installer.yml
.githooks/pre-push        # Runs `npm test`, then the backend pytest suite, before every push
```

## Common Commands

```bash
npm install                 # install deps; `prepare` wires .githooks via core.hooksPath
npm run dev                 # start full stack (Python API + Vite) via scripts/start-server.js
npm run dev -- --storage-dir <path>          # custom storage dir (the dev server listens on the LAN)
npm run dev -- --host 127.0.0.1              # loopback only (./start.sh --no-host does the same)
npm run dev:debug           # Vite debug mode
npm run build               # tsc -b && vite build (always run before considering work done)
npm start                   # serve dist/ + the API from one process (api_server.py --serve-dist)
npm run release             # release/web_canvas-<version>.tar.gz from HEAD: clean export, no .env, key scan
npm run lint                # eslint .
npm test                    # vitest run (the pre-push gate, with pytest after it)
npm run test:watch          # vitest watch
npm run test:coverage       # coverage over coverage.include in vitest.config.ts (writes ./coverage, git-ignored)
npm run parity:fixtures     # regenerate the TypeScript-written scripts/parity/fixtures
(cd scripts && python3 -m pytest -q)   # backend tests incl. the Python parity suite
./start.sh [--daemon|--stop|--status|--logs|--no-host]  # convenience wrapper around npm run dev
```

`npm run build` splits React and the editor stack (TipTap / ProseMirror) into
their own chunks (`codeSplitting.groups` in `vite.config.ts`), so an app-only
release keeps their file names and browsers keep them cached.

**Logs**: `app.log` holds the orchestrator + Vite output; the Python API
server's own output (including `web_canvas.*` log lines — job starts,
time-to-first-token, per-job summaries with prompt-cache hits (and `wrote N`,
the cache-write tokens OpenAI GPT-5.6+ and Anthropic bill above input, and
`stop reason X` when the provider ended the reply abnormally — max_tokens,
refusal, length, an incomplete response; `GenerationJob.note_stop_reason`
also logs that at once as a warning with how much had streamed, output
characters and tool calls, never the reply's text), a
`prefix:` line saying where a request departs from the conversation's
previous one, and for Anthropic a `cache diagnostics:` line — the API's own
verdict on where the two requests diverged, threaded by `previous_message_id`
per conversation, which also fills the Console's Caching page) goes to
**`api-server.log`**. Grepping
`app.log` for API behavior finds nothing — that holds where the API runs as
its own process or unit (docs/deployment.md). Under `npm run dev` or
`./start.sh` the orchestrator pipes the API's output into its own with an
`[API]` / `[API ERR]` prefix, so there it lands wherever that output goes
(`app.log` for `./start.sh --daemon`). Every finished step's reasoning,
visible text and tool calls go to **`.local_db/step-journal/<date>.jsonl`**
(kept 7 days; `stopReason` on a step the provider ended abnormally, under
the same job id as the log's warning): read it to learn WHY a run did
something, instead of guessing.

**Vite does not watch `.claude/`** (`server.watch.ignored`): agent worktrees
live there, and their builds used to reload the open app mid-turn. Keep it so.

**Editing `scripts/*.py` requires restarting the API server** — Vite hot-reloads
the frontend, the Python process does not reload itself. A backend running code
from before your change looks exactly like a code defect, and cost three
debugging detours in one session. Check it first, before reading any code:

```bash
ps -o lstart= -p $(ss -ltnp | grep ':3000' | grep -o 'pid=[0-9]*' | cut -d= -f2)
```

If that start time predates your edit, restart before concluding anything.

`npm run dev` does **not** just start Vite — `scripts/start-server.js` also
spawns the Python API server (preferring `~/miniconda3/bin/python3`, falling
back to `python3`) with auto-restart, and loads the env files into the
Node process, so the spawned API inherits them: Vite's own `loadEnv` for the
dev server's mode (`.env.[mode].local` > `.env.[mode]` > `.env.local` >
`.env`; dotenv quoting: an unquoted value is cut at `#`, so quote a value
holding `#`; `$name` / `${name}` is expanded from the files and the shell
even inside single quotes, an unset one to nothing — write a literal `$` as
`\$`, quoted or not), never overwriting a variable the
shell already set. `./start.sh` resolves its default `--storage-dir` the
same way (`VITE_STORAGE_DIR`; an explicit `--storage-dir` wins). If the Python API can't bind `:3000` (stale process) it exits
and is restarted with a growing delay, up to 10 times (the count resets once
a process has stayed up 60 s); after that Vite keeps serving a UI with no
backend behind it — see SKILL.md §5.6 for the kill-before-restart procedure.

## Environment & Configuration

- Copy `.env.example` → `.env` and set provider keys (`VITE_GEMINI_API_KEY`,
  `VITE_OPENAI_API_KEY`, `VITE_ANTHROPIC_API_KEY`, `VITE_GROK_API_KEY`, etc.).
- `VITE_STORAGE_DIR` sets where the API server persists books/users/sessions
  (overridable via `--storage-dir`). Defaults to `./storage`.
- `.env`, `.env.*` (except `.env.example`), `storage/`, `.local_db/`, and
  `public/sensitive_words.json` are git-ignored. Never commit secrets, storage
  data, or the SQLite DB.

## Architecture Notes (read before editing)

### State: Zustand single source of truth
The store is assembled in `src/store/useAppStore.ts` from slice creators
under `src/store/slices/` (documents, books, settings, auth, versions, chat,
ui, attachments) and holds documents, chat messages, LLM/provider configs,
versions, auth, multi-book state, and sync status. Import the store from
`useAppStore.ts`, not from slice files. Key rules:

- **Subscribe narrowly**: a component reads the store through a selector —
  one field, or ONE object selector wrapped in `useShallow` — never a bare
  `useAppStore()`, which re-renders it on every store write (a chat delta, a
  save-status flip). App's panels are `React.memo` components and App hands
  them stable callbacks. Write a memoized component as `function XImpl` plus
  `export const X = memo(XImpl)`: inline `memo(function X() {…})` switches the
  react-hooks lint rules off inside it without any error.

- **Stale closures**: async stream callbacks must read fresh state via
  `useAppStore.getState()` rather than closing over snapshots.
- **Optimistic UI**: server-mutating operations (book create/update/delete)
  update local state *synchronously first*, then fire-and-forget to the server.
  On failure set `serverSaveStatus: 'failed'` — do **not** roll back local
  state. See `createNewBook`.

### Persistence: hybrid IndexedDB + localStorage
Heavy data (`documents`, `versions` with base64 images) goes to **IndexedDB**
(via `store/persistence.ts`) to dodge localStorage's ~5MB `QuotaExceededError`.
Lightweight keys (`theme`, layout, credentials) stay in synchronous
`localStorage` to avoid render flashes. Document saves are debounced (1s) and
flushed on `beforeunload`. Legacy localStorage keys are auto-migrated into
IndexedDB on init.
The save to the server is its own debounce (3 s, the subscription in
`useAppStore.ts` over `SYNCABLE_KEYS`). A store write the server has nothing
to learn from schedules none: a save's own bookkeeping (`markSaved` with
`{ quiet: true }` — quiet only when the same save's book PUT succeeded, so a
failed book PUT is retried by the follow-up save), a chapter adopted from the server, an on-demand content
load — all through `syncRuntime.withAutoSavePaused`, which also brackets
creating and switching a book. A restored version marks its chapter
`unsynced`, like an edit.

### Versioned persistence envelopes
Any persisted client structure that may evolve MUST use a versioned envelope
`{ version: number, data: T }` with sequential migrations (`v0→v1→v2`) and
default-field merging. Migrations run at store init and rewrite validated state
back to storage. **Every migration needs a test** that feeds a prior-version
payload and asserts the upgraded shape.

### Editor sync: the TipTap rollback race
TipTap reads content once on mount. Programmatic updates (LLM streams) use a
`useEffect` calling `editor.commands.setContent(content, { emitUpdate: false })`.
A `contentFromEditorRef` tracks editor-originated HTML; `setContent` is skipped
when incoming content matches, otherwise user edits "roll back" after a paste.
This is a performance-critical, fragile pattern — see `Editor.tsx` and
SKILL.md §2.2/§3.2 before touching the editor↔store loop.
The toolbar and the selection bubble's content (`EditorToolbar.tsx`) derive
what they show with `useEditorState`, on every editor transaction; `Editor`'s
own render body reads no editor state, so nothing there goes stale between
store writes.
TipTap's `setEditable()` emits a synthetic `update` by default; `Editor.tsx`
passes `emitUpdate=false`, or the live preview leaks into the store when
`isStreaming` flips (the Stop button). Stop keeps the half-streamed draft as
ONE undo step (`keepCanvasPreview` in `useChatLLM.ts`) and writes the same
HTML to the store — screen, persistence, and Undo must always agree.
During a chat turn only the chapters the run is writing into are read-only
(`isEditLocked`: the previewed one, a selection turn's chapter, one being
polished); the user may edit the rest, and a write to a chapter they changed
meanwhile is refused and redone (`RunState.known`, agentic_chat_loop.md §0.4).
A streamed selection rewrite touches the editor only through
`replaceSelectionWithHtml` (`hooks/chat/selectionReplace.ts`). The range it
previews is found by locating the run's `selectedText` in the document
(`relocateResumedSelection`), never read from the editor's live selection;
the range belongs to the editor instance it was found in
(`selectionEditorRef`), so an editor remounted by a chapter switch has the
text located again, and a text that is not there makes the preview a no-op.
The server places the rewrite by text too; a text that is not there ends as
"the selection is gone" — never an insert at the cursor. Never derive an
inserted range's end from `slice.size`: ProseMirror wraps an open slice
inserted at document level (Ctrl+A selects from position 0), so the real
insert is longer — read the end from `tr.mapping.map(to, 1)`. Its
transactions are flagged silent (`SILENT_PREVIEW_META`), and so is the
settle that puts the stored text back while the store's `selectedText` is
still the turn's own selection (`settleCanvasPreview`; a selection the user
made inside the preview is collapsed unflagged, so the store lets go of
it). The flag has two readers: `onUpdate` skips flagged transactions
(the server commits the rewrite, and a preview that reached the store would
leave the chapter unsynced, the run's own write event ignored and the tab's
next save a 409), and the selection publisher
(`components/selectionPublisher.ts`) never lets them change the store's
`selectedText`. A selection preview registers as its chapter's live preview
(`canvasPreviewActiveRef`, based on the stored text): every settle puts the
stored text back — the server's rewrite once committed, or the untouched
chapter when the write was refused (`ServerPorts.discard_preview` sends a
`preview` event with no html for it) — and Stop keeps the half rewrite as one
undo step written to the store. A finished turn clears the store's
selection only when it rewrote it (`turnSpentSelection` in
`hooks/chat/serverRunEvents.ts`: a `touched` entry of kind `selection`, or a
whole rewrite or polish of its chapter) or when Stop kept a half selection
rewrite on that chapter (`keptSelectionDraft`); a turn that ended in an
error, or was stopped before the rewrite, leaves it selected, so the same
message can be sent again.

### LLM integration
`services/llm.ts` exposes `streamLLM(messages, config, callbacks)`; every call
runs as a backend job (`/api/generate`, `scripts/server_generation.py`);
`scripts/wc_providers/` holds the ONE implementation of each provider's wire
format, one module per API family — grok and
OpenAI at api.openai.com on a **Responses API** (`uses_responses_api`; from
gpt-5.4 on, Chat Completions refuses tools with reasoning), Ollama/llama.cpp
and other OpenAI-compatible servers on Chat Completions, Gemini, Anthropic,
and Moonshot's Kimi (`moonshot`, Chat Completions at api.moonshot.ai or .cn):
kimi-k3 takes `reasoning_effort` low/high/max (this app sends low unless
chosen; xhigh is sent as max), kimi-k2.6 gets `thinking: {enabled, keep:
"all"}`, and every Kimi's `reasoning_content` is kept as the step's thinking
block and sent back on the assistant message (`moonshot_thinking` in
`wc_text/reasoning_effort.py`, `_reasoning_content`): Kimi's docs call it required in
a tool-calling loop (measured 2026-10-11: accepted without it too — replayed
for the model's continuity, as the other providers' reasoning is). Kimi's
Responses API is not used: kimi-k3 only, `encrypted_content` always null,
`tool_choice` only `auto` (the design.md row has the measurements).
**Fireworks** (`fireworks`, Chat Completions at api.fireworks.ai/inference/v1)
serves its catalog per token and the account's own on-demand deployments
(an uploaded model, `accounts/<id>/deployments/<id>`), both listed by
`/api/models`; a deployment scaled to zero answers 503 `DEPLOYMENT_SCALING_UP`
and a job waits up to 15 minutes for it (`SCALE_UP_WAIT_SECONDS`).
OpenAI's function tools are sent `strict: false` (strict, the default, makes
the model fill every optional argument with an empty value). There is no
in-browser transport: it was removed (2026-10-10) because login is required
and it was a second copy of every provider to keep in step. All responses
**stream**; never block the UI. The **Canvas Markup Protocol** wraps document
updates in `<canvas>...</canvas>` blocks so the frontend can route document
content to the editor and conversational text to chat. The static system
prompt (`wc_text/system_prompt.py`, texts in `wc_text/data/prompt_texts.json`) carries the protocol ONLY — channels, markup,
status line. With the agent tools on, a markup model gets ONE consolidated
text (`agentMarkupPrompt` in `prompt_texts.json`: what you edit / what you can do / how a turn goes /
format / examples); the legacy single-document rules stay byte-identical for
the tools-off configuration. grok also gets `update_document` natively beside
its tag (`native_on_markup`): grok-4.7 delivers reference documents through a
tool call and would not write them as tags. Persona, task, and style guidance belong to the user's preset and
their message; do not add writing instructions to the system prompt. Every reply must also end with a
`<doc_status>updated|unchanged</doc_status>` declaration — **mandatory, on
every reply**, including ones that change nothing. The model decides whether an
edit was warranted; the client rejects a turn only on evidence from the reply
itself: no declaration at all (`undeclared`), a declared update with no markup
(`claimed`), markup the parser rejected (`malformed`), or a first-person claim
of having written next to a `unchanged` declaration. Never re-add local guessing
of user intent.
A Gemini prompt-level safety block ends the job with an error naming the
block reason (`wc_providers/gemini.py`).

**A turn is a run of steps** (`scripts/wc_agent/run.py`; the design as built is
§0 of `docs/features/agentic_chat_loop.md`). Each step is one model call; native
tool calls and markup blocks are normalized into the same tool invocations and
executed from one registry — add a tool as a `Tool` in `wc_agent/tools/` and
register it in `server_runs.py`'s `CHAT_TOOLS`. Tools reach the book only through
the ports in `wc_agent/types.py` (`ServerPorts` in `server_run_ports.py`); the
chapter state the write tools share — targets, working copies, how a change
is committed — is `wc_agent/tools/chapter_state.py`. A run never rebuilds an earlier message: each
step appends, so follow-up steps hit grok's exact-prefix cache, and tool-call
arguments are replayed byte-for-byte (`argumentsText`). The same goes for
Anthropic thinking blocks (replayed where they streamed — one that came
after the text stays after it, `afterText`, or the API calls it modified),
Gemini thought signatures, and grok's output items:
grok runs on the xAI **Responses API** (not Chat Completions), and each step's
reasoning item, with its `encrypted_content`, goes back unchanged in the next
step (`LLMMessage.responseItems`), so the model keeps its plan — and the final
step's reasoning is kept on the chat message (`ChatMessage.reasoningItems`,
`messages.reasoning_items`) and replayed for the last 8 turns, so it keeps what
it worked out across turns too (grok and OpenAI: `uses_responses_api`). The tools offered are
fixed at a run's first step. Writes reach any chapter through `chapter` (a
`chapter="…"` attribute on grok's markup). An edit on a chapter whose HTML the
model has not seen this run is refused, and a live preview must never paint
another chapter's text into the open editor (`preview_rewrite`). Per-provider
settings: `agentTools`, `agentMaxSteps` (0 = unlimited), `continueAfterWrites`
(default on: a write's result goes back to the model like any tool result,
and only a reply with no action ends the turn).
**Direct mode**: the chat input's switch sends `reviewEdits` (Settings holds
its default, on); off (`RunState.review_edits`), a write commits plain text
instead of a diff — except on a chapter that already holds pending markup,
which keeps the new write as a diff too (`applies_directly`), so nothing
pending is accepted unasked. What makes it reversible is the version
snapshot taken before the change.
**A chapter's title IS its leading `<h1>`** whenever the reviewed content
has one (`utils/titleSync`, mirrored in `wc_text/title_sync`): the title
follows the reviewed heading (`reviewedH1Text` — pending `<ins>` left out)
whenever that heading changes, so it follows on Accept, stays on Reject,
follows Undo, and a direct write renames at once (`_title_follows_heading`).
A rename rewrites the `<h1>`: the header input is refused while it has a
change under review (`headingUnderReview`); `rename_chapter` rewrites a
pending heading inside its pending change (the title follows on Accept). Titles
may repeat. Nothing is migrated: a title that differs from an unchanged
heading stays until the heading changes.

**Every turn runs on the server** (`docs/features/backend_authority.md` §4.3;
phase 4, 2026-10-17, removed the tab's loop and the `serverRuns` switch).
`useChatLLM` posts the request to `POST /api/books/{id}/runs` and the loop —
`scripts/wc_agent/` — runs in the API process against the document store,
with each step a generation job. The tab only renders the run's `run.*` events
from the book stream (`hooks/chat/serverRunEvents.ts` for the bubble, the
hook's preview for the editor and the locks); the Polish button is a run too
(`polish: {documentId}`, `_execute_polish`, no agent loop) — offered, as
`polish_chapter` is, only with a polish model other than the chat model
(`polish_offered`; with the same model the button is hidden); a reload or another device lists
the book's runs and rejoins — and so does a tab whose stream reconnected or
that came back to the foreground (`emitRunCatchUp`), or a run that finished
while a phone slept keeps its bubble "working". The run's state is persisted
after every step and a restart resumes it (`server_run_store.Run`: a step
writes the row's progress columns and the bubble in one transaction, and
the stored request only when it changed, `persist_progress`); its stored request holds the
provider key only sealed and only while the run can continue
(`server_secrets`); one run per book, later requests queue; Stop holds the
requests queued at that moment, and the hold ends by itself once none of
them is left (each started or removed; checked at a restart too), so a later
turn's request starts on its own (`_release_hold_if_drained`); a run that repeats itself, runs unattended or passes its token budget is
**paused, never killed**, and `/resume` continues it. A finished run lets go
of its ports and agent (the book copies they hold); its row and bubble
remain, the row's request without `history` and `images` (only a live run
is rebuilt from them). Deleting a book stops and awaits its running run,
ends its queued and paused ones and deletes its `runs` / `run_books` rows
(`RunEngine.delete_book`). The loop has one
implementation: edit `wc_agent` (and `server_runs.py` with its
`server_run_store.py` / `server_run_ports.py`); there is nothing to
mirror in the frontend.

**Between steps the loop talks back** (agentic_chat_loop.md §0.8, after
Grok Build's harness): `<system-reminder>` blocks appended to a step's last
result message — never a message of their own. A failed SEARCH quotes the
nearest paragraph (`wc_text/edit_hints`); three identical steps without a write
get one nudge (server runs pause at six); a step that reasoned past
`longReasoningReminderTokens` without writing makes the step after next
say "act, don't think" (one step late on purpose, measured on grok-4.7);
the `plan` tool's checklist comes back after each step and an early
no-action reply is nudged twice (a write item may be marked done only once
something was written since it started); a plan the previous turn left
unfinished starts the next turn (`previous_turn_plan`, `carried_plan_reminder`); a no-action ending after an HTML
read that no edit followed is nudged once; `delete_chapter` on a chapter
with text asks with Delete / Keep buttons and only the button deletes (the
run on `/answer` with `confirm`) — every chapter with text one reply deletes
(`chapters`, or several calls) goes into ONE question (`confirm.chapters`); every
chapter number a reply names means the book as that reply began
(`RunState.reply_numbering`, `resolve_as_numbered` / `position_as_seen`), so a
move, insertion or deletion earlier in the reply never shifts a later call;
`rename_chapter` rewrites the leading `<h1>` too (inside its pending change while it is
under review; refused when the user edited the chapter meanwhile; titles may repeat);
`ask_user` pauses the run with choices until `/answer`; a message sent while a turn
runs **steers** it (`AgentRun.steer`, `POST …/runs/{id}/steer`): it lands as
a user message after the step in flight, and a reply that would have ended
the turn continues instead — the timeline marks where it landed and the chat
shows the turn split there (`components/chatRows`, display only); the turn after a Stop carries a reminder that the
previous one was stopped; a no-action reply claiming a write that never
happened gets the editor's facts once (`claims_own_write`); `wrap_reminder`
escapes its own tag in quoted text. History past the budget is **summarized**, not
cut (`wc_text/conversation_summary`, agentic_chat_loop.md §0.9): the dropped
prefix becomes a fixed-section note placed after the ledger, refreshed only
when the cut moves past it; it is kept per book (`run_context`, scope
`chat-summary`).
**Across turns the request only grows** (docs/features/cache_continuity.md,
agent turns): a finished turn's **transcript** (`AgentRun.transcript()`:
its final user message as sent, every step, the step that ended it) is
stored (the `turn_transcripts` table) and the
next turn replays it in place of the collapsed pair
(`wc_text/turn_transcripts`). The tail sends the chapter index, active
chapter and attachments list in full only when the copy the model has is
stale or not replayed (`diff_tail_parts`); the ledger is **frozen** between
summaries and pin changes go into the tail (`pinned_updates`); a summary is
asked for at the end of the live conversation with the turn's tools.
Never put anything per-turn ahead of the history, and never rebuild a
replayed message. Within a run,
old read results are elided in place before a step that would not fit the
window (`wc_text/run_compaction`, `prompt_token_limit`; the latest step's results
are never touched), sized by the last step's measured prompt tokens.
**A failing step** (agentic_chat_loop.md §0.10): a call that produced
nothing is retried (`wc_text/retry_policy`; 429/5xx/connection, `Retry-After`,
never a context-length error) by the backend job;
a server-run step that broke mid-reply or looped (xAI's repetition-check
headers, which END the generation on a trigger) is redone once; when that
is not enough the run **pauses** (`step_failed`, `repeating_output`) with
its snapshot instead of ending. A provider that declines partway (Anthropic
`stop_reason: "refusal"` after output; job error kind `refusal`) is never
re-sent or redone: nothing of the reply is applied, the preview is
discarded and the run pauses (`step_failed`) for the user to resume or
rephrase; a refusal with no output still ends the run. grok's stream read
timeout is 180 s (idle), other providers 600 s.
**One way to look** (`docs/features/read_and_list.md`): `read` reads chapters
and attachments; what does not fit in one read comes back cut with the price
of the rest, and with a `task` it is read in batches outside the conversation
(notes back, at low effort; past 200k estimated tokens only after the user agrees). How much one
read returns follows the model's prompt target (`read_caps`, §2a: 60k chars a call on grok, 150k on a 1M
window); an attachment's read stays 20k. `list`
shows what can be read: chapters, attachments, an attachment's sections with
their ¶ spans. Old tool names stay registry aliases (`aliases` on a tool).
**Tables** (`docs/features/tables.md`): the editor's table nodes
(`CanvasTableExtensions`) store bare `<table><tbody><tr><th|td><p>…` — no
colgroup or default spans. A table is ONE ¶ of kind `table`, read as pipe rows
(`tableText`); `as_blocks` (`wc_text/paragraphs`) turns pipe rows back into a `<table>`. `diffHtml`
diffs a table by row: an added/removed row carries `data-diff-row` +
`data-diff-id`, and Accept/Reject remove or keep it WHOLE (`rowRanges`,
`applyDiffRanges`); a table cell is cleared, never removed.
**Fewer steps** (agentic_chat_loop.md §0.11): `read` takes `parts`
and `grep` takes `patterns`; a whole rewrite of a plain chapter (bare
`<p>`/`<h*>`) needs its current text seen (`RunState.text_seen`), not its HTML;
`edit_paragraphs` edits by ¶ number with a `starts_with` anchor
(`wc_text/paragraphs` `paragraph_spans`/`apply_paragraph_edits`); writes take
`plan_done` (an attribute on tags); eight look-up-only steps in a row get one
reminder.
`replace_text` replaces a word or name across chapters in one call, in the
text only (`wc_text/text_replace`), each chapter a reviewable diff (as text
in Direct mode, see **Direct mode** above); `expect`
refuses on a different count, `preview` only lists.
`copy_paragraphs` moves or copies a ¶ range as stored (images and list
entries included) — into another chapter after a named ¶, within the same
chapter, or into a new chapter placed where it belongs (`after_chapter`,
`ServerPorts.move`) — so splitting, merging or moving a scene never re-types
text; `move_chapter` reorders chapters; `edit_paragraphs` deletes a whole range
with `through` + `through_starts_with` (`wc_agent/tools/paragraph_moves.py`).

**The CHAPTER INDEX lists chapters by position (`#n`) and title only** (with the
open-chapter and freshness markers). Chapter summaries are not used anywhere —
not in the index, `list`, the sidebar or the keyword scorer (2026-10-11): their
generation was removed on 2026-08-29, the stored ones went stale, and switching
books had copied three onto another book's chapter of the same id. The
client neither loads, compares nor sends them (a chapter save carries
`title`, `content` and `baseRevision` only; `CanvasDocument.summary` stays
`@deprecated` for old IndexedDB records). The server's `summary` columns
stay, and the book/document API still accepts and returns them; nothing
generates them, and the run's chapter list (`list_documents`) leaves them out.

**Context with the agent tools on is pinned, not chosen**
(`docs/features/pinned_context.md`): a turn carries the CHAPTER INDEX, the
active chapter, and only the chapters the writer pinned
(`CanvasDocument.pinned`, `documents.pinned`, ≤ 60,000 chars,
`pinned_context_ids`) in the ledger ahead of the history; the model reads the
rest with its tools, and the bubble carries no `[Attached Context]` label.
The keyword scorer (`select_reference_chapters`) runs only with the tools off.
Do not reintroduce automatic admissions on agent turns: measured, they went
unused and their churn cost the cache.

**Two document protocols, one per model.** The markup above is one of them;
the other is native tool calling (`wc_text/document_tools.py`). `ProviderConfig.
documentProtocol` picks per provider (`utils/protocolChoice.ts`), default
`auto`. Neither wins everywhere, and both halves are measured: a local
Qwen3-14B never emits `<canvas>` but calls `update_document` correctly, while
grok sends a whole tool call in ONE delta (113 chars) against 54 content
deltas — so tool calling has no live preview there. Where a provider does
stream a call's arguments, the engine previews them on every chunk until a
preview paints (the arguments opened the html string), then at most every
60 ms per call (`TOOL_PREVIEW_THROTTLE_S`); a replayed call always previews. Two rules follow:
`build_chat_system_prompt` requires `protocol` and teaches exactly one (describing
tools to a request that sends none silently disables editing), and the
`<doc_status>` machinery above applies to the markup protocol only — a tool
call IS the declaration, so text-based failure detection is skipped when one is
present.

**Adding a provider** (2026-10-11): the id in `LLMProvider` (`types/llm.ts`),
a row in the registry (`utils/providers.ts`: defaults, labels, placeholders,
help text, how its models are discovered — the UI, persistence and the model
fetcher iterate it), a line in each measured table (`reasoningEffort` with its
`wc_text` port and parity cases; `wc_text/provider_profile.py`,
`context_window.py`, `chapter_index.py` batch sizes, Python only), and the wire format on the server: a
`Dialect` row in `wc_providers/openai_compat.py` for an OpenAI-compatible
API, a module of its own otherwise, named in `wc_providers.dispatch`.

**Reasoning effort**: `utils/reasoningEffort.ts` holds the per-provider
capability table (no provider exposes one over the API — xAI's
`/language-models` returns pricing and modalities only; mirrored in
`wc_text/reasoning_effort.py`) plus the normalized levels and
`DEFAULT_REASONING_EFFORT`. The app default is **low**, not the provider's: grok-4.6 defaults to
`high` and was measured thinking for 127–199s before its first visible token.
`scripts/server_generation.py` applies it, and the remote start payload
must forward `reasoningEffort` (the payload copies config field by
field; a field left out is silently ignored, as `conversationId` was).
The client forwards the RAW setting; the backend resolves it against the
model (`resolve_reasoning_effort` and the provider thinking fields in
`wc_text/reasoning_effort.py`, Python-owned — for Anthropic,
OpenAI and Gemini; the tables were measured per model on 2026-10-10).
**Gemini** streams over SSE (`?alt=sse`, key in `x-goog-api-key`), takes
`thinkingLevel` on 3.x and a budget on 2.5 (`gemini_thinking`), and always
gets `includeThoughts`: a `thought: true` part is reasoning, never document
text. 2.5 is closed to new keys, so the model list leaves it out. **Claude** takes `thinking: {type: "adaptive", display:
"summarized"}` + `output_config.effort` on Opus 4.6+ and every 5.x model,
which refuse `{type: "enabled", budget_tokens}`; 4.5 and earlier take only
the budget (`anthropic_thinking`, measured per model 2026-10-10). Never send
`{type: "disabled"}` (several 5.x models refuse it) or temperature/top_p.
Anthropic counts thinking against `max_tokens`: with adaptive thinking the
configured limit is the visible output and the request adds 32k of headroom
(capped at 64k, `ADAPTIVE_THINKING_HEADROOM` in `wc_providers/anthropic.py`) —
a whole-chapter rewrite on sonnet-5-5 stopped at 16384 otherwise.

**Attachments and the web** (`docs/features/attachments_and_web.md`). A
book's reference files (a long text as `.txt`) live on the server, not in
IndexedDB, and are addressed as `A1`, `A2`… by the read tools
(`read_chapter` with `paragraphs` or `section`, `grep`, `analyze_book`). The
request carries only their index; never let a code path put an attachment's
text into the conversation whole — one read is capped at 20,000 characters
and one turn at 100,000 (`ATTACHMENT_RUN_READ_CAP`). `web_search` /
`web_read` run in a fresh, cookie-less headless Chromium on the API server
that refuses private addresses; a bot check is reported, never bypassed.
`web_images` brings a page's pictures into the book: fetched and shrunk on
the server (an animated GIF or WebP stays animated, `animate=True`; a model is shown it still), registered in the run's image registry, placed by the model as
`{{IMAGE_PLACEHOLDER_n}}` tokens. `view_images` shows a chapter's own pictures to a
vision model (by ¶ or number; 6 per call, 30 per run; inline or fetched like
`web_images`, carried on the tool result as `images`; each with its token).
Image tokens are numbered by the BOOK (`server_context.stable_image_registry`,
keyed by src): a token means the same picture in every turn and any chapter,
so writing one elsewhere copies the picture. `web_read` lists a page's same-site links (`L1 text — url`) and
takes up to 5 `urls`; visits to one host are ≥1 s apart; a bot check is
reported, never bypassed. `web_save` stores pages as ONE new attachment by
default (`_AttachmentsPort.save`, an `attachments` book event refreshes the
tabs), and `copy_paragraphs from_chapter="A3"` copies from it into chapters
(only an `A…` reference names an attachment there); `into="chapter"` writes
one page directly, its pictures inlined. A saved page's pictures are kept
beside the attachment (`<id>.images.json`, numbered through it) for
`copy_paragraphs` and `view_images chapter="A3"`; a page's decoration
(template icons, emoticons, small GIFs) is not listed; `web_images view=true`
shows web pictures to a vision model; a page whose address the USER wrote
(`RunState.user_urls`) is kept as an attachment by `web_read` itself, its
first 6 pictures shown — a hint to save it was measured ignored
(attachments_and_web.md §2d). `view_images` with a `task` looks at up to 150
pictures in batches of 8 as side calls and brings back a line each (§2e). `diffHtml` marks an `<img>` like a
word, so a placed or removed picture is reviewable and Reject undoes it. The Import-from-URL modal and its pipeline
are gone (2026-10-11): loading a page into a chapter is a chat request.
A web fragment pasted into the editor has its images imported
(`PastedImageImport` in `components/pastedImageImport.ts`, `POST /api/web/paste-images`): placeholders dropped,
each remote src swapped for a server-fetched data URL outside the undo
history. That endpoint fetches public addresses and only the LAN hosts named
in `PASTE_IMAGE_LAN_HOSTS`, connecting to the address it checked; the agent's
tools refuse every private address, except the host:port of a link the user
wrote in their own messages to the book (`user_links`), for an account in `WEB_LAN_LINK_USERS` (none by
default; `WEB_LAN_CREDENTIALS` adds that host's Basic login).
The web tools have no HTTP routes of their own: a run calls `server_web`'s
functions through its web port, and `/api/web/paste-images` is the one web
endpoint a tab uses. The image caps and `shrink_image` live in
`server_images.py`, the reading of a page's HTML in `server_web_pages.py`
(both pure; a test that changes a cap patches it there).

### Backend API (`scripts/api_server.py`)
FastAPI with cookie-based sessions (HttpOnly, SameSite=Lax) + CSRF
double-submit tokens. Books, chapters, versions, messages, settings and runs
are rows in a local SQLite DB at `.local_db/metadata.db` (DELETE journal
mode, kept off network mounts); a chapter's or a version's text is one JSON
file each under the storage directory, `content/<user>/<book>/doc-<id>.json`
and `ver-<id>.json`; accounts and sessions are `users.json` / `sessions.json`
there. Every one of those JSON files is written through a temporary file and
`os.replace` (`server_config.write_json_atomic`), so a crash leaves the old
file whole. Endpoints are under `/api/*`:
auth (`/api/auth/*`), books (`/api/books`, `/api/books/{id}`), nested documents
and versions. Listing books is a SELECT over metadata, and a book's GET
returns its chapters without their text (each is fetched on demand).
A book save sends the whole conversation; when it equals the stored rows the
`messages` table is left untouched (`_replace_messages`). Deleting a book
deletes its versions too (they have no foreign key to cascade), and its runs
and queue hold once the engine has let go of them.
(`state_<username>.json` files are the pre-SQLite format, imported once at
startup by `server_migration.py`.)
**Chapter revisions** (`docs/features/backend_authority.md` §4.1): every
chapter has a server `revision`. A text save sends `baseRevision`, and a
stale one gets `409` with the current chapter; the client keeps its text as
a version and adopts the server's (`src/store/documentSync.ts`). Never
re-send an unchanged chapter's text, because it bumps the revision and
turns other tabs' saves into conflicts. `serverCopies` decides what is
unchanged, so record it wherever content loads. Writes send `X-Client-Id`.
"Replace all chapters" is ONE `POST /api/books/{id}/documents {documents,
replaceAll: true}` (`startChapterReplace`), after local state; while it is
pending (failed: status `'failed'`, list kept) every save re-sends it first
and sends nothing else, a resync does not apply a list, and a book load,
switch or sign-out forgets it (`abandonChapterReplace`). It is sent, and its
answer applied, only while its book is the open one (`isLive`); a save that
waited for one sends nothing when another book is open by then, and a save
that was out when its own book's chapters were replaced sends no chapter
(`chapterReplaceEpoch(bookId)`). Deleting the only chapter
creates the fallback chapter `unsynced` when signed in, so the next save
creates it on the server. A resync's reads are aborted after 30 s
(`RESYNC_READ_TIMEOUT_MS`).
`/api/books/{id}/events` streams every change to the book's open tabs
(`src/store/bookEvents.ts`).
Settings (provider configs with their keys, system prompts, theme) are the
user's, not a book's: one `user_settings` row per user, written by every
book save (`upsert_user_settings`). The old per-book `book_settings` table
is folded into it and dropped at startup (`migrate_user_settings`).
A book still remembers what it uses — the provider, that provider's model
and reasoning effort, the preset's id — in `book_preferences`, by reference:
every book save records them (`upsert_book_preferences`) and the book's GET
lays them over the user's settings (`apply_book_preferences`; a deleted
preset id falls back to the user's). Keys and preset texts are never per book.
A `user_state` table holds each account's **last active book**: every
book write records it, `/api/auth/session` returns it as
`lastActiveBookId`, and the client's init opens that book ahead of the
localStorage pointer — a new device must land in the book last worked in.

## Conventions

- **TypeScript everywhere**; avoid `any` except at API boundaries with explicit
  validation. `tsconfig` enables `noUnusedLocals`/`noUnusedParameters` — unused
  symbols fail the build.
- **English only** for code, comments, identifiers, docs, and commit messages.
  Non-English text is allowed only in data/i18n/translation files (`src/i18n/`)
  and user-facing localized defaults.
- **Shared types** live in `src/types/` (`document.ts`, `llm.ts`, `chat.ts`)
  and are imported from their file; there is no barrel. `useAppStore.ts`
  re-exports only `LLMProvider`, `CanvasDocument`, `DocumentWriteOptions`,
  `initializeStoreFromServer` and `isEditLocked`.
- **Document performance fixes inline** with a Problem / Root Cause / Fix block
  comment (SKILL.md §3.6) so cleanup refactors don't silently revert them.
  Applies to backend code too.
- **Never write the user's test material into the repo.** What the user
  tries the app on — the pages and links they give it, site names and
  addresses, post titles and text, their books' chapters, characters and
  pictures — is private. It never goes into code, comments, tests,
  fixtures, docs, the Decision Log, commit messages or PR text. Describe a
  measurement generically ("a web page"), and write test data as
  invented text with `example.com` addresses. Live probes against real
  pages stay local (scratchpad), never committed.
- **Sensitive word lists** are never hardcoded in source or committed
  (`public/sensitive_words.json` stays git-ignored for any local copy; no code
  reads one).

## Testing

- Vitest, `jsdom`, globals enabled. Shared setup in `src/test-setup.ts`.
- The runner only discovers `src/**/__tests__/**/*.test.ts` — tests outside that
  pattern are silently ignored. Co-locate tests in a `__tests__/` dir next to
  the code; name them `<module>.test.ts`.
- Priority: pure logic (transformations, parsing, diffing, serialization,
  migrations) → store actions → persistence/migrations → component behavior.
- **Hook flow tests**: `src/hooks/__tests__/useChatLLMServerRun.test.ts` drives
  the real hook against a mocked `fetch` and run events from the emitter, and
  asserts on the store, using a ~20-line `createRoot` + `act` harness — there is no
  `@testing-library/react` dependency, and adding one is not required. Keep
  such tests in `.ts` (no JSX) so the runner's `include` pattern picks them up.
- Tests must be deterministic and isolated; reset store/mocks/storage in
  `beforeEach`/`afterEach`; mock only at boundaries (`fetch`, LLM calls, timers).
- **Test text comes from `test-vocabulary.json`** (repo root): new Chinese
  text, Title-Case names and example hosts in tests and fixtures reuse its
  entries, or text already in the tests. It holds invented text only; an
  entry is added after review, never written in to make a test pass.
- Coverage is collected over the files listed in `coverage.include` in
  `vitest.config.ts` (`src/utils/**` plus named store, hook, component and
  service modules); the report goes to `./coverage` (git-ignored). Extend
  that list when adding non-trivial pure-logic modules elsewhere.
- **Store tests** (`src/store/__tests__/`) share `storeTestKit.ts`: a
  request-logging `fetch` stub, an in-memory stand-in for the IndexedDB
  wrapper and a cookie jar. With auto-save on (`setIsInitialized(true)`) and
  a signed-in user, any `setState` on a syncable key arms the 3 s save —
  a test's own seeding included — so seed with the flag off.
- **Render-count tests** (`src/__tests__/App.test.ts`,
  `components/__tests__/storeSubscriptions.test.ts`, `ChatPanel.test.ts`)
  pin which components render for which store write. In
  `EditorToolbar.test.ts` an editor command that changes a toolbar flag runs
  inside `act()`.
- **Backend tests never touch the real database**: `scripts/conftest.py`
  points `WEB_CANVAS_DB_DIR` and `VITE_STORAGE_DIR` at a throwaway directory
  before any server module is imported (`test_isolation.py` guards it). Keep
  every import in `conftest.py` below those two assignments.
- **Timeouts**: `testTimeout` (5s) catches a test awaiting a promise that never
  resolves. It does **not** catch a test that starves the event loop — an
  effect/render cascade never yields, so the runner's timers never fire and the
  suite wedges. The wall-clock bound in `.githooks/pre-push` is what covers
  that; keep it. A hook under test must receive **stable callback identities**
  (inline arrows in effect deps re-run the effect every render, which is exactly
  how that wedge happens).
- **New logic is not "done" until `npm test` passes and the logic is covered.**
- **Only text logic the tab runs has two implementations**: `scripts/wc_text/`
  mirrors byte for byte these TypeScript functions — `diff.ts` (`diffHtml`,
  `stripDiffMarkup`), `diffResolution.ts` (`resolveDiffMarkupInHtml`),
  `protocolChoice.ts` (`resolveDocumentProtocol`), `titleSync.ts` (the
  heading functions), `text.ts` (`chapterAttribute`, `newChapterAttribute`,
  `stripDocStatus`, `isBlankContent`), `paragraphs.ts` (`blockText`,
  `tableText`, `pipeTableHtml`, `paragraphBlocks`, `chapterParagraphs`,
  `chapterChars`), `contextLedger.ts` (`hashContent`), `reasoningEffort.ts`
  (`supportedReasoningEfforts`) and `hooks/chat/streamHandlers.ts`
  (`splitStreamingResponse`, the notice constants). Their cases are written
  from the TypeScript to `<module>.json`. Changing one of those functions:
  port the change, run `npm run parity:fixtures`, then
  `pytest scripts/test_parity.py`. The vitest check fails on stale fixtures,
  so a one-sided change cannot pass `npm test`.
- **Everything else is Python only**: the agent loop, request assembly,
  prompts, summaries, transcripts, attachments, web text, polish, retries,
  and the server-only part of the modules above — markup and edit-block
  parsing, the six-level edit matcher and the reply checks (`wc_text/text.py`),
  paragraph spans and edit operations (`paragraphs.py`), the ledger planner
  (`context_ledger.py`), effort resolution and the provider thinking fields
  (`reasoning_effort.py`), the run notes (`stream_handlers.py`). There is no
  TypeScript copy to keep in step. Their fixtures are **Python-owned** golden
  files (`PYTHON_OWNED` in `test_parity.py` and `src/parity`): a whole module
  under its own name, the server-only part of a mirrored one as
  `<module>_server.json` (stream_handlers': `run_notes.json`); a fixture's
  `"module"` is its file name. After an intended change,
  `python3 scripts/test_parity.py --rewrite-python-owned` (it rewrites only
  outputs that changed) and review the diff. The prompt texts are data: edit
  `scripts/wc_text/data/prompt_texts.json` itself. The loop is tested in
  `scripts/test_agent.py` / `test_runs.py`.

## Git Workflow

- `master` is the default/deployable branch. Feature branches: `feat/<desc>`.
- **Conventional commits**: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`.
- A `pre-push` git hook (`.githooks/pre-push`, wired by `npm run prepare`) runs
  `npm test`, then the backend pytest suite (skipped with a warning where
  pytest/fastapi are missing), and blocks the push on failure. GitHub Actions
  (`.github/workflows/ci.yml`) runs the same two suites plus lint, type-check
  and build on every PR; `master` is protected by a ruleset (no force push or
  deletion, PRs only, the `frontend` and `backend` checks required). Bypass only in emergencies with
  `git push --no-verify` (discouraged).
- Before committing: run the unit suite (`npm test`), type-check/build
  (`npm run build` or `npx tsc --noEmit`), and a security scan of the diff for
  stray secrets/keys/local config.
- **Do not commit unless the user explicitly asks.** Do not open a PR unless the
  user explicitly asks.

## Releases

`npm run release` builds `release/web_canvas-<version>.tar.gz` (source + the
built `dist/`, so an install needs Python only) from a clean `git archive` of
`HEAD`, with no `.env` and an emptied environment: Vite bakes every `VITE_*`
it sees — including API keys — into the bundle, and the script refuses a
bundle with anything key-shaped. Bump `package.json`'s `version`, add a
`CHANGELOG.md` entry, merge, then build from the merged commit, tag it
`v<version>` and attach the archive and its `.sha256` to a GitHub release.
Install and operations docs: `README.md`, `docs/deployment.md`.

## Documentation Rules

- Every new design or feature spec must be registered in the **Decision Log**
  inside `docs/design.md` for traceability.
- Keep design docs, feature specs, and the Decision Log updated **before**
  committing or wrapping a phase of work.
- When you change behavior covered by `SKILL.md`, update `SKILL.md` too.

## Review Checklist (before merging a feature)

- [ ] Follows the design principles in `SKILL.md`.
- [ ] Document editing experience stays smooth; LLM edits remain reviewable
      (diff) and reversible (undo / version history) — in Direct mode
      (`reviewEdits: false`) reversible from the version snapshot, and pending
      diffs are never accepted unasked.
- [ ] Works in both light and dark mode.
- [ ] Unit tests added for new functionality; no regressions (`npm test` green).
- [ ] `npm run build` / type-check passes; no secrets in the diff.
