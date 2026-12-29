"""devbox#481: a key that was itself derived (a devbox workspace's) must not be able to spend what its owner's
own keys (the job controller's) need: the owner's derive limit, its replace backstop, or its active-key cap."""
# ruff: noqa: F811 -- the fixtures of test_api_key_derive are imported and then taken as arguments
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from mvp import me_api_keys

from tests.test_api_key_derive import (SOON, _derive_client, _iso, _mint, api_keys_repo, tables,  # noqa: F401
                                       users_repo)

SCOPES = {"messages:send", "apikeys:derive-self"}
RUN = {"derivations_remaining": 0, "ephemeral": True, "expires_in_minutes": 30, "scopes": ["messages:send"]}
URL = "/api/mvp/me/api-keys/derive"


@pytest.fixture
def limits(monkeypatch):
    import core.rate_limit as rl

    monkeypatch.setattr(rl, "API_KEY_DERIVE_RATE_LIMIT", "3/hour")
    monkeypatch.setattr(rl, "API_KEY_REPLACE_OWNER_RATE_LIMIT", "3/hour")
    monkeypatch.setattr(rl, "API_KEY_DERIVED_CALLER_RATE_LIMIT", "2/hour", raising=False)
    monkeypatch.setattr(rl, "API_KEY_DERIVED_OWNER_RATE_LIMIT", "5/hour", raising=False)


def _keys(api_keys_repo, users_repo, monkeypatch, children=1):
    """The controller's own key, and clients acting as it and as keys it derived (workspaces)."""
    root, _ = _mint(api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=2)
    until = _iso(datetime.now(timezone.utc) + timedelta(hours=1))
    workspaces = []
    for i in range(children):
        item, _ = api_keys_repo.derive(parent_key_hash=root["key_hash"], name=f"ws{i}", scopes=sorted(SCOPES),
                                       expires_at=until, derivations_remaining=1, ephemeral=True)
        workspaces.append(item)
    return root, workspaces


def _post(monkeypatch, item, body):
    return _derive_client(monkeypatch, item, "", SCOPES).post(URL, json=body).status_code


def test_a_derived_key_cannot_use_up_its_owners_derive_limit(api_keys_repo, users_repo, monkeypatch, limits):
    root, (ws,) = _keys(api_keys_repo, users_repo, monkeypatch)
    codes = [_post(monkeypatch, ws, RUN) for _ in range(6)]
    assert codes == [201, 201, 429, 429, 429, 429]
    assert [_post(monkeypatch, root, RUN) for _ in range(3)] == [201, 201, 201]


def test_nor_its_owners_replace_backstop_with_ids_that_name_nothing(api_keys_repo, users_repo, monkeypatch, limits):
    root, (ws,) = _keys(api_keys_repo, users_repo, monkeypatch)
    for _ in range(6):
        _post(monkeypatch, ws, {**RUN, "replaces_key_id": "sk-stratoclave-none...none"})
    renewed = [_post(monkeypatch, root, {**RUN, "replaces_key_id": "sk-stratoclave-none...none"}) for _ in range(3)]
    assert renewed == [404, 404, 404]


def test_one_derived_key_does_not_use_up_anothers(api_keys_repo, users_repo, monkeypatch, limits):
    _, (first, second) = _keys(api_keys_repo, users_repo, monkeypatch, children=2)
    for _ in range(4):
        _post(monkeypatch, first, RUN)
    assert _post(monkeypatch, second, RUN) == 201


def test_derived_keys_together_are_bounded_too(api_keys_repo, users_repo, monkeypatch, limits):
    _, workspaces = _keys(api_keys_repo, users_repo, monkeypatch, children=4)
    codes = [_post(monkeypatch, ws, RUN) for ws in workspaces for _ in range(2)]
    assert codes.count(201) == 5


def test_a_short_lived_derived_key_makes_only_short_lived_ones(api_keys_repo, users_repo, monkeypatch, limits):
    """Others count towards the owner's cap of active keys."""
    _, (ws,) = _keys(api_keys_repo, users_repo, monkeypatch)
    lasting = {"derivations_remaining": 0, "expires_in_minutes": 30, "scopes": ["messages:send"]}
    assert _post(monkeypatch, ws, lasting) == 403


def test_a_derived_key_the_replica_has_not_seen_yet_spends_nothing_of_the_owners(
        api_keys_repo, users_repo, monkeypatch, limits):
    """Authentication reads consistently; an eventually consistent read here could miss a just-made key, which
    then counted as the owner's own."""
    from dynamo.api_keys import ApiKeysRepository

    root, (ws,) = _keys(api_keys_repo, users_repo, monkeypatch)
    real = ApiKeysRepository.get_by_hash
    monkeypatch.setattr(ApiKeysRepository, "get_by_hash",
                        lambda self, h, consistent=False: real(self, h, consistent=True) if consistent else None)
    for _ in range(6):
        _post(monkeypatch, ws, RUN)
    monkeypatch.setattr(ApiKeysRepository, "get_by_hash", real)
    assert [_post(monkeypatch, root, RUN) for _ in range(3)] == [201, 201, 201]


