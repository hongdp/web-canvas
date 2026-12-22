/**
 * The clipboard walk both paste paths of useImageUpload share: which files it
 * builds from clipboard items, how it names them, and what it skips.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { imageFilesFromClipboardItems, type ClipboardImageSource } from '../useImageUpload'

const WARNINGS = { source: 'clipboard', image: 'clipboard' }

/** A clipboard item holding these types; a type mapped to an Error fails its read. */
function item(contents: Record<string, Blob | Error>): ClipboardImageSource {
  return {
    types: Object.keys(contents),
    getType: async type => {
      const value = contents[type]
      if (value instanceof Error) throw value
      return value
    }
  }
}

const html = (markup: string) => new Blob([markup], { type: 'text/html' })
const png = (bytes = 'png-bytes') => new Blob([bytes], { type: 'image/png' })

let fetched: Array<{ url: string; init?: RequestInit }> = []
let fetchFails = false

beforeEach(() => {
  fetched = []
  fetchFails = false
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    fetched.push({ url, init })
    if (fetchFails) throw new TypeError('network error')
    return { blob: async () => new Blob(['fetched'], { type: 'image/jpeg' }) } as Response
  }))
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('imageFilesFromClipboardItems', () => {
  it('makes one file per image type, named with the prefix and the type\'s extension', async () => {
    const files = await imageFilesFromClipboardItems(
      [item({ 'text/plain': new Blob(['words']), 'image/png': png(), 'image/webp': new Blob(['w'], { type: 'image/webp' }) })],
      'clipboard-image', WARNINGS
    )
    expect(files.map(f => [f.name, f.type])).toEqual([['clipboard-image.png', 'image/png'], ['clipboard-image.webp', 'image/webp']])
    expect(files[0].size).toBe('png-bytes'.length)
    expect(fetched).toEqual([])
  })

  it('names the files after the caller\'s prefix', async () => {
    const files = await imageFilesFromClipboardItems([item({ 'image/png': png() })], 'pasted-image', WARNINGS)
    expect(files.map(f => f.name)).toEqual(['pasted-image.png'])
  })

  it('warns about a type it cannot read, in the caller\'s words, and keeps the others', async () => {
    const failure = new Error('denied')
    const files = await imageFilesFromClipboardItems(
      [item({ 'image/gif': failure, 'image/png': png() })],
      'pasted-image', { source: 'inline paste fallback', image: 'inline' }
    )
    expect(files.map(f => f.name)).toEqual(['pasted-image.png'])
    expect(console.warn).toHaveBeenCalledWith('Failed to read type image/gif from inline paste fallback:', failure)
  })

  it('reads a data: <img> out of copied HTML when the item has no image type', async () => {
    const files = await imageFilesFromClipboardItems(
      [item({ 'text/html': html('<p>text</p><img src="data:image/png;base64,AAAA">') })],
      'clipboard-image', WARNINGS
    )
    expect(fetched.map(f => f.url)).toEqual(['data:image/png;base64,AAAA'])
    expect(fetched[0].init).toBeUndefined()
    expect(files.map(f => [f.name, f.type])).toEqual([['clipboard-image.png', 'image/jpeg']])
  })

  it('fetches an http <img> with CORS, and skips one that cannot be fetched with a warning', async () => {
    const page = item({ 'text/html': html('<img src="https://site.example.com/a.png"><img src="https://site.example.com/b.png">') })
    const files = await imageFilesFromClipboardItems([page], 'pasted-image', WARNINGS)
    expect(fetched).toEqual([
      { url: 'https://site.example.com/a.png', init: { mode: 'cors' } },
      { url: 'https://site.example.com/b.png', init: { mode: 'cors' } }
    ])
    expect(files.map(f => f.name)).toEqual(['pasted-image.png', 'pasted-image.png'])

    fetchFails = true
    const none = await imageFilesFromClipboardItems([page], 'pasted-image', { source: 'inline paste fallback', image: 'inline' })
    expect(none).toEqual([])
    expect(console.warn).toHaveBeenCalledWith('Failed to fetch external inline image:', expect.any(TypeError))
  })

  it('leaves the HTML alone once any file has been found, counted across the items', async () => {
    const page = item({ 'text/html': html('<img src="https://site.example.com/a.png">') })
    // An item with both: the image type wins and its HTML is not read.
    const both = await imageFilesFromClipboardItems(
      [item({ 'image/png': png(), 'text/html': html('<img src="https://site.example.com/a.png">') })], 'clipboard-image', WARNINGS)
    expect(both.map(f => f.name)).toEqual(['clipboard-image.png'])
    // A later item's HTML is skipped too once an earlier item gave a file...
    const imageFirst = await imageFilesFromClipboardItems([item({ 'image/png': png() }), page], 'clipboard-image', WARNINGS)
    expect(imageFirst).toHaveLength(1)
    expect(fetched).toEqual([])
    // ...but HTML read first does not stop a later item's image type.
    const htmlFirst = await imageFilesFromClipboardItems([page, item({ 'image/png': png() })], 'clipboard-image', WARNINGS)
    expect(htmlFirst.map(f => f.type)).toEqual(['image/jpeg', 'image/png'])
  })

  it('warns and goes on when an item\'s HTML cannot be read', async () => {
    const failure = new Error('denied')
    const files = await imageFilesFromClipboardItems(
      [item({ 'text/html': failure }), item({ 'image/png': png() })], 'clipboard-image', WARNINGS)
    expect(files.map(f => f.name)).toEqual(['clipboard-image.png'])
    expect(console.warn).toHaveBeenCalledWith('Failed to parse HTML from clipboard:', failure)
  })

  it('finds nothing in text-only clipboard contents', async () => {
    expect(await imageFilesFromClipboardItems([item({ 'text/plain': new Blob(['words']) })], 'clipboard-image', WARNINGS)).toEqual([])
    expect(await imageFilesFromClipboardItems([], 'clipboard-image', WARNINGS)).toEqual([])
  })
})
