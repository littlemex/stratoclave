"""A request whose earlier attempt may have been billed is unobserved, whatever
the last attempt said (C8.3). What a successful request is charged is unchanged."""
from __future__ import annotations

import pytest
from botocore.exceptions import ClientError

pytest.importorskip("moto")

from dynamo.tenant_budgets import TenantBudgetsRepository  # noqa: E402
from mvp import _money, _pipeline  # noqa: E402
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
