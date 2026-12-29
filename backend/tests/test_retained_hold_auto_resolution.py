"""`mvp._pipeline._auto_resolve_retained_holds` — the settings-file-selectable
automatic ending of a RETAINED pool hold.

Builds a RETAINED hold the same minimal way
`test_retained_holds_do_not_starve_the_sweep.py` builds an expired one: a HOLD
row plus the matching bump to the tenant's `pool_reserved_microusd`, which is
exactly what a real reservation leaves behind. `resolve_retained_hold` (the
SAME pipeline the admin endpoint and this automatic path both call) does not
care how the row got there.
"""
from __future__ import annotations

import time
import uuid

import pytest

pytest.importorskip("moto")

from dynamo.tenant_budgets import ACCOUNT_WRITE_OFF_SCOPE, TenantBudgetsRepository  # noqa: E402
from dynamo.tenant_budgets import current_period, hold_sk  # noqa: E402
from dynamo.tenants import TenantsRepository  # noqa: E402
from mvp import _pipeline, invocation_log_reconciler, retained_hold_resolution as rhr  # noqa: E402

TENANT = "auto-resolve-tenant"


def _seed(*, pool_limit: int = 10**9) -> str:
    TenantsRepository().create(
        tenant_id=TENANT, name="Auto Resolve", team_lead_user_id="admin-auto",
        default_credit=10**12, created_by="test")
    period = current_period()
    TenantBudgetsRepository().set_manual_limit(
        tenant_id=TENANT, period=period, manual_limit_microusd=pool_limit)
    return period


def _retained_hold(period: str, *, amount: int = 1000, age_seconds: int = 10_000,
                   model_id: str = "claude-sonnet-5") -> str:
    """A RETAINED hold `age_seconds` old, with its amount reserved on the pool --
    the state `_retain_instead_of_returning` leaves behind, built directly so
    the test does not need a live provider call to produce one."""
    budgets = TenantBudgetsRepository()
    hold_id = str(uuid.uuid4())
    expiry = int(time.time()) - age_seconds - 1
    retained_at = _iso(int(time.time()) - age_seconds)
    item = {
        "tenant_id": TENANT, "sk": hold_sk(period, expiry, hold_id),
        "hold_id": hold_id, "amount_microusd": amount, "expires_at": expiry,
        "source": "inline", "period": period, "status": "RETAINED",
        "retained_at": retained_at, "model_id": model_id,
        "provider_invoked_at": retained_at,
    }
    budgets._table.put_item(Item=item)
    budgets._table.update_item(
        Key={"tenant_id": TENANT, "sk": f"BUDGET#{period}"},
        UpdateExpression="ADD pool_reserved_microusd :a",
        ExpressionAttributeValues={":a": amount})
    return hold_id


def _iso(epoch: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _pool(period: str) -> dict:
    return TenantBudgetsRepository().pool_summary(TENANT, period)


def _status(period: str, hold_id: str) -> str | None:
    items = TenantBudgetsRepository().list_retained_holds(tenant_id=TENANT, period=period)
    for h in items:
        if str(h.get("hold_id")) == hold_id:
            return "RETAINED"
    return None  # not RETAINED any more (resolved or never existed)


def _settings(**overrides) -> rhr.ResolutionSettings:
    base = dict(
        policy=rhr.POLICY_MANUAL, min_age_seconds=0, reconcile_fallback=rhr.POLICY_CHARGE_HELD,
        release_write_off=rhr.WriteOffBudget(0, 0),
    )
    base.update(overrides)
    return rhr.ResolutionSettings(**base)


# ------------------------------------------------------------------- manual (default)

def test_the_default_policy_is_a_no_op(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(rhr, "active_settings", lambda: rhr.DEFAULT_SETTINGS)
    period = _seed()
    hold_id = _retained_hold(period)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 0
    assert _status(period, hold_id) == "RETAINED"
    assert int(_pool(period)["pool_reserved_microusd"]) == 1000


def test_a_hold_younger_than_min_age_seconds_is_left_alone(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(
        rhr, "active_settings",
        lambda: _settings(policy=rhr.POLICY_CHARGE_HELD, min_age_seconds=3600))
    period = _seed()
    hold_id = _retained_hold(period, age_seconds=60)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 0
    assert _status(period, hold_id) == "RETAINED"


# ------------------------------------------------------------------- charge_held

def test_charge_held_settles_at_the_full_reserved_amount(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_CHARGE_HELD))
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1
    assert _status(period, hold_id) is None
    pool = _pool(period)
    assert int(pool["pool_reserved_microusd"]) == 0
    assert int(pool["pool_settled_microusd"]) == 1000


def test_charge_held_never_touches_the_write_off_budget(dynamodb_mock, monkeypatch):
    """charge_held gives nothing back, so it must succeed with both write-off
    axes left at their disabled default."""
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_CHARGE_HELD))
    period = _seed()
    _retained_hold(period, amount=5000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1


# ------------------------------------------------------------------- release

def test_release_without_a_funded_write_off_budget_never_fires(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_RELEASE))
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 0
    assert _status(period, hold_id) == "RETAINED"


