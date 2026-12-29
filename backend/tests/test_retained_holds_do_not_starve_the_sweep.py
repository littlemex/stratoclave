"""Retained holds never leave the pool, and they are the oldest expired rows. The
sweep must reach the holds behind them."""
from __future__ import annotations

import time
import uuid

import pytest

pytest.importorskip("moto")

from dynamo.tenant_budgets import TenantBudgetsRepository, hold_sk  # noqa: E402
from mvp import _pipeline  # noqa: E402
from tests.test_contract_owed_settle import TENANT, _seed  # noqa: E402


def _expired_hold(period, age, *, status=None, departed=False):
    """An expired hold row, `age` seconds past expiry, with its amount reserved."""
    budgets = TenantBudgetsRepository()
    hold_id, expiry = str(uuid.uuid4()), int(time.time()) - age
    item = {"tenant_id": TENANT, "sk": hold_sk(period, expiry, hold_id),
            "hold_id": hold_id, "amount_microusd": 100, "expires_at": expiry,
            "source": "inline", "period": period}
    if status:
        item["status"] = status
    if departed:
        item["provider_invoked_at"] = "2026-01-01T00:00:00+00:00"
    budgets._table.put_item(Item=item)
    budgets._table.update_item(
        Key={"tenant_id": TENANT, "sk": f"BUDGET#{period}"},
        UpdateExpression="ADD pool_reserved_microusd :a",
        ExpressionAttributeValues={":a": 100})
    return item["sk"]


def _row(sk):
    return TenantBudgetsRepository()._table.get_item(
        Key={"tenant_id": TENANT, "sk": sk}, ConsistentRead=True).get("Item")


def _reserved(period):
    return int(TenantBudgetsRepository().pool_summary(TENANT, period)
               ["pool_reserved_microusd"])


@pytest.fixture(autouse=True)
def _retention_on(monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    getattr(_pipeline, "_sweep_cursor", {}).clear()


@pytest.mark.parametrize("retained", [10, 137])
def test_holds_behind_the_retained_ones_are_still_swept(dynamodb_mock, retained):
    period = _seed()
    for i in range(retained):
        _expired_hold(period, 90_000 - i, status="RETAINED", departed=True)
    departed = _expired_hold(period, 5_000, departed=True)
    never_left = _expired_hold(period, 4_000)
    budgets = TenantBudgetsRepository()

    for _ in range(1 + retained // 50):  # each call looks at a bounded number
        _pipeline._sweep_expired_holds(budgets, TENANT, period)

    assert _row(departed)["status"] == "RETAINED"
    assert _row(never_left) is None
    assert _reserved(period) == 100 * (retained + 1)


def test_a_hold_that_expires_later_is_reached_on_a_later_sweep(dynamodb_mock):
    period = _seed()
    for i in range(12):
        _expired_hold(period, 90_000 - i, status="RETAINED", departed=True)
    budgets = TenantBudgetsRepository()
    _pipeline._sweep_expired_holds(budgets, TENANT, period)
    late = _expired_hold(period, 10)
    _pipeline._sweep_expired_holds(budgets, TENANT, period)
    assert _row(late) is None


def test_one_call_looks_at_a_bounded_number_of_rows(dynamodb_mock, monkeypatch):
    period = _seed()
    for i in range(200):
        _expired_hold(period, 90_000 - i, status="RETAINED", departed=True)
    seen = []
    real = TenantBudgetsRepository.query_expired_holds

    def counting(self, **kw):
        rows = real(self, **kw)
        seen.append(len(rows))
        return rows

    monkeypatch.setattr(TenantBudgetsRepository, "query_expired_holds", counting)
    _pipeline._sweep_one_period(TenantBudgetsRepository(), TENANT, period, 5)
    assert sum(seen) <= 50


def test_the_operator_list_and_its_total_cover_every_retained_hold(dynamodb_mock):
    period = _seed()
    for i in range(137):
        _expired_hold(period, 90_000 - i, status="RETAINED", departed=True)
    listed = _pipeline.list_retained_holds(TENANT, period)
    assert len(listed) == 137
    assert sum(int(h["amount_microusd"]) for h in listed) == _reserved(period)


def test_a_hold_that_could_not_be_retained_is_not_refunded(dynamodb_mock, monkeypatch):
    """A throttled status write says nothing about whether the call was billed."""
    from botocore.exceptions import ClientError

    period = _seed()
    departed = _expired_hold(period, 5_000, departed=True)
    budgets = TenantBudgetsRepository()
    real = TenantBudgetsRepository.hold_retain

    def throttled(self, **_kw):
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")

    monkeypatch.setattr(TenantBudgetsRepository, "hold_retain", throttled)
    _pipeline._sweep_expired_holds(budgets, TENANT, period)
    assert _row(departed) is not None and _reserved(period) == 100

    monkeypatch.setattr(TenantBudgetsRepository, "hold_retain", real)
    _pipeline._sweep_expired_holds(budgets, TENANT, period)
    assert _row(departed)["status"] == "RETAINED" and _reserved(period) == 100


def test_holds_whose_reclaim_keeps_failing_do_not_block_the_others(
        dynamodb_mock, monkeypatch):
    period = _seed()
    broken = [_expired_hold(period, 90_000 - i) for i in range(12)]
    behind = _expired_hold(period, 4_000)
    real = TenantBudgetsRepository.reclaim_hold_txn_item

    def failing(self, *, tenant_id, sk):
        if sk in broken:
            raise RuntimeError("cannot build")
        return real(self, tenant_id=tenant_id, sk=sk)

    monkeypatch.setattr(TenantBudgetsRepository, "reclaim_hold_txn_item", failing)
    for _ in range(3):
        _pipeline._sweep_expired_holds(TenantBudgetsRepository(), TENANT, period)
    assert _row(behind) is None
    assert all(_row(sk) is not None for sk in broken)
    assert _reserved(period) == 1200

    monkeypatch.setattr(TenantBudgetsRepository, "reclaim_hold_txn_item", real)
    for _ in range(4):  # the walk wraps and reaches them again
        _pipeline._sweep_expired_holds(TenantBudgetsRepository(), TENANT, period)
    assert _reserved(period) == 0


@pytest.mark.parametrize("retained", [3, 10, 12])
def test_a_sweep_stops_at_the_end_of_the_range(dynamodb_mock, monkeypatch, retained):
    period = _seed()
    for i in range(retained):
        _expired_hold(period, 90_000 - i, status="RETAINED", departed=True)
    queries = []
    real = TenantBudgetsRepository.query_expired_holds

    def counting(self, **kw):
        queries.append(kw.get("after_sk"))
        return real(self, **kw)

    monkeypatch.setattr(TenantBudgetsRepository, "query_expired_holds", counting)
    for _ in range(3):
        queries.clear()
        _pipeline._sweep_one_period(TenantBudgetsRepository(), TENANT, period, 5)
        assert len(queries) <= 2
