"""Issue #413 (partial): the reaper's silent `TransactionCanceledException`
branch.

Measured on the production log group: `/v1/messages` lines numbered 370 over
a 12-hour window while lines containing `pool_hold` numbered 0. The reaper's
own comment on that branch claims a cancelled reclaim transaction "means the
hold was already reclaimed or settled by a concurrent path", but the code
never checked that claim before going silent -- a hold that keeps failing
for an unrelated, possibly-recurring reason produced the exact same (zero)
log output as a hold that was genuinely finished by someone else.

This closes the observability gap, not the underlying stuck-hold bug (the
rest of #413): the hold-delete item's own `CancellationReasons` code is now
checked (`mvp._pipeline._reclaim_cancel_is_benign`) before deciding whether
the outcome is `pool_hold_reclaim_cancelled` (info, verified benign) or
`pool_hold_reclaim_failed` (warning, not verified -- same event name the
non-cancellation failure branches already used, now carrying the reasons
too). A one-line `pool_hold_sweep_summary` is emitted every call, including
when nothing was expired, so "ran and found nothing" is finally
distinguishable in the log group from "never ran".
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from structlog.testing import capture_logs

from dynamo.tenant_budgets import TenantBudgetsRepository, budget_sk, current_period
from dynamo.tenant_budgets import hold_sk as _hold_sk
from dynamo.tenants import TenantsRepository
from dynamo.user_tenants import UserTenantsRepository
from mvp import _pipeline


TENANT = "reaper-cancel-logging-tenant"
MODEL = "claude-sonnet-5"
DEFAULT_TOKENS = 2500
DEFAULT_COST = 28_502


@dataclass
class _User:
    user_id: str
    org_id: str
    email: str = "u@example.com"


def _seed(*, pool_limit: int = 10**9) -> str:
    TenantsRepository().create(
        tenant_id=TENANT, name="Reaper Cancel Logging",
        team_lead_user_id="admin-cancel-logging", default_credit=10**12,
        created_by="test")
    period = current_period()
    TenantBudgetsRepository().set_manual_limit(
        tenant_id=TENANT, period=period, manual_limit_microusd=pool_limit)
    return period


def _user(uid: str = "u-cancel-logging") -> _User:
    UserTenantsRepository().ensure(user_id=uid, tenant_id=TENANT, role="user",
                                   total_credit=10**12)
    return _User(user_id=uid, org_id=TENANT)


def _reserve(user: _User, *, tokens: int = DEFAULT_TOKENS, cost: int = DEFAULT_COST):
    ctx = _pipeline.reserve_credit(
        user, tokens, pricing_key=None, cost_microusd=cost, selected_model=MODEL)
    assert ctx.hold_id, "a pooled reserve should hold"
    return ctx


def _age_hold_to_sweepable(period: str, hold_id: str, hold_sk: str) -> str:
    """Move a hold's expiry into the past (the SK embeds it), keeping every
    other attribute, so the inline sweep is willing to reclaim it. Returns
    the hold's new `sk`."""
    budgets = TenantBudgetsRepository()
    item = budgets._table.get_item(Key={"tenant_id": TENANT, "sk": hold_sk}).get("Item")
    assert item is not None, "the reservation should have left its hold in place"
    past = int(time.time()) - 100_000
    budgets._table.delete_item(Key={"tenant_id": TENANT, "sk": hold_sk})
    new_sk = _hold_sk(period, past, hold_id)
    item["sk"] = new_sk
    item["expires_at"] = past
    budgets._table.put_item(Item=item)
    return new_sk


