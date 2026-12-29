"""Self-service ROTATION of an API key's own secret (#345, item 1).

A key that is about to hit its `expires_at` previously had no way to keep
working except being re-minted through a human Cognito login -- the whole
point of this endpoint is to make that re-login unnecessary for an
automated caller. The call is authenticated AS the key itself (bearer
auth, `auth_kind == "api_key"`), scoped to `apikeys:refresh-self`, and it
only ever rotates the CALLING key -- there is no path parameter naming a
different key, so a key can never rotate another key even if it somehow
learned that key's id.

Decision A / Decision B (coordinator, 2026-12-22, after consulting
Fable 5.2) replaced two earlier designs in sequence:

  - Round 1/2 "extension" (`refresh_expiry`): re-anchored the SAME secret's
    `expires_at` forward in place. A leaked copy stayed valid for as long
    as the legitimate holder kept extending it.
  - Round 1/2 "instant cutover" rotation: minted a brand-new secret AND
    revoked the old one in the SAME transaction. A lost ROTATE response
    (network drop, client crash) destroyed a working credential with no
    way back -- unlike a lost CREATE response, which never destroys one.

This file tests the CURRENT design:

  - Decision A bounds the LINEAGE's own lifetime (`not_after`, fixed once
    at the first key's `create()` time and carried forward unchanged by
    every rotation) and freezes each lineage's own rotation TTL
    (`rotation_ttl_days`, also fixed at `create()` time) so a caller
    cannot request a longer runway on rotation than the lineage was
    originally granted. It also tightens per-mint ceilings
    (`STATIC_KEY_MAX_EXPIRES_DAYS` / `REFRESHABLE_KEY_MAX_EXPIRES_DAYS`),
    forbids a brand-new key from requesting no expiry at all (breaking
    change), adds 30/7-day expiry warnings, and rate-limits rotation to
    10/lineage/hour.
  - Decision B replaces instant cutover with CONFIRM-ON-FIRST-USE, the
    shape AWS Secrets Manager's own rotation uses (AWSPENDING ->
    AWSCURRENT): `rotate()` mints a PENDING candidate that overlaps with
    the still-live old tip; `mvp.deps._authenticate_api_key` promotes it
    to ACTIVE (and retires the old tip) the first time it is actually
    used. See `ApiKeysRepository.rotate()` / `promote_pending()` and
    `docs/design/CONTRACTS.md` C6.15 for the full state machine and the
    client contract it implies.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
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


def _mint(
    api_keys_repo,
    users_repo,
    user_id="u-1",
    expires_at=None,
    scopes=None,
    ephemeral=False,
    rotation_ttl_days=None,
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
        rotation_ttl_days=rotation_ttl_days,
    )
    return item, plain


def _promote(plain: str):
    """Authenticate with a PENDING candidate's plaintext -- its first
    successful use, which is what actually promotes it to the ACTIVE tip
    under Decision B (`mvp.deps._authenticate_api_key` calls
    `ApiKeysRepository.promote_pending()` as a side effect of a
    successful auth). Returns the `AuthenticatedUser`."""
    from mvp.deps import _authenticate_api_key
    return _authenticate_api_key(plain)


def _push_timestamp_into_the_past(api_keys_repo, key_hash, field, seconds):
    """Test-only helper: move one of a row's own ISO timestamps
    `seconds` into the past, directly in DynamoDB -- used to simulate
    "the REUSE_LEEWAY_SECONDS window has already elapsed" without a real
    sleep."""
    past = _iso(datetime.now(timezone.utc) - timedelta(seconds=seconds))
    api_keys_repo._table.update_item(
        Key={"key_hash": key_hash},
        UpdateExpression=f"SET {field} = :p",
        ExpressionAttributeValues={":p": past},
    )


class TestRotateRepository:
    """ApiKeysRepository.rotate() directly -- Decision B confirm-on-
    first-use: mints a PENDING candidate and leaves the old tip
    untouched; nothing actually cuts over until the new secret is used."""

    def test_rotate_mints_a_pending_secret_and_leaves_the_old_tip_untouched(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is not None
        old, new_item, new_plain = result

        assert old["key_hash"] == item["key_hash"]
        assert new_item["key_hash"] != item["key_hash"]
        assert new_plain != plain
        assert new_item["state"] == "pending"
        assert new_item["rotated_from"] == item["key_hash"]

        # The OLD secret is UNTOUCHED -- it keeps authenticating, unlike
        # the instant-cutover design this replaced.
        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread.get("revoked_at") is None

        # The NEW secret exists and is unrevoked, but is not yet the tip.
        new_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert new_reread is not None
        assert new_reread.get("revoked_at") is None
        assert new_reread["state"] == "pending"

    def test_ephemeral_keys_are_never_rotatable(self, api_keys_repo, users_repo):
        """The security bug this design closes: an ephemeral wrapper key
        (cap-exempt, minutes-level TTL by design) must be refused
        outright -- not merely bounded -- or it could use rotation to
        outlive its own child-process lifetime indefinitely."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:refresh-self"],
            ephemeral=True,
        )
        assert item["ephemeral"] is True

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is None
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None
        assert reread["expires_at"] == soon

    def test_fails_on_an_already_expired_key(self, api_keys_repo, users_repo):
        past = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=past)

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is None
        assert api_keys_repo.get_by_hash(item["key_hash"])["expires_at"] == past

    def test_fails_on_a_revoked_key(self, api_keys_repo, users_repo):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is None

    def test_fails_on_a_nonexistent_key_hash(self, api_keys_repo, users_repo):
        result = api_keys_repo.rotate("nonexistent-key-hash")
        assert result is None

    def test_rotating_a_key_with_no_expiry_still_works(
        self, api_keys_repo, users_repo
    ):
        """Rotation is secret hygiene, not just an expiry mechanism: a
        key minted with no absolute expiry can still rotate -- the
        legacy TTL fallback (no `rotation_ttl_days`, no `expires_at`
        span to derive one from) grants the refreshable ceiling."""
        item, _ = _mint(api_keys_repo, users_repo, expires_at=None)

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is not None
        _, new_item, _ = result
        assert new_item["expires_at"] is not None

    def test_new_pending_item_carries_over_user_scopes_and_created_by(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            scopes=["messages:send", "apikeys:refresh-self", "usage:read-self"],
        )

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"])
        assert new_item["user_id"] == item["user_id"]
        assert set(new_item["scopes"]) == set(item["scopes"])
        assert new_item["created_by"] == item["created_by"]
        assert new_item["ephemeral"] is False
        assert new_item["state"] == "pending"

    def test_lineage_id_is_stable_across_multiple_rotations_and_promotions(
        self, api_keys_repo, users_repo
    ):
        """`lineage_id` is the handle that survives any number of
        rotations even though `key_hash`/`key_id` churn every time."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        assert item.get("lineage_id")

        _, gen2, gen2_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(gen2_plain)
        _, gen3, gen3_plain = api_keys_repo.rotate(gen2["key_hash"])
        _promote(gen3_plain)

        assert gen2["lineage_id"] == item["lineage_id"]
        assert gen3["lineage_id"] == gen2["lineage_id"]
        assert gen2["key_hash"] != gen3["key_hash"]

    def test_rotate_records_the_pending_candidate_without_moving_the_tip(
        self, api_keys_repo, users_repo
    ):
        """The O(1) replacement for the round-1 `rotated_to` hop-chase:
        a dedicated lineage-pointer row. Under Decision B its
        `current_key_hash` only moves at PROMOTION, never at `rotate()`
        itself -- `rotate()` only records the new candidate under
        `pending_key_hash`."""
        from dynamo.api_keys import _lineage_pointer_key

        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, gen2, gen2_plain = api_keys_repo.rotate(item["key_hash"])

        pointer = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(item["lineage_id"])}
        ).get("Item")
        assert pointer is not None
        assert pointer["record_type"] == "lineage_pointer"
        assert pointer["current_key_hash"] == item["key_hash"]
        assert pointer["pending_key_hash"] == gen2["key_hash"]
        assert pointer.get("pending_expires_at")

        _promote(gen2_plain)
        pointer_after = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(item["lineage_id"])}
        ).get("Item")
        assert pointer_after["current_key_hash"] == gen2["key_hash"]
        assert "pending_key_hash" not in pointer_after

    def test_lineage_pointer_rows_are_excluded_from_list_all(
        self, api_keys_repo, users_repo
    ):
        """`list_all()` is the admin "every key" listing -- a pointer
        row is bookkeeping, not a key anyone issued, and must never
        surface there."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        api_keys_repo.rotate(item["key_hash"])

        items, _ = api_keys_repo.list_all(limit=100)
        for it in items:
            assert it.get("record_type") != "lineage_pointer"
        hashes = {it.get("key_hash") for it in items}
        assert item["key_hash"] in hashes


