import { memo, useRef, useState } from 'react'
import { History, Cloud, CloudOff, CloudUpload, Wand2, RefreshCw, Save, Download, BookOpen, Sparkles } from 'lucide-react'
import { useShallow } from 'zustand/react/shallow'
import { useAppStore } from '../store/useAppStore'
import type { CanvasDocument } from '../store/useAppStore'
import { useTranslation } from '../i18n'
import { exportDocument } from '../utils/export'
import { headerRenameCommit, headingUnderReview } from '../utils/titleSync'
import { polishOffered } from '../utils/runDefaults'
import type { LayoutMode } from '../utils/layoutMode'

type ExportFormat = Parameters<typeof exportDocument>[0]

const EXPORT_FORMATS: { format: ExportFormat; label: string }[] = [
  { format: 'html', label: 'HTML (.html)' },
  { format: 'markdown', label: 'Markdown (.md)' },
  { format: 'txt', label: 'Plain Text (.txt)' },
]

interface CanvasHeaderProps {
  activeDoc: Pick<CanvasDocument, 'title' | 'content'>
  layoutMode: LayoutMode
  saveStatus: 'saved' | 'unsaved'
  forceSave: () => void
  triggerUnsaved: () => void
  isHistoryOpen: boolean
  setIsHistoryOpen: (open: boolean) => void
  onOpenImageGen: (selectedText: string) => void
}

/**
 * Canvas panel header: document title input plus the actions row (local save
 * status, server sync status, version history toggle, image generation, and
 * the export dropdown). Extracted from App.tsx unchanged (same DOM/classes);
 * save-status state stays in App because the editor and chat flows drive it.
 */
