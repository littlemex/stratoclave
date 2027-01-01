"""Real auth, real tables (moto), the shipped role table and a real deletion."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_api_key_derive_models import _auth, env  # noqa: F401

SCOPE = "members:read-own-tenant"


def person(uid, tenant, roles=("user",)):
    from dynamo import UsersRepository, UserTenantsRepository
    UsersRepository().put_user(user_id=uid, email=f"{uid}@example.com", auth_provider="cognito",
                               auth_provider_user_id=uid, org_id=tenant, roles=list(roles))
    UserTenantsRepository().ensure(user_id=uid, tenant_id=tenant, total_credit=1)


def key(uid, *scopes, **kw):
    from dynamo import ApiKeysRepository
    return ApiKeysRepository().create(
        user_id=uid, name="k", scopes=list(scopes), created_by=uid,
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), **kw)[1]


@pytest.fixture
def c(env):  # noqa: F811
    from mvp.me import router
    app = FastAPI()
    app.include_router(router)
    for uid, t in (("a1", "t-a"), ("a2", "t-a"), ("b1", "t-b")):
        person(uid, t)
    return TestClient(app, raise_server_exceptions=False)


def ask(c, k, uid, **kw):
    return c.get(f"/api/mvp/me/tenant-members/{uid}", headers=_auth(k), **kw)


def test_own_tenant_only_and_indistinguishable(c):
    k = key("a1", SCOPE)
    assert ask(c, k, "a2").json() ["active"] is True
    other, never = ask(c, k, "b1"), ask(c, k, "nn")
    assert other.status_code == never.status_code == 200
    assert other.json()["active"] is never.json()["active"] is False
    assert other.headers.keys() == never.headers.keys()
    assert len(other.content) == len(never.content)


def test_no_way_to_name_a_tenant(c):
    k = key("a1", SCOPE)
    assert ask(c, k, "b1", params={"tenant_id": "t-b", "org_id": "t-b"}).json()["active"] is False
    h = {**_auth(k), "x-tenant-id": "t-b", "x-org-id": "t-b"}
    assert c.get("/api/mvp/me/tenant-members/b1", headers=h).json()["active"] is False


@pytest.mark.parametrize("roles", [("admin",), ("team_lead",)])
def test_higher_roles_see_no_other_tenant(c, roles):
    person("boss", "t-a", roles)
    assert ask(c, key("boss", SCOPE), "b1").json()["active"] is False


def test_old_and_capped_keys_gain_nothing(c):
    assert ask(c, key("a1", "messages:send", "apikeys:read-self"), "a2").status_code == 403


def test_odd_ids(c):
    k = key("a1", SCOPE)
    for uid in ("%00", "a2%23x", "%F0%9F%98%80" * 128, "..%2f..%2fme", "%20a2"):
        r = ask(c, k, uid)
        assert r.status_code in (200, 404, 422), (uid[:12], r.status_code, r.text)
        if r.status_code == 200:
            assert r.json().get("active") is not True
    assert ask(c, k, "x" * 129).status_code == 422


def test_archived_is_false(c):
    from dynamo import UserTenantsRepository
    UserTenantsRepository().archive_membership(user_id="a2", tenant_id="t-a")
    assert ask(c, key("a1", SCOPE), "a2").json()["active"] is False


def test_a_deleted_user_whose_archive_step_did_not_run(c):
    """delete_user: tombstone first, archive later; a failure between leaves this state."""
    from dynamo import UsersRepository
    UsersRepository().mark_deleted("a2")
    assert ask(c, key("a1", SCOPE), "a2").json()["active"] is False


def test_a_member_of_an_archived_tenant(c):
    from dynamo import TenantsRepository
    TenantsRepository().create(tenant_id="t-a", name="A", team_lead_user_id="a1", created_by="a1")
    TenantsRepository().archive("t-a")
    print("ARCHIVED TENANT", ask(c, key("a1", SCOPE), "a2").json())


def test_a_deleted_lead_leads_nothing(c):
    """The same half-done deletion, asked about `lead`: the tenant still names them and the role is still written."""
    from dynamo import TenantsRepository, UsersRepository
    person("boss", "t-a", ("team_lead",))
    TenantsRepository().create(tenant_id="t-a", name="A", team_lead_user_id="boss", created_by="boss")
    k = key("a1", SCOPE)
    assert ask(c, k, "boss").json()["lead"] is True
    UsersRepository().mark_deleted("boss")
    assert ask(c, k, "boss").json()["lead"] is False


def test_the_answer_names_the_tenant_it_is_about(c):
    """The caller's own, whoever is asked about: nothing the caller did not have."""
    k = key("a1", SCOPE)
    assert {ask(c, k, uid).json()["tenant_id"] for uid in ("a2", "b1", "nn")} == {"t-a"}
