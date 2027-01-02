"""#524: what `/v1/embeddings` reserves, charges and releases."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import logging
import threading
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest

from tests.eligibility_fixtures import put_tenant_routing, put_user_routing
from tests.embeddings_fixtures import (  # noqa: F401 — `env` is a fixture
    INVALID,
    MODEL,
    SERVER_ERROR,
    TENANT,
    THROTTLED,
    TIMEOUT,
    URL,
    USER,
    credit_used,
    env,
    ok,
    pool,
    price,
    seed_pool,
    usage_rows,
)


def _bound(text):
    from mvp.embedding_providers import input_token_bound
    from mvp.models import resolve_model

    return input_token_bound(text, resolve_model(MODEL).embedding)


def _row():
    (row,) = usage_rows()
    return row


def _charged(env, tokens, *, flagged=None):
    row = _row()
    assert (int(row["input_tokens"]), int(row["output_tokens"])) == (tokens, 0)
    assert int(row["cost_microusd"]) == price(tokens)
    assert row.get("metering_fault") == flagged
    assert credit_used() == tokens
    assert pool() == (0, price(tokens))


# ---- the reservation bound --------------------------------------------------


@pytest.mark.parametrize("text", [
    "a", " ", "ﷺ" * 20, "ΐ" * 20, "é" * 20, "ﬃ" * 20, "ß" * 20, "ｱ" * 20,
    "𝅘𝅥𝅮" * 20, "Å" * 20,
])
def test_the_bound_covers_every_normalised_spelling(text):
    """Computed here, not through the code under test: whichever of these forms a
    tokenizer reads, one byte per token stays below the bound. That Titan spends no
    more than that plus the overhead is a live check (see the PR)."""
    forms = [text, text.casefold()] + [
        unicodedata.normalize(f, text) for f in ("NFC", "NFD", "NFKC", "NFKD")]
    longest = max(len(f.encode()) for f in forms)
    assert _bound(text) >= longest + 8


def test_the_bound_is_not_capped_at_the_model_limit():
    assert _bound("a" * 40_000) >= 40_000


# ---- settle -----------------------------------------------------------------


def test_reported_tokens_are_charged_and_the_rest_released(env):
    seed_pool()
    r = env.post(["a" * 1000, "b" * 3000])
    assert r.status_code == 200, r.text
    _charged(env, 4000)


def test_a_rate_change_after_the_reserve_does_not_change_the_charge(env, monkeypatch):
    import dataclasses

    from mvp import pricing

    seed_pool()

    def answer(text, body):
        pricing._cache._rates["titan-embed-v2"] = dataclasses.replace(
            pricing._cache._rates["titan-embed-v2"], input_per_mtok_microusd=10**9)
        return ok(tokens=1000)

    env.bedrock.answer = answer
    assert env.post("a" * 2000).status_code == 200
    assert pool() == (0, price(1000))


@pytest.mark.parametrize("missing", ["all", "one"])
def test_no_usage_reported_charges_the_bound_and_flags(env, missing):
    seed_pool()
    texts = ["a" * 5000, "b" * 5000]
    env.bedrock.answer = lambda t, b: ok(
        tokens=None if missing == "all" or t[0] == "a" else 7)
    r = env.post(texts)
    assert r.status_code == 200, r.text
    tokens = (_bound(texts[0]) + _bound(texts[1]) if missing == "all"
              else _bound(texts[0]) + 7)
    _charged(env, tokens, flagged="embeddings_usage_not_reported")
    assert r.json()["usage"]["prompt_tokens"] == tokens


def test_a_full_bound_charge_matches_the_reservation(env, monkeypatch):
    import mvp._pipeline as pipeline

    reserved = []
    real = pipeline.reserve_credit

    def spy(*args, **kwargs):
        context = real(*args, **kwargs)
        reserved.append(context.pool_reserved_microusd)
        return context

    monkeypatch.setattr(pipeline, "reserve_credit", spy)
    seed_pool()
    env.bedrock.answer = lambda t, b: ok(tokens=None)
    assert env.post(["x" * 7777] * 5).status_code == 200
    assert 0 <= reserved[0] - pool()[1] <= 2


def test_more_tokens_than_the_bound_are_charged_as_reported(env):
    seed_pool()
    env.bedrock.answer = lambda t, b: ok(tokens=10_000)
    assert env.post("a").status_code == 200
    assert pool() == (0, price(10_000))


def test_an_unparseable_success_is_charged_as_unreported(env):
    seed_pool()
    env.bedrock.answer = lambda t, b: (200, {}, b"<not json>")
    r = env.post("a" * 5000)
    assert r.status_code == 502, r.text
    assert r.headers["x-should-retry"] == "false"
    _charged(env, _bound("a" * 5000), flagged="embeddings_usage_not_reported")


# ---- partial failure --------------------------------------------------------


def _one_at_a_time(monkeypatch):
    import mvp.embeddings as emb

    monkeypatch.setattr(emb, "REQUEST_CONCURRENCY", 1)


def _five(env, third):
    texts = [c * 1000 for c in "abcde"]
    env.bedrock.answer = lambda t, b: third if t[0] == "c" else ok(tokens=100)
    return texts, env.post(texts)


def test_a_rejected_call_fails_the_request_and_charges_the_completed(env, monkeypatch):
    _one_at_a_time(monkeypatch)
    seed_pool()
    texts, r = _five(env, INVALID)
    assert r.status_code == 400, r.text
    assert "data" not in r.json() and "2" in r.json()["error"]["message"]
    assert "SECRET-PROVIDER-TEXT" not in r.text
    assert r.headers["x-should-retry"] == "false"
    assert env.bedrock.texts() == texts[:3]
    _charged(env, 200)


@pytest.mark.parametrize("fault", [TIMEOUT, SERVER_ERROR], ids=["timeout", "500"])
def test_an_unknown_outcome_charges_its_bound_and_releases_the_rest(env, monkeypatch, fault):
    _one_at_a_time(monkeypatch)
    seed_pool()
    texts, r = _five(env, fault)
    assert r.status_code == (504 if fault == TIMEOUT else 502), r.text
    assert r.headers["x-should-retry"] == "false"
    assert len(env.bedrock.calls) == 3  # one attempt: never retried
    _charged(env, 200 + _bound(texts[2]), flagged="embeddings_call_outcome_unknown")


def test_with_unobserved_holds_off_an_unknown_call_is_not_charged(env, monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "false")
    _one_at_a_time(monkeypatch)
    seed_pool()
    _, r = _five(env, TIMEOUT)
    assert r.status_code == 504
    _charged(env, 200)


def test_every_sent_call_unknown_charges_only_the_sent(env, monkeypatch):
    _one_at_a_time(monkeypatch)
    seed_pool()
    env.bedrock.answer = lambda t, b: TIMEOUT
    r = env.post(["a" * 1000, "b" * 1000, "c" * 1000])
    assert r.status_code == 504
    assert r.headers["x-should-retry"] == "false"
    _charged(env, _bound("a" * 1000), flagged="embeddings_call_outcome_unknown")


@pytest.mark.parametrize("fault,status", [(INVALID, 400), (THROTTLED, 429)])
def test_a_request_proven_free_releases_everything(env, fault, status):
    seed_pool()
    env.bedrock.answer = lambda t, b: fault
    r = env.post(["a", "b"])
    assert r.status_code == status, r.text
    assert "x-should-retry" not in r.headers
    assert credit_used() == 0 and pool() == (0, 0)


def test_a_throttled_call_is_retried_on_the_same_model(env):
    seed_pool()
    left = [2]

    def answer(text, body):
        if left[0]:
            left[0] -= 1
            return THROTTLED
        return ok(tokens=9)

    env.bedrock.answer = answer
    assert env.post("a" * 100).status_code == 200
    assert len(env.bedrock.calls) == 3
    assert len({c["url"] for c in env.bedrock.calls}) == 1
    _charged(env, 9)


def test_the_throttle_retry_is_bounded(env):
    env.bedrock.answer = lambda t, b: THROTTLED
    assert env.post("a").status_code == 429
    assert len(env.bedrock.calls) == 3


def test_nothing_is_submitted_past_the_time_budget(env, monkeypatch):
    import mvp.embeddings as emb

    _one_at_a_time(monkeypatch)
    seed_pool()
    now = [0.0]
    monkeypatch.setattr(emb, "_clock", lambda: now[0])

    def answer(text, body):
        now[0] += 40
        return ok(tokens=5)

    env.bedrock.answer = answer
    r = env.post(["a", "b", "c", "d"])
    assert r.status_code == 504, r.text
    assert len(env.bedrock.calls) == 2
    assert r.headers["x-should-retry"] == "false"
    _charged(env, 10)


def test_the_request_window_bounds_concurrency(env, monkeypatch):
    import time

    import mvp.embeddings as emb

    monkeypatch.setattr(emb, "REQUEST_CONCURRENCY", 3)

    def answer(text, body):
        time.sleep(0.05)
        return ok(tokens=1)

    env.bedrock.answer = answer
    assert env.post(["x"] * 12).status_code == 200
    assert env.bedrock.peak == 3


@pytest.mark.parametrize("scope", ["tenant", "process"])
def test_a_busy_gateway_refuses_before_reserving(env, monkeypatch, scope):
    import mvp.embeddings as emb

    slots = emb._Slots(process=1 if scope == "process" else 8,
                       tenant=1 if scope == "tenant" else 2)
    monkeypatch.setattr(emb, "_slots", slots)
    assert slots.acquire(TENANT if scope == "tenant" else "someone-else")
    r = env.post("a")
    assert r.status_code == 429, r.text
    assert env.bedrock.calls == [] and credit_used() == 0
    slots.release(TENANT if scope == "tenant" else "someone-else")
    for _ in range(3):  # and every request gives its slot back
        assert env.post("a").status_code == 200
    env.bedrock.answer = lambda t, b: INVALID
    for _ in range(3):
        assert env.post("a").status_code == 400


# ---- faults after the first dispatch ----------------------------------------


@pytest.mark.parametrize("target", [
    "mvp.embeddings.settle_reservation_and_log",
    "dynamo.usage_logs.UsageLogsRepository.record",
    "mvp.embeddings._render",
])
def test_a_fault_after_dispatch_forbids_a_retry(env, monkeypatch, target):
    def boom(*args, **kwargs):
        raise RuntimeError("injected")

    seed_pool()
    monkeypatch.setattr(target, boom)
    r = env.post("a")
    assert r.status_code >= 500 or r.status_code == 200, r.text
    if r.status_code != 200:  # a swallowed log write still answers
        assert r.headers["x-should-retry"] == "false"
        assert r.json()["error"]["message"]
    if "record" not in target:
        assert r.status_code == 500


# ---- over budget ------------------------------------------------------------


def _refused_402(env, r):
    assert r.status_code == 402, r.text
    assert r.json()["error"]["message"]
    assert env.bedrock.calls == []
    assert "x-should-retry" not in r.headers
    assert credit_used() == 0


def test_over_the_token_quota(dynamodb_mock, monkeypatch):
    from tests.embeddings_fixtures import build_env

    env = build_env(monkeypatch, total_credit=5)
    _refused_402(env, env.post("a" * 100))


def test_over_the_pool(env):
    seed_pool(1)
    _refused_402(env, env.post("a" * 1000))
    assert pool() == (0, 0)


def test_over_the_model_quota_with_no_fallback(env):
    assert put_admin(env, chain=None, allowlist=[MODEL, "claude-opus-5"],
                     quotas={MODEL: {"limit": 1}}).status_code == 200
    r = env.post("a" * 1000)
    _refused_402(env, r)
    assert "model_quota_exhausted" in r.text and "fallback_disabled" in r.text


def test_over_the_user_dollar_ceiling(env, monkeypatch):
    from dynamo.tenants import TenantsRepository

    monkeypatch.setattr(TenantsRepository, "seal_user_dollar_base", lambda self, t, p: 1)
    _refused_402(env, env.post("a" * 1000))


def _api_key(env, **kwargs):
    from dynamo import ApiKeysRepository
    from mvp.deps import get_current_user

    import main

    main.app.dependency_overrides.pop(get_current_user)
    item, plain = ApiKeysRepository().create(
        user_id=USER, name="k",
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, **{"scopes": ["messages:send"], **kwargs})
    return {"Authorization": f"Bearer {plain}"}


@pytest.fixture
def key_env(env, dynamodb_mock):
    from dynamo import UsersRepository

    for name, key, extra, index in (
        ("stratoclave-users", ("user_id", "sk"), "email", "email-index"),
        ("stratoclave-api-keys", ("key_hash",), "user_id", "user-id-index"),
    ):
        try:
            dynamodb_mock.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": a, "KeyType": t}
                           for a, t in zip(key, ("HASH", "RANGE"))],
                AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"}
                                      for a in (*key, extra)],
                GlobalSecondaryIndexes=[{
                    "IndexName": index,
                    "KeySchema": [{"AttributeName": extra, "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"}}],
                BillingMode="PAY_PER_REQUEST")
        except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
            pass
    UsersRepository().put_user(
        user_id=USER, email="u@example.com", auth_provider="cognito",
        auth_provider_user_id=USER, org_id=TENANT, roles=["team_lead"])
    return env


def test_over_the_key_budget(key_env):
    headers = _api_key(key_env, budget_microusd=1)
    _refused_402(key_env, key_env.post("a" * 1000, headers=headers))


def test_a_key_within_its_budget_is_charged_what_it_cost(key_env):
    from mvp.routing import key_budget as kb

    headers = _api_key(key_env, budget_microusd=10**9)
    assert key_env.post("a" * 9000, headers=headers).status_code == 200
    from dynamo import ApiKeysRepository, hash_api_key

    item = ApiKeysRepository().get_by_hash(hash_api_key(headers["Authorization"][7:]))
    row = kb.table().get_item(Key=kb.key(item["budget_id"]))["Item"]
    assert int(row["used"]) == price(9000)


def test_a_key_that_may_not_use_the_model_or_the_route(key_env):
    root = _api_key(key_env, scopes=["messages:send", "apikeys:derive-self"],
                    derivations_remaining=1)
    child = key_env.client.post(
        "/api/mvp/me/api-keys/derive", headers=root,
        json={"expires_in_minutes": 30, "derivations_remaining": 0,
              "models": ["claude-opus-5"]})
    assert child.status_code == 201, child.text
    limited = {"Authorization": f"Bearer {child.json()['plaintext_key']}"}
    from dynamo import ApiKeysRepository

    _, plain = ApiKeysRepository().create(
        user_id=USER, name="read-only", scopes=["usage:read-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        created_by=USER)
    for headers in (limited, {"Authorization": f"Bearer {plain}"}):
        r = key_env.post("a", headers=headers)
        assert r.status_code == 403, r.text
    assert key_env.bedrock.calls == [] and credit_used() == 0


# ---- policy -----------------------------------------------------------------


def put_admin(env, *, user=False, **body):
    """Write a routing config through the real admin route, as an admin."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mvp.admin_routing import router
    from mvp.deps import get_current_user
    from mvp.routing.config import reset_for_test
    from tests.eligibility_fixtures import FakeUser

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: FakeUser(
        user_id="admin-1", org_id=TENANT, roles=["admin"])
    client = TestClient(app)
    body = {k: v for k, v in body.items() if v is not None}
    if user:
        r = put_user_routing(client, TENANT, USER, **body)
    else:
        r = put_tenant_routing(client, TENANT, **body)
    reset_for_test()
    return r