function CanvasHeaderImpl({
  activeDoc,
  layoutMode,
  saveStatus,
  forceSave,
  triggerUnsaved,
  isHistoryOpen,
  setIsHistoryOpen,
  onOpenImageGen
}: CanvasHeaderProps) {
  const { t } = useTranslation()
  const {
    updateActiveDocument,
    isStreaming,
    selectedText,
    bookTitle,
    serverSaveStatus,
    syncToServer,
    activeDocumentId,
    requestPolish,
    activeProvider,
    providerConfigs
  } = useAppStore(useShallow(s => ({
    updateActiveDocument: s.updateActiveDocument,
    isStreaming: s.isStreaming,
    selectedText: s.selectedText,
    bookTitle: s.bookTitle,
    serverSaveStatus: s.serverSaveStatus,
    syncToServer: s.syncToServer,
    activeDocumentId: s.activeDocumentId,
    requestPolish: s.requestPolish,
    activeProvider: s.activeProvider,
    providerConfigs: s.providerConfigs,
  })))

  const [isExportDropdownOpen, setIsExportDropdownOpen] = useState(false)
  // The title IS the leading <h1> (utils/titleSync); while that heading has a change
  // under review the chapter cannot be renamed — the review decides the heading first.
  const headingPending = headingUnderReview(activeDoc.content)
  const [renameRefusedShown, setRenameRefusedShown] = useState(false)
  // The title when the input took focus: leaving it without a rename must not rewrite a
  // chapter's mismatched <h1> (nothing is migrated, utils/titleSync).
  const titleAtFocus = useRef<string | null>(null)

  // Export document handler. The book's chapters are read at the click: this
  // header shows none of them, so it does not subscribe to the list.
  const handleExport = (format: ExportFormat, exportAll: boolean) => {
    exportDocument(format, exportAll, useAppStore.getState().documents, activeDoc, bookTitle)
  }

  // One menu entry per format, for the open chapter or for the whole book.
  const exportButtons = (exportAll: boolean) => EXPORT_FORMATS.map(({ format, label }) => (
    <button
      key={format}
      onClick={() => {
        handleExport(format, exportAll)
        setIsExportDropdownOpen(false)
      }}
      className="dropdown-item"
      type="button"
      style={{ paddingLeft: '12px' }}
    >
      {label}
    </button>
  ))

  return (
    <div className="canvas-header">
      <div className="canvas-title-wrapper">
        <BookOpen size={16} style={{ color: 'var(--text-secondary)' }} />
        <input
          type="text"
          value={activeDoc.title}
          onChange={e => {
            triggerUnsaved()
            updateActiveDocument({ title: e.target.value })
          }}
          readOnly={headingPending}
          aria-describedby={headingPending ? 'title-heading-pending' : undefined}
          onClick={() => setRenameRefusedShown(headingPending)}
          onKeyDownCapture={() => setRenameRefusedShown(headingPending)}
          onFocus={() => { titleAtFocus.current = activeDoc.title }}
          onBlur={() => {
            setRenameRefusedShown(false)
            const commit = headerRenameCommit(activeDoc.content, titleAtFocus.current, activeDoc.title)
            const before = titleAtFocus.current
            titleAtFocus.current = null
            // Rename → heading linkage, the other half of title-follows-h1
            // (utils/titleSync): committing a rename rewrites a leading <h1>
            // so the two never disagree. On commit, not per keystroke — a
            // content update re-parses the whole document in the editor.
            if (commit === null) return
            if (commit.keepVersion) useAppStore.getState().createVersionSnapshot(`Auto-save before renaming "${before}"`)
            updateActiveDocument({ content: commit.content })
          }}
          onKeyDown={e => {
            if (e.key === 'Enter') e.currentTarget.blur()
          }}
          className="canvas-title-input"
          placeholder="Untitled Document"
          title="Document Title"
          disabled={isStreaming}
          style={{
            cursor: isStreaming ? 'not-allowed' : 'text',
            opacity: isStreaming ? 0.6 : 1
          }}
        />
        {headingPending && (
          <span id="title-heading-pending" className={renameRefusedShown ? 'title-rename-refused' : 'visually-hidden'} role="status">
            {t.app.renameHeadingPending}
          </span>
        )}
      </div>

      <div className="canvas-actions">
        {/* Local Save Status Button */}
        <button
          onClick={() => {
            if (saveStatus === 'unsaved') {
              forceSave()
            }
          }}
          className={`btn-icon ${saveStatus === 'unsaved' ? 'is-dirty' : ''}`}
          title={
            saveStatus === 'unsaved'
              ? 'Unsaved changes in browser (autosaving locally...)'
              : 'All edits saved to local browser storage'
          }
          type="button"
          style={{
            color: saveStatus === 'unsaved' ? 'var(--accent)' : 'var(--text-muted)',
            cursor: saveStatus === 'unsaved' ? 'pointer' : 'default',
          }}
        >
          {saveStatus === 'unsaved' ? (
            <RefreshCw size={18} className="animate-spin" />
          ) : (
            <Save size={18} />
          )}
        </button>

        {/* Server Sync Status Indicator */}
        <button
          onClick={() => {
            if (serverSaveStatus === 'failed') {
              syncToServer()
            }
          }}
          className={`btn-icon ${serverSaveStatus === 'saving' ? 'is-dirty' : ''} ${serverSaveStatus === 'failed' ? 'has-error' : ''}`}
          title={
            serverSaveStatus === 'saved'
              ? 'All changes synced to cloud server'
              : serverSaveStatus === 'saving'
              ? 'Syncing changes to cloud server...'
              : serverSaveStatus === 'failed'
              ? 'Sync failed (server offline). Click to retry.'
              : 'Local-only mode (log in to sync with cloud)'
          }
          type="button"
          style={{
            color:
              serverSaveStatus === 'saved'
                ? 'var(--text-muted)'
                : serverSaveStatus === 'saving'
                ? 'var(--accent)'
                : serverSaveStatus === 'failed'
                ? 'var(--diff-remove-text)'
                : 'var(--text-muted)',
            cursor: serverSaveStatus === 'failed' ? 'pointer' : 'default',
            opacity: serverSaveStatus === 'local-only' ? 0.4 : 1,
          }}
        >
          {serverSaveStatus === 'saving' ? (
            <CloudUpload size={18} className="animate-pulse" />
          ) : serverSaveStatus === 'failed' ? (
            <CloudOff size={18} />
          ) : serverSaveStatus === 'local-only' ? (
            <CloudOff size={18} />
          ) : (
            <Cloud size={18} />
          )}
        </button>

        <button
          onClick={() => setIsHistoryOpen(!isHistoryOpen)}
          className={`btn-icon ${isHistoryOpen ? 'active' : ''}`}
          title={t.app.historyToggle}
          type="button"
          style={{ color: isHistoryOpen ? 'var(--accent)' : 'inherit' }}
        >
          <History size={18} />
        </button>

        {/* Polish (agentic_chat_loop.md D9): only ever on the user's request, and only with a
            polish model other than the chat model (utils/runDefaults polishOffered). */}
        {polishOffered(activeProvider, providerConfigs[activeProvider]) && <button
          onClick={() => requestPolish(activeDocumentId)}
          className="btn-icon"
          title={t.app.polishHint}
          type="button"
          disabled={isStreaming || !activeDoc.content}
          style={{
            borderRadius: '7px',
            padding: '5px 10px',
            display: 'flex',
            alignItems: 'center',
            gap: '5px',
            fontSize: '0.78rem',
            fontWeight: 600,
            border: '1px solid var(--border-color)',
            opacity: isStreaming ? 0.5 : 1,
            cursor: isStreaming ? 'not-allowed' : 'pointer'
          }}
        >
          <Sparkles size={14} />
          {layoutMode !== 'portrait' && t.app.polish}
        </button>}

        {/* Generate Image Button */}
        <button
          onClick={() => onOpenImageGen(selectedText || '')}
          className="btn-icon"
          title="Generate image with AI (uses selected text as prompt)"
          type="button"
          style={{
            background: 'var(--accent)',
            color: 'var(--accent-text)',
            borderRadius: '7px',
            padding: '5px 10px',
            display: 'flex',
            alignItems: 'center',
            gap: '5px',
            fontSize: '0.78rem',
            fontWeight: 600,
            border: 'none',
            boxShadow: 'var(--shadow-sm)',
          }}
        >
          <Wand2 size={14} />
          {layoutMode !== 'portrait' && 'Gen Image'}
        </button>

        {/* Export Dropdown relative wrapper */}
        <div style={{ position: 'relative', display: 'inline-block' }}>
          <button
            onClick={() => setIsExportDropdownOpen(!isExportDropdownOpen)}
            className={`btn-icon ${isExportDropdownOpen ? 'active' : ''}`}
            title={t.app.exportDoc}
            type="button"
            id="export-dropdown-trigger"
          >
            <Download size={18} />
          </button>
          {isExportDropdownOpen && (
            <div
              className="glass-panel dropdown-menu"
              style={{
                position: 'absolute',
                right: 0,
                top: 'calc(100% + 6px)',
                display: 'flex',
                flexDirection: 'column',
                width: '200px',
                borderRadius: '8px',
                boxShadow: 'var(--shadow-lg)',
                zIndex: 30,
                padding: '6px'
              }}
            >
              <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)', padding: '4px 8px', fontWeight: 600 }}>Active Chapter</div>
              {exportButtons(false)}

              <div style={{ height: '1px', backgroundColor: 'var(--border-color)', margin: '4px 0' }} />

              <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)', padding: '4px 8px', fontWeight: 600 }}>All Chapters (Combined)</div>
              {exportButtons(true)}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

// memo() around a named declaration, not an inline function: the react-hooks
// lint rules do not look inside a component written as memo(function …).
export const CanvasHeader = memo(CanvasHeaderImpl)
