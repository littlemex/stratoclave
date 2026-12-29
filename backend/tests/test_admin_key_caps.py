"""#347: an admin issues a capped key for a user, and changes a cap."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.routing import key_budget as kb
from tests.eligibility_fixtures import FakeUser
from tests.test_api_key_derive_models import USER, _messages, env  # noqa: F401
from tests.test_key_budget_routes import BIG, _item, _used

ADMIN = "/api/mvp/admin"


def _admin(roles=("admin",), auth_kind="jwt"):
    from dataclasses import replace

    from mvp.admin_api_keys import router
    from mvp.deps import AuthenticatedUser, get_current_user

    actor = AuthenticatedUser(
        user_id="admin-1", email="a@example.com", org_id="acme-424", roles=list(roles))
    if auth_kind == "api_key":
        actor = replace(actor, auth_kind="api_key", key_scopes=["apikeys:*"])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: actor
    return TestClient(app)


def _issue(budget, **kw):
    return _admin(**kw).post(f"{ADMIN}/users/{USER}/api-keys", json={
        "name": "for-them", "scopes": ["messages:send"], "budget_microusd": budget})


def _change(key_id, budget, **kw):
    return _admin(**kw).patch(
        f"{ADMIN}/api-keys/by-key-id/{key_id}", json={"budget_microusd": budget})


def test_a_key_issued_on_behalf_carries_its_cap_and_draws_on_it(env):
    r = _issue(BIG)
    assert r.status_code == 201, r.text
    assert r.json()["budget_microusd"] == BIG
    plain = r.json()["plaintext_key"]
    assert _item(plain)["user_id"] == USER
    assert _messages(env, plain, "widget-a").status_code == 200
    assert _used(plain) > 0


def test_a_changed_cap_applies_to_the_next_request_and_keeps_what_was_spent(env):
    made = _issue(BIG).json()
    plain = made["plaintext_key"]
    assert _messages(env, plain, "widget-a").status_code == 200
    spent = _used(plain)

    r = _change(made["key_id"], 0)
    assert r.status_code == 200, r.text
    assert r.json() == {"key_id": made["key_id"], "budget_microusd": 0,
                        "budget_used_microusd": spent}
    assert _messages(env, plain, "widget-a").status_code == 402
    assert _change(made["key_id"], BIG * 2).status_code == 200
    assert _messages(env, plain, "widget-a").status_code == 200
    assert _used(plain) == 2 * spent  # remaining + used == limit is checked too


def test_a_change_while_a_request_is_in_flight_keeps_the_books(env):
    made = _issue(1000).json()
    budget_id = _item(made["plaintext_key"])["budget_id"]
    from mvp._pipeline import _low_level_client

    _low_level_client().transact_write_items(TransactItems=kb.build_reserve_txn_items(
        budget_ids=[budget_id], amount=600, reservation_id="r1"))
    assert _change(made["key_id"], 100).status_code == 200  # below what is held
    kb.settle(budget_id, "r1", reserved=600, actual=40)
    assert _used(made["plaintext_key"]) == 40
    assert kb.read_limit_microusd(budget_id) == 100


@pytest.mark.parametrize("kw", [{"auth_kind": "api_key"}, {"roles": ("team_lead",)}])
def test_issuing_and_changing_take_an_admin_in_a_session(env, kw):
    made = _issue(BIG).json()
    assert _issue(BIG, **kw).status_code == 403
    assert _change(made["key_id"], 1, **kw).status_code == 403
    assert kb.read_limit_microusd(_item(made["plaintext_key"])["budget_id"]) == BIG


@pytest.mark.parametrize("body", [
    {}, {"budget_microusd": -1}, {"budget_microusd": None}, {"budget_microusd": 10**13},
    {"budget_microusd": 1, "scopes": ["messages:send"]},
])
def test_only_a_cap_can_be_sent(env, body):
    made = _issue(BIG).json()
    r = _admin().patch(f"{ADMIN}/api-keys/by-key-id/{made['key_id']}", json=body)
    assert r.status_code == 422, r.text


def test_a_cap_is_not_added_to_an_uncapped_key(env):
    """Children already derived from it would not be under the new cap."""
    made = _issue(None).json()
    assert _change(made["key_id"], 5).status_code == 409


def test_an_unknown_or_revoked_key_is_not_found(env):
    made = _issue(BIG).json()
    assert _change("sk-stratoclave-none...none", 5).status_code == 404
    url = f"{ADMIN}/api-keys/by-key-id/{made['key_id']}"
    assert _admin().delete(url).status_code == 204
    assert _change(made["key_id"], 5).status_code == 404


def test_both_are_audited(env, monkeypatch):
    import mvp.admin_api_keys as module

    events = []
    monkeypatch.setattr(module, "log_audit_event", lambda **kw: events.append(kw))
    made = _issue(BIG).json()
    _change(made["key_id"], 7)
    assert [e["event"] for e in events] == ["api_key_created", "api_key_budget_changed"]
    assert events[0]["details"]["budget_microusd"] == BIG
    assert (events[1]["before"], events[1]["after"]) == (
        {"budget_microusd": BIG}, {"budget_microusd": 7})


def test_a_busy_counter_is_a_503_not_a_500(env, monkeypatch):
    made = _issue(BIG).json()

    def busy(*_a):
        raise kb.KeyBudgetBusy("busy")

    monkeypatch.setattr(kb, "set_limit", busy)
    assert _change(made["key_id"], 5).status_code == 503


def test_a_change_applied_but_retried_reports_the_figure_before_it(env, monkeypatch):
    """The write lands, its answer is lost, and the retry fails the condition."""
    from botocore.exceptions import ClientError

    made = _issue(1000).json()
    budget_id = _item(made["plaintext_key"])["budget_id"]
    real_table = kb.table
    lost = []

    class _LosesTheAnswer:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def update_item(self, **kwargs):
            result = self._inner.update_item(**kwargs)
            if not lost:
                lost.append(True)
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
            return result

    monkeypatch.setattr(kb, "table", lambda: _LosesTheAnswer(real_table()))
    assert kb.set_limit(budget_id, 700) == (1000, 0)
    monkeypatch.setattr(kb, "table", real_table)
    row = kb.table().get_item(Key=kb.key(budget_id))["Item"]
    assert (row["limit_microusd"], row["remaining"]) == (700, 700)


@pytest.mark.parametrize("code", [
    "ConditionalCheckFailedException", "InternalServerError"])
def test_a_change_that_landed_is_reported_even_if_every_answer_is_a_failure(
        env, monkeypatch, code):
    """So the route still audits it."""
    from botocore.exceptions import ClientError

    made = _issue(1000).json()
    budget_id = _item(made["plaintext_key"])["budget_id"]
    real_table = kb.table
    writes = []

    class _Fails:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def update_item(self, **kwargs):
            writes.append(1)
            if len(writes) == kb._ATTEMPTS or code == "InternalServerError":
                self._inner.update_item(**kwargs)
            raise ClientError({"Error": {"Code": code}}, "UpdateItem")

    monkeypatch.setattr(kb, "table", lambda: _Fails(real_table()))
    monkeypatch.setattr(kb.time, "sleep", lambda _s: None)
    assert kb.set_limit(budget_id, 700) == (1000, 0)


def test_a_change_that_cannot_be_confirmed_is_logged(env, monkeypatch):
    from botocore.exceptions import ClientError

    made = _issue(1000).json()
    budget_id = _item(made["plaintext_key"])["budget_id"]
    real_table = kb.table
    broken, logged = [], []

    class _Fails:
        def __init__(self, inner):
            self._inner = inner

        def get_item(self, **kwargs):
            if broken:
                raise ClientError({"Error": {"Code": "InternalServerError"}}, "GetItem")
            return self._inner.get_item(**kwargs)

        def update_item(self, **kwargs):
            self._inner.update_item(**kwargs)
            broken.append(True)
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "UpdateItem")

    monkeypatch.setattr(kb, "table", lambda: _Fails(real_table()))
    monkeypatch.setattr(kb.time, "sleep", lambda _s: None)
    monkeypatch.setattr(kb.logger, "error", lambda event, **kw: logged.append((event, kw)))
    with pytest.raises(ClientError) as e:
        kb.set_limit(budget_id, 700)
    assert e.value.operation_name == "UpdateItem"
    assert logged[0][0] == "key_budget_change_unconfirmed"
    assert logged[0][1]["budget_id"] == budget_id and logged[0][1]["limit_microusd"] == 700