def test_the_tenant_allowlist_applies(env):
    assert put_admin(env, allowlist=["claude-opus-5"]).status_code == 200
    r = env.post("a")
    assert r.status_code == 403, r.text
    assert env.bedrock.calls == [] and credit_used() == 0


def test_a_user_with_their_own_chain_can_still_embed(env):
    assert put_admin(env, allowlist=[MODEL, "claude-opus-5"],
                     chain=["claude-opus-5"]).status_code == 200
    assert put_admin(env, user=True, chain=["claude-opus-5"]).status_code == 200
    r = env.post("a")
    assert r.status_code == 200, r.text


def test_the_profile_scope_restriction_applies(env):
    assert put_admin(env, profile_scopes=["eu"]).status_code == 200
    r = env.post("a")
    assert r.status_code == 403, r.text
    assert env.bedrock.calls == []


def test_an_entitlement_is_required_when_the_entry_says_so(env, monkeypatch):
    import dataclasses

    from mvp.models import resolve_model
    from tests.eligibility_fixtures import install_registry

    gated = dataclasses.replace(
        resolve_model(MODEL), bedrock_model_id="vendor.gated-embed",
        aliases=("gated-embed",), model_family="gated-embed",
        access="entitlement_required")
    install_registry(monkeypatch, (gated,))
    r = env.post("a", model="gated-embed")
    assert r.status_code == 403, r.text
    assert env.bedrock.calls == []


