import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Wallet } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { type PoolBudget, type SetPoolBudgetBody } from '@/lib/api'
import { currentPeriodUtc, fmtMicroUsd, parseUsdToCents } from '@/lib/money'
import { cn } from '@/lib/utils'

/**
 * The tenant's dollar pool: its ceiling, what the ceiling is MADE OF, and how it
 * got that way.
 *
 * ONE component for both roles, and that is the point rather than tidiness. A team
 * lead can set this ceiling, and setting it is the write that ends seat tracking —
 * so a card only the admin sees leaves the one role that can silently leave seat
 * tracking as the one role that cannot see it happened. Two components would also
 * be two renderings of one row, and they would eventually disagree.
 *
 * The mode is rendered as a SENTENCE, not as a state name. A field spelling
 * "per_seat" named a state and said nothing an operator could act on: not what the
 * tenant is entitled to, not how the state was entered, and not how to leave it.
 *
 * The console composes that sentence itself, from the structured fields, through
 * i18n. The backend's `mode_sentence` is English prose for API callers; rendering
 * it here put an untranslated paragraph on the Japanese screen, and its "send
 * {"follow_seats": true} to this endpoint" is an instruction for a different
 * client than the one that has a button for it. The backend's clause about an
 * entitlement that outgrew the figure is not repeated in the sentence: the card
 * shows it as its own line (`pool-entitlement-outgrew`).
 */
export interface PoolBudgetApi {
  setPoolBudget: (tenantId: string, body: SetPoolBudgetBody) => Promise<PoolBudget>
  // Present on the admin API only. Its presence is what lets the card choose the
  // kind of budget and change a prepaid one.
  topUpPoolBudget?: (
    tenantId: string,
    body: { amount_usd_cents: number },
  ) => Promise<PoolBudget>
}

