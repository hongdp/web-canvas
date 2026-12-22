import React, { useEffect, useRef, useState, type ComponentProps } from 'react'
import { useEditor, EditorContent } from '@tiptap/react'
import { BubbleMenu } from '@tiptap/react/menus'
import StarterKit from '@tiptap/starter-kit'
import Placeholder from '@tiptap/extension-placeholder'
import { normalizeBrParagraphs, unwrapLayoutTables } from '../utils/convert'
import { isSilentPreview } from '../hooks/chat/selectionReplace'
import { saveScrollPosition, loadScrollPosition } from '../utils/scrollMemory'
import { applyDiffRanges, collectDiffRanges, type DiffAction } from '../utils/diffResolution'
import { useAppStore, isEditLocked } from '../store/useAppStore'
// TipTap extension definitions live in editorExtensions.ts and
// pastedImageImport.ts so this file only exports components
// (react-refresh/only-export-components).
import { IndentExtension, DiffAddition, DiffDeletion, CustomImage, BlurredSelection, ParagraphsFromLineBreaks, CanvasTableExtensions } from './editorExtensions'
import { PastedImageImport } from './pastedImageImport'
import { createSelectionPublisher } from './selectionPublisher'
import { EditorToolbar, EditorBubbleContent, type EditorQuickAction } from './EditorToolbar'
import { importPastedImages, pastedImageLanding } from '../services/pastedImages'

const PLACEHOLDER = 'Start writing your document here or let the assistant draft it...'

// Module-level on purpose. BubbleMenu re-registers its options — a ProseMirror
// transaction through every plugin — whenever `shouldShow` changes identity,
// and this component re-renders on every keystroke (its `content` prop): an
// inline arrow would dispatch one no-op transaction each time.
const bubbleShouldShow: NonNullable<ComponentProps<typeof BubbleMenu>['shouldShow']> = ({ editor }) => {
  const { empty } = editor.state.selection
  const isInsideDiff = editor.isActive('diffAddition') || editor.isActive('diffDeletion')
  return !empty || isInsideDiff
}

interface EditorProps {
  content: string
  onChange: (html: string) => void
  /**
   * Portrait: the PAGE scrolls, so this component must not build its own
   * fixed-height shell (root box + inner scroller). See App.tsx.
   */
  rootScroll?: boolean
  /** Chapter id — keys the per-chapter scroll memory. */
  documentId?: string
}

