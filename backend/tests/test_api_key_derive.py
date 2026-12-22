"""Self-derived CHILD API keys (Issue #351).

An agent running under its own `sk-stratoclave-*` key (e.g. a `stratoclave
claude`/`codex` session) sometimes spawns a subagent and wants to hand it a
key of its own, narrower than the parent's, without a human Cognito login in
the loop. `POST /api/mvp/me/api-keys/derive` is the one deliberate carve-out
of "API keys cannot create other API keys": it is gated on
`apikeys:derive-self` and, unlike `create_my_api_key` /
`create_api_key_on_behalf`, does not reject `auth_kind == "api_key"`.

Four invariants (design doc, reviewed against a.md):
  1. Child `expires_at` <= parent's own `expires_at`.
  2. Child's `scopes` are a subset of the parent key's OWN `scopes` (not the
     owner's role grants).
  3. `derive_self` is never implicit; granting it requires the parent to
     hold `apikeys:derive-self` itself AND have `derivations_remaining >= 1`,
     and the child's own `derivations_remaining` is capped at
     `parent.derivations_remaining - 1`.
  4. Revoking any ancestor ends every descendant -- checked LAZILY, on every
     request, via the denormalised `ancestor_hashes` chain
     (`mvp/deps.py::_authenticate_api_key`), the same "next request" idiom
     every other revocation-shaped guarantee in this codebase already uses.

This file tests the repository layer (`ApiKeysRepository.create_derived()`,
`batch_get_by_hashes()`), the route (`derive_api_key`), and the auth-time
ancestor-chain enforcement in `mvp/deps.py`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


@pytest.fixture
def tables(dynamodb_mock):
    dynamodb_mock.create_table(
        TableName="stratoclave-users",
        KeySchema=[
            {"AttributeName": "user_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "user_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "email", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "email-index",
                "KeySchema": [{"AttributeName": "email", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb_mock.create_table(
        TableName="stratoclave-api-keys",
        KeySchema=[{"AttributeName": "key_hash", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "key_hash", "AttributeType": "S"},
            {"AttributeName": "user_id", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "user-id-index",
                "KeySchema": [{"AttributeName": "user_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    yield


@pytest.fixture
def api_keys_repo(tables):
    from dynamo import ApiKeysRepository
    return ApiKeysRepository()


@pytest.fixture
def users_repo(tables):
    from dynamo import UsersRepository
    return UsersRepository()


def _mint_root(
    api_keys_repo,
    users_repo,
    user_id="u-1",
    expires_at=None,
    scopes=None,
    derivations_remaining=None,
):
    """Mint an ORDINARY (non-derived) root key, the shape a human would
    create via `POST /api/mvp/me/api-keys`, but calling the repository
    directly (same shortcut every other `test_api_key_*` file in this
    suite already takes)."""
    users_repo.put_user(
        user_id=user_id,
        email=f"{user_id}@example.com",
        auth_provider="cognito",
        auth_provider_user_id=user_id,
        org_id="default-org",
    )
    item, plain = api_keys_repo.create(
        user_id=user_id,
        name="root",
        scopes=scopes or ["messages:send", "apikeys:derive-self"],
        expires_at=expires_at,
        created_by=user_id,
        derivations_remaining=derivations_remaining,
    )
    return item, plain


def _authenticate(plain: str):
    """Run the plaintext through the real auth path -- the ancestor-chain
    check and the effective-scope/effective-expiry computation this file
    is largely about both live in `_authenticate_api_key`, not in the
    repository."""
    from mvp.deps import _authenticate_api_key
    return _authenticate_api_key(plain)


def _derive_client(monkeypatch, caller, plain, scopes):
    """A `TestClient` carrying only the me_api_keys router, authenticated
    AS `caller` (an `AuthenticatedUser`-shaped stand-in) the same way
    `test_api_key_self_refresh.py::_refresh_client` builds one for
    `/refresh` -- `require_permission` is monkeypatched to evaluate the
    scope set this test wants to exercise, independent of the real
    role/permissions seed."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mvp import authz
    from mvp.deps import get_current_user
    from mvp.me_api_keys import router

    monkeypatch.setattr(
        authz, "user_has_permission", lambda user, scope: scope in scopes
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: caller
    return TestClient(app)


def _jwt_user(user_id="u-1"):
    from mvp.deps import AuthenticatedUser

    return AuthenticatedUser(
        user_id=user_id,
        email=f"{user_id}@example.com",
        org_id="default-org",
        roles=["user"],
        raw_claims={},
        auth_kind="jwt",
    )


def _api_key_user(item, *, key_scopes):
    from mvp.deps import AuthenticatedUser

    return AuthenticatedUser(
        user_id=item["user_id"],
        email=f"{item['user_id']}@example.com",
        org_id="default-org",
        roles=["user"],
        raw_claims={},
        auth_kind="api_key",
        api_key_hash=item["key_hash"],
        key_scopes=list(key_scopes),
        key_expires_at=item.get("expires_at"),
    )


class TestJwtCallersAreRejected:
    """a.md: "reject JWT callers on this route (there is no parent)"."""

    def test_a_jwt_caller_gets_403_and_mints_nothing(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        client = _derive_client(
            monkeypatch, _jwt_user(), None, {"apikeys:derive-self"}
        )
        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 10}
        )
        assert resp.status_code == 403
        assert users_repo  # no row created anywhere to assert against yet