export function PoolBudgetCard({
  tenantId,
  pool,
  isLoading,
  onChanged,
  poolApi,
}: {
  tenantId: string
  pool: PoolBudget | null
  isLoading: boolean
  onChanged: () => void
  poolApi: PoolBudgetApi
}) {
  const { t } = useTranslation()
  const [dialogOpen, setDialogOpen] = useState(false)
  // One predicate for the follow-seats button and for the sentence that names it
  // (the sentence picks the key that names the button only when this is true).
  const canResume = Boolean(pool?.resume_action)
  const [topUpOpen, setTopUpOpen] = useState(false)
  const isAdmin = Boolean(poolApi.topUpPoolBudget)
  const isPrepaid = pool?.kind === 'prepaid'

  return (
    <Card data-testid="pool-budget-card">
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2 font-sans text-base font-semibold">
              <Wallet className="h-4 w-4 text-muted-foreground" />
              {t('admin_tenant_detail.pool.title')}
            </CardTitle>
            <CardDescription>{t('admin_tenant_detail.pool.desc')}</CardDescription>
          </div>
          {isPrepaid && !isAdmin ? null : (
            <div className="flex gap-2">
              {isPrepaid ? (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setTopUpOpen(true)}
                  data-testid="pool-top-up-button"
                >
                  {t('admin_tenant_detail.pool.top_up_button')}
                </Button>
              ) : null}
              <Button
                variant="outline"
                size="sm"
                onClick={() => setDialogOpen(true)}
                data-testid="pool-budget-set-button"
              >
                {pool
                  ? t('admin_tenant_detail.pool.edit_button')
                  : t('admin_tenant_detail.pool.set_button')}
              </Button>
            </div>
          )}
        </div>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <p className="text-sm text-muted-foreground">{t('common.loading')}</p>
        ) : pool && isPrepaid ? (
          <PrepaidSummary pool={pool} isAdmin={isAdmin} />
        ) : pool ? (
          <div className="space-y-4">
            <p className="text-sm font-medium" data-testid="pool-kind-sentence">
              {t(
                pool.seat_tracked
                  ? 'admin_tenant_detail.pool.kind_monthly_seats'
                  : 'admin_tenant_detail.pool.kind_monthly',
                {
                  amount: pool.seat_tracked
                    ? fmtMicroUsd(pool.seat_entitlement_microusd)
                    : pool.manual_limit_microusd == null
                      ? '—'
                      : fmtMicroUsd(pool.manual_limit_microusd),
                },
              )}
            </p>
            <p className="text-sm text-muted-foreground" data-testid="pool-mode-sentence">
              {pool.seat_tracked
                ? t('admin_tenant_detail.pool.mode_seat_tracked', {
                    count: pool.seat_count,
                    entitlement: fmtMicroUsd(pool.seat_entitlement_microusd),
                  })
                : t(
                    canResume
                      ? 'admin_tenant_detail.pool.mode_manual_resumable'
                      : 'admin_tenant_detail.pool.mode_manual',
                    {
                      // `manual_limit_microusd` is non-null whenever `seat_tracked` is
                      // false. If that ever breaks, show no figure rather than $0.00,
                      // which on this card would mean every request is refused.
                      figure:
                        pool.manual_limit_microusd == null
                          ? '—'
                          : fmtMicroUsd(pool.manual_limit_microusd),
                      entitlement: fmtMicroUsd(pool.seat_entitlement_microusd),
                    },
                  )}
            </p>
            <dl
              className="grid gap-x-6 gap-y-3 sm:grid-cols-2"
              data-testid="pool-budget-summary"
            >
              <PoolStat
                label={t('admin_tenant_detail.pool.period_label')}
                value={pool.period}
                mono
              />
              <PoolStat
                label={t('admin_tenant_detail.pool.status_label')}
                value={pool.status}
              />
              <PoolStat
                label={t('admin_tenant_detail.pool.limit_label')}
                value={fmtMicroUsd(pool.pool_limit_microusd)}
                emphasise
                testId="pool-limit"
              />
              {/* SIGNED and never clamped. "Nothing left" and "already $400 over"
                  are different problems, and a figure floored at zero shows them
                  as the same one. */}
              <PoolStat
                label={t('admin_tenant_detail.pool.available_label')}
                value={fmtMicroUsd(pool.remaining_microusd)}
                emphasise
                negative={pool.remaining_microusd < 0}
                testId="pool-available"
              />
              <PoolStat
                label={t('admin_tenant_detail.pool.reserved_label')}
                value={fmtMicroUsd(pool.pool_reserved_microusd)}
                testId="pool-reserved"
              />
              <PoolStat
                label={t('admin_tenant_detail.pool.settled_label')}
                value={fmtMicroUsd(pool.pool_settled_microusd)}
                testId="pool-settled"
              />
              {/* The composition, so the total above can be checked against
                  something. The granted line is simply zero until grants exist,
                  which is why the parts always add up to the total beside them. */}
              <PoolStat
                label={t('admin_tenant_detail.pool.seats_label')}
                value={t('admin_tenant_detail.pool.seats_value', {
                  count: pool.seat_count,
                  entitlement: fmtMicroUsd(pool.seat_entitlement_microusd),
                })}
                testId="pool-seats"
              />
              <PoolStat
                label={t('admin_tenant_detail.pool.granted_label')}
                value={fmtMicroUsd(pool.pool_granted_microusd)}
                testId="pool-granted"
              />
              {/* R21b/B6 (F3): what an approver still has room to grant, right
                  now -- rendered here rather than only on the approval
                  screen, because it is a fact about THIS row, identical to
                  every other line in this composition. The provenance
                  (`grant_cap_is_derived`) is what tells a reader whether a
                  hire moves this number before their next look. */}
              <PoolStat
                label={t('admin_tenant_detail.pool.remaining_grant_cap_label')}
                value={`${fmtMicroUsd(pool.remaining_grant_cap_microusd)} (${
                  pool.grant_cap_is_derived
                    ? t('admin_tenant_detail.pool.grant_cap_derived')
                    : t('admin_tenant_detail.pool.grant_cap_fixed')
                })`}
                testId="pool-remaining-grant-cap"
              />
            </dl>
            {pool.over_ceiling_microusd > 0 ? (
              <p className="text-sm text-destructive" data-testid="pool-over-ceiling">
                {t('admin_tenant_detail.pool.over_ceiling_by', {
                  amount: fmtMicroUsd(pool.over_ceiling_microusd),
                })}
              </p>
            ) : null}
            {pool.entitlement_exceeds_figure ? (
              <p
                className="text-sm text-muted-foreground"
                data-testid="pool-entitlement-outgrew"
              >
                {t('admin_tenant_detail.pool.entitlement_outgrew_figure', {
                  entitlement: fmtMicroUsd(pool.seat_entitlement_microusd),
                })}
              </p>
            ) : null}
            {/* The reversal, offered wherever the latch is visible. A figure used
                to be permanent because no request could undo it. */}
            {canResume ? (
              <FollowSeatsButton
                tenantId={tenantId}
                poolApi={poolApi}
                onDone={onChanged}
              />
            ) : null}
          </div>
        ) : (
          <div className="space-y-1" data-testid="pool-budget-empty">
            <p className="text-sm font-medium">{t('admin_tenant_detail.pool.none_title')}</p>
            <p className="text-sm text-muted-foreground">
              {t('admin_tenant_detail.pool.none_desc', { period: currentPeriodUtc() })}
            </p>
          </div>
        )}
      </CardContent>

      {/* Mounted on open, so the fields start from the row as it is now and not
          as it was before it loaded. */}
      {dialogOpen ? (
        <PoolBudgetDialog
          open
          tenantId={tenantId}
          current={pool}
          poolApi={poolApi}
          onOpenChange={setDialogOpen}
          onDone={onChanged}
        />
      ) : null}
      {topUpOpen ? (
        <TopUpDialog
          tenantId={tenantId}
          poolApi={poolApi}
          onClose={() => setTopUpOpen(false)}
          onDone={onChanged}
        />
      ) : null}
    </Card>
  )
}

