import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { PoolBudgetCard, type PoolBudgetApi } from './PoolBudgetCard'
import { type PoolBudget } from '@/lib/api'
import i18n from '@/lib/i18n'

function pool(overrides: Partial<PoolBudget> = {}): PoolBudget {
  return {
    tenant_id: 'acme', period: '2027-01', status: 'active', kind: 'monthly', expires_at: null,
    pool_limit_microusd: 500_000_000, pool_reserved_microusd: 0, pool_settled_microusd: 0,
    remaining_microusd: 500_000_000, over_ceiling_microusd: 0,
    pool_limit_usd_cents: 50_000, remaining_usd_cents: 50_000,
    seat_tracked: false, seat_count: 3, seat_rate_microusd: 200_000_000,
    seat_entitlement_microusd: 600_000_000, manual_limit_microusd: 500_000_000,
    pool_granted_microusd: 0, baseline_microusd: 500_000_000,
    entitlement_exceeds_figure: false, resume_action: 'follow_seats',
    grant_cap_microusd: null, effective_grant_cap_microusd: 500_000_000,
    grant_cap_is_derived: true, remaining_grant_cap_microusd: 500_000_000,
    ...overrides,
  }
}

const prepaid = (overrides: Partial<PoolBudget> = {}) =>
  pool({
    kind: 'prepaid', period: '0000-00',
    pool_limit_microusd: 10_000_000_000, pool_settled_microusd: 2_500_000_000,
    pool_reserved_microusd: 80_000_000, remaining_microusd: 7_420_000_000,
    manual_limit_microusd: 10_000_000_000, baseline_microusd: 10_000_000_000,
    ...overrides,
  })

function renderCard(p: PoolBudget | null, admin = true) {
  const set = vi.fn(async () => p as PoolBudget)
  const topUp = vi.fn(async () => p as PoolBudget)
  const api: PoolBudgetApi = admin
    ? { setPoolBudget: set, topUpPoolBudget: topUp }
    : { setPoolBudget: set }
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PoolBudgetCard tenantId="acme" pool={p} isLoading={false} onChanged={() => {}} poolApi={api} />
    </QueryClientProvider>,
  )
  return { set, topUp }
}

const type = (testId: string, value: string) =>
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
const click = (testId: string) => fireEvent.click(screen.getByTestId(testId))
const kindText = () => screen.getByTestId('pool-kind-sentence').textContent

afterEach(async () => {
  cleanup()
  await i18n.changeLanguage('en')
})

describe('the budget kind is shown in words', () => {
  it('monthly', () => {
    renderCard(pool())
    expect(kindText()).toBe('Renews every month at $500.00.')
  })

  it('prepaid, without expiry: balance and total, and nothing monthly', () => {
    renderCard(prepaid())
    expect(kindText()).toBe('$7,420.00 left of $10,000.00, no expiry.')
    expect(screen.getByTestId('pool-limit').textContent).toBe('$10,000.00')
    expect(screen.getByTestId('pool-settled').textContent).toBe('$2,500.00')
    expect(screen.getByTestId('pool-reserved').textContent).toBe('$80.00')
    expect(screen.getByTestId('pool-available').textContent).toBe('$7,420.00')
    expect(document.body.textContent).not.toContain('0000-00')
    expect(screen.queryByTestId('pool-mode-sentence')).not.toBeInTheDocument()
    expect(screen.queryByTestId('pool-follow-seats-button')).not.toBeInTheDocument()
  })

  it('prepaid with an expiry, in Japanese', async () => {
    await i18n.changeLanguage('ja')
    renderCard(prepaid({ expires_at: '2999-06-30' }))
    expect(kindText()).toContain('2999-06-30')
    expect(kindText()).toContain('$7,420.00')
    expect(screen.queryByTestId('pool-expired')).not.toBeInTheDocument()
  })

  it('says when a prepaid budget has expired', () => {
    renderCard(prepaid({ expires_at: '2000-01-01' }))
    expect(screen.getByTestId('pool-expired')).toBeInTheDocument()
  })
})

describe('an admin sets either kind and tops up', () => {
  it('a plain monthly edit sends neither period nor kind', async () => {
    const { set } = renderCard(pool())
    click('pool-budget-set-button')
    type('pool-limit-usd-input', '700')
    click('pool-budget-submit')
    await waitFor(() => expect(set).toHaveBeenCalled())
    expect(set.mock.calls[0]).toEqual(['acme', { limit_usd_cents: 70_000, status: 'active' }])
  })

  it('switches to prepaid with a total and an expiry', async () => {
    const { set } = renderCard(pool())
    click('pool-budget-set-button')
    type('pool-kind-select', 'prepaid')
    type('pool-total-usd-input', '10,000')
    type('pool-expires-input', '2027-06-30')
    click('pool-budget-submit')
    await waitFor(() => expect(set).toHaveBeenCalled())
    expect(set.mock.calls[0]).toEqual(['acme', {
      kind: 'prepaid', total_usd_cents: 1_000_000, expires_at: '2027-06-30', status: 'active',
    }])
  })

  it('switches a prepaid tenant back to monthly by saying so', async () => {
    const { set } = renderCard(prepaid())
    click('pool-budget-set-button')
    type('pool-kind-select', 'monthly')
    type('pool-limit-usd-input', '500')
    click('pool-budget-submit')
    await waitFor(() => expect(set).toHaveBeenCalled())
    expect(set.mock.calls[0]).toEqual([
      'acme', { kind: 'monthly', limit_usd_cents: 50_000, status: 'active' },
    ])
  })

  it('opens on the prepaid values and tops up', async () => {
    const { topUp } = renderCard(prepaid())
    click('pool-budget-set-button')
    expect(screen.getByTestId('pool-total-usd-input')).toHaveValue('10000.00')
    fireEvent.click(screen.getByText('Cancel'))
    click('pool-top-up-button')
    type('pool-top-up-usd-input', '250.50')
    click('pool-top-up-submit')
    await waitFor(() => expect(topUp).toHaveBeenCalled())
    expect(topUp.mock.calls[0]).toEqual(['acme', { amount_usd_cents: 25_050 }])
  })
})

describe('a team lead', () => {
  it('sees a prepaid budget but cannot change it', () => {
    renderCard(prepaid(), false)
    expect(kindText()).toContain('$7,420.00')
    expect(screen.queryByTestId('pool-budget-set-button')).not.toBeInTheDocument()
    expect(screen.queryByTestId('pool-top-up-button')).not.toBeInTheDocument()
  })

  it('edits a monthly limit with no kind choice', () => {
    renderCard(pool(), false)
    click('pool-budget-set-button')
    expect(screen.queryByTestId('pool-kind-select')).not.toBeInTheDocument()
  })
})
