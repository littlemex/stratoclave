import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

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

describe('PoolBudgetCard with no row this month', () => {
  it('says requests are refused when last month had a pool', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2027-01-01T00:02:00Z'))
    const get = vi.fn().mockResolvedValue({} as PoolBudget)
    renderEmpty(get)

    await waitFor(() => expect(screen.getByTestId('pool-budget-row-missing')).toBeInTheDocument())
    expect(screen.queryByTestId('pool-budget-empty')).toBeNull()
    expect(get).toHaveBeenCalledWith('acme', '2026-12')
  })

  it('says there is no pool when last month had none either', async () => {
    const get = vi.fn().mockRejectedValue(new Error('404'))
    renderEmpty(get)

    await waitFor(() => expect(get).toHaveBeenCalled())
    expect(screen.getByTestId('pool-budget-empty')).toBeInTheDocument()
    expect(screen.queryByTestId('pool-budget-row-missing')).toBeNull()
  })
})
