import type { Editor } from '@tiptap/core'
import type { Transaction } from '@tiptap/pm/state'
import { DOMSerializer } from '@tiptap/pm/model'
import { isSilentPreview } from '../hooks/chat/selectionReplace'

/** How long a selection must stay put before it is published. */
export const SELECTION_SETTLE_MS = 200

export interface SelectionPublisher {
  /** The editor's `onSelectionUpdate` handler. */
  onSelectionUpdate: (props: { editor: Editor; transaction: Transaction }) => void
  /** Serialize and publish the current selection immediately, cancelling any pending debounce. */
  flush: (editor: Editor) => string
  /** Drop a publish still waiting (the editor is going away). */
  cancel: () => void
}

function serializeSelection(editor: Editor): string {
  if (editor.isDestroyed) return ''
  const { from, to, empty } = editor.state.selection
  if (empty) return ''
  const slice = editor.state.doc.slice(from, to)
  const serializer = DOMSerializer.fromSchema(editor.state.schema)
  // Serialize into an INERT document: elements created there have no
  // browsing context, so <img src="data:..."> nodes are never loaded
  // or decoded. Building them in the live document instead made every
  // settled selection re-decode each embedded image (a 50-line
  // selection in an import-heavy chapter can hold dozens), which is a
  // main-thread + shared-memory spike big enough to get the tab killed
  // on mobile Firefox. See the perf contract in utils/titleSync.ts.
  const inertDoc = document.implementation.createHTMLDocument('')
  const frag = serializer.serializeFragment(slice.content, { document: inertDoc })
  const div = inertDoc.createElement('div')
  div.appendChild(frag)
  return div.innerHTML
}

/**
 * Publishes the editor's settled selection as HTML (the store's `selectedText`,
 * which the chat sends with a turn). Its own module so the editor's exact
 * handler can be wired into a test editor (Editor.tsx exports components only).
 */
export function createSelectionPublisher(publish: (html: string) => void): SelectionPublisher {
  // Trailing debounce for publishing the selection to the store.
  // Problem: dragging a selection fired onSelectionUpdate on every mousemove
  //   tick, and each tick serialized the selected slice to HTML (O(selection))
  //   and wrote it to the store — which re-renders every store-connected
  //   component (the chapters sidebar re-hashed chapter contents, the footer
  //   recounted words). Selecting ~50 lines of a large chapter froze the UI.
  // Fix: collapse the ticks — serialize and publish ONCE after the selection
  //   settles, and skip no-op writes. Consumers (chat selection context,
  //   quick actions) only need the settled selection, never the mid-drag ones.
  let timer: number | null = null
  let lastPublished = ''

  const cancel = () => {
    if (timer !== null) {
      window.clearTimeout(timer)
      timer = null
    }
  }

  const onSelectionUpdate: SelectionPublisher['onSelectionUpdate'] = ({ editor, transaction }) => {
    /*
     * Problem: a turn that ended without rewriting the selection (an error,
     *   a reply cut off mid-rewrite) still lost the selection it was sent
     *   with once its preview had painted: the same message sent again
     *   carried none, or carried the half rewrite, which is in no chapter.
     * Root Cause: a selection preview is a real transaction, and the editor
     *   maps the selection over the text it inserts — so the half rewrite was
     *   published as the user's selection; the settle that put the stored text
     *   back then collapsed the selection and published ''.
     * Fix: transactions flagged SILENT_PREVIEW_META (the preview, its settle)
     *   are the run's, not the user's: they never change the published
     *   selection. A publish still waiting is dropped too — it would read the
     *   selection as mapped over the preview's text.
     */
    cancel()
    if (isSilentPreview(transaction)) return

    if (editor.state.selection.empty) {
      // Collapsing is cheap and should feel instant (hides quick actions).
      if (lastPublished !== '') {
        lastPublished = ''
        publish('')
      }
      return
    }

    timer = window.setTimeout(() => {
      timer = null
      if (editor.isDestroyed || editor.state.selection.empty) return
      const html = serializeSelection(editor)
      if (html !== lastPublished) {
        lastPublished = html
        publish(html)
      }
    }, SELECTION_SETTLE_MS)
  }

  const flush: SelectionPublisher['flush'] = (editor) => {
    cancel()
    const html = serializeSelection(editor)
    // Always publish a non-empty selection: an external clear (e.g. a finished
    // Direct-mode turn) may have emptied the store while lastPublished kept it.
    if (html !== '' || html !== lastPublished) {
      lastPublished = html
      publish(html)
    }
    return html
  }

  return { onSelectionUpdate, flush, cancel }
}
