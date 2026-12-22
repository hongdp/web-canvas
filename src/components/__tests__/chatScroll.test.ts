import { describe, expect, it, vi } from 'vitest'
import { createElement, act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { chatScrollBehavior, scrollChatToBottom, useChatAutoScroll } from '../chatScroll'

const JUMP = { behavior: 'instant', force: true }

describe('chatScrollBehavior', () => {
  it('jumps to the end when a hidden list is opened, as the phone dock is after a reload', () => {
    expect(chatScrollBehavior({ count: 12, shown: false }, { count: 12, shown: true })).toEqual(JUMP)
  })

  it('does nothing while the list is hidden or empty', () => {
    expect(chatScrollBehavior(null, { count: 12, shown: false })).toBeNull()
    expect(chatScrollBehavior({ count: 3, shown: false }, { count: 4, shown: false })).toBeNull()
    expect(chatScrollBehavior(null, { count: 0, shown: true })).toBeNull()
  })

  it('jumps when the history first loads into a visible list', () => {
    expect(chatScrollBehavior(null, { count: 12, shown: true })).toEqual(JUMP)
    expect(chatScrollBehavior({ count: 0, shown: true }, { count: 12, shown: true })).toEqual(JUMP)
  })

  it('follows a new or growing message only while the reader is at the end', () => {
    const follow = { behavior: 'instant', force: false }
    expect(chatScrollBehavior({ count: 12, shown: true }, { count: 13, shown: true })).toEqual(follow)
    expect(chatScrollBehavior({ count: 13, shown: true }, { count: 13, shown: true })).toEqual(follow)
  })

  it('jumps when the list is replaced by another book\'s history', () => {
    expect(chatScrollBehavior({ count: 30, shown: true }, { count: 31, shown: true, replaced: true })).toEqual(JUMP)
  })

  it('brings the reader back to the end when they send a message', () => {
    expect(chatScrollBehavior({ count: 12, shown: true }, { count: 14, shown: true, userSent: true }))
      .toEqual({ behavior: 'smooth', force: true })
  })
})

describe('scrollChatToBottom', () => {
  it('sets the list position directly for a jump and animates otherwise', () => {
    const el = document.createElement('div')
    Object.defineProperty(el, 'scrollHeight', { value: 900 })
    el.scrollTo = vi.fn()
    scrollChatToBottom(el, 'instant')
    expect(el.scrollTop).toBe(900)
    expect(el.scrollTo).not.toHaveBeenCalled()
    scrollChatToBottom(el, 'smooth')
    expect(el.scrollTo).toHaveBeenCalledWith({ top: 900, behavior: 'smooth' })
  })
})

type Msg = { id: string; role: 'user' | 'assistant'; content: string }

describe('useChatAutoScroll', () => {
  // The list element is made by the test, so its sizes can be set; the hook only needs the ref.
  const setup = () => {
    const el = document.createElement('div')
    let height = 900
    Object.defineProperty(el, 'scrollHeight', { get: () => height })
    Object.defineProperty(el, 'clientHeight', { value: 300 })
    el.scrollTo = vi.fn()
    const ref = { current: el }
    let root: Root
    const Probe = ({ messages, shown }: { messages: Msg[]; shown: boolean }) => {
      useChatAutoScroll(ref, messages, shown)
      return null
    }
    act(() => { root = createRoot(document.createElement('div')) })
    return {
      el,
      grow: (by: number) => { height += by },
      render: (messages: Msg[], shown: boolean) => act(() => root.render(createElement(Probe, { messages, shown }))),
      unmount: () => act(() => root.unmount()),
    }
  }
  const history: Msg[] = [
    { id: 'm1', role: 'user', content: 'a' },
    { id: 'm2', role: 'assistant', content: 'b' },
    { id: 'm3', role: 'user', content: 'c' },
  ]
  const scrollUserTo = (el: HTMLElement, top: number) => {
    el.scrollTop = top
    el.dispatchEvent(new Event('scroll'))
  }

  it('lands at the newest message when the collapsed phone dock is opened after a reload', () => {
    const h = setup()
    h.render(history, false)
    expect(h.el.scrollTop).toBe(0)
    h.render(history, true)  // the same messages: only the list became visible
    expect(h.el.scrollTop).toBe(900)
    h.unmount()
  })

  it('jumps again when a picture loads while the reader is at the end, not after they scrolled up', () => {
    const h = setup()
    h.render(history, true)
    h.grow(120)
    h.el.dispatchEvent(new Event('load'))
    expect(h.el.scrollTop).toBe(1020)
    h.el.scrollTop = 100
    h.el.dispatchEvent(new Event('scroll'))
    h.grow(120)
    h.el.dispatchEvent(new Event('load'))
    expect(h.el.scrollTop).toBe(100)
    h.unmount()
  })

  it('lets the reader scroll up while a reply streams, and follows again once they return', () => {
    const h = setup()
    const reply = (content: string): Msg[] => [...history, { id: 'reply', role: 'assistant', content }]
    h.render(reply('x'), true)
    expect(h.el.scrollTop).toBe(900)
    scrollUserTo(h.el, 200)
    h.grow(50)
    h.render(reply('xy'), true)
    h.grow(50)
    h.render(reply('xyz'), true)
    expect(h.el.scrollTop).toBe(200)
    expect(h.el.scrollTo).not.toHaveBeenCalled()
    scrollUserTo(h.el, 1000 - 300)  // back at the end (height 1000, client 300)
    h.grow(50)
    h.render(reply('xyzw'), true)
    expect(h.el.scrollTop).toBe(1050)
    h.unmount()
  })

  it('does not unpin when the list grows under a scroll still under way', () => {
    const h = setup()
    h.render(history, true)
    h.grow(400)  // the end moved away, but the list did not move up
    h.el.dispatchEvent(new Event('scroll'))
    h.render([...history, { id: 'm5', role: 'assistant', content: 'x' }], true)
    expect(h.el.scrollTop).toBe(1300)
    h.unmount()
  })

  it('returns a reader who scrolled up to the end when they send a message', () => {
    const h = setup()
    h.render(history, true)
    scrollUserTo(h.el, 100)
    h.render([...history, { id: 'm6', role: 'user', content: 'd' }, { id: 'm7', role: 'assistant', content: '' }], true)
    expect(h.el.scrollTo).toHaveBeenLastCalledWith({ top: 900, behavior: 'smooth' })
    h.unmount()
  })

  it('opens another book\'s history at its end even when the reader had scrolled up', () => {
    const h = setup()
    h.render(history, true)
    scrollUserTo(h.el, 100)
    h.grow(200)
    h.render([{ id: 'm8', role: 'user', content: 'p' }, { id: 'm9', role: 'assistant', content: 'q' }], true)
    expect(h.el.scrollTop).toBe(1100)
    h.unmount()
  })

  it('lets a slow, small-step scroll up leave the end while a reply streams', () => {
    const h = setup()
    const reply = (content: string): Msg[] => [...history, { id: 'reply', role: 'assistant', content }]
    h.render(reply('x'), true)
    scrollUserTo(h.el, 600)  // the end, as a browser clamps it (900 - 300)
    scrollUserTo(h.el, 590)  // 10 px up: still inside the slack
    h.render(reply('xy'), true)
    expect(h.el.scrollTop).toBe(590)
    h.unmount()
  })

  it('jumps when another book opens with the same welcome message and one reply more', () => {
    const h = setup()
    const book = (prefix: string, n: number): Msg[] => [
      { id: 'welcome', role: 'assistant', content: 'hi' },
      ...Array.from({ length: n }, (_, i): Msg => ({ id: `${prefix}${i}`, role: 'assistant', content: 'x' })),
    ]
    h.render(book('a', 3), true)
    scrollUserTo(h.el, 100)
    h.grow(100)
    h.render(book('b', 4), true)
    expect(h.el.scrollTop).toBe(1000)
    h.unmount()
  })
})
