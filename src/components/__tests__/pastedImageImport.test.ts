import { describe, it, expect, afterEach, vi } from 'vitest'
import { Editor } from '@tiptap/core'
import StarterKit from '@tiptap/starter-kit'
import { closeHistory } from '@tiptap/pm/history'
import { CustomImage } from '../editorExtensions'
import { PastedImageImport, resetPastedImageImports, hasPastedImageImports, chapterSettled, LANDING_COALESCE_MS, type ImportPastedImages, type ImportLanding } from '../pastedImageImport'
import { importPastedImages, applyImportedImagesToStore, waitForRunWrites, PASTE_IMAGE_BATCH, PASTE_BUSY_TOTAL_MS, RUN_SETTLE_WINDOW_MS, MAX_IMPORT_REQUESTS_IN_FLIGHT, resetPastedImageServiceState, type PastedImageResult } from '../../services/pastedImages'
import { IMPORT_RETRY_MS, MAX_PASTE_IMPORT } from '../../utils/pastedImages'
import { useAppStore } from '../../store/useAppStore'
import type { CanvasDocument } from '../../types/document'
import { adoptServerChapter } from '../../store/documentSync'

/**
 * Drives real TipTap editors through ProseMirror's own paste path
 * (view.pasteHTML), so the plugin's transformPastedHTML runs exactly as on a
 * user's Ctrl+V.
 */
const editors: Editor[] = []
const A = 'http://192.0.2.10:9100/pics/demo/a.jpg'
const B = 'http://192.0.2.10:9100/pics/demo/b.jpg'
const DATA_A = 'data:image/jpeg;base64,QUFB'
const DATA_B = 'data:image/jpeg;base64,QkJC'
const C = 'http://192.0.2.10:9100/pics/demo/c.jpg'
const DATA_C = 'data:image/jpeg;base64,Q0ND'

const makeEditor = (importImages: ImportPastedImages, landing: ImportLanding | null = null, content = '<p>开头</p>', documentId = 'doc-a') => {
  const editor = new Editor({
    element: document.createElement('div'),
    extensions: [StarterKit, CustomImage, PastedImageImport.configure({ importImages, documentId, landing })],
    content
  })
  editor.commands.setTextSelection(editor.state.doc.content.size - 1)
  editors.push(editor)
  return editor
}

/** ProseMirror's paste path; jsdom has no ClipboardEvent, so a plain event stands in for it. */
const paste = (e: Editor, html: string) => e.view.pasteHTML(html, new Event('paste') as ClipboardEvent)

/** Let the landing's promise chain run. */
const settle = async () => { for (let i = 0; i < 5; i++) await Promise.resolve() }

/** An importer whose batches are released by the test; the import ends with a batch released without `more`. */
const deferredImporter = () => {
  let batch: (results: PastedImageResult[]) => void = () => {}
  let end: () => void = () => {}
  const calls: string[][] = []
  const importImages: ImportPastedImages = (srcs, onBatch) => {
    calls.push(srcs)
    batch = onBatch
    return new Promise<void>((resolve) => { end = resolve })
  }
  const release = async (r: PastedImageResult[], more = false) => {
    batch(r)
    if (!more) end()
    await settle()
  }
  return { importImages, calls, release }
}

const fakeLanding = (over: Partial<ImportLanding> = {}): ImportLanding => ({
  isLocked: () => false,
  waitForRunWrites: () => Promise.resolve(),
  applyToStore: vi.fn(() => true),
  ...over
})

