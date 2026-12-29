"""Limits that stop ordinary work default to generous figures, and each can be
tightened. Sign-in limits and the limits on derived keys are security guards and
keep their figures."""
from __future__ import annotations

import importlib

import pytest

RATE_DEFAULTS = {
    "API_KEY_DERIVE_RATE_LIMIT": ("STRATOCLAVE_API_KEY_DERIVE_RATE_LIMIT", "300/hour"),
    "API_KEY_REPLACE_RATE_LIMIT": ("STRATOCLAVE_API_KEY_REPLACE_RATE_LIMIT", "60/hour"),
    "API_KEY_ROTATE_RATE_LIMIT": ("STRATOCLAVE_API_KEY_ROTATE_RATE_LIMIT", "60/hour"),
    # Kept: a flood of sign-ins or of billing writes, and what a derived key may do.
    "BILLING_WRITE_RATE_LIMIT": ("BILLING_WRITE_RATE_LIMIT", "60/minute"),
    "LOGIN_RATE_LIMIT": ("AUTH_LOGIN_RATE_LIMIT", "10/minute"),
    "API_KEY_DERIVED_CALLER_RATE_LIMIT": (
        "STRATOCLAVE_API_KEY_DERIVED_CALLER_RATE_LIMIT", "10/hour"),
    "API_KEY_DERIVED_OWNER_RATE_LIMIT": (
        "STRATOCLAVE_API_KEY_DERIVED_OWNER_RATE_LIMIT", "300/hour"),
}


@pytest.fixture
def reload_after():
    """Put the modules back as the environment of the test run has them."""
    reloaded = []
    yield reloaded.append
    for module in reloaded:
        importlib.reload(module)


@pytest.mark.parametrize("name", RATE_DEFAULTS)
def test_the_default_and_the_override(name, monkeypatch, reload_after):
    import core.rate_limit as limits

    env, default = RATE_DEFAULTS[name]
    reload_after(limits)
    monkeypatch.delenv(env, raising=False)
    assert getattr(importlib.reload(limits), name) == default
    monkeypatch.setenv(env, "3/hour")
    assert getattr(importlib.reload(limits), name) == "3/hour"


@pytest.mark.parametrize("set_to, owner", [(None, 50), ("7", 7), ("0", 50), ("x", 50)])
def test_the_active_key_cap(set_to, owner, monkeypatch):
    from dynamo import api_keys

    if set_to is None:
        monkeypatch.delenv(api_keys.MAX_ACTIVE_KEYS_ENV, raising=False)
    else:
        monkeypatch.setenv(api_keys.MAX_ACTIVE_KEYS_ENV, set_to)
    assert api_keys._max_active_keys() == owner
    assert api_keys.MAX_ACTIVE_DERIVED_KEYS_PER_USER == 5


def test_the_fifty_first_key_is_refused(dynamodb_mock):
    from dynamo import ApiKeyLimitExceededError, ApiKeysRepository

    try:
        dynamodb_mock.create_table(
            TableName="stratoclave-api-keys",
            KeySchema=[{"AttributeName": "key_hash", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "key_hash", "AttributeType": "S"},
                                  {"AttributeName": "user_id", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{
                "IndexName": "user-id-index",
                "KeySchema": [{"AttributeName": "user_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"}}],
            BillingMode="PAY_PER_REQUEST")
    except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
        pass
    repo = ApiKeysRepository()

    def make():
        repo.create(user_id="u-cap", name="k", scopes=["messages:send"],
                    expires_at=None, created_by="u-cap")

    for _ in range(50):
        make()
    with pytest.raises(ApiKeyLimitExceededError):
        make()