class _DeleteRowThenDelegate:
    """A low-level DynamoDB client proxy that deletes one row directly the
    FIRST time `transact_write_items` is called, then delegates to the real
    (moto-backed) client -- so the reclaim's own transaction hits a genuine
    DynamoDB condition failure, with real `CancellationReasons`, instead of a
    fabricated one. Simulates a concurrent write landing between this
    sweep's query and its own transaction.
    """

    def __init__(self, inner, *, table_name: str, tenant_id: str, sk: str):
        self._inner = inner
        self._table_name = table_name
        self._tenant_id = tenant_id
        self._sk = sk
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def transact_write_items(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            self._inner.delete_item(
                TableName=self._table_name,
                Key={"tenant_id": {"S": self._tenant_id}, "sk": {"S": self._sk}},
            )
        return self._inner.transact_write_items(**kwargs)


def _patch_client_to_delete_row_first(monkeypatch, *, sk: str) -> _DeleteRowThenDelegate:
    budgets = TenantBudgetsRepository()
    real = _pipeline._low_level_client()
    proxy = _DeleteRowThenDelegate(
        real, table_name=budgets.table_name, tenant_id=TENANT, sk=sk)
    monkeypatch.setattr(_pipeline, "_low_level_client", lambda: proxy)
    return proxy


def _sweep(period: str):
    with capture_logs() as caps:
        reclaimed = _pipeline._sweep_expired_holds(TenantBudgetsRepository(), TENANT, period)
    return reclaimed, caps


def _summary_for(caps, period: str):
    matches = [c for c in caps
               if c.get("event") == "pool_hold_sweep_summary" and c.get("period") == period]
    assert len(matches) == 1, f"expected exactly one summary for {period!r}, got {caps!r}"
    return matches[0]


# --------------------------------------------- benign: hold-delete item itself


def test_benign_concurrent_cancel_logs_info_not_warning(dynamodb_mock, monkeypatch):
    """A cancellation where the hold-delete item's OWN CancellationReasons
    code proves a concurrent path already removed this exact hold must log
    `pool_hold_reclaim_cancelled` at info, and must NOT also log
    `pool_hold_reclaim_failed` -- the comment's claim, verified instead of
    assumed."""
    period = _seed()
    user = _user()
    ctx = _reserve(user)
    aged_sk = _age_hold_to_sweepable(period, ctx.hold_id, ctx.hold_sk)

    _patch_client_to_delete_row_first(monkeypatch, sk=aged_sk)

    reclaimed, caps = _sweep(period)
    assert reclaimed == 0

    cancelled = [c for c in caps if c.get("event") == "pool_hold_reclaim_cancelled"]
    assert len(cancelled) == 1, caps
    entry = cancelled[0]
    assert entry["log_level"] == "info"
    assert entry["tenant_id"] == TENANT
    assert entry["period"] == period
    assert entry["hold_id"] == ctx.hold_id
    assert entry["sk"] == aged_sk
    assert entry["cancellation_reasons"][1] == "ConditionalCheckFailed", (
        "the hold-delete item (index 1 of `_reaper_items`) is what must "
        "carry the proof"
    )

    assert not [c for c in caps if c.get("event") == "pool_hold_reclaim_failed"], (
        "a verified concurrent reclaim/settle must not ALSO be logged as a "
        "failure"
    )

    summary = _summary_for(caps, period)
    assert summary["log_level"] == "info"
    assert summary["seen"] == 1
    assert summary["reclaimed"] == 0
    assert summary["cancelled"] == 1
    assert summary["other_failed"] == 0


# ----------------------------------------- not verified: a different item fails


def test_unverified_cancel_logs_warning_with_cancellation_reasons(dynamodb_mock, monkeypatch):
    """A cancellation where the hold is still there and still ACTIVE, but a
    DIFFERENT item (here, the pool row itself) fails its own condition, must
    stay on `pool_hold_reclaim_failed` at warning -- not be waved through as
    benign just because the transaction cancelled."""
    period = _seed()
    user = _user()
    ctx = _reserve(user)
    aged_sk = _age_hold_to_sweepable(period, ctx.hold_id, ctx.hold_sk)

    pool_sk = budget_sk(period)
    _patch_client_to_delete_row_first(monkeypatch, sk=pool_sk)

    reclaimed, caps = _sweep(period)
    assert reclaimed == 0

    failed = [c for c in caps if c.get("event") == "pool_hold_reclaim_failed"
              and c.get("sk") == aged_sk]
    assert len(failed) == 1, caps
    entry = failed[0]
    assert entry["log_level"] == "warning"
    assert entry["tenant_id"] == TENANT
    assert entry["period"] == period
    assert entry["hold_id"] == ctx.hold_id
    assert entry["error_code"] == "TransactionCanceledException"
    assert "ConditionalCheckFailed" in entry["cancellation_reasons"]
    assert entry["cancellation_reasons"][1] != "ConditionalCheckFailed", (
        "the hold-delete item's own slot must stay clean here, or this "
        "would (correctly) classify as benign instead"
    )

    assert not [c for c in caps if c.get("event") == "pool_hold_reclaim_cancelled"]

    summary = _summary_for(caps, period)
    assert summary["seen"] == 1
    assert summary["reclaimed"] == 0
    assert summary["cancelled"] == 0
    assert summary["other_failed"] == 1


# --------------------------------------------------------------- sweep summary


def test_sweep_summary_logs_even_when_nothing_is_expired(dynamodb_mock):
    """Closes the exact ambiguity #413 names: a sweep that ran and found
    nothing to do must now be distinguishable, via the log group alone, from
    a sweep that never ran at all."""
    period = _seed()
    reclaimed, caps = _sweep(period)
    assert reclaimed == 0

    summaries = [c for c in caps if c.get("event") == "pool_hold_sweep_summary"]
    assert summaries, "a sweep with nothing to do must still emit the summary"
    for s in summaries:
        assert s["seen"] == 0
        assert s["reclaimed"] == 0
        assert s["cancelled"] == 0
        assert s["other_failed"] == 0


def test_sweep_summary_counts_a_normal_reclaim(dynamodb_mock):
    """The ordinary, no-contention path: one hold seen, one reclaimed, zero
    cancelled, zero other failures."""
    period = _seed()
    user = _user()
    ctx = _reserve(user)
    _age_hold_to_sweepable(period, ctx.hold_id, ctx.hold_sk)

    reclaimed, caps = _sweep(period)
    assert reclaimed == 1

    summary = _summary_for(caps, period)
    assert summary["seen"] == 1
    assert summary["reclaimed"] == 1
    assert summary["cancelled"] == 0
    assert summary["other_failed"] == 0