afterEach(() => {
  editors.splice(0).forEach((e) => { if (!e.isDestroyed) e.destroy() })
  resetPastedImageImports()
  resetPastedImageServiceState()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('PastedImageImport', () => {
  it('pastes without placeholders, then swaps a batch\'s srcs in one transaction', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p>甲<img src="${A}"><img src="https://forum.example/images/default/attachimg.gif"><img src="${B}"></p>`)
    expect(imp.calls).toEqual([[A, B]])
    expect(e.getHTML()).toContain(`src="${A}"`)
    expect(e.getHTML()).not.toContain('attachimg.gif')

    const published: string[] = []
    e.on('update', ({ editor }) => published.push(editor.getHTML()))
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    await imp.release([{ src: A, dataUrl: DATA_A }, { src: B, dataUrl: DATA_B }, { src: 'http://x.example/c.jpg', error: 'no' }])
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(e.getHTML()).toContain(`src="${DATA_B}"`)
    expect(published).toHaveLength(1)   // one save of the chapter for the batch
  })

  it('lands batches together within a few seconds, so a slow host does not hold back the rest for long', async () => {
    vi.useFakeTimers()
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"><img src="${B}"><img src="${C}"></p>`)
    const published: string[] = []
    e.on('update', ({ editor }) => published.push(editor.getHTML()))
    await imp.release([{ src: A, dataUrl: DATA_A }], true)
    await imp.release([{ src: B, dataUrl: DATA_B }], true)
    expect(published).toEqual([])                          // not one save per batch
    await vi.advanceTimersByTimeAsync(LANDING_COALESCE_MS)
    expect(published).toHaveLength(1)                      // the two batches, one save
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(e.getHTML()).toContain(`src="${DATA_B}"`)
    expect(e.getHTML()).toContain(`src="${C}"`)            // the slow one did not hold them back
    await imp.release([{ src: C, dataUrl: DATA_C }])       // the import ends: lands at once
    expect(e.getHTML()).toContain(`src="${DATA_C}"`)
  })

  it('fetches nothing again for an image pasted a second time', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    paste(e, `<p>又一次<img src="${A}"><img src="${B}"></p>`)
    expect(imp.calls).toEqual([[A], [B]])                  // only the new one
    expect(e.getHTML().match(/data:image\/jpeg;base64,QUFB/g)).toHaveLength(2)   // the known one swapped in the paste
  })

  it('waits for the run\'s write before a swap even when the chapter was never locked', async () => {
    let writesLanded: () => void = () => {}
    const waitForRunWrites = vi.fn(() => new Promise<void>((resolve) => { writesLanded = resolve }))
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ waitForRunWrites }))
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(waitForRunWrites).toHaveBeenCalledWith('doc-a')
    expect(e.getHTML()).not.toContain(DATA_A)
    writesLanded()
    await settle()
    expect(e.getHTML()).toContain(DATA_A)
  })

  it('imports at most MAX_PASTE_IMPORT images from one paste', () => {
    const imp = deferredImporter()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    const e = makeEditor(imp.importImages)
    const imgs = Array.from({ length: MAX_PASTE_IMPORT + 5 }, (_, i) => `<img src="https://pics.example/${i}.jpg">`).join('')
    paste(e, `<p>${imgs}</p>`)
    expect(imp.calls[0]).toHaveLength(MAX_PASTE_IMPORT)
  })

  it('keeps the paste one undo step: Undo after the import removes the pasted images', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    const before = e.getHTML()
    paste(e, `<p>甲<img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(e.getHTML()).toContain(DATA_A)
    e.commands.undo()
    expect(e.getHTML()).toBe(before)
  })

  it('finds the image by src even after the user typed ahead of it, and leaves the selection where it was', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"></p>`)
    e.commands.insertContentAt(1, '新的字')
    e.commands.setTextSelection(2)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(e.getHTML()).toContain('新的字')
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(e.state.selection.from).toBe(2)
  })

  it('waits while the chapter is read-only, and after the lock until the run\'s write has landed', async () => {
    vi.useFakeTimers()
    let writesLanded: () => void = () => {}
    const waitForRunWrites = vi.fn(() => new Promise<void>((resolve) => { writesLanded = resolve }))
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ waitForRunWrites }))
    paste(e, `<p><img src="${A}"></p>`)
    e.setEditable(false, false)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS * 3)
    expect(e.getHTML()).not.toContain(DATA_A)
    e.setEditable(true, false)
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS)
    expect(waitForRunWrites).toHaveBeenCalledWith('doc-a')
    expect(e.getHTML()).not.toContain(DATA_A)   // the run's write is still on the way
    writesLanded()
    await settle()
    expect(e.getHTML()).toContain(DATA_A)
  })

  it('does not swap if a run locks the chapter again while waiting for its write', async () => {
    vi.useFakeTimers()
    const pending: Array<() => void> = []
    const waitForRunWrites = vi.fn(() => new Promise<void>((resolve) => { pending.push(resolve) }))
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ waitForRunWrites }))
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    e.setEditable(false, false)   // a new run takes the chapter meanwhile
    pending.shift()!()
    await settle()
    expect(e.getHTML()).not.toContain(DATA_A)
    e.setEditable(true, false)
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS)
    pending.shift()!()
    await settle()
    expect(e.getHTML()).toContain(DATA_A)
  })

  it('lands in the editor mounted for the chapter since, not the store, when the writer came back to it', async () => {
    const imp = deferredImporter()
    const landing = fakeLanding()
    const first = makeEditor(imp.importImages, landing)
    paste(first, `<p><img src="${A}"></p>`)
    first.destroy()
    const again = makeEditor(imp.importImages, landing, `<p>回来<img src="${A}">了</p>`)
    again.commands.setTextSelection(2)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(again.getHTML()).toContain(`src="${DATA_A}"`)
    expect(again.state.selection.from).toBe(2)   // no whole-document replace: the cursor stays
    expect(landing.applyToStore).not.toHaveBeenCalled()
  })

  it('with no editor mounted, waits out the lock and the run\'s write before touching the store', async () => {
    vi.useFakeTimers()
    let locked = true
    let writesLanded: () => void = () => {}
    const landing = fakeLanding({
      isLocked: () => locked,
      waitForRunWrites: vi.fn(() => new Promise<void>((resolve) => { writesLanded = resolve }))
    })
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, landing)
    paste(e, `<p><img src="${A}"></p>`)
    e.destroy()
    await imp.release([{ src: A, dataUrl: DATA_A }])
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS * 3)
    expect(landing.waitForRunWrites).not.toHaveBeenCalled()
    locked = false
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS)
    expect(landing.waitForRunWrites).toHaveBeenCalledWith('doc-a')
    expect(landing.applyToStore).not.toHaveBeenCalled()
    writesLanded()
    await settle()
    expect(landing.applyToStore).toHaveBeenCalledWith('doc-a', new Map([[A, DATA_A]]))
  })

  it('goes to the chapter in the store when no editor for it is mounted', async () => {
    const imp = deferredImporter()
    const landing = fakeLanding()
    const e = makeEditor(imp.importImages, landing)
    paste(e, `<p><img src="${A}"></p>`)
    e.destroy()
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(landing.applyToStore).toHaveBeenCalledWith('doc-a', new Map([[A, DATA_A]]))
  })

  it('swaps the images when Redo brings back a paste whose import landed while it was undone', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p>甲<img src="${A}"></p>`)
    e.commands.undo()
    await imp.release([{ src: A, dataUrl: DATA_A }]) // nothing in the chapter to swap now
    expect(e.getHTML()).not.toContain('<img')
    e.commands.redo()
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(e.getHTML()).not.toContain(`src="${A}"`)
  })

  it('swaps the image when Undo brings back one deleted before its import landed', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, null, '<p>开头</p>')
    paste(e, `<p>甲<img src="${A}"></p>`)
    let imagePos = -1
    e.state.doc.descendants((node, pos) => { if (node.type.name === 'image') imagePos = pos })
    e.view.dispatch(closeHistory(e.state.tr))   // the delete is its own undo step, as after a pause
    e.chain().setNodeSelection(imagePos).deleteSelection().run()
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(e.getHTML()).not.toContain('<img')
    e.commands.undo()
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(e.getHTML()).not.toContain(`src="${A}"`)
  })

  it('swaps again, through the store, when a server copy with the web address is set from outside', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p>甲<img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    const published: string[] = []
    e.on('update', ({ editor }) => published.push(editor.getHTML()))
    e.commands.setContent(`<p>服务器的版本<img src="${A}"></p>`, { emitUpdate: false })   // a 409 adopt, say
    await settle()
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(published.at(-1)).toContain(DATA_A)   // an ordinary transaction: onUpdate → the store
  })

  it('re-swaps a server copy adopted while read-only once the lock clears (the 409-adopt sequence)', async () => {
    vi.useFakeTimers()
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])   // swapped while editable
    e.setEditable(false, false)                          // a run locks the chapter, writes from the http read
    e.commands.setContent(`<p>运行写的<img src="${A}"></p>`, { emitUpdate: false })   // the 409 adopt, while locked
    await settle()
    expect(e.getHTML()).toContain(`src="${A}"`)          // nothing written into a read-only chapter
    const published: string[] = []
    e.on('update', ({ editor }) => published.push(editor.getHTML()))
    e.setEditable(true, false)                           // the lock clears: no transaction, a props update
    await settle()
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
    expect(published.at(-1)).toContain(DATA_A)           // and it reaches the store
  })

  it('scans nothing per streamed preview chunk while read-only', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    e.setEditable(false, false)
    const scans = vi.spyOn(e.state.doc.constructor.prototype, 'descendants')
    for (const chunk of ['预', '预览', '预览中']) e.commands.setContent(`<p>${chunk}<img src="${A}"></p>`, { emitUpdate: false })
    await settle()
    expect(scans).not.toHaveBeenCalled()
  })

  it('re-swaps in an editor mounted after the import landed in the store (switched away and back)', async () => {
    const imp = deferredImporter()
    const landing = fakeLanding()
    const first = makeEditor(imp.importImages, landing)
    paste(first, `<p><img src="${A}"></p>`)
    first.destroy()
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(landing.applyToStore).toHaveBeenCalled()
    const again = makeEditor(imp.importImages, landing, `<p><img src="${DATA_A}"></p>`)
    again.commands.setContent(`<p>冲突后的版本<img src="${A}"></p>`, { emitUpdate: false })   // a 409 adopt there
    await settle()
    expect(again.getHTML()).toContain(`src="${DATA_A}"`)
  })

  it('imports and swaps an address pasted with whitespace around it', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="  ${A}  "></p>`)
    expect(imp.calls).toEqual([[A]])
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(e.getHTML()).toContain(`src="${DATA_A}"`)
  })

  it('swaps an imported web address in content an editor is mounted on', async () => {
    const imp = deferredImporter()
    const landing = fakeLanding()
    const first = makeEditor(imp.importImages, landing)
    paste(first, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    first.destroy()                                   // the import is still in flight: its map is kept
    const again = makeEditor(imp.importImages, landing, `<p>旧的副本<img src="${A}"></p>`)
    await settle()
    expect(again.getHTML()).toContain(`src="${DATA_A}"`)
  })

  it('swaps an imported image dropped back with its web address, and only on a drop or paste', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p>甲<img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    const image = e.schema.nodes.image.create({ src: A })
    e.view.dispatch(e.state.tr.insert(1, image))                               // an ordinary insert: left alone
    expect(e.getHTML()).toContain(`src="${A}"`)
    e.view.dispatch(e.state.tr.insert(1, image).setMeta('uiEvent', 'drop'))    // a drop: swapped
    let webAddresses = 0
    e.state.doc.descendants((node) => { if (node.attrs.src === A) webAddresses += 1 })
    expect(webAddresses).toBe(1)                     // the dropped one swapped; the plain insert untouched
  })

  it('forgets a chapter\'s imports once no editor shows it and nothing is in flight', async () => {
    let finish: () => void = () => {}
    const importImages: ImportPastedImages = (_srcs, onBatch) => new Promise<void>((resolve) => {
      finish = () => { onBatch([{ src: A, dataUrl: DATA_A }]); resolve() }
    })
    const e = makeEditor(importImages)
    paste(e, `<p><img src="${A}"></p>`)
    finish()
    await settle()
    expect(hasPastedImageImports('doc-a')).toBe(true)    // shown and fresh: kept
    e.destroy()
    expect(hasPastedImageImports('doc-a')).toBe(true)    // its swapped HTML has not synced yet: kept
    chapterSettled('doc-a')
    expect(hasPastedImageImports('doc-a')).toBe(false)   // unshown, idle, synced: forgotten
  })

  it('keeps nothing for a landing that changed nothing (the paste undone before its images came)', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, `<p><img src="${A}"></p>`)
    e.commands.undo()
    await imp.release([{ src: A, dataUrl: DATA_A }])
    e.destroy()
    expect(hasPastedImageImports('doc-a')).toBe(false)
  })

  it('does not call the importer for a paste without remote images', () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages)
    paste(e, '<p>纯文字</p>')
    expect(imp.calls).toEqual([])
  })
})