class TestLineageAbsoluteCeiling:
    """Coordinator finding (2026-12-22, after round 3): every lineage
    gets an absolute `not_after`, fixed once at the FIRST key's creation
    time and carried forward UNCHANGED by every rotation afterward:
    `rotate()` caps the new secret's `expires_at` to
    `min(preserved_ttl, not_after)` and refuses outright once
    `not_after` itself has passed."""

    def _force_not_after(self, api_keys_repo, key_hash, not_after_iso):
        """Test-only helper: directly overwrite `not_after` on a row to
        simulate a lineage that is near, or past, its ceiling, without
        waiting out the real default end to end."""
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
            rotation_ttl_days=90,
        )
        # Pin the ceiling to something reachable within this test: 60 days
        # from creation, instead of waiting out the real default.
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=60))
        self._force_not_after(api_keys_repo, item["key_hash"], not_after)

        current_hash = item["key_hash"]
        for _ in range(5):
            # Each rotation preserves the lineage's own 90-day TTL, far
            # past the 60-day ceiling -- the stored expiry must never
            # exceed the lineage's own `not_after` regardless.
            _, new_item, new_plain = api_keys_repo.rotate(current_hash)
            assert new_item["expires_at"] <= not_after
            assert new_item["not_after"] == not_after
            _promote(new_plain)
            current_hash = new_item["key_hash"]

    def test_rotate_is_refused_once_not_after_has_passed(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        past_not_after = _iso(datetime.now(timezone.utc) - timedelta(seconds=1))
        self._force_not_after(api_keys_repo, item["key_hash"], past_not_after)

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is None
        # Untouched: refused outright, same as any other rotate() refusal.
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None

    def test_legacy_row_without_not_after_gets_one_backfilled_from_created_at(
        self, api_keys_repo, users_repo
    ):
        """A row that predates this field has no `not_after` of its own,
        but it DOES already carry `created_at` -- the fallback ceiling is
        computed from that real historical timestamp, not from "now"."""
        from dynamo.api_keys import (
            build_key_id,
            generate_plain_key,
            hash_key,
            lineage_max_lifetime_days,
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

        _, new_item, _ = api_keys_repo.rotate(key_hash)

        expected_ceiling = _iso(
            datetime.fromisoformat(created_at)
            + timedelta(days=lineage_max_lifetime_days())
        )
        assert new_item["not_after"] == expected_ceiling


class TestRotationPreservesOriginalTTL:
    """Decision A (coordinator + Fable 5.2, 2026-12-22): a rotation
    always preserves the lineage's own original TTL
    (`rotation_ttl_days`, frozen at `create()` time) -- there is no
    longer any way for a caller to request a fresh, longer duration on
    rotation (the public `/refresh` route no longer even accepts a
    parameter for it; see `TestRefreshEndpoint`)."""

    def test_rotation_ttl_days_is_frozen_at_create_time_and_reused_on_every_rotation(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            rotation_ttl_days=10,
        )
        assert item["rotation_ttl_days"] == 10

        _, gen2, gen2_plain = api_keys_repo.rotate(item["key_hash"])
        assert gen2["rotation_ttl_days"] == 10
        gen2_expires = datetime.fromisoformat(gen2["expires_at"])
        assert gen2_expires <= datetime.now(timezone.utc) + timedelta(days=11)

        _promote(gen2_plain)
        _, gen3, _ = api_keys_repo.rotate(gen2["key_hash"])
        assert gen3["rotation_ttl_days"] == 10

    def test_legacy_row_without_rotation_ttl_days_falls_back_to_its_historical_span(
        self, api_keys_repo, users_repo
    ):
        """A row minted before Decision A has no `rotation_ttl_days` of
        its own -- the fallback preserves its own historical
        created_at -> expires_at SPAN, clamped to today's refreshable
        ceiling, rather than defaulting to the full ceiling outright."""
        from mvp.me_api_keys import REFRESHABLE_KEY_MAX_EXPIRES_DAYS

        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(days=45)),
        )
        # Simulate the legacy shape: a row from before Decision A never
        # had this attribute at all.
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="REMOVE rotation_ttl_days",
        )
        assert "rotation_ttl_days" not in api_keys_repo.get_by_hash(item["key_hash"])

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"])
        assert new_item["rotation_ttl_days"] == min(45, REFRESHABLE_KEY_MAX_EXPIRES_DAYS)

    def test_legacy_row_with_neither_expires_at_nor_rotation_ttl_days_falls_back_to_the_refreshable_ceiling(
        self, api_keys_repo, users_repo
    ):
        from mvp.me_api_keys import REFRESHABLE_KEY_MAX_EXPIRES_DAYS

        item, _ = _mint(api_keys_repo, users_repo, expires_at=None)
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="REMOVE rotation_ttl_days",
        )

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"])
        assert new_item["rotation_ttl_days"] == REFRESHABLE_KEY_MAX_EXPIRES_DAYS

    def test_rotation_ttl_is_still_capped_by_not_after_even_when_shorter(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
            rotation_ttl_days=90,
        )
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=5))
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="SET not_after = :na",
            ExpressionAttributeValues={":na": not_after},
        )

        _, new_item, _ = api_keys_repo.rotate(item["key_hash"])
        assert new_item["expires_at"] == not_after


