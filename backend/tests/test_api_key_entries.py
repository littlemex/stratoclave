"""A key limited to an entry (#487): `entries` narrows down a key's chain as scopes do, and the entry a request used is
read from the listener, so a private-only key copied off the private network is refused through CloudFront."""
# ruff: noqa: F811 -- the fixtures imported below are named again as test parameters
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tests.test_api_key_derive import tables, api_keys_repo, users_repo  # noqa: F401 -- fixtures


def _request(*ports):
    return Request({"type": "http", "headers": [(b"x-forwarded-port", p.encode()) for p in ports]})


@pytest.fixture
def both(monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_BOTH_CLOUDFRONT_PORT", "80")
    monkeypatch.setenv("STRATOCLAVE_PRIVATE_LISTENER_PORT", "443")


def _mint(api_keys_repo, users_repo, entries=None, derivations=0):
    users_repo.put_user(user_id="u-1", email="u-1@example.com", auth_provider="cognito",
                        auth_provider_user_id="u-1", org_id="default-org")
    return api_keys_repo.create(
        user_id="u-1", name="t", scopes=["messages:send", "apikeys:derive-self"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), created_by="u-1",
        derivations_remaining=derivations, entries=entries)


def _use(plain, *ports):
    from mvp import deps
    return deps.get_current_user(authorization=f"Bearer {plain}", x_api_key=None, request=_request(*ports))


def test_which_entry_a_request_used(both):
    from core.forwarded_port import request_entry
    assert request_entry(_request("443")) == "private"
    assert request_entry(_request("80")) == "cloudfront"
    for doubtful in ((), ("8443",), ("443", "80"), ("443", "443"), ("443,80",)):
        assert request_entry(_request(*doubtful)) is None, doubtful


def test_without_a_private_leg_everything_is_cloudfront(monkeypatch):
    monkeypatch.delenv("STRATOCLAVE_PRIVATE_LISTENER_PORT", raising=False)
    monkeypatch.delenv("STRATOCLAVE_BOTH_CLOUDFRONT_PORT", raising=False)
    from core.forwarded_port import request_entry
    assert request_entry(_request("443")) == "cloudfront"


def test_a_private_key_works_privately_and_nowhere_else(both, api_keys_repo, users_repo):
    _, plain = _mint(api_keys_repo, users_repo, entries=["private"])
    assert _use(plain, "443").user_id == "u-1"
    for ports in (("80",), (), ("443", "80")):
        with pytest.raises(HTTPException) as refused:
            _use(plain, *ports)
        assert refused.value.status_code == 403 and "entry" in refused.value.detail


def test_a_refused_use_changes_nothing(both, api_keys_repo, users_repo):
    item, plain = _mint(api_keys_repo, users_repo, entries=["private"])
    with pytest.raises(HTTPException):
        _use(plain, "80")
    assert not api_keys_repo.get_by_hash(item["key_hash"], consistent=True).get("last_used_at")


def test_a_caller_that_names_no_request_cannot_use_a_limited_key(both, api_keys_repo, users_repo):
    _, plain = _mint(api_keys_repo, users_repo, entries=["private"])
    from mvp import deps
    with pytest.raises(HTTPException) as refused:
        deps._resolve_current_user(f"Bearer {plain}", None)
    assert refused.value.status_code == 403


def test_a_key_without_the_attribute_is_as_before(both, api_keys_repo, users_repo):
    _, plain = _mint(api_keys_repo, users_repo)
    for ports in (("443",), ("80",), ()):
        assert _use(plain, *ports).key_entries is None


def test_a_child_inherits_and_an_ancestors_limit_binds_whatever_the_child_says(both, api_keys_repo, users_repo):
    parent, _ = _mint(api_keys_repo, users_repo, entries=["private"], derivations=2)
    kwargs = dict(parent_key_hash=parent["key_hash"], name="c", scopes=["messages:send"],
                  expires_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                  derivations_remaining=0, ephemeral=True)
    child, plain = api_keys_repo.derive(**kwargs)
    assert child["entries"] == ["private"]
    _, wider = api_keys_repo.derive(**kwargs, entries=["private", "cloudfront"])     # a row written wider anyway
    for key in (plain, wider):
        assert _use(key, "443").key_entries == ["private"]
        with pytest.raises(HTTPException):
            _use(key, "80")


@pytest.mark.parametrize("asked", [[], ["public"], ["private", "private2"]])
def test_an_unknown_or_empty_list_is_refused_at_the_request_model(asked):
    from pydantic import ValidationError

    from mvp.me_api_keys import CreateApiKeyRequest, DeriveApiKeyRequest
    for model in (CreateApiKeyRequest, DeriveApiKeyRequest):
        with pytest.raises(ValidationError):
            model(name="x", entries=asked)


def test_what_may_be_asked_for(monkeypatch):
    from mvp.me_api_keys import _resolve_entries
    monkeypatch.delenv("STRATOCLAVE_PRIVATE_LISTENER_PORT", raising=False)
    with pytest.raises(HTTPException) as refused:
        _resolve_entries(["private"], None)                  # no private entry here: the key could never be used
    assert refused.value.status_code == 422
    monkeypatch.setenv("STRATOCLAVE_PRIVATE_LISTENER_PORT", "443")
    assert _resolve_entries(None, None) is None
    assert _resolve_entries(None, ["private"]) == ["private"]                 # inherited
    assert _resolve_entries(["private"], None) == ["private"]                 # narrowed
    with pytest.raises(HTTPException):
        _resolve_entries(["private", "cloudfront"], ["private"])              # never widened


def test_a_list_shows_which_keys_are_limited(both, api_keys_repo, users_repo):
    from dynamo.api_keys import to_public_dict
    from mvp.me_api_keys import ApiKeySummary

    item, _ = _mint(api_keys_repo, users_repo, entries=["private"])
    assert ApiKeySummary(**to_public_dict(item)).model_dump()["entries"] == ["private"]


def test_a_cloudfront_only_key_is_refused_where_no_request_can_come_that_way(monkeypatch):
    from mvp.me_api_keys import _resolve_entries
    monkeypatch.setenv("STRATOCLAVE_PRIVATE_LISTENER_PORT", "443")
    monkeypatch.delenv("STRATOCLAVE_BOTH_CLOUDFRONT_PORT", raising=False)      # `private` entry mode
    with pytest.raises(HTTPException) as refused:
        _resolve_entries(["cloudfront"], None)
    assert refused.value.status_code == 422
    monkeypatch.setenv("STRATOCLAVE_BOTH_CLOUDFRONT_PORT", "80")               # `both`
    assert _resolve_entries(["cloudfront"], None) == ["cloudfront"]