describe('the store side of a landing', () => {
  const doc = (content: string, revision = 1) =>
    ({ id: 'doc-a', title: 'T', content, revision, createdAt: '', updatedAt: '' }) as unknown as CanvasDocument

  afterEach(() => useAppStore.setState({ documents: [] }))

  it('puts the swaps back into a server copy adopted for a chapter no editor shows, and forgets them once synced', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ applyToStore: applyImportedImagesToStore }))
    paste(e, `<p><img src="${A}"></p>`)
    e.destroy()
    useAppStore.setState({ documents: [doc(`<p><img src="${A}"></p>`)] })
    await imp.release([{ src: A, dataUrl: DATA_A }])                      // lands in the store
    expect(useAppStore.getState().documents[0].content).toContain(DATA_A)
    adoptServerChapter('doc-a', { content: `<p>另一处的写入<img src="${A}"></p>`, revision: 7 })   // a 409 adopt
    await settle()
    const adopted = useAppStore.getState().documents[0]
    expect(adopted.content).toBe(`<p>另一处的写入<img src="${DATA_A}"></p>`)
    expect(adopted.unsynced).toBe(true)                                   // saved again with the swap
    expect(hasPastedImageImports('doc-a')).toBe(true)
    useAppStore.setState({ documents: [{ ...adopted, unsynced: false }] })   // the save landed
    expect(hasPastedImageImports('doc-a')).toBe(false)
  })

  it('forgets a chapter that leaves the store (deleted, or another book opened)', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ applyToStore: applyImportedImagesToStore }))
    paste(e, `<p><img src="${A}"></p>`)
    e.destroy()
    useAppStore.setState({ documents: [doc(`<p><img src="${A}"></p>`)] })
    await imp.release([{ src: A, dataUrl: DATA_A }])
    expect(hasPastedImageImports('doc-a')).toBe(true)     // swapped in the store, not yet synced
    useAppStore.setState({ documents: [] })
    expect(hasPastedImageImports('doc-a')).toBe(false)
  })

  it('waits out a run writing the chapter before putting swaps back into an adopted copy', async () => {
    vi.useFakeTimers()
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding({ applyToStore: applyImportedImagesToStore }))
    paste(e, `<p><img src="${A}"></p>`)
    e.destroy()
    useAppStore.setState({ documents: [doc(`<p><img src="${A}"></p>`)] })
    await imp.release([{ src: A, dataUrl: DATA_A }])
    useAppStore.setState({ isStreaming: true, editLockedIds: ['doc-a'] })
    adoptServerChapter('doc-a', { content: `<p>运行写的<img src="${A}"></p>`, revision: 7 })
    adoptServerChapter('doc-a', { content: `<p>运行写的<img src="${A}"></p>`, revision: 8 })   // each run write adopts
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS * 3)
    expect(useAppStore.getState().documents[0].content).toContain(`src="${A}"`)   // not into a chapter a run writes
    const fetchFn = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ revision: 8 })))
    useAppStore.setState({ isStreaming: false, editLockedIds: [] })
    await vi.advanceTimersByTimeAsync(IMPORT_RETRY_MS)
    expect(fetchFn).toHaveBeenCalledTimes(1)                                        // one re-apply for both adopts
    expect(useAppStore.getState().documents[0].content).toContain(`src="${DATA_A}"`)
  })

  it('leaves an adopted copy of a chapter an editor shows to that editor', async () => {
    const imp = deferredImporter()
    const e = makeEditor(imp.importImages, fakeLanding())
    paste(e, `<p><img src="${A}"></p>`)
    await imp.release([{ src: A, dataUrl: DATA_A }])
    useAppStore.setState({ documents: [doc(`<p><img src="${A}"></p>`)], isStreaming: true, editLockedIds: [] })
    const fetchFn = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ revision: 9 })))
    adoptServerChapter('doc-a', { content: `<p>别处写的<img src="${A}"></p>`, revision: 9 })   // a run's write event
    await settle()
    expect(fetchFn).not.toHaveBeenCalled()                                         // no store-side re-apply started
    expect(useAppStore.getState().documents[0].content).toContain(`src="${A}"`)   // the store path stays out
    useAppStore.setState({ isStreaming: false })
  })

  it('applyImportedImagesToStore swaps exactly those srcs and leaves the chapter unsynced for the save', () => {
    useAppStore.setState({ documents: [doc(`<p>x<img src="${A}"><img src="${B}"></p>`)] })
    applyImportedImagesToStore('doc-a', new Map([[A, DATA_A]]))
    const stored = useAppStore.getState().documents[0]
    expect(stored.content).toBe(`<p>x<img src="${DATA_A}"><img src="${B}"></p>`)
    expect(stored.unsynced).toBe(true)
    applyImportedImagesToStore('doc-other-book', new Map([[A, DATA_A]]))   // not loaded: left alone
  })

  it('waitForRunWrites skips the chapter GET when no run is active and none ended recently', async () => {
    vi.useFakeTimers()
    vi.advanceTimersByTime(RUN_SETTLE_WINDOW_MS + 1)
    useAppStore.setState({ activeBookId: 'book-x', documents: [doc('<p></p>', 3)], isStreaming: false })
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ revision: 5 })))
    await waitForRunWrites('doc-a', fetchFn as unknown as typeof fetch)
    expect(fetchFn).not.toHaveBeenCalled()
  })

  it('waitForRunWrites asks for the revision alone, even for a chapter the run never locked, once for batches landing together', async () => {
    vi.useFakeTimers()
    vi.advanceTimersByTime(RUN_SETTLE_WINDOW_MS + 1)
    useAppStore.setState({ activeBookId: 'book-x', documents: [doc('<p></p>', 5)], isStreaming: true, editLockedIds: ['doc-other'] })
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ revision: 5 })))
    await Promise.all([1, 2, 3].map(() => waitForRunWrites('doc-a', fetchFn as unknown as typeof fetch)))
    expect(fetchFn).toHaveBeenCalledTimes(1)        // three batches, one request
    expect(fetchFn).toHaveBeenCalledWith('/api/books/book-x/documents/doc-a/revision')
    useAppStore.setState({ isStreaming: false, editLockedIds: [] })
  })

  it('waitForRunWrites resolves once the chapter here reaches the server\'s revision', async () => {
    vi.useFakeTimers()
    useAppStore.setState({ isStreaming: true })
    useAppStore.setState({ isStreaming: false })   // a run just ended
    useAppStore.setState({ activeBookId: 'book-x', documents: [doc('<p></p>', 3)] })
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ revision: 5 })))
    let done = false
    void waitForRunWrites('doc-a', fetchFn as unknown as typeof fetch, 100, 10000).then(() => { done = true })
    await vi.advanceTimersByTimeAsync(500)
    expect(fetchFn).toHaveBeenCalledWith('/api/books/book-x/documents/doc-a/revision')
    expect(done).toBe(false)
    useAppStore.setState({ documents: [doc('<p>run wrote</p>', 5)] })
    await vi.advanceTimersByTimeAsync(100)
    expect(done).toBe(true)
  })
})

