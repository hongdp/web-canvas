import { memo, useDeferredValue, useMemo } from 'react'
import { useShallow } from 'zustand/react/shallow'
import { useAppStore } from '../store/useAppStore'
import type { CanvasDocument } from '../store/useAppStore'
import { chapterChars } from '../utils/paragraphs'
import { stripDiffMarkup } from '../utils/diff'

interface CanvasFooterProps {
  activeDoc: Pick<CanvasDocument, 'title' | 'content'>
}

/**
 * Canvas status footer: the chapter's character count, the session's token
 * stats, the last turn's cache reuse, and the active chapter's name
 * (footer-stats / footer-secondary are the CSS hooks; secondary stats hide
 * on narrow screens).
 */
function CanvasFooterImpl({ activeDoc }: CanvasFooterProps) {
  const {
    sessionInputTokens,
    sessionCacheHitTokens,
    sessionCacheMissTokens,
    sessionOutputTokens,
    lastTurnCache
  } = useAppStore(useShallow(s => ({
    sessionInputTokens: s.sessionInputTokens,
    sessionCacheHitTokens: s.sessionCacheHitTokens,
    sessionCacheMissTokens: s.sessionCacheMissTokens,
    sessionOutputTokens: s.sessionOutputTokens,
    lastTurnCache: s.lastTurnCache,
  })))

  // The footer re-renders when a token counter moves as well as on a new
  // chapter text; recount only when the text actually changes — and off the
  // keystroke's own render: the count parses the whole chapter, so it reads a
  // deferred copy of the text and lands one low-priority render later.
  // The chapter's length as the assistant's tools state it (chapterChars): every
  // character of its paragraphs' text, punctuation included, on the accepted
  // reading of a pending diff. One number for the writer and the model: the
  // footer used to count CJK characters only, and the model said "3430 字" of a
  // chapter the footer showed as 2950 (2026-10-11).
  const countedContent = useDeferredValue(activeDoc.content)
  const charCount = useMemo(() => chapterChars(stripDiffMarkup(countedContent)), [countedContent])

  return (
    <footer className="canvas-footer">
      {/* No flex-wrap: the footer is a fixed-height single row.
          Wrapped rows would be clipped vertically (this hid the
          word count on phones); narrow screens scroll instead and
          secondary stats are hidden via CSS. */}
      <div className="footer-stats">
        <span className="footer-words">Chars: {charCount}</span>
        <span className="footer-sep" style={{ opacity: 0.3 }}>|</span>
        <span className="footer-tokens">
          Session Tokens: In: {sessionInputTokens.toLocaleString()}
          <span style={{ fontSize: '0.8rem', color: 'var(--text-muted)', marginLeft: '0.25rem' }}>
            (Hit: {sessionCacheHitTokens.toLocaleString()} / Miss: {sessionCacheMissTokens.toLocaleString()})
          </span>
          / Out: {sessionOutputTokens.toLocaleString()}
        </span>
        {/* This turn, not the session. Cumulative totals stay healthy-looking
            while a single turn loses its cached prefix and re-reads everything,
            which is how every cache regression here went unnoticed. */}
        {lastTurnCache && (
          <>
            <span className="footer-sep footer-secondary" style={{ opacity: 0.3 }}>|</span>
            <span className="footer-turn-cache footer-secondary" title="Last turn: prefix reuse">
              Last turn:{' '}
              {lastTurnCache.cachedTokens !== null && lastTurnCache.promptTokens > 0
                ? `${Math.round((lastTurnCache.cachedTokens / lastTurnCache.promptTokens) * 100)}% cached`
                : 'cache n/a'}
            </span>
          </>
        )}
      </div>
      <div className="footer-chapter footer-secondary">Active Chapter: {activeDoc.title}</div>
    </footer>
  )
}

// memo() around a named declaration, not an inline function: the react-hooks
// lint rules do not look inside a component written as memo(function …).
export const CanvasFooter = memo(CanvasFooterImpl)
