// TipTap extension definitions used by the Editor component.
// Kept in a separate module (not Editor.tsx) so the component file only
// exports components, which is required for Vite fast refresh.
import { Mark, mergeAttributes, Extension, Node } from '@tiptap/react'
import { Plugin, PluginKey, type Transaction } from '@tiptap/pm/state'
import { Decoration, DecorationSet, type EditorView } from '@tiptap/pm/view'
import type { Node as ProseMirrorNode } from '@tiptap/pm/model'
import { cleanPastedImages, IMPORT_RETRY_MS, MAX_PASTE_IMPORT } from '../utils/pastedImages'
import type { PastedImageResult } from '../services/pastedImages'

declare module '@tiptap/core' {
  interface Commands<ReturnType> {
    indent: {
      indent: () => ReturnType
    }
    outdent: {
      outdent: () => ReturnType
    }
  }
}

export const IndentExtension = Extension.create({
  name: 'indent',

  addOptions() {
    return {
      types: ['paragraph', 'heading', 'blockquote', 'listItem'],
      indentSize: 24, // in px
      maxIndent: 8,
    }
  },

  addGlobalAttributes() {
    return [
      {
        types: this.options.types,
        attributes: {
          marginLeft: {
            default: null,
            parseHTML: element => element.style.marginLeft || null,
            renderHTML: attributes => {
              if (!attributes.marginLeft) {
                return {}
              }
              return { style: `margin-left: ${attributes.marginLeft}` }
            },
          },
        },
      },
    ]
  },

  addCommands() {
    return {
      indent: () => ({ tr, state, dispatch }) => {
        let hasChanged = false
        const { selection } = state
        tr.doc.nodesBetween(selection.from, selection.to, (node, pos) => {
          if (this.options.types.includes(node.type.name)) {
            const currentIndent = node.attrs.marginLeft ? parseInt(String(node.attrs.marginLeft).replace('px', '')) || 0 : 0
            const nextIndent = currentIndent + this.options.indentSize
            if (nextIndent <= this.options.maxIndent * this.options.indentSize) {
              tr.setNodeMarkup(pos, undefined, {
                ...node.attrs,
                marginLeft: `${nextIndent}px`,
              })
              hasChanged = true
            }
          }
        })
        if (hasChanged && dispatch) {
          dispatch(tr)
        }
        return hasChanged
      },
      outdent: () => ({ tr, state, dispatch }) => {
        let hasChanged = false
        const { selection } = state
        tr.doc.nodesBetween(selection.from, selection.to, (node, pos) => {
          if (this.options.types.includes(node.type.name)) {
            const currentIndent = node.attrs.marginLeft ? parseInt(String(node.attrs.marginLeft).replace('px', '')) || 0 : 0
            if (currentIndent > 0) {
              const nextIndent = Math.max(0, currentIndent - this.options.indentSize)
              tr.setNodeMarkup(pos, undefined, {
                ...node.attrs,
                marginLeft: nextIndent > 0 ? `${nextIndent}px` : null,
              })
              hasChanged = true
            }
          }
        })
        if (hasChanged && dispatch) {
          dispatch(tr)
        }
        return hasChanged
      },
    }
  },
})

// Custom TipTap Mark Extension for Proposed Additions (<ins>)
export const DiffAddition = Mark.create({
  name: 'diffAddition',
  addAttributes() {
    return {
      'data-diff-id': {
        default: null,
        parseHTML: element => element.getAttribute('data-diff-id'),
        renderHTML: attributes => {
          if (!attributes['data-diff-id']) return {}
          return { 'data-diff-id': attributes['data-diff-id'] }
        }
      }
    }
  },
  parseHTML() {
    return [{ tag: 'ins' }]
  },
  renderHTML({ HTMLAttributes }) {
    return ['ins', mergeAttributes(HTMLAttributes, { class: 'diff-addition' }), 0]
  }
})