describe('importPastedImages', () => {
  it('posts in batches the server accepts and reports each batch as it returns', async () => {
    const srcs = Array.from({ length: PASTE_IMAGE_BATCH + 2 }, (_, i) => `https://pics.example/${i}.jpg`)
    const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const batch = JSON.parse(String(init?.body)).srcs as string[]
      if (batch.length === 2) return new Response(JSON.stringify({ detail: 'boom' }), { status: 500 })
      return new Response(JSON.stringify({ images: batch.map((src) => ({ src, dataUrl: 'data:image/jpeg;base64,AA' })) }))
    })
    const batches: number[] = []
    const out = await importPastedImages(srcs, (r) => batches.push(r.length), fetchFn as unknown as typeof fetch)
    expect(batches).toEqual([PASTE_IMAGE_BATCH, 2])
    expect(fetchFn).toHaveBeenCalledTimes(2)
    expect(fetchFn.mock.calls[0][0]).toBe('/api/web/paste-images')
    expect(out.filter((r) => r.dataUrl)).toHaveLength(PASTE_IMAGE_BATCH)
    expect(out.slice(-2).every((r) => r.error === 'boom')).toBe(true)
  })

  it('tries a batch the server answered 429 again, and lands what the retry brings', async () => {
    vi.useFakeTimers()
    let calls = 0
    const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      calls += 1
      if (calls === 1) return new Response(JSON.stringify({ detail: 'busy' }), { status: 429, headers: { 'Retry-After': '1' } })
      const batch = JSON.parse(String(init?.body)).srcs as string[]
      return new Response(JSON.stringify({ images: batch.map((src) => ({ src, dataUrl: DATA_A })) }))
    })
    const landed: PastedImageResult[][] = []
    const run = importPastedImages(['https://pics.example/1.jpg'], (r) => landed.push(r), fetchFn as unknown as typeof fetch)
    await vi.advanceTimersByTimeAsync(1999)
    expect(fetchFn).toHaveBeenCalledTimes(1)   // max(Retry-After 1 s, the 2 s first back-off)
    await vi.advanceTimersByTimeAsync(1)
    const out = await run
    expect(fetchFn).toHaveBeenCalledTimes(2)
    expect(out).toEqual([{ src: 'https://pics.example/1.jpg', dataUrl: DATA_A }])
    expect(landed).toHaveLength(1)
  })

  it('backs off, doubling, when a 429 names no Retry-After', async () => {
    vi.useFakeTimers()
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ detail: 'busy' }), { status: 429 }))
    void importPastedImages(['https://pics.example/1.jpg'], undefined, fetchFn as unknown as typeof fetch)
    await vi.advanceTimersByTimeAsync(1999)
    expect(fetchFn).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(fetchFn).toHaveBeenCalledTimes(2)        // after 2 s
    await vi.advanceTimersByTimeAsync(3999)
    expect(fetchFn).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(fetchFn).toHaveBeenCalledTimes(3)        // after 4 s more
    await vi.advanceTimersByTimeAsync(PASTE_BUSY_TOTAL_MS)
  })

  it('sends again the images the server marked retryable, and only those', async () => {
    vi.useFakeTimers()
    const bodies: string[][] = []
    const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const srcs = JSON.parse(String(init?.body)).srcs as string[]
      bodies.push(srcs)
      const images = srcs.map((src, i) => bodies.length === 1 && i === 1
        ? { src, error: 'could not be imported', retry: true }
        : { src, dataUrl: DATA_A })
      return new Response(JSON.stringify({ images }))
    })
    const run = importPastedImages(['https://pics.example/1.jpg', 'https://pics.example/2.jpg'], undefined, fetchFn as unknown as typeof fetch)
    await vi.advanceTimersByTimeAsync(2000)
    const out = await run
    expect(bodies).toEqual([['https://pics.example/1.jpg', 'https://pics.example/2.jpg'], ['https://pics.example/2.jpg']])
    expect(out.every((r) => r.dataUrl === DATA_A)).toBe(true)
  })

  it('keeps retrying a busy batch within an overall time bound, then gives up', async () => {
    vi.useFakeTimers()
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ detail: 'busy' }), { status: 429, headers: { 'Retry-After': '10' } }))
    let out: PastedImageResult[] | null = null
    void importPastedImages(['https://pics.example/1.jpg'], undefined, fetchFn as unknown as typeof fetch).then((o) => { out = o })
    await vi.advanceTimersByTimeAsync(60000)
    expect(out).toBeNull()                          // a minute of 429s: still trying
    expect(fetchFn.mock.calls.length).toBeGreaterThan(4)
    await vi.advanceTimersByTimeAsync(PASTE_BUSY_TOTAL_MS)
    expect(out![0].error).toBe('busy')
  })

  it('keeps at most two import requests in flight across pastes', async () => {
    const pending: Array<() => void> = []
    let inFlight = 0
    let peak = 0
    const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      inFlight += 1
      peak = Math.max(peak, inFlight)
      await new Promise<void>((resolve) => pending.push(resolve))
      inFlight -= 1
      const batch = JSON.parse(String(init?.body)).srcs as string[]
      return new Response(JSON.stringify({ images: batch.map((src) => ({ src, dataUrl: DATA_A })) }))
    })
    const pastes = [1, 2, 3].map((n) => importPastedImages([`https://pics.example/${n}.jpg`], undefined, fetchFn as unknown as typeof fetch))
    await vi.waitFor(() => expect(fetchFn).toHaveBeenCalledTimes(2))
    await settle()
    expect(fetchFn).toHaveBeenCalledTimes(2)   // the third paste waits
    pending.shift()!()
    await vi.waitFor(() => expect(fetchFn).toHaveBeenCalledTimes(3))
    while (pending.length) pending.shift()!()
    const outs = await Promise.all(pastes)
    expect(outs.every((o) => o[0].dataUrl === DATA_A)).toBe(true)
    expect(peak).toBe(MAX_IMPORT_REQUESTS_IN_FLIGHT)
  })

  it('reports a network failure on every src of the batch', async () => {
    const fetchFn = vi.fn(async () => { throw new Error('offline') })
    const out = await importPastedImages(['https://a.example/1.jpg'], undefined, fetchFn as unknown as typeof fetch)
    expect(out).toEqual([{ src: 'https://a.example/1.jpg', error: 'offline' }])
  })
})