class TestRequestCeilingNeverExceedsTheLineageCeiling:
    """Round-5 Fable finding (should-fix): the per-REQUEST ceiling and
    the per-LINEAGE ceiling are two independent settings in two
    different modules -- nothing stops a future edit from raising one
    without the other. This pins the invariant."""

    def test_the_per_request_ceiling_never_exceeds_the_per_lineage_ceiling(self):
        from dynamo.api_keys import lineage_max_lifetime_days
        from mvp.me_api_keys import REFRESHABLE_KEY_MAX_EXPIRES_DAYS

        assert REFRESHABLE_KEY_MAX_EXPIRES_DAYS <= lineage_max_lifetime_days()


class TestConfirmOnFirstUsePromotion:
    """Decision B (2026-12-22): confirm-on-first-use. `rotate()` only
    mints a PENDING candidate; `promote_pending()` (invoked by
    `mvp.deps._authenticate_api_key` the first time that candidate
    authenticates) is what actually cuts the tip over."""

    def test_authenticating_with_the_pending_key_promotes_it_and_retires_the_old_tip(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])

        user = _promote(new_plain)
        assert user.user_id == "u-1"

        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread["revoked_at"] is not None
        assert old_reread["state"] == "rotated"
        assert old_reread["rotated_to"] == new_item["key_hash"]

        new_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert new_reread["state"] == "active"
        assert new_reread.get("revoked_at") is None

    def test_a_second_rotation_before_promotion_abandons_the_first_pending_candidate_on_the_pointer(
        self, api_keys_repo, users_repo
    ):
        from dynamo.api_keys import _lineage_pointer_key

        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, pending1, _ = api_keys_repo.rotate(item["key_hash"])
        _, pending2, _ = api_keys_repo.rotate(item["key_hash"])

        pointer = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(item["lineage_id"])}
        ).get("Item")
        # The second rotation simply overwrote the pointer's own
        # `pending_key_hash` -- pending1's OWN row is never touched by
        # this call (see `rotate()`'s docstring).
        assert pointer["pending_key_hash"] == pending2["key_hash"]
        assert pointer["current_key_hash"] == item["key_hash"]
        assert api_keys_repo.get_by_hash(pending1["key_hash"])["state"] == "pending"
        assert api_keys_repo.get_by_hash(pending1["key_hash"]).get("revoked_at") is None

    def test_promoting_an_abandoned_pending_candidate_leaves_the_tip_unmoved(
        self, api_keys_repo, users_repo
    ):
        """`promote_pending()` itself refuses (returns None) once a
        NEWER rotation has already overwritten the pointer's
        `pending_key_hash` -- pending1 is not the candidate the pointer
        is waiting on any more."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, pending1, _ = api_keys_repo.rotate(item["key_hash"])
        api_keys_repo.rotate(item["key_hash"])  # abandons pending1

        result = api_keys_repo.promote_pending(pending1["key_hash"], item["lineage_id"])
        assert result is None
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is None

    def test_promote_pending_is_idempotent_against_a_duplicate_call(
        self, api_keys_repo, users_repo
    ):
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, pending, _plain = api_keys_repo.rotate(item["key_hash"])

        first = api_keys_repo.promote_pending(pending["key_hash"], item["lineage_id"])
        assert first is not None
        second = api_keys_repo.promote_pending(pending["key_hash"], item["lineage_id"])
        assert second is None  # already promoted -- nothing left to do

    def test_pending_window_and_reuse_leeway_constants(self):
        """Decision B's two timing constants, pinned so a future edit to
        either is a deliberate, reviewed change, not an accidental one."""
        from dynamo.api_keys import PENDING_WINDOW_MINUTES, REUSE_LEEWAY_SECONDS

        assert PENDING_WINDOW_MINUTES == 60
        assert REUSE_LEEWAY_SECONDS == 10


class TestDecisionBReuseDetection:
    """`mvp.deps._authenticate_api_key`'s state machine for a presented,
    already-dead-or-superseded key: a dead key can be dead for several
    different reasons, and only some of them are a free pass (a benign
    retry race), never the key's own holder finding out later."""

    def test_presenting_the_old_tip_within_leeway_after_promotion_is_benign_and_kills_nothing(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)  # old tip -> ROTATED just now

        with pytest.raises(HTTPException) as exc:
            _promote(old_plain)
        assert exc.value.status_code == 401

        # Still within REUSE_LEEWAY_SECONDS of promotion -- benign, no kill.
        new_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert new_reread.get("revoked_at") is None

    def test_presenting_the_old_tip_past_leeway_after_promotion_kills_the_new_tip(
        self, api_keys_repo, users_repo
    ):
        from dynamo.api_keys import REUSE_LEEWAY_SECONDS

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)
        _push_timestamp_into_the_past(
            api_keys_repo, item["key_hash"], "revoked_at", REUSE_LEEWAY_SECONDS + 5
        )

        with pytest.raises(HTTPException) as exc:
            _promote(old_plain)
        assert exc.value.status_code == 401

        new_reread = api_keys_repo.get_by_hash(new_item["key_hash"])
        assert new_reread.get("revoked_at") is not None

    def test_presenting_a_superseded_pending_candidate_while_its_parent_is_still_tip_is_benign(
        self, api_keys_repo, users_repo
    ):
        """pending1 was abandoned by pending2, but nobody has promoted
        ANYTHING yet -- pending1's own parent (the original tip) is
        still the lineage's tip, so this is a retry race, not reuse."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, pending1, pending1_plain = api_keys_repo.rotate(item["key_hash"])
        api_keys_repo.rotate(item["key_hash"])  # abandons pending1

        with pytest.raises(HTTPException) as exc:
            _promote(pending1_plain)
        assert exc.value.status_code == 401

        # Benign: the original tip is untouched.
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is None

    def test_presenting_a_superseded_pending_candidate_after_the_tip_moved_on_is_reuse(
        self, api_keys_repo, users_repo
    ):
        """pending1 was abandoned by pending2, and pending2 later got
        promoted -- the tip has now moved on from pending1's own parent,
        so presenting pending1 is reuse, not a benign race."""
        item, _ = _mint(
            api_keys_repo,
            users_repo,
            expires_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=5)),
        )
        _, pending1, pending1_plain = api_keys_repo.rotate(item["key_hash"])
        _, pending2, pending2_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(pending2_plain)

        with pytest.raises(HTTPException) as exc:
            _promote(pending1_plain)
        assert exc.value.status_code == 401

        # The tip (pending2, now ACTIVE) was killed as containment.
        assert api_keys_repo.get_by_hash(pending2["key_hash"]).get("revoked_at") is not None

    def test_presenting_a_plain_revoked_key_with_no_rotation_does_not_chase_anything(
        self, api_keys_repo, users_repo
    ):
        """A key revoked by a human (never rotated) is just revoked --
        reuse detection has nothing live to chase and must not misbehave
        on the far more common ordinary-revoke case."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")

        with pytest.raises(HTTPException) as exc:
            _promote(plain)
        assert exc.value.status_code == 401

    def test_a_multi_hop_chain_is_chased_to_the_true_current_tip(
        self, api_keys_repo, users_repo
    ):
        """The thief could present a secret from several rotations back;
        the O(1) lineage-pointer lookup must still find the CURRENT live
        tip, not just one hop forward from the presented key."""
        from dynamo.api_keys import REUSE_LEEWAY_SECONDS

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, gen2, gen2_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(gen2_plain)
        _, gen3, gen3_plain = api_keys_repo.rotate(gen2["key_hash"])
        _promote(gen3_plain)
        # Push the FIRST hop's promotion well past the leeway so
        # presenting the ORIGINAL secret is unambiguous reuse.
        _push_timestamp_into_the_past(
            api_keys_repo, item["key_hash"], "revoked_at", REUSE_LEEWAY_SECONDS + 5
        )

        with pytest.raises(HTTPException):
            _promote(old_plain)

        assert api_keys_repo.get_by_hash(gen3["key_hash"]).get("revoked_at") is not None

    def test_reuse_audit_event_carries_system_actor_lineage_and_presented_key_age(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """The chain-kill must be logged under a distinct system actor
        (not the victim's own user_id), and must carry enough for an
        investigator to tell a race from a real leak."""
        from dynamo.api_keys import REUSE_LEEWAY_SECONDS

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)
        _push_timestamp_into_the_past(
            api_keys_repo, item["key_hash"], "revoked_at", REUSE_LEEWAY_SECONDS + 5
        )

        calls = []
        # `deps.py` imports `log_audit_event` LOCALLY inside the function
        # (to avoid a circular import with `authz`), so patching
        # `mvp.deps.log_audit_event` would patch a name that does not
        # persist between calls -- patch `mvp.authz.log_audit_event`,
        # what the local import actually resolves against.
        monkeypatch.setattr("mvp.authz.log_audit_event", lambda **kw: calls.append(kw))

        with pytest.raises(HTTPException):
            _promote(old_plain)

        assert len(calls) == 1
        call = calls[0]
        assert call["event"] == "api_key_reuse_detected"
        assert call["actor_id"] == "system:reuse-detection"
        assert call["target_id"] == new_item["key_id"]
        assert call["details"]["revoked_key_id"] == new_item["key_id"]
        assert call["details"]["victim_user_id"] == "u-1"
        assert call["details"]["lineage_id"] == item["lineage_id"]
        assert call["details"]["presented_key_id"] == item["key_id"]
        assert call["details"]["presented_key_revoked_at"] is not None
        assert call["details"]["presented_key_state"] == "rotated"

    def test_reuse_detection_failure_does_not_turn_the_401_into_a_500(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """The reuse-detection block runs on the hot auth path and must
        be best-effort: the presented key is ALREADY known-dead
        regardless of whether the chain-kill side effect succeeds."""
        from dynamo.api_keys import REUSE_LEEWAY_SECONDS

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, old_plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, _new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)
        _push_timestamp_into_the_past(
            api_keys_repo, item["key_hash"], "revoked_at", REUSE_LEEWAY_SECONDS + 5
        )

        def _boom(*a, **kw):
            raise RuntimeError("simulated transient dynamodb failure")

        monkeypatch.setattr(api_keys_repo, "revoke_lineage_head", _boom)
        monkeypatch.setattr("mvp.deps.ApiKeysRepository", lambda: api_keys_repo)

        with pytest.raises(HTTPException) as exc:
            _promote(old_plain)
        assert exc.value.status_code == 401


