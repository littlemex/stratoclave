"""#347: a key's own dollar cap. The counter, and every order in which the
reaper, a settle and a release can end a reservation."""
from __future__ import annotations

import itertools
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ClientError

pytest.importorskip("moto")

from mvp.routing import key_budget as kb
from tests.dynamo_serial import serialise_writes


def _create(budget_id="b1", limit=100):
    kb.table().put_item(Item=kb.new_budget_item(budget_id, limit, expires_at=None))


def _row(budget_id="b1"):
    return kb.table().get_item(Key=kb.key(budget_id), ConsistentRead=True).get("Item")


def _spent(budget_id="b1"):
    row = _row(budget_id)
    assert row["remaining"] + row["used"] == row["limit_microusd"]
    return int(row["used"])


def _reserve(amount, rid, budget_ids=("b1",)):
    """Commit the reserve items; False when a cap refused them."""
    from mvp._pipeline import _low_level_client

    try:
        _low_level_client().transact_write_items(
            TransactItems=kb.build_reserve_txn_items(
                budget_ids=list(budget_ids), amount=amount, reservation_id=rid))
    except ClientError as e:
        assert e.response["Error"]["Code"] == "TransactionCanceledException"
        return False
    return True


def test_reserves_up_to_the_cap_and_no_further(dynamodb_mock):
    _create(limit=100)
    assert _reserve(60, "r1")
    assert not _reserve(41, "r2")
    assert _reserve(40, "r3")
    assert not _reserve(1, "r4")
    assert _spent() == 100


@pytest.mark.parametrize("amount", [0, 1])
def test_a_zero_cap_refuses(dynamodb_mock, amount):
    _create(limit=0)
    assert not _reserve(amount, "r1")


def test_a_missing_counter_refuses_and_is_not_created(dynamodb_mock):
    assert not _reserve(1, "r1")
    kb.settle("b1", "r1", reserved=1, actual=1)
    kb.give_back("b1", "r1", reserved=1)
    assert _row() is None


def test_every_cap_in_the_chain_must_have_room(dynamodb_mock):
    _create("parent", 100)
    _create("child", 30)
    assert not _reserve(31, "r1", ("parent", "child"))
    assert _spent("parent") == 0
    assert _reserve(30, "r2", ("parent", "child"))
    assert (_spent("parent"), _spent("child")) == (30, 30)


@pytest.mark.parametrize("actual", [7, 80, 0])
@pytest.mark.parametrize(
    "order",
    sorted(set(itertools.permutations(["reclaim", "settle", "settle", "reclaim"]))),
    ids=",".join,
)
def test_reclaim_and_settle_in_any_order_charge_the_actual_once(
    dynamodb_mock, order, actual
):
    _create(limit=100)
    assert _reserve(50, "other")
    assert _reserve(50, "r1")
    for step in order:
        if step == "reclaim":
            kb.give_back("b1", "r1", reserved=50)
        else:
            kb.settle("b1", "r1", reserved=50, actual=actual)
    # The other reservation is untouched; this one costs exactly what was used.
    assert _spent() == 50 + actual


def test_concurrent_admissions_do_not_exceed_the_cap(dynamodb_mock, monkeypatch):
    serialise_writes(monkeypatch)
    _create(limit=100)
    with ThreadPoolExecutor(8) as pool:
        admitted = list(pool.map(lambda i: _reserve(10, f"r{i}"), range(40)))
    assert sum(admitted) == 10
    assert _spent() == 100
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(
            lambda i: kb.settle("b1", f"r{i}", reserved=10, actual=3),
            [i for i, ok in enumerate(admitted) if ok]))
    assert _spent() == 30


def test_a_contended_counter_is_retried_until_it_settles(dynamodb_mock, monkeypatch):
    """Every child of a capped parent writes the parent's one item."""
    _create(limit=100)
    assert _reserve(50, "r1")
    real = kb._client()
    conflicts = iter(range(8))

    class _Client:
        def transact_write_items(self, **kwargs):
            if next(conflicts, None) is not None:
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException"},
                     "CancellationReasons": [{"Code": "TransactionConflict"}]},
                    "TransactWriteItems")
            return real.transact_write_items(**kwargs)

    monkeypatch.setattr(kb, "_client", lambda: _Client())
    monkeypatch.setattr(kb.time, "sleep", lambda _s: None)
    kb.settle("b1", "r1", reserved=50, actual=7)
    monkeypatch.undo()
    assert _spent() == 7


def test_the_counter_item_does_not_grow_with_reservations(dynamodb_mock):
    _create(limit=10_000)
    before = set(_row())
    for i in range(20):
        assert _reserve(10, f"r{i}")
        kb.give_back("b1", f"r{i}", reserved=10)
    assert set(_row()) == before
    reaped = kb.table().get_item(Key=kb.reservation_key("b1", "r0"))["Item"]
    assert reaped["expires_at"] > 0  # DynamoDB removes it later


@pytest.mark.parametrize("actual, charged", [(0, 100), (40, 100), (170, 170)])
def test_a_kept_reservation_never_charges_less_than_the_actual(monkeypatch, actual, charged):
    from types import SimpleNamespace

    from mvp import _pipeline

    seen = []
    monkeypatch.setattr(_pipeline._key_budget, "settle",
                        lambda b, r, *, reserved, actual: seen.append(actual))
    _pipeline._end_key_reservation(SimpleNamespace(
        key_budget_ids=("b1",), key_keeps_reservation=True,
        key_reserved_microusd=100, key_reservation_id="r"), actual)
    assert seen == [charged]
