import React from 'react'
import { useEditorState, type Editor } from '@tiptap/react'
import {
  Bold,
  Italic,
  Heading1,
  Heading2,
  Heading3,
  List,
  ListOrdered,
  Indent,
  Outdent,
  Code,
  Quote,
  Check,
  X,
  Sparkles,
  ArrowDownToLine,
  ArrowUpFromLine,
  Languages,
  Wand2,
  Undo2,
  Redo2,
  Table as TableIcon,
  BetweenHorizontalEnd,
  BetweenVerticalEnd,
  TableRowsSplit,
  TableColumnsSplit,
  Grid2x2X,
} from 'lucide-react'
import type { DiffAction } from '../utils/diffResolution'

// Button states come from the editor through `useEditorState`, never from a
// read while a parent renders.
//
// Problem: the Bold / heading / list highlights, the undo and redo buttons,
//   the table buttons and the bubble's Accept / Reject choice showed the
//   state of the last time the Editor component happened to render. Moving
//   the caret into bold text left Bold unlit; clicking into a pending change
//   left the quick actions up instead of Accept / Reject.
// Root cause: `useEditor` does not re-render its component on transactions
//   (and must not: that would re-render the whole editor host on every
//   streamed preview paint), and <BubbleMenu> portals its children without
//   re-rendering them. Values read from `editor` during Editor's render were
//   refreshed only by unrelated re-renders.
// Fix: each component below subscribes to the editor's transactions itself.
//   The selectors return primitives only, so the default deep comparison
//   re-renders a component exactly when one of its flags changes. They run on
//   EVERY transaction, silent preview paints included: keep them to
//   isActive / can calls, never a document scan.
type EditorSnapshot = { editor: Editor }

const selectToolbarState = ({ editor }: EditorSnapshot) => {
  const can = editor.can()
  return {
    canUndo: can.undo(),
    canRedo: can.redo(),
    bold: editor.isActive('bold'),
    italic: editor.isActive('italic'),
    h1: editor.isActive('heading', { level: 1 }),
    h2: editor.isActive('heading', { level: 2 }),
    h3: editor.isActive('heading', { level: 3 }),
    bulletList: editor.isActive('bulletList'),
    orderedList: editor.isActive('orderedList'),
    blockquote: editor.isActive('blockquote'),
    code: editor.isActive('code'),
    inTable: editor.isActive('table'),
  }
}

const selectBubbleState = ({ editor }: EditorSnapshot) => {
  const isAddition = editor.isActive('diffAddition')
  const isDeletion = editor.isActive('diffDeletion')
  if (!isAddition && !isDeletion) return { inDiff: false, diffId: '' }
  const attrs = isAddition
    ? editor.getAttributes('diffAddition')
    : editor.getAttributes('diffDeletion')
  const diffId: string = attrs?.['data-diff-id'] || ''
  return { inDiff: true, diffId }
}

