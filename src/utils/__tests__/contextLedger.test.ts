import { describe, it, expect } from 'vitest'
import { hashContent } from '../contextLedger'

// The planner's own cases are golden parity cases now (scripts/parity/fixtures/context_ledger_server.json).
describe('hashContent', () => {
  it('separates content that differs only in length', () => {
    expect(hashContent('abc')).not.toBe(hashContent('abcd'))
  })

  it('is stable for identical input', () => {
    expect(hashContent('第一章 风雪')).toBe(hashContent('第一章 风雪'))
  })

  it('changes when a single character changes', () => {
    expect(hashContent('第一章 风雪')).not.toBe(hashContent('第一章 风霜'))
  })
})
