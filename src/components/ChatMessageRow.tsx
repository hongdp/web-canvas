import { memo } from 'react'
import { SquarePen } from 'lucide-react'
import { formatClockTime } from '../utils/dateFormat'
import { useTranslation } from '../i18n'
import { AgentTimeline, AgentTurnSummary } from './AgentTurnSummary'
import { RunControls } from './RunControls'
import type { TimelineSegment } from './chatRows'
import type { AgentTurnRecord, ChapterDeletionConfirm, ChatMessage } from '../types/chat'
import type { ServerRunAction } from '../services/serverRuns'

interface ChatMessageRowProps {
  msg: ChatMessage
  /** For an assistant turn shown split at a steer: the part this row shows. */
  segment?: TimelineSegment
  /** A user message shown inside the turn it steered: it cannot be edited. */
  steered?: boolean
  /** Who wrote the message: "You", or the provider and model that answered. */
  responderName: string
  isStreaming: boolean
  isEditing: boolean
  /** The edit box's text. Only the row being edited is given it; the rest get ''. */
  editingText: string
  setEditingMessageId: (id: string | null) => void
  setEditingMessageText: (text: string) => void
  onResubmit: (msgId: string, text: string) => void
  onRunAction: (runId: string, action: ServerRunAction) => void
  onAnswer: (record: AgentTurnRecord, answer: string, confirm?: ChapterDeletionConfirm) => void
}

/**
 * One row of the chat: a message's bubble (or its edit box) and the line
 * under it.
 *
 * Problem: every streamed delta, every character typed into the chat input
 *   and every store write re-rendered every row of the conversation — the
 *   timeline, summary and run controls of each past turn included.
 * Root cause: the rows were built inline in ChatPanel's render, so whatever
 *   re-rendered the panel rebuilt all of them.
 * Fix: a memoized row. A delta replaces only the streaming message's object
 *   (hooks/chat/serverRunEvents keeps every other message's identity), so
 *   only that row renders again. This holds only while every prop is a
 *   primitive or keeps its identity between renders: the callbacks must be
 *   stable (ChatPanel routes the changing ones through a ref), and nothing
 *   that changes per keystroke may be passed to a row that does not show it.
 *   A turn shown split at a steer gets new `segment` objects whenever the
 *   messages change, so its rows still follow every delta.
 */
function ChatMessageRowImpl({
  msg,
  segment,
  steered,
  responderName,
  isStreaming,
  isEditing,
  editingText,
  setEditingMessageId,
  setEditingMessageText,
  onResubmit,
  onRunAction,
  onAnswer
}: ChatMessageRowProps) {
  const { t } = useTranslation()
  return (
    <div className={`chat-message ${msg.role}`}>
      {isEditing ? (
        <div className="chat-message-edit-container">
          <textarea
            value={editingText}
            onChange={(e) => setEditingMessageText(e.target.value)}
            className="chat-message-edit-textarea"
          />
          <div className="chat-message-edit-actions">
            <button
              onClick={() => setEditingMessageId(null)}
              className="btn-secondary"
              type="button"
            >
              {t.app.dismiss}
            </button>
            <button
              onClick={() => onResubmit(msg.id, editingText)}
              className="btn-primary"
              type="button"
            >
              {t.app.saveAndSubmit}
            </button>
          </div>
        </div>
      ) : (
        <>
          <div className="chat-message-bubble">
            {msg.images && msg.images.length > 0 && (
              <div className="chat-message-images" style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', marginBottom: '6px' }}>
                {msg.images.map((img, idx) => (
                  <img
                    key={idx}
                    src={img}
                    alt={`Attachment ${idx + 1}`}
                    style={{
                      maxWidth: '120px',
                      maxHeight: '120px',
                      borderRadius: '6px',
                      objectFit: 'cover',
                      border: '1px solid var(--border-color)'
                    }}
                  />
                ))}
              </div>
            )}
            {msg.role === 'assistant' && msg.agent?.timeline
              ? <AgentTimeline record={msg.agent} segment={segment} />
              : <div style={{ whiteSpace: 'pre-wrap' }}>{msg.content}</div>}
            {msg.role === 'assistant' && msg.agent && (!segment || segment.last) && <AgentTurnSummary record={msg.agent} />}
            {msg.role === 'assistant' && msg.agent && (!segment || segment.last) && (msg.agent.run || msg.agent.question) && (
              <RunControls
                record={msg.agent}
                onAction={onRunAction}
                disabled={isStreaming && !msg.agent.run}
                onAnswer={onAnswer}
              />
            )}

          </div>
          <span className="chat-message-info" style={{ display: 'flex', alignItems: 'center', gap: '0.35rem', flexWrap: 'wrap' }}>
            <span>
              {responderName}
              {' • '}
              {formatClockTime(msg.timestamp)}
            </span>
            {msg.role === 'user' && !steered && !isStreaming && (
              <button
                onClick={() => {
                  setEditingMessageId(msg.id)
                  setEditingMessageText(msg.content)
                }}
                className="btn-icon"
                title={t.app.editMessage}
                type="button"
                style={{ padding: '0.1rem', background: 'transparent', border: 'none', cursor: 'pointer', display: 'inline-flex', alignItems: 'center', opacity: 0.6 }}
                onMouseEnter={e => e.currentTarget.style.opacity = '1'}
                onMouseLeave={e => e.currentTarget.style.opacity = '0.6'}
              >
                <SquarePen size={12} />
              </button>
            )}
          </span>
        </>
      )}
    </div>
  )
}

// memo() around a named declaration, not an inline function: the react-hooks
// lint rules do not look inside a component written as memo(function …).
export const ChatMessageRow = memo(ChatMessageRowImpl)