/** The fixed formatting toolbar above the document. */
export const EditorToolbar: React.FC<{ editor: Editor }> = ({ editor }) => {
  const state = useEditorState({ editor, selector: selectToolbarState })

  return (
    <div className="editor-toolbar" style={{
      display: 'flex',
      gap: '6px',
      padding: '8px 16px',
      borderBottom: '1px solid var(--border-color)',
      alignItems: 'center',
      flexWrap: 'nowrap',
      overflowX: 'auto',
      position: 'sticky',
      top: 0,
      zIndex: 10,
      backgroundColor: 'var(--bg-glass)',
      backdropFilter: 'blur(12px)',
      WebkitBackdropFilter: 'blur(12px)',
    }}>
      {/* Undo / Redo */}
      <button
        onClick={() => editor.chain().focus().undo().run()}
        disabled={!state.canUndo}
        className="btn-icon"
        title="Undo (Ctrl+Z)"
        type="button"
        style={{
          backgroundColor: 'transparent',
          color: 'inherit',
          opacity: state.canUndo ? 1 : 0.35,
          cursor: state.canUndo ? 'pointer' : 'default',
        }}
      >
        <Undo2 size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().redo().run()}
        disabled={!state.canRedo}
        className="btn-icon"
        title="Redo (Ctrl+Shift+Z)"
        type="button"
        style={{
          backgroundColor: 'transparent',
          color: 'inherit',
          opacity: state.canRedo ? 1 : 0.35,
          cursor: state.canRedo ? 'pointer' : 'default',
        }}
      >
        <Redo2 size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      <button
        onClick={() => editor.chain().focus().toggleBold().run()}
        className={`btn-icon ${state.bold ? 'active' : ''}`}
        title="Bold (Ctrl+B)"
        type="button"
        style={{
          backgroundColor: state.bold ? 'var(--bg-tertiary)' : 'transparent',
          color: state.bold ? 'var(--accent)' : 'inherit',
        }}
      >
        <Bold size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().toggleItalic().run()}
        className={`btn-icon ${state.italic ? 'active' : ''}`}
        title="Italic (Ctrl+I)"
        type="button"
        style={{
          backgroundColor: state.italic ? 'var(--bg-tertiary)' : 'transparent',
          color: state.italic ? 'var(--accent)' : 'inherit',
        }}
      >
        <Italic size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      <button
        onClick={() => editor.chain().focus().toggleHeading({ level: 1 }).run()}
        className={`btn-icon ${state.h1 ? 'active' : ''}`}
        title="Heading 1"
        type="button"
        style={{
          backgroundColor: state.h1 ? 'var(--bg-tertiary)' : 'transparent',
          color: state.h1 ? 'var(--accent)' : 'inherit',
        }}
      >
        <Heading1 size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().toggleHeading({ level: 2 }).run()}
        className={`btn-icon ${state.h2 ? 'active' : ''}`}
        title="Heading 2"
        type="button"
        style={{
          backgroundColor: state.h2 ? 'var(--bg-tertiary)' : 'transparent',
          color: state.h2 ? 'var(--accent)' : 'inherit',
        }}
      >
        <Heading2 size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().toggleHeading({ level: 3 }).run()}
        className={`btn-icon ${state.h3 ? 'active' : ''}`}
        title="Heading 3"
        type="button"
        style={{
          backgroundColor: state.h3 ? 'var(--bg-tertiary)' : 'transparent',
          color: state.h3 ? 'var(--accent)' : 'inherit',
        }}
      >
        <Heading3 size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      <button
        onClick={() => editor.chain().focus().toggleBulletList().run()}
        className={`btn-icon ${state.bulletList ? 'active' : ''}`}
        title="Bullet List"
        type="button"
        style={{
          backgroundColor: state.bulletList ? 'var(--bg-tertiary)' : 'transparent',
          color: state.bulletList ? 'var(--accent)' : 'inherit',
        }}
      >
        <List size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().toggleOrderedList().run()}
        className={`btn-icon ${state.orderedList ? 'active' : ''}`}
        title="Numbered List"
        type="button"
        style={{
          backgroundColor: state.orderedList ? 'var(--bg-tertiary)' : 'transparent',
          color: state.orderedList ? 'var(--accent)' : 'inherit',
        }}
      >
        <ListOrdered size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      <button
        onClick={() => {
          if (editor.isActive('listItem')) {
            const hasMarginLeft = editor.state.selection.$from.node().attrs.marginLeft
            if (hasMarginLeft) {
              editor.chain().focus().outdent().run()
            } else if (editor.can().liftListItem('listItem')) {
              editor.chain().focus().liftListItem('listItem').run()
            }
          } else {
            editor.chain().focus().outdent().run()
          }
        }}
        className="btn-icon"
        title="Decrease Indent"
        type="button"
        style={{
          backgroundColor: 'transparent',
          color: 'inherit',
        }}
      >
        <Outdent size={16} />
      </button>
      <button
        onClick={() => {
          if (editor.isActive('listItem')) {
            if (editor.can().sinkListItem('listItem')) {
              editor.chain().focus().sinkListItem('listItem').run()
            } else {
              editor.chain().focus().indent().run()
            }
          } else {
            editor.chain().focus().indent().run()
          }
        }}
        className="btn-icon"
        title="Increase Indent"
        type="button"
        style={{
          backgroundColor: 'transparent',
          color: 'inherit',
        }}
      >
        <Indent size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      <button
        onClick={() => editor.chain().focus().toggleBlockquote().run()}
        className={`btn-icon ${state.blockquote ? 'active' : ''}`}
        title="Blockquote"
        type="button"
        style={{
          backgroundColor: state.blockquote ? 'var(--bg-tertiary)' : 'transparent',
          color: state.blockquote ? 'var(--accent)' : 'inherit',
        }}
      >
        <Quote size={16} />
      </button>
      <button
        onClick={() => editor.chain().focus().toggleCode().run()}
        className={`btn-icon ${state.code ? 'active' : ''}`}
        title="Inline Code"
        type="button"
        style={{
          backgroundColor: state.code ? 'var(--bg-tertiary)' : 'transparent',
          color: state.code ? 'var(--accent)' : 'inherit',
        }}
      >
        <Code size={16} />
      </button>

      <div style={{ width: '1px', height: '18px', backgroundColor: 'var(--border-color)', margin: '0 4px' }} />

      {/* Tables (docs/features/tables.md): insert one; inside one, add or remove rows and columns. */}
      <button
        onClick={() => editor.chain().focus().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run()}
        disabled={state.inTable}
        className="btn-icon"
        title="Insert Table"
        type="button"
        style={{ backgroundColor: 'transparent', color: 'inherit', opacity: state.inTable ? 0.35 : 1 }}
      >
        <TableIcon size={16} />
      </button>
      {state.inTable && ([
        { title: 'Add Row Below', icon: <BetweenHorizontalEnd size={16} />, run: () => editor.chain().focus().addRowAfter().run() },
        { title: 'Add Column Right', icon: <BetweenVerticalEnd size={16} />, run: () => editor.chain().focus().addColumnAfter().run() },
        { title: 'Delete Row', icon: <TableRowsSplit size={16} />, run: () => editor.chain().focus().deleteRow().run() },
        { title: 'Delete Column', icon: <TableColumnsSplit size={16} />, run: () => editor.chain().focus().deleteColumn().run() },
        { title: 'Delete Table', icon: <Grid2x2X size={16} />, run: () => editor.chain().focus().deleteTable().run() },
      ].map(action => (
        <button
          key={action.title}
          onClick={action.run}
          className="btn-icon"
          title={action.title}
          type="button"
          style={{ backgroundColor: 'transparent', color: 'inherit' }}
        >
          {action.icon}
        </button>
      )))}
    </div>
  )
}