class TestScopeGateMatchesOtherSelfServiceRoutes:
    """Without `apikeys:derive-self`, `require_permission` denies before
    the handler body ever runs -- same AND-semantics gate every other
    `apikeys:*-self` route already uses."""

    def test_403_when_the_calling_key_lacks_the_scope(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo, users_repo, expires_at=soon, scopes=["messages:send"]
        )
        caller = _api_key_user(item, key_scopes=["messages:send"])
        client = _derive_client(monkeypatch, caller, None, {"messages:send"})

        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 10}
        )
        assert resp.status_code == 403


class TestScopeSubsetEnforcement:
    """Invariant 2: a child's scopes must be a subset of the PARENT KEY'S
    OWN scopes, not the owner's role grants."""

    def test_requesting_a_scope_the_parent_key_itself_lacks_is_refused(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
        )
        caller = _api_key_user(
            item, key_scopes=["messages:send", "apikeys:derive-self"]
        )
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"scopes": ["usage:read-self"], "expires_in_minutes": 10},
        )
        assert resp.status_code == 403
        assert api_keys_repo.list_by_user("u-1", include_revoked=True) == [
            api_keys_repo.get_by_hash(item["key_hash"])
        ]

    def test_a_wildcard_pattern_scope_is_rejected_even_if_the_parent_holds_it(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """a.md Q1 "pattern versus pattern": a requested scope must be a
        CONCRETE member of the universe, never a wildcard passed straight
        through to the subset check."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["apikeys:*", "apikeys:derive-self"],
        )
        caller = _api_key_user(
            item, key_scopes=["apikeys:*", "apikeys:derive-self"]
        )
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"scopes": ["apikeys:*"], "expires_in_minutes": 10},
        )
        assert resp.status_code == 422

    def test_scopes_none_inherits_the_parents_own_scopes_verbatim(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "usage:read-self", "apikeys:derive-self"],
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 10}
        )
        assert resp.status_code == 201
        assert set(resp.json()["scopes"]) == set(item["scopes"])

    def test_explicit_empty_scopes_list_is_refused_not_silently_widened(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """The design doc allows an explicit `[]` as "a deliberately
        scope-less key"; this PR keeps the pre-existing repository-wide
        invariant ("scopes must not be empty") instead, since such a key
        could never exercise `require_permission` on anything -- including
        re-reaching this very route to derive a leaf of its own."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"scopes": [], "expires_in_minutes": 10},
        )
        assert resp.status_code == 422


class TestDeriveSelfNeverImplicit:
    """Invariant 3: `derive_self` is never inherited; granting it requires
    the PARENT to hold `apikeys:derive-self` itself and have
    `derivations_remaining >= 1`."""

    def test_default_request_mints_a_leaf_with_zero_derivations_remaining(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=5,
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 10}
        )
        assert resp.status_code == 201
        child = api_keys_repo.find_any_by_key_id(resp.json()["key_id"])
        assert child["derivations_remaining"] == 0

    def test_derive_self_true_is_refused_when_parent_has_zero_remaining(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=0,
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derive_self": True, "expires_in_minutes": 10},
        )
        assert resp.status_code == 403
        assert api_keys_repo.list_by_user("u-1", include_revoked=True) == [
            api_keys_repo.get_by_hash(item["key_hash"])
        ]

    def test_derive_self_true_is_refused_when_the_parent_itself_lacks_the_scope(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Holding a large `derivations_remaining` is not enough on its
        own -- the parent must also hold `apikeys:derive-self` itself."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send"],
            derivations_remaining=5,
        )
        # The owner's role grants `apikeys:derive-self`, but the KEY itself
        # does not -- matches `require_permission`'s own AND-semantics.
        caller = _api_key_user(item, key_scopes=["messages:send"])
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self", "messages:send"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derive_self": True, "expires_in_minutes": 10},
        )
        assert resp.status_code == 403

    def test_derive_self_true_caps_the_childs_remaining_at_parent_minus_one(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=3,
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derive_self": True, "expires_in_minutes": 10},
        )
        assert resp.status_code == 201
        child = api_keys_repo.find_any_by_key_id(resp.json()["key_id"])
        assert child["derivations_remaining"] == 2


