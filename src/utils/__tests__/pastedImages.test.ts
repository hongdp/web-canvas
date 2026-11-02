import { describe, it, expect } from 'vitest'
import { cleanPastedImages, isPlaceholderImageSrc, isRemoteImageSrc, replaceImageSrcs } from '../pastedImages'

const LAN_PICS = 'http://192.0.2.10:9100'

describe('cleanPastedImages', () => {
  it('drops forum placeholders and collects the real remote images', () => {
    const html =
      `<p>一<img src="${LAN_PICS}/pics/demo/a.jpg"></p>` +
      `<p><img src="https://forum.example/images/default/attachimg.gif" alt="x">二</p>` +
      `<p><img src="${LAN_PICS}/pics/demo/b.jpg"><img src="${LAN_PICS}/pics/demo/a.jpg"></p>`
    const { html: out, remote } = cleanPastedImages(html)
    expect(out).not.toContain('attachimg.gif')
    expect(out).toContain('二')
    expect(remote).toEqual([`${LAN_PICS}/pics/demo/a.jpg`, `${LAN_PICS}/pics/demo/b.jpg`])
  })

  it('promotes the real address a lazy-loading placeholder holds', () => {
    const html =
      '<img src="https://bbs.example/static/image/common/none.gif" zoomfile="/data/attachment/forum/1.jpg" file="data/attachment/forum/1.jpg">' +
      '<img src="https://pics.example/spacer.gif" data-original="https://cdn.example/2.png">' +
      '<img data-src="//cdn.example/3.png">'
    const { html: out, remote } = cleanPastedImages(html)
    expect(remote).toEqual([
      'https://bbs.example/data/attachment/forum/1.jpg',
      'https://cdn.example/2.png',
      'https://cdn.example/3.png'
    ])
    expect(out).not.toMatch(/none\.gif|spacer\.gif/)
  })

  it('resolves a forum placeholder\'s path-relative lazy address against the forum root in its src', () => {
    const { remote } = cleanPastedImages(
      '<img src="https://bbs.example/forum/static/image/common/loading.gif" file="data/attachment/x.jpg">' +
      '<img src="https://bbs.example/forum/images/default/attachimg.gif" zoomfile="attachments/y.jpg">'
    )
    expect(remote).toEqual(['https://bbs.example/forum/data/attachment/x.jpg', 'https://bbs.example/forum/attachments/y.jpg'])
  })

  it('drops a spacer whose lazy address is path-relative (its directory says nothing about the page)', () => {
    const { html: out, remote } = cleanPastedImages('<p>t<img src="https://pics.example/a/spacer.gif" data-src="b.jpg"></p>')
    expect(out).toBe('<p>t</p>')
    expect(remote).toEqual([])
  })

  it('treats a generic spacer name as a placeholder only on evidence', () => {
    const { html: out, remote } = cleanPastedImages(
      '<img src="https://pics.example/art/loading.gif" alt="a real picture">' +
      '<img src="https://pics.example/x/blank.gif" width="1" height="1">' +
      '<img src="https://pics.example/y/none.gif" data-src="https://cdn.example/5.jpg">'
    )
    expect(remote).toEqual(['https://pics.example/art/loading.gif', 'https://cdn.example/5.jpg'])
    expect(out).not.toContain('blank.gif')
  })

  it('takes the lazy address over an inline placeholder, and keeps a real inline image', () => {
    const { html: out, remote } = cleanPastedImages(
      '<img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-original="https://cdn.example/4.jpg">' +
      '<img src="data:image/png;base64,AAAA">'
    )
    expect(remote).toEqual(['https://cdn.example/4.jpg'])
    expect(out).toContain('src="data:image/png;base64,AAAA"')
  })

  it('writes a trimmed address back, so the swap finds the image by it', () => {
    const { html: out, remote } = cleanPastedImages('<p><img src="  https://pics.example/a.jpg\n"></p>')
    expect(remote).toEqual(['https://pics.example/a.jpg'])
    expect(out).toBe('<p><img src="https://pics.example/a.jpg"></p>')
  })

  it('leaves inline and relative images alone and returns HTML without images untouched', () => {
    const inline = '<p><img src="data:image/png;base64,AAAA"></p>'
    expect(cleanPastedImages(inline)).toEqual({ html: inline, remote: [] })
    const plain = '<p>a<br>b</p>'
    expect(cleanPastedImages(plain)).toEqual({ html: plain, remote: [] })
  })
})

describe('replaceImageSrcs', () => {
  it('touches only the src of <img> tags', () => {
    const html = '<p>src="https://h.example/a.jpg"</p><a src="https://h.example/a.jpg">x</a><img alt="q" src="https://h.example/a.jpg">'
    const out = replaceImageSrcs(html, new Map([['https://h.example/a.jpg', 'data:image/jpeg;base64,QQ==']]))
    expect(out).toBe('<p>src="https://h.example/a.jpg"</p><a src="https://h.example/a.jpg">x</a><img alt="q" src="data:image/jpeg;base64,QQ==">')
  })

  it('replaces exactly the src attributes named, as a serializer escapes them', () => {
    const html = '<p>a &amp; src="x"<img src="https://h.example/a.jpg?x=1&amp;y=2"><img src="https://h.example/b.jpg"></p>'
    const out = replaceImageSrcs(html, new Map([['https://h.example/a.jpg?x=1&y=2', 'data:image/jpeg;base64,QQ==']]))
    expect(out).toBe('<p>a &amp; src="x"<img src="data:image/jpeg;base64,QQ=="><img src="https://h.example/b.jpg"></p>')
  })
})

describe('image src predicates', () => {
  it('knows the placeholders', () => {
    expect(isPlaceholderImageSrc('http://h/images/default/attachimg.gif')).toBe(true)
    expect(isPlaceholderImageSrc('images/default/attachimg.gif?x=1')).toBe(true)
    expect(isPlaceholderImageSrc('http://h/static/image/common/none.gif')).toBe(true)
    expect(isPlaceholderImageSrc('http://h/pics/none.gif.jpg')).toBe(false)
    expect(isPlaceholderImageSrc('http://h/pics/photo.gif')).toBe(false)
  })

  it('knows a remote address', () => {
    expect(isRemoteImageSrc('HTTP://h/a.jpg')).toBe(true)
    expect(isRemoteImageSrc('data:image/png;base64,AA')).toBe(false)
    expect(isRemoteImageSrc('/api/x.png')).toBe(false)
    expect(isRemoteImageSrc(null)).toBe(false)
  })
})
