"""Deriving a narrower CHILD API key from an already-held key (#351).

An agent holding only its own `sk-stratoclave-*` key (no Cognito session to
fall back to -- exactly the shape a devbox job-controller subprocess is) has
no path today to hand a spawned subagent a key of its own: both
`create_my_api_key` and `create_api_key_on_behalf` explicitly refuse
`auth_kind == "api_key"` to prevent privilege escalation. `POST
/api/mvp/me/api-keys/derive` is the one deliberate exception -- narrower,
never wider, never longer-lived, never deeper than the parent allows.

Four invariants, enforced twice each (once at mint time by the route, once
on every later request by the lazy ancestor-chain check in
`mvp.deps._authenticate_api_key` -- CONTRACTS.md C6.17, extending the
standing C6.4 idiom):

  1. Child `expires_at` <= parent's own `expires_at`.
  2. Child `scopes` subset of parent's own stored `scopes`.
  3. Child `derivations_remaining` strictly less than parent's own.
  4. Revoking (or losing) any ancestor kills every descendant on its NEXT
     request -- a missing ancestor row counts as revoked, never skipped.

Deliberately NOT covered here (blocked on #347, out of scope for this
issue): a per-key dollar ceiling (`budget_microusd`) that decrements every
ancestor's counter on each reservation.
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


def _mint(
    api_keys_repo,
    users_repo,
    user_id="u-1",
    expires_at=None,
    scopes=None,
    ephemeral=False,
    derivations_remaining=0,
):
    users_repo.put_user(
        user_id=user_id,
        email=f"{user_id}@example.com",
        auth_provider="cognito",
        auth_provider_user_id=user_id,
        org_id="default-org",
    )
    item, plain = api_keys_repo.create(
        user_id=user_id,
        name="test",
        scopes=scopes or ["messages:send", "apikeys:derive-self"],
        expires_at=expires_at,
        created_by=user_id,
        ephemeral=ephemeral,
        derivations_remaining=derivations_remaining,
    )
    return item, plain


def _authenticate(plain: str):
    """Run the plaintext through the real auth path, same helper shape
    `test_api_key_self_refresh.py::_promote` uses for its own promotion
    call -- here just to drive `_authenticate_api_key`'s ancestor-chain
    check and effective-authority recomputation (#351 items 6/7)."""
    from mvp.deps import _authenticate_api_key
    return _authenticate_api_key(plain)


SOON = lambda: _iso(datetime.now(timezone.utc) + timedelta(days=30))  # noqa: E731


class TestDeriveRepository:
    """ApiKeysRepository.derive() directly."""

    def test_derive_writes_a_child_with_ancestor_chain_and_parent_hash(
        self, api_keys_repo, users_repo
    ):
        parent, parent_plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=2
        )
        child_expires = _iso(datetime.now(timezone.utc) + timedelta(days=1))

        result = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=child_expires,
            derivations_remaining=1,
        )
        assert result is not None
        child, child_plain = result

        assert child_plain != parent_plain
        assert child["key_hash"] != parent["key_hash"]
        assert child["parent_key_hash"] == parent["key_hash"]
        assert child["ancestor_hashes"] == [parent["key_hash"]]
        assert child["derivations_remaining"] == 1
        assert child["user_id"] == parent["user_id"]
        assert child["scopes"] == ["messages:send"]
        assert child["state"] == "active"

    def test_derive_chains_ancestor_hashes_root_first_across_two_hops(
        self, api_keys_repo, users_repo
    ):
        grandparent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=2
        )
        parent_result = api_keys_repo.derive(
            parent_key_hash=grandparent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=1,
        )
        parent, _ = parent_result
        child_result = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        child, _ = child_result
        assert child["ancestor_hashes"] == [grandparent["key_hash"], parent["key_hash"]]

    def test_derive_returns_none_when_the_parent_is_already_revoked(
        self, api_keys_repo, users_repo
    ):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        api_keys_repo.revoke(parent["key_hash"], actor_user_id="u-1")

        result = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        assert result is None

    def test_derive_returns_none_when_the_parent_does_not_exist(
        self, api_keys_repo, users_repo
    ):
        result = api_keys_repo.derive(
            parent_key_hash="nonexistent-hash",
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        assert result is None

    def test_derive_refuses_an_empty_expires_at(self, api_keys_repo, users_repo):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        with pytest.raises(ValueError, match="finite expires_at"):
            api_keys_repo.derive(
                parent_key_hash=parent["key_hash"],
                scopes=["messages:send"],
                expires_at="",
                derivations_remaining=0,
            )

    def test_derive_enforces_breadth_unless_ephemeral(self, api_keys_repo, users_repo):
        from dynamo import ApiKeyLimitExceededError, MAX_ACTIVE_KEYS_PER_USER

        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=3
        )
        # Fill up to the cap with ordinary (non-ephemeral) keys. The parent
        # itself already counts as one.
        for _ in range(MAX_ACTIVE_KEYS_PER_USER - 1):
            api_keys_repo.create(
                user_id="u-1", name="filler", scopes=["messages:send"],
                expires_at=SOON(), created_by="u-1",
            )
        with pytest.raises(ApiKeyLimitExceededError):
            api_keys_repo.derive(
                parent_key_hash=parent["key_hash"],
                scopes=["messages:send"],
                expires_at=SOON(),
                derivations_remaining=0,
            )
        # Ephemeral is exempt from the same cap, matching create()'s own
        # ephemeral exemption.
        result = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
            ephemeral=True,
        )
        assert result is not None