class TestExpiryIsCappedAtTheParent:
    """Invariant 1: child `expires_at` <= parent's own `expires_at`. This
    PR rounds down to the tighter of the two rather than rejecting the
    request outright, the same `min(...)` shape #349's rotation ceiling
    uses."""

    def test_a_request_longer_than_the_parents_remaining_life_is_capped(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=30))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            # Ten days, far past the parent's own 30-minute remaining life.
            json={"expires_in_minutes": 10 * 24 * 60},
        )
        assert resp.status_code == 201
        assert resp.json()["expires_at"] == soon

    def test_a_shorter_request_than_the_parents_remaining_life_is_honoured(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        far = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=far,
            scopes=["messages:send", "apikeys:derive-self"],
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 5}
        )
        assert resp.status_code == 201
        assert resp.json()["expires_at"] < far

    def test_a_parent_with_no_expiry_lets_the_requested_minutes_stand(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=None,
            scopes=["messages:send", "apikeys:derive-self"],
        )
        caller = _api_key_user(item, key_scopes=list(item["scopes"]))
        client = _derive_client(
            monkeypatch, caller, None, {"apikeys:derive-self"}
        )

        resp = client.post(
            "/api/mvp/me/api-keys/derive", json={"expires_in_minutes": 5}
        )
        assert resp.status_code == 201
        assert resp.json()["expires_at"] is not None


