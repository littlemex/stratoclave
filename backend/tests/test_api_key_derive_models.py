"""#424: a derived key may carry a `models` allow list.

Real `get_current_user` (bearer `sk-stratoclave-*`), real derive route, real
reservation pipeline. Only the provider clients are mocks. Every refusal also
asserts that nothing was reserved and nothing was sent upstream.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.models import ModelEntry
from tests.eligibility_fixtures import (
    FakeUser,
    ensure_tenant_and_membership,
    install_registry,
    patch_bedrock_converse,
    put_tenant_routing,
)

TENANT = "acme-424"
USER = "u-424"
DERIVE = "/api/mvp/me/api-keys/derive"


def _entry(name: str, *, provider="anthropic", wire="messages") -> ModelEntry:
    return ModelEntry(
        provider=provider,
        bedrock_model_id=f"us.{provider}.{name}",
        bedrock_region="us-east-1",
        aliases=(name, f"{name}-dated"),
        wire_protocol=wire,
        pricing_key="default",
        model_family=name,
        profile_scope="us",
        access="general",
        jurisdiction_bounded=True,
        jurisdiction="us",
    )


ENTRIES = (
    _entry("widget-a"),
    _entry("widget-b"),
    _entry("widget-c"),
    _entry("widget-r", provider="openai", wire="responses"),
    _entry("widget-s", provider="openai", wire="responses"),
)


@pytest.fixture
def env(dynamodb_mock, monkeypatch):
    for name, key, extra in (
        ("stratoclave-users", ("user_id", "sk"), "email"),
        ("stratoclave-api-keys", ("key_hash",), "user_id"),
    ):
        attrs = [*key, extra]
        try:
            dynamodb_mock.create_table(
                TableName=name,
                KeySchema=[
                    {"AttributeName": a, "KeyType": t}
                    for a, t in zip(key, ("HASH", "RANGE"))
                ],
                AttributeDefinitions=[
                    {"AttributeName": a, "AttributeType": "S"} for a in attrs
                ],
                GlobalSecondaryIndexes=[{
                    "IndexName": "email-index" if extra == "email" else "user-id-index",
                    "KeySchema": [{"AttributeName": extra, "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }],
                BillingMode="PAY_PER_REQUEST",
            )
        except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
            pass
    monkeypatch.setenv("STRATOCLAVE_CODEX_ENABLED", "true")
    install_registry(monkeypatch, ENTRIES)
    # The shipped role table, read from the file instead of a Permissions table.
    import mvp.authz as authz

    roles = json.loads(
        (Path(__file__).parents[1] / "permissions.json").read_text())["roles"]
    monkeypatch.setattr(
        authz, "_get_permissions_for_role", lambda r: roles[r]["permissions"])

    from dynamo import UsersRepository

    UsersRepository().put_user(
        user_id=USER, email="u@example.com", auth_provider="cognito",
        auth_provider_user_id=USER, org_id=TENANT, roles=["team_lead"],
    )
    ensure_tenant_and_membership(TENANT, USER)

    from mvp.admin_routing import router as routing_router
    from mvp.anthropic import router as anthropic_router
    from mvp.chat_completions import router as chat_router
    from mvp.deps import get_current_user
    from mvp.me import router as me_router
    from mvp.me_api_keys import router as keys_router
    from mvp.openai_responses import router as openai_router

    app = FastAPI()
    for r in (anthropic_router, chat_router, openai_router, me_router, keys_router):
        app.include_router(r)
    admin = FastAPI()
    admin.include_router(routing_router)
    admin.dependency_overrides[get_current_user] = lambda: FakeUser(
        user_id="admin-1", org_id=TENANT, roles=["admin"])

    reserved: list = []
    import mvp._pipeline as pipeline

    real_reserve = pipeline.reserve_credit

    def _spy(*args, **kwargs):
        reserved.append(kwargs.get("selected_model"))
        return real_reserve(*args, **kwargs)

    monkeypatch.setattr(pipeline, "reserve_credit", _spy)
    anthropic_mock = patch_bedrock_converse(monkeypatch)
    import mvp.chat_completions as chat_mod

    monkeypatch.setattr(chat_mod, "deployment_client", lambda: anthropic_mock)

    class Env:
        client = TestClient(app, raise_server_exceptions=False)
        admin_client = TestClient(admin)
        upstream = anthropic_mock

    Env.reserved = reserved
    return Env


def _root_key(derivations=3):
    from dynamo import ApiKeysRepository

    item, plain = ApiKeysRepository().create(
        user_id=USER, name="root",
        scopes=["messages:send", "responses:send", "apikeys:derive-self",
                "apikeys:read-self", "usage:read-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, derivations_remaining=derivations,
    )
    return item, plain


def _auth(plain):
    return {"Authorization": f"Bearer {plain}"}


def _derive(env, plain, *, depth=0, **body):
    return env.client.post(DERIVE, headers=_auth(plain), json={
        "expires_in_minutes": 30, "derivations_remaining": depth, **body})


def _child(env, *, models, depth=0, parent=None):
    # A grandchild must not outlive its parent.
    expiry = {"expires_in_minutes": 10} if parent else {}
    parent = parent or _root_key()[1]
    r = _derive(env, parent, depth=depth, models=models, **expiry)
    assert r.status_code == 201, r.text
    return r.json()["plaintext_key"]


def _messages(env, plain, model, headers=None):
    return env.client.post("/v1/messages", headers={**_auth(plain), **(headers or {})}, json={
        "model": model, "max_tokens": 40,
        "messages": [{"role": "user", "content": "hi"}]})


def _chat(env, plain, model):
    return env.client.post("/v1/chat/completions", headers=_auth(plain), json={
        "model": model, "max_tokens": 40,
        "messages": [{"role": "user", "content": "hi"}]})


def _assert_refused(env, resp):
    assert resp.status_code == 403, resp.text
    assert "model_not_allowed" in resp.text or "model_pin_not_allowed" in resp.text, resp.text
    assert env.reserved == []
    assert env.upstream.converse.call_count == 0


# ---- derive route -----------------------------------------------------------


def test_derive_stores_the_list_on_the_child(env):
    from dynamo import ApiKeysRepository, hash_api_key

    r = _derive(env, _root_key()[1], models=["widget-a-dated", "us.anthropic.widget-a"])
    assert r.status_code == 201, r.text
    assert r.json()["models"] == ["widget-a"]
    item = ApiKeysRepository().get_by_hash(hash_api_key(r.json()["plaintext_key"]))
    assert item["allowed_models"] == ["widget-a"]


def test_omitted_models_stores_nothing_and_changes_nothing(env):
    from dynamo import ApiKeysRepository, hash_api_key

    r = _derive(env, _root_key()[1])
    assert r.status_code == 201, r.text
    assert r.json()["models"] is None
    plain = r.json()["plaintext_key"]
    assert "allowed_models" not in ApiKeysRepository().get_by_hash(hash_api_key(plain))
    for model in ("widget-a", "widget-b"):
        resp = _messages(env, plain, model)
        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("models", [[], [""], ["no-such-model"]])
def test_derive_rejects_an_empty_or_unknown_list(env, models):
    r = _derive(env, _root_key()[1], models=models)
    assert r.status_code == 422, r.text


def test_grandchild_inherits_and_may_only_narrow(env):
    child = _child(env, models=["widget-a", "widget-b"], depth=2)

    inherited = _derive(env, child, depth=1, expires_in_minutes=10)
    assert inherited.status_code == 201, inherited.text
    assert inherited.json()["models"] == ["widget-a", "widget-b"]

    narrowed = _derive(
        env, child, depth=1, models=["widget-b-dated"], expires_in_minutes=10)
    assert narrowed.status_code == 201, narrowed.text
    assert narrowed.json()["models"] == ["widget-b"]

    for wider in (["widget-c"], ["widget-a", "widget-c"]):
        r = _derive(env, child, depth=1, models=wider, expires_in_minutes=10)
        assert r.status_code == 403, r.text

    _assert_refused(env, _messages(env, inherited.json()["plaintext_key"], "widget-c"))
    _assert_refused(env, _messages(env, narrowed.json()["plaintext_key"], "widget-a"))


@pytest.mark.parametrize("widening", [{}, {"models": ["widget-a", "widget-b"]}])
def test_a_replacement_may_not_be_wider_than_the_key_it_replaces(env, widening):
    _, root = _root_key()
    narrow = _derive(env, root, models=["widget-a"], ephemeral=True)
    assert narrow.status_code == 201, narrow.text
    target = narrow.json()["key_id"]

    r = _derive(env, root, ephemeral=True, replaces_key_id=target, **widening)
    assert r.status_code == 403, r.text

    ok = _derive(env, root, ephemeral=True, replaces_key_id=target, models=["widget-a"])
    assert ok.status_code == 201, ok.text


def test_the_limit_is_intersected_over_the_ancestor_chain_at_auth_time(env):
    """A descendant row that lost its list is still bound by its ancestor's."""
    from dynamo import ApiKeysRepository, hash_api_key

    child = _child(env, models=["widget-a"], depth=1)
    grandchild = _child(env, models=["widget-a"], parent=child)
    ApiKeysRepository()._table.update_item(
        Key={"key_hash": hash_api_key(grandchild)},
        UpdateExpression="REMOVE allowed_models",
    )
    _assert_refused(env, _messages(env, grandchild, "widget-b"))


