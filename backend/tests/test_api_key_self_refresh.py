"""Self-service ROTATION of an API key's own secret (#345, item 1).

A key that is about to hit its `expires_at` previously had no way to keep
working except being re-minted through a human Cognito login -- the whole
point of this endpoint is to make that re-login unnecessary for an
automated caller. The call is authenticated AS the key itself (bearer
auth, `auth_kind == "api_key"`), scoped to `apikeys:refresh-self`, and it
only ever rotates the CALLING key -- there is no path parameter naming a
different key, so a key can never rotate another key even if it somehow
learned that key's id.

This endpoint originally re-anchored the SAME secret's `expires_at`
forward in place ("extension"). A security review (2026-12-22) found two
problems with that design:

  1. `ApiKeysRepository.refresh_expiry` never checked whether the calling
     key was `ephemeral`. Ephemeral wrapper keys (minted by `stratoclave
     claude`, P1-B) are cap-exempt from `MAX_ACTIVE_KEYS_PER_USER` and are
     meant to die with their child process inside a 60-minute window --
     but with `apikeys:refresh-self` reachable and no ephemeral check, one
     could extend itself to the 3650-day ceiling, defeating its own design
     limit entirely.
  2. Even with that gap closed, extending the SAME secret in place means a
     leaked copy of it stays valid for as long as the legitimate holder
     keeps extending it. Documenting that as a "residual risk" is a
     workaround, not a fix.

The endpoint now ROTATES instead: `ApiKeysRepository.rotate()` revokes the
calling key and puts a brand-new key_hash/key_id/plaintext in the SAME
`TransactWriteItems`, carrying over `user_id`/`scopes`/`created_by` and a
stable `lineage_id`. Ephemeral keys are refused outright -- they are never
refreshable or rotatable. A leaked copy of a rotated-away secret is
contained by reuse detection (`revoke_lineage_head()`, a round-2 redesign
-- see `ApiKeysRepository.rotate()`'s docstring and
`docs/design/CONTRACTS.md` C6.15 for exactly what this can and cannot
guarantee, including why it does not fully mirror AWS IAM's own rotation
guidance and why the bound is "until the next rotation" only for a
lineage that keeps rotating, not an unconditional ceiling).

Rotation is additive scope-wise: it does not grant `apikeys:create-self`,
so a key that can rotate itself still cannot mint more keys.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from dynamo import ApiKeysRepository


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


def _mint(
    api_keys_repo,
    users_repo,
    user_id="u-1",
    expires_at=None,
    scopes=None,
    ephemeral=False,
):
    users_repo.put_user(
        user_id=user_id,
        email=f"{user_id}@example.com",
        auth_provider="cognito",
        auth_provider_user_id=user_id,
        org_id="default-org",
    )
    item, plain = api_keys_repo.create(
        user_id=user_id,
        name="test",
        scopes=scopes or ["messages:send", "apikeys:refresh-self"],
        expires_at=expires_at,
        created_by=user_id,
        ephemeral=ephemeral,
    )
    return item, plain


class TestRotateRepository:
    """ApiKeysRepository.rotate() directly."""

    def test_rotates_to_a_new_secret_and_revokes_the_old(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is not None
        old, new_item, new_plain = result

        assert old["key_hash"] == item["key_hash"]
        assert new_item["key_hash"] != item["key_hash"]
        assert new_plain != plain

        # The OLD secret is revoked -- it no longer authenticates.
        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread["revoked_at"] is not None

        # The NEW secret is live, with the new expiry.
        new_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert new_reread is not None
        assert new_reread.get("revoked_at") is None
        assert new_reread["expires_at"] == later

    def test_ephemeral_keys_are_never_rotatable(self, api_keys_repo, users_repo):
        """The security bug this rewrite closes: an ephemeral wrapper key
        (cap-exempt, minutes-level TTL by design) must be refused outright
        -- not merely bounded -- or it could use rotation to outlive its
        own child-process lifetime indefinitely, the same way the original
        `refresh_expiry` let it extend to the 3650-day ceiling."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:refresh-self"],
            ephemeral=True,
        )
        assert item["ephemeral"] is True
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is None
        # Refused, not merely bounded: the ephemeral key is untouched.
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None
        assert reread["expires_at"] == soon

    def test_fails_on_an_already_expired_key(self, api_keys_repo, users_repo):
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=past)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is None
        # Still expired, not silently revived via a new secret.
        assert api_keys_repo.get_by_hash(item["key_hash"])["expires_at"] == past

    def test_fails_on_a_revoked_key(self, api_keys_repo, users_repo):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is None

    def test_fails_on_a_nonexistent_key_hash(self, api_keys_repo, users_repo):
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        result = api_keys_repo.rotate("nonexistent-key-hash", new_expires_at=later)
        assert result is None

    def test_rotating_a_key_with_no_expiry_still_works(
        self, api_keys_repo, users_repo
    ):
        """Rotation is secret hygiene, not just an expiry mechanism: a key
        minted with no absolute expiry can still rotate -- unlike the old
        `refresh_expiry`, which refused unless an expiry already existed."""
        item, _ = _mint(api_keys_repo, users_repo, expires_at=None)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is not None
        _, new_item, _ = result
        assert new_item["expires_at"] == later

    def test_new_item_carries_over_user_scopes_and_created_by(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            scopes=["messages:send", "apikeys:refresh-self", "usage:read-self"],
        )
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert new_item["user_id"] == item["user_id"]
        assert set(new_item["scopes"]) == set(item["scopes"])
        assert new_item["created_by"] == item["created_by"]
        assert new_item["ephemeral"] is False

    def test_lineage_id_is_stable_across_multiple_rotations(
        self, api_keys_repo, users_repo
    ):
        """`lineage_id` is the handle that survives any number of rotations
        even though `key_hash`/`key_id` churn every time -- without it, an
        operator has no way to tell that two different secrets, minted
        minutes apart, belong to the same long-lived automated identity.
        Round-2 hardening: `create()` now mints `lineage_id` itself (a
        UUID), not just `rotate()`'s old key_id/key_hash fallback, so it
        is already present on the very first key, before any rotation."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        assert item.get("lineage_id")
        first_later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        _, gen2, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=first_later)

        second_later = _iso(datetime.now(timezone.utc) + timedelta(days=20))
        _, gen3, _ = api_keys_repo.rotate(gen2["key_hash"], new_expires_at=second_later)

        assert gen2["lineage_id"] == item["lineage_id"]
        assert gen3["lineage_id"] == gen2["lineage_id"]
        assert gen2["key_hash"] != gen3["key_hash"]

    def test_rotate_upserts_the_lineage_pointer_to_the_new_head(
        self, api_keys_repo, users_repo
    ):
        """The O(1) replacement for the round-1 `rotated_to` hop-chase: a
        dedicated lineage-pointer row whose `current_key_hash` always names
        the live tip, upserted transactionally by every rotation (see
        `revoke_lineage_head()`)."""
        from dynamo.api_keys import _lineage_pointer_key

        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        _, gen2, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        pointer = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(item["lineage_id"])}
        ).get("Item")
        assert pointer is not None
        assert pointer["current_key_hash"] == gen2["key_hash"]
        assert pointer["record_type"] == "lineage_pointer"

        even_later = _iso(datetime.now(timezone.utc) + timedelta(days=20))
        _, gen3, _ = api_keys_repo.rotate(gen2["key_hash"], new_expires_at=even_later)
        pointer_again = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(item["lineage_id"])}
        ).get("Item")
        assert pointer_again["current_key_hash"] == gen3["key_hash"]

    def test_lineage_pointer_rows_are_excluded_from_list_all(
        self, api_keys_repo, users_repo
    ):
        """`list_all()` is the admin "every key" listing -- a pointer row
        is bookkeeping, not a key anyone issued, and must never surface
        there (it also lacks the shape `ApiKeySummary` expects)."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        items, _ = api_keys_repo.list_all(limit=100)
        hashes = {it.get("key_hash") for it in items}
        for it in items:
            assert it.get("record_type") != "lineage_pointer"
        assert item["key_hash"] in hashes