# ---- pricing ----------------------------------------------------------------


def _own_price_document(monkeypatch, tmp_path, rows):
    import json

    from mvp import price_sources, pricing

    base = json.loads(open(price_sources.pricing_path()).read())
    base["rates"].pop("titan-embed-v2")
    base["rates"].update(rows)
    path = tmp_path / "pricing.json"
    path.write_text(json.dumps(base))
    monkeypatch.setenv("STRATOCLAVE_PRICING_PATH", str(path))
    price_sources.reset_registry_for_tests()
    pricing.reset_cache()


@pytest.fixture
def _restore_price_source():
    yield
    import os

    from mvp import price_sources, pricing

    os.environ.pop("STRATOCLAVE_PRICING_PATH", None)
    price_sources.reset_registry_for_tests()
    pricing.reset_cache()


def test_an_own_price_table_without_the_row_starts_and_refuses_the_request(
        env, monkeypatch, tmp_path, _restore_price_source):
    from mvp import price_sources

    _own_price_document(monkeypatch, tmp_path, {})
    assert price_sources.validate_configuration() == "json"
    r = env.post("a")
    assert r.status_code == 503, r.text
    assert env.bedrock.calls == [] and credit_used() == 0


def test_an_own_price_table_with_the_row_serves(
        env, monkeypatch, tmp_path, _restore_price_source):
    _own_price_document(monkeypatch, tmp_path, {"titan-embed-v2": {
        "input_per_mtok_microusd": 30000, "output_per_mtok_microusd": 0,
        "cache_read_per_mtok_microusd": 0, "cache_write_per_mtok_microusd": 0}})
    assert env.post("a").status_code == 200


