"""#347 / #424: `budget_microusd` on a key, through the real routes."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from mvp.routing import key_budget as kb
from tests.test_api_key_derive_models import (  # noqa: F401 — `env` is a fixture
    USER,
    _auth,
    _derive,
    _messages,
    _root_key,
    env,  # noqa: F811 — pytest passes it in by parameter name
)

KEYS = "/api/mvp/me/api-keys"
BIG = 10**9


def _item(plain):
    from dynamo import ApiKeysRepository, hash_api_key

    return ApiKeysRepository().get_by_hash(hash_api_key(plain))


def _used(plain):
    row = kb.table().get_item(
        Key=kb.key(_item(plain)["budget_id"]), ConsistentRead=True)["Item"]
    assert row["remaining"] + row["used"] == row["limit_microusd"]
    return int(row["used"])


def _capped_root(budget, derivations=3):
    """A root key with a cap, made the way the route makes one."""
    from dynamo import ApiKeysRepository

    item, plain = ApiKeysRepository().create(
        user_id=USER, name="capped",
        scopes=["messages:send", "apikeys:derive-self", "apikeys:read-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, derivations_remaining=derivations, budget_microusd=budget,
    )
    return item, plain


def _refused(env, resp):
    assert resp.status_code == 402, resp.text
    assert "key_budget_exhausted" in resp.text
    assert env.upstream.converse.call_count == 0


@pytest.mark.parametrize("budget", [0, 1])
def test_a_request_past_the_cap_is_refused_before_the_provider(env, budget):
    _refused(env, _messages(env, _capped_root(budget)[1], "widget-a"))


def test_a_request_within_the_cap_is_charged_what_it_cost(env):
    plain = _capped_root(BIG)[1]
    assert _messages(env, plain, "widget-a").status_code == 200
    first = _used(plain)
    assert 0 < first < 10_000  # the actual usage, not the reservation
    assert _messages(env, plain, "widget-a").status_code == 200
    assert _used(plain) == 2 * first


def test_the_create_route_takes_a_budget(env, monkeypatch):
    from mvp.deps import get_current_user
    from tests.eligibility_fixtures import FakeUser

    env.client.app.dependency_overrides[get_current_user] = lambda: FakeUser(
        user_id=USER, org_id="acme-424", roles=["team_lead"])
    r = env.client.post(KEYS, json={"scopes": ["messages:send"], "budget_microusd": 7})
    assert r.status_code == 201, r.text
    assert r.json()["budget_microusd"] == 7
    assert kb.read_limit_microusd(_item(r.json()["plaintext_key"])["budget_id"]) == 7
    bad = env.client.post(KEYS, json={"scopes": ["messages:send"], "budget_microusd": -1})
    assert bad.status_code == 422


def test_a_derived_key_gets_its_own_cap(env):
    r = _derive(env, _root_key()[1], budget_microusd=1)
    assert r.status_code == 201, r.text
    assert r.json()["budget_microusd"] == 1
    _refused(env, _messages(env, r.json()["plaintext_key"], "widget-a"))


def test_a_child_cannot_ask_for_more_than_its_parents_cap(env):
    _, root = _capped_root(1000)
    assert _derive(env, root, budget_microusd=1001).status_code == 422
    assert _derive(env, root, budget_microusd=1000).status_code == 201


def test_children_spend_their_parents_cap_too(env):
    _, root = _capped_root(BIG)
    plain_child = _derive(env, root).json()["plaintext_key"]
    sub_capped = _derive(env, root, budget_microusd=BIG // 2).json()["plaintext_key"]

    assert _messages(env, plain_child, "widget-a").status_code == 200
    one = _used(root)
    assert one > 0
    assert _messages(env, sub_capped, "widget-a").status_code == 200
    assert _used(root) == 2 * one
    assert _used(sub_capped) == one


def test_a_spent_parent_stops_every_child(env):
    item, root = _capped_root(BIG)
    child = _derive(env, root, budget_microusd=BIG).json()["plaintext_key"]
    kb.table().update_item(
        Key=kb.key(item["budget_id"]),
        UpdateExpression="SET remaining = :z, used = limit_microusd",
        ExpressionAttributeValues={":z": 0},
    )
    _refused(env, _messages(env, child, "widget-a"))


def test_a_replacement_keeps_the_counter_of_the_key_it_replaces(env):
    _, root = _root_key()
    old = _derive(env, root, budget_microusd=BIG, ephemeral=True).json()
    assert _messages(env, old["plaintext_key"], "widget-a").status_code == 200
    spent = _used(old["plaintext_key"])

    fresh = _derive(env, root, ephemeral=True, replaces_key_id=old["key_id"],
                    budget_microusd=BIG)
    assert fresh.status_code == 422, fresh.text
    new = _derive(env, root, ephemeral=True, replaces_key_id=old["key_id"])
    assert new.status_code == 201, new.text
    assert new.json()["budget_microusd"] == BIG
    assert _used(new.json()["plaintext_key"]) == spent


def test_rotation_keeps_the_counter(env):
    from dynamo import ApiKeysRepository

    repo = ApiKeysRepository()
    item, _ = repo.create(
        user_id=USER, name="r", scopes=["messages:send", "apikeys:refresh-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, rotation_ttl_days=30, budget_microusd=1,
    )
    _, new_item, plain = repo.rotate(item["key_hash"])
    assert new_item["budget_id"] == item["budget_id"]
    _refused(env, _messages(env, plain, "widget-a"))


@pytest.mark.parametrize(
    "rotation_ttl_days, lasts_until", [(None, "expires_at"), (30, "not_after")])
def test_the_counter_outlives_the_key(env, rotation_ttl_days, lasts_until):
    from dynamo import ApiKeysRepository

    item, _ = ApiKeysRepository().create(
        user_id=USER, name="t", scopes=["messages:send"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        created_by=USER, rotation_ttl_days=rotation_ttl_days, budget_microusd=5,
    )
    row = kb.table().get_item(Key=kb.key(item["budget_id"]))["Item"]
    assert row["expires_at"] > datetime.fromisoformat(item[lasts_until]).timestamp()


def test_a_capped_key_holds_no_management_permission(env):
    from mvp.authz import _key_grants
    from mvp.deps import AuthenticatedUser

    user = AuthenticatedUser(
        user_id=USER, email="u@example.com", org_id="o", roles=["admin"],
        auth_kind="api_key", key_budget_ids=["b"],
        key_scopes=["messages:send", "apikeys:create", "users:create"],
    )
    assert _key_grants(user, "messages:send")
    assert not _key_grants(user, "apikeys:create")
    assert not _key_grants(user, "users:create")


def _counter_expiry(plain):
    row = kb.table().get_item(Key=kb.key(_item(plain)["budget_id"]))["Item"]
    return int(row["expires_at"])


def test_a_replacement_keeps_the_counter_alive_as_long_as_itself(env):
    _, root = _root_key()
    old = _derive(env, root, budget_microusd=BIG, ephemeral=True,
                  expires_in_minutes=5).json()
    first = _counter_expiry(old["plaintext_key"])
    new = _derive(env, root, ephemeral=True, replaces_key_id=old["key_id"],
                  expires_in_minutes=60)
    assert new.status_code == 201, new.text
    assert _counter_expiry(new.json()["plaintext_key"]) - first >= 54 * 60
    # A shorter replacement never pulls it back.
    shorter = _derive(env, root, ephemeral=True, replaces_key_id=new.json()["key_id"],
                      expires_in_minutes=5)
    assert _counter_expiry(shorter.json()["plaintext_key"]) - first >= 54 * 60


@pytest.mark.parametrize("fields", [
    {"previous_response_id": "resp_x"}, {"conversation": "conv_x"},
    {"prompt": {"id": "pmpt_x"}},
    {"input": [{"type": "item_reference", "id": "msg_x"}]},
    {"input": [{"id": "msg_x"}]},
    {"input": [{"id": "msg_x", "type": None}]},
    {"input": [{"id": "msg_x", "status": "completed"}]},
    {"input": [{"type": "function_call_output", "call_id": "c", "output": [
        {"type": "input_file", "file_url": "https://example.com/a.pdf"}]}]},
    {"tools": [{"type": "web_search"}]},
    {"background": True},
    {"tools": [{"type": "function", "name": "f"}, {"type": "file_search"}]},
    {"input": [{"type": "reasoning", "id": "rs_x", "summary": []}]},
])
def test_a_capped_key_cannot_bill_context_the_gateway_cannot_see(env, fields):
    _, plain = _capped_root(BIG)
    from dynamo import ApiKeysRepository

    ApiKeysRepository()._table.update_item(
        Key={"key_hash": _item(plain)["key_hash"]},
        UpdateExpression="SET scopes = :s",
        ExpressionAttributeValues={":s": ["responses:send"]})
    r = env.client.post("/openai/v1/responses", headers=_auth(plain), json={
        "model": "widget-r", "input": "hi", **fields})
    assert r.status_code == 400, r.text
    assert "capped key" in r.text
    assert env.reserved == []


def test_a_capped_key_may_still_send_ordinary_input_and_function_tools():
    from mvp.openai_responses import _unsized_context

    assert _unsized_context({
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "message", "role": "assistant", "id": "m", "content": "a"},
            {"type": "function_call", "call_id": "c", "name": "f", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": "ok"},
        ],
        "tools": [{"type": "function", "name": "f", "parameters": {
            "type": "object", "properties": {"file_id": {"type": "string"}}}}],
    }) is None


@pytest.mark.parametrize("part", [
    {"type": "input_image", "file_id": "f_x"},
    {"type": "input_image", "image_url": "https://example.com/a.png"},
])
def test_an_image_the_provider_holds_or_fetches_is_unsized(part):
    from mvp.openai_responses import _unsized_context

    assert _unsized_context({"input": [{"role": "user", "content": [part]}]})


_USER_TURN = {"role": "user", "content": "hi"}


@pytest.mark.parametrize("fields", [
    {"web_search_options": {}},
    {"tools": [{"type": "web_search"}]},
    {"messages": [{"role": "user", "content": [{"type": "file", "file": {"file_id": "f_x"}}]}]},
    {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]},
    {"messages": [_USER_TURN, {"role": "assistant", "audio": {"id": "audio_x"}}, _USER_TURN]},
])
def test_a_capped_key_cannot_bill_unseen_context_through_chat(env, fields):
    _, plain = _capped_root(BIG)
    r = env.client.post("/v1/chat/completions", headers=_auth(plain), json={
        "model": "widget-r", "messages": [_USER_TURN], **fields})
    assert r.status_code == 400, r.text
    assert "capped key" in r.text
    assert env.reserved == []


@pytest.mark.parametrize("url, scope, body", [
    ("/openai/v1/responses", "responses:send", {"input": "hi"}),
    ("/v1/chat/completions", "messages:send", {"messages": [_USER_TURN]}),
])
def test_a_capped_key_cannot_pick_a_dearer_service_tier(env, url, scope, body):
    _, plain = _capped_root(BIG)
    from dynamo import ApiKeysRepository

    ApiKeysRepository()._table.update_item(
        Key={"key_hash": _item(plain)["key_hash"]},
        UpdateExpression="SET scopes = :s", ExpressionAttributeValues={":s": [scope]})
    r = env.client.post(url, headers=_auth(plain), json={
        "model": "widget-r", "service_tier": "priority", **body})
    assert r.status_code == 400, r.text
    assert "service_tier" in r.text
    assert env.reserved == []


def test_what_a_run_spent_is_readable_after_its_key_is_revoked(env):
    _, root = _root_key()
    run = _derive(env, root, budget_microusd=BIG).json()
    assert _messages(env, run["plaintext_key"], "widget-a").status_code == 200
    spent = _used(run["plaintext_key"])
    url = f"{KEYS}/by-key-id/{run['key_id']}"
    assert env.client.delete(url, headers=_auth(root)).status_code in (204, 403)
    from dynamo import ApiKeysRepository

    ApiKeysRepository().revoke(
        _item(run["plaintext_key"])["key_hash"], actor_user_id=USER)

    r = env.client.get(url, headers=_auth(root))
    assert r.status_code == 200, r.text
    assert r.json()["revoked_at"]
    assert r.json()["budget_microusd"] == BIG
    assert r.json()["budget_used_microusd"] == spent > 0


def test_a_key_without_a_cap_reports_no_spend_figure(env):
    item, root = _root_key()
    r = env.client.get(f"{KEYS}/by-key-id/{item['key_id']}", headers=_auth(root))
    assert r.json()["budget_microusd"] is None
    assert r.json()["budget_used_microusd"] is None


def test_an_api_key_reads_spend_only_for_itself_and_keys_it_derived(env):
    _, root = _root_key()
    reader = _derive(env, root, budget_microusd=BIG,
                     scopes=["apikeys:read-self"]).json()
    other = _derive(env, root, budget_microusd=BIG).json()

    def read(key_id):
        return env.client.get(f"{KEYS}/by-key-id/{key_id}",
                              headers=_auth(reader["plaintext_key"])).json()

    assert read(reader["key_id"])["budget_microusd"] == BIG
    assert read(other["key_id"])["budget_microusd"] is None
    assert read(other["key_id"])["budget_used_microusd"] is None


def test_a_key_and_its_counter_are_written_together_or_not_at_all(
        env, monkeypatch):
    import dynamo.api_keys as api_keys

    real = api_keys._put_new_budget
    written = []

    def refused(budget_id, limit, last_use):
        written.append(budget_id)
        put = real(budget_id, limit, last_use)
        put["Put"]["ConditionExpression"] = "attribute_exists(pk)"
        return put

    monkeypatch.setattr(api_keys, "_put_new_budget", refused)
    repo = api_keys.ApiKeysRepository()
    with pytest.raises(ClientError) as e:
        repo.create(user_id="u-347", name="k-347", scopes=["messages:send"],
                    expires_at=None, created_by="u-347", budget_microusd=7)
    assert e.value.response["Error"]["Code"] == "TransactionCanceledException"
    assert not [i for i in repo._table.scan()["Items"] if i.get("name") == "k-347"]
    assert "Item" not in kb.table().get_item(Key=kb.key(written[0]))