// Custom TipTap Mark Extension for Proposed Deletions (<del>)
export const DiffDeletion = Mark.create({
  name: 'diffDeletion',
  addAttributes() {
    return {
      'data-diff-id': {
        default: null,
        parseHTML: element => element.getAttribute('data-diff-id'),
        renderHTML: attributes => {
          if (!attributes['data-diff-id']) return {}
          return { 'data-diff-id': attributes['data-diff-id'] }
        }
      }
    }
  },
  parseHTML() {
    return [{ tag: 'del' }]
  },
  renderHTML({ HTMLAttributes }) {
    return ['del', mergeAttributes(HTMLAttributes, { class: 'diff-deletion' }), 0]
  }
})

// Custom TipTap Node Extension for Images
export const CustomImage = Node.create({
  name: 'image',
  group: 'inline',
  inline: true,
  selectable: true,
  draggable: true,
  addAttributes() {
    return {
      src: { default: null },
      alt: { default: null },
      title: { default: null },
      width: { default: null },
      height: { default: null },
      style: { default: null },
    }
  },
  parseHTML() {
    return [{ tag: 'img[src]' }]
  },
  renderHTML({ HTMLAttributes }) {
    return ['img', mergeAttributes(HTMLAttributes)]
  },
})

// Custom TipTap Extension to keep visual selection highlight when editor is blurred (e.g. chat input focused)
export const BlurredSelection = Extension.create({
  name: 'blurredSelection',

  addProseMirrorPlugins() {
    return [
      new Plugin({
        key: new PluginKey('blurredSelection'),
        props: {
          // Arrow function so `this` stays bound to the extension (avoids a
          // `this` alias; the plugin's own `this` is not needed here).
          decorations: (state) => {
            const editor = this.editor
            if (editor && !editor.isFocused) {
              const { from, to, empty } = state.selection
              if (!empty) {
                return DecorationSet.create(state.doc, [
                  Decoration.inline(from, to, {
                    class: 'blurred-selection-highlight'
                  })
                ])
              }
            }
            return DecorationSet.empty
          }
        }
      })
    ]
  }
})

/**
 * A paragraph holding at least this many hard breaks is a pasted "wall of
 * lines", not deliberate soft breaks. Mirrors MIN_BRS_TO_SPLIT in
 * utils/convert so both layers agree on what counts as a wall.
 */
const MIN_BREAKS_TO_SPLIT = 2

/**
 * Split paragraphs that accumulate hard breaks into real paragraphs.
 *
 * Problem: normalizing `<br>` walls in transformPastedHTML only covers real
 *   clipboard paste events. On Android, pasting through the keyboard/IME
 *   arrives as `beforeinput` with inputType "insertText" and the newlines
 *   inline in `data` — no paste event, no clipboardData — so ProseMirror
 *   turned 150+ newlines into hard breaks inside ONE paragraph and the HTML
 *   normalizer never ran. (Measured on-device: inputType "insertText",
 *   data with 151 newlines, clipboardData null.)
 * Fix: do it at the document level instead of the input level, where every
 *   entry path converges — clipboard paste, IME commit, drag & drop and
 *   programmatic inserts all end up as a transaction.
 *
 * Idempotent: after splitting, no paragraph holds enough breaks to qualify,
 * so the appended transaction never re-triggers itself. A single break is
 * left alone — there it is usually a deliberate soft break.
 */
