"""`GET /api/mvp/me` states whether the caller's tenant is active or archived."""
from __future__ import annotations

from tests.test_api_key_derive_models import (  # noqa: F401 (env is a fixture)
    TENANT, USER, _auth, _root_key, env,
)


def _tenant(env):  # noqa: F811
    r = env.client.get("/api/mvp/me", headers=_auth(_root_key()[1]))
    assert r.status_code == 200, r.text
    return r.json()["tenant"]


def _tenants():
    from dynamo import TenantsRepository

    return TenantsRepository()


def test_an_active_tenant(env):  # noqa: F811
    _tenants()._table.put_item(Item={
        "tenant_id": TENANT, "name": "Acme", "status": "active"})
    assert _tenant(env) == {"tenant_id": TENANT, "name": "Acme", "status": "active"}


def test_an_archived_tenant_says_so_and_still_has_no_name(env):  # noqa: F811
    _tenants()._table.put_item(Item={
        "tenant_id": TENANT, "name": "Acme", "status": "active"})
    _tenants().archive(TENANT)
    assert _tenant(env) == {"tenant_id": TENANT, "name": None, "status": "archived"}
    # Asking did not bring the membership back.
    from dynamo import UserTenantsRepository

    row = UserTenantsRepository().get_including_archived(USER, TENANT)
    assert row["status"] == "archived"


def test_a_row_without_a_status_is_active_as_everywhere_else(env):  # noqa: F811
    _tenants()._table.put_item(Item={"tenant_id": TENANT, "name": "Acme"})
    assert _tenant(env)["status"] == "active"


def test_a_tenant_with_no_row_has_no_status(env):  # noqa: F811
    _tenants()._table.delete_item(Key={"tenant_id": TENANT})
    assert _tenant(env) == {"tenant_id": TENANT, "name": None, "status": None}
