"""`limits:read-self` shows the caller's own remaining capacity and nothing more.

`GET /api/mvp/me/limit-raises/wall-status` accepts it beside `limits:raise-self`,
so a key that only reads the figure need not be able to file a raise.

Real `get_current_user`, real routes and the shipped role table.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.authz import ALL_SCOPES, effective_permissions
from tests.test_api_key_derive_models import USER, _auth, env  # noqa: F401 (fixture)

WALL = "/api/mvp/me/limit-raises/wall-status"
OTHER_ROUTES = [
    ("GET", "/api/mvp/me/limit-raises"),
    ("POST", "/api/mvp/me/limit-raises"),
    ("POST", "/api/mvp/me/limit-raises/r1/withdraw"),
    ("GET", "/api/mvp/admin/limit-raises"),
    ("POST", "/api/mvp/admin/limit-raises/r1/approve"),
    ("POST", "/api/mvp/admin/limit-grants/g1/revoke"),
    ("GET", "/api/mvp/team-lead/limit-raises"),
    ("POST", "/api/mvp/team-lead/limit-raises/r1/approve"),
]
BODY = {"asked_amount_microusd": 1, "reason_code": "x", "client_token": "t",
        "approved_amount_microusd": 1, "expires_at": 1}


@pytest.fixture
def client(env):  # noqa: F811
    from mvp.grants import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _key(*scopes, roles=("user",), **kw):
    from dynamo import ApiKeysRepository, UsersRepository

    UsersRepository().put_user(
        user_id=USER, email="u@example.com", auth_provider="cognito",
        auth_provider_user_id=USER, org_id="acme-424", roles=list(roles))
    return ApiKeysRepository().create(
        user_id=USER, name="k", scopes=list(scopes), created_by=USER,
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), **kw)[1]


@pytest.mark.parametrize("scope", ["limits:read-self", "limits:raise-self"])
@pytest.mark.parametrize("role", ["user", "team_lead", "admin"])
def test_either_scope_reads_the_wall_status(client, scope, role):
    r = client.get(WALL, headers=_auth(_key(scope, roles=[role])))
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"tenant_id", "period", "pool", "user_dollar"}


def test_neither_scope_is_refused_and_both_are_named(client):
    r = client.get(WALL, headers=_auth(_key("usage:read-self")))
    assert r.status_code == 403
    assert "limits:read-self" in r.text and "limits:raise-self" in r.text


@pytest.mark.parametrize("method,path", OTHER_ROUTES)
def test_the_read_scope_reaches_no_other_limit_route(client, method, path):
    key = _key("limits:read-self", roles=["admin", "team_lead"])
    r = client.request(method, path, headers=_auth(key),
                       json=BODY if method == "POST" else None)
    assert r.status_code == 403, r.text


def test_the_read_scope_grants_only_itself(env):  # noqa: F811
    from mvp.deps import _authenticate_api_key

    assert "limits:read-self" in ALL_SCOPES
    key = _key("limits:read-self", roles=["admin"])
    assert effective_permissions(_authenticate_api_key(key)) == ["limits:read-self"]


def test_an_audienced_key_reads_the_wall_status_but_files_nothing(client):
    key = _key("limits:read-self", "limits:raise-self", audience="reports")
    assert client.get(WALL, headers=_auth(key)).status_code == 200
    r = client.post("/api/mvp/me/limit-raises", headers=_auth(key), json=BODY)
    assert r.status_code == 403, r.text
