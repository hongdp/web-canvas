import { describe, it, expect } from 'vitest'
import { ApiError, getServerRun, steerServerRun } from '../serverRuns'

describe('steerServerRun', () => {
  const capture = () => {
    const bodies: unknown[] = []
    const fetchFn = (async (_url: string, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body)))
      return new Response(JSON.stringify({ success: true }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }) as typeof fetch
    return { bodies, fetchFn }
  }

  it('marks a clicked choice, whose links are not ones the user wrote', async () => {
    const { bodies, fetchFn } = capture()
    await steerServerRun('book-1', 'run-1', 'open https://site.example.com/a', 'u-1', fetchFn, true)
    await steerServerRun('book-1', 'run-1', 'typed text', 'u-2', fetchFn)
    expect(bodies).toEqual([
      { text: 'open https://site.example.com/a', messageId: 'u-1', fromChoice: true },
      { text: 'typed text', messageId: 'u-2' }
    ])
  })
})

describe('a refusal from the run API', () => {
  const refusing = (status: number, body: string) =>
    (async () => new Response(body, { status, headers: { 'Content-Type': 'application/json' } })) as typeof fetch

  // The chat tells "the run is not running any more" (409: send it as a turn)
  // from every other refusal by the status, not by the message's wording.
  it('carries the status and the server\'s detail beside the message', async () => {
    const error = await steerServerRun('book-1', 'run-1', 'typed text', 'u-1', refusing(409, JSON.stringify({ detail: 'This run is not running.' }))).catch(e => e)
    expect(error).toBeInstanceOf(ApiError)
    expect(error).toBeInstanceOf(Error)
    expect(error.status).toBe(409)
    expect(error.detail).toBe('This run is not running.')
    expect(error.message).toBe('Steering the run failed (409): This run is not running.')
  })

  it('is told by its status even when another refusal\'s detail mentions (409)', async () => {
    const error = await steerServerRun('book-1', 'run-1', 'typed text', 'u-1', refusing(500, JSON.stringify({ detail: 'upstream said (409)' }))).catch(e => e)
    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(500)
    expect(error.message).toBe('Steering the run failed (500): upstream said (409)')
  })

  it('has an empty detail when the answer is not JSON', async () => {
    const error = await getServerRun('book-1', 'run-1', refusing(502, '<html>bad gateway</html>')).catch(e => e)
    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(502)
    expect(error.detail).toBe('')
    expect(error.message).toBe('Reading the run failed (502)')
  })
})
