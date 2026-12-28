"""A key with a model allow list is a narrowed credential: whatever scopes it
inherited, it gets inference and self-service only."""
from __future__ import annotations

import pytest

from mvp.authz import ALL_SCOPES, user_has_permission
from mvp.deps import AuthenticatedUser

_ALLOWED = {
    "messages:send", "responses:send", "usage:read-self", "apikeys:derive-self",
    "apikeys:read-self", "apikeys:revoke-self", "apikeys:refresh-self",
}


def _admin_key(models):
    return AuthenticatedUser(
        user_id="u", email="a@example.com", org_id="o", roles=["admin"],
        auth_kind="api_key", key_scopes=list(ALL_SCOPES), key_models=models,
    )


@pytest.mark.parametrize("scope", ALL_SCOPES)
def test_a_model_limited_key_has_only_inference_and_self_service(scope, monkeypatch):
    monkeypatch.setattr("mvp.authz.has_permission", lambda roles, permission: True)
    assert user_has_permission(_admin_key(["m"]), scope) is (scope in _ALLOWED)


def test_an_unlimited_key_is_unchanged(monkeypatch):
    monkeypatch.setattr("mvp.authz.has_permission", lambda roles, permission: True)
    assert user_has_permission(_admin_key(None), "users:create")
