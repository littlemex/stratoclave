"""Self-service refresh of an API key's own absolute expiry (#345, item 1).

A key that is about to hit its `expires_at` previously had no way to keep
working except being re-minted through a human Cognito login -- the whole
point of this endpoint is to make that re-login unnecessary for an
automated caller. The call is authenticated AS the key itself (bearer
auth, `auth_kind == "api_key"`), scoped to `apikeys:refresh-self`, and it
only ever extends the CALLING key's own `expires_at` -- there is no path
parameter naming a different key, so a key can never refresh another key
even if it somehow learned that key's id.

Refreshing re-anchors `expires_at` to `now + expires_in_days`, the same
shape `expires_in_days` already has at creation (CreateApiKeyRequest), and
is additive scope-wise: it does not grant `apikeys:create-self`, so a key
that can keep itself alive still cannot mint more keys (the same
"a key that can mint keys is too powerful" reasoning #345 applies to
Cognito's own hardening).

A key with no absolute expiry has nothing to refresh (422): idle timeout
is the only ceiling. An already-revoked or already-expired key cannot be
revived by calling refresh after the fact -- the deadline must not have
passed yet at the time of the call.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from dynamo import ApiKeysRepository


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
    api_keys_repo, users_repo, user_id="u-1", expires_at=None, scopes=None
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
        scopes=scopes or ["messages:send", "apikeys:refresh-self"],
        expires_at=expires_at,
        created_by=user_id,
    )
    return item, plain


class TestRefreshExpiryRepository:
    """ApiKeysRepository.refresh_expiry directly."""

    def test_extends_expires_at(self, api_keys_repo, users_repo):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        old = api_keys_repo.refresh_expiry(item["key_hash"], new_expires_at=later)
        assert old is not None
        # ALL_OLD: the attributes as they were BEFORE this write, so the
        # caller can log "from X to Y" atomically with the write itself.
        assert old["expires_at"] == soon
        assert old["key_id"] == item["key_id"]
        refreshed = api_keys_repo.get_by_hash(item["key_hash"])
        assert refreshed["expires_at"] == later

    def test_fails_on_a_key_with_no_expiry_to_refresh(self, api_keys_repo, users_repo):
        item, _ = _mint(api_keys_repo, users_repo, expires_at=None)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        old = api_keys_repo.refresh_expiry(item["key_hash"], new_expires_at=later)
        assert old is None

    def test_fails_on_an_already_expired_key_cannot_be_revived(
        self, api_keys_repo, users_repo
    ):
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=past)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        old = api_keys_repo.refresh_expiry(item["key_hash"], new_expires_at=later)
        assert old is None
        # Still expired, not silently revived.
        assert api_keys_repo.get_by_hash(item["key_hash"])["expires_at"] == past

    def test_fails_on_a_revoked_key(self, api_keys_repo, users_repo):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        old = api_keys_repo.refresh_expiry(item["key_hash"], new_expires_at=later)
        assert old is None

    def test_fails_on_a_nonexistent_key_hash(self, api_keys_repo, users_repo):
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        old = api_keys_repo.refresh_expiry("nonexistent-key-hash", new_expires_at=later)
        assert old is None

    def test_fails_when_the_new_value_would_shorten_the_key(
        self, api_keys_repo, users_repo
    ):
        """Refresh is a strict extension: it is not a second way to reach a
        shorter deadline (that is what `revoke` is for). `:new > expires_at`
        in the write's own condition is what this exercises; without it, a
        caller could use "refresh" to narrow its own window just as easily
        as widen it, and the audit event would still read `api_key_refreshed`."""
        far = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=far)
        earlier = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))

        old = api_keys_repo.refresh_expiry(item["key_hash"], new_expires_at=earlier)
        assert old is None
        assert api_keys_repo.get_by_hash(item["key_hash"])["expires_at"] == far


class TestRefreshEndpoint:
    """POST /api/mvp/me/api-keys/refresh: authenticated as the key itself."""

    def _client(self, monkeypatch, repo, item, plain, scopes):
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
            roles=["user"],
            raw_claims={},
            auth_kind="api_key",
            api_key_hash=item["key_hash"],
            key_scopes=list(scopes),
        )
        return TestClient(app)

    def test_refreshes_its_own_expiry(self, api_keys_repo, users_repo, monkeypatch):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 200
        body = resp.json()
        assert body["expires_at"] > soon

    def test_audit_event_carries_key_id_and_the_old_and_new_expiry(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """The route reads `key_id` and the previous `expires_at` from the
        same conditional write that performs the refresh
        (`ApiKeysRepository.refresh_expiry`'s `ReturnValues="ALL_OLD"`), not
        from a second, non-atomic `get_by_hash` afterward. `get_by_hash` is
        monkeypatched to raise -- not merely left alone -- so a
        reintroduced second read would fail this test rather than pass it
        silently."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )
        calls = []
        monkeypatch.setattr("mvp.me_api_keys.log_audit_event", lambda **kw: calls.append(kw))

        def _boom(self, key_hash):
            raise AssertionError(
                "refresh_my_api_key must not re-read the key after refresh_expiry; "
                "key_id/expires_at come from refresh_expiry's own ReturnValues=ALL_OLD"
            )

        monkeypatch.setattr(ApiKeysRepository, "get_by_hash", _boom)

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 200
        body = resp.json()
        assert len(calls) == 1
        call = calls[0]
        assert call.get("target_type") == "api_key"
        assert call.get("target_id") == item["key_id"]
        assert call["details"]["expires_at"] == body["expires_at"]
        assert call["details"]["previous_expires_at"] == soon
        assert call["details"]["performed_via"] == "api_key"

    def test_422_when_the_key_has_no_expiry_to_refresh(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        item, plain = _mint(api_keys_repo, users_repo, expires_at=None)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 422

    def test_401_when_the_caller_is_not_api_key_authenticated(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """A human, Cognito-authenticated caller has no `api_key_hash` of its
        own to refresh -- this endpoint is specifically for a key refreshing
        itself, not a human managing one of their keys by id."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from mvp import authz
        from mvp.deps import AuthenticatedUser, get_current_user
        from mvp.me_api_keys import router

        monkeypatch.setattr(
            authz, "user_has_permission", lambda user, scope: scope == "apikeys:refresh-self"
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
            user_id="u-1",
            email="u-1@example.com",
            org_id="default-org",
            roles=["user"],
            raw_claims={},
            auth_kind="cognito",
        )
        resp = TestClient(app).post(
            "/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30}
        )
        assert resp.status_code == 401

    def test_403_when_the_scope_is_absent_matches_other_self_service_routes(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Without the scope, `require_permission` denies before the route
        body ever runs -- the same gate every other apikeys:*-self route
        already uses."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=soon, scopes=["messages:send"]
        )
        client = self._client(monkeypatch, api_keys_repo, item, plain, {"messages:send"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 403

    def test_expires_in_days_upper_and_lower_bound(self):
        from mvp.me_api_keys import RefreshApiKeyRequest
        from pydantic import ValidationError

        RefreshApiKeyRequest(expires_in_days=1)
        RefreshApiKeyRequest(expires_in_days=3650)
        with pytest.raises(ValidationError):
            RefreshApiKeyRequest(expires_in_days=0)
        with pytest.raises(ValidationError):
            RefreshApiKeyRequest(expires_in_days=3651)


class TestDefaultScopesAreNarrower:
    """#345 item 2: a newly minted key's default scopes no longer include
    `usage:read-self` (an automated caller sending messages does not also
    need to read usage history by default), and now includes
    `apikeys:refresh-self` (the point of item 1 is useless if a key cannot
    reach it without being re-minted with a wider scope list first)."""

    def test_default_scopes_shape(self):
        from mvp.me_api_keys import DEFAULT_SCOPES

        assert "apikeys:refresh-self" in DEFAULT_SCOPES
        assert "usage:read-self" not in DEFAULT_SCOPES
        assert "messages:send" in DEFAULT_SCOPES

    def test_an_explicit_request_can_still_ask_for_usage_read_self(
        self, api_keys_repo, users_repo
    ):
        """Narrower DEFAULTS, not a narrower CEILING: usage:read-self is
        still obtainable, just not implicit."""
        users_repo.put_user(
            user_id="u-2",
            email="u2@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-2",
            org_id="default-org",
        )
        item, _ = api_keys_repo.create(
            user_id="u-2",
            name="test",
            scopes=["messages:send", "usage:read-self"],
            expires_at=None,
            created_by="u-2",
        )
        assert set(item["scopes"]) == {"messages:send", "usage:read-self"}

    def test_a_key_minted_before_this_change_keeps_its_old_scopes(
        self, api_keys_repo, users_repo
    ):
        """Non-breaking: this only changes the DEFAULT applied to NEWLY
        minted keys. A key already in DynamoDB before this change, carrying
        the old default (messages:send + usage:read-self, no
        apikeys:refresh-self), is read back unchanged -- nothing rewrites
        stored scopes retroactively."""
        users_repo.put_user(
            user_id="u-3",
            email="u3@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-3",
            org_id="default-org",
        )
        # Simulate a pre-existing key written under the OLD default shape.
        item, _ = api_keys_repo.create(
            user_id="u-3",
            name="pre-existing",
            scopes=["messages:send", "usage:read-self"],
            expires_at=None,
            created_by="u-3",
        )
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert set(reread["scopes"]) == {"messages:send", "usage:read-self"}
        assert "apikeys:refresh-self" not in reread["scopes"]


class TestPermissionsSeedIncludesRefreshSelf:
    """Migration: backend/permissions.json's `user` and `team_lead` roles
    must carry `apikeys:refresh-self` so an existing deployment picks it up
    automatically on next restart (backend/bootstrap/seed.py re-seeds
    idempotently whenever the file's `version` changes) -- no manual
    DynamoDB edit is needed."""

    def test_user_and_team_lead_roles_grant_refresh_self(self):
        import json
        from pathlib import Path

        perms_path = (
            Path(__file__).resolve().parent.parent / "permissions.json"
        )
        data = json.loads(perms_path.read_text())
        for role in ("user", "team_lead"):
            assert "apikeys:refresh-self" in data["roles"][role]["permissions"], role
        # admin's apikeys:* wildcard already covers it; no explicit entry needed.
        assert "apikeys:*" in data["roles"]["admin"]["permissions"]
