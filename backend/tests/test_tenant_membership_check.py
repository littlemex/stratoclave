"""littlemex/devbox#738: is a user id still an active member of the caller's tenant."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mvp.me as me_module
from mvp.authz import has_permission
from mvp.deps import AuthenticatedUser, get_current_user

LEADS = {"t-1": "u-lead", "t-2": "u-other"}
ROLES = {"u-lead": ["team_lead"], "u-other": ["team_lead"], "u-in": ["user"]}
ROWS = {("u-in", "t-1"): "active", ("u-gone", "t-1"): "archived", ("u-other", "t-2"): "active"}


class Memberships:
    def get(self, *, user_id, tenant_id, consistent_read=False):
        assert consistent_read, "a removal must be seen at once"
        return {"status": "active"} if ROWS.get((user_id, tenant_id)) == "active" else None


class Tenants:
    def get(self, tenant_id, *, consistent_read=False):
        assert consistent_read
        return {"team_lead_user_id": LEADS.get(tenant_id)} if tenant_id in LEADS else None


class Users:
    def get_by_user_id(self, user_id):
        return {"roles": ROLES[user_id]} if user_id in ROLES else None


def client(monkeypatch, scopes):
    monkeypatch.setattr(me_module, "UserTenantsRepository", Memberships)
    monkeypatch.setattr(me_module, "TenantsRepository", Tenants)
    monkeypatch.setattr(me_module, "UsersRepository", Users)
    monkeypatch.setattr("mvp.authz._get_permissions_for_role",
                        lambda role: ["members:read-own-tenant"] if role == "user" else [])
    app = FastAPI()
    app.include_router(me_module.router)
    who = AuthenticatedUser(user_id="svc", email="svc@example.com", org_id="t-1", roles=["user"],
                            raw_claims={}, auth_kind="api_key", key_scopes=scopes)
    app.dependency_overrides[get_current_user] = lambda: who
    return TestClient(app)


def test_only_an_active_member_of_the_callers_own_tenant_is_true(monkeypatch):
    c = client(monkeypatch, ["members:read-own-tenant"])
    for user_id, active in (("u-in", True), ("u-gone", False), ("u-other", False), ("nobody", False)):
        answer = c.get(f"/api/mvp/me/tenant-members/{user_id}")
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"user_id": user_id, "active": active, "lead": False, "tenant_id": "t-1"}


def test_the_lead_is_who_the_tenant_names_and_who_still_holds_the_role(monkeypatch):
    c = client(monkeypatch, ["members:read-own-tenant"])

    def lead(user_id):
        return c.get(f"/api/mvp/me/tenant-members/{user_id}").json()["lead"]

    assert lead("u-lead") is True                 # not a member, and leads all the same
    assert lead("u-other") is False               # leads another tenant
    monkeypatch.setitem(ROLES, "u-lead", ["user"])
    assert lead("u-lead") is False                # demoted while the tenant still names them


def test_a_key_without_the_scope_is_not_answered(monkeypatch):
    c = client(monkeypatch, ["messages:send"])
    assert c.get("/api/mvp/me/tenant-members/u-in").status_code == 403


def test_the_seeded_roles_grant_it():
    import json
    import pathlib

    roles = json.loads((pathlib.Path(__file__).resolve().parents[1] / "permissions.json").read_text())["roles"]
    for role in ("user", "team_lead"):
        assert "members:read-own-tenant" in roles[role]["permissions"]
    assert "members:*" in roles["admin"]["permissions"]