export type EditorQuickAction = 'rewrite' | 'shorten' | 'expand' | 'grammar'

interface EditorBubbleContentProps {
  editor: Editor
  onResolveDiff: (diffId: string, action: DiffAction) => void
  onQuickAction: (action: EditorQuickAction) => void
}

/**
 * What the floating bubble menu shows: Accept / Reject while the caret or
 * selection is inside a pending change, the selection's quick actions
 * otherwise. Rendered as the child of <BubbleMenu>, which owns the element,
 * its position and when it is shown.
 */
export const EditorBubbleContent: React.FC<EditorBubbleContentProps> = ({ editor, onResolveDiff, onQuickAction }) => {
  const { inDiff, diffId } = useEditorState({ editor, selector: selectBubbleState })

  if (inDiff) {
    return (
      <div style={{ display: 'flex', alignItems: 'center', gap: '8px', padding: '2px 6px' }}>
        <span style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', marginRight: '4px' }}>Edit:</span>
        <button
          onClick={() => onResolveDiff(diffId, 'accept')}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '4px',
            padding: '4px 8px',
            fontSize: '0.8rem',
            color: '#10b981',
            border: 'none',
            background: 'transparent',
            cursor: 'pointer',
            borderRadius: '4px',
          }}
          onMouseEnter={(e) => e.currentTarget.style.backgroundColor = 'rgba(16, 185, 129, 0.1)'}
          onMouseLeave={(e) => e.currentTarget.style.backgroundColor = 'transparent'}
          title="Accept change"
          type="button"
        >
          <Check size={14} /> Accept
        </button>
        <button
          onClick={() => onResolveDiff(diffId, 'reject')}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '4px',
            padding: '4px 8px',
            fontSize: '0.8rem',
            color: '#ef4444',
            border: 'none',
            background: 'transparent',
            cursor: 'pointer',
            borderRadius: '4px',
          }}
          onMouseEnter={(e) => e.currentTarget.style.backgroundColor = 'rgba(239, 68, 68, 0.1)'}
          onMouseLeave={(e) => e.currentTarget.style.backgroundColor = 'transparent'}
          title="Reject change"
          type="button"
        >
          <X size={14} /> Reject
        </button>
      </div>
    )
  }

  // Normal text selection formatting & quick actions toolbar
  return (
    <div style={{ display: 'flex', gap: '4px', alignItems: 'center' }}>
      <button
        onClick={() => {
          const { from, to, empty } = editor.state.selection
          const text = empty ? '' : editor.state.doc.textBetween(from, to, ' ')
          window.dispatchEvent(new CustomEvent('open-image-gen', { detail: text }))
        }}
        className="btn-icon"
        title="Generate image from selection"
        type="button"
        style={{
          background: 'var(--accent)',
          color: 'var(--accent-text)',
          borderRadius: '6px',
          padding: '4px 8px',
          display: 'flex',
          alignItems: 'center',
          gap: '4px',
          fontSize: '0.78rem',
          fontWeight: 600,
          border: 'none',
        }}
      >
        <Wand2 size={13} />
        Gen Image
      </button>
      <div style={{ width: '1px', height: '16px', backgroundColor: 'var(--border-color)' }} />
      <button
        onClick={() => onQuickAction('rewrite')}
        className="btn-icon"
        title="Polish selection"
        type="button"
      >
        <Sparkles size={16} style={{ color: 'var(--accent)' }} />
      </button>
      <button
        onClick={() => onQuickAction('shorten')}
        className="btn-icon"
        title="Shorten text"
        type="button"
      >
        <ArrowDownToLine size={16} />
      </button>
      <button
        onClick={() => onQuickAction('expand')}
        className="btn-icon"
        title="Expand text"
        type="button"
      >
        <ArrowUpFromLine size={16} />
      </button>
      <button
        onClick={() => onQuickAction('grammar')}
        className="btn-icon"
        title="Fix grammar & spelling"
        type="button"
      >
        <Languages size={16} />
      </button>
    </div>
  )
}
