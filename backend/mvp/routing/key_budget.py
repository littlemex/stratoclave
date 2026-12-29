"""#347: an API key's own lifetime dollar cap, as one more limit in the
admission transaction.

The counter is its own item, not an attribute of the key row, so that ending a
reservation never depends on the key still existing. It is named by the key's
`budget_id`, which rotation carries forward.

It stores `remaining` as well as `used`: DynamoDB conditions cannot add, and
`remaining >= amount` needs no prior read. A missing item fails that condition,
so a capped key whose counter is gone is refused rather than unlimited.

Each open reservation is an item of its own beside the counter, moved in the same
transaction as the counter. So the reaper, a settle and a release can run in any
order, and again, and each reservation is still charged its actual cost once:

    open       --reaper-->  reclaimed     remaining += reserved
    open       --settle-->  (deleted)     remaining += reserved - actual
    reclaimed  --settle-->  (deleted)     remaining -= actual

Nothing is returned on a timer. A reservation ends by its request's own settle or
release, by an operator resolving a retained hold, or by the pool's reaper when
the hold shows that no provider call left. Where none of those happens (a process
that dies on a tenant without a pool, a settle that gives up) the reservation
stays charged: the gateway cannot show that the call was not billed.
"""
from __future__ import annotations

import os
import random
import time
import uuid
from typing import Any, Optional

from botocore.exceptions import ClientError

from core.logging import get_logger
from dynamo.client import get_dynamodb_resource

logger = get_logger(__name__)

_TABLE = os.getenv("DYNAMODB_MODEL_QUOTAS_TABLE", "stratoclave-model-quotas")
_SK = "KEYBUDGET"
# Every child of a capped key writes its parent's one item, so conflicts are
# ordinary; giving up leaves a reservation charged against a lifetime cap.
_ATTEMPTS = 10
#: How long the counter outlives the last moment its key could be used.
_GRACE_SECONDS = 7 * 24 * 3600


def table():
    return get_dynamodb_resource().Table(_TABLE)


def key(budget_id: str) -> dict[str, str]:
    return {"pk": f"KEYBUDGET#{budget_id}", "sk": _SK}


def new_budget_item(
    budget_id: str, limit_microusd: int, *, expires_at: Optional[int]
) -> dict[str, Any]:
    """The counter of a new cap. `expires_at` is the latest epoch second at which
    any key sharing it could be used; `None` keeps the item for good."""
    item: dict[str, Any] = {
        **key(budget_id),
        "limit_microusd": int(limit_microusd),
        "remaining": int(limit_microusd),
        "used": 0,
    }
    if expires_at is not None:
        item["expires_at"] = int(expires_at) + _GRACE_SECONDS
    return item