export const ParagraphsFromLineBreaks = Extension.create({
  name: 'paragraphsFromLineBreaks',

  addProseMirrorPlugins() {
    return [
      new Plugin({
        key: new PluginKey('paragraphsFromLineBreaks'),
        appendTransaction: (transactions, _oldState, newState) => {
          if (!transactions.some(tr => tr.docChanged)) return null

          const paragraph = newState.schema.nodes.paragraph
          const hardBreak = newState.schema.nodes.hardBreak
          if (!paragraph || !hardBreak) return null

          const targets: { pos: number; node: typeof newState.doc }[] = []
          newState.doc.descendants((node, pos) => {
            if (node.type !== paragraph) return true
            let breaks = 0
            node.forEach(child => { if (child.type === hardBreak) breaks++ })
            if (breaks >= MIN_BREAKS_TO_SPLIT) targets.push({ pos, node })
            return false // paragraphs hold inline content only
          })
          if (targets.length === 0) return null

          const tr = newState.tr
          // Rewrite from the end so earlier positions stay valid.
          for (let i = targets.length - 1; i >= 0; i--) {
            const { pos, node } = targets[i]
            const paragraphs: typeof node[] = []
            let run: typeof node[] = []
            const flush = () => {
              // Empty runs (consecutive breaks) never become empty paragraphs.
              if (run.length > 0) {
                paragraphs.push(paragraph.create(node.attrs, run))
                run = []
              }
            }
            node.forEach(child => {
              if (child.type === hardBreak) flush()
              else run.push(child)
            })
            flush()
            if (paragraphs.length < 2) continue
            tr.replaceWith(pos, pos + node.nodeSize, paragraphs)
          }

          return tr.docChanged ? tr : null
        }
      })
    ]
  }
})

// ── Pasted images (docs/features/attachments_and_web.md §2f) ────────────────
// A web fragment pasted into a chapter keeps its <img src="http://…">, which
// the https app cannot show (mixed content) and the remote host may drop.
// The paste lands as it is, minus forum placeholders (utils/pastedImages.ts);
// then the server fetches its remote images (`importImages`, at most
// MAX_PASTE_IMPORT per paste, in batches of 6, PASTE_IMAGE_BATCH) and each batch's srcs are
// swapped for the data URLs in one transaction as it returns, so one slow
// host does not hold back the rest.
//
// The swap is an attribute step outside the undo history
// (addToHistory: false): the paste stays ONE undo step, and Undo removes the
// pasted images whether or not their import has landed. It is an ordinary
// transaction otherwise, so onUpdate publishes it and the store, IndexedDB
// and the server get the data URLs (contentFromEditorRef sees it as the
// editor's own edit). Nodes are found by src when the result lands, so
// typing meanwhile cannot misplace it, and the selection stays where it is.
//
// Where it lands: the chapter's live editor — the one pasted into, or the
// one mounted for that chapter since (editors are remounted per chapter, and
// `liveEditors` knows which is current). With no editor for the chapter it
// goes into the chapter's stored HTML (`landing.applyToStore`). After a
// reload or a switch to another book the result has nowhere to go and is
// lost: those images keep their web address.
//
// While the chapter is read-only (a run writes into it) the swap waits, and
// before EVERY swap it waits for the chapter's revision here to reach the
// server's (`landing.waitForRunWrites`, at once when they match): a run's
// write — after a lock, or by a tool on a chapter that was never locked — may
// still be on its way, and a swap before it lands would save the old HTML
// against the new revision (a 409). An import that lands while its image is not in the chapter (the
// paste undone, the image deleted) finds nothing to swap; any Undo or Redo
// that brings such an image back re-applies the imports already done, and so
// does an external replacement of the editor's content (a server copy
// adopted through setContent): that one lands through `landImportedImages`,
// an ordinary transaction, so the store gets the data URLs back too. A
// replacement while the chapter is read-only (a 409 adopted mid-run, a
// run's preview) is not dropped: it is marked, and the plugin view's update
// — which also runs when the editor turns editable again — lands it then.
// So does an editor mounted on content that already holds an imported web
// address, and an image dropped or pasted back with one (dragged while its
// import landed) is swapped in the same transaction, checking only the
// inserted ranges. A chapter's imports are forgotten once no editor shows it
// and nothing is in flight for it, so the data URLs do not pile up.

export type ImportPastedImages = (srcs: string[], onBatch: (results: PastedImageResult[]) => void) => Promise<unknown>

/** What a landing needs from the app (the store and the server), injected so the extension stays testable. */
export interface ImportLanding {
  /** Is a run writing this chapter (it is read-only)? Asked when no editor for it is mounted. */
  isLocked: (documentId: string) => boolean
  /** Resolves once the chapter's revision here has caught up with the server's. */
  waitForRunWrites: (documentId: string) => Promise<void>
  /** Apply the swap to the chapter's stored HTML (no editor for it is mounted). */
  /** Returns whether the chapter's HTML changed. */
  applyToStore: (documentId: string, bySrc: Map<string, string>) => boolean
}

