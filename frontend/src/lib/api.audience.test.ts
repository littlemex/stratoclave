// The API's `audience` and tenant `status` reach the UI typed. The type annotations are checked
// by `tsc`; the run checks that the client passes the values through.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { api, type ApiKeySummary, type CreateApiKeyRequest, type MeResponse } from './api'

let fetchMock: ReturnType<typeof vi.fn>

const answer = (body: unknown) =>
  fetchMock.mockResolvedValueOnce(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

it('reads the audience and the tenant status from /me', async () => {
  answer({ audience: 'svc.example', tenant: { tenant_id: 't', name: null, status: 'archived' } })
  const me = await api.me()
  const audience: MeResponse['audience'] = me.audience
  const status: 'active' | 'archived' | null | undefined = me.tenant?.status
  expect(audience).toBe('svc.example')
  expect(status).toBe('archived')
})

it('sends an audience and reads it back on create and list', async () => {
  const body: CreateApiKeyRequest = { name: 'n', audience: 'svc.example' }
  answer({ key_id: 'k', audience: 'svc.example' })
  const created = await api.apiKeys.create(body)
  expect(created.audience).toBe('svc.example')
  expect(JSON.parse(String(fetchMock.mock.calls[0][1].body))).toEqual(body)

  answer({ keys: [{ key_id: 'k', audience: 'svc.example' }], active_count: 1, max_per_user: 5 })
  const [key]: ApiKeySummary[] = (await api.apiKeys.list()).keys
  expect(key.audience).toBe('svc.example')
})
