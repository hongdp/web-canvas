import React, { memo, useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback } from 'react'
import { 
  Send, Trash2, AlertCircle, X, ChevronDown, ChevronUp, Image, Square, Clipboard, GitCompare, Zap
} from 'lucide-react'
import { StreamingStatus } from './StreamingStatus'
import { ASSISTANT_PLACEHOLDER } from '../hooks/chat/streamHandlers'
import { useShallow } from 'zustand/react/shallow'
import { clearPendingSave, trackSaveFlush } from '../store/syncRuntime'
import { useAppStore } from '../store/useAppStore'
import { providerDisplayName } from '../utils/providers'
import type { LayoutMode } from '../utils/layoutMode'
import { convertBlobUrlToDataUrl, convertGifToJpegIfNeeded } from '../utils/text'
import { useImageUpload } from '../hooks/useImageUpload'
import { useChatLLM } from '../hooks/useChatLLM'
import { useTranslation } from '../i18n'
import { chatRows, runInFlight, runningReviewMode } from './chatRows'
import { ChatMessageRow } from './ChatMessageRow'
import type { AgentTurnRecord, ChapterDeletionConfirm } from '../types/chat'
import { useChatAutoScroll } from './chatScroll'

interface ChatPanelProps {
  chatWidth: number
  layoutMode: LayoutMode
  isHistoryOpen: boolean
  forceSave: () => void
  setSaveStatus: (status: 'saved' | 'unsaved') => void
}