class TestLineageAbsoluteCeiling:
    """Coordinator finding (2026-12-22, after round 3): both Fable review
    rounds flagged the uncapped lineage lifetime as a "should fix" and
    accepted leaving it documented-but-unfixed -- the coordinator
    correctly rejected that. As long as a lineage can rotate forever,
    "contained until the next rotation" never actually becomes a real
    bound: a leaker holding `apikeys:refresh-self` can keep re-rotating
    the SAME lineage to a fresh ceiling indefinitely. Every lineage now
    gets an absolute `not_after`, fixed once at the FIRST key's creation
    time and carried forward UNCHANGED by every rotation afterward:
    `rotate()` caps the new secret's `expires_at` to
    `min(requested, not_after)` and refuses outright once `not_after`
    itself has passed -- the only way past that point is a brand-new
    `create()` call (a human Cognito login), which starts a brand-new
    lineage with its own fresh ceiling."""

    def _force_not_after(self, api_keys_repo, key_hash, not_after_iso):
        """Test-only helper: directly overwrite `not_after` on a row to
        simulate a lineage that is near, or past, its ceiling, without
        waiting out the real ~10-year default end to end."""
        api_keys_repo._table.update_item(
            Key={"key_hash": key_hash},
            UpdateExpression="SET not_after = :na",
            ExpressionAttributeValues={":na": not_after_iso},
        )

    def test_create_sets_an_absolute_not_after(self, api_keys_repo, users_repo):
        item, _ = _mint(api_keys_repo, users_repo, expires_at=None)
        assert item.get("not_after")
        assert item["not_after"] > item["created_at"]

    def test_repeated_rotation_never_exceeds_the_lineages_not_after(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        # Pin the ceiling to something reachable within this test: 60 days
        # from creation, instead of waiting out the real ~10-year default.
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=60))
        self._force_not_after(api_keys_repo, item["key_hash"], not_after)

        current_hash = item["key_hash"]
        for _ in range(5):
            # Each rotation REQUESTS 3650 days (the per-request maximum,
            # far past the 60-day ceiling) -- the stored expiry must never
            # exceed the lineage's own `not_after` regardless of what is
            # requested.
            requested = _iso(datetime.now(timezone.utc) + timedelta(days=3650))
            _, new_item, _ = api_keys_repo.rotate(current_hash, new_expires_at=requested)
            assert new_item["expires_at"] <= not_after
            assert new_item["not_after"] == not_after
            current_hash = new_item["key_hash"]

    def test_rotate_is_refused_once_not_after_has_passed(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        past_not_after = _iso(datetime.now(timezone.utc) - timedelta(seconds=1))
        self._force_not_after(api_keys_repo, item["key_hash"], past_not_after)

        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is None
        # Untouched: refused outright, same as any other rotate() refusal.
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None

    def test_rotate_with_no_expiry_requested_is_still_capped_to_not_after(
        self, api_keys_repo, users_repo
    ):
        """`ApiKeysRepository.rotate()`'s own signature allows
        `new_expires_at=None` (no expiry) even though the public
        `/refresh` route never sends it (`RefreshApiKeyRequest.
        expires_in_days` has `ge=1`) -- a no-expiry REQUEST means "the
        caller is not asking for a ceiling", not "ignore the lineage's
        own ceiling"."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=60))
        self._force_not_after(api_keys_repo, item["key_hash"], not_after)

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=None)
        assert new_item["expires_at"] == not_after

    def test_legacy_row_without_not_after_gets_one_backfilled_from_created_at(
        self, api_keys_repo, users_repo
    ):
        """A row that predates this field has no `not_after` of its own,
        but it DOES already carry `created_at` (every row `create()` ever
        wrote has one) -- the fallback ceiling is computed from that real
        historical timestamp, not from "now", so a legacy key does not
        get MORE runway than a key created under this code would have."""
        from dynamo.api_keys import (
            LINEAGE_MAX_LIFETIME_DAYS,
            build_key_id,
            generate_plain_key,
            hash_key,
        )

        users_repo.put_user(
            user_id="u-legacy",
            email="u-legacy@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-legacy",
            org_id="default-org",
        )
        plain = generate_plain_key()
        key_hash = hash_key(plain)
        created_at = _iso(datetime.now(timezone.utc) - timedelta(days=1))
        item = {
            "key_hash": key_hash,
            "key_id": build_key_id(plain),
            "user_id": "u-legacy",
            "name": "legacy",
            "scopes": ["messages:send", "apikeys:refresh-self"],
            "created_at": created_at,
            "expires_at": _iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            "created_by": "u-legacy",
            "ephemeral": False,
            # Deliberately no "not_after", no "lineage_id" -- the shape a
            # row written before this feature shipped would have.
        }
        api_keys_repo._table.put_item(Item=item)

        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, new_item, _ = api_keys_repo.rotate(key_hash, new_expires_at=later)

        expected_ceiling = _iso(
            datetime.fromisoformat(created_at) + timedelta(days=LINEAGE_MAX_LIFETIME_DAYS)
        )
        assert new_item["not_after"] == expected_ceiling


class TestRefreshEndpoint:
    """POST /api/mvp/me/api-keys/refresh: authenticated as the key itself,
    rotates it."""

    def _client(self, monkeypatch, repo, item, plain, scopes):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from mvp import authz
        from mvp.deps import AuthenticatedUser, get_current_user
        from mvp.me_api_keys import router

        monkeypatch.setattr(
            authz, "user_has_permission", lambda user, scope: scope in scopes
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
            user_id="u-1",
            email="u-1@example.com",
            org_id="default-org",
            roles=["user"],
            raw_claims={},
            auth_kind="api_key",
            api_key_hash=item["key_hash"],
            key_scopes=list(scopes),
        )
        return TestClient(app)

    def test_rotates_and_returns_a_new_plaintext(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 200
        body = resp.json()
        assert body["plaintext_key"] != plain
        assert body["key_id"] != item["key_id"]
        assert body["previous_key_id"] == item["key_id"]
        assert body["expires_at"] > soon

        # The caller's OLD credential no longer authenticates.
        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread["revoked_at"] is not None

    def test_capped_rotation_is_truthful_in_response_row_and_audit(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Round-4 Fable finding (blocking): this is the regression test
        for a bug self-caught while implementing the `not_after` ceiling
        -- the route used to read the REQUESTED `expires_in_days` (a
        local variable, computed before `rotate()` could cap it) for both
        the audit log and the HTTP response body, instead of the row
        `rotate()` actually stored. When a request asks for more runway
        than the lineage's `not_after` ceiling allows, the response, the
        persisted row, and the audit event must all agree on the REAL
        (capped) expiry -- and the originally-requested value must still
        be visible somewhere (the audit log's `requested_expires_at`) for
        investigative value, distinct from what was actually granted."""
        from dynamo.api_keys import _lineage_pointer_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        # Pin the ceiling well below the 3650-day request this test is
        # about to make, so capping actually triggers.
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=60))
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="SET not_after = :na",
            ExpressionAttributeValues={":na": not_after},
        )
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )
        calls = []
        monkeypatch.setattr("mvp.me_api_keys.log_audit_event", lambda **kw: calls.append(kw))

        # Request the per-request maximum (3650 days) -- far past the
        # 60-day ceiling this lineage was pinned to above.
        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 3650})
        assert resp.status_code == 200
        body = resp.json()

        # The response is capped, not the raw request.
        assert body["expires_at"] == not_after
        assert body["expires_at"] < _iso(datetime.now(timezone.utc) + timedelta(days=3649))

        # The persisted row agrees with the response.
        new_row = api_keys_repo.find_any_by_key_id(body["key_id"])
        assert new_row is not None
        assert new_row["expires_at"] == not_after
        assert new_row["not_after"] == not_after

        # The lineage pointer carries the same ceiling too.
        pointer = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(new_row["lineage_id"])}
        ).get("Item")
        assert pointer["not_after"] == not_after

        # The audit log tells the truth: the GRANTED expiry (capped,
        # matching the response and the row) under "expires_at", and the
        # originally-REQUESTED value separately, so the two are never
        # conflated.
        assert len(calls) == 1
        call = calls[0]
        assert call["details"]["expires_at"] == not_after
        assert call["details"]["expires_at"] == body["expires_at"]
        assert call["details"]["requested_expires_at"] != not_after
        assert call["details"]["requested_expires_at"] > not_after
        assert call["details"]["not_after"] == not_after

    def test_422_when_rotating_an_ephemeral_key(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Finding 1 of the security review: ephemeral wrapper keys must be
        refused at the endpoint too, not just at the repository layer."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:refresh-self"],
            ephemeral=True,
        )
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 422
        # Untouched: no new secret was minted, the old one still carries
        # its original (short) expiry.
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None
        assert reread["expires_at"] == soon

    def test_422_when_the_key_is_already_revoked(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 422

    def test_503_when_rotate_raises_a_transient_client_error(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Round-2 Fable "should fix": `rotate()` now re-raises a
        `ClientError` when `TransactionCanceledException`'s
        `CancellationReasons` do not unambiguously say "refused" (a
        throttle, a `TransactionConflict`, or an empty/ambiguous list).
        That is correctly NOT a permanent "cannot rotate" 422 -- it means
        "retry" -- so the route must map it to a 503, not let it surface
        as an unhandled 500."""
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )

        def _boom(*a, **kw):
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "x"}},
                "TransactWriteItems",
            )

        monkeypatch.setattr(api_keys_repo, "rotate", _boom)
        monkeypatch.setattr("mvp.me_api_keys.ApiKeysRepository", lambda: api_keys_repo)

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 503

    def test_audit_event_carries_previous_key_id_and_new_expiry(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = self._client(
            monkeypatch, api_keys_repo, item, plain, {"apikeys:refresh-self"}
        )
        calls = []
        monkeypatch.setattr("mvp.me_api_keys.log_audit_event", lambda **kw: calls.append(kw))

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 200
        body = resp.json()
        assert len(calls) == 1
        call = calls[0]
        assert call.get("event") == "api_key_rotated"
        assert call.get("target_type") == "api_key"
        assert call.get("target_id") == body["key_id"]
        assert call["details"]["previous_key_id"] == item["key_id"]
        assert call["details"]["expires_at"] == body["expires_at"]
        assert call["details"]["previous_expires_at"] == soon
        assert call["details"]["performed_via"] == "api_key"

    def test_401_when_the_caller_is_not_api_key_authenticated(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """A human, Cognito-authenticated caller has no `api_key_hash` of its
        own to rotate -- this endpoint is specifically for a key rotating
        itself, not a human managing one of their keys by id."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from mvp import authz
        from mvp.deps import AuthenticatedUser, get_current_user
        from mvp.me_api_keys import router

        monkeypatch.setattr(
            authz, "user_has_permission", lambda user, scope: scope == "apikeys:refresh-self"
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
        resp = TestClient(app).post(
            "/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30}
        )
        assert resp.status_code == 401

    def test_403_when_the_scope_is_absent_matches_other_self_service_routes(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Without the scope, `require_permission` denies before the route
        body ever runs -- the same gate every other apikeys:*-self route
        already uses."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=soon, scopes=["messages:send"]
        )
        client = self._client(monkeypatch, api_keys_repo, item, plain, {"messages:send"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30})
        assert resp.status_code == 403

    def test_expires_in_days_upper_and_lower_bound(self):
        from mvp.me_api_keys import RefreshApiKeyRequest
        from pydantic import ValidationError

        RefreshApiKeyRequest(expires_in_days=1)
        RefreshApiKeyRequest(expires_in_days=3650)
        with pytest.raises(ValidationError):
            RefreshApiKeyRequest(expires_in_days=0)
        with pytest.raises(ValidationError):
            RefreshApiKeyRequest(expires_in_days=3651)


class TestDefaultScopesAreNarrower:
    """#345 item 2: a newly minted key's default scopes no longer include
    `usage:read-self`. `apikeys:refresh-self` is also NOT a default
    (security review, 2026-12-22): a scope that lets a key rotate itself
    is opt-in, the same as every other scope -- defaulting it on would
    hand self-rotation to every key minted without an explicit list,
    including one an attacker later leaks."""

    def test_default_scopes_shape(self):
        from mvp.me_api_keys import DEFAULT_SCOPES

        assert DEFAULT_SCOPES == ["messages:send"]

    def test_an_explicit_request_can_still_ask_for_refresh_self(
        self, api_keys_repo, users_repo
    ):
        """Narrower DEFAULT, not a narrower CEILING: a caller that wants
        self-rotation still gets it by asking for it explicitly."""
        users_repo.put_user(
            user_id="u-4",
            email="u4@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-4",
            org_id="default-org",
        )
        item, _ = api_keys_repo.create(
            user_id="u-4",
            name="test",
            scopes=["messages:send", "apikeys:refresh-self"],
            expires_at=None,
            created_by="u-4",
        )
        assert set(item["scopes"]) == {"messages:send", "apikeys:refresh-self"}

    def test_an_explicit_request_can_still_ask_for_usage_read_self(
        self, api_keys_repo, users_repo
    ):
        users_repo.put_user(
            user_id="u-2",
            email="u2@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-2",
            org_id="default-org",
        )
        item, _ = api_keys_repo.create(
            user_id="u-2",
            name="test",
            scopes=["messages:send", "usage:read-self"],
            expires_at=None,
            created_by="u-2",
        )
        assert set(item["scopes"]) == {"messages:send", "usage:read-self"}

    def test_a_key_minted_before_this_change_keeps_its_old_scopes(
        self, api_keys_repo, users_repo
    ):
        """Non-breaking: this only changes the DEFAULT applied to NEWLY
        minted keys. A key already in DynamoDB before this change, carrying
        the old default (messages:send + usage:read-self), is read back
        unchanged -- nothing rewrites stored scopes retroactively."""
        users_repo.put_user(
            user_id="u-3",
            email="u3@example.com",
            auth_provider="cognito",
            auth_provider_user_id="u-3",
            org_id="default-org",
        )
        item, _ = api_keys_repo.create(
            user_id="u-3",
            name="pre-existing",
            scopes=["messages:send", "usage:read-self"],
            expires_at=None,
            created_by="u-3",
        )
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert set(reread["scopes"]) == {"messages:send", "usage:read-self"}


class TestPermissionsSeedIncludesRefreshSelf:
    """Migration: backend/permissions.json's `user` and `team_lead` roles
    must carry `apikeys:refresh-self` so an existing deployment picks it up
    automatically on next restart (backend/bootstrap/seed.py re-seeds
    idempotently whenever the file's `version` changes) -- no manual
    DynamoDB edit is needed. This is independent of `DEFAULT_SCOPES`: a
    role granting the capability is not the same as a newly-minted key
    defaulting to holding it."""

    def test_user_and_team_lead_roles_grant_refresh_self(self):
        import json
        from pathlib import Path

        perms_path = (
            Path(__file__).resolve().parent.parent / "permissions.json"
        )
        data = json.loads(perms_path.read_text())
        for role in ("user", "team_lead"):
            assert "apikeys:refresh-self" in data["roles"][role]["permissions"], role
        # admin's apikeys:* wildcard already covers it; no explicit entry needed.
        assert "apikeys:*" in data["roles"]["admin"]["permissions"]


class TestReuseDetection:
    """2026-12-22 hardening, round-2 redesign: rotation alone only closes
    the leaked-secret problem if PRESENTING an already-revoked secret is
    treated as a compromise/race signal and acted on. Round 1 chased
    `rotated_to` for up to 10 hops; round-2 Fable review found an attacker
    who rotates a stolen key more than 10 times outruns that bound AND
    silently suppresses the `api_key_reuse_detected` audit event in exactly
    that case. `revoke_lineage_head()` replaces the chase with a single
    consistent read against the lineage pointer `rotate()` maintains, so it
    always finds the true current tip regardless of how many rotations
    happened -- see `TestLineageHeadSurvivesManyRotations` for the
    regression test that closes the round-1 evasion directly."""

    def test_presenting_a_rotated_away_key_revokes_the_live_head(
        self, api_keys_repo, users_repo
    ):
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, new_item, new_plain = api_keys_repo.rotate(
            item["key_hash"], new_expires_at=later
        )
        # The successor is live before anyone presents the retired secret.
        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is None

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(old_plain)
        assert exc.value.status_code == 401

        # Reuse detection killed the successor too -- not just the
        # presented (already-dead) key.
        successor_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert successor_reread.get("revoked_at") is not None

    def test_presenting_a_rotated_away_key_chases_a_multi_hop_chain(
        self, api_keys_repo, users_repo
    ):
        """The thief could present a secret from several rotations back;
        the O(1) lineage-pointer lookup must still find the CURRENT live
        tip, not just one hop forward from the presented key."""
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        _, gen2, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        even_later = _iso(datetime.now(timezone.utc) + timedelta(days=20))
        _, gen3, _ = api_keys_repo.rotate(gen2["key_hash"], new_expires_at=even_later)

        with pytest.raises(HTTPException):
            _authenticate_api_key(old_plain)

        assert api_keys_repo.get_by_hash(gen2["key_hash"]).get("revoked_at") is not None
        assert api_keys_repo.get_by_hash(gen3["key_hash"]).get("revoked_at") is not None

    def test_presenting_a_plain_revoked_key_with_no_rotation_does_not_chase_anything(
        self, api_keys_repo, users_repo
    ):
        """A key revoked by a human (never rotated, so its lineage pointer
        either does not exist or already names itself as dead) is just
        revoked -- reuse detection has nothing live to chase and must not
        misbehave on the far more common ordinary-revoke case."""
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(plain)
        assert exc.value.status_code == 401

    def test_reuse_audit_event_carries_system_actor_lineage_and_presented_key_age(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Round-2 Fable audit findings: the chain-kill must be logged
        under a distinct system actor (not the victim's own user_id, which
        would make an attacker-triggered kill look like a self-revoke),
        and must carry enough for an investigator to tell a race (the
        presented key revoked moments ago) from a real leak (revoked long
        ago, presented again much later)."""
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, new_item, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        calls = []
        # `deps.py` imports `log_audit_event` LOCALLY inside the function
        # (to avoid a circular import with `authz`, which itself imports
        # `deps`), so patching `mvp.deps.log_audit_event` would patch a
        # name that does not persist as a module attribute between calls.
        # Patching `mvp.authz.log_audit_event` is what the local import
        # actually resolves against at call time.
        monkeypatch.setattr("mvp.authz.log_audit_event", lambda **kw: calls.append(kw))

        with pytest.raises(HTTPException):
            _authenticate_api_key(old_plain)

        assert len(calls) == 1
        call = calls[0]
        assert call["event"] == "api_key_reuse_detected"
        assert call["actor_id"] == "system:reuse-detection"
        # Round-3 fix: target_id must be the masked key_id, not the raw
        # key_hash, matching every other audit event in this file.
        assert call["target_id"] == new_item["key_id"]
        assert call["details"]["revoked_key_id"] == new_item["key_id"]
        assert call["details"]["victim_user_id"] == "u-1"
        assert call["details"]["lineage_id"] == item["lineage_id"]
        assert call["details"]["presented_key_id"] == item["key_id"]
        assert call["details"]["presented_key_revoked_at"] is not None
        assert call["details"]["revoked_key_id"] == new_item["key_id"]

    def test_reuse_detection_failure_does_not_turn_the_401_into_a_500(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """The reuse-detection block runs on the hot auth path and must be
        best-effort: the presented key is ALREADY known-revoked regardless
        of whether the chain-kill side effect succeeds, so an unexpected
        error there (a DynamoDB throttle, ...) must not turn an otherwise-
        correct 401 into an uncaught 500."""
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        def _boom(*a, **kw):
            raise RuntimeError("simulated transient dynamodb failure")

        monkeypatch.setattr(api_keys_repo, "revoke_lineage_head", _boom)
        monkeypatch.setattr("mvp.deps.ApiKeysRepository", lambda: api_keys_repo)

        with pytest.raises(HTTPException) as exc:
            _authenticate_api_key(old_plain)
        assert exc.value.status_code == 401


class TestLineageHeadSurvivesManyRotations:
    """Round-2 Fable finding (the most severe one): round 1's
    `revoke_rotation_chain` was bounded to 10 hops. An attacker holding a
    stolen key could rotate it more than 10 times before the legitimate
    holder's next auth attempt (or the next admin sweep), and the chase
    would stop 10 hops short of the actual live key -- silently, since the
    bound's exit condition looks identical to "chain ended" at the call
    site. `revoke_lineage_head()` has no such bound: it is a single
    consistent read against the lineage pointer, which always names the
    true current tip no matter how many rotations separate it from the key
    being investigated."""

    def test_presenting_the_original_key_after_fifteen_rotations_still_kills_the_final_head(
        self, api_keys_repo, users_repo
    ):
        from mvp.deps import _authenticate_api_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, original_plain = _mint(api_keys_repo, users_repo, expires_at=soon)

        current_hash = item["key_hash"]
        final_item = None
        for i in range(15):  # > the round-1 10-hop bound
            expires = _iso(datetime.now(timezone.utc) + timedelta(days=10 + i))
            _, final_item, _ = api_keys_repo.rotate(current_hash, new_expires_at=expires)
            current_hash = final_item["key_hash"]

        assert final_item is not None
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is None

        with pytest.raises(HTTPException):
            _authenticate_api_key(original_plain)

        # The FINAL (15th-generation) live key is revoked even though the
        # presented secret is 15 rotations removed from it -- a round-1
        # hop-chase bounded to 10 would have stopped short of this.
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is not None

    def test_revoke_all_for_user_also_reaches_the_final_head_past_ten_rotations(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)

        current_hash = item["key_hash"]
        final_item = None
        for i in range(12):
            expires = _iso(datetime.now(timezone.utc) + timedelta(days=10 + i))
            _, final_item, _ = api_keys_repo.rotate(current_hash, new_expires_at=expires)
            current_hash = final_item["key_hash"]

        revoked_count = api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")
        assert revoked_count >= 1
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is not None


class TestLegacyRowsWithoutLineageId:
    """Round-3 Fable finding (blocker 1): every key `create()` mints
    carries a `lineage_id` from day one, but a row that existed in the
    table BEFORE this feature shipped has no such attribute. Without a
    fix, `rotate()`'s only exposure of that row's family identity was
    computing a FRESH fallback (`key_hash`) for the NEW item and pointer
    -- the OLD row itself never got that value written onto it, so
    `deps.py`'s reuse-detection read (`item.get("lineage_id")` on the
    presented, now-revoked row) found nothing and silently skipped
    detection for that key's first rotation, the same silent-skip shape
    as the round-1 10-hop evasion. `rotate()` now backfills the fallback
    value onto the OLD row too, via `if_not_exists`, in the same
    transaction."""

    def _mint_legacy_row_without_lineage_id(self, api_keys_repo, users_repo, user_id="u-1"):
        """Construct a row the way the table would have looked BEFORE
        `lineage_id` existed: everything `create()` would have written,
        minus that one attribute. Bypasses `create()` deliberately --
        that is the whole point of this fixture."""
        from dynamo.api_keys import build_key_id, generate_plain_key, hash_key

        users_repo.put_user(
            user_id=user_id,
            email=f"{user_id}@example.com",
            auth_provider="cognito",
            auth_provider_user_id=user_id,
            org_id="default-org",
        )
        plain = generate_plain_key()
        key_hash = hash_key(plain)
        now = _iso(datetime.now(timezone.utc))
        item = {
            "key_hash": key_hash,
            "key_id": build_key_id(plain),
            "user_id": user_id,
            "name": "legacy",
            "scopes": ["messages:send", "apikeys:refresh-self"],
            "created_at": now,
            "expires_at": _iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            "created_by": user_id,
            "ephemeral": False,
            # Deliberately NO "lineage_id" key at all.
        }
        api_keys_repo._table.put_item(Item=item)
        return item, plain

    def test_legacy_row_gets_lineage_id_backfilled_on_its_first_rotation(
        self, api_keys_repo, users_repo
    ):
        item, _ = self._mint_legacy_row_without_lineage_id(api_keys_repo, users_repo)
        assert "lineage_id" not in api_keys_repo.get_by_hash(item["key_hash"])

        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread.get("lineage_id") == item["key_hash"]

    def test_legacy_row_reuse_detection_works_after_its_first_rotation(
        self, api_keys_repo, users_repo
    ):
        from mvp.deps import _authenticate_api_key

        item, legacy_plain = self._mint_legacy_row_without_lineage_id(api_keys_repo, users_repo)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, new_item, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is None

        # Before the backfill fix, this would raise 401 (correctly -- the
        # presented key is revoked) but silently fail to chase the live
        # successor, because the presented row carried no `lineage_id` at
        # all for `deps.py` to look up.
        with pytest.raises(HTTPException):
            _authenticate_api_key(legacy_plain)

        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is not None

    def test_revoke_all_for_user_also_chases_a_legacy_rows_lineage(
        self, api_keys_repo, users_repo
    ):
        item, _ = self._mint_legacy_row_without_lineage_id(api_keys_repo, users_repo)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, new_item, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")
        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is not None


class TestRevokeLineageHeadIsAtomicAgainstAConcurrentRotation:
    """Round-3 Fable finding (blocker 2, the most severe round-3 finding):
    the round-2 version of `revoke_lineage_head()` split "read the
    pointer and check the head is live" from "revoke the head" into two
    separate steps. A `rotate()` of that exact head landing in the gap
    between them would revoke the head as part of ITS OWN transaction and
    mint a NEW live head -- but this method's old, unconditional-on-
    liveness `revoke()` call on the now-already-revoked old head would
    still succeed idempotently and get returned as "the kill", while the
    true current secret stayed completely untouched. The fix makes the
    revoke itself a single conditional `update_item`
    (`attribute_not_exists(revoked_at)`), which DynamoDB evaluates with a
    strongly consistent read as part of the write; on a condition failure
    it re-reads the pointer and retries against whatever the fresh head
    is, bounded to 5 attempts."""

    def test_a_rotation_landing_between_the_read_and_the_kill_is_chased_to_the_new_head(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        _, head1, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

        original_update_item = api_keys_repo._table.update_item
        state = {"triggered": False}
        head2_box: dict = {}

        def _racy_update_item(*, Key, **kwargs):
            if not state["triggered"] and Key.get("key_hash") == head1["key_hash"]:
                state["triggered"] = True
                # Simulate a rotation of the head landing in the exact gap
                # between `revoke_lineage_head()`'s pointer read and its
                # conditional revoke attempt below.
                even_later = _iso(datetime.now(timezone.utc) + timedelta(days=20))
                _, head2, _ = api_keys_repo.rotate(
                    head1["key_hash"], new_expires_at=even_later
                )
                head2_box["item"] = head2
                raise ClientError(
                    {
                        "Error": {
                            "Code": "ConditionalCheckFailedException",
                            "Message": "x",
                        }
                    },
                    "UpdateItem",
                )
            return original_update_item(Key=Key, **kwargs)

        monkeypatch.setattr(api_keys_repo._table, "update_item", _racy_update_item)

        revoked_hash = api_keys_repo.revoke_lineage_head(
            item["lineage_id"], actor_user_id="admin-1"
        )

        # The method retried against the FRESH pointer (now naming head2,
        # since the real concurrent rotation already advanced it) and
        # killed the true current head, not the stale one it first read.
        assert revoked_hash == head2_box["item"]["key_hash"]
        assert (
            api_keys_repo.get_by_hash(head2_box["item"]["key_hash"]).get("revoked_at")
            is not None
        )

    def test_a_head_already_revoked_by_someone_else_returns_none_without_looping_forever(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """If the pointer does NOT advance after a conditional-check
        failure, the head was independently revoked by something else (a
        benign double-kill race) -- there is nothing left to chase, and
        the method must give up rather than retry pointlessly."""
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        _, head1, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        api_keys_repo.revoke(head1["key_hash"], actor_user_id="someone-else")

        def _always_fails(*args, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}},
                "UpdateItem",
            )

        monkeypatch.setattr(api_keys_repo._table, "update_item", _always_fails)

        result = api_keys_repo.revoke_lineage_head(item["lineage_id"], actor_user_id="admin-1")
        assert result is None


class TestRevokeAllForUserChasesRotation:
    """2026-12-22 hardening: `revoke_all_for_user` enumerates keys once
    (via `list_by_user`) and then revokes them. A `rotate()` that commits
    for one of those keys AFTER the enumeration but BEFORE the sweep
    reaches it produces a successor row the enumeration never saw --
    unlike the extension design this replaced, rotation's successor is a
    DIFFERENT row (a different `key_hash`), so a plain enumerate-then-
    revoke loop alone would leave a live key after a user is supposedly
    fully locked out.

    Round-2 Fable finding (B3): the original version of this test let the
    rotation commit BEFORE calling `revoke_all_for_user`, so its own
    internal `list_by_user(..., include_revoked=False)` call saw the
    successor directly in its enumeration (the OLD key is excluded for
    being revoked, the successor is included for being active) -- the test
    passed even with the chase code deleted entirely, because it never
    actually exercised the chase. The version below captures the
    enumeration snapshot BEFORE the rotation commits and monkeypatches
    `list_by_user` to return that STALE snapshot, which is what the real
    race looks like: the sweep's enumeration only sees the now-revoked
    original key, and the chase (`revoke_lineage_head`, which does a FRESH
    read at call time, not anything from the snapshot) is what finds and
    kills the successor the enumeration never saw."""

    def test_a_rotation_that_races_the_sweep_is_still_fully_revoked(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)

        # Capture the enumeration BEFORE the race: this is what the
        # sweep's own `list_by_user` call would have seen had it run at
        # this instant.
        stale_snapshot = api_keys_repo.list_by_user("u-1", include_revoked=False)
        assert any(it["key_hash"] == item["key_hash"] for it in stale_snapshot)

        # The race: a rotation commits AFTER that snapshot was taken,
        # producing a successor the snapshot never saw.
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _, successor, _ = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert api_keys_repo.get_by_hash(successor["key_hash"]).get("revoked_at") is None

        # Force the sweep to see only the stale (pre-rotation) snapshot,
        # reproducing the actual race window instead of letting the real,
        # already-fresh enumeration paper over it.
        monkeypatch.setattr(api_keys_repo, "list_by_user", lambda *a, **kw: stale_snapshot)

        revoked_count = api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")

        assert revoked_count >= 2  # the stale (already-revoked) key + the chased successor
        # The original key is (idempotently) still revoked.
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is not None
        # The successor, which the sweep's own enumeration never saw, was
        # still found and killed via the lineage pointer.
        assert api_keys_repo.get_by_hash(successor["key_hash"]).get("revoked_at") is not None


class TestTransactionCancellationReasonsAreInspected:
    """2026-12-22 hardening, round-1 Fable finding: a `TransactionCanceledException`
    whose `CancellationReasons` are NOT all `ConditionalCheckFailed` (a
    transient `TransactionConflict`, throttling, ...) must not come back
    as the same permanent-looking refusal a real `ConditionalCheckFailed`
    gets -- the caller needs to be able to tell "retry this" from "you
    cannot do this". Round-2 Fable finding: an EMPTY `CancellationReasons`
    list must not be misread as a refusal either -- Python's `all([])` is
    vacuously True, so the original check treated "the SDK/AWS gave us no
    reasons at all" the same as "every item failed its condition check"."""

    def test_a_transient_conflict_reason_is_raised_not_swallowed(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        def _boom(*args, **kwargs):
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": [
                        {"Code": "TransactionConflict"},
                        {"Code": "None"},
                        {"Code": "None"},
                    ],
                },
                "TransactWriteItems",
            )

        import boto3 as _boto3

        monkeypatch.setattr(_boto3, "client", lambda *a, **kw: type(
            "FakeClient", (), {"transact_write_items": staticmethod(_boom)}
        )())

        with pytest.raises(ClientError):
            api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

    def test_an_empty_cancellation_reasons_list_is_raised_not_misread_as_a_refusal(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Round-2 regression test for the `all([])` vacuous-truth bug:
        before the fix, an empty `CancellationReasons` list made
        `rotate()` return `None` (an ordinary-looking 422 refusal) even
        though nothing actually proved the key could not be rotated."""
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        def _boom(*args, **kwargs):
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": [],
                },
                "TransactWriteItems",
            )

        import boto3 as _boto3

        monkeypatch.setattr(_boto3, "client", lambda *a, **kw: type(
            "FakeClient", (), {"transact_write_items": staticmethod(_boom)}
        )())

        with pytest.raises(ClientError):
            api_keys_repo.rotate(item["key_hash"], new_expires_at=later)

    def test_an_all_conditionalcheckfailed_cancellation_still_returns_none(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        later = _iso(datetime.now(timezone.utc) + timedelta(days=30))

        def _boom(*args, **kwargs):
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": [
                        {"Code": "ConditionalCheckFailed"},
                        {"Code": "None"},
                        {"Code": "None"},
                    ],
                },
                "TransactWriteItems",
            )

        import boto3 as _boto3

        monkeypatch.setattr(_boto3, "client", lambda *a, **kw: type(
            "FakeClient", (), {"transact_write_items": staticmethod(_boom)}
        )())

        result = api_keys_repo.rotate(item["key_hash"], new_expires_at=later)
        assert result is None


class TestCreateRouteRefusesApiKeyAuth:
    """Round-5 Fable finding: three places (this module's own docstring,
    `rotate()`'s docstring, and `docs/design/CONTRACTS.md` C6.15) now cite
    `POST /api/mvp/me/api-keys`'s 403-on-`auth_kind == "api_key"` guard as
    load-bearing evidence that reaching `not_after` genuinely forces a
    human Cognito login, not just another API key call -- rather than
    leaving that claim resting on reading the route's source alone, this
    pins it as a real regression test: an API-key-authenticated caller
    that DOES hold the `apikeys:create-self` scope (so the permission
    dependency alone would let it through) is still refused by the
    route's own explicit `auth_kind` check."""

    def test_an_api_key_holding_create_self_is_still_refused_with_403(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from mvp import authz
        from mvp.deps import AuthenticatedUser, get_current_user
        from mvp.me_api_keys import router

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:create-self"],
        )
        monkeypatch.setattr(
            authz,
            "user_has_permission",
            lambda user, scope: scope == "apikeys:create-self",
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
            user_id="u-1",
            email="u-1@example.com",
            org_id="default-org",
            roles=["user"],
            raw_claims={},
            auth_kind="api_key",
            api_key_hash=item["key_hash"],
            key_scopes=["apikeys:create-self"],
        )
        client = TestClient(app)

        resp = client.post(
            "/api/mvp/me/api-keys",
            json={"name": "escalation-attempt", "scopes": ["messages:send"]},
        )
        assert resp.status_code == 403
        assert "Cognito" in resp.json()["detail"]
        # No row was created: the guard fires before repo.create() is
        # ever called. Compared by key_hash, not dict equality -- the
        # in-memory `item` from `_mint()` still carries None-valued keys
        # (`revoked_at`, `last_used_at`) that `create()` strips before
        # the actual `put_item` call, so the two dicts are never
        # identical even when nothing else changed.
        rows = api_keys_repo.list_by_user("u-1", include_revoked=True)
        assert [r["key_hash"] for r in rows] == [item["key_hash"]]


class TestRequestCeilingNeverExceedsTheLineageCeiling:
    """Round-5 Fable finding (should-fix): `rotate()`'s refusal logic
    relies on `min(new_expires_at, not_after)` being a meaningful cap --
    that only holds because the per-REQUEST ceiling
    (`me_api_keys.REFRESH_EXPIRES_DAYS_MAX`) happens to equal the
    per-LINEAGE ceiling (`ApiKeysRepository.LINEAGE_MAX_LIFETIME_DAYS`)
    today. They are two independent literals in two different modules --
    nothing stops a future edit from raising one without the other. This
    pins the invariant so such an edit fails a test instead of silently
    reopening "a single request can exceed the lineage ceiling"."""

    def test_the_per_request_ceiling_never_exceeds_the_per_lineage_ceiling(self):
        from dynamo.api_keys import LINEAGE_MAX_LIFETIME_DAYS
        from mvp.me_api_keys import REFRESH_EXPIRES_DAYS_MAX

        assert REFRESH_EXPIRES_DAYS_MAX <= LINEAGE_MAX_LIFETIME_DAYS
