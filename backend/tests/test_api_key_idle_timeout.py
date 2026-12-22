"""Idle timeout for API keys, separate from the absolute `expires_at`.

An API key record already carries `last_used_at`, updated on every successful
authentication via `ApiKeysRepository.touch_last_used`, but nothing read that
field before this change — the only staleness check was the absolute
`expires_at`. This adds an opt-in `idle_timeout_minutes` that rejects a key
once that many minutes pass since its `last_used_at` (or `created_at` for a
key never used), on top of (not instead of) its absolute expiry.

The touch-and-check for a key that opted in happens in one atomic DynamoDB
conditional write (`ApiKeysRepository.touch_last_used_checked`), not a
read-then-separately-write pair. This does NOT close a race on idleness
itself: `last_used_at` only ever advances, so a read-time idle check that
passes implies the same write-time check also passes. What it genuinely
NARROWS (the fallback path below is a read then a separate write again, so
even that is only narrowed, not closed) is the window in which `revoked_at`
or a fixed `expires_at` can flip between this request's own read and its
touch, for a key that opted into idle timeout.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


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


_UNSET = object()


def _mint(
    api_keys_repo, users_repo, user_id="u-1", idle_timeout_minutes=None, expires_at=_UNSET
):
    """Mint a test key. `ApiKeysRepository.create` now refuses to store
    `idle_timeout_minutes` without an absolute `expires_at`, so whenever the
    caller leaves `expires_at` unset we supply a far-future one automatically
    if (and only if) an idle timeout was requested — a plain `_mint(...,
    idle_timeout_minutes=None)` call still gets `expires_at=None`, preserving
    the no-expiry key shape most of these tests are actually about."""
    users_repo.put_user(
        user_id=user_id,
        email=f"{user_id}@example.com",
        auth_provider="cognito",
        auth_provider_user_id=user_id,
        org_id="default-org",
    )
    if expires_at is _UNSET:
        expires_at = (
            _iso(datetime.now(timezone.utc) + timedelta(days=1))
            if idle_timeout_minutes is not None
            else None
        )
    item, plain = api_keys_repo.create(
        user_id=user_id,
        name="test",
        scopes=["messages:send"],
        expires_at=expires_at,
        created_by=user_id,
        idle_timeout_minutes=idle_timeout_minutes,
    )
    return item, plain


def _set_last_used_minutes_ago(api_keys_repo, key_hash, minutes):
    ts = _iso(datetime.now(timezone.utc) - timedelta(minutes=minutes))
    api_keys_repo._table.update_item(
        Key={"key_hash": key_hash},
        UpdateExpression="SET last_used_at = :t",
        ExpressionAttributeValues={":t": ts},
    )


def _set_created_at_minutes_ago(api_keys_repo, key_hash, minutes):
    ts = _iso(datetime.now(timezone.utc) - timedelta(minutes=minutes))
    api_keys_repo._table.update_item(
        Key={"key_hash": key_hash},
        UpdateExpression="SET created_at = :t REMOVE last_used_at",
        ExpressionAttributeValues={":t": ts},
    )


def _client_error(code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": code}}, "UpdateItem"
    )


class TestIdleTimeoutAtAuth:
    def test_key_is_rejected_after_window(self, api_keys_repo, users_repo):
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 6)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(plain)
        assert exc.value.status_code == 401
        # A-04-authn: opaque message, same as every other API-key 401.
        assert str(exc.value.detail) == "Invalid API key"

    def test_key_survives_inside_window(self, api_keys_repo, users_repo):
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 4)

        user = _authenticate_api_key(plain)
        assert user.user_id == "u-1"

    def test_absent_last_used_at_uses_created_at(self, api_keys_repo, users_repo):
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_created_at_minutes_ago(api_keys_repo, item["key_hash"], 6)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(plain)
        assert exc.value.status_code == 401

    def test_never_used_key_survives_inside_window_on_created_at(
        self, api_keys_repo, users_repo
    ):
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_created_at_minutes_ago(api_keys_repo, item["key_hash"], 4)

        user = _authenticate_api_key(plain)
        assert user.user_id == "u-1"

    def test_a_use_resets_the_window_so_the_key_survives_past_the_original_deadline(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """A sliding window, not a fixed one: using the key at minute 4
        (inside a 5-minute window) must keep it alive at minute 8 — past
        where the ORIGINAL last_used_at would have put the deadline.

        Without advancing the clock between the two authentications this
        test would pass even if the first touch wrote nothing at all, since
        4 minutes ago is still inside a 5-minute window either way. A fake,
        advanceable clock on mvp.deps is required to actually distinguish
        "the touch reset the window" from "the window was never anchored to
        anything in particular"."""
        import mvp.deps as deps_mod
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 4)

        t0 = datetime.now(timezone.utc)

        class _FixedDt(datetime):
            _now = t0

            @classmethod
            def now(cls, tz=None):
                return cls._now if tz is None else cls._now.astimezone(tz)

        monkeypatch.setattr(deps_mod, "datetime", _FixedDt)

        # At virtual time t0, last_used_at (real wall clock, ~t0) is well
        # inside the window — touches it, resetting last_used_at to ~t0.
        _authenticate_api_key(plain)

        # Advance the virtual clock by 4m30s. Had the window still been
        # anchored to the ORIGINAL last_used_at (4 minutes before t0, i.e.
        # ~t0 - 4m), it would now be ~8m30s stale — past a 5-minute window,
        # and this would raise. It survives only because the touch above
        # reset last_used_at to ~t0.
        _FixedDt._now = t0 + timedelta(minutes=4, seconds=30)
        user = _authenticate_api_key(plain)
        assert user.user_id == "u-1"

    def test_revoked_between_the_read_and_the_touch_is_rejected_opaquely(
        self, api_keys_repo, users_repo
    ):
        """End-to-end through _authenticate_api_key: the pre-check read sees
        a live key, but the atomic write's own re-check of revoked_at (not
        idleness — see module docstring) fails because the key was revoked in
        between. Must surface as the same opaque 401, never a 500 or a
        different message that would let a caller distinguish this from any
        other rejection reason."""
        from mvp.deps import _authenticate_api_key
        from dynamo import ApiKeysRepository

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)

        real_touch_checked = ApiKeysRepository.touch_last_used_checked

        def _revoke_then_touch(self, key_hash, **kwargs):
            api_keys_repo.revoke(key_hash, actor_user_id="u-1")
            return real_touch_checked(self, key_hash, **kwargs)

        with patch.object(
            ApiKeysRepository, "touch_last_used_checked", _revoke_then_touch
        ):
            with pytest.raises(HTTPException) as exc:
                _authenticate_api_key(plain)
        assert exc.value.status_code == 401
        assert str(exc.value.detail) == "Invalid API key"

    def test_none_means_no_idle_check(self, api_keys_repo, users_repo):
        """Regression: a key with idle_timeout_minutes unset (the default,
        and the shape of every key that existed before this change) must
        behave exactly as before, no matter how old last_used_at is."""
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=None)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 10_000)

        user = _authenticate_api_key(plain)
        assert user.user_id == "u-1"

    def test_zero_is_rejected_at_creation_not_read_as_disabled(
        self, api_keys_repo, users_repo
    ):
        """idle_timeout_minutes=0 must not be reachable at all: the request
        schema (ge=1) rejects it before it can be mistaken for "disabled"."""
        from mvp.me_api_keys import CreateApiKeyRequest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CreateApiKeyRequest(idle_timeout_minutes=0)

    def test_zero_is_rejected_at_creation_admin_model_too(
        self, api_keys_repo, users_repo
    ):
        from mvp.admin_api_keys import AdminCreateApiKeyRequest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AdminCreateApiKeyRequest(idle_timeout_minutes=0, expires_in_days=30)

    def test_zero_is_rejected_by_the_repository_too_not_only_pydantic(
        self, api_keys_repo, users_repo
    ):
        """Defense in depth: a direct caller of ApiKeysRepository.create
        bypassing the Pydantic request models must not be able to pass 0 and
        have it silently read as "disabled". mvp.deps._authenticate_api_key
        itself now checks `is not None` rather than truthiness, so even a 0
        that reached storage some other way would fail closed there too —
        this is the repository's own, independent defense."""
        users_repo.put_user(
            user_id="u-5",
            email="u5@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-5",
            org_id="default-org",
        )
        with pytest.raises(ValueError):
            api_keys_repo.create(
                user_id="u-5",
                name="test",
                scopes=["messages:send"],
                expires_at=None,
                created_by="u-5",
                idle_timeout_minutes=0,
            )

    def test_missing_expiry_is_rejected_by_the_repository_not_only_pydantic(
        self, api_keys_repo, users_repo
    ):
        """A SEPARATE check from the one above: a positive, otherwise-valid
        idle_timeout_minutes with no expires_at at all must also be refused
        here, not only by the Pydantic request-model validators (which see a
        request's raw expires_in_days/expires_in_minutes, never the
        expires_at a handler computes from them). The zero-check above raises
        on `idle_timeout_minutes <= 0` before ever reaching this branch, so it
        does not exercise this one — this test is what pins it."""
        users_repo.put_user(
            user_id="u-6",
            email="u6@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-6",
            org_id="default-org",
        )
        with pytest.raises(ValueError, match="idle_timeout_minutes requires an absolute expires_at"):
            api_keys_repo.create(
                user_id="u-6",
                name="test",
                scopes=["messages:send"],
                expires_at=None,
                created_by="u-6",
                idle_timeout_minutes=5,
            )

    def test_idle_timeout_does_not_override_absolute_expiry(
        self, api_keys_repo, users_repo
    ):
        """A key inside its idle window but past its absolute expires_at
        must still be rejected — idle timeout is additive, not a
        replacement for the existing check."""
        from mvp.deps import _authenticate_api_key

        users_repo.put_user(
            user_id="u-2",
            email="u2@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-2",
            org_id="default-org",
        )
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        item, plain = api_keys_repo.create(
            user_id="u-2",
            name="test",
            scopes=["messages:send"],
            expires_at=past,
            created_by="u-2",
            idle_timeout_minutes=60,
        )
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 1)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(plain)
        assert exc.value.status_code == 401

    def test_requires_an_absolute_expiry_at_creation_self_service(
        self, api_keys_repo, users_repo
    ):
        """Idle timeout is hygiene, not an attack control: it does nothing once
        whoever holds the key keeps using it. A key must not rely on it as its
        only ceiling, so creation requires an absolute expiry alongside it."""
        from mvp.me_api_keys import CreateApiKeyRequest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CreateApiKeyRequest(idle_timeout_minutes=5, expires_in_days=0)
        # Passes once an absolute expiry accompanies it, either form.
        CreateApiKeyRequest(idle_timeout_minutes=5, expires_in_days=30)
        CreateApiKeyRequest(
            idle_timeout_minutes=5, expires_in_days=0, ephemeral=True, expires_in_minutes=5
        )

    def test_requires_an_absolute_expiry_at_creation_self_service_expires_in_days_none(
        self, api_keys_repo, users_repo
    ):
        """`expires_in_days=None` (never set) is distinct from `expires_in_days=0`
        (explicitly "no expiry"), but both are equally not an absolute expiry —
        `bool(None)` and `bool(0)` are both False, so the validator must reject
        both the same way, not treat an unset field as somehow having passed."""
        from mvp.me_api_keys import CreateApiKeyRequest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CreateApiKeyRequest(idle_timeout_minutes=5, expires_in_days=None)

    def test_requires_an_absolute_expiry_at_creation_admin_on_behalf_of(
        self, api_keys_repo, users_repo
    ):
        from mvp.admin_api_keys import AdminCreateApiKeyRequest
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AdminCreateApiKeyRequest(idle_timeout_minutes=5, expires_in_days=0)
        AdminCreateApiKeyRequest(idle_timeout_minutes=5, expires_in_days=30)


