import React, { memo, useRef, useState } from 'react'
import { Plus, Trash2, BookOpen, ChevronLeft, Upload, ShieldAlert, Book, Library, GripVertical, ChevronUp, ChevronDown, Pin } from 'lucide-react'
import { useShallow } from 'zustand/react/shallow'
import { useAppStore } from '../store/useAppStore'
import { importedFileToChapters, importedFileToHtml, MAX_IMPORT_BYTES, type ImportedChapter } from '../utils/chapterImport'
import { AttachmentsSection } from './AttachmentsSection'
import { BookManagerModal } from './BookManagerModal'
import { useTranslation } from '../i18n'
import { SIDEBAR_WIDTH, clampSize, loadPersistedSize, savePersistedSize } from '../utils/layoutPrefs'

/**
 * Reads the file an import input picked and hands over its text. A file over
 * the size limit is refused before it is read. The input is left as it is:
 * the caller clears it once the text has been used.
 */
function readImportFile(e: React.ChangeEvent<HTMLInputElement>, onText: (file: File, text: string) => void) {
  const files = e.target.files
  if (!files || files.length === 0) return

  const file = files[0]

  if (file.size > MAX_IMPORT_BYTES) {
    alert('File is too large. Please select a file smaller than 10MB.')
    return
  }

  const reader = new FileReader()

  reader.onload = (event) => {
    const text = event.target?.result as string
    if (typeof text !== 'string') return
    onText(file, text)
  }

  reader.readAsText(file)
}