def _refresh_client(monkeypatch, item, plain, scopes):
    """Shared `TestClient` builder for `POST /api/mvp/me/api-keys/refresh`:
    an app carrying only this router, authenticated AS the given key via
    a `get_current_user` override (the route is reached by bearer auth
    on the key itself, never by a path parameter)."""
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


class TestExpiryWarnings:
    """Decision A (coordinator + Fable 5.2, 2026-12-22): emit an audit
    event the first time a key's lineage crosses 30, then 7, days out
    from its own `not_after`. Deduplicated per key so a high-traffic key
    does not log once per request."""

    def _force_not_after(self, api_keys_repo, key_hash, not_after_iso):
        api_keys_repo._table.update_item(
            Key={"key_hash": key_hash},
            UpdateExpression="SET not_after = :na",
            ExpressionAttributeValues={":na": not_after_iso},
        )

    def test_warns_once_when_crossing_the_30_day_threshold(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=20))
        self._force_not_after(api_keys_repo, item["key_hash"], not_after)

        calls = []
        monkeypatch.setattr("mvp.authz.log_audit_event", lambda **kw: calls.append(kw))

        _promote(plain)
        assert len(calls) == 1
        call = calls[0]
        assert call["event"] == "api_key_expiry_warning"
        assert call["actor_id"] == "system:expiry-warning"
        assert call["details"]["threshold_days"] == 30
        assert call["details"]["not_after"] == not_after
        assert call["details"]["lineage_id"] == item["lineage_id"]

        # Deduplicated: a second call at the SAME threshold logs nothing more.
        _promote(plain)
        assert len(calls) == 1

    def test_improves_from_30_to_7_day_threshold_but_does_not_regress(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        calls = []
        monkeypatch.setattr("mvp.authz.log_audit_event", lambda **kw: calls.append(kw))

        self._force_not_after(
            api_keys_repo, item["key_hash"],
            _iso(datetime.now(timezone.utc) + timedelta(days=20)),
        )
        _promote(plain)
        assert [c["details"]["threshold_days"] for c in calls] == [30]

        # Moving closer (7-day threshold) warns again, a tighter one.
        self._force_not_after(
            api_keys_repo, item["key_hash"],
            _iso(datetime.now(timezone.utc) + timedelta(days=5)),
        )
        _promote(plain)
        assert [c["details"]["threshold_days"] for c in calls] == [30, 7]

        # Moving FARTHER away again (still inside 30 days) never re-warns
        # at the looser threshold once the tighter one has fired.
        self._force_not_after(
            api_keys_repo, item["key_hash"],
            _iso(datetime.now(timezone.utc) + timedelta(days=25)),
        )
        _promote(plain)
        assert [c["details"]["threshold_days"] for c in calls] == [30, 7]

    def test_no_warning_far_from_not_after(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        calls = []
        monkeypatch.setattr("mvp.authz.log_audit_event", lambda **kw: calls.append(kw))

        _promote(plain)  # not_after defaults to lineage_max_lifetime_days() out
        assert calls == []

    def test_response_header_set_when_within_30_days_of_not_after(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from fastapi import Depends, FastAPI
        from fastapi.testclient import TestClient

        from mvp.deps import get_current_user

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=5))
        self._force_not_after(api_keys_repo, item["key_hash"], not_after)

        app = FastAPI()

        @app.get("/probe")
        def probe(user=Depends(get_current_user)):
            return {"ok": True}

        resp = TestClient(app).get(
            "/probe", headers={"Authorization": f"Bearer {plain}"}
        )
        assert resp.status_code == 200
        assert resp.headers["X-StratoClave-Key-Not-After"] == not_after
        assert resp.headers["X-StratoClave-Key-Expiry-Warning-Days"] == "7"

    def test_no_header_when_far_from_not_after(
        self, api_keys_repo, users_repo
    ):
        from fastapi import Depends, FastAPI
        from fastapi.testclient import TestClient

        from mvp.deps import get_current_user

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)

        app = FastAPI()

        @app.get("/probe")
        def probe(user=Depends(get_current_user)):
            return {"ok": True}

        resp = TestClient(app).get(
            "/probe", headers={"Authorization": f"Bearer {plain}"}
        )
        assert resp.status_code == 200
        assert "X-StratoClave-Key-Not-After" not in resp.headers