def keep_until(budget_id: str, expires_at: int) -> None:
    """Keep a counter for a later key that shares it. Never shortens, and leaves
    a counter that is kept for good as it is."""
    try:
        table().update_item(
            Key=key(budget_id),
            UpdateExpression="SET expires_at = :t",
            ConditionExpression="expires_at < :t",
            ExpressionAttributeValues={":t": int(expires_at) + _GRACE_SECONDS},
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def read_figures(budget_id: str) -> Optional[tuple[int, int]]:
    """`(limit, used)`, or `None` once the counter has expired."""
    item = table().get_item(Key=key(budget_id), ConsistentRead=True).get("Item")
    return None if item is None else (int(item["limit_microusd"]), int(item["used"]))


def read_limit_microusd(budget_id: str) -> Optional[int]:
    item = table().get_item(Key=key(budget_id), ConsistentRead=True).get("Item")
    return None if item is None else int(item["limit_microusd"])


class KeyBudgetBusy(RuntimeError):
    """The counter kept changing under a cap change; nothing was applied."""


def set_limit(budget_id: str, limit_microusd: int) -> Optional[tuple[int, int]]:
    """Change a cap. `(previous limit, used)`, or `None` if the counter is gone.

    `remaining` moves by the difference, so reservations made or ended while this
    runs are kept. A cap below what is used or held refuses until raised.

    The write names itself, so that one which landed but answered as failed (an
    SDK retry fails its own condition) is recognised, with the figure it replaced."""
    change_id = uuid.uuid4().hex

    def read() -> Optional[dict]:
        return table().get_item(Key=key(budget_id), ConsistentRead=True).get("Item")

    def confirm() -> Optional[tuple[int, int]]:
        """After a failure: what the write replaced, if it landed."""
        for attempt in range(3):
            try:
                return landed(read())
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(0.1 * 2 ** attempt)
        # The cap may have changed with nothing left to audit it from.
        logger.error("key_budget_change_unconfirmed", budget_id=budget_id,
                     limit_microusd=int(limit_microusd), error=str(last))
        return None

    def landed(item: Optional[dict]) -> Optional[tuple[int, int]]:
        if item is None or item.get("change_id") != change_id:
            return None
        return int(item["previous_limit_microusd"]), int(item["used"])

    for attempt in range(_ATTEMPTS):
        item = read()
        if item is None:
            return None
        if applied := landed(item):
            return applied
        old = int(item["limit_microusd"])
        try:
            new = table().update_item(
                Key=key(budget_id),
                UpdateExpression=(
                    "SET limit_microusd = :new, previous_limit_microusd = :old, "
                    "change_id = :c ADD remaining :d"),
                ConditionExpression="limit_microusd = :old",
                ExpressionAttributeValues={
                    ":new": int(limit_microusd), ":old": old, ":c": change_id,
                    ":d": int(limit_microusd) - old},
                ReturnValues="ALL_NEW",
            )["Attributes"]
            return old, int(new["used"])
        except Exception as e:  # noqa: BLE001 — the write may have landed.
            if not (isinstance(e, ClientError)
                    and e.response.get("Error", {}).get("Code") in (
                        "ConditionalCheckFailedException",
                        "TransactionConflictException")):
                # Report a change that was made, so that it is audited.
                if applied := confirm():
                    return applied
                raise
        time.sleep(random.uniform(0.5, 1.0) * min(1.0, 0.05 * 2 ** attempt))
    if applied := confirm():
        return applied
    raise KeyBudgetBusy("key budget is too busy to change")


def reservation_key(budget_id: str, reservation_id: str) -> dict[str, str]:
    return {"pk": f"KEYBUDGET#{budget_id}", "sk": f"RSV#{reservation_id}"}


def _typed(values: dict) -> dict:
    return {k: ({"N": str(v)} if isinstance(v, int) else {"S": v}) for k, v in values.items()}


def build_reserve_txn_items(
    *, budget_ids: list[str], amount: int, reservation_id: str
) -> list[dict[str, Any]]:
    """For each cap the key is under, its own and its ancestors': one item taking
    `amount` from the counter, then (after all of those, so that a refusal's
    position still names a counter) one recording the open reservation."""
    counters = [
        {"Update": {
            "TableName": _TABLE,
            "Key": _typed(key(budget_id)),
            "UpdateExpression": "ADD remaining :neg, used :amt",
            # `remaining > 0` makes a zero cap refuse a free request too.
            "ConditionExpression": "remaining >= :amt AND remaining > :zero",
            "ExpressionAttributeValues": _typed(
                {":amt": int(amount), ":neg": -int(amount), ":zero": 0}),
        }}
        for budget_id in budget_ids
    ]
    records = [
        {"Put": {
            "TableName": _TABLE,
            "Item": _typed({**reservation_key(budget_id, reservation_id),
                            "state": "open", "reserved": int(amount)}),
            "ConditionExpression": "attribute_not_exists(pk)",
        }}
        for budget_id in budget_ids
    ]
    return counters + records


def _client():
    from mvp._pipeline import _low_level_client

    return _low_level_client()


def _move(budget_id: str, record: dict, remaining: int) -> Optional[bool]:
    """Change one reservation record and the counter together.

    True: applied. False: the record was not in the state asked for, or the
    counter is gone. None: not known to have been applied (the reservation then
    stays as it was)."""
    counter = {"Update": {
        "TableName": _TABLE,
        "Key": _typed(key(budget_id)),
        "UpdateExpression": "ADD remaining :d, used :neg",
        "ConditionExpression": "attribute_exists(pk)",
        "ExpressionAttributeValues": _typed({":d": int(remaining), ":neg": -int(remaining)}),
    }}
    for attempt in range(_ATTEMPTS):
        try:
            _client().transact_write_items(TransactItems=[record, counter])
            return True
        except ClientError as e:
            reasons = e.response.get("CancellationReasons") or []
            if any(r.get("Code") == "ConditionalCheckFailed" for r in reasons):
                return False
            last = e
        except Exception as e:  # noqa: BLE001 — never fail a request over this.
            last = e
        time.sleep(random.uniform(0.5, 1.0) * min(1.0, 0.05 * 2 ** attempt))
    logger.error("key_budget_update_failed", budget_id=budget_id, error=str(last))
    return None


def _delete(budget_id: str, reservation_id: str, state: str) -> dict:
    return {"Delete": {
        "TableName": _TABLE,
        "Key": _typed(reservation_key(budget_id, reservation_id)),
        "ConditionExpression": "#s = :s",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": _typed({":s": state}),
    }}


def give_back(budget_id: str, reservation_id: str, *, reserved: int) -> bool:
    """The reaper's ending: return the reservation, and remember that it did."""
    mark = {"Update": {
        "TableName": _TABLE,
        "Key": _typed(reservation_key(budget_id, reservation_id)),
        # DynamoDB drops the memory once no late settle can still come.
        "UpdateExpression": "SET #s = :new, expires_at = :t",
        "ConditionExpression": "#s = :open",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": _typed({
            ":new": "reclaimed", ":open": "open",
            ":t": int(time.time()) + _GRACE_SECONDS}),
    }}
    return _move(budget_id, mark, int(reserved)) is True


def settle(budget_id: str, reservation_id: str, *, reserved: int, actual: int) -> None:
    """A request's own ending: charge `actual` (0 releases the reservation)."""
    applied = _move(budget_id, _delete(budget_id, reservation_id, "open"),
                    int(reserved) - int(actual))
    if applied is False:
        # The reaper got there first and returned it: charge what was used.
        _move(budget_id, _delete(budget_id, reservation_id, "reclaimed"), -int(actual))
