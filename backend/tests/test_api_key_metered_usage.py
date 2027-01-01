"""devbox#196: a key with no cap still has a figure for what it cost. A report; nothing is refused by it."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pytest

pytest.importorskip("moto")

from dynamo import ApiKeysRepository, UsageLogsRepository  # noqa: E402
from mvp import _pipeline  # noqa: E402
from mvp.me_api_keys import get_my_api_key_by_key_id  # noqa: E402
from tests.test_api_key_derive import _mint, api_keys_repo, tables, users_repo  # noqa: E402,F401


@dataclass
class _User:
    user_id: str = "u-1"
    org_id: str = "default-org"
    email: str = "u-1@example.com"
    auth_kind: str = "api_key"
    api_key_hash: Optional[str] = None


class _Tenants:
    def refund(self, **kw):
        pass


def _settle(key_hash, cost):
    _pipeline.settle_reservation_and_log(
        user=_User(api_key_hash=key_hash), tenants_repo=_Tenants(), reservation=10, actual_input_tokens=3,
        actual_output_tokens=4, model_id="us.anthropic.claude-sonnet-4-6", actual_cost_microusd=cost)


@pytest.fixture
def key(api_keys_repo, users_repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(UsageLogsRepository, "record", lambda self, **kw: {})
    item, _ = _mint(api_keys_repo, users_repo)
    return item


def _read(key, auth_kind="jwt", key_hash=None):
    return get_my_api_key_by_key_id(key["key_id"], user=_User(auth_kind=auth_kind, api_key_hash=key_hash))


def test_an_uncapped_key_sums_what_it_cost_and_says_what_is_not_in_the_sum(key):
    assert (_read(key).metered_microusd, _read(key).metered_requests) == (0, 0)
    for cost in (41, 1_000, None):
        _settle(key["key_hash"], cost)
    seen = _read(key)
    assert (seen.metered_microusd, seen.metered_requests, seen.metered_unpriced_requests) == (1_041, 3, 1)
    assert seen.budget_microusd is None


def test_another_key_of_the_same_user_does_not_see_the_figure(key):
    _settle(key["key_hash"], 5)
    seen = _read(key, auth_kind="api_key", key_hash="another")
    assert (seen.metered_microusd, seen.metered_requests, seen.metered_unpriced_requests) == (None, None, None)


def test_an_unknown_hash_makes_no_key(key):
    _settle("no-such-hash", 5)
    assert ApiKeysRepository().get_by_hash("no-such-hash", consistent=True) is None


def test_a_failing_count_does_not_fail_the_settle(key, monkeypatch):
    def boom(self, *a):
        raise RuntimeError("down")
    monkeypatch.setattr(ApiKeysRepository, "add_usage", boom)
    _settle(key["key_hash"], 5)
