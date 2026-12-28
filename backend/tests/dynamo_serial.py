"""moto checks a transaction's conditions and applies its writes without a lock,
so threads can both pass a condition that DynamoDB would let only one pass.
This makes moto's writes one at a time, as DynamoDB's are."""
from __future__ import annotations

import threading

from moto.dynamodb.models import DynamoDBBackend

_LOCK = threading.RLock()


def serialise_writes(monkeypatch) -> None:
    for name in ("transact_write_items", "update_item", "put_item", "delete_item"):
        real = getattr(DynamoDBBackend, name)

        def locked(*args, _real=real, **kwargs):
            with _LOCK:
                return _real(*args, **kwargs)

        monkeypatch.setattr(DynamoDBBackend, name, locked)
