// #463: the key listings are paged; the UI follows the cursor to the end.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from './api'

const page = (body: unknown, headers: Record<string, string> = {}) =>
  Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json', ...headers },
    }),
  )

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('localStorage', {
    getItem: () => 'test-token',
    setItem: () => {},
    removeItem: () => {},
  } as unknown as Storage)
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

const urls = () => fetchMock.mock.calls.map((c) => String(c[0]))

describe('api key listings', () => {
  it('joins the pages of my own keys', async () => {
    const envelope = { active_count: 2, max_per_user: 5 }
    fetchMock
      .mockReturnValueOnce(page({ ...envelope, keys: [{ key_id: 'a' }], next_cursor: 'c+=1' }))
      .mockReturnValueOnce(page({ ...envelope, keys: [{ key_id: 'b' }], next_cursor: null }))
    const list = await api.apiKeys.list(true)
    expect(list.keys.map((k) => k.key_id)).toEqual(['a', 'b'])
    expect(list.active_count).toBe(2)
    expect(urls()).toEqual([
      expect.stringMatching(/\/api\/mvp\/me\/api-keys\?include_revoked=true$/),
      expect.stringMatching(/\?include_revoked=true&cursor=c%2B%3D1$/),
    ])
  })

  it('takes one request for a server that does not page', async () => {
    fetchMock.mockReturnValueOnce(page({ keys: [], active_count: 0, max_per_user: 5 }))
    await api.apiKeys.list()
    expect(urls()).toEqual([expect.stringMatching(/\/api\/mvp\/me\/api-keys$/)])
  })

  it("joins the pages of a user's keys by the cursor header", async () => {
    fetchMock
      .mockReturnValueOnce(page([{ key_id: 'a' }], { 'x-next-cursor': 'n1' }))
      .mockReturnValueOnce(page([{ key_id: 'b' }]))
    const keys = await api.admin.userApiKeys('u 1')
    expect(keys.map((k) => k.key_id)).toEqual(['a', 'b'])
    expect(urls()[1]).toMatch(/users\/u%201\/api-keys\?include_revoked=true&cursor=n1$/)
  })
})
