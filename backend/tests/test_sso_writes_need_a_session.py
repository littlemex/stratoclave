"""Invites and trusted accounts decide who becomes whom at a later sign-in, so
every write to them takes a person, not an API key."""
from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mvp.admin_sso_invites as invites
import mvp.admin_trusted_accounts as accounts
import mvp.authz as authz
from mvp.deps import AuthenticatedUser, get_current_user

_PREFIXES = (invites.router.prefix, accounts.router.prefix)

_WRITES = sorted(
    (method, route.path)
    for router in (invites.router, accounts.router)
    for route in router.routes
    for method in route.methods - {"GET", "HEAD", "OPTIONS"}
)


def test_the_routes_covered():
    """A new write route shows up here, and in the test below, by itself."""
    invite, account = _PREFIXES
    assert _WRITES == [
        ("DELETE", f"{invite}/{{email}}"),
        ("DELETE", f"{account}/{{account_id}}"),
        ("PATCH", f"{account}/{{account_id}}"),
        ("POST", invite),
        ("POST", account),
    ]


@pytest.mark.parametrize("method, path", _WRITES)
def test_an_api_key_cannot_write(monkeypatch, method, path):
    def _touched(*_args, **_kwargs):
        raise AssertionError("storage was reached")

    for module in (invites, accounts):
        for name in ("SsoPreRegistrationsRepository", "TrustedAccountsRepository"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, _touched)
    monkeypatch.setattr(authz, "_get_permissions_for_role", lambda r: ["accounts:*"])
    actor = AuthenticatedUser(
        user_id="u", email="a@example.com", org_id="default-org", roles=["admin"],
        auth_kind="api_key",
        key_scopes=["accounts:create", "accounts:update", "accounts:delete"],
    )
    app = FastAPI()
    app.include_router(invites.router)
    app.include_router(accounts.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    r = TestClient(app, raise_server_exceptions=False).request(
        method, re.sub(r"\{[^}]+\}", "0" * 12, path),
        json={"email": "n@example.com", "account_id": "0" * 12,
              "allowed_role_patterns": ["*"], "invited_role": "user"})
    assert r.status_code == 403, r.text
    assert "interactive session" in r.text
