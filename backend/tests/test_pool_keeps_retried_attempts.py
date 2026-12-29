"""A request whose earlier attempt may have been billed is unobserved, whatever
the last attempt said (C8.3). What a successful request is charged is unchanged."""
from __future__ import annotations

import asyncio

import pytest
from botocore.exceptions import ClientError

pytest.importorskip("moto")

from dynamo.tenant_budgets import TenantBudgetsRepository  # noqa: E402
from mvp import _money, _pipeline  # noqa: E402
from mvp.routing import infrarouter as router  # noqa: E402
from mvp.routing.types import Chain, RouteRequest, Target  # noqa: E402
from tests.test_contract_owed_settle import (  # noqa: E402
    TENANT, _hold_row, _reserve, _seed, _user)


@pytest.mark.parametrize("retention, earlier, kept", [
    ("1", True, True), ("1", False, False), ("0", True, False),
])
def test_a_refusal_after_an_unobserved_attempt_keeps_the_hold(
        dynamodb_mock, monkeypatch, retention, earlier, kept):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", retention)
    period = _seed()
    user = _user()
    ctx = _reserve(user)
    before = TenantBudgetsRepository().pool_summary(TENANT, period)
    ctx.unobserved_attempt = earlier
    hold = _money.Hold(
        asserted_task_tag=None, user=user, tenants_repo=ctx, reservation=2500,
        model_id="us.anthropic.claude-sonnet-5", route="messages",
        settle=lambda **kw: _pipeline.settle_reservation_and_log(**kw),
        release=lambda c: _pipeline.release_pool(c),
        mark_departed=_money.hold_departure_marker(ctx))
    hold.provider_call_starting()
    hold.claim_unobserved(exc=ClientError(
        {"Error": {"Code": "ThrottlingException"},
         "ResponseMetadata": {"HTTPStatusCode": 429}}, "ConverseStream")).run()

    after = TenantBudgetsRepository().pool_summary(TENANT, period)
    assert (_hold_row(period, ctx.hold_sk) is not None) is kept
    assert (int(after["pool_reserved_microusd"])
            == int(before["pool_reserved_microusd"])) is kept


def test_a_request_refused_because_every_target_rests_keeps_nothing(
        dynamodb_mock, monkeypatch):
    """The call site has already said the request is leaving, but the router sent nothing."""
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    target = Target(model_id="m", region="us-east-1", cost_tier=1, price_key="k")
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **k: Chain(targets=(target,)))
    monkeypatch.setattr(router, "_cooldowns", {})
    monkeypatch.setattr(router, "_throttled", set())
    router._mark_cooldown(target)
    period = _seed()
    user = _user()
    budgets = TenantBudgetsRepository()
    before = budgets.pool_summary(TENANT, period)
    ctx = _reserve(user)
    hold = _money.Hold(
        asserted_task_tag=None, user=user, tenants_repo=ctx, reservation=2500,
        model_id="us.anthropic.claude-sonnet-5", route="messages",
        settle=lambda **kw: _pipeline.settle_reservation_and_log(**kw),
        release=lambda c: _pipeline.release_pool(c),
        mark_departed=_money.hold_departure_marker(ctx))
    hold.provider_call_starting()
    with pytest.raises(RuntimeError) as refused:
        asyncio.run(router.route_stream(RouteRequest(
            alias="a", payload={}, tenant_id=TENANT, request_id="r")))
    hold.claim_unobserved(exc=refused.value).run()

    assert _hold_row(period, ctx.hold_sk) is None
    assert (budgets.pool_summary(TENANT, period)["pool_reserved_microusd"]
            == before["pool_reserved_microusd"])


def test_a_success_is_charged_the_same_after_an_unobserved_attempt(
        dynamodb_mock, monkeypatch):
    """The owner's billing rule for successful requests is not touched here."""
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    period = _seed()
    user = _user()
    budgets = TenantBudgetsRepository()

    def charged(earlier):
        ctx = _reserve(user)
        before = budgets.pool_summary(TENANT, period)
        ctx.unobserved_attempt = earlier
        hold = _money.Hold(
            asserted_task_tag=None, user=user, tenants_repo=ctx, reservation=2500,
            model_id="us.anthropic.claude-sonnet-5", route="messages",
            settle=lambda **kw: _pipeline.settle_reservation_and_log(**kw),
            release=lambda c: _pipeline.release_pool(c),
            mark_departed=_money.hold_departure_marker(ctx))
        hold.provider_call_starting()
        hold.claim_settle(_money.Usage(input_tokens=100, output_tokens=20)).run()
        assert _hold_row(period, ctx.hold_sk) is None
        after = budgets.pool_summary(TENANT, period)
        return (int(after["pool_settled_microusd"]) - int(before["pool_settled_microusd"]),
                int(after["pool_reserved_microusd"]) - int(before["pool_reserved_microusd"]))

    plain, retried = charged(False), charged(True)
    assert plain == retried and plain[0] > 0