class TestCreateDerivationsRemaining:
    """ApiKeysRepository.create()'s new `derivations_remaining` field."""

    def test_defaults_to_zero_leaf(self, api_keys_repo, users_repo):
        item, _ = _mint(api_keys_repo, users_repo, expires_at=SOON())
        assert item.get("derivations_remaining", 0) == 0

    def test_rejects_a_negative_value(self, api_keys_repo, users_repo):
        users_repo.put_user(
            user_id="u-1", email="u-1@example.com", auth_provider="cognito",
            auth_provider_user_id="u-1", org_id="default-org",
        )
        with pytest.raises(ValueError, match="must not be negative"):
            api_keys_repo.create(
                user_id="u-1", name="x", scopes=["messages:send"],
                expires_at=SOON(), created_by="u-1", derivations_remaining=-1,
            )

    def test_rejects_a_value_above_the_ceiling(self, api_keys_repo, users_repo, monkeypatch):
        import dynamo.api_keys as api_keys_mod

        monkeypatch.setenv(api_keys_mod.MAX_DERIVATION_DEPTH_ENV, "2")
        users_repo.put_user(
            user_id="u-1", email="u-1@example.com", auth_provider="cognito",
            auth_provider_user_id="u-1", org_id="default-org",
        )
        with pytest.raises(ValueError, match="at most 2"):
            api_keys_mod.ApiKeysRepository().create(
                user_id="u-1", name="x", scopes=["messages:send"],
                expires_at=SOON(), created_by="u-1", derivations_remaining=3,
            )


class TestRotateRefusesDerivedKeys:
    """#351: a derived key (non-empty `ancestor_hashes`) must never reach
    `rotate()` -- its `new_item` construction does not carry
    `parent_key_hash`/`ancestor_hashes` forward, so rotating one would
    silently produce a successor the ancestor-chain cascade no longer
    applies to. `derivations_remaining` IS carried forward (regression
    test below): the refusal above already guarantees every key that
    reaches `rotate()` is a ROOT, so forwarding that one field is safe and
    matches `scopes`/`idle_timeout_minutes`'s own carried-forward
    treatment."""

    def test_rotate_refuses_a_derived_key(self, api_keys_repo, users_repo):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send", "apikeys:refresh-self"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        result = api_keys_repo.rotate(child["key_hash"])
        assert result is None
        # Untouched -- refused outright, not merely a no-op write.
        reread = api_keys_repo.get_by_hash(child["key_hash"])
        assert reread.get("revoked_at") is None
        assert reread["state"] == "active"

    def test_rotate_carries_forward_derivations_remaining_for_a_root_key(
        self, api_keys_repo, users_repo
    ):
        """Regression test: `rotate()`'s `new_item` never set
        `derivations_remaining` at all, so a root key minted able to
        derive silently lost that ability (reset to 0, the field-absent
        default) on its very first self-rotation."""
        root, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "apikeys:refresh-self", "apikeys:derive-self"],
            derivations_remaining=2,
        )
        rotated = api_keys_repo.rotate(root["key_hash"])
        assert rotated is not None
        _old, new_item, _new_plain = rotated
        assert new_item["derivations_remaining"] == 2