class TestTouchLastUsedCheckedIsAtomic:
    """ApiKeysRepository.touch_last_used_checked directly: the conditional
    write that makes the re-check (of revoked_at/expires_at, not idleness —
    see the module docstring) and the touch a single atomic operation."""

    def test_succeeds_and_advances_last_used_at_inside_window(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=False, idle_deadline=deadline
        )
        assert ok is True
        refreshed = api_keys_repo.get_by_hash(item["key_hash"])
        assert refreshed["last_used_at"] > deadline

    def test_fails_closed_when_last_used_at_is_already_past_the_deadline(
        self, api_keys_repo, users_repo
    ):
        """The condition re-evaluates `last_used_at` at write time, against
        the same deadline the caller would have computed at read time — not a
        race (the two can never disagree on idleness, since `last_used_at`
        only advances), but the basic correctness the atomic write must still
        get right: a key already past its deadline must fail the write, not
        silently succeed."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 6)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=False, idle_deadline=deadline
        )
        assert ok is False

    def test_fails_closed_when_already_revoked(self, api_keys_repo, users_repo):
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")

        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=False, idle_deadline=None
        )
        assert ok is False

    def test_no_idle_deadline_and_not_revoked_succeeds(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=None)
        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=False, idle_deadline=None
        )
        assert ok is True

    def test_has_expiry_true_rejects_an_already_expired_key(
        self, api_keys_repo, users_repo
    ):
        """has_expiry=True must actually be exercised: a key whose expires_at
        has already passed must fail the write even with no idle_deadline."""
        users_repo.put_user(
            user_id="u-3",
            email="u3@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-3",
            org_id="default-org",
        )
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        item, _ = api_keys_repo.create(
            user_id="u-3",
            name="test",
            scopes=["messages:send"],
            expires_at=past,
            created_by="u-3",
            idle_timeout_minutes=None,
        )
        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=True, idle_deadline=None
        )
        assert ok is False

    def test_has_expiry_true_succeeds_before_expiry(self, api_keys_repo, users_repo):
        users_repo.put_user(
            user_id="u-4",
            email="u4@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-4",
            org_id="default-org",
        )
        future = _iso(datetime.now(timezone.utc) + timedelta(days=1))
        item, _ = api_keys_repo.create(
            user_id="u-4",
            name="test",
            scopes=["messages:send"],
            expires_at=future,
            created_by="u-4",
            idle_timeout_minutes=None,
        )
        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=True, idle_deadline=None
        )
        assert ok is True

    def test_exact_boundary_last_used_at_equal_to_deadline_is_idle(
        self, api_keys_repo, users_repo
    ):
        """The condition is a strict `>`, so a `last_used_at` exactly equal
        to the deadline counts as idle, not as surviving — the window is
        "more recent than N minutes ago", not "at least N minutes ago"."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="SET last_used_at = :t",
            ExpressionAttributeValues={":t": deadline},
        )

        ok = api_keys_repo.touch_last_used_checked(
            item["key_hash"], has_expiry=False, idle_deadline=deadline
        )
        assert ok is False

    def test_nonexistent_key_hash_fails_and_creates_no_ghost_row(
        self, api_keys_repo, users_repo
    ):
        """attribute_exists(key_hash) must stop the conditional UpdateItem
        from upserting a phantom {key_hash, last_used_at} row for a key_hash
        that was never created — every other clause is vacuously true
        against a non-existent item."""
        ok = api_keys_repo.touch_last_used_checked(
            "nonexistent-key-hash", has_expiry=False, idle_deadline=None
        )
        assert ok is False
        assert api_keys_repo.get_by_hash("nonexistent-key-hash") is None

    def test_upper_bound_is_accepted_one_past_it_is_rejected_at_creation(
        self, api_keys_repo, users_repo
    ):
        from mvp.me_api_keys import CreateApiKeyRequest, IDLE_TIMEOUT_MAX_MINUTES
        from pydantic import ValidationError

        CreateApiKeyRequest(
            idle_timeout_minutes=IDLE_TIMEOUT_MAX_MINUTES, expires_in_days=90
        )
        with pytest.raises(ValidationError):
            CreateApiKeyRequest(
                idle_timeout_minutes=IDLE_TIMEOUT_MAX_MINUTES + 1, expires_in_days=90
            )


