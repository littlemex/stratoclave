"""With EXPOSE_TEMPORARY_PASSWORD on, the password goes to a person only."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mvp import admin_users
from mvp.deps import AuthenticatedUser


@pytest.mark.parametrize("kind, shown", [("jwt", True), ("api_key", False)])
def test_who_is_given_the_temporary_password(monkeypatch, kind, shown):
    monkeypatch.setenv("EXPOSE_TEMPORARY_PASSWORD", "true")
    cognito = MagicMock()
    cognito.admin_create_user.return_value = {
        "User": {"Attributes": [{"Name": "sub", "Value": "s"}]}}
    monkeypatch.setattr(admin_users, "_require_user_pool_id", lambda: "pool")
    monkeypatch.setattr(admin_users, "_cognito_client", lambda: cognito)
    for name in ("TenantsRepository", "UsersRepository", "UserTenantsRepository",
                 "log_audit_event"):
        monkeypatch.setattr(admin_users, name, MagicMock())
    actor = AuthenticatedUser(
        user_id="u", email="a@example.com", org_id="default-org", roles=["admin"],
        auth_kind=kind, key_scopes=["users:create"] if kind == "api_key" else None,
    )
    created = admin_users.create_user(
        admin_users.CreateUserRequest(email="n@example.com", role="user"), actor=actor)
    assert bool(created.temporary_password) is shown