class TestAncestorChainAuth:
    """mvp.deps._authenticate_api_key's lazy ancestor-chain check (#351
    items 6/7; CONTRACTS.md C6.17)."""

    def test_a_non_derived_key_takes_no_extra_dynamodb_round_trip(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(api_keys_repo, users_repo, expires_at=SOON())
        calls = []
        orig = api_keys_repo.__class__.get_many_by_hash
        def _spy(self, *a, **kw):
            calls.append(a)
            return orig(self, *a, **kw)
        monkeypatch.setattr(api_keys_repo.__class__, "get_many_by_hash", _spy)
        monkeypatch.setattr("mvp.deps.ApiKeysRepository", lambda: api_keys_repo)

        user = _authenticate(plain)
        assert user.auth_kind == "api_key"
        assert calls == []

    def test_a_live_derived_key_authenticates(self, api_keys_repo, users_repo):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        user = _authenticate(child_plain)
        assert user.user_id == "u-1"
        assert user.key_scopes == ["messages:send"]

    def test_revoking_the_parent_kills_the_child_on_its_next_request(
        self, api_keys_repo, users_repo
    ):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        # The child authenticates fine before the parent is revoked.
        _authenticate(child_plain)

        api_keys_repo.revoke(parent["key_hash"], actor_user_id="u-1")

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401

    def test_revoking_the_grandparent_kills_the_grandchild(self, api_keys_repo, users_repo):
        grandparent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=2
        )
        parent, _ = api_keys_repo.derive(
            parent_key_hash=grandparent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=1,
        )
        grandchild, grandchild_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        api_keys_repo.revoke(grandparent["key_hash"], actor_user_id="u-1")

        with pytest.raises(HTTPException) as exc:
            _authenticate(grandchild_plain)
        assert exc.value.status_code == 401

    def test_a_key_minted_after_the_ancestor_was_already_revoked_is_also_rejected(
        self, api_keys_repo, users_repo
    ):
        """A derivation that raced an ancestor's revocation -- the parent's
        OWN write is conditioned on the parent being live at COMMIT time
        (so this exact race cannot commit through `derive()` itself), but
        the chain check must independently also catch a grandparent that
        was revoked AFTER the parent-child derivation committed but BEFORE
        the child's own first use."""
        grandparent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=2
        )
        parent, _ = api_keys_repo.derive(
            parent_key_hash=grandparent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=1,
        )
        api_keys_repo.revoke(grandparent["key_hash"], actor_user_id="u-1")
        # The child is derived from a parent whose own ancestor is ALREADY
        # revoked -- derive() itself does not re-walk the whole chain (only
        # its own immediate parent), so the write succeeds...
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        assert child is not None
        # ...but the LAZY chain check at auth time still catches it.
        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401

    def test_a_missing_ancestor_row_is_treated_as_revoked_not_skipped(
        self, api_keys_repo, users_repo
    ):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        # Hard-delete the parent row entirely (simulating a TTL reap), not
        # merely setting revoked_at.
        api_keys_repo._table.delete_item(Key={"key_hash": parent["key_hash"]})

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401

    def test_a_throttled_ancestor_lookup_surfaces_as_503_not_the_opaque_401(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Regression test: `get_many_by_hash` used to silently drop
        `UnprocessedKeys` into the returned dict's absence, which the
        ancestor-chain check reads as "missing, therefore revoked" (#351
        item 6) -- correct for an actually hard-deleted row, WRONG for a
        live ancestor that DynamoDB merely failed to return this one call.
        A throttled lookup must read as "could not verify" (503), never as
        a definitive, falsely-permanent "revoked" (401)."""
        from dynamo import AncestorChainCheckUnavailable

        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=SOON(),
            derivations_remaining=0,
        )

        def _unavailable(self, *a, **kw):
            raise AncestorChainCheckUnavailable("simulated throttle")

        monkeypatch.setattr(api_keys_repo.__class__, "get_many_by_hash", _unavailable)
        monkeypatch.setattr("mvp.deps.ApiKeysRepository", lambda: api_keys_repo)

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 503

    def test_an_expired_ancestor_kills_the_descendant_even_if_the_childs_own_expiry_has_not_passed(
        self, api_keys_repo, users_repo
    ):
        """Defence in depth for invariant 1 (CONTRACTS.md C6.17 item 7): even
        if a mint-time bug let a child's OWN `expires_at` outlive its
        parent's, the effective expiry re-check at auth time must still
        catch it."""
        soon_expiring_parent = _iso(datetime.now(timezone.utc) + timedelta(seconds=1))
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=soon_expiring_parent,
            derivations_remaining=1,
        )
        far_future_child_expiry = _iso(datetime.now(timezone.utc) + timedelta(days=365))
        # Bypass the route's own mint-time check (which would refuse this)
        # by calling the repository directly, to isolate the READ-time
        # defence in depth this test is actually about.
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=far_future_child_expiry,
            derivations_remaining=0,
        )
        # Force the parent's own expires_at into the past directly (moto
        # has no real clock to sleep past).
        past = _iso(datetime.now(timezone.utc) - timedelta(seconds=1))
        api_keys_repo._table.update_item(
            Key={"key_hash": parent["key_hash"]},
            UpdateExpression="SET expires_at = :p",
            ExpressionAttributeValues={":p": past},
        )

        with pytest.raises(HTTPException) as exc:
            _authenticate(child_plain)
        assert exc.value.status_code == 401

    def test_effective_scopes_are_the_intersection_of_the_whole_chain(
        self, api_keys_repo, users_repo
    ):
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "usage:read-self", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        # The child's OWN stored scopes are a (mint-time-valid) subset, but
        # this test forces a WIDER value directly onto the child's row to
        # isolate the read-time intersection -- the mint-time check already
        # has its own, separate test at the route level.
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send", "usage:read-self"],
            expires_at=SOON(),
            derivations_remaining=0,
        )
        api_keys_repo._table.update_item(
            Key={"key_hash": child["key_hash"]},
            UpdateExpression="SET scopes = :s",
            ExpressionAttributeValues={":s": ["messages:send", "usage:read-self", "billing:read"]},
        )

        user = _authenticate(child_plain)
        # "billing:read" is NOT held by the parent, so it must be excluded
        # from the effective scopes even though the child's own stored row
        # now (incorrectly) carries it.
        assert set(user.key_scopes) == {"messages:send", "usage:read-self"}

    def test_effective_expiry_is_the_minimum_across_the_whole_chain(
        self, api_keys_repo, users_repo
    ):
        parent_expiry = _iso(datetime.now(timezone.utc) + timedelta(days=5))
        parent, _ = _mint(
            api_keys_repo, users_repo, expires_at=parent_expiry, derivations_remaining=1
        )
        child_expiry = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        child, child_plain = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"],
            scopes=["messages:send"],
            expires_at=child_expiry,
            derivations_remaining=0,
        )
        user = _authenticate(child_plain)
        assert user.key_expires_at == parent_expiry


def _derive_client(monkeypatch, item, plain, scopes):
    """Shared `TestClient` builder for `POST /api/mvp/me/api-keys/derive`:
    an app carrying only this router, authenticated AS the given key via a
    `get_current_user` override -- the same shape
    `test_api_key_self_refresh.py::_refresh_client` uses for the sibling
    `/refresh` route."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mvp import authz
    from mvp.deps import AuthenticatedUser, get_current_user
    from mvp.me_api_keys import router

    monkeypatch.setattr(
        authz, "user_has_permission", lambda user, scope: scope in scopes
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id="u-1",
        email="u-1@example.com",
        org_id="default-org",
        roles=["team_lead"],
        raw_claims={},
        auth_kind="api_key",
        api_key_hash=item["key_hash"],
        key_scopes=list(scopes),
    )
    return TestClient(app)


def _jwt_client(monkeypatch, scopes):
    """Same shape as `_derive_client`, but the override reports a JWT
    (Cognito) caller instead -- #351's own stated refusal: "there is no
    parent key to narrow from a human login"."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mvp import authz
    from mvp.deps import AuthenticatedUser, get_current_user
    from mvp.me_api_keys import router

    monkeypatch.setattr(
        authz, "user_has_permission", lambda user, scope: scope in scopes
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id="u-1",
        email="u-1@example.com",
        org_id="default-org",
        roles=["team_lead"],
        raw_claims={},
        auth_kind="jwt",
    )
    return TestClient(app)


class TestDeriveRoute:
    """`POST /api/mvp/me/api-keys/derive` -- the Acceptance Criteria of
    Issue #351, read literally."""

    def test_refuses_a_jwt_caller(self, monkeypatch):
        client = _jwt_client(monkeypatch, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 1},
        )
        assert resp.status_code == 401

    def test_refuses_a_caller_whose_own_key_has_zero_derivations_remaining(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=0
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 1},
        )
        assert resp.status_code == 403

    def test_refuses_a_wildcard_scope(self, api_keys_repo, users_repo, monkeypatch):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0,
                "expires_in_days": 1,
                "scopes": ["apikeys:*"],
            },
        )
        assert resp.status_code == 422

    def test_refuses_a_scope_the_parent_does_not_hold(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0,
                "expires_in_days": 1,
                "scopes": ["billing:read"],
            },
        )
        assert resp.status_code == 403

    def test_an_explicit_empty_scopes_list_is_rejected_not_treated_as_omitted(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Regression test: `requested_scopes = list(body.scopes) if
        body.scopes else ...` (truthiness, not `is not None`) treated an
        explicit `scopes: []` the SAME as omitting the field entirely --
        silently handing the caller every one of the parent's own scopes,
        the opposite of what an explicit empty list asks for."""
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "usage:read-self", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 1, "scopes": []},
        )
        assert resp.status_code == 422

    def test_ephemeral_requires_minutes_not_days(self, api_keys_repo, users_repo, monkeypatch):
        """Regression test: `ephemeral=true` with `expires_in_days` passed
        every other check and minted a cap-EXEMPT child that lived as long
        as any ordinary key -- unbounded breadth at the rate limit's own
        ceiling rather than the minutes-level window `ephemeral` is
        reasoned about everywhere else in this module."""
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 365, "ephemeral": True},
        )
        assert resp.status_code == 422

    def test_ephemeral_minutes_is_capped_at_sixty(self, api_keys_repo, users_repo, monkeypatch):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 61, "ephemeral": True},
        )
        assert resp.status_code == 422
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 60, "ephemeral": True},
        )
        assert resp.status_code == 201

    def test_derivation_disabled_fleet_wide_refuses_even_a_capable_parent(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Regression test: `max_derivation_depth()`'s own docstring
        promises 0 disables derivation fleet-wide (an operator's incident-
        response kill switch), but the route never read it -- only
        `create()`'s Field ceiling did, which bounds a NEW key's starting
        value, not an EXISTING parent's ability to keep deriving."""
        import dynamo.api_keys as api_keys_mod

        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        monkeypatch.setenv(api_keys_mod.MAX_DERIVATION_DEPTH_ENV, "0")
        monkeypatch.setattr("mvp.me_api_keys.max_derivation_depth", api_keys_mod.max_derivation_depth)
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 1},
        )
        assert resp.status_code == 403

    def test_requested_depth_is_bounded_by_the_current_fleet_cap_not_only_the_parent(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """A parent minted when the cap was wider (3) still holds
        `derivations_remaining=3`; once an operator lowers the fleet cap to
        1, a child requesting depth 2 (still strictly less than the
        parent's stored 3) must be refused against the CURRENT cap, not
        just against the parent's own, possibly-stale value."""
        import dynamo.api_keys as api_keys_mod

        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=3
        )
        monkeypatch.setenv(api_keys_mod.MAX_DERIVATION_DEPTH_ENV, "1")
        monkeypatch.setattr("mvp.me_api_keys.max_derivation_depth", api_keys_mod.max_derivation_depth)
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 2, "expires_in_days": 1},
        )
        assert resp.status_code == 422
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 1, "expires_in_days": 1},
        )
        assert resp.status_code == 201

    def test_refuses_an_expiry_later_than_the_parents_own(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent_expiry = _iso(datetime.now(timezone.utc) + timedelta(days=5))
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=parent_expiry, derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 30},
        )
        assert resp.status_code == 422

    def test_refuses_derivations_remaining_not_strictly_less_than_the_parents(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            # Equal to the parent's own (1), not strictly less.
            json={"derivations_remaining": 1, "expires_in_days": 1},
        )
        assert resp.status_code == 422

    def test_requires_exactly_one_expiry_unit(self, api_keys_repo, users_repo, monkeypatch):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        # Neither given.
        resp = client.post("/api/mvp/me/api-keys/derive", json={"derivations_remaining": 0})
        assert resp.status_code == 422
        # Both given.
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_days": 1, "expires_in_minutes": 5},
        )
        assert resp.status_code == 422

    def test_succeeds_and_returns_a_usable_child(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "apikeys:derive-self"],
            derivations_remaining=2,
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5, "name": "subagent-1"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["scopes"] == ["messages:send", "apikeys:derive-self"]
        assert body["derivations_remaining"] == 0
        assert body["parent_key_id"] == item["key_id"]

        child_user = _authenticate(body["plaintext_key"])
        assert child_user.user_id == "u-1"

    def test_inherits_the_parents_scopes_when_omitted(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(),
            scopes=["messages:send", "usage:read-self", "apikeys:derive-self"],
            derivations_remaining=1,
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5},
        )
        assert resp.status_code == 201
        assert set(resp.json()["scopes"]) == {
            "messages:send", "usage:read-self", "apikeys:derive-self",
        }

    def test_derived_breadth_counts_toward_the_active_key_cap_unless_ephemeral(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from dynamo import MAX_ACTIVE_KEYS_PER_USER

        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=3
        )
        for _ in range(MAX_ACTIVE_KEYS_PER_USER - 1):
            api_keys_repo.create(
                user_id="u-1", name="filler", scopes=["messages:send"],
                expires_at=SOON(), created_by="u-1",
            )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5},
        )
        assert resp.status_code == 409

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5, "ephemeral": True},
        )
        assert resp.status_code == 201

    def test_rate_limit_is_checked_per_owner(self, api_keys_repo, users_repo, monkeypatch):
        import core.rate_limit_ddb as ddb

        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        calls = []
        monkeypatch.setattr(ddb, "_check", lambda scope, key, limit, window: calls.append((scope, key)))
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5},
        )
        assert resp.status_code == 201
        assert calls == [("api_key_derive", "owner:u-1")]

    def test_rate_limit_exceeded_maps_to_429(self, api_keys_repo, users_repo, monkeypatch):
        import core.rate_limit_ddb as ddb

        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )

        def _raise(scope, key, limit, window):
            raise ddb.RateLimitExceeded(window)

        monkeypatch.setattr(ddb, "_check", _raise)
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5},
        )
        assert resp.status_code == 429
        # Untouched -- the rate limit fired before derive() ever ran.
        assert api_keys_repo.count_active("u-1") == 1

    def test_maps_a_concurrently_revoked_parent_to_409(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=SOON(), derivations_remaining=1
        )
        client = _derive_client(monkeypatch, item, plain, {"apikeys:derive-self"})
        monkeypatch.setattr(api_keys_repo, "derive", lambda **kw: None)
        monkeypatch.setattr("mvp.me_api_keys.ApiKeysRepository", lambda: api_keys_repo)

        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5},
        )
        assert resp.status_code == 409


