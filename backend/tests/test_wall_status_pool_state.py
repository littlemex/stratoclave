"""wall-status says why it shows no pool: the tenant has none, or its row for this period is missing (#483).

Admission already tells the two apart (503 `pool_period_row_missing`); a client reading only `pool: null` could not.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_api_key_derive_models import USER, _auth, env  # noqa: F401 (fixture)

WALL = "/api/mvp/me/limit-raises/wall-status"
ORG = "acme-424"


@pytest.fixture
def get(env):  # noqa: F811
    from dynamo import ApiKeysRepository, UsersRepository
    from mvp.grants import router

    UsersRepository().put_user(user_id=USER, email="u@example.com", auth_provider="cognito",
                               auth_provider_user_id=USER, org_id=ORG, roles=["user"])
    key = ApiKeysRepository().create(
        user_id=USER, name="k", scopes=["limits:raise-self"], created_by=USER,
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())[1]
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    def read():
        answer = client.get(WALL, headers=_auth(key))
        assert answer.status_code == 200, answer.text
        return answer.json()
    return read


def _pool(period):
    from dynamo.tenant_budgets import TenantBudgetsRepository

    TenantBudgetsRepository().set_manual_limit(tenant_id=ORG, period=period, manual_limit_microusd=1_000_000)


def test_a_tenant_that_never_had_a_pool(get):
    answer = get()
    assert (answer["pool"], answer["pool_state"]) == (None, "none")


def test_a_pooled_tenant_without_this_periods_row_is_not_shown_as_unlimited(get):
    from dynamo.tenant_budgets import current_period, previous_period

    _pool(previous_period(current_period()))
    answer = get()
    # The month's row is created from the standing limit by whoever first needs it (#518).
    assert answer["pool_state"] == "present"
    assert answer["pool"]["pool_limit_microusd"] == 1_000_000


def test_a_tenant_with_a_pool(get):
    from dynamo.tenant_budgets import current_period

    _pool(current_period())
    answer = get()
    assert answer["pool_state"] == "present"
    assert answer["pool"]["remaining_microusd"] == 1_000_000
