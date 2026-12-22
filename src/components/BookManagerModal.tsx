import React, { useState } from 'react'
import { Plus, Trash2, Library, RefreshCw, X, Check } from 'lucide-react'
import { useAppStore } from '../store/useAppStore'
import { useTranslation } from '../i18n'

interface BookManagerModalProps {
  open: boolean
  onClose: () => void
}

/**
 * The account's books on the server: open another, create one, delete one.
 *
 * Always mounted by the chapters sidebar and rendering nothing while closed:
 * the create form's text and the row being opened or deleted are kept across
 * closing and reopening, and a switch or delete still in flight finishes
 * against this component's state.
 */
export const BookManagerModal: React.FC<BookManagerModalProps> = ({ open, onClose }) => {
  const { t } = useTranslation()
  const user = useAppStore(s => s.user)
  const activeBookId = useAppStore(s => s.activeBookId)
  const availableBooks = useAppStore(s => s.availableBooks)
  const isLoadingBooks = useAppStore(s => s.isLoadingBooks)
  const fetchAvailableBooks = useAppStore(s => s.fetchAvailableBooks)
  const createNewBook = useAppStore(s => s.createNewBook)
  const switchBook = useAppStore(s => s.switchBook)
  const deleteBook = useAppStore(s => s.deleteBook)

  const [showCreateForm, setShowCreateForm] = useState(false)
  const [newBookName, setNewBookName] = useState('')
  const [switchingBookId, setSwitchingBookId] = useState<string | null>(null)
  const [deletingBookId, setDeletingBookId] = useState<string | null>(null)
  const [isCreating, setIsCreating] = useState(false)

  React.useEffect(() => {
    if (open && user) {
      fetchAvailableBooks()
    }
  }, [open, user, fetchAvailableBooks])

  const handleCreateBook = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!newBookName.trim()) return
    setIsCreating(true)
    try {
      await createNewBook(newBookName.trim())
      setNewBookName('')
      setShowCreateForm(false)
    } catch (err) {
      console.error('Failed to create book:', err)
    } finally {
      setIsCreating(false)
    }
  }

  if (!open) return null

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div
        className="modal-content glass-panel"
        onClick={(e) => e.stopPropagation()}
        style={{
          border: '1px solid var(--border-color)',
          backgroundColor: 'var(--bg-secondary)',
          color: 'var(--text-primary)',
          maxWidth: '480px',
          padding: '1.5rem',
          textAlign: 'left'
        }}
      >
        <div className="modal-header" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', borderBottom: '1px solid var(--border-color)', paddingBottom: '0.75rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <Library size={18} style={{ color: 'var(--accent)' }} />
            <h3 style={{ margin: 0, fontSize: '1.1rem', fontWeight: 600 }}>{t.sidebar.manageBooks}</h3>
          </div>
          <button
            onClick={onClose}
            className="btn-icon"
            title={t.sidebar.close}
            type="button"
            style={{ padding: '0.25rem' }}
          >
            <X size={16} />
          </button>
        </div>

        <div className="modal-body" style={{ margin: '1rem 0', display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          {showCreateForm ? (
            <form onSubmit={handleCreateBook} style={{ display: 'flex', gap: '0.5rem' }}>
              <input
                type="text"
                placeholder={t.sidebar.bookTitlePlaceholder}
                value={newBookName}
                onChange={(e) => setNewBookName(e.target.value)}
                className="form-input"
                style={{ flex: 1, padding: '0.4rem 0.6rem', fontSize: '0.85rem' }}
                required
                autoFocus
              />
              <button type="submit" className="btn-primary" disabled={isCreating} style={{ padding: '0.4rem 1rem', fontSize: '0.85rem' }}>
                {isCreating ? <RefreshCw size={14} className="animate-spin" /> : 'Create'}
              </button>
              <button type="button" onClick={() => setShowCreateForm(false)} className="btn-secondary" style={{ padding: '0.4rem 0.6rem' }}>
                <X size={14} />
              </button>
            </form>
          ) : (
            <button
              onClick={() => setShowCreateForm(true)}
              className="btn-secondary"
              style={{
                width: '100%',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: '0.5rem',
                fontSize: '0.85rem',
                padding: '0.5rem'
              }}
              type="button"
            >
              <Plus size={14} /> {t.sidebar.createNewBook}
            </button>
          )}

          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem', maxHeight: '300px', overflowY: 'auto', paddingRight: '4px' }}>
            {isLoadingBooks && availableBooks.length === 0 ? (
              <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
                <RefreshCw size={18} className="animate-spin" style={{ marginRight: '0.5rem' }} />
                <span>{t.sidebar.loadingBooks}</span>
              </div>
            ) : availableBooks.length === 0 ? (
              <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-muted)', fontSize: '0.85rem' }}>
                No books found on the server.
              </div>
            ) : (
              availableBooks.map((book) => {
                const isActive = book.id === activeBookId
                const isSwitching = switchingBookId === book.id
                const isDeleting = deletingBookId === book.id

                return (
                  <div
                    key={book.id}
                    className="glass-panel"
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      padding: '0.75rem 1rem',
                      borderRadius: '8px',
                      border: isActive ? '1px solid var(--accent)' : '1px solid var(--border-color)',
                      backgroundColor: isActive ? 'var(--accent-glow)' : 'var(--bg-primary)',
                      transition: 'all 0.2s',
                      cursor: isActive ? 'default' : 'pointer'
                    }}
                    onClick={async () => {
                      if (isActive || isSwitching || isDeleting) return
                      setSwitchingBookId(book.id)
                      try {
                        await switchBook(book.id)
                      } catch (err) {
                        console.error(err)
                      } finally {
                        setSwitchingBookId(null)
                      }
                    }}
                  >
                    <div style={{ flex: 1, minWidth: 0, marginRight: '1rem' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                        <span style={{
                          fontWeight: isActive ? 600 : 500,
                          color: isActive ? 'var(--accent)' : 'var(--text-primary)',
                          fontSize: '0.85rem',
                          whiteSpace: 'nowrap',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis'
                        }}>
                          {book.title}
                        </span>
                        {isActive && (
                          <span style={{
                            fontSize: '0.65rem',
                            backgroundColor: 'var(--accent)',
                            color: 'var(--accent-text)',
                            padding: '1px 6px',
                            borderRadius: '10px',
                            fontWeight: 600,
                            whiteSpace: 'nowrap'
                          }}>
                            Active
                          </span>
                        )}
                      </div>
                      <div style={{ fontSize: '0.7rem', color: 'var(--text-muted)', marginTop: '0.2rem' }}>
                        Updated: {new Date(book.updatedAt).toLocaleString()}
                      </div>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }} onClick={(e) => e.stopPropagation()}>
                      {isSwitching ? (
                        <RefreshCw size={14} className="animate-spin" style={{ color: 'var(--text-secondary)' }} />
                      ) : isActive ? (
                        <Check size={16} style={{ color: 'var(--accent)' }} />
                      ) : (
                        <button
                          onClick={async () => {
                            if (confirm(t.sidebar.deleteBookConfirm.replace('{title}', book.title))) {
                              setDeletingBookId(book.id)
                              try {
                                await deleteBook(book.id)
                              } catch (err) {
                                console.error(err)
                              } finally {
                                setDeletingBookId(null)
                              }
                            }
                          }}
                          disabled={isDeleting}
                          className="btn-icon"
                          title={t.sidebar.deleteBook}
                          style={{ padding: '0.25rem', color: 'var(--text-muted)' }}
                          type="button"
                        >
                          {isDeleting ? (
                            <RefreshCw size={14} className="animate-spin" />
                          ) : (
                            <Trash2 size={14} style={{ color: 'var(--diff-remove-text)' }} />
                          )}
                        </button>
                      )}
                    </div>
                  </div>
                )
              })
            )}
          </div>
        </div>

        <div className="modal-footer" style={{ display: 'flex', justifyContent: 'flex-end', paddingTop: '0.75rem', borderTop: '1px solid var(--border-color)' }}>
          <button
            onClick={onClose}
            className="btn-secondary"
            style={{ padding: '0.4rem 1rem', fontSize: '0.85rem' }}
            type="button"
          >
            {t.sidebar.close}
          </button>
        </div>
      </div>
    </div>
  )
}