@pytest.mark.parametrize("stored", [[], "widget-b", ["gone-from-registry"]])
def test_an_unreadable_stored_list_allows_nothing(env, stored):
    from dynamo import ApiKeysRepository, hash_api_key

    child = _child(env, models=["widget-a"])
    ApiKeysRepository()._table.update_item(
        Key={"key_hash": hash_api_key(child)},
        UpdateExpression="SET allowed_models = :m",
        ExpressionAttributeValues={":m": stored},
    )
    _assert_refused(env, _messages(env, child, "widget-b"))


def test_rotation_carries_the_limit(env):
    from dynamo import ApiKeysRepository

    repo = ApiKeysRepository()
    item, _ = repo.create(
        user_id=USER, name="r", scopes=["messages:send", "apikeys:refresh-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, rotation_ttl_days=30,
    )
    repo._table.update_item(
        Key={"key_hash": item["key_hash"]},
        UpdateExpression="SET allowed_models = :m",
        ExpressionAttributeValues={":m": ["widget-a"]},
    )
    _, new_item, plain = repo.rotate(item["key_hash"])
    assert new_item["allowed_models"] == ["widget-a"]
    _assert_refused(env, _messages(env, plain, "widget-b"))


def test_a_limited_key_cannot_mint_through_the_create_route(env):
    child = _child(env, models=["widget-a"])
    r = env.client.post("/api/mvp/me/api-keys", headers=_auth(child), json={})
    assert r.status_code == 403, r.text


# ---- inference routes -------------------------------------------------------


@pytest.mark.parametrize(
    "spelling", ["widget-a", "widget-a-dated", "us.anthropic.widget-a"])
def test_every_spelling_of_an_allowed_model_is_served(env, spelling):
    child = _child(env, models=["widget-a-dated"])
    resp = _messages(env, child, spelling)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("call", [_messages, _chat])
def test_passthrough_refuses_a_model_outside_the_list(env, call):
    child = _child(env, models=["widget-a"])
    _assert_refused(env, call(env, child, "widget-b"))


def test_streaming_refuses_a_model_outside_the_list(env):
    child = _child(env, models=["widget-a"])
    r = env.client.post("/v1/messages", headers=_auth(child), json={
        "model": "widget-b", "max_tokens": 40, "stream": True,
        "messages": [{"role": "user", "content": "hi"}]})
    _assert_refused(env, r)
    assert env.upstream.converse_stream.call_count == 0


def test_responses_route_refuses_a_model_outside_the_list(env):
    child = _child(env, models=["widget-r"])
    r = env.client.post("/openai/v1/responses", headers=_auth(child), json={
        "model": "widget-s", "input": "hi", "max_output_tokens": 40})
    _assert_refused(env, r)


def test_pin_outside_the_list_is_refused(env):
    child = _child(env, models=["widget-a"])
    _assert_refused(env, _messages(env, child, "widget-a", {"x-sc-model-pin": "widget-b"}))


def test_an_allowed_pin_does_not_excuse_a_disallowed_requested_model(env):
    child = _child(env, models=["widget-a"])
    _assert_refused(env, _messages(env, child, "widget-b", {"x-sc-model-pin": "widget-a"}))


def test_cascade_refuses_a_requested_model_the_chain_would_have_replaced(env):
    r = put_tenant_routing(env.admin_client, TENANT, chain=["widget-a"])
    assert r.status_code == 200, r.text
    child = _child(env, models=["widget-a"])
    _assert_refused(env, _messages(env, child, "widget-b"))


def test_cascade_never_falls_back_to_a_model_outside_the_list(env):
    r = put_tenant_routing(
        env.admin_client, TENANT, chain=["widget-a", "widget-b", "widget-c"],
        quotas={"widget-a": {"limit": 1}}, fallback_default="on")
    assert r.status_code == 200, r.text
    child = _child(env, models=["widget-a", "widget-c"])
    resp = _messages(env, child, "widget-a")
    assert resp.status_code == 200, resp.text
    assert "widget-b" not in env.reserved
    assert env.upstream.converse.call_args.kwargs["modelId"] == "us.anthropic.widget-c"


def test_cascade_with_every_allowed_model_exhausted_is_402_not_a_fallback(env):
    r = put_tenant_routing(
        env.admin_client, TENANT, chain=["widget-a", "widget-b"],
        quotas={"widget-a": {"limit": 1}}, fallback_default="on")
    assert r.status_code == 200, r.text
    child = _child(env, models=["widget-a"])
    resp = _messages(env, child, "widget-a")
    assert resp.status_code == 402, resp.text
    assert env.upstream.converse.call_count == 0


def test_probe_route_refuses_a_limited_key(env):
    """The probe calls a candidate that is in no registry, past the pipeline."""
    from fastapi import HTTPException

    from mvp import admin_discovery
    from mvp.deps import AuthenticatedUser

    actor = AuthenticatedUser(
        user_id=USER, email="u@example.com", org_id=TENANT, roles=["admin"],
        auth_kind="api_key", key_models=["widget-a"])
    with pytest.raises(HTTPException) as e:
        admin_discovery.probe_promotion_candidate(
            "some-profile", admin_discovery.ProbeRequest.model_construct(), actor=actor)
    assert e.value.status_code == 403


# ---- listings ---------------------------------------------------------------


def test_listings_omit_disallowed_models(env):
    child = _child(env, models=["widget-a", "widget-r"])
    ids = {m["id"] for m in env.client.get("/v1/models", headers=_auth(child)).json()["data"]}
    assert ids == {"widget-a", "widget-a-dated"}
    ids = {m["id"] for m in env.client.get(
        "/openai/v1/models", headers=_auth(child)).json()["data"]}
    assert ids == {"widget-r", "widget-r-dated"}
    rates = env.client.get("/api/mvp/me/rates", headers=_auth(child))
    assert rates.status_code == 200, rates.text
    listed = {m for row in rates.json()["rates"] for m in row["models"]}
    assert listed == {"widget-a", "widget-a-dated", "widget-r", "widget-r-dated"}


def test_a_replacement_is_allowed_with_a_since_removed_model_on_both_lists(env):
    """A model gone from the registry must not make identical lists look wider."""
    from dynamo import ApiKeysRepository

    _, root = _root_key()
    repo = ApiKeysRepository()
    old = _derive(env, root, models=["widget-a"], ephemeral=True)
    assert old.status_code == 201, old.text
    for row in repo._table.scan()["Items"]:
        repo._table.update_item(
            Key={"key_hash": row["key_hash"]},
            UpdateExpression="SET allowed_models = :m",
            ExpressionAttributeValues={":m": ["widget-a", "gone-model"]},
        )

    r = _derive(env, root, ephemeral=True, replaces_key_id=old.json()["key_id"])
    assert r.status_code == 201, r.text