class TestRotationRateLimit:
    """Decision A (coordinator + Fable 5.2, 2026-12-22): self-service
    rotations are limited per LINEAGE per hour -- keyed on `lineage_id`,
    not `key_hash` (the hash churns every rotation, so a key_hash-keyed
    bucket would reset to fresh on every call, defeating the point)."""

    def test_check_rotation_rate_limit_calls_the_ddb_check_with_a_lineage_keyed_bucket(
        self, monkeypatch
    ):
        import core.rate_limit_ddb as ddb
        from core.rate_limit import check_rotation_rate_limit

        calls = []
        monkeypatch.setattr(
            ddb,
            "_check",
            lambda scope, key, limit, window: calls.append((scope, key, limit, window)),
        )
        check_rotation_rate_limit("lineage-abc")
        assert len(calls) == 1
        scope, key, limit, window = calls[0]
        assert scope == "api_key_rotate"
        assert key == "lineage:lineage-abc"
        assert limit == 60
        assert window == 3600

    def test_check_rotation_rate_limit_propagates_rate_limit_exceeded(self, monkeypatch):
        import core.rate_limit_ddb as ddb
        from core.rate_limit import check_rotation_rate_limit

        def _raise(scope, key, limit, window):
            raise ddb.RateLimitExceeded(window)

        monkeypatch.setattr(ddb, "_check", _raise)
        with pytest.raises(ddb.RateLimitExceeded):
            check_rotation_rate_limit("lineage-abc")

    def test_refresh_route_checks_the_rate_limit_keyed_on_the_lineage(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        calls = []
        monkeypatch.setattr(ddb, "_check", lambda scope, key, limit, window: calls.append(key))
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 200
        assert calls == [f"lineage:{item['lineage_id']}"]

    def test_refresh_route_maps_rate_limit_exceeded_to_429(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        import core.rate_limit_ddb as ddb

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)

        def _raise(scope, key, limit, window):
            raise ddb.RateLimitExceeded(window)

        monkeypatch.setattr(ddb, "_check", _raise)
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 429
        # Untouched: the rate limit fired before rotate() ever ran.
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is None


class TestRefreshEndpoint:
    """POST /api/mvp/me/api-keys/refresh: authenticated as the key
    itself, rotates it. Decision B: the response's `previous_key_id` has
    NOT stopped authenticating yet -- it keeps working until
    `plaintext_key` is used for the first time."""

    def test_rotates_and_returns_a_new_pending_plaintext(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["plaintext_key"] != plain
        assert body["key_id"] != item["key_id"]
        assert body["previous_key_id"] == item["key_id"]
        assert body["expires_at"] > soon
        assert body["state"] == "pending"

        # The caller's OLD credential is UNTOUCHED -- it keeps
        # authenticating until the new one is actually used once.
        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread.get("revoked_at") is None

        # The new secret works the first time it is presented.
        _promote(body["plaintext_key"])
        assert api_keys_repo.get_by_hash(item["key_hash"])["revoked_at"] is not None

    def test_rejects_a_pre_decision_b_request_body_with_422(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """`RefreshApiKeyRequest` is empty on purpose, `extra="forbid"` --
        a pre-Decision-B client sending the old `{"expires_in_days": N}`
        body gets an explicit 422, not a silently ignored field."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post(
            "/api/mvp/me/api-keys/refresh", json={"expires_in_days": 30}
        )
        assert resp.status_code == 422
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is None

    def test_capped_rotation_is_truthful_in_response_row_and_audit(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """When the lineage's `not_after` ceiling is reached before the
        preserved `rotation_ttl_days` would be, the response, the
        persisted row, and the audit event must all agree on the REAL
        (capped) expiry."""
        from dynamo.api_keys import _lineage_pointer_key

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=soon, rotation_ttl_days=90
        )
        # Pin the ceiling well below the 90-day TTL this lineage carries.
        not_after = _iso(datetime.now(timezone.utc) + timedelta(days=10))
        api_keys_repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="SET not_after = :na",
            ExpressionAttributeValues={":na": not_after},
        )
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})
        calls = []
        monkeypatch.setattr("mvp.me_api_keys.log_audit_event", lambda **kw: calls.append(kw))

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 200
        body = resp.json()

        assert body["expires_at"] == not_after

        new_row = api_keys_repo.find_any_by_key_id(body["key_id"])
        assert new_row is not None
        assert new_row["expires_at"] == not_after
        assert new_row["not_after"] == not_after
        assert new_row["state"] == "pending"

        pointer = api_keys_repo._table.get_item(
            Key={"key_hash": _lineage_pointer_key(new_row["lineage_id"])}
        ).get("Item")
        assert pointer["not_after"] == not_after
        assert pointer["pending_key_hash"] == new_row["key_hash"]
        assert pointer["current_key_hash"] == item["key_hash"]

        assert len(calls) == 1
        call = calls[0]
        assert call["details"]["expires_at"] == not_after
        assert call["details"]["expires_at"] == body["expires_at"]
        assert call["details"]["not_after"] == not_after
        assert call["details"]["rotation_ttl_days"] == 90
        assert call["details"]["state"] == "pending"

    def test_422_when_rotating_an_ephemeral_key(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Ephemeral wrapper keys must be refused at the endpoint too,
        not just at the repository layer."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo,
            users_repo,
            expires_at=soon,
            scopes=["messages:send", "apikeys:refresh-self"],
            ephemeral=True,
        )
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 422
        reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert reread.get("revoked_at") is None
        assert reread["expires_at"] == soon

    def test_422_when_the_key_is_already_revoked(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        api_keys_repo.revoke(item["key_hash"], actor_user_id="u-1")
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 422

    def test_503_when_rotate_raises_a_transient_client_error(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """`rotate()` re-raises a `ClientError` when a transaction's
        `CancellationReasons` do not unambiguously say "refused" -- that
        means "retry", not "cannot rotate", so the route must map it to
        a 503, not let it surface as an unhandled 500."""
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})

        def _boom(*a, **kw):
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "x"}},
                "TransactWriteItems",
            )

        monkeypatch.setattr(api_keys_repo, "rotate", _boom)
        monkeypatch.setattr("mvp.me_api_keys.ApiKeysRepository", lambda: api_keys_repo)

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 503

    def test_audit_event_carries_previous_key_id_and_new_expiry(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(api_keys_repo, users_repo, expires_at=soon)
        client = _refresh_client(monkeypatch, item, plain, {"apikeys:refresh-self"})
        calls = []
        monkeypatch.setattr("mvp.me_api_keys.log_audit_event", lambda **kw: calls.append(kw))

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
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
        assert call["details"]["state"] == "pending"
        assert call["details"]["lineage_id"] == item["lineage_id"]

    def test_401_when_the_caller_is_not_api_key_authenticated(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """A human, Cognito-authenticated caller has no `api_key_hash`
        of its own to rotate -- this endpoint is specifically for a key
        rotating itself, not a human managing one of their keys by id."""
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
        resp = TestClient(app).post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 401

    def test_403_when_the_scope_is_absent_matches_other_self_service_routes(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """Without the scope, `require_permission` denies before the
        route body ever runs -- the same gate every other
        apikeys:*-self route already uses."""
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, plain = _mint(
            api_keys_repo, users_repo, expires_at=soon, scopes=["messages:send"]
        )
        client = _refresh_client(monkeypatch, item, plain, {"messages:send"})

        resp = client.post("/api/mvp/me/api-keys/refresh", json={})
        assert resp.status_code == 403

    def test_refresh_request_body_accepts_no_fields(self):
        from mvp.me_api_keys import RefreshApiKeyRequest
        from pydantic import ValidationError

        RefreshApiKeyRequest()
        with pytest.raises(ValidationError):
            RefreshApiKeyRequest(expires_in_days=30)


class TestDefaultScopesAreNarrower:
    """#345 item 2: a newly minted key's default scopes no longer
    include `usage:read-self`. `apikeys:refresh-self` is also NOT a
    default (security review, 2026-12-22): a scope that lets a key
    rotate itself is opt-in, the same as every other scope -- defaulting
    it on would hand self-rotation to every key minted without an
    explicit list, including one an attacker later leaks."""

    def test_default_scopes_shape(self):
        from mvp.me_api_keys import DEFAULT_SCOPES

        assert DEFAULT_SCOPES == ["messages:send"]

    def test_an_explicit_request_can_still_ask_for_refresh_self(
        self, api_keys_repo, users_repo
    ):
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
        minted keys. A key already in DynamoDB before this change,
        carrying the old default (messages:send + usage:read-self), is
        read back unchanged -- nothing rewrites stored scopes
        retroactively."""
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
    """Migration: backend/permissions.json's `user` and `team_lead`
    roles must carry `apikeys:refresh-self` so an existing deployment
    picks it up automatically on next restart."""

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


class TestLineageHeadSurvivesManyRotations:
    """Round-2 Fable finding (the most severe one): round 1's
    `revoke_rotation_chain` was bounded to 10 hops. `revoke_lineage_head()`
    has no such bound: it is a single consistent read against the lineage
    pointer, which always names the true current tip no matter how many
    rotations separate it from the key being investigated."""

    def test_presenting_the_original_key_after_fifteen_rotations_still_kills_the_final_head(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, original_plain = _mint(api_keys_repo, users_repo, expires_at=soon)

        current_hash = item["key_hash"]
        final_item = None
        for _ in range(15):  # > the round-1 10-hop bound
            _, final_item, final_plain = api_keys_repo.rotate(current_hash)
            _promote(final_plain)
            current_hash = final_item["key_hash"]

        assert final_item is not None
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is None

        with pytest.raises(HTTPException):
            _promote(original_plain)

        # The FINAL (15th-generation) live key is revoked even though the
        # presented secret is 15 rotations removed from it.
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is not None

    def test_revoke_all_for_user_also_reaches_the_final_head_past_ten_rotations(
        self, api_keys_repo, users_repo
    ):
        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)

        current_hash = item["key_hash"]
        final_item = None
        for _ in range(12):
            _, final_item, final_plain = api_keys_repo.rotate(current_hash)
            _promote(final_plain)
            current_hash = final_item["key_hash"]

        revoked_count = api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")
        assert revoked_count >= 1
        assert api_keys_repo.get_by_hash(final_item["key_hash"]).get("revoked_at") is not None


class TestLegacyRowsWithoutLineageId:
    """Round-3 Fable finding (blocker 1): a row that existed in the
    table BEFORE this feature shipped has no `lineage_id` of its own.
    `rotate()` backfills the fallback value (its own `key_hash`) onto
    the OLD row too, via `if_not_exists`, in the same transaction."""

    def _mint_legacy_row_without_lineage_id(self, api_keys_repo, users_repo, user_id="u-1"):
        """Construct a row the way the table would have looked BEFORE
        `lineage_id` existed: everything `create()` would have written,
        minus that one attribute."""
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

        api_keys_repo.rotate(item["key_hash"])

        old_reread = api_keys_repo.get_by_hash(item["key_hash"])
        assert old_reread.get("lineage_id") == item["key_hash"]

    def test_legacy_row_reuse_detection_works_after_its_first_rotation(
        self, api_keys_repo, users_repo
    ):
        item, legacy_plain = self._mint_legacy_row_without_lineage_id(api_keys_repo, users_repo)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)
        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is None

        # Push the legacy row's own promotion timestamp outside
        # REUSE_LEEWAY_SECONDS first -- this test is about the backfill
        # chase, not the leeway window (that is `TestDecisionBReuseDetection`'s
        # job), so without this the fast round-trip above would still be
        # within the leeway and get the benign-retry pass instead of a
        # kill, same as every other reuse-detection test in this file.
        from dynamo.api_keys import REUSE_LEEWAY_SECONDS

        _push_timestamp_into_the_past(
            api_keys_repo, item["key_hash"], "revoked_at", REUSE_LEEWAY_SECONDS + 5
        )

        # Before the backfill fix, this would raise 401 (correctly -- the
        # presented key is revoked) but silently fail to chase the live
        # successor, because the presented row carried no `lineage_id`
        # at all for `deps.py` to look up.
        with pytest.raises(HTTPException):
            _promote(legacy_plain)

        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is not None

    def test_revoke_all_for_user_also_chases_a_legacy_rows_lineage(
        self, api_keys_repo, users_repo
    ):
        item, _ = self._mint_legacy_row_without_lineage_id(api_keys_repo, users_repo)
        _, new_item, new_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(new_plain)

        api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")
        assert api_keys_repo.get_by_hash(new_item["key_hash"]).get("revoked_at") is not None


class TestRevokeLineageHeadIsAtomicAgainstAConcurrentRotation:
    """Round-3 Fable finding (blocker 2, the most severe round-3
    finding): the revoke itself is a single conditional `update_item`
    (`attribute_not_exists(revoked_at)`), which DynamoDB evaluates with
    a strongly consistent read as part of the write; on a condition
    failure it re-reads the pointer and retries against whatever the
    fresh head is, bounded to 5 attempts.

    Under Decision B, `rotate()` itself never moves the pointer's
    `current_key_hash` -- only `promote_pending()` does. The race this
    class pins is therefore a PROMOTION landing in the gap between
    `revoke_lineage_head()`'s read and its conditional kill, not a bare
    rotation (which, by design, cannot move the tip at all)."""

    def test_a_promotion_landing_between_the_read_and_the_kill_is_chased_to_the_new_head(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, head1, head1_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(head1_plain)
        _, head2, head2_plain = api_keys_repo.rotate(head1["key_hash"])

        original_update_item = api_keys_repo._table.update_item
        state = {"triggered": False}

        def _racy_update_item(*, Key, **kwargs):
            if not state["triggered"] and Key.get("key_hash") == head1["key_hash"]:
                state["triggered"] = True
                # Simulate a PROMOTION of head2 landing in the exact gap
                # between `revoke_lineage_head()`'s pointer read and its
                # conditional revoke attempt below.
                _promote(head2_plain)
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
        # since the real concurrent promotion already advanced it) and
        # killed the true current head, not the stale one it first read.
        assert revoked_hash == head2["key_hash"]
        assert api_keys_repo.get_by_hash(head2["key_hash"]).get("revoked_at") is not None

    def test_a_head_already_revoked_by_someone_else_returns_none_without_looping_forever(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        """If the pointer does NOT advance after a conditional-check
        failure, the head was independently revoked by something else
        (a benign double-kill race) -- there is nothing left to chase."""
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)
        _, head1, head1_plain = api_keys_repo.rotate(item["key_hash"])
        _promote(head1_plain)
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
    and then revokes them. Under Decision B, a `rotate()` that races the
    enumeration produces an unconfirmed PENDING successor the snapshot
    never saw -- unlike the ACTIVE tip (chased via the lineage pointer's
    `current_key_hash`, which `revoke_lineage_head()` always re-reads
    fresh), a still-unconfirmed PENDING candidate is only named by the
    pointer's `pending_key_hash`, which `revoke_lineage_pending()` is
    what chases. The test below captures the enumeration BEFORE the
    rotation commits and monkeypatches `list_by_user` to return that
    STALE snapshot, which is what the real race looks like."""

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
        # producing an unconfirmed PENDING successor the snapshot never
        # saw. The ORIGINAL key is still the tip (nothing promoted it
        # away) and is still live too.
        _, successor, _ = api_keys_repo.rotate(item["key_hash"])
        assert api_keys_repo.get_by_hash(successor["key_hash"]).get("revoked_at") is None
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is None

        # Force the sweep to see only the stale (pre-rotation) snapshot,
        # reproducing the actual race window instead of letting the
        # real, already-fresh enumeration paper over it.
        monkeypatch.setattr(api_keys_repo, "list_by_user", lambda *a, **kw: stale_snapshot)

        revoked_count = api_keys_repo.revoke_all_for_user("u-1", actor_user_id="admin-1")

        assert revoked_count >= 2  # the (now-revoked) tip + the chased pending successor
        # The tip, which the snapshot DID see, is revoked.
        assert api_keys_repo.get_by_hash(item["key_hash"]).get("revoked_at") is not None
        # The unconfirmed successor, which the sweep's own enumeration
        # never saw, was still found and killed via the lineage
        # pointer's `pending_key_hash`.
        assert api_keys_repo.get_by_hash(successor["key_hash"]).get("revoked_at") is not None
        assert api_keys_repo.get_by_hash(successor["key_hash"]).get("state") == "superseded"


class TestTransactionCancellationReasonsAreInspected:
    """2026-12-22 hardening, round-1 Fable finding: a
    `TransactionCanceledException` whose `CancellationReasons` are NOT
    all `ConditionalCheckFailed` (a transient `TransactionConflict`,
    throttling, ...) must not come back as the same permanent-looking
    refusal a real `ConditionalCheckFailed` gets. Round-2 Fable finding:
    an EMPTY `CancellationReasons` list must not be misread as a refusal
    either -- Python's `all([])` is vacuously True."""

    def test_a_transient_conflict_reason_is_raised_not_swallowed(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)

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
            api_keys_repo.rotate(item["key_hash"])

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
            api_keys_repo.rotate(item["key_hash"])

    def test_an_all_conditionalcheckfailed_cancellation_still_returns_none(
        self, api_keys_repo, users_repo, monkeypatch
    ):
        from botocore.exceptions import ClientError

        soon = _iso(datetime.now(timezone.utc) + timedelta(minutes=5))
        item, _ = _mint(api_keys_repo, users_repo, expires_at=soon)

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

        result = api_keys_repo.rotate(item["key_hash"])
        assert result is None


class TestCreateRouteRefusesApiKeyAuth:
    """Round-5 Fable finding: `POST /api/mvp/me/api-keys`'s 403-on-
    `auth_kind == "api_key"` guard is load-bearing evidence that reaching
    `not_after` genuinely forces a human Cognito login, not just another
    API key call."""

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
        # that `create()` strips before the actual `put_item` call.
        rows = api_keys_repo.list_by_user("u-1", include_revoked=True)
        assert [r["key_hash"] for r in rows] == [item["key_hash"]]


def test_authentication_right_after_promotion_does_not_trust_a_stale_row(
    api_keys_repo, users_repo, monkeypatch
):
    """#416: a large request authenticates twice in quick succession. An
    eventually consistent read can still show the just-promoted key as
    `pending`, which reads as abandoned and revokes the whole lineage."""
    from dynamo import ApiKeysRepository

    item, _ = _mint(api_keys_repo, users_repo)
    _old, _new, plain = api_keys_repo.rotate(item["key_hash"])
    real_get = ApiKeysRepository.get_by_hash
    first_seen: dict = {}

    def lagging_get(self, key_hash, *, consistent=False):
        row = real_get(self, key_hash, consistent=True)
        stale = first_seen.setdefault(key_hash, dict(row) if row else row)
        return row if consistent else stale

    monkeypatch.setattr(ApiKeysRepository, "get_by_hash", lagging_get)
    _promote(plain)
    _promote(plain)


def test_a_concurrent_first_use_is_not_judged_abandoned(
    api_keys_repo, users_repo, monkeypatch
):
    """Another request promotes the candidate between this one's row read and
    its pointer read."""
    from dynamo import ApiKeysRepository

    item, _ = _mint(api_keys_repo, users_repo)
    _old, _new, plain = api_keys_repo.rotate(item["key_hash"])
    real_pointer = ApiKeysRepository.get_lineage_pointer
    raced: list = []

    def pointer_after_the_other_request(self, lineage_id):
        if not raced:
            raced.append(True)
            _promote(plain)
        return real_pointer(self, lineage_id)

    monkeypatch.setattr(
        ApiKeysRepository, "get_lineage_pointer", pointer_after_the_other_request
    )
    _promote(plain)
    _promote(plain)


def test_authentication_reads_keys_consistently(api_keys_repo, users_repo, monkeypatch):
    """Revocation decisions, including the old key's look at the new tip, must not
    rest on a lagging replica."""
    from fastapi import HTTPException

    from dynamo import ApiKeysRepository

    item, old_plain = _mint(api_keys_repo, users_repo)
    _old, _new, plain = api_keys_repo.rotate(item["key_hash"])
    _promote(plain)
    real_get = ApiKeysRepository.get_by_hash
    reads: list = []

    def recording_get(self, key_hash, *, consistent=False):
        reads.append(consistent)
        return real_get(self, key_hash, consistent=consistent)

    monkeypatch.setattr(ApiKeysRepository, "get_by_hash", recording_get)
    with pytest.raises(HTTPException):
        _promote(old_plain)  # within the reuse leeway: reads its row and the tip
    assert len(reads) == 2 and all(reads)