class TestDeriveReplace:
    """`POST /api/mvp/me/api-keys/derive` with `replaces_key_id` (littlemex/devbox Issue #139):
    re-deriving a fresh child to stand in for an existing, already-narrow
    ephemeral child, billed to a per-chain rate limit instead of the
    owner-wide mint budget."""

    def _mint_parent(self, api_keys_repo, users_repo, user_id="u-1",
                      scopes=None, derivations_remaining=1):
        return _mint(
            api_keys_repo, users_repo, user_id=user_id, expires_at=SOON(),
            scopes=scopes or ["messages:send", "usage:read-self", "apikeys:derive-self"],
            derivations_remaining=derivations_remaining,
        )

    def test_replace_requires_the_target_to_be_ephemeral(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        # A NON-ephemeral child -- has its own /refresh path, out of scope
        # for this mechanism.
        static_child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=SOON(), derivations_remaining=0, ephemeral=False,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": static_child["key_id"],
            },
        )
        assert resp.status_code == 404

    def test_replace_requires_a_direct_child_of_the_caller_not_a_sibling(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent1, parent1_plain = self._mint_parent(api_keys_repo, users_repo, user_id="u-1")
        parent2, _ = api_keys_repo.create(
            user_id="u-1", name="sibling-parent",
            scopes=["messages:send", "apikeys:derive-self"],
            expires_at=SOON(), created_by="u-1", derivations_remaining=1,
        )
        # A child derived from a DIFFERENT parent key, same owner.
        sibling_child, _ = api_keys_repo.derive(
            parent_key_hash=parent2["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent1, parent1_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": sibling_child["key_id"],
            },
        )
        assert resp.status_code == 404

    def test_replace_requires_the_target_under_the_same_owner(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent1, parent1_plain = self._mint_parent(api_keys_repo, users_repo, user_id="u-1")
        parent2, _ = self._mint_parent(api_keys_repo, users_repo, user_id="u-2")
        other_owner_child, _ = api_keys_repo.derive(
            parent_key_hash=parent2["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent1, parent1_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": other_owner_child["key_id"],
            },
        )
        assert resp.status_code == 404

    def test_replace_rejects_a_revoked_target(self, api_keys_repo, users_repo, monkeypatch):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        api_keys_repo.revoke(child["key_hash"], actor_user_id="u-1")
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 404

    def test_replace_rejects_an_already_expired_target(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=past, derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 404

    def test_replace_cannot_widen_scope_beyond_the_target_even_if_parent_allows_it(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(
            api_keys_repo, users_repo,
            scopes=["messages:send", "usage:read-self", "apikeys:derive-self"],
        )
        # A narrow child: messages:send only.
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        # The parent COULD authorize usage:read-self too, but the target
        # being replaced never held it -- must be refused.
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5, "ephemeral": True,
                "scopes": ["messages:send", "usage:read-self"],
                "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 403

    def test_replace_succeeds_with_equal_or_narrower_scope_and_depth(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "scopes": ["messages:send"], "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["key_id"] != child["key_id"]

    def test_replace_cannot_widen_derivations_remaining_beyond_the_target(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        # The parent alone permits depth 1 (strictly less than its own 2).
        # A leaf target (depth 0) must still cap the replacement at 0 --
        # the parent-side check above this one is not a substitute.
        parent, parent_plain = self._mint_parent(
            api_keys_repo, users_repo, derivations_remaining=2,
        )
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 1, "expires_in_minutes": 5, "ephemeral": True,
                "scopes": ["messages:send"], "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 422

    def test_replace_after_the_parent_itself_rotated_gets_404_not_a_silent_widen(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        # The job-controller's own parent key rotating never self-heals by
        # retrying the SAME replace call: the child it names was derived
        # from the OLD parent hash, so the NEW parent fails the
        # direct-child check exactly like a sibling or a foreign owner
        # would. The caller must fall back to an ordinary derive instead.
        old_parent, _ = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=old_parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        new_parent, new_parent_plain = self._mint_parent(api_keys_repo, users_repo)
        client = _derive_client(monkeypatch, new_parent, new_parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 404
        # The documented fallback: the same caller, naming no
        # `replaces_key_id`, still mints normally under the new parent.
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5, "ephemeral": True},
        )
        assert resp.status_code == 201

    def test_replace_does_not_revoke_the_superseded_key(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "scopes": ["messages:send"], "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 201
        # Replacing devbox's own lagged-revoke design depends on this: the
        # old key must still be live right after a replace.
        reread = api_keys_repo.get_by_hash(child["key_hash"])
        assert reread is not None
        assert reread.get("revoked_at") is None

    def test_chain_id_is_seeded_from_the_first_replaced_key_and_carried_forward(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child1, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})

        resp2 = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "scopes": ["messages:send"], "replaces_key_id": child1["key_id"],
            },
        )
        assert resp2.status_code == 201
        child2_id = resp2.json()["key_id"]
        child2 = api_keys_repo.find_by_user_and_key_id("u-1", child2_id)
        assert child2["replacement_chain_id"] == child1["key_hash"]

        resp3 = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "scopes": ["messages:send"], "replaces_key_id": child2_id,
            },
        )
        assert resp3.status_code == 201
        child3_id = resp3.json()["key_id"]
        child3 = api_keys_repo.find_by_user_and_key_id("u-1", child3_id)
        # Still the SAME chain -- not child2's own hash.
        assert child3["replacement_chain_id"] == child1["key_hash"]

    def test_replace_is_billed_to_the_chain_and_owner_backstop_not_the_mint_budget(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )
        calls = []
        monkeypatch.setattr(
            ddb, "_check", lambda scope, key, limit, window: calls.append((scope, key))
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "scopes": ["messages:send"], "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 201
        assert calls == [
            ("api_key_replace_owner", "owner:u-1"),
            ("api_key_replace", f"chain:{child['key_hash']}"),
        ]

    def test_replace_chain_rate_limit_exceeded_maps_to_429(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        child, _ = api_keys_repo.derive(
            parent_key_hash=parent["key_hash"], scopes=["messages:send"],
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=30)),
            derivations_remaining=0, ephemeral=True,
        )

        def _raise(scope, key, limit, window):
            if scope == "api_key_replace":
                raise ddb.RateLimitExceeded(window)

        monkeypatch.setattr(ddb, "_check", _raise)
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": child["key_id"],
            },
        )
        assert resp.status_code == 429

    def test_replace_owner_backstop_exceeded_maps_to_429_before_any_lookup(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)

        def _raise(scope, key, limit, window):
            if scope == "api_key_replace_owner":
                raise ddb.RateLimitExceeded(window)

        monkeypatch.setattr(ddb, "_check", _raise)
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        # A bogus replaces_key_id -- the owner backstop must fire before
        # the (failing) lookup would otherwise 404.
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={
                "derivations_remaining": 0, "expires_in_minutes": 5,
                "ephemeral": True, "replaces_key_id": "sk-stratoclave-bogus-0000",
            },
        )
        assert resp.status_code == 429

    def test_plain_derive_without_replaces_key_id_still_uses_the_mint_budget(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        parent, parent_plain = self._mint_parent(api_keys_repo, users_repo)
        calls = []
        monkeypatch.setattr(
            ddb, "_check", lambda scope, key, limit, window: calls.append((scope, key))
        )
        client = _derive_client(monkeypatch, parent, parent_plain, {"apikeys:derive-self"})
        resp = client.post(
            "/api/mvp/me/api-keys/derive",
            json={"derivations_remaining": 0, "expires_in_minutes": 5, "ephemeral": True},
        )
        assert resp.status_code == 201
        assert calls == [("api_key_derive", "owner:u-1")]
