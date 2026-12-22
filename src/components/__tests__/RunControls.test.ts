import { describe, it, expect, beforeEach } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { RunControls } from '../RunControls'
import { useAppStore } from '../../store/useAppStore'
import { deletionTargets, type AgentTurnRecord, type ChapterDeletionConfirm } from '../../types/chat'

/**
 * A deletion question for several chapters (one reply deleted them together)
 * shows them all with one Delete / Keep; one chapter reads as before.
 */
const target = (n: number) => ({ documentId: `doc-${n}`, title: `Part ${n}`, number: n, chars: 10 * n, contentHash: `h${n}` })

const render = (confirm: ChapterDeletionConfirm) => {
  const record = { run: { id: 'run-1', status: 'paused', pause: { reason: 'question', question: 'q', options: [], confirm } } } as unknown as AgentTurnRecord
  return renderToStaticMarkup(createElement(RunControls, { record, onAction: () => {}, onAnswer: () => {} }))
}

describe('RunControls deletion question', () => {
  beforeEach(() => useAppStore.setState({ language: 'en' }))

  it('names every chapter of a multi-chapter deletion in one question', () => {
    const html = render({ action: 'delete_chapter', ...target(2), chapters: [target(2), target(4)] })
    expect(html).toContain('Delete these chapters: #2 &quot;Part 2&quot;, #4 &quot;Part 4&quot;?')
    expect(html.match(/<button/g)).toHaveLength(2)
  })

  it('keeps the one-chapter question as it was', () => {
    expect(render({ action: 'delete_chapter', ...target(3) })).toContain('Delete #3 &quot;Part 3&quot; (30 characters)?')
  })

  it('deletionTargets reads a question stored before chapters existed', () => {
    expect(deletionTargets({ action: 'delete_chapter', ...target(3) }).map(t => t.documentId)).toEqual(['doc-3'])
    expect(deletionTargets({ action: 'delete_chapter', ...target(2), chapters: [target(2), target(5)] }).map(t => t.documentId)).toEqual(['doc-2', 'doc-5'])
  })
})
