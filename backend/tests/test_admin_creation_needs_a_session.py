"""Making someone an admin takes an interactive session, whether it is done by
changing a role or by creating the user."""
from __future__ import annotations

import pytest
from dataclasses import replace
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


@pytest.mark.parametrize("role, kind, blocked", [
    ("admin", "api_key", True), ("team_lead", "api_key", True),
    ("user", "api_key", False), ("admin", "jwt", False),
])
def test_a_role_change_through_the_tenant_route(monkeypatch, role, kind, blocked):
    """The route moves a user and may set their role on the way."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import mvp.authz as authz
    from mvp.deps import get_current_user

    class _Users:
        def get_by_user_id(self, user_id):
            return {"user_id": user_id, "org_id": "old", "roles": ["user"]}

        def update_roles(self, *args, **kwargs):
            raise RuntimeError("past the gates")

    class _Tenants:
        def get(self, tenant_id):
            return {"tenant_id": tenant_id}

    monkeypatch.setattr(admin_users, "UsersRepository", _Users)
    monkeypatch.setattr(admin_users, "TenantsRepository", _Tenants)
    monkeypatch.setattr(admin_users, "UserTenantsRepository", lambda: None)
    monkeypatch.setattr(authz, "_get_permissions_for_role", lambda r: ["users:*"])
    actor = _actor(kind)
    if kind == "api_key":
        actor = replace(actor, key_scopes=["users:assign-tenant"])
    app = FastAPI()
    app.include_router(admin_users.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    r = TestClient(app, raise_server_exceptions=False).put(
        "/api/mvp/admin/users/other/tenant", json={"tenant_id": "new", "new_role": role})
    if blocked:
        assert r.status_code == 403, r.text
        assert "interactive session" in r.text
    elif role == "admin":
        assert r.status_code == 500  # reached the role write
    else:
        assert r.status_code != 403, r.text  # no role change to refuse


def test_an_api_key_cannot_create_a_team_lead(reached):
    with pytest.raises(HTTPException) as caught:
        _create("team_lead", _actor("api_key"))
    assert caught.value.status_code == 403