const ChatPanelImpl: React.FC<ChatPanelProps> = ({
  chatWidth,
  layoutMode,
  isHistoryOpen,
  forceSave,
  setSaveStatus
}) => {
  const { t } = useTranslation()
  const {
    activeProvider,
    providerConfigs,
    messages,
    clearChat,
    resetSessionTokens,
    isStreaming,
    streamingReasoning,
    activeEditor,
    reviewEdits,
    setReviewEdits,
    reviewEditsDeferred,
    applyDeferredReviewEdits
  } = useAppStore(useShallow(s => ({
    activeProvider: s.activeProvider,
    providerConfigs: s.providerConfigs,
    messages: s.messages,
    clearChat: s.clearChat,
    resetSessionTokens: s.resetSessionTokens,
    isStreaming: s.isStreaming,
    streamingReasoning: s.streamingReasoning,
    activeEditor: s.activeEditor,
    reviewEdits: s.reviewEdits,
    setReviewEdits: s.setReviewEdits,
    reviewEditsDeferred: s.reviewEditsDeferred,
    applyDeferredReviewEdits: s.applyDeferredReviewEdits,
  })))

  const [isChatExpanded, setIsChatExpanded] = useState(false)
  const switchHeld = runInFlight(messages, isStreaming)
  // Held, the switch shows how the running turn writes (its own mode), not the tab's next one.
  const shownReview = switchHeld ? (runningReviewMode(messages) ?? reviewEdits) : reviewEdits
  // A default changed in Settings while the switch was held lands once it is free.
  useEffect(() => {
    if (!switchHeld && reviewEditsDeferred !== null) applyDeferredReviewEdits()
  }, [switchHeld, reviewEditsDeferred, applyDeferredReviewEdits])
  // A tap on the held switch says why, visibly (a title tooltip never reaches touch or keyboard users).
  const [busyNoteShown, setBusyNoteShown] = useState(false)
  useEffect(() => {
    if (!busyNoteShown) return
    const timer = setTimeout(() => setBusyNoteShown(false), 4000)
    return () => clearTimeout(timer)
  }, [busyNoteShown])
  const activeConfig = providerConfigs[activeProvider]
  // A message typed while a chat turn streams steers it (useChatLLM
  // steerRunningTurn), so the input stays open while streaming.

  const {
    uploadedImages,
    setUploadedImages,
    fileInputRef,
    handleImageUpload,
    handlePaste,
    handlePasteFromClipboard
  } = useImageUpload()

  const chatLLM = useChatLLM({
    activeEditor,
    uploadedImages,
    setUploadedImages,
    layoutMode,
    setIsChatExpanded,
    forceSave,
    setSaveStatus
  })

  const { chatInput, setChatInput, chatInputRef, errorMsg, setErrorMsg, handleSendMessage, handleStopGeneration } = chatLLM
  const { editingMessageId, setEditingMessageId, editingMessageText, setEditingMessageText, handleResubmitMessage } = chatLLM

  const getResponderName = (msg: typeof messages[0]) => {
    if (msg.role === 'user') return 'You' // Or use translation if preferred
    const prov = msg.provider || activeProvider
    const model = msg.model || activeConfig.model
    return `${providerDisplayName(prov)} (${model})`
  }

  const handleClearChat = () => {
    clearChat()
    resetSessionTokens()
    if (useAppStore.getState().user) {
      clearPendingSave()
      void trackSaveFlush(useAppStore.getState().syncToServer())
    }
  }

  // The two handlers that change identity as the user works (handleSendMessage
  // with every character typed into the input), as they are NOW. What is
  // handed to the memoized rows and to the window listener below calls
  // through this ref, so those keep one identity. Assigned in a layout
  // effect: in place before any click or event can reach them.
  const latestHandlers = useRef({ handleSendMessage, handleResubmitMessage })
  useLayoutEffect(() => {
    latestHandlers.current = { handleSendMessage, handleResubmitMessage }
  }, [handleSendMessage, handleResubmitMessage])

  const { handleRunAction, handleRunAnswer, confirmChapterDeletion } = chatLLM
  const handleRowAnswer = useCallback((record: AgentTurnRecord, answer: string, confirm?: ChapterDeletionConfirm) => {
    const sendAnswer = () => { void latestHandlers.current.handleSendMessage(undefined, answer, true) }
    if (record.run && record.run.status === 'paused') void handleRunAnswer(record.run.id, answer, !!confirm)
    else if (confirm) {
      // The Delete button of a tab-run's question: delete first, then answer.
      void confirmChapterDeletion(confirm).then(deleted => { if (deleted) sendAnswer() })
    } else sendAnswer()
  }, [handleRunAnswer, confirmChapterDeletion])
  const handleRowResubmit = useCallback((msgId: string, text: string) => {
    void latestHandlers.current.handleResubmitMessage(msgId, text)
  }, [])

  // Listen for quick actions from the editor
  useEffect(() => {
    const handleQuickAction = (e: Event) => {
      const customEvent = e as CustomEvent<string>
      void latestHandlers.current.handleSendMessage(undefined, customEvent.detail, false, true)
    }
    window.addEventListener('send-quick-action', handleQuickAction)
    return () => window.removeEventListener('send-quick-action', handleQuickAction)
  }, [])

  // The row list (a pass over every message) only when the messages change,
  // not for a typed character or a reasoning tick.
  const rows = useMemo(() => chatRows(messages), [messages])

  // Keep the chat at its newest message: when messages change, and when the
  // list becomes visible (the portrait dock hides it while collapsed) — see chatScroll.ts.
  const messagesRef = useRef<HTMLDivElement>(null)
  useChatAutoScroll(messagesRef, messages, layoutMode !== 'portrait' || isChatExpanded)


  // The model has produced nothing yet: the bubble still holds the placeholder.
  // Worth distinguishing — the first token can be tens of seconds away.
  // A server run's bubble carries the attached-context label ahead of the
  // placeholder (serverRunEvents.paint), so the placeholder is matched as a
  // suffix as well.
  const lastMessage = messages[messages.length - 1]
  const waitingForFirstToken =
    lastMessage?.role === 'assistant' &&
    (lastMessage.content === ASSISTANT_PLACEHOLDER || lastMessage.content.endsWith(`\n\n${ASSISTANT_PLACEHOLDER}`))

  return (
    <section 
      className={`chat-panel ${isChatExpanded ? 'expanded' : ''} ${isHistoryOpen ? 'open' : ''}`} 
      style={{ 
        width: layoutMode === 'portrait' 
          ? '100%' 
          : layoutMode === 'landscape' 
          ? '40%' 
          : layoutMode === 'tablet-square' 
          ? '45%' 
          : `${chatWidth}px` 
      }}
    >
      <div className="chat-header">
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
          {layoutMode === 'portrait' && (
            <button 
              onClick={() => setIsChatExpanded(false)} 
              className="btn-icon" 
              title={t.app.collapseChat}
              type="button"
            >
              <ChevronDown size={18} />
            </button>
          )}
          <h2>{t.app.chatTitle} ({providerDisplayName(activeProvider)})</h2>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '4px', minWidth: 0 }}>
          <button 
            onClick={handleClearChat} 
            className="btn-icon" 
            title={t.app.clearChat}
            type="button"
          >
            <Trash2 size={16} />
          </button>
        </div>
      </div>

      <div className="chat-messages" ref={messagesRef}>
        {rows.map(({ key, msg, segment, steered }) => (
          <ChatMessageRow
            key={key}
            msg={msg}
            segment={segment}
            steered={steered}
            responderName={getResponderName(msg)}
            isStreaming={isStreaming}
            isEditing={editingMessageId === msg.id}
            editingText={editingMessageId === msg.id ? editingMessageText : ''}
            setEditingMessageId={setEditingMessageId}
            setEditingMessageText={setEditingMessageText}
            onResubmit={handleRowResubmit}
            onRunAction={handleRunAction}
            onAnswer={handleRowAnswer}
          />
        ))}
        {isStreaming && (
          <StreamingStatus
            waiting={waitingForFirstToken}
            reasoning={streamingReasoning}
            waitingLabel={`${providerDisplayName(activeProvider)} ${t.app.waitingFirstToken}`}
            label={`${providerDisplayName(activeProvider)} ${t.app.streamingChanges}`}
          />
        )}
        {/* Kept as the list's last flex item: the column's gap before it is the bottom spacing. */}
        <div />
      </div>

      {errorMsg && (
        <div style={{
          margin: '0.75rem',
          padding: '0.75rem',
          borderRadius: '8px',
          backgroundColor: 'rgba(239, 68, 68, 0.15)',
          border: '1px solid rgba(239, 68, 68, 0.3)',
          color: '#f87171',
          fontSize: '0.85rem',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '0.5rem'
        }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <AlertCircle size={16} style={{ flexShrink: 0 }} />
            <span>{errorMsg}</span>
          </div>
          <button 
            onClick={() => setErrorMsg(null)} 
            className="btn-icon" 
            title={t.app.dismiss}
            type="button"
            style={{ padding: '2px', color: '#f87171' }}
          >
            <X size={14} />
          </button>
        </div>
      )}



      <form onSubmit={handleSendMessage} className="chat-input-container">
        {/* Above the image strip, which is joined to the input below it. The live
            region stays mounted so screen readers announce the text when it appears. */}
        <div className={busyNoteShown && switchHeld ? 'review-edits-busy-note' : 'visually-hidden'} role="status">
          {busyNoteShown && switchHeld ? t.app.reviewEditsBusy : ''}
        </div>
        {uploadedImages.length > 0 && (
          <div className="chat-upload-previews" style={{ 
            display: 'flex', 
            gap: '8px', 
            padding: '8px 12px', 
            flexWrap: 'wrap',
            border: '1px solid var(--border-color)',
            borderBottom: 'none',
            backgroundColor: 'var(--bg-tertiary)',
            borderTopLeftRadius: '10px',
            borderTopRightRadius: '10px',
            marginBottom: '-1px'
          }}>
            {uploadedImages.map((img, idx) => (
              <div key={idx} style={{ position: 'relative', display: 'inline-block' }}>
                <img 
                  src={img} 
                  alt="Upload preview" 
                  className="chat-upload-preview-img"
                />
                <button
                  type="button"
                  onClick={() => setUploadedImages(prev => prev.filter((_, i) => i !== idx))}
                  style={{
                    position: 'absolute',
                    top: '-4px',
                    right: '-4px',
                    backgroundColor: 'rgba(239, 68, 68, 0.9)',
                    color: 'white',
                    border: 'none',
                    borderRadius: '50%',
                    width: '16px',
                    height: '16px',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    fontSize: '8px',
                    cursor: 'pointer',
                    padding: 0
                  }}
                >
                  <X size={8} />
                </button>
              </div>
            ))}
          </div>
        )}
        <div className="chat-input-wrapper" style={{
          borderTopLeftRadius: uploadedImages.length > 0 ? '0px' : undefined,
          borderTopRightRadius: uploadedImages.length > 0 ? '0px' : undefined
        }}>
          {layoutMode === 'portrait' && (
            <button
              type="button"
              onClick={() => setIsChatExpanded(!isChatExpanded)}
              className={`btn-icon chat-expand-toggle-btn ${isChatExpanded ? 'expanded' : ''}`}
              title={isChatExpanded ? "Collapse Chat History" : "Expand Chat History"}
              style={{ marginRight: '0.25rem', padding: '0.25rem' }}
            >
              {isChatExpanded ? <ChevronDown size={18} /> : <ChevronUp size={18} />}
            </button>
          )}
          <div className="chat-input-field" style={{ position: 'relative', flex: 1, display: 'flex' }}>
            <div
              ref={chatInputRef}
              contentEditable
              onInput={async e => {
                const container = e.currentTarget
                const imgs = Array.from(container.getElementsByTagName('img'))
                if (imgs.length > 0) {
                  const newImages: string[] = []
                  for (const img of imgs) {
                    const src = img.src
                    if (src) {
                      let dataUrl = src
                      if (src.startsWith('blob:')) {
                        try {
                          dataUrl = await convertBlobUrlToDataUrl(src)
                        } catch (err) {
                          console.error('Failed to convert blob URL:', err)
                        }
                      }
                      try {
                        const processedDataUrl = await convertGifToJpegIfNeeded(dataUrl)
                        newImages.push(processedDataUrl)
                      } catch (err) {
                        console.error('Failed to process pasted/dropped GIF image:', err)
                        newImages.push(dataUrl)
                      }
                    }
                    img.remove()
                  }
                  if (newImages.length > 0) {
                    setUploadedImages(prev => {
                      if (prev.length + newImages.length > 3) {
                        alert(t.app.maxImages)
                        return prev
                      }
                      return [...prev, ...newImages]
                    })
                  }
                }
                setChatInput(container.innerText || '')
              }}
              onKeyDown={e => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault()
                  handleSendMessage()
                }
              }}
              onPaste={handlePaste}
              className="chat-textarea"
              style={{
                overflowY: 'auto',
                minHeight: '24px',
                maxHeight: '120px',
                userSelect: 'text',
                WebkitUserSelect: 'text',
                outline: 'none',
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
                width: '100%'
              }}
            />
            {!chatInput && (
              <span 
                style={{
                  position: 'absolute',
                  left: 0,
                  top: 0,
                  color: 'var(--text-muted)',
                  pointerEvents: 'none',
                  userSelect: 'none',
                  fontFamily: 'var(--font-ui)',
                  fontSize: '0.95rem',
                  lineHeight: 1.5,
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  width: '100%'
                }}
              >
                {t.app.instructPlaceholder
                  .replace('{provider}', providerDisplayName(activeProvider))
                  .replace('{model}', activeConfig.model)}
              </span>
            )}
          </div>
          {/* Review the run's writes as a diff, or apply them directly (sent as
              the run's reviewEdits; Settings holds the default). */}
          {/* A run keeps the mode it started with (RunState.review_edits), so the
              switch is held while one runs (a paused one takes the switch's value
              when resumed or answered; a queued one keeps its request's). Held, it stays focusable
              (aria-disabled) and says why through aria-describedby. */}
          <button
            type="button"
            className={`btn-icon review-edits-toggle ${shownReview ? '' : 'direct'}`}
            title={switchHeld ? t.app.reviewEditsBusy : shownReview ? t.app.reviewEditsOn : t.app.reviewEditsOff}
            aria-label={`${t.app.reviewEditsName} (${shownReview ? t.app.reviewEditsLabelOn : t.app.reviewEditsLabelOff})`}
            aria-pressed={shownReview}
            aria-disabled={switchHeld}
            aria-describedby={switchHeld ? 'review-edits-busy' : undefined}
            onClick={() => { if (switchHeld) setBusyNoteShown(true); else setReviewEdits(!reviewEdits) }}
          >
            {shownReview ? <GitCompare size={16} aria-hidden="true" /> : <Zap size={16} aria-hidden="true" />}
            <span className="review-edits-label" aria-hidden="true">{shownReview ? t.app.reviewEditsLabelOn : t.app.reviewEditsLabelOff}</span>
          </button>
          {switchHeld && <span id="review-edits-busy" className="visually-hidden">{t.app.reviewEditsBusy}</span>}
          <button
            type="button"
            className="btn-icon"
            title={t.app.uploadImage}
            onClick={() => fileInputRef.current?.click()}
            style={{ padding: '0.5rem', color: 'var(--text-secondary)' }}
          >
            <Image size={18} />
          </button>
          <button
            type="button"
            className="btn-icon"
            title={t.app.pasteImage}
            onClick={handlePasteFromClipboard}
            style={{ padding: '0.5rem', color: 'var(--text-secondary)' }}
          >
            <Clipboard size={18} />
          </button>
          <input
            type="file"
            ref={fileInputRef}
            onChange={handleImageUpload}
            accept="image/*"
            multiple
            style={{ display: 'none' }}
          />
          {isStreaming && (
            <button 
              type="button" 
              className="btn-icon animate-pulse" 
              title={t.app.stopGeneration}
              onClick={() => {
                handleStopGeneration()
              }}
              style={{ 
                color: '#ef4444',
                cursor: 'pointer'
              }}
            >
              <Square size={16} fill="#ef4444" />
            </button>
          )}
          <button 
            type="submit" 
            className="btn-icon" 
            title={t.app.sendInstruction}
            disabled={!chatInput.trim() && uploadedImages.length === 0}
            style={{ 
              color: (chatInput.trim() || uploadedImages.length > 0) ? 'var(--accent)' : 'var(--text-muted)',
              cursor: (chatInput.trim() || uploadedImages.length > 0) ? 'pointer' : 'default'
            }}
          >
            <Send size={18} />
          </button>
        </div>
      </form>
    </section>
  )
}

// memo() around a named declaration, not an inline function: the react-hooks
// lint rules do not look inside a component written as memo(function …).
export const ChatPanel = memo(ChatPanelImpl)