function FollowSeatsButton({
  tenantId,
  poolApi,
  onDone,
}: {
  tenantId: string
  poolApi: PoolBudgetApi
  onDone: () => void
}) {
  const { t } = useTranslation()
  const [error, setError] = useState<string | null>(null)
  const mutation = useMutation({
    // `follow_seats: true` and never a figure. Sending the seat term as a number
    // would leave a figure behind, and the next hire would not move it.
    mutationFn: () => poolApi.setPoolBudget(tenantId, { follow_seats: true }),
    onSuccess: onDone,
    onError: (err: unknown) => {
      const e = err as { detail?: string; message?: string } | null
      setError(e?.detail ?? e?.message ?? t('admin_tenant_detail.pool.error_fallback'))
    },
  })
  return (
    <div className="space-y-1">
      <Button
        variant="outline"
        size="sm"
        disabled={mutation.isPending}
        onClick={() => mutation.mutate()}
        data-testid="pool-follow-seats-button"
      >
        {mutation.isPending
          ? t('admin_tenant_detail.pool.applying')
          : t('admin_tenant_detail.pool.follow_seats_button')}
      </Button>
      {error ? <p className="text-sm text-destructive">{error}</p> : null}
    </div>
  )
}

function PrepaidSummary({ pool, isAdmin }: { pool: PoolBudget; isAdmin: boolean }) {
  const { t } = useTranslation()
  const expires = pool.expires_at ?? null
  // `expires_at` is the last UTC day the money may be spent on.
  const expired = expires !== null && expires < new Date().toISOString().slice(0, 10)
  const total = fmtMicroUsd(pool.pool_limit_microusd)
  const left = fmtMicroUsd(pool.remaining_microusd)
  return (
    <div className="space-y-4">
      <p className="text-sm font-medium" data-testid="pool-kind-sentence">
        {expires
          ? t('admin_tenant_detail.pool.kind_prepaid_expires', { left, total, date: expires })
          : t('admin_tenant_detail.pool.kind_prepaid', { left, total })}
      </p>
      {expired ? (
        <p className="text-sm text-destructive" data-testid="pool-expired">
          {t('admin_tenant_detail.pool.prepaid_expired')}
        </p>
      ) : null}
      <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2" data-testid="pool-budget-summary">
        <PoolStat label={t('admin_tenant_detail.pool.status_label')} value={pool.status} />
        <PoolStat
          label={t('admin_tenant_detail.pool.total_label')}
          value={total}
          emphasise
          testId="pool-limit"
        />
        <PoolStat
          label={t('admin_tenant_detail.pool.spent_label')}
          value={fmtMicroUsd(pool.pool_settled_microusd)}
          testId="pool-settled"
        />
        <PoolStat
          label={t('admin_tenant_detail.pool.reserved_label')}
          value={fmtMicroUsd(pool.pool_reserved_microusd)}
          testId="pool-reserved"
        />
        <PoolStat
          label={t('admin_tenant_detail.pool.remaining_label')}
          value={left}
          emphasise
          negative={pool.remaining_microusd < 0}
          testId="pool-available"
        />
      </dl>
      {pool.over_ceiling_microusd > 0 ? (
        <p className="text-sm text-destructive" data-testid="pool-over-ceiling">
          {t('admin_tenant_detail.pool.prepaid_over_by', {
            amount: fmtMicroUsd(pool.over_ceiling_microusd),
          })}
        </p>
      ) : null}
      {isAdmin ? null : (
        <p className="text-sm text-muted-foreground">
          {t('admin_tenant_detail.pool.prepaid_admin_only')}
        </p>
      )}
    </div>
  )
}

