"""#347: the key's cap in the admission transaction, and each path that ends a
reservation, with and without a tenant pool."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pytest
from fastapi import HTTPException

pytest.importorskip("moto")

from dynamo.tenant_budgets import TenantBudgetsRepository, current_period
from dynamo.tenant_budgets import hold_sk as _hold_sk
from dynamo.tenants import TenantsRepository
from dynamo.user_tenants import UserTenantsRepository
from mvp import _pipeline
from mvp.routing import key_budget as kb
from tests.dynamo_serial import serialise_writes
from tests.test_contract_owed_settle import _end_unobserved_through_the_hold

TENANT = "kb-tenant"
MODEL = "claude-sonnet-5"
TOKENS = 100
COST = 1_000_000


@dataclass
class _User:
    user_id: str = "u-kb"
    org_id: str = TENANT
    email: str = "u@example.com"
    key_budget_ids: list = field(default_factory=lambda: ["b1"])


@pytest.fixture(params=["pooled", "unpooled"])
def pooled(request, dynamodb_mock):
    TenantsRepository().create(
        tenant_id=TENANT, name="KB", team_lead_user_id="admin",
        default_credit=10**12, created_by="test")
    if request.param == "pooled":
        TenantBudgetsRepository().set_manual_limit(
            tenant_id=TENANT, period=current_period(), manual_limit_microusd=10**9)
    UserTenantsRepository().ensure(
        user_id="u-kb", tenant_id=TENANT, role="user", total_credit=10**12)
    kb.table().put_item(Item=kb.new_budget_item("b1", 3 * COST, expires_at=None))
    return request.param == "pooled"


def _reserve(user=None):
    return _pipeline.reserve_credit(
        user or _User(), TOKENS, cost_microusd=COST, selected_model=MODEL)


def _used():
    row = kb.table().get_item(Key=kb.key("b1"), ConsistentRead=True)["Item"]
    assert row["remaining"] + row["used"] == row["limit_microusd"]
    return int(row["used"])


def _credit_used():
    return int(UserTenantsRepository().get("u-kb", TENANT)["credit_used"])


def test_refused_once_exhausted_and_nothing_else_is_debited(pooled):
    for _ in range(3):
        _reserve()
    before = _credit_used()
    with pytest.raises(HTTPException) as caught:
        _reserve()
    assert caught.value.status_code == 402
    assert caught.value.detail["reason"] == "key_budget_exhausted"
    assert caught.value.detail["blocker"] == "key_budget"
    assert _used() == 3 * COST
    assert _credit_used() == before


def test_a_key_without_a_cap_is_untouched(pooled):
    _reserve(_User(key_budget_ids=[]))
    assert _used() == 0


def test_a_request_without_a_price_is_refused(pooled):
    with pytest.raises(HTTPException) as caught:
        _pipeline.reserve_credit(_User(), TOKENS, selected_model=MODEL)
    assert caught.value.status_code == 503


def test_settle_charges_the_actual_cost(pooled):
    ctx = _reserve()
    _pipeline._settle_quota_for(ctx, 1234)
    assert _used() == 1234
    _pipeline._settle_quota_for(ctx, 1234)
    assert _used() == 1234


def test_release_gives_the_reservation_back(pooled):
    ctx = _reserve()
    _pipeline.release_pool(ctx)
    assert _used() == 0


def _crash(ctx):
    """Age the hold so the reaper takes it."""
    budgets = TenantBudgetsRepository()
    item = budgets._table.get_item(Key={"tenant_id": TENANT, "sk": ctx.hold_sk})["Item"]
    past = int(time.time()) - 100_000
    budgets._table.delete_item(Key={"tenant_id": TENANT, "sk": ctx.hold_sk})
    item["sk"] = _hold_sk(ctx.period, past, ctx.hold_id)
    item["expires_at"] = past
    budgets._table.put_item(Item=item)


@pytest.mark.parametrize("pooled", ["pooled"], indirect=True)
def test_the_reaper_gives_back_and_a_late_settle_still_charges(pooled):
    ctx = _reserve()
    other = _reserve()
    _crash(ctx)
    assert _pipeline._sweep_expired_holds(
        TenantBudgetsRepository(), TENANT, ctx.period) == 1
    assert _used() == COST  # `other` alone
    _pipeline._settle_quota_for(ctx, 1234)
    assert _used() == COST + 1234
    _pipeline._settle_quota_for(other, 1)
    assert _used() == 1235


def test_concurrent_requests_stay_within_the_cap(pooled, monkeypatch):
    serialise_writes(monkeypatch)

    def attempt(_):
        try:
            return _reserve()
        except HTTPException as e:
            assert e.status_code in (402, 503)
            return None

    with ThreadPoolExecutor(6) as pool:
        admitted = [c for c in pool.map(attempt, range(12)) if c]
    assert len(admitted) <= 3
    assert _used() == len(admitted) * COST
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda c: _pipeline._settle_quota_for(c, 5), admitted))
    assert _used() == 5 * len(admitted)


@pytest.mark.parametrize("pooled", ["pooled"], indirect=True)
@pytest.mark.parametrize(
    "resolution, charged", [({"charge_microusd": 1234}, 1234), ({"release": True}, 0)],
    ids=["charge", "release"],
)
def test_an_operator_resolving_a_retained_hold_moves_the_cap(
    pooled, monkeypatch, resolution, charged
):
    """A retained hold stays charged to the key until someone says what it cost."""
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    ctx = _reserve()
    _end_unobserved_through_the_hold(_User(), ctx)
    _crash(ctx)
    budgets = TenantBudgetsRepository()
    _pipeline._sweep_expired_holds(budgets, TENANT, ctx.period)
    assert [h["hold_id"] for h in _pipeline.list_retained_holds(TENANT, ctx.period)] == [ctx.hold_id]
    assert _used() == COST

    _pipeline.resolve_retained_hold(TENANT, ctx.period, ctx.hold_id, **resolution)
    assert _used() == charged


@pytest.mark.parametrize("retention", ["1", "0"], ids=["retained", "reclaimed"])
def test_a_call_that_reached_the_provider_is_never_refunded_to_the_key(
    pooled, monkeypatch, retention
):
    """A reader that hangs up before the usage event leaves the request without a
    cost. Neither time nor the pool's reaper may hand the key its money back."""
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", retention)
    for _ in range(3):
        ctx = _reserve()
        _end_unobserved_through_the_hold(_User(), ctx)
        if pooled and retention == "1":  # otherwise the hold is already gone
            _crash(ctx)
    later = time.time() + _pipeline._HOLD_TTL_SECONDS + 1
    monkeypatch.setattr(kb.time, "time", lambda: later)
    if pooled:
        _pipeline._sweep_expired_holds(TenantBudgetsRepository(), TENANT, current_period())
    with pytest.raises(HTTPException) as caught:
        _reserve()
    assert caught.value.status_code == 402
    assert _used() == 3 * COST


@pytest.mark.parametrize("retention", ["1", "0"], ids=["on", "off"])
@pytest.mark.parametrize("responded, charged", [(True, 1), (False, 1)])
def test_a_cut_stream_stays_charged(pooled, monkeypatch, retention, responded, charged):
    from mvp import _money

    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", retention)
    ctx = _reserve()
    hold = _money.Hold(
        asserted_task_tag=None, user=_User(), tenants_repo=ctx, reservation=TOKENS,
        model_id=MODEL, settle=lambda **kw: _pipeline.settle_reservation_and_log(**kw),
        release=lambda c: _pipeline.release_pool(c),
        mark_departed=_money.hold_departure_marker(ctx), route="messages")
    hold.provider_call_starting()
    hold.claim_stream_interrupted(
        None, provider_responded=responded, exc=ConnectionResetError()).run()
    assert _used() == charged * COST
