import { describe, it, expect } from 'vitest'
import { formatClockTime, formatSnapshotTime } from '../dateFormat'

// Spread over years, months, days and times of day (a prime step in ms), so
// single- and double-digit fields, midnight, noon and both halves of the day
// all occur.
const TIMESTAMPS = Array.from({ length: 400 }, (_, i) => Date.UTC(2019, 0, 1) + i * 86_400_000 * 6.37 + i * 3_599_989)

describe('formatClockTime', () => {
  it('prints what toLocaleTimeString printed with the same fields', () => {
    for (const ts of TIMESTAMPS) {
      expect(formatClockTime(ts)).toBe(new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))
    }
  })

  it('takes the ISO strings the chat stores', () => {
    const iso = new Date(TIMESTAMPS[7]).toISOString()
    expect(formatClockTime(iso)).toBe(new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))
  })

  it('prints an unreadable timestamp the way toLocaleTimeString did', () => {
    const expected = new Date('not a date').toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    expect(expected).toBe('Invalid Date')
    expect(formatClockTime('not a date')).toBe(expected)
    expect(formatClockTime(undefined as unknown as string)).toBe(expected)
  })
})

describe('formatSnapshotTime', () => {
  const options = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' } as const

  it('prints what toLocaleString printed with the same fields', () => {
    for (const ts of TIMESTAMPS) {
      expect(formatSnapshotTime(ts)).toBe(new Date(ts).toLocaleString([], options))
    }
  })

  it('prints an unreadable timestamp the way toLocaleString did', () => {
    expect(formatSnapshotTime(Number.NaN)).toBe(new Date(Number.NaN).toLocaleString([], options))
  })
})