export interface PastedImageImportOptions {
  importImages: ImportPastedImages | null
  /** The chapter this editor shows (fixed per editor: one is mounted per chapter). */
  documentId: string | null
  landing: ImportLanding | null
}

/** The mounted editor of each chapter (registered by the plugin's view). */
const liveEditors = new Map<string, EditorView>()

/**
 * src → data URL of every import done for each chapter: an import may land in an editor mounted
 * after the one pasted into (or in the store), and that editor must still re-swap it after an
 * Undo, a Redo or an adopted server copy. Forgotten once no editor shows the chapter and nothing is
 * in flight for it (forgetIfIdle).
 */
const importedByDoc = new Map<string, Map<string, string>>()

/** Imports under way per chapter (pastes whose importer has not finished). */
const importsInFlight = new Map<string, number>()
/** Chapters whose swapped HTML (in an editor or the store) has not synced yet: a server copy adopted
 *  meanwhile would bring the web addresses back, so their maps are kept until chapterSettled. */
const unsettled = new Set<string>()

/** Forget a chapter's imports when no editor shows it, nothing is in flight and its swaps synced. */
function forgetIfIdle(documentId: string): void {
  if (!liveEditors.has(documentId) && !importsInFlight.get(documentId) && !landingsInFlight.get(documentId) && !unsettled.has(documentId)) {
    importedByDoc.delete(documentId)
  }
}

/** Landings under way per chapter (a landing may wait for a lock or the run's write). */
const landingsInFlight = new Map<string, number>()

/** The chapter's swapped HTML has synced (services/pastedImages watches the store). */
export function chapterSettled(documentId: string): void {
  if (unsettled.delete(documentId)) forgetIfIdle(documentId)
}

/** The chapter left the store (deleted, another book opened): nothing will sync it, forget it. */
export function chapterGone(documentId: string): void {
  unsettled.delete(documentId)
  forgetIfIdle(documentId)
}

/** A chapter's imports (src → data URL), if any are kept. */
export function chapterImports(documentId: string): ReadonlyMap<string, string> | undefined {
  return importedByDoc.get(documentId)
}

/** Whether an editor shows this chapter now. */
export function isChapterMounted(documentId: string): boolean {
  return liveEditors.has(documentId)
}

/** A paste's batches are landed together at most this often (and at once when its importer ends): each
 *  landing saves the whole chapter, so landing every batch would upload a long paste O(n²). */
export const LANDING_COALESCE_MS = 3000

/** Forget every chapter's imports (tests). */
export function resetPastedImageImports(): void {
  importedByDoc.clear()
  importsInFlight.clear()
  landingsInFlight.clear()
  unsettled.clear()
}

/** Whether a chapter's imports are still kept (tests). */
export function hasPastedImageImports(documentId: string): boolean {
  return importedByDoc.has(documentId)
}

/** The ranges of the final document that `transactions` inserted or replaced. */
function changedRanges(transactions: readonly Transaction[]): Array<[number, number]> {
  const ranges: Array<[number, number]> = []
  transactions.forEach((tr, t) => {
    tr.mapping.maps.forEach((map, i) => {
      map.forEach((_oldStart, _oldEnd, start, end) => {
        let from = tr.mapping.slice(i + 1).map(start, -1)
        let to = tr.mapping.slice(i + 1).map(end, 1)
        for (const later of transactions.slice(t + 1)) {
          from = later.mapping.map(from, -1)
          to = later.mapping.map(to, 1)
        }
        if (to > from) ranges.push([from, to])
      })
    })
  })
  return ranges
}

function importedFor(documentId: string | null): Map<string, string> {
  if (!documentId) return new Map()
  let map = importedByDoc.get(documentId)
  if (!map) importedByDoc.set(documentId, (map = new Map()))
  return map
}

