import { describe, it, expect } from 'vitest'
import { getLayoutMode } from '../layoutMode'

describe('getLayoutMode', () => {
  it('is desktop from 1024px wide, whatever the height', () => {
    expect(getLayoutMode(1024, 768)).toBe('desktop')
    expect(getLayoutMode(1920, 1080)).toBe('desktop')
    expect(getLayoutMode(1024, 400)).toBe('desktop')
    expect(getLayoutMode(1023, 768)).not.toBe('desktop')
  })

  it('is landscape for a short viewport that is wider than tall', () => {
    expect(getLayoutMode(800, 360)).toBe('landscape')
    expect(getLayoutMode(600, 499)).toBe('landscape')
    // 500px tall is no longer a phone on its side.
    expect(getLayoutMode(600, 500)).toBe('tablet-square')
  })

  it('is tablet-square for a near-square viewport', () => {
    expect(getLayoutMode(768, 1024)).toBe('tablet-square') // ratio 0.75
    expect(getLayoutMode(810, 600)).toBe('tablet-square') // ratio 1.35
    expect(getLayoutMode(700, 700)).toBe('tablet-square')
  })

  it('is portrait for a tall narrow viewport, and for a wide one too tall for landscape', () => {
    expect(getLayoutMode(390, 844)).toBe('portrait')
    expect(getLayoutMode(767, 1024)).toBe('portrait') // just under 0.75
    expect(getLayoutMode(900, 600)).toBe('portrait') // ratio 1.5, 600px tall
  })
})
