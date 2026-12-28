"""#347: an API key's own lifetime dollar cap, as one more limit in the
admission transaction.

The counter is its own item, not an attribute of the key row, so that ending a
reservation never depends on the key still existing. It is named by the key's
`budget_id`, which rotation carries forward.

It stores `remaining` as well as `used`: DynamoDB conditions cannot add, and
`remaining >= amount` needs no prior read. A missing item fails that condition,
so a capped key whose counter is gone is refused rather than unlimited.

Each reservation is named in the item while it is open (`open`), and in
`reclaimed` once the reaper has given it back. The reaper, a settle and a
release can then run in any order, and again, and each reservation is still
charged its actual cost exactly once:

    open       --reaper-->  reclaimed     remaining += reserved
    open       --settle-->  (gone)        remaining += reserved - actual
    reclaimed  --settle-->  (gone)        remaining -= actual
"""
from __future__ import annotations

import os
import random
import time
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


def read_limit_microusd(budget_id: str) -> Optional[int]:
    item = table().get_item(Key=key(budget_id), ConsistentRead=True).get("Item")
    return None if item is None else int(item["limit_microusd"])


def build_reserve_txn_items(
    *, budget_ids: list[str], amount: int, reservation_id: str
) -> list[dict[str, Any]]:
    """One item per cap the key is under: its own and its ancestors'."""
    return [
        {
            "Update": {
                "TableName": _TABLE,
                "Key": {k: {"S": v} for k, v in key(budget_id).items()},
                "UpdateExpression": "ADD remaining :neg, used :amt, #open :ids",
                # `remaining > 0` makes a zero cap refuse a free request too.
                "ConditionExpression": "remaining >= :amt AND remaining > :zero",
                "ExpressionAttributeNames": {"#open": "open"},
                "ExpressionAttributeValues": {
                    ":amt": {"N": str(int(amount))},
                    ":neg": {"N": str(-int(amount))},
                    ":zero": {"N": "0"},
                    ":ids": {"SS": [reservation_id]},
                },
            }
        }
        for budget_id in budget_ids
    ]


def _update(budget_id: str, expression: str, condition: str, values: dict) -> Optional[bool]:
    """True: applied. False: the condition did not hold. None: not known to have
    been applied (the reservation then stays charged)."""
    for attempt in range(_ATTEMPTS):
        try:
            table().update_item(
                Key=key(budget_id),
                UpdateExpression=expression,
                ConditionExpression=condition,
                ExpressionAttributeNames={
                    name: name[1:] for name in ("#open", "#reclaimed")
                    if name in expression or name in condition
                },
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            last = e
        except Exception as e:  # noqa: BLE001 — never fail a request over this.
            last = e
        time.sleep(random.uniform(0.5, 1.0) * min(1.0, 0.05 * 2 ** attempt))
    logger.error("key_budget_update_failed", budget_id=budget_id, error=str(last))
    return None


def give_back(budget_id: str, reservation_id: str, *, reserved: int) -> None:
    """The reaper's ending: return the reservation, and remember that it did."""
    _update(
        budget_id,
        "ADD remaining :r, used :neg, #reclaimed :ids DELETE #open :ids",
        "contains(#open, :id)",
        {":r": int(reserved), ":neg": -int(reserved),
         ":ids": {reservation_id}, ":id": reservation_id},
    )


def settle(budget_id: str, reservation_id: str, *, reserved: int, actual: int) -> None:
    """A request's own ending: charge `actual` (0 releases the reservation)."""
    values = {":ids": {reservation_id}, ":id": reservation_id}
    applied = _update(
        budget_id,
        "ADD remaining :d, used :neg DELETE #open :ids",
        "contains(#open, :id)",
        {**values, ":d": int(reserved) - int(actual), ":neg": int(actual) - int(reserved)},
    )
    if applied is False:
        # The reaper got there first and returned it: charge what was used.
        _update(
            budget_id,
            "ADD remaining :d, used :neg DELETE #reclaimed :ids",
            "contains(#reclaimed, :id)",
            {**values, ":d": -int(actual), ":neg": int(actual)},
        )