const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms))

function swapSrcs(view: EditorView, bySrc: Map<string, string>): boolean {
  const tr = view.state.tr
  view.state.doc.descendants((node, pos) => {
    if (node.type.name === 'image' && bySrc.has(node.attrs.src)) tr.setNodeAttribute(pos, 'src', bySrc.get(node.attrs.src))
  })
  if (!tr.docChanged) return false
  view.dispatch(tr.setMeta('addToHistory', false))
  return true
}

/** Swap a landed import into the chapter's live editor, or its stored HTML; see the block comment above. */
/** Lands a swap (see the block comment above); resolves whether anything in the chapter changed. */
export async function landImportedImages(
  origin: EditorView,
  documentId: string | null,
  bySrc: Map<string, string>,
  landing: ImportLanding | null
): Promise<boolean> {
  if (!bySrc.size) return false
  for (;;) {
    const current = () => (documentId && liveEditors.get(documentId)) || (origin.isDestroyed ? null : origin)
    const lockedNow = () => {
      const view = current()
      return view ? !view.editable : !!(documentId && landing?.isLocked(documentId))
    }
    if (lockedNow()) {
      await sleep(IMPORT_RETRY_MS)
      continue
    }
    if (documentId && landing) {
      await landing.waitForRunWrites(documentId)
      if (lockedNow()) continue // locked again while waiting
    }
    const view = current()
    const changed = view ? swapSrcs(view, bySrc) : !!(documentId && landing && landing.applyToStore(documentId, bySrc))
    // Kept until the change syncs; a landing that changed nothing (the paste undone, the chapter
    // deleted) leaves nothing to keep.
    if (changed && documentId) unsettled.add(documentId)
    return changed
  }
}

/** prosemirror-history's plugin key: its meta marks an Undo or a Redo. */
const HISTORY_META = 'history$'