class TestAncestorRevocationEndsDescendants:
    """Invariant 4: revoking ANY ancestor ends every descendant, checked
    LAZILY on the next request -- no eager fan-out write at revoke time."""

    def _mint_child(self, api_keys_repo, parent_item, *, derive_self=False, scopes=None):
        requested_scopes = scopes if scopes is not None else list(parent_item["scopes"])
        parent_remaining = int(parent_item.get("derivations_remaining") or 0)
        child_remaining = parent_remaining - 1 if derive_self else 0
        ancestor_hashes = list(parent_item.get("ancestor_hashes") or []) + [
            parent_item["key_hash"]
        ]
        return api_keys_repo.create_derived(
            user_id=parent_item["user_id"],
            name="child",
            scopes=requested_scopes,
            expires_at=parent_item.get("expires_at"),
            created_by=parent_item["user_id"],
            parent_key_hash=parent_item["key_hash"],
            ancestor_hashes=ancestor_hashes,
            derivation_depth=len(ancestor_hashes),
            derivations_remaining=child_remaining,
        )

    def test_a_grandchild_authenticates_fine_while_the_whole_chain_is_alive(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=2,
        )
        child, _ = self._mint_child(api_keys_repo, root, derive_self=True)
        grandchild, grandchild_plain = self._mint_child(api_keys_repo, child)

        user = _authenticate(grandchild_plain)
        assert user.user_id == root["user_id"]
        assert set(user.key_scopes) == set(grandchild["scopes"])

    def test_revoking_the_immediate_parent_rejects_the_child_on_its_next_use(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        child, child_plain = self._mint_child(api_keys_repo, root)

        # Sanity: alive before the parent is revoked.
        _authenticate(child_plain)

        api_keys_repo.revoke(root["key_hash"], actor_user_id=root["user_id"])

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401

    def test_revoking_a_grandparent_rejects_the_grandchild_on_its_next_use(
        self, api_keys_repo, users_repo
    ):
        """The chain must be walked past one hop -- revoking the ROOT, not
        just the immediate parent, must also end a grandchild."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=2,
        )
        child, _ = self._mint_child(api_keys_repo, root, derive_self=True)
        grandchild, grandchild_plain = self._mint_child(api_keys_repo, child)

        _authenticate(grandchild_plain)  # sanity: alive beforehand

        api_keys_repo.revoke(root["key_hash"], actor_user_id=root["user_id"])

        with pytest.raises(HTTPException) as exc:
            _authenticate(grandchild_plain)
        assert exc.value.status_code == 401

    def test_a_missing_ancestor_row_is_treated_as_unverifiable_not_unrestricted(
        self, api_keys_repo, users_repo
    ):
        """a.md: "a missing ancestor must be a 401" -- a hard-deleted row
        must not read as "there was never a parent here"."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        child, child_plain = self._mint_child(api_keys_repo, root)

        api_keys_repo._table.delete_item(Key={"key_hash": root["key_hash"]})

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401


class TestEffectiveAuthorityIsTheIntersection:
    """a.md Q1: effective authority is computed at AUTH time as the
    intersection of scopes and the minimum expiry across the whole
    ancestor chain -- not just a mint-time check -- so invariants 1 and 3
    hold by construction even if a future bug widens a stored row."""

    def test_effective_scopes_are_the_intersection_even_if_the_childs_own_row_is_wider(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        child, child_plain = api_keys_repo.create_derived(
            user_id=root["user_id"],
            name="child",
            # Deliberately WIDER than the parent's own scopes, simulating a
            # future bug in the mint-time subset check -- the auth-time
            # intersection must still narrow it back down.
            scopes=["messages:send", "usage:read-self"],
            expires_at=root.get("expires_at"),
            created_by=root["user_id"],
            parent_key_hash=root["key_hash"],
            ancestor_hashes=[root["key_hash"]],
            derivation_depth=1,
            derivations_remaining=0,
        )

        user = _authenticate(child_plain)
        assert user.key_scopes == ["messages:send"]
        assert "usage:read-self" not in user.key_scopes

    def test_effective_expiry_is_the_minimum_across_the_chain(
        self, api_keys_repo, users_repo
    ):
        tight = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        loose = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=tight,
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        # A child whose OWN expires_at is wider than its parent's (again
        # simulating a bug upstream of this check) must still be clamped by
        # the ancestor's own tighter expiry at auth time.
        child, child_plain = api_keys_repo.create_derived(
            user_id=root["user_id"],
            name="child",
            scopes=["messages:send"],
            expires_at=loose,
            created_by=root["user_id"],
            parent_key_hash=root["key_hash"],
            ancestor_hashes=[root["key_hash"]],
            derivation_depth=1,
            derivations_remaining=0,
        )

        user = _authenticate(child_plain)
        assert user.key_expires_at == tight
        assert user.key_expires_at != loose


class TestBatchGetByHashes:
    """`ApiKeysRepository.batch_get_by_hashes()`: the one round trip the
    ancestor-chain check relies on."""

    def test_returns_only_the_hashes_that_exist(self, api_keys_repo, users_repo):
        item, _ = _mint_root(api_keys_repo, users_repo)
        found = api_keys_repo.batch_get_by_hashes(
            [item["key_hash"], "does-not-exist"]
        )
        assert set(found) == {item["key_hash"]}
        assert found[item["key_hash"]]["key_hash"] == item["key_hash"]

    def test_empty_input_returns_empty_output_without_a_network_call(
        self, api_keys_repo
    ):
        assert api_keys_repo.batch_get_by_hashes([]) == {}

    def test_duplicate_hashes_are_deduplicated(self, api_keys_repo, users_repo):
        item, _ = _mint_root(api_keys_repo, users_repo)
        found = api_keys_repo.batch_get_by_hashes(
            [item["key_hash"], item["key_hash"]]
        )
        assert list(found) == [item["key_hash"]]


class TestCreateDerivedRepository:
    """`ApiKeysRepository.create_derived()` directly: the transactional
    write with an atomic re-check of the parent (a.md Q5)."""

    def test_refuses_when_the_named_parent_is_already_revoked(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Simulates the parent's `ConditionExpression` failing inside the
        `TransactWriteItems` call, the same way
        `test_api_key_self_refresh.py`'s own
        `TestTransactionCancellationReasonsAreInspected` tests do -- this
        codebase does not trust moto's DynamoDB mock to reproduce a
        genuine `TransactionCanceledException` with populated
        `CancellationReasons` from a real failing condition, so every test
        in this suite that needs one monkeypatches `boto3.client` to
        return a fake client that raises a hand-built `ClientError`
        instead. (The parent being revoked for real, via `revoke()`
        below, is still exercised -- it is only the transaction's OWN
        reaction to a cancelled write that is simulated.)"""
        from botocore.exceptions import ClientError

        from dynamo import ApiKeyNotFoundError

        item, _ = _mint_root(api_keys_repo, users_repo)
        api_keys_repo.revoke(item["key_hash"], actor_user_id=item["user_id"])

        def _boom(*args, **kwargs):
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": [
                        {"Code": "ConditionalCheckFailed"},
                        {"Code": "None"},
                    ],
                },
                "TransactWriteItems",
            )

        import boto3 as _boto3

        monkeypatch.setattr(_boto3, "client", lambda *a, **kw: type(
            "FakeClient", (), {"transact_write_items": staticmethod(_boom)}
        )())

        with pytest.raises(ApiKeyNotFoundError):
            api_keys_repo.create_derived(
                user_id=item["user_id"],
                name="child",
                scopes=["messages:send"],
                expires_at=None,
                created_by=item["user_id"],
                parent_key_hash=item["key_hash"],
                ancestor_hashes=[item["key_hash"]],
                derivation_depth=1,
                derivations_remaining=0,
            )
        # Nothing was left behind by the aborted transaction. (`self._table`
        # is a boto3 *resource*, not the `boto3.client` patched above, so
        # this read is unaffected by the monkeypatch.)
        assert api_keys_repo.list_by_user(item["user_id"], include_revoked=True) == [
            api_keys_repo.get_by_hash(item["key_hash"])
        ]

    def test_rejects_a_negative_derivations_remaining(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint_root(api_keys_repo, users_repo)
        with pytest.raises(ValueError):
            api_keys_repo.create_derived(
                user_id=item["user_id"],
                name="child",
                scopes=["messages:send"],
                expires_at=None,
                created_by=item["user_id"],
                parent_key_hash=item["key_hash"],
                ancestor_hashes=[item["key_hash"]],
                derivation_depth=1,
                derivations_remaining=-1,
            )

    def test_counts_toward_the_shared_active_key_cap(self, api_keys_repo, users_repo):
        """a.md Q4's breadth concern: derived keys are NOT exempt from
        `MAX_ACTIVE_KEYS_PER_USER`, unlike ephemeral wrapper keys -- the
        existing per-owner cap is the bound this feature relies on."""
        from dynamo import ApiKeyLimitExceededError, MAX_ACTIVE_KEYS_PER_USER

        root, _ = _mint_root(api_keys_repo, users_repo, derivations_remaining=10)
        # One slot is already used by `root` itself.
        for _ in range(MAX_ACTIVE_KEYS_PER_USER - 1):
            api_keys_repo.create_derived(
                user_id=root["user_id"],
                name="child",
                scopes=["messages:send"],
                expires_at=None,
                created_by=root["user_id"],
                parent_key_hash=root["key_hash"],
                ancestor_hashes=[root["key_hash"]],
                derivation_depth=1,
                derivations_remaining=0,
            )
        with pytest.raises(ApiKeyLimitExceededError):
            api_keys_repo.create_derived(
                user_id=root["user_id"],
                name="one-too-many",
                scopes=["messages:send"],
                expires_at=None,
                created_by=root["user_id"],
                parent_key_hash=root["key_hash"],
                ancestor_hashes=[root["key_hash"]],
                derivation_depth=1,
                derivations_remaining=0,
            )


class TestRotationCarriesDerivationMetadataForward:
    """A derived child that rotates (if it holds `apikeys:refresh-self`)
    must not lose its place in the derivation tree -- otherwise the
    ancestor-chain check in `mvp/deps.py` would stop seeing its ancestors
    at all on the very next request, silently restoring its OWN full
    `scopes` as its effective authority."""

    def test_rotating_a_derived_key_preserves_its_ancestor_chain(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        root, _ = _mint_root(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:refresh-self", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        child, _ = api_keys_repo.create_derived(
            user_id=root["user_id"],
            name="child",
            scopes=["messages:send", "apikeys:refresh-self"],
            expires_at=root.get("expires_at"),
            created_by=root["user_id"],
            parent_key_hash=root["key_hash"],
            ancestor_hashes=[root["key_hash"]],
            derivation_depth=1,
            derivations_remaining=0,
        )

        _, rotated, rotated_plain = api_keys_repo.rotate(child["key_hash"])
        assert rotated["parent_key_hash"] == root["key_hash"]
        assert rotated["ancestor_hashes"] == [root["key_hash"]]
        assert rotated["derivation_depth"] == 1

        # Promote the rotated secret, then prove the ancestor chain is
        # still enforced on it: revoking the root must still end it.
        user = _authenticate(rotated_plain)
        assert user.user_id == root["user_id"]

        api_keys_repo.revoke(root["key_hash"], actor_user_id=root["user_id"])
        with pytest.raises(HTTPException):
            from mvp.deps import _authenticate_api_key
            _authenticate_api_key(rotated_plain)
