import { describe, it, expect } from 'vitest'
import { optionalInt } from '../numberInput'

// The expressions the Settings form used inline, one per field kind.
const zeroAllowed = (raw: string) => {
  const n = Number(raw)
  return raw === '' || !Number.isFinite(n) || n < 0 ? undefined : Math.floor(n)
}
const zeroIsDefault = (raw: string) => {
  const n = Number(raw)
  return raw === '' || !Number.isFinite(n) || n <= 0 ? undefined : Math.floor(n)
}

const INPUTS = ['', '0', '1', '12', '12.9', '0.4', '-1', '-0.5', '-0', '1e3', 'abc', ' ', ' 7 ', 'Infinity', '-Infinity', 'NaN', '007', '4000000000']

describe('optionalInt', () => {
  it('reads a field where 0 is a value', () => {
    expect(optionalInt('', true)).toBeUndefined()
    expect(optionalInt('0', true)).toBe(0)
    expect(optionalInt('12.9', true)).toBe(12)
    expect(optionalInt('-1', true)).toBeUndefined()
    expect(optionalInt('abc', true)).toBeUndefined()
  })

  it('reads a field where 0 means the default', () => {
    expect(optionalInt('0', false)).toBeUndefined()
    expect(optionalInt('0.4', false)).toBe(0)
    expect(optionalInt('500', false)).toBe(500)
    expect(optionalInt('-3', false)).toBeUndefined()
  })

  it('gives what the inline expressions gave for every kind of entry', () => {
    for (const raw of INPUTS) {
      expect(Object.is(optionalInt(raw, true), zeroAllowed(raw)), `allowZero ${JSON.stringify(raw)}`).toBe(true)
      expect(Object.is(optionalInt(raw, false), zeroIsDefault(raw)), `no zero ${JSON.stringify(raw)}`).toBe(true)
    }
  })
})
