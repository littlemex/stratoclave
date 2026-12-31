import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PoolBudgetCard } from './PoolBudgetCard'
import { type PoolBudget } from '@/lib/api'
import '@/lib/i18n'

/**
 * No row this month is two different things: a tenant that never had a pool (per-user
 * budgets apply), and a pooled tenant whose row has not been created, which the gateway
 * refuses. The card must not report the second as the first.
 */
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

function renderEmpty(getPoolBudget: (t: string, p?: string) => Promise<PoolBudget>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <PoolBudgetCard
        tenantId="acme"
        pool={null}
        isLoading={false}
        onChanged={() => {}}
        poolApi={{ setPoolBudget: vi.fn(), getPoolBudget }}
      />
    </QueryClientProvider>,
  )
}

const no = (status: number) => Promise.reject(Object.assign(new Error(String(status)), { status }))

/** Answers each period as told: 200 is a row, anything else that status. */
const reads = (by: Record<string, number>) =>
  vi.fn((_t: string, period?: string) =>
    by[period!] === 200 ? Promise.resolve({} as PoolBudget) : no(by[period!] ?? 404),
  )

describe('PoolBudgetCard with no row this month', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2027-01-01T00:02:00Z'))
  })

  it.each([
    ['last month had a pool', { '2026-12': 200 }, 'pool-budget-row-missing'],
    ['neither month had one', {}, 'pool-budget-empty'],
    ['this month cannot be read', { '2027-01': 500, '2026-12': 200 }, 'pool-budget-unknown'],
    ['last month cannot be read', { '2026-12': 500 }, 'pool-budget-unknown'],
    ['this month has a row after all', { '2027-01': 200 }, 'pool-budget-unknown'],
  ])('when %s', async (_name, by, testId) => {
    renderEmpty(reads(by as Record<string, number>))

    // Until the answer is in, the card claims neither.
    expect(screen.queryByTestId('pool-budget-empty')).toBeNull()
    await waitFor(() => expect(screen.getByTestId(testId)).toBeInTheDocument())
  })
})
