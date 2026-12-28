"""Making someone an admin takes an interactive session, whether it is done by
changing a role or by creating the user."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from mvp import admin_users
from mvp.deps import AuthenticatedUser


def _actor(kind):
    return AuthenticatedUser(
        user_id="u", email="a@example.com", org_id="default-org", roles=["admin"],
        auth_kind=kind, key_scopes=["users:create"] if kind == "api_key" else None,
    )


@pytest.fixture
def reached(monkeypatch):
    """Stops at the first step past the gates."""
    monkeypatch.setenv("ALLOW_ADMIN_CREATION", "true")
    monkeypatch.setenv("ENVIRONMENT", "development")

    def _stop():
        raise RuntimeError("past the gates")

    monkeypatch.setattr(admin_users, "_require_user_pool_id", _stop)


def _create(role, actor):
    return admin_users.create_user(
        admin_users.CreateUserRequest(email="n@example.com", role=role), actor=actor
    )


def test_an_api_key_cannot_create_an_admin(reached):
    with pytest.raises(HTTPException) as caught:
        _create("admin", _actor("api_key"))
    assert caught.value.status_code == 403
    assert "interactive session" in caught.value.detail


@pytest.mark.parametrize("role, kind", [("admin", "jwt"), ("user", "api_key")])
def test_other_creations_are_unchanged(reached, role, kind):
    with pytest.raises(RuntimeError, match="past the gates"):
        _create(role, _actor(kind))