def test_a_caller_that_is_not_there_spends_nothing(api_keys_repo, users_repo, monkeypatch, limits):
    root, _ = _keys(api_keys_repo, users_repo, monkeypatch, children=0)
    gone = {**root, "key_hash": "0" * 64}
    assert [_post(monkeypatch, gone, RUN) for _ in range(6)] == [401] * 6
    assert [_post(monkeypatch, root, RUN) for _ in range(3)] == [201, 201, 201]


def test_keys_that_cannot_derive_spend_nothing_of_the_shared_budget(api_keys_repo, users_repo, monkeypatch, limits):
    root, (ws, other) = _keys(api_keys_repo, users_repo, monkeypatch, children=2)
    until = _iso(datetime.now(timezone.utc) + timedelta(minutes=30))
    for i in range(4):
        leaf, _ = api_keys_repo.derive(parent_key_hash=ws["key_hash"], name=f"leaf{i}", scopes=sorted(SCOPES),
                                       expires_at=until, derivations_remaining=0, ephemeral=True)
        assert [_post(monkeypatch, leaf, RUN) for _ in range(3)] == [403] * 3
    assert _post(monkeypatch, other, RUN) == 201


def test_one_refused_at_its_own_budget_spends_nothing_of_the_shared_one(api_keys_repo, users_repo, monkeypatch, limits):
    _, (first, second, third) = _keys(api_keys_repo, users_repo, monkeypatch, children=3)
    for _ in range(9):
        _post(monkeypatch, first, RUN)
    assert [_post(monkeypatch, second, RUN) for _ in range(2)] == [201, 201]
    assert _post(monkeypatch, third, RUN) == 201


def test_a_renewed_key_keeps_the_budget_of_the_one_it_replaces(api_keys_repo, users_repo, monkeypatch, limits):
    root, (ws,) = _keys(api_keys_repo, users_repo, monkeypatch)
    for _ in range(2):
        assert _post(monkeypatch, ws, RUN) == 201
    renewed, _ = api_keys_repo.derive(parent_key_hash=root["key_hash"], name="ws-renewed", scopes=sorted(SCOPES),
                                      expires_at=ws["expires_at"], derivations_remaining=1, ephemeral=True,
                                      replacement_chain_id=ws["key_hash"])
    assert _post(monkeypatch, renewed, RUN) == 429


def test_a_lasting_derived_key_cannot_fill_the_owners_cap_of_active_keys_either(
        api_keys_repo, users_repo, monkeypatch, limits):
    import core.rate_limit as rl

    monkeypatch.setattr(rl, "API_KEY_DERIVED_CALLER_RATE_LIMIT", "20/hour")
    monkeypatch.setattr(rl, "API_KEY_DERIVED_OWNER_RATE_LIMIT", "40/hour")
    monkeypatch.setattr(rl, "API_KEY_DERIVE_RATE_LIMIT", "20/hour")
    # The owner's cap made as small as the derived keys', to see they are apart.
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 5)
    root, _ = _keys(api_keys_repo, users_repo, monkeypatch, children=0)
    until = _iso(datetime.now(timezone.utc) + timedelta(days=1))
    lasting, _ = api_keys_repo.derive(parent_key_hash=root["key_hash"], name="lasting", scopes=sorted(SCOPES),
                                      expires_at=until, derivations_remaining=1, ephemeral=False)
    child = {"derivations_remaining": 0, "expires_in_minutes": 30, "scopes": ["messages:send"]}
    assert [_post(monkeypatch, lasting, child) for _ in range(7)] == [201] * 5 + [409] * 2
    assert _post(monkeypatch, lasting, RUN) == 201
    # the owner has its five as before: its own key, `lasting`, and three more
    assert [_post(monkeypatch, root, child) for _ in range(5)] == [201] * 3 + [409] * 2


def test_the_409_names_the_cap_that_was_reached(
        api_keys_repo, users_repo, monkeypatch, limits):
    import core.rate_limit as rl

    for name in ("API_KEY_DERIVED_CALLER_RATE_LIMIT", "API_KEY_DERIVE_RATE_LIMIT",
                 "API_KEY_DERIVED_OWNER_RATE_LIMIT"):
        monkeypatch.setattr(rl, name, "20/hour")
    root, _ = _keys(api_keys_repo, users_repo, monkeypatch, children=0)
    until = _iso(datetime.now(timezone.utc) + timedelta(days=1))
    lasting, _ = api_keys_repo.derive(
        parent_key_hash=root["key_hash"], name="lasting", scopes=sorted(SCOPES),
        expires_at=until, derivations_remaining=1, ephemeral=False)
    said = []
    real = me_api_keys.HTTPException

    def recording(*args, **kwargs):
        said.append(str(kwargs.get("detail")))
        return real(*args, **kwargs)

    monkeypatch.setattr(me_api_keys, "HTTPException", recording)
    child = {"derivations_remaining": 0, "expires_in_minutes": 30, "scopes": ["messages:send"]}
    assert [_post(monkeypatch, lasting, child) for _ in range(6)][-1] == 409
    assert any(d.startswith("active api key limit (5) reached") for d in said), said