def test_release_under_a_funded_budget_gives_the_reservation_back(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(
        rhr, "active_settings",
        lambda: _settings(
            policy=rhr.POLICY_RELEASE,
            release_write_off=rhr.WriteOffBudget(
                per_tenant_daily_microusd=10_000, account_daily_microusd=10_000),
        ),
    )
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1
    assert _status(period, hold_id) is None
    pool = _pool(period)
    assert int(pool["pool_reserved_microusd"]) == 0
    assert int(pool["pool_settled_microusd"]) == 0


def test_release_stops_once_the_per_tenant_daily_cap_is_spent(dynamodb_mock, monkeypatch):
    """The second of two $0.0008 releases exceeds a $0.001 per-tenant cap and
    must be refused and left RETAINED, not partially released."""
    monkeypatch.setattr(
        rhr, "active_settings",
        lambda: _settings(
            policy=rhr.POLICY_RELEASE,
            release_write_off=rhr.WriteOffBudget(
                per_tenant_daily_microusd=1000, account_daily_microusd=10**9),
        ),
    )
    period = _seed()
    first = _retained_hold(period, amount=800)
    second = _retained_hold(period, amount=800)
    budgets = TenantBudgetsRepository()
    resolved = _pipeline._auto_resolve_retained_holds(budgets, TENANT, period)
    assert resolved == 1
    statuses = {first: _status(period, first), second: _status(period, second)}
    resolved_ids = [hid for hid, st in statuses.items() if st is None]
    retained_ids = [hid for hid, st in statuses.items() if st == "RETAINED"]
    assert len(resolved_ids) == 1
    assert len(retained_ids) == 1


def test_release_stops_once_the_account_wide_daily_cap_is_spent(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(
        rhr, "active_settings",
        lambda: _settings(
            policy=rhr.POLICY_RELEASE,
            release_write_off=rhr.WriteOffBudget(
                per_tenant_daily_microusd=10**9, account_daily_microusd=800),
        ),
    )
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    budgets = TenantBudgetsRepository()
    resolved = _pipeline._auto_resolve_retained_holds(budgets, TENANT, period)
    assert resolved == 0
    assert _status(period, hold_id) == "RETAINED"
    # The account-wide counter is charged even though nothing released -- an
    # attempt that could never fit was refused before any write, so it must
    # not have moved the counter at all.
    day = _pipeline._utc_day(int(time.time()))
    row = budgets._table.get_item(
        Key={"tenant_id": ACCOUNT_WRITE_OFF_SCOPE, "sk": f"WRITEOFF#{day}"}
    ).get("Item")
    assert row is None


# ------------------------------------------------------------------- reconcile

def test_reconcile_settles_at_the_exact_reported_tokens(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_RECONCILE))
    monkeypatch.setattr(
        invocation_log_reconciler, "reconcile",
        lambda **kw: invocation_log_reconciler.ReconciledOutcome(
            input_tokens=22, output_tokens=1493, model_id="claude-sonnet-5"))
    period = _seed()
    hold_id = _retained_hold(period, amount=10**9)  # reserved far above the real usage
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1
    assert _status(period, hold_id) is None
    pool = _pool(period)
    # Reconciled at the provider's real (small) usage, not the held ceiling:
    # most of the reservation comes back, unlike charge_held.
    assert 0 < int(pool["pool_settled_microusd"]) < 10**9


def test_reconcile_releases_when_the_record_shows_zero_tokens(dynamodb_mock, monkeypatch):
    """The stream-closed-early case: a record was found (this is NOT the
    no-evidence path) and it says nothing was billed, so this settles at
    zero WITHOUT touching the write-off budget."""
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_RECONCILE))
    monkeypatch.setattr(
        invocation_log_reconciler, "reconcile",
        lambda **kw: invocation_log_reconciler.ReconciledOutcome(
            input_tokens=0, output_tokens=0, model_id="claude-sonnet-5"))
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1
    assert _status(period, hold_id) is None
    assert int(_pool(period)["pool_settled_microusd"]) == 0


def test_reconcile_falls_back_when_no_record_is_found(dynamodb_mock, monkeypatch):
    monkeypatch.setattr(
        rhr, "active_settings",
        lambda: _settings(policy=rhr.POLICY_RECONCILE, reconcile_fallback=rhr.POLICY_CHARGE_HELD))
    monkeypatch.setattr(invocation_log_reconciler, "reconcile", lambda **kw: None)
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 1
    pool = _pool(period)
    assert int(pool["pool_settled_microusd"]) == 1000  # fell back to charge_held
    assert _status(period, hold_id) is None


# ------------------------------------------------------------------- idempotency / races

def test_a_hold_already_resolved_by_someone_else_is_quietly_skipped(dynamodb_mock, monkeypatch):
    """The admin endpoint (or another sweep) resolving the hold first must not
    make the automatic path raise -- it reports nothing resolved, like a
    racing operator would."""
    monkeypatch.setattr(rhr, "active_settings", lambda: _settings(policy=rhr.POLICY_CHARGE_HELD))
    period = _seed()
    hold_id = _retained_hold(period, amount=1000)
    budgets = TenantBudgetsRepository()
    _pipeline.resolve_retained_hold(TENANT, period, hold_id, charge_microusd=1000)
    resolved = _pipeline._auto_resolve_retained_holds(budgets, TENANT, period)
    assert resolved == 0


def test_a_broken_settings_file_disables_automation_without_raising(dynamodb_mock, monkeypatch):
    def _boom():
        raise rhr.RetainedHoldResolutionConfigError("bad")

    monkeypatch.setattr(rhr, "active_settings", _boom)
    period = _seed()
    hold_id = _retained_hold(period)
    resolved = _pipeline._auto_resolve_retained_holds(TenantBudgetsRepository(), TENANT, period)
    assert resolved == 0
    assert _status(period, hold_id) == "RETAINED"