export const PastedImageImport = Extension.create<PastedImageImportOptions>({
  name: 'pastedImageImport',

  addOptions() {
    return { importImages: null, documentId: null, landing: null }
  },

  addProseMirrorPlugins() {
    const { importImages, documentId, landing } = this.options
    /** src → data URL of every import done for this chapter (Undo / Redo bring web addresses back). */
    const local = new Map<string, string>()
    const importedNow = () => (documentId ? importedFor(documentId) : local)
    let mounted: EditorView | null = null
    /** Content was set from outside since the last re-apply; landing pending until the editor is editable. */
    let reapplyPending = false
    let landingRunning = false
    const maybeReapply = (view: EditorView) => {
      if (!reapplyPending || landingRunning || !view.editable || view.isDestroyed) return
      reapplyPending = false
      if (!holdsImportedAddress(view.state.doc)) return
      landingRunning = true
      void landImportedImages(view, documentId, new Map(importedNow()), landing).finally(() => {
        landingRunning = false
        if (mounted) maybeReapply(mounted)   // set again while this one was landing
      })
    }
    const holdsImportedAddress = (doc: ProseMirrorNode) => {
      let found = false
      doc.descendants((node) => {
        if (found) return false
        if (node.type.name === 'image' && importedNow().has(node.attrs.src)) found = true
        return !found
      })
      return found
    }
    return [
      new Plugin({
        key: new PluginKey('pastedImageImport'),
        view: (view) => {
          mounted = view
          if (documentId) liveEditors.set(documentId, view)
          // Mounted on content that may already hold an imported web address (a copy saved before its
          // swap landed): look once the editor is up.
          if (documentId && importedByDoc.get(documentId)?.size) {
            reapplyPending = true
            queueMicrotask(() => { if (mounted === view) maybeReapply(view) })
          }
          return {
            update: (current) => maybeReapply(current),
            destroy: () => {
              mounted = null
              if (documentId && liveEditors.get(documentId) === view) liveEditors.delete(documentId)
              if (documentId) forgetIfIdle(documentId)
            }
          }
        },
        props: {
          transformPastedHTML: (html, view) => {
            const { html: cleaned, remote: pastedRemote } = cleanPastedImages(html)
            // Already imported here (the same fragment pasted again): the paste's own transaction
            // swaps those (appendTransaction); only the rest are fetched.
            const remote = pastedRemote.filter((src) => !importedNow().has(src))
            if (remote.length && importImages) {
              if (remote.length > MAX_PASTE_IMPORT) {
                console.warn(`Pasted images: ${remote.length - MAX_PASTE_IMPORT} past the first ${MAX_PASTE_IMPORT} keep their web address`)
              }
              if (documentId) importsInFlight.set(documentId, (importsInFlight.get(documentId) ?? 0) + 1)
              // Batches land together at most every LANDING_COALESCE_MS, and at once when the import ends.
              let waiting = new Map<string, string>()
              let timer: number | null = null
              const flush = () => {
                if (timer !== null) window.clearTimeout(timer)
                timer = null
                if (!waiting.size) return
                const bySrc = waiting
                waiting = new Map()
                if (documentId) landingsInFlight.set(documentId, (landingsInFlight.get(documentId) ?? 0) + 1)
                void landImportedImages(view, documentId, bySrc, landing).finally(() => {
                  if (!documentId) return
                  landingsInFlight.set(documentId, (landingsInFlight.get(documentId) ?? 1) - 1)
                  if (!landingsInFlight.get(documentId)) landingsInFlight.delete(documentId)
                  forgetIfIdle(documentId)
                })
              }
              void Promise.resolve(importImages(remote.slice(0, MAX_PASTE_IMPORT), (results) => {
                const failed = results.filter((r) => !r.dataUrl)
                if (failed.length) {
                  console.warn(`Pasted images: ${failed.length} could not be imported and keep their web address`, failed.map((r) => r.src))
                }
                const imported = importedNow()
                for (const r of results) {
                  if (!r.dataUrl) continue
                  imported.set(r.src, r.dataUrl)
                  waiting.set(r.src, r.dataUrl)
                }
                if (waiting.size && timer === null) timer = window.setTimeout(flush, LANDING_COALESCE_MS)
              })).finally(() => {
                flush()
                if (!documentId) return
                importsInFlight.set(documentId, (importsInFlight.get(documentId) ?? 1) - 1)
                if (!importsInFlight.get(documentId)) importsInFlight.delete(documentId)
                forgetIfIdle(documentId)
              })
            }
            return cleaned
          }
        },
        // Undo / Redo replay content as it was recorded, which may hold web
        // addresses imported since: swap them again. Only after a history
        // step, and only once something was imported — a scan of the whole
        // chapter on every transaction would cost O(document) per keystroke.
        appendTransaction: (transactions, _old, state) => {
          const imported = documentId ? importedByDoc.get(documentId) : local
          if (!imported?.size) return null
          const tr = state.tr
          const swap = (node: ProseMirrorNode, pos: number) => {
            if (node.type.name === 'image' && imported.has(node.attrs.src)) tr.setNodeAttribute(pos, 'src', imported.get(node.attrs.src))
          }
          if (transactions.some((t) => t.getMeta(HISTORY_META))) {
            state.doc.descendants(swap)
          } else if (transactions.some((t) => ['drop', 'paste'].includes(t.getMeta('uiEvent')) && t.docChanged)) {
            // A drop or paste may bring an imported image back with its web address (dragged while
            // its import landed): swap it now, looking only at what was inserted.
            for (const [from, to] of changedRanges(transactions)) state.doc.nodesBetween(from, Math.min(to, state.doc.content.size), swap)
          } else {
            // Content set from outside (setContent with emitUpdate:false — a server copy adopted):
            // mark it; the view's update lands the imports again, at once if the editor is editable,
            // else as soon as it is (no scan per streamed preview chunk while read-only).
            if (transactions.some((t) => t.getMeta('preventUpdate'))) reapplyPending = true
            return null
          }
          return tr.docChanged ? tr.setMeta('addToHistory', false) : null
        }
      })
    ]
  }
})