# ---- content ----------------------------------------------------------------


def test_nothing_stored_or_logged_holds_content(env, caplog, capsys):
    from dynamo.client import get_dynamodb_resource

    caplog.set_level(logging.DEBUG, logger="mvp")
    seed_pool()
    canary = "CANARY-7f3a-CONTENT"
    env.bedrock.answer = lambda t, b: ok(tokens=5, value=0.123456789)
    assert env.post([canary]).status_code == 200
    env.bedrock.answer = lambda t, b: INVALID
    assert env.post([canary]).status_code == 400
    env.bedrock.answer = lambda t, b: TIMEOUT
    assert env.post([canary]).status_code == 504
    db = get_dynamodb_resource()
    stored = "".join(str(t.scan()["Items"]) for t in db.tables.all())
    out = capsys.readouterr()
    for haystack in (stored, caplog.text, out.out, out.err):
        assert canary not in haystack and "0.123456789" not in haystack


def test_the_hold_carries_the_size_and_hash(env, monkeypatch):
    from dynamo.tenant_budgets import TenantBudgetsRepository

    seen = []
    real = TenantBudgetsRepository.hold_put_txn_item

    def spy(self, **kwargs):
        seen.append(kwargs)
        return real(self, **kwargs)

    monkeypatch.setattr(TenantBudgetsRepository, "hold_put_txn_item", spy)
    seed_pool()
    assert env.post(["abc", "defg"]).status_code == 200
    (hold,) = seen
    assert hold["payload_bytes"] == 7 and len(hold["payload_hash"]) == 64
