"""Tests for `GET /api/mvp/me/permissions`, and specifically its
`key_expires_at` field.

A client holding a narrow API key (e.g. one minted with only `messages:send`
and `usage:read-self`) could not previously learn when that key expires: `GET
/me/api-keys` carries `expires_at` but is gated on `apikeys:read-self`, a
scope such a key does not have, and granting it just to read one key's
expiry would also let the caller list every other key the owner holds.
`deps._authenticate_api_key` already loads `expires_at` to enforce it at
auth time, so `AuthenticatedUser.key_expires_at` carries that same value the
way `key_scopes` already is, and `/me/permissions` returns it -- the one
place a key's own metadata is already surfaced to its own holder.

Two layers are covered:
  - `mvp.deps._authenticate_api_key` puts the key's own `expires_at` (or
    `None`, for a key with no expiry) onto the returned `AuthenticatedUser`.
  - `mvp.me.me_permissions` reflects that value as `key_expires_at`, and ONLY
    for `auth_kind == "api_key"` -- never for a JWT-authenticated caller,
    mirroring how `key_scopes` is already masked.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mvp.me as me_module
from mvp.deps import AuthenticatedUser, get_current_user
from mvp.me import router as me_router


# ---------------------------------------------------------------
# Layer 1: deps._authenticate_api_key carries the key's own expires_at
# ---------------------------------------------------------------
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


def _mint(api_keys_repo, users_repo, *, user_id="u-1", expires_at: Optional[str]):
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
        scopes=["messages:send", "usage:read-self"],
        expires_at=expires_at,
        created_by=user_id,
    )
    return item, plain


class TestAuthenticateApiKeyCarriesKeyExpiresAt:
    def test_key_with_no_expiry_carries_none(self, api_keys_repo, users_repo):
        from mvp.deps import _authenticate_api_key

        _, plain = _mint(api_keys_repo, users_repo, expires_at=None)
        user = _authenticate_api_key(plain)
        assert user.auth_kind == "api_key"
        assert user.key_expires_at is None

    def test_key_with_future_expiry_carries_the_exact_value(
        self, api_keys_repo, users_repo
    ):
        from mvp.deps import _authenticate_api_key

        future = (
            datetime.now(timezone.utc) + timedelta(days=30)
        ).isoformat()
        _, plain = _mint(api_keys_repo, users_repo, expires_at=future)
        user = _authenticate_api_key(plain)
        assert user.auth_kind == "api_key"
        assert user.key_expires_at == future

    def test_jwt_path_never_sets_key_expires_at(self):
        # Constructed the way `_resolve_current_user`'s JWT branch builds it
        # (see mvp/deps.py): auth_kind="jwt", key_scopes=None. key_expires_at
        # must default to None without a JWT caller ever needing to know the
        # field exists.
        user = AuthenticatedUser(
            user_id="u-jwt",
            email="jwt@example.com",
            org_id="default-org",
            roles=["user"],
            auth_kind="jwt",
        )
        assert user.key_expires_at is None


# ---------------------------------------------------------------
# Layer 2: GET /api/mvp/me/permissions reflects it, masked by auth_kind
# ---------------------------------------------------------------
@dataclass
class _FakeUser:
    user_id: str = "user-1"
    org_id: str = "acme-eng"
    email: str = "user@example.com"
    roles: list = None
    auth_kind: str = "jwt"
    key_scopes: list = None
    key_expires_at: Optional[str] = None

    def __post_init__(self):
        if self.roles is None:
            self.roles = ["user"]


@pytest.fixture
def client(monkeypatch):
    # Isolate this test from the DynamoDB-backed role -> permission lattice
    # (covered elsewhere); here we only care that me_permissions carries
    # key_expires_at through correctly.
    monkeypatch.setattr(me_module, "effective_permissions", lambda u: ["messages:send"])
    app = FastAPI()
    app.include_router(me_router)
    return app


def _client_for(app, user) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def test_api_key_with_expiry_is_reflected(client):
    future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    user = _FakeUser(auth_kind="api_key", key_scopes=["messages:send"], key_expires_at=future)
    resp = _client_for(client, user).get("/api/mvp/me/permissions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["auth_kind"] == "api_key"
    assert body["key_expires_at"] == future


def test_api_key_with_no_expiry_is_null(client):
    user = _FakeUser(auth_kind="api_key", key_scopes=["messages:send"], key_expires_at=None)
    resp = _client_for(client, user).get("/api/mvp/me/permissions")
    assert resp.status_code == 200, resp.text
    assert resp.json()["key_expires_at"] is None


def test_jwt_caller_never_sees_key_expires_at(client):
    # Even if something upstream mistakenly set key_expires_at on a JWT
    # subject, the response must mask it to None -- the same rule
    # key_scopes already follows for auth_kind != "api_key".
    user = _FakeUser(auth_kind="jwt", key_scopes=None, key_expires_at="2099-01-01T00:00:00+00:00")
    resp = _client_for(client, user).get("/api/mvp/me/permissions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["auth_kind"] == "jwt"
    assert body["key_scopes"] is None
    assert body["key_expires_at"] is None