function PoolStat({
  label,
  value,
  mono,
  emphasise,
  negative,
  testId,
}: {
  label: string
  value: string
  mono?: boolean
  emphasise?: boolean
  negative?: boolean
  testId?: string
}) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-border/40 pb-2">
      <dt className="text-sm text-muted-foreground">{label}</dt>
      <dd
        className={cn(
          'text-sm',
          mono && 'font-mono',
          emphasise && 'font-display text-base tracking-tight',
          negative && 'text-destructive',
        )}
        data-testid={testId}
      >
        {value}
      </dd>
    </div>
  )
}

export function PoolBudgetDialog({
  open,
  tenantId,
  current,
  poolApi,
  onOpenChange,
  onDone,
}: {
  open: boolean
  tenantId: string
  current: PoolBudget | null
  poolApi: PoolBudgetApi
  onOpenChange: (v: boolean) => void
  onDone: () => void
}) {
  const { t } = useTranslation()
  const canChooseKind = Boolean(poolApi.topUpPoolBudget)
  const wasPrepaid = current?.kind === 'prepaid'
  const [kind, setKind] = useState<'monthly' | 'prepaid'>(wasPrepaid ? 'prepaid' : 'monthly')
  const [totalUsd, setTotalUsd] = useState(
    wasPrepaid ? centsToInput(current.pool_limit_microusd) : '',
  )
  const [expires, setExpires] = useState(current?.expires_at ?? '')
  const [limitUsd, setLimitUsd] = useState(
    // Prefilled from the operator's OWN figure when there is one, not from the
    // total: the total may carry a granted term, and offering it back as the
    // figure would fold the grant into the figure the moment Save is pressed.
    !wasPrepaid && current?.manual_limit_microusd != null
      ? String(Math.round(current.manual_limit_microusd / 1_000_000))
      : '',
  )
  // Blank is the monthly limit itself; another month is a one-month override.
  const [period, setPeriod] = useState('')
  const [status, setStatus] = useState<'active' | 'suspended'>(
    current?.status === 'suspended' ? 'suspended' : 'active',
  )
  const [error, setError] = useState<string | null>(null)

  const amountText = kind === 'prepaid' ? totalUsd : limitUsd
  const cents = parseUsdToCents(amountText)
  const amountValid = cents !== null

  const mutation = useMutation({
    mutationFn: () => {
      if (cents === null) throw new Error('invalid amount')
      if (kind === 'prepaid') {
        return poolApi.setPoolBudget(tenantId, {
          kind,
          total_usd_cents: cents,
          expires_at: expires === '' ? undefined : expires,
          status,
        })
      }
      return poolApi.setPoolBudget(tenantId, {
        // Said only when switching back: omitted keeps a monthly budget monthly.
        kind: wasPrepaid ? 'monthly' : undefined,
        limit_usd_cents: cents,
        period: period.trim() === '' ? undefined : period.trim(),
        status,
      })
    },
    onSuccess: () => {
      onOpenChange(false)
      onDone()
    },
    onError: (err: unknown) => {
      const e = err as { detail?: string; message?: string } | null
      setError(e?.detail ?? e?.message ?? t('admin_tenant_detail.pool.error_fallback'))
    },
  })

  return (
    <Dialog
      open={open}
      onOpenChange={(v) => {
        if (!v) setError(null)
        onOpenChange(v)
      }}
    >
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('admin_tenant_detail.pool.dialog_title')}</DialogTitle>
          <DialogDescription>{t('admin_tenant_detail.pool.dialog_desc')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          {canChooseKind ? (
            <div className="space-y-1.5">
              <Label htmlFor="pool-kind">{t('admin_tenant_detail.pool.kind_label')}</Label>
              <select
                id="pool-kind"
                value={kind}
                onChange={(e) => setKind(e.target.value === 'prepaid' ? 'prepaid' : 'monthly')}
                className="flex h-10 w-full rounded-md border border-input bg-input px-3 py-2 text-sm text-foreground"
                data-testid="pool-kind-select"
              >
                <option value="monthly">{t('admin_tenant_detail.pool.kind_option_monthly')}</option>
                <option value="prepaid">{t('admin_tenant_detail.pool.kind_option_prepaid')}</option>
              </select>
            </div>
          ) : null}
          {kind === 'prepaid' ? (
            <>
              <div className="space-y-1.5">
                <Label htmlFor="pool-total-usd">
                  {t('admin_tenant_detail.pool.total_usd_label')}
                </Label>
                <Input
                  id="pool-total-usd"
                  inputMode="decimal"
                  autoComplete="off"
                  value={totalUsd}
                  onChange={(e) => setTotalUsd(e.target.value)}
                  data-testid="pool-total-usd-input"
                />
                {totalUsd.trim() !== '' && !amountValid ? (
                  <p className="text-xs text-destructive">
                    {t('admin_tenant_detail.pool.invalid_amount')}
                  </p>
                ) : null}
                <p className="text-xs text-muted-foreground">
                  {t('admin_tenant_detail.pool.total_hint')}
                </p>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="pool-expires">
                  {t('admin_tenant_detail.pool.expires_label')}
                </Label>
                <Input
                  id="pool-expires"
                  type="date"
                  value={expires}
                  onChange={(e) => setExpires(e.target.value)}
                  data-testid="pool-expires-input"
                />
              </div>
            </>
          ) : (
            <>
            <div className="space-y-1.5">
              <Label htmlFor="pool-limit-usd">
                {t('admin_tenant_detail.pool.limit_usd_label')}
              </Label>
              <Input
                id="pool-limit-usd"
                inputMode="decimal"
                autoComplete="off"
                value={limitUsd}
                placeholder={t('admin_tenant_detail.pool.limit_usd_placeholder')}
                onChange={(e) => setLimitUsd(e.target.value)}
                data-testid="pool-limit-usd-input"
              />
              {limitUsd.trim() !== '' && !amountValid ? (
                <p className="text-xs text-destructive">
                  {t('admin_tenant_detail.pool.invalid_amount')}
                </p>
              ) : null}
              {/* Saying so before the click, not after: this is the write that ends
                  seat tracking, and it was previously indistinguishable from
                  adjusting a number. */}
              <p className="text-xs text-muted-foreground">
                {t('admin_tenant_detail.pool.latch_warning')}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="pool-period">
                {t('admin_tenant_detail.pool.period_input_label')}
              </Label>
              <Input
                id="pool-period"
                autoComplete="off"
                value={period}
                placeholder={currentPeriodUtc()}
                onChange={(e) => setPeriod(e.target.value)}
                data-testid="pool-period-input"
              />
            </div>
            </>
          )}
          <div className="space-y-1.5">
            <Label htmlFor="pool-status">{t('admin_tenant_detail.pool.status_label')}</Label>
            <select
              id="pool-status"
              value={status}
              onChange={(e) => setStatus(e.target.value === 'suspended' ? 'suspended' : 'active')}
              className="flex h-10 w-full rounded-md border border-input bg-input px-3 py-2 text-sm text-foreground"
            >
              <option value="active">{t('admin_tenant_detail.pool.status_active')}</option>
              <option value="suspended">{t('admin_tenant_detail.pool.status_suspended')}</option>
            </select>
          </div>
        </div>
        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <Button
            disabled={!amountValid || mutation.isPending}
            onClick={() => mutation.mutate()}
            data-testid="pool-budget-submit"
          >
            {mutation.isPending
              ? t('admin_tenant_detail.pool.applying')
              : t('admin_tenant_detail.pool.apply')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// Micro-USD as the plain "1234.56" an amount field takes, without float math.
function centsToInput(micro: number): string {
  const cents = Math.floor(micro / 10_000)
  return `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, '0')}`
}

function TopUpDialog({
  tenantId,
  poolApi,
  onClose,
  onDone,
}: {
  tenantId: string
  poolApi: PoolBudgetApi
  onClose: () => void
  onDone: () => void
}) {
  const { t } = useTranslation()
  const [amount, setAmount] = useState('')
  const [error, setError] = useState<string | null>(null)
  const cents = parseUsdToCents(amount)
  const valid = cents !== null && cents > 0
  const mutation = useMutation({
    mutationFn: () => {
      if (!poolApi.topUpPoolBudget || cents === null) throw new Error('invalid amount')
      return poolApi.topUpPoolBudget(tenantId, { amount_usd_cents: cents })
    },
    onSuccess: () => {
      onClose()
      onDone()
    },
    onError: (err: unknown) => {
      const e = err as { detail?: string; message?: string } | null
      setError(e?.detail ?? e?.message ?? t('admin_tenant_detail.pool.error_fallback'))
    },
  })
  return (
    <Dialog open onOpenChange={(v) => (v ? undefined : onClose())}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('admin_tenant_detail.pool.top_up_button')}</DialogTitle>
          <DialogDescription>{t('admin_tenant_detail.pool.top_up_desc')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-1.5">
          <Label htmlFor="pool-top-up-usd">
            {t('admin_tenant_detail.pool.top_up_amount_label')}
          </Label>
          <Input
            id="pool-top-up-usd"
            inputMode="decimal"
            autoComplete="off"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            data-testid="pool-top-up-usd-input"
          />
          {amount.trim() !== '' && !valid ? (
            <p className="text-xs text-destructive">
              {t('admin_tenant_detail.pool.invalid_amount')}
            </p>
          ) : null}
        </div>
        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button
            disabled={!valid || mutation.isPending}
            onClick={() => mutation.mutate()}
            data-testid="pool-top-up-submit"
          >
            {mutation.isPending
              ? t('admin_tenant_detail.pool.applying')
              : t('admin_tenant_detail.pool.top_up_button')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
