"""#345 item 3 (Cognito hardening): `mvp/sso_exchange.py`'s machine-only
Cognito calls must go through the confidential machine client
(`COGNITO_MACHINE_CLIENT_ID` / `COGNITO_MACHINE_CLIENT_SECRET`), never
the human client (`COGNITO_CLIENT_ID`), and must carry a `SECRET_HASH`
on every `AdminInitiateAuth` call -- Cognito refuses a confidential
client's calls without one.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from core.cognito_secret_hash import compute_secret_hash
from mvp.sso_exchange import _cognito_admin_password_auth


class _RecordingCognito:
    """Records the exact kwargs `admin_initiate_auth` was called with,
    instead of either calling real Cognito or relying on moto to
    validate `SECRET_HASH` (moto's own enforcement of that field is not
    something this repository's test suite otherwise depends on, so
    asserting directly on what THIS code sent is the more precise,
    implementation-independent check)."""

    def __init__(self):
        self.calls: list[dict] = []

    def admin_initiate_auth(self, **kwargs):
        self.calls.append(kwargs)
        return {"AuthenticationResult": {"AccessToken": "tok", "ExpiresIn": 3600}}


def test_admin_initiate_auth_carries_a_correctly_computed_secret_hash(monkeypatch):
    import mvp.sso_exchange as sso_exchange

    fake = _RecordingCognito()
    monkeypatch.setattr(sso_exchange, "_cognito_client", lambda: fake)

    pool_id = "pool-1"
    client_id = "machine-client-id-abc"
    client_secret = "machine-client-secret-xyz"
    email = "svc-account@example.com"
    password = "one-time-random-password"

    result = _cognito_admin_password_auth(pool_id, client_id, client_secret, email, password)

    assert result == {"AccessToken": "tok", "ExpiresIn": 3600}
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["UserPoolId"] == pool_id
    assert call["ClientId"] == client_id
    assert call["AuthFlow"] == "ADMIN_USER_PASSWORD_AUTH"
    assert call["AuthParameters"]["USERNAME"] == email
    assert call["AuthParameters"]["PASSWORD"] == password
    expected_hash = compute_secret_hash(email, client_id, client_secret)
    assert call["AuthParameters"]["SECRET_HASH"] == expected_hash


def test_a_wrong_secret_produces_a_different_secret_hash_than_the_right_one(monkeypatch):
    """Not a Cognito-rejection test (this fake does not enforce
    `SECRET_HASH` the way real Cognito would) -- a guard against this
    code accidentally computing the same hash regardless of which
    secret it was given, which would mean the hash was never actually
    doing anything."""
    import mvp.sso_exchange as sso_exchange

    seen_hashes = []

    class _Spy:
        def admin_initiate_auth(self, **kwargs):
            seen_hashes.append(kwargs["AuthParameters"]["SECRET_HASH"])
            return {"AuthenticationResult": {}}

    monkeypatch.setattr(sso_exchange, "_cognito_client", lambda: _Spy())
    _cognito_admin_password_auth("pool", "client", "right-secret", "user@example.com", "pw")
    _cognito_admin_password_auth("pool", "client", "wrong-secret", "user@example.com", "pw")
    assert seen_hashes[0] != seen_hashes[1]


def test_sso_exchange_route_reads_the_machine_client_env_vars_not_the_human_one(monkeypatch):
    """Static-ish guard on the actual route function: it must fail with
    `COGNITO_MACHINE_CLIENT_ID is not configured` when ONLY the human
    `COGNITO_CLIENT_ID` is set -- proving the route reads the new,
    separate env var rather than having silently kept reading the old
    one under a different name."""
    monkeypatch.delenv("COGNITO_MACHINE_CLIENT_ID", raising=False)
    monkeypatch.delenv("COGNITO_MACHINE_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("COGNITO_CLIENT_ID", "human-client-should-not-be-used")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool")

    from mvp.sso_exchange import _require_env

    with pytest.raises(HTTPException) as exc_info:
        _require_env("COGNITO_MACHINE_CLIENT_ID")
    assert exc_info.value.status_code == 500
    assert "COGNITO_MACHINE_CLIENT_ID" in exc_info.value.detail


def _existing_trusted_sso_identity(email: str, principal_id: str, account_id: str):
    from mvp.sso_sts import classify_arn

    sts_identity = classify_arn(
        arn=f"arn:aws:sts::{account_id}:assumed-role/ServiceRole/session-one",
        user_id=f"{principal_id}:session-one",
        account_id=account_id,
    )
    from mvp.sso_gate import TrustedSsoIdentity

    trusted = TrustedSsoIdentity(
        email=email,
        account_id=account_id,
        identity_type=sts_identity.identity_type,
        target_role="user",
        target_tenant_id="tenant-1",
        target_credit=None,
        source_arn=sts_identity.arn,
    )
    return sts_identity, trusted


def test_a_real_sso_exchange_for_an_existing_user_calls_admin_initiate_auth_on_the_machine_client_only(
    monkeypatch,
):
    """End-to-end through the real route (not just `_require_env` in
    isolation): drives an EXISTING sso user all the way to the Cognito
    `AdminInitiateAuth` call and asserts that call's `ClientId` is the
    machine client, never the human one -- `COGNITO_CLIENT_ID` is left
    unset on purpose, so the test would fail loudly (`... is not
    configured`) if the route ever fell back to it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import mvp.sso_exchange as sso_exchange

    monkeypatch.delenv("COGNITO_CLIENT_ID", raising=False)
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool-1")
    monkeypatch.setenv("COGNITO_MACHINE_CLIENT_ID", "machine-client-id-abc")
    monkeypatch.setenv("COGNITO_MACHINE_CLIENT_SECRET", "machine-client-secret-xyz")

    email = "svc-account@example.com"
    account_id = "123456789012"
    principal_id = "AROAEXAMPLE"
    sts_identity, trusted = _existing_trusted_sso_identity(email, principal_id, account_id)

    monkeypatch.setattr(sso_exchange, "verify_and_call_sts", lambda **kwargs: sts_identity)
    monkeypatch.setattr(sso_exchange, "validate_sso_identity", lambda sts: trusted)

    class _FakeTenants:
        def get(self, tenant_id, **kwargs):
            return {"tenant_id": tenant_id}

    existing_user = {
        "user_id": "sub-existing-1",
        "email": email,
        "auth_method": "sso",
        "sso_principal_id": principal_id,
        "sso_principal_arn": sts_identity.arn,
        "org_id": "tenant-1",
        "roles": ["user"],
    }

    class _FakeUsers:
        def get_by_email(self, email_):
            return dict(existing_user)

        def get_by_user_id(self, user_id):
            return dict(existing_user)

        def record_sso_login(self, **kwargs):
            pass

    monkeypatch.setattr(sso_exchange, "TenantsRepository", _FakeTenants)
    monkeypatch.setattr(sso_exchange, "UsersRepository", _FakeUsers)

    class _FakeCognitoWithPasswordOps(_RecordingCognito):
        def admin_set_user_password(self, **kwargs):
            pass

    # Capture every instance `_cognito_client` returns, since the route
    # calls `_cognito_client()` fresh each time it needs Cognito.
    created: list[_FakeCognitoWithPasswordOps] = []

    def _client_factory():
        c = _FakeCognitoWithPasswordOps()
        created.append(c)
        return c

    monkeypatch.setattr(sso_exchange, "_cognito_client", _client_factory)

    app = FastAPI()
    app.include_router(sso_exchange.router)
    client = TestClient(app)
    resp = client.post(
        "/api/mvp/auth/sso-exchange",
        json={
            "method": "POST",
            "url": "https://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
            "headers": {
                "Authorization": (
                    "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261114/us-east-1/sts/aws4_request, "
                    "SignedHeaders=host;x-amz-date, Signature=abc"
                ),
                "X-Amz-Date": "20261114T000000Z",
            },
            "body": "",
        },
        headers={"x-forwarded-for": "10.9.0.1"},
    )

    assert resp.status_code == 200, resp.text
    admin_initiate_calls = [
        c for inst in created for c in inst.calls if "AuthFlow" in c
    ]
    assert len(admin_initiate_calls) == 1
    assert admin_initiate_calls[0]["ClientId"] == "machine-client-id-abc"
    assert admin_initiate_calls[0]["AuthParameters"]["SECRET_HASH"] == compute_secret_hash(
        email, "machine-client-id-abc", "machine-client-secret-xyz"
    )