export const Editor: React.FC<EditorProps> = ({ 
  content,
  documentId, 
  onChange, 
  rootScroll = false
}) => {
  const setSelectedText = useAppStore(s => s.setSelectedText)
  const setActiveEditor = useAppStore(s => s.setActiveEditor)
  // Read-only only while the assistant is writing into THIS chapter; the
  // rest of the book stays editable during a turn (agentic_chat_loop.md §0.4).
  const editLocked = useAppStore(s => isEditLocked(s, documentId ?? s.activeDocumentId))

  // Track content strings that originated FROM this editor's onUpdate.
  // When the content prop changes because of our own edit (user typed/pasted → onUpdate
  // → onChange → Zustand → re-render → new content prop), we must NOT call setContent
  // because the editor already has the correct state. Calling setContent in this case
  // causes a race condition where slightly-stale store HTML overwrites the live editor.
  const contentFromEditorRef = useRef<string | null>(null)

  // The selection reaches the store debounced, and never from a run's silent
  // preview transactions (selectionPublisher.ts has both Problem/Fix notes).
  const [selectionPublisher] = useState(() =>
    createSelectionPublisher(html => setSelectedText(html, documentId))
  )

  const editor = useEditor({
    extensions: [
      StarterKit.configure({
        strike: false,
      }),
      Placeholder.configure({
        placeholder: PLACEHOLDER,
      }),
      DiffAddition,
      DiffDeletion,
      BlurredSelection,
      IndentExtension,
      CustomImage,
      ...CanvasTableExtensions,
      ParagraphsFromLineBreaks,
      // A pasted web fragment's images are fetched by the server and kept
      // inline (pastedImageImport.ts explains why, and the one undo step).
      PastedImageImport.configure({
        importImages: importPastedImages,
        documentId: documentId ?? null,
        landing: pastedImageLanding
      }),
    ],
    // Problem: mobile Firefox froze for seconds after edits (worst on bulk
    //   deletes) in large chapters. Native spellcheck/autocorrect re-scan
    //   large contenteditable regions after every mutation — a known
    //   multi-second stall on Android for document-sized editors.
    // Fix: disable the native text services on the editing host; they are of
    //   little value for long-form drafting and cost O(document) per edit.
    editorProps: {
      attributes: {
        spellcheck: 'false',
        autocorrect: 'off',
        autocapitalize: 'off'
      },
      // Content copied out of a web page usually arrives as one block full of
      // <br> line breaks. Split it into real paragraphs on the way in — a
      // single giant node makes every later edit rebuild the whole chapter,
      // and defeats paragraph-level diffing and LLM context. A page laid out
      // with tables (a forum post) comes in as its content, not as cells.
      transformPastedHTML: (html) => normalizeBrParagraphs(unwrapLayoutTables(html))
    },
    content,
    onUpdate: ({ editor, transaction }) => {
      // A server run's selection preview: on screen only, never the store
      // (selectionReplace.ts explains the conflict it caused).
      if (isSilentPreview(transaction)) return
      const html = editor.getHTML()
      // Mark this content as originating from the editor itself
      contentFromEditorRef.current = html
      onChange(html)
    },
    onSelectionUpdate: selectionPublisher.onSelectionUpdate
  })

  const handleQuickAction = (action: EditorQuickAction) => {
    let prompt = ''
    switch (action) {
      case 'rewrite':
        // Fiction polish, not business prose: the old wording asked for
        // "more professional", which flattened narrative voice.
        prompt = 'Polish the selected passage as fiction: keep the voice, point of view, tense, and meaning intact; improve rhythm, word choice, and imagery; vary sentence length; cut clichés and filler; prefer showing over telling. Do not add new plot or summarize.'
        break
      case 'shorten':
        prompt = 'Make the selected text more concise and to the point.'
        break
      case 'expand':
        prompt = 'Elaborate on the selected text, adding more detail and depth.'
        break
      case 'grammar':
        prompt = 'Fix any spelling, grammar, or punctuation errors in the selected text.'
        break
    }
    /*
     * Problem: BubbleMenu shows after updateDelay (100ms), while
     *   selectionPublisher debounces for SELECTION_SETTLE_MS (200ms): clicking
     *   a quick action right after selecting dispatched the event while the
     *   store still held '' or an earlier selection.
     * Fix: flush the editor's current selection into the store synchronously
     *   before firing the quick-action event.
     */
    if (editor) selectionPublisher.flush(editor)
    window.dispatchEvent(new CustomEvent('send-quick-action', { detail: prompt }))
  }

  // Synchronize incoming content updates (e.g. from LLM streaming, version restore) with TipTap.
  // CRITICAL: Skip when the content prop is just echoing back what we sent via onUpdate,
  // otherwise we get a race condition that causes user edits to "roll back".
  useEffect(() => {
    if (!editor) return

    // If this content originated from our own editor's onUpdate, skip the sync.
    // The editor already has the correct state; overwriting it would cause rollback.
    if (contentFromEditorRef.current === content) {
      return
    }

    // Content came from an external source (LLM streaming, version restore, etc.)
    if (content !== editor.getHTML()) {
      editor.commands.setContent(content, { emitUpdate: false })
    }
  }, [content, editor])

  // Read-only while the assistant writes into this chapter, to avoid sync
  // issues (a live preview paints over it).
  //
  // Problem: stopping a generation mid-stream rolled the editor back to the
  //   pre-stream document, yet a reload showed the half-streamed draft — the
  //   screen and the store disagreed.
  // Root cause: TipTap's setEditable(editable, emitUpdate = true) EMITS a
  //   synthetic `update` event by default, and onUpdate above publishes
  //   editor.getHTML() to the store. The live LLM preview is written with
  //   emitUpdate:false precisely so it never reaches the store — but the Stop
  //   button flips isStreaming, this effect called setEditable(true), and the
  //   preview leaked into the store (then IndexedDB and the server) through
  //   that emit, just before the abort path reset the editor. The same emit
  //   fired on every mount and every stream start, writing the editor's
  //   normalized HTML back over the store each time.
  // Fix: pass emitUpdate=false. Toggling read-only changes no content, so it
  //   must publish none; only real transactions reach the store.
  useEffect(() => {
    if (editor) {
      editor.setEditable(!editLocked, false)
    }
  }, [editor, editLocked])

  // ── Per-chapter scroll memory ────────────────────────────────────────────
  // Mobile Firefox discards a backgrounded tab and reloads it on return, so
  // the reading position has to survive a full remount, not just a re-render.
  const scrollRef = useRef<HTMLDivElement>(null)
  const restoredForRef = useRef<string | null>(null)

  // In portrait the PAGE scrolls (see App.tsx / responsive.css for the
  // Firefox/Android rationale); everywhere else the inner div does. Both
  // effects below must read and drive whichever scroller is actually live.
  useEffect(() => {
    const el = scrollRef.current
    if (!el || !documentId) return
    const rootMode = rootScroll
    const readTop = () => rootMode ? window.scrollY : el.scrollTop
    const target: Window | HTMLElement = rootMode ? window : el
    let timer: number | null = null
    const onScroll = () => {
      if (timer !== null) return
      // Trailing throttle: scrolling fires continuously, persisting must not.
      timer = window.setTimeout(() => {
        timer = null
        saveScrollPosition(documentId, readTop())
      }, 400)
    }
    target.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      if (timer !== null) window.clearTimeout(timer)
      target.removeEventListener('scroll', onScroll)
      // Capture the final position the throttle may have skipped.
      saveScrollPosition(documentId, readTop())
    }
  }, [documentId, rootScroll])

  useEffect(() => {
    const el = scrollRef.current
    if (!el || !documentId || !content) return
    if (restoredForRef.current === documentId) return
    const target = loadScrollPosition(documentId)
    if (target <= 0) {
      restoredForRef.current = documentId
      return
    }
    // The editor lays content out asynchronously; wait two frames so the
    // scroll height exists before jumping, and give up rather than clamp to
    // the bottom if the chapter got shorter.
    let raf2 = 0
    const raf1 = requestAnimationFrame(() => {
      raf2 = requestAnimationFrame(() => {
        if (rootScroll) {
          const scroller = document.scrollingElement
          if (scroller && scroller.scrollHeight > target) {
            window.scrollTo(0, target)
            restoredForRef.current = documentId
          }
        } else if (el.scrollHeight > target) {
          el.scrollTop = target
          restoredForRef.current = documentId
        }
      })
    })
    return () => {
      cancelAnimationFrame(raf1)
      if (raf2) cancelAnimationFrame(raf2)
    }
  }, [documentId, content, rootScroll])

  // Cancel a pending selection publish on unmount.
  useEffect(() => selectionPublisher.cancel, [selectionPublisher])

  // Sync editor reference globally for bulk actions
  useEffect(() => {
    if (editor) {
      setActiveEditor(editor)
    }
    return () => {
      setActiveEditor(null)
    }
  }, [editor, setActiveEditor])

  // Prevent rendering if editor is not initialized
  if (!editor) {
    return (
      <div style={{ display: 'flex', justifyContent: 'center', padding: '3rem', color: 'var(--text-muted)' }}>
        Loading document editor...
      </div>
    )
  }

  // Handle single diff accept/reject using ProseMirror transactions
  const handleResolveDiff = (diffId: string, action: DiffAction) => {
    const { state, view } = editor
    const tr = state.tr

    // Ranges are ordered end-of-document first, so earlier positions stay valid.
    applyDiffRanges(tr, state.schema, collectDiffRanges(state.doc, action, diffId))

    view.dispatch(tr)
    onChange(editor.getHTML())
  }

  return (
    <div className="editor-root" style={{
      display: 'flex',
      flexDirection: 'column',
      width: '100%',
      height: rootScroll ? 'auto' : '100%',
      overflow: rootScroll ? 'visible' : 'hidden',
      position: 'relative',
    }}>
      {/* Fixed Formatting Toolbar. It and the bubble's content subscribe to the
          editor themselves (EditorToolbar.tsx): this component does not
          re-render on transactions, so nothing here may read editor state
          while rendering. */}
      {editor && <EditorToolbar editor={editor} />}

      {/* Floating Bubble Menu for Text Selection */}
      {editor && (
        <BubbleMenu 
          editor={editor} 
          updateDelay={100}
          shouldShow={bubbleShouldShow}
          className="glass-panel editor-bubble-menu"
          style={{
            display: 'flex',
            gap: '4px',
            padding: '4px',
            borderRadius: '8px',
            boxShadow: 'var(--shadow-md)',
            pointerEvents: 'auto',
          }}
        >
          <EditorBubbleContent
            editor={editor}
            onResolveDiff={handleResolveDiff}
            onQuickAction={handleQuickAction}
          />
        </BubbleMenu>
      )}

      {/* Editor Content Area */}
      <div ref={scrollRef} className="editor-content-scroll" style={{
        flex: rootScroll ? 'none' : 1,
        overflowY: rootScroll ? 'visible' : 'auto',
        outline: 'none',
      }}>
        <EditorContent editor={editor} />
      </div>
    </div>
  )
}