/** Asks before "Replace All Chapters" discards the book's chapters for the `count` imported ones. */
function ReplaceChaptersConfirm({ count, onCancel, onConfirm }: { count: number; onCancel: () => void; onConfirm: () => void }) {
  const { t } = useTranslation()
  return (
    <div className="modal-overlay" onClick={onCancel}>
      <div 
        className="modal-content glass-panel" 
        onClick={(e) => e.stopPropagation()}
        style={{
          border: '1px solid var(--border-color)',
          backgroundColor: 'var(--bg-secondary)',
          color: 'var(--text-primary)',
          maxWidth: '420px',
          padding: '1.5rem',
          textAlign: 'left'
        }}
      >
        <div className="modal-header" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', borderBottom: '1px solid var(--border-color)', paddingBottom: '0.75rem' }}>
          <ShieldAlert size={20} style={{ color: 'var(--accent)' }} />
          <h3 style={{ margin: 0, fontSize: '1.1rem', fontWeight: 600 }}>{t.sidebar.replaceAllTitle}</h3>
        </div>
        <div className="modal-body" style={{ margin: '1rem 0', fontSize: '0.9rem', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
          <p>This action will permanently delete all existing chapters in this project and replace them with the <strong>{count}</strong> imported chapter(s).</p>
          <p style={{ marginTop: '0.5rem', color: 'var(--text-muted)', fontSize: '0.8rem' }}>{t.sidebar.replaceAllNotice}</p>
        </div>
        <div className="modal-footer" style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.75rem', paddingTop: '0.75rem', borderTop: '1px solid var(--border-color)' }}>
          <button 
            onClick={onCancel} 
            className="btn-secondary"
            style={{ padding: '0.4rem 1rem', fontSize: '0.85rem' }}
            type="button"
          >
            {t.app.dismiss}
          </button>
          <button 
            onClick={onConfirm} 
            className="btn-primary"
            style={{ padding: '0.4rem 1rem', fontSize: '0.85rem' }}
            type="button"
          >
            {t.sidebar.confirmReplace}
          </button>
        </div>
      </div>
    </div>
  )
}

const ChaptersSidebarImpl: React.FC = () => {
  const { t } = useTranslation()

  // Desktop width, drag-adjustable and persisted.
  const [sidebarWidth, setSidebarWidth] = useState(() =>
    loadPersistedSize(SIDEBAR_WIDTH.key, SIDEBAR_WIDTH.fallback, SIDEBAR_WIDTH.bounds))
  const [isResizingSidebar, setIsResizingSidebar] = useState(false)
  const sidebarDrag = useRef<{ startX: number; startWidth: number } | null>(null)
  const {
    documents,
    activeDocumentId,
    isSidebarOpen,
    setActiveDocumentId,
    addDocument,
    importAllDocuments,
    reorderDocuments,
    deleteDocument,
    toggleSidebar,
    bookTitle,
    setBookTitle,
    user,
    setDocumentPinned,
    isStreaming
  } = useAppStore(useShallow(s => ({
    documents: s.documents,
    activeDocumentId: s.activeDocumentId,
    isSidebarOpen: s.isSidebarOpen,
    setActiveDocumentId: s.setActiveDocumentId,
    addDocument: s.addDocument,
    importAllDocuments: s.importAllDocuments,
    reorderDocuments: s.reorderDocuments,
    deleteDocument: s.deleteDocument,
    toggleSidebar: s.toggleSidebar,
    bookTitle: s.bookTitle,
    setBookTitle: s.setBookTitle,
    user: s.user,
    setDocumentPinned: s.setDocumentPinned,
    isStreaming: s.isStreaming,
  })))

  const [showReplaceConfirm, setShowReplaceConfirm] = useState(false)
  const [pendingChapters, setPendingChapters] = useState<ImportedChapter[]>([])
  const [localBookTitle, setLocalBookTitle] = useState(bookTitle)
  // Keep the local editing buffer in sync with global store changes (e.g. if
  // updated via storage) using the "adjust state during render" pattern from
  // the React docs, which avoids a cascading setState-in-effect.
  const [prevBookTitle, setPrevBookTitle] = useState(bookTitle)
  if (bookTitle !== prevBookTitle) {
    setPrevBookTitle(bookTitle)
    setLocalBookTitle(bookTitle)
  }

  const [showBookManager, setShowBookManager] = useState(false)
  const [draggedIndex, setDraggedIndex] = useState<number | null>(null)
  const [dragOverIndex, setDragOverIndex] = useState<number | null>(null)

  const fileInputRef = useRef<HTMLInputElement>(null)
  const replaceFileInputRef = useRef<HTMLInputElement>(null)

  const handleDragStart = (e: React.DragEvent, index: number) => {
    setDraggedIndex(index)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', String(index))
  }

  const handleDragOver = (e: React.DragEvent, index: number) => {
    e.preventDefault()
    if (dragOverIndex !== index) {
      setDragOverIndex(index)
    }
  }

  const handleDragEnd = () => {
    setDraggedIndex(null)
    setDragOverIndex(null)
  }

  const handleDrop = (e: React.DragEvent, targetIndex: number) => {
    e.preventDefault()
    if (draggedIndex === null || draggedIndex === targetIndex) {
      handleDragEnd()
      return
    }

    const reordered = [...documents]
    const [removed] = reordered.splice(draggedIndex, 1)
    reordered.splice(targetIndex, 0, removed)
    reorderDocuments(reordered)
    handleDragEnd()
  }

  /** Swap a chapter with its neighbour above (-1) or below (+1); nothing at either end of the book. */
  const moveChapter = (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= documents.length) return
    const reordered = [...documents]
    const temp = reordered[index]
    reordered[index] = reordered[target]
    reordered[target] = temp
    reorderDocuments(reordered)
  }

  // A new chapter goes right after the open one, not at the end of the book.
  const handleAddDoc = () => {
    const at = documents.findIndex(d => d.id === activeDocumentId)
    const chapterNum = (at >= 0 ? at + 1 : documents.length) + 1
    addDocument(`Chapter ${chapterNum}: Untitled`, undefined, { afterId: activeDocumentId || undefined })
  }

  const handleImportClick = () => {
    fileInputRef.current?.click()
  }

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    readImportFile(e, (file, text) => {
      const { title, html } = importedFileToHtml(file.name, text)
      addDocument(title, html, { afterId: activeDocumentId || undefined })

      // Reset the file input so the same file name can be imported consecutively if needed
      if (fileInputRef.current) {
        fileInputRef.current.value = ''
      }
    })
  }

  const handleReplaceClick = () => {
    replaceFileInputRef.current?.click()
  }

  const handleReplaceFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    readImportFile(e, (file, text) => {
      setPendingChapters(importedFileToChapters(file.name, text))
      setShowReplaceConfirm(true)

      // Reset the file input
      if (replaceFileInputRef.current) {
        replaceFileInputRef.current.value = ''
      }
    })
  }

  const endSidebarResize = () => {
    if (!sidebarDrag.current) return
    sidebarDrag.current = null
    setIsResizingSidebar(false)
    setSidebarWidth(current => {
      savePersistedSize(SIDEBAR_WIDTH.key, current, SIDEBAR_WIDTH.bounds)
      return current
    })
  }

  // The three book-level buttons under the chapter list: held while a turn runs.
  const footerButtonStyle: React.CSSProperties = {
    width: '100%',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    gap: '0.5rem',
    fontSize: '0.85rem',
    padding: '0.6rem',
    opacity: isStreaming ? 0.5 : 1,
    cursor: isStreaming ? 'not-allowed' : 'pointer'
  }

  return (
    <aside
      className={`chapters-sidebar ${isSidebarOpen ? '' : 'collapsed'} ${isResizingSidebar ? 'resizing' : ''}`}
      style={{ ['--chapters-width' as string]: `${sidebarWidth}px` }}
    >
      <div
        className={`sidebar-resize-handle ${isResizingSidebar ? 'active' : ''}`}
        onPointerDown={(e) => {
          e.preventDefault()
          sidebarDrag.current = { startX: e.clientX, startWidth: sidebarWidth }
          setIsResizingSidebar(true)
          ;(e.target as HTMLElement).setPointerCapture(e.pointerId)
        }}
        onPointerMove={(e) => {
          if (!sidebarDrag.current) return
          setSidebarWidth(clampSize(
            sidebarDrag.current.startWidth + (e.clientX - sidebarDrag.current.startX),
            SIDEBAR_WIDTH.bounds
          ))
        }}
        onPointerUp={endSidebarResize}
        onPointerCancel={endSidebarResize}
      />
      <div className="sidebar-header">
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
          <BookOpen size={16} style={{ color: 'var(--text-secondary)' }} />
          <h2>Chapters</h2>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.25rem' }}>          <button
            onClick={toggleSidebar}
            className="btn-icon"
            title={t.sidebar.collapse}
            type="button"
            style={{ padding: '0.25rem' }}
          >
            <ChevronLeft size={16} />
          </button>
        </div>
      </div>

      <div style={{ padding: '0.6rem 1rem', borderBottom: '1px solid var(--border-color)', display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
        <div className="canvas-title-wrapper" style={{ flex: 1, opacity: isStreaming ? 0.6 : 1 }}>
          <Book size={16} style={{ color: 'var(--text-secondary)', flexShrink: 0 }} />
          <input
            type="text"
            value={localBookTitle}
            onChange={(e) => setLocalBookTitle(e.target.value)}
            onBlur={() => setBookTitle(localBookTitle)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                setBookTitle(localBookTitle)
                e.currentTarget.blur()
              }
            }}
            placeholder={t.sidebar.untitledBook}
            className="canvas-title-input"
            title={t.sidebar.bookTitlePlaceholder}
            disabled={isStreaming}
            style={{
              fontSize: '0.95rem',
              fontWeight: 600,
              padding: '0.2rem 0.4rem',
              height: 'auto',
              cursor: isStreaming ? 'not-allowed' : 'text'
            }}
          />
        </div>
        {user && (
          <button
            onClick={() => {
              if (isStreaming) return
              setShowBookManager(true)
            }}
            disabled={isStreaming}
            className="btn-icon"
            title={isStreaming ? t.sidebar.manageBooksLocked : t.sidebar.manageBooks}
            type="button"
            style={{ 
              padding: '0.25rem', 
              flexShrink: 0,
              opacity: isStreaming ? 0.5 : 1,
              cursor: isStreaming ? 'not-allowed' : 'pointer'
            }}
          >
            <Library size={16} />
          </button>
        )}
      </div>

      <div className="chapters-list">
        {documents.map((doc, idx) => {
          const isActive = doc.id === activeDocumentId
          const isDragging = idx === draggedIndex
          const isDragOver = idx === dragOverIndex && draggedIndex !== null && draggedIndex !== idx
          const dragOverClass = isDragOver ? (draggedIndex > idx ? 'drag-over-above' : 'drag-over-below') : ''
          
          return (
            <div
              key={doc.id}
              // Switching is allowed while the assistant writes: every write
              // targets its chapter by id, and the live preview follows the
              // chapter it belongs to (agentic_chat_loop.md D2). Only the
              // chapter it is writing into is read-only; the user may edit
              // the others, and a write to one they changed meanwhile is
              // refused and redone (§0.4).
              onClick={() => setActiveDocumentId(doc.id)}
              className={`chapter-item ${isActive ? 'active' : ''} ${isDragging ? 'dragging' : ''} ${dragOverClass}`}
              style={{ cursor: 'pointer' }}
              title={doc.title}
              // Reordering stays blocked: the model names chapters by their
              // number in the index it was sent, and a reorder mid-turn would
              // point those numbers at other chapters.
              draggable={!isStreaming}
              onDragStart={(e) => handleDragStart(e, idx)}
              onDragOver={(e) => handleDragOver(e, idx)}
              onDragEnd={handleDragEnd}
              onDrop={(e) => handleDrop(e, idx)}
            >
              <div 
                className="chapter-grip"
                title={isStreaming ? t.sidebar.dragLocked : t.sidebar.dragToReorder}
                draggable={false}
              >
                <GripVertical size={13} />
              </div>

              {doc.pinned && (
                <span className="chapter-pin-mark" title={t.sidebar.pinnedHint}><Pin size={12} /></span>
              )}
              <span className="chapter-title">{doc.title || 'Untitled Chapter'}</span>
              
              <div
                className="chapter-actions"
                onClick={(e) => e.stopPropagation()}
                onDragStart={(e) => e.stopPropagation()}
              >
                <button
                  onClick={() => setDocumentPinned(doc.id, !doc.pinned)}
                  className={`btn-icon chapter-action-btn${doc.pinned ? ' pinned' : ''}`}
                  title={doc.pinned ? t.sidebar.unpinChapter : t.sidebar.pinChapter}
                  aria-pressed={Boolean(doc.pinned)}
                  type="button"
                  style={{ padding: '0.15rem' }}
                >
                  <Pin size={13} />
                </button>
                <button
                  onClick={() => moveChapter(idx, -1)}
                  disabled={idx === 0 || isStreaming}
                  className="btn-icon chapter-action-btn move-up"
                  title={t.sidebar.moveUp}
                  type="button"
                  style={{ padding: '0.15rem' }}
                >
                  <ChevronUp size={13} />
                </button>
                <button
                  onClick={() => moveChapter(idx, 1)}
                  disabled={idx === documents.length - 1 || isStreaming}
                  className="btn-icon chapter-action-btn move-down"
                  title={t.sidebar.moveDown}
                  type="button"
                  style={{ padding: '0.15rem' }}
                >
                  <ChevronDown size={13} />
                </button>
                <button
                  onClick={() => {
                    if (confirm(t.sidebar.deleteChapterConfirm.replace('{title}', doc.title))) {
                      deleteDocument(doc.id)
                    }
                  }}
                  disabled={isStreaming}
                  className="btn-icon chapter-action-btn delete"
                  title={t.sidebar.deleteChapter}
                  type="button"
                  style={{ padding: '0.15rem' }}
                >
                  <Trash2 size={13} />
                </button>
              </div>
            </div>
          )
        })}
      </div>

      <AttachmentsSection />

      <div style={{ padding: '1rem', borderTop: '1px solid var(--border-color)', display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
        <button
          onClick={handleAddDoc}
          disabled={isStreaming}
          className="btn-primary"
          style={footerButtonStyle}
          type="button"
        >
          <Plus size={16} /> {t.sidebar.newChapter}
        </button>
        <button
          onClick={handleImportClick}
          disabled={isStreaming}
          className="btn-secondary"
          style={footerButtonStyle}
          type="button"
        >
          <Upload size={16} /> {t.sidebar.importChapter}
        </button>
        <button
          onClick={handleReplaceClick}
          disabled={isStreaming}
          className="btn-secondary"
          style={footerButtonStyle}
          type="button"
        >
          <Upload size={16} /> {t.sidebar.replaceAllChapters}
        </button>
        <input
          type="file"
          ref={fileInputRef}
          onChange={handleFileChange}
          accept=".html,.htm,.md,.markdown,.txt"
          style={{ display: 'none' }}
        />
        <input
          type="file"
          ref={replaceFileInputRef}
          onChange={handleReplaceFileChange}
          accept=".html,.htm,.md,.markdown,.txt"
          style={{ display: 'none' }}
        />
      </div>

      {showReplaceConfirm && (
        <ReplaceChaptersConfirm
          count={pendingChapters.length}
          onCancel={() => setShowReplaceConfirm(false)}
          onConfirm={() => {
            importAllDocuments(pendingChapters)
            setShowReplaceConfirm(false)
            setPendingChapters([])
          }}
        />
      )}

      <BookManagerModal open={showBookManager} onClose={() => setShowBookManager(false)} />

    </aside>
  )
}

// memo() around a named declaration, not an inline function: the react-hooks
// lint rules do not look inside a component written as memo(function …).
export const ChaptersSidebar = memo(ChaptersSidebarImpl)
