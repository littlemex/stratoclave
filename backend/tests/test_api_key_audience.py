# ruff: noqa: F811 -- `env` is an imported fixture, named again as a parameter.
"""An API key may carry an `audience`: the name of the service it is for.

Such a key says who its holder is and reads what its scopes allow. It cannot
spend, whatever its scopes, and neither deriving, replacing nor rotating it
drops or changes the audience.

Real `get_current_user` (bearer `sk-stratoclave-*`) and real routes, except where
a signed-in person is needed. Only the provider clients are mocks.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.authz import ALL_SCOPES, user_has_permission
from mvp.deps import AuthenticatedUser, get_current_user
from tests.test_api_key_derive_models import (  # noqa: F401 (env is a fixture)
    TENANT, USER, _auth, _chat, _derive, _messages, env,
)
from tests.test_write_routes_need_write_permission import READ_ACTIONS

KEYS = "/api/mvp/me/api-keys"
AUDIENCE = "https://reports.example.com"
SCOPES = ["messages:send", "responses:send", "billing:write", "billing:read",
          "usage:read-self", "apikeys:derive-self", "apikeys:read-self"]
SELF_SERVICE = {"apikeys:derive-self", "apikeys:refresh-self", "apikeys:revoke-self"}


def _in_30_days():
    return (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()


def _root(audience=None, *, scopes=SCOPES, **kw):
    from dynamo import ApiKeysRepository

    extra = {} if audience is None else {"audience": audience}
    kw.setdefault("derivations_remaining", 3)
    return ApiKeysRepository().create(
        user_id=USER, name="root", scopes=scopes, expires_at=_in_30_days(),
        created_by=USER, **extra, **kw)


def _row(plain):
    from dynamo import ApiKeysRepository, hash_api_key

    return ApiKeysRepository().get_by_hash(hash_api_key(plain))


def _set(plain, expression, values=None):
    from dynamo import ApiKeysRepository, hash_api_key

    kwargs = {"ExpressionAttributeValues": values} if values else {}
    ApiKeysRepository()._table.update_item(
        Key={"key_hash": hash_api_key(plain)}, UpdateExpression=expression, **kwargs)


def _me(env, plain):
    r = env.client.get("/api/mvp/me", headers=_auth(plain))
    assert r.status_code == 200, r.text
    return r.json()


def _responses(env, plain, _model=None):
    return env.client.post("/openai/v1/responses", headers=_auth(plain), json={
        "model": "widget-r", "max_output_tokens": 40, "input": "hi"})


def _assert_cannot_spend(env, plain):
    for call in (_messages, _chat, _responses):
        r = call(env, plain, "widget-a")
        assert r.status_code == 403, (call.__name__, r.text)
    assert env.reserved == []
    assert env.upstream.converse.call_count == 0


@pytest.fixture
def session_client(env):
    """The key routes as a signed-in person reaches them."""
    from mvp.admin_api_keys import router as admin_router
    from mvp.me import router as me_router
    from mvp.me_api_keys import router as keys_router

    app = FastAPI()
    for r in (keys_router, admin_router, me_router):
        app.include_router(r)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=USER, email="u@example.com", org_id=TENANT, roles=["admin"])
    return TestClient(app, raise_server_exceptions=False)


# ---- creating ---------------------------------------------------------------


@pytest.mark.parametrize("path", [KEYS, f"/api/mvp/admin/users/{USER}/api-keys"])
def test_a_key_is_created_with_an_audience(env, session_client, path):
    r = session_client.post(path, json={
        "scopes": ["usage:read-self"], "audience": AUDIENCE})
    assert r.status_code == 201, r.text
    assert r.json()["audience"] == AUDIENCE
    assert _me(env, r.json()["plaintext_key"])["audience"] == AUDIENCE
    listed = session_client.get(KEYS).json()["keys"]
    assert [k["audience"] for k in listed] == [AUDIENCE]


@pytest.mark.parametrize("path", [KEYS, f"/api/mvp/admin/users/{USER}/api-keys"])
@pytest.mark.parametrize("bad", ["", " ", "a b", "a\n", "x" * 129, "é", 7, ["a"]])
def test_a_malformed_audience_is_refused(env, session_client, path, bad):
    r = session_client.post(path, json={"audience": bad})
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("path", [KEYS, f"/api/mvp/admin/users/{USER}/api-keys"])
def test_no_audience_stores_nothing_and_changes_nothing(env, session_client, path):
    r = session_client.post(path, json={"scopes": ["messages:send"]})
    assert r.status_code == 201, r.text
    assert r.json()["audience"] is None
    plain = r.json()["plaintext_key"]
    assert "audience" not in _row(plain)
    assert _me(env, plain)["audience"] is None
    assert _messages(env, plain, "widget-a").status_code == 200


def test_a_session_has_no_audience(session_client):
    r = session_client.get("/api/mvp/me")
    assert r.status_code == 200, r.text
    assert "audience" in r.json() and r.json()["audience"] is None


# ---- spending ---------------------------------------------------------------


@pytest.mark.parametrize("scope", ALL_SCOPES)
def test_an_audienced_key_gets_reads_and_its_own_upkeep_only(scope, monkeypatch):
    monkeypatch.setattr("mvp.authz.has_permission", lambda roles, permission: True)

    def key(audience, scopes):
        return AuthenticatedUser(
            user_id="u", email="a@example.com", org_id="o", roles=["admin"],
            auth_kind="api_key", key_scopes=scopes, key_audience=audience)

    allowed = scope.split(":", 1)[1] in READ_ACTIONS or scope in SELF_SERVICE
    wildcard = scope.split(":", 1)[0] + ":*"
    # An empty stored value is still a stored value.
    for audience in (AUDIENCE, ""):
        assert user_has_permission(key(audience, [scope]), scope) is allowed
        assert user_has_permission(key(audience, [wildcard]), scope) is allowed
    assert user_has_permission(key(None, [scope]), scope) is True


def test_an_audienced_key_reads_but_calls_no_model(env):
    _, plain = _root(AUDIENCE)
    _assert_cannot_spend(env, plain)
    assert env.client.get(f"{KEYS}", headers=_auth(plain)).status_code == 200
    permissions = env.client.get(
        "/api/mvp/me/permissions", headers=_auth(plain)).json()["permissions"]
    assert set(permissions) == {
        "billing:read", "usage:read-self", "apikeys:derive-self", "apikeys:read-self"}


def test_an_audienced_key_cannot_hold_money_through_billing(env):
    from mvp.billing_authorize import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    body = {"amount_microusd": 1000, "idempotency_key": "k-1"}
    _, plain = _root(AUDIENCE)
    for path in ("authorize", "authorizations/auth_x/capture", "authorizations/auth_x/void"):
        r = client.post(f"/api/mvp/billing/{path}", headers=_auth(plain), json=body)
        assert r.status_code == 403, (path, r.text)
        assert "billing:write" in r.text


# ---- deriving, replacing, rotating ------------------------------------------


@pytest.mark.parametrize("asked", [{}, {"audience": None}, {"audience": AUDIENCE}])
def test_a_child_keeps_the_audience(env, asked):
    _, plain = _root(AUDIENCE)
    child = _derive(env, plain, depth=1, scopes=["messages:send", "apikeys:derive-self"], **asked)
    assert child.status_code == 201, child.text
    assert child.json()["audience"] == AUDIENCE
    grandchild = _derive(env, child.json()["plaintext_key"], expires_in_minutes=10)
    assert grandchild.json()["audience"] == AUDIENCE
    for key in (child, grandchild):
        plain = key.json()["plaintext_key"]
        assert _row(plain)["audience"] == AUDIENCE
        _assert_cannot_spend(env, plain)


@pytest.mark.parametrize("asked", ["other", AUDIENCE.upper()])
def test_a_child_cannot_change_the_audience(env, asked):
    _, plain = _root(AUDIENCE)
    r = _derive(env, plain, audience=asked)
    assert r.status_code == 403, r.text


def test_a_child_cannot_blank_the_audience(env):
    _, plain = _root(AUDIENCE)
    assert _derive(env, plain, audience="").status_code == 422


def test_a_key_without_an_audience_may_give_one_to_its_child(env):
    _, plain = _root()
    child = _derive(env, plain, audience=AUDIENCE)
    assert child.status_code == 201, child.text
    assert _me(env, child.json()["plaintext_key"])["audience"] == AUDIENCE
    _assert_cannot_spend(env, child.json()["plaintext_key"])
    assert _me(env, plain)["audience"] is None
    plainer = _derive(env, plain)
    assert plainer.json()["audience"] is None
    assert "audience" not in _row(plainer.json()["plaintext_key"])


def test_a_replacement_keeps_the_replaced_keys_audience(env):
    _, plain = _root()
    target = _derive(env, plain, ephemeral=True, audience=AUDIENCE).json()["key_id"]

    other = _derive(env, plain, ephemeral=True, replaces_key_id=target, audience="other")
    assert other.status_code == 403, other.text

    r = _derive(env, plain, ephemeral=True, replaces_key_id=target)
    assert r.status_code == 201, r.text
    assert r.json()["audience"] == AUDIENCE
    _assert_cannot_spend(env, r.json()["plaintext_key"])


def test_the_repository_refuses_a_changed_audience(env):
    from dynamo import ApiKeysRepository

    item, _ = _root(AUDIENCE)
    kw = dict(parent_key_hash=item["key_hash"], scopes=["usage:read-self"],
              expires_at=_in_30_days(), derivations_remaining=0)
    with pytest.raises(ValueError):
        ApiKeysRepository().derive(audience="other", **kw)
    child, _ = ApiKeysRepository().derive(**kw)
    assert child["audience"] == AUDIENCE


def test_rotation_keeps_the_audience(env):
    _, plain = _root(
        AUDIENCE, scopes=["messages:send", "apikeys:refresh-self"], rotation_ttl_days=30)
    for _ in range(2):
        r = env.client.post(f"{KEYS}/refresh", headers=_auth(plain), json={})
        assert r.status_code == 200, r.text
        assert r.json()["audience"] == AUDIENCE
        plain = r.json()["plaintext_key"]
        assert _me(env, plain)["audience"] == AUDIENCE
        _assert_cannot_spend(env, plain)


def test_an_audienced_key_cannot_mint_through_the_create_routes(env):
    _, plain = _root(AUDIENCE, scopes=["apikeys:create-self", "apikeys:create"])
    r = env.client.post(KEYS, headers=_auth(plain), json={})
    assert r.status_code == 403, r.text


# ---- the stored row ---------------------------------------------------------


def test_a_child_row_that_lost_its_audience_is_bound_by_its_parent(env):
    _, plain = _root(AUDIENCE)
    child = _derive(env, plain, depth=1).json()["plaintext_key"]
    _set(child, "REMOVE audience")
    assert _me(env, child)["audience"] == AUDIENCE
    _assert_cannot_spend(env, child)
    grandchild = _derive(env, child, expires_in_minutes=10)
    assert grandchild.json()["audience"] == AUDIENCE


def test_a_chain_naming_two_audiences_authenticates_nobody(env):
    _, plain = _root(AUDIENCE)
    child = _derive(env, plain).json()["plaintext_key"]
    _set(child, "SET audience = :a", {":a": "other"})
    assert env.client.get("/api/mvp/me", headers=_auth(child)).status_code == 401