class TestTouchLastUsedCheckedErrorHandling:
    """The three DynamoDB outcomes `touch_last_used_checked` must never
    collapse into one branch: a failed condition IS the answer; a transient
    fault falls back to a fresh read; anything else (a deploy mistake) must
    propagate rather than be silently treated as a successful touch."""

    def test_access_denied_is_not_silently_treated_as_a_successful_touch(
        self, api_keys_repo, users_repo
    ):
        """A permissions/config mistake (AccessDenied, ValidationException,
        ...) must surface, not be folded into the transient-fault fallback.
        Swallowing it would not disable idle-timeout checking — the
        read-time pre-check in `_authenticate_api_key` still enforces
        idleness independently — it would instead freeze `last_used_at`,
        so a later request's own read-time check would wrongly reject an
        actively-used key as idle."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table, "update_item", side_effect=_client_error("AccessDeniedException")
        ):
            with pytest.raises(ClientError):
                api_keys_repo.touch_last_used_checked(
                    item["key_hash"], has_expiry=False, idle_deadline=deadline
                )

    def test_transport_level_fault_also_falls_back_not_just_client_error(
        self, api_keys_repo, users_repo
    ):
        """BotoCoreError (connection failure, read timeout, ...) is a
        different exception hierarchy from ClientError and carries no
        Error/Code to inspect — it must still take the transient-fault
        fallback path, not propagate uncaught out of authentication."""
        from botocore.exceptions import EndpointConnectionError

        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=EndpointConnectionError(endpoint_url="https://example.invalid"),
        ):
            ok = api_keys_repo.touch_last_used_checked(
                item["key_hash"], has_expiry=False, idle_deadline=deadline
            )
        assert ok is True

    def test_non_transient_botocore_error_propagates_not_a_fallback(
        self, api_keys_repo, users_repo
    ):
        """Not every BotoCoreError is transient: ParamValidationError (a bad
        request shape — a deploy/code mistake, never a retryable blip) is
        deliberately excluded from `_TRANSIENT_BOTOCORE_ERRORS` and must
        propagate out of touch_last_used_checked uncaught, the same as an
        AccessDeniedException ClientError does."""
        from botocore.exceptions import ParamValidationError

        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=ParamValidationError(report="bad param"),
        ):
            with pytest.raises(ParamValidationError):
                api_keys_repo.touch_last_used_checked(
                    item["key_hash"], has_expiry=False, idle_deadline=deadline
                )

    def test_transient_fault_falls_back_to_a_fresh_read_not_the_stale_one(
        self, api_keys_repo, users_repo
    ):
        """A throttling/transient DynamoDB error on the conditional write must
        not lock out an otherwise-valid key — but the fallback must judge on a
        FRESH read, not just trust the caller's earlier read blindly: here the
        key is revoked after the caller's read but before the throttled write,
        so the fresh-read fallback must still reject it."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ThrottlingException"),
        ):
            ok = api_keys_repo.touch_last_used_checked(
                item["key_hash"], has_expiry=False, idle_deadline=deadline
            )
        assert ok is False

    def test_transient_fault_fallback_succeeds_on_a_genuinely_valid_key(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ProvisionedThroughputExceededException"),
        ):
            ok = api_keys_repo.touch_last_used_checked(
                item["key_hash"], has_expiry=False, idle_deadline=deadline
            )
        assert ok is True

    def test_fallback_read_failure_raises_unavailable_not_a_verdict(
        self, api_keys_repo, users_repo
    ):
        """If the conditional write AND the fallback read both fail, there is
        no basis to say the key is valid or invalid — it must raise rather
        than guess either way."""
        from dynamo import IdleTimeoutCheckUnavailable

        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ThrottlingException"),
        ), patch.object(
            api_keys_repo._table,
            "get_item",
            side_effect=_client_error("ThrottlingException"),
        ):
            with pytest.raises(IdleTimeoutCheckUnavailable):
                api_keys_repo.touch_last_used_checked(
                    item["key_hash"], has_expiry=False, idle_deadline=deadline
                )

    def test_unavailable_check_surfaces_as_503_not_the_opaque_401(
        self, api_keys_repo, users_repo
    ):
        """At the authentication layer, an unavailable check must not be
        folded into the opaque 401 used for every other rejection reason —
        that would falsely claim the key was checked and found invalid."""
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)

        with patch.object(
            api_keys_repo.__class__,
            "touch_last_used_checked",
            # AccessDeniedException, not a transient code: the real method
            # (see TestTouchLastUsedCheckedErrorHandling) lets this kind of
            # error propagate rather than catching it, so this is the error
            # deps.py must itself see and must not misread as a 401.
            side_effect=ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "x"}}, "UpdateItem"
            ),
        ):
            # A propagated, uncaught ClientError must not be treated as a
            # 401 either — it is a bug, not a verdict about the key.
            with pytest.raises(ClientError):
                _authenticate_api_key(plain)

        from dynamo import IdleTimeoutCheckUnavailable

        with patch.object(
            api_keys_repo.__class__,
            "touch_last_used_checked",
            side_effect=IdleTimeoutCheckUnavailable("both the write and the fallback read failed"),
        ):
            with pytest.raises(HTTPException) as exc:
                _authenticate_api_key(plain)
        assert exc.value.status_code == 503

    def test_transient_fault_fallback_rejects_specifically_for_idleness(
        self, api_keys_repo, users_repo
    ):
        """The other fallback tests only exercise revoke-during-fallback or
        a clean success — none of them prove the fallback's OWN idle check
        (as opposed to the revoked/expiry checks) actually rejects a key
        that is simply too idle, evaluated against the fresh read."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _set_last_used_minutes_ago(api_keys_repo, item["key_hash"], 6)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ThrottlingException"),
        ):
            ok = api_keys_repo.touch_last_used_checked(
                item["key_hash"], has_expiry=False, idle_deadline=deadline
            )
        assert ok is False

    def test_transport_level_fault_on_the_fallback_read_also_raises_unavailable(
        self, api_keys_repo, users_repo
    ):
        """BotoCoreError-flavored faults were only exercised on the main
        conditional write (test_fallback_read_failure_raises_unavailable_not_a_verdict
        uses ClientError for both legs). The fallback GetItem can fail the
        same transport-level way the UpdateItem can, and must raise
        IdleTimeoutCheckUnavailable rather than propagate uncaught or guess
        a verdict."""
        from botocore.exceptions import EndpointConnectionError
        from dynamo import IdleTimeoutCheckUnavailable

        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ThrottlingException"),
        ), patch.object(
            api_keys_repo._table,
            "get_item",
            side_effect=EndpointConnectionError(endpoint_url="https://example.invalid"),
        ):
            with pytest.raises(IdleTimeoutCheckUnavailable):
                api_keys_repo.touch_last_used_checked(
                    item["key_hash"], has_expiry=False, idle_deadline=deadline
                )

    def test_access_denied_on_the_fallback_read_propagates_not_a_503(
        self, api_keys_repo, users_repo
    ):
        """The fallback's own GetItem must classify its ClientError the same
        way the main write does: a transient code falls back further (there
        is none to fall back to here, so it raises IdleTimeoutCheckUnavailable
        for a transient code), but a permissions/config mistake must
        propagate as itself, not be swallowed into a generic 503-shaped
        IdleTimeoutCheckUnavailable that would hide a deploy bug."""
        item, _ = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        deadline = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))

        with patch.object(
            api_keys_repo._table,
            "update_item",
            side_effect=_client_error("ThrottlingException"),
        ), patch.object(
            api_keys_repo._table,
            "get_item",
            side_effect=_client_error("AccessDeniedException"),
        ):
            with pytest.raises(ClientError):
                api_keys_repo.touch_last_used_checked(
                    item["key_hash"], has_expiry=False, idle_deadline=deadline
                )


class TestIdleTimeoutRouteLevel:
    """Repository-level coverage above proves `idle_timeout_minutes` is
    stored and enforced; these prove it also survives the actual HTTP
    handler and its DynamoDB Decimal round-trip, not just the repository
    called directly from a test."""

    def test_list_endpoint_returns_idle_timeout_minutes_as_a_plain_int(
        self, api_keys_repo, users_repo
    ):
        """DynamoDB returns numeric attributes as Decimal. `mvp.deps` already
        has to Decimal-cast it before `timedelta(minutes=...)` — this proves
        the same value survives the OTHER read path, `to_public_dict` through
        the `GET /api/mvp/me/api-keys` list handler, as a plain `int` a
        Pydantic response model and a JSON client can both use directly."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from mvp import authz
        from mvp.deps import AuthenticatedUser, get_current_user
        from mvp.me_api_keys import router

        item, _plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=42)

        authz_patch = patch.object(
            authz, "user_has_permission", lambda user, scope: scope == "apikeys:read-self"
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
            user_id="u-1",
            email="u-1@example.com",
            org_id="default-org",
            roles=["user"],
            raw_claims={},
            auth_kind="cognito",
        )
        with authz_patch:
            resp = TestClient(app).get("/api/mvp/me/api-keys")
        assert resp.status_code == 200
        body = resp.json()
        matching = [k for k in body["keys"] if k["key_id"] == item["key_id"]]
        assert len(matching) == 1
        assert matching[0]["idle_timeout_minutes"] == 42
        assert isinstance(matching[0]["idle_timeout_minutes"], int)


class TestIdleTimeoutWithRotation:
    """Idle timeout is a policy of the key's LINEAGE (carried forward by
    `ApiKeysRepository.rotate()`, same as `scopes` and `rotation_ttl_days`),
    not of one physical secret -- see CONTRACTS.md C6.16 and #349's C6.15.
    These pin the two things a 2026-12-22 review round found wrong with a
    first draft of that integration: the carry-forward itself, and the
    ORDER `mvp.deps._authenticate_api_key` must check idle timeout relative
    to #349's PENDING-candidate reuse/promotion state machine."""

    def test_rotation_carries_forward_idle_timeout_and_the_new_key_works(
        self, api_keys_repo, users_repo
    ):
        """Rotating an idle-timeout-protected key must not silently drop
        that protection on the successor -- and the successor must still
        authenticate normally (and keep authenticating, last_used_at
        advancing) once it is actually used."""
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _old, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])

        assert new_item["idle_timeout_minutes"] == 5

        user = _authenticate_api_key(new_plain)
        assert user.user_id == "u-1"
        promoted = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert promoted["state"] == "active"

        # A second use, immediately after, must also succeed -- the first
        # use's touch advanced last_used_at, so the new key's own idle
        # clock is alive, not frozen at its mint time.
        user2 = _authenticate_api_key(new_plain)
        assert user2.user_id == "u-1"

    def test_an_idle_pending_candidate_is_rejected_without_promoting_or_killing_the_still_live_predecessor(
        self, api_keys_repo, users_repo
    ):
        """The bug a 2026-12-22 review round found: `idle_timeout_minutes`
        can be shorter than PENDING_WINDOW_MINUTES (60), and a PENDING
        candidate's own idle clock runs from its `created_at` (it has no
        `last_used_at` until first used) -- so presenting it for the first
        time just past that shorter window must reject it WITHOUT first
        promoting it. Promoting it first and only then rejecting it as idle
        would have revoked the still-live, possibly still-in-active-use
        predecessor and left the lineage with nothing that still
        authenticates at all."""
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _old, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _set_created_at_minutes_ago(api_keys_repo, new_item["key_hash"], 6)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(new_plain)
        assert exc.value.status_code == 401
        assert str(exc.value.detail) == "Invalid API key"

        # Not promoted: the PENDING candidate's own row is untouched.
        candidate = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert candidate["state"] == "pending"
        assert not candidate.get("revoked_at")

        # Not killed: the predecessor the caller is still holding keeps
        # working -- it was never promoted-over, so it was never revoked.
        predecessor = api_keys_repo.get_by_hash(item["key_hash"])
        assert not predecessor.get("revoked_at")
        user = _authenticate_api_key(plain)
        assert user.user_id == "u-1"

    def test_an_idle_abandoned_candidate_still_triggers_reuse_detection(
        self, api_keys_repo, users_repo
    ):
        """Idle timeout must not short-circuit #349's reuse detection:
        presenting a PENDING candidate that is BOTH idle AND abandoned (a
        newer rotation has already promoted past it) must still be treated
        as reuse -- not silently swallowed into a plain "idle_timeout" 401
        with no containment action."""
        from mvp.deps import _authenticate_api_key

        item, plain = _mint(api_keys_repo, users_repo, idle_timeout_minutes=5)
        _old_b, b_item, b_plain = api_keys_repo.rotate(item["key_hash"])
        # A second rotation before B is ever confirmed abandons it -- the
        # pointer's pending_key_hash moves to C; B's own row is untouched
        # (see rotate()'s own docstring), and A (the original tip) is still
        # live, since current_key_hash only ever moves at promotion.
        _old_c, c_item, c_plain = api_keys_repo.rotate(item["key_hash"])

        # C's first use promotes it: A is cut to "rotated", C becomes the
        # new live tip. B is now abandoned AND its own parent (A) is no
        # longer the tip -- the "reuse past the point anything moved" shape,
        # not a benign retry.
        _authenticate_api_key(c_plain)
        c_promoted = api_keys_repo.get_by_hash(c_item["key_hash"])
        assert c_promoted["state"] == "active"

        # Make B idle too, so this exercises BOTH conditions at once.
        _set_created_at_minutes_ago(api_keys_repo, b_item["key_hash"], 6)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(b_plain)
        assert exc.value.status_code == 401

        # Reuse detection fired: the live tip (C) was killed as
        # containment, not left alone because B merely "looked idle".
        c_after = api_keys_repo.get_by_hash(c_item["key_hash"])
        assert c_after.get("revoked_at"), (
            "an idle-and-abandoned PENDING candidate must still trigger "
            "the reuse-detection kill, not be swallowed by the idle check"
        )
