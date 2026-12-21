"""ApiKeys table (Phase C).

Long-lived API keys issued to Gateway clients such as cowork.
The plaintext key (`sk-stratoclave-<32chars>`) is never stored server-side;
only the SHA-256 hash is persisted in DynamoDB.

Table design (iac/lib/dynamodb-stack.ts):
  PK: key_hash (String, sha256 hex)
  GSI user-id-index: PK user_id, SK created_at
  Attributes:
    key_hash: str            hex of sha256(plaintext)
    key_id: str              masked display ID "sk-stratoclave-XXXX…YYYY"
    user_id: str             owner's Cognito sub
    name: str                user-supplied label (optional)
    scopes: list[str]        granted permission strings
    created_at: str (ISO)
    expires_at: str or None  None = no expiry
    not_after: str (ISO)    absolute, lineage-wide ceiling (coordinator finding,
                             2026-12-22). Fixed ONCE, at the lineage's first key's
                             create() time, and copied UNCHANGED onto every later
                             row of the lineage and its lineage pointer by
                             rotate() -- never moved forward by rotation. Every
                             rotate() caps the new row's own expires_at to
                             min(requested, not_after), and refuses outright once
                             now >= not_after, forcing re-creation via create()
                             (mvp/me_api_keys.py's POST /api/mvp/me/api-keys
                             explicitly refuses an api_key-authenticated caller
                             with 403 -- "cannot be used to create other API
                             keys" -- so this really does require a human
                             Cognito session, not just another key). A fresh
                             create() call starts a brand-new lineage with its
                             own fresh not_after. See rotate()'s docstring and
                             LINEAGE_MAX_LIFETIME_DAYS. Rows
                             predating this field fall back to created_at (their
                             own, real historical timestamp, not "now") plus the
                             same ceiling, backfilled at their first rotate() call.
    revoked_at: str or None  None = active
    last_used_at: str or None
    created_by: str          normally user_id; actor.user_id for admin-issued keys
    ephemeral: bool          True for short-lived wrapper keys (see create()); never
                             refreshed or rotated, see ApiKeysRepository.rotate()
    lineage_id: str          set at create() time on every row (round-2 hardening,
                             2026-12-22). Stable across ApiKeysRepository.rotate()
                             calls so one automated identity can be traced across
                             any number of secret rotations even though
                             key_hash/key_id churn. Rows predating this field fall
                             back to key_hash alone at rotate() time (round-3
                             fix: key_id is a masked display string with no
                             uniqueness guarantee, so it is not a safe fallback;
                             key_hash is this table's own primary key and IS
                             unique by construction).
    rotated_from: str        optional. The key_hash of the secret this one replaced,
                             set only on items produced by rotate().
    rotated_to: str          optional, informational only (not load-bearing for any
                             security check -- see current_key_hash below). Set on
                             the OLD item by rotate(), for a human investigator
                             tracing one secret to its immediate successor by hand.

  This table also holds a second kind of row, a lineage pointer, which is NOT
  a key a human or service ever authenticates with:
    key_hash: str            LINEAGE_POINTER_PREFIX ("lineage#") + lineage_id.
                              Can never collide with a real key_hash (a 64-char
                              lowercase hex SHA-256 digest never starts with
                              "lineage#").
    record_type: str         "lineage_pointer". list_all() filters rows with this
                              attribute out of the admin "every key" listing.
    current_key_hash: str    the key_hash of the CURRENT live tip of this lineage.
                              Upserted by rotate() in the same transaction as the
                              key it rotates, and read with a consistent read by
                              ApiKeysRepository.revoke_lineage_head() -- the O(1)
                              primitive deps.py's reuse detection and
                              revoke_all_for_user()'s race-closing chase both use.
                              Deliberately carries no user_id, so it is invisible
                              to the user-id-index GSI query list_by_user() runs
                              (DynamoDB GSIs are sparse) and never appears there.
    not_after: str (ISO)    the same lineage-wide ceiling carried on every row
                              of this lineage (see above). Kept here too so a
                              future reader of the pointer alone (without also
                              reading the current head) can answer "when does
                              this lineage stop being extendable" directly.
    updated_at: str (ISO)

Constraints:
  - Maximum 5 active keys per user (revoked_at is None and expires_at > now)
  - Revocation is logical (sets revoked_at, does not delete the row)
"""
from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .client import get_dynamodb_resource


MAX_ACTIVE_KEYS_PER_USER = 5
KEY_PREFIX = "sk-stratoclave-"
# Length of the random portion (excluding the prefix). 32 bytes base58 ≈ 43 chars,
# but 32 base64url chars provide sufficient entropy (192 bits).
KEY_RANDOM_LEN = 32

# Round-2 hardening (2026-12-22): the partition-key prefix for a lineage
# pointer row. `rotate()` upserts one of these per lineage on every
# rotation; it is the O(1) replacement for the old `rotated_to` hop-chase
# (see `revoke_lineage_head()` for why the hop-chase had to go). A pointer
# row's `key_hash` is this prefix + the lineage id, so it can never collide
# with a real key_hash (a 64-char lowercase hex SHA-256 digest never starts
# with "lineage#"), and it deliberately carries no `user_id`, so it is
# invisible to the `user-id-index` GSI (DynamoDB GSIs are sparse) and never
# surfaces in `list_by_user()`. `list_all()` filters it out explicitly by
# `record_type` for the same reason it must not appear in the admin
# "every key" listing.
LINEAGE_POINTER_PREFIX = "lineage#"
LINEAGE_POINTER_RECORD_TYPE = "lineage_pointer"

# Coordinator finding (2026-12-22, after round 3): round 2 and round 3 both
# flagged the lineage lifetime as uncapped and accepted it as a documented,
# deferred residual -- as long as a lineage can rotate forever, a leaker
# holding `apikeys:refresh-self` can keep re-rotating the SAME lineage to a
# fresh `expires_at` indefinitely, so "contained until the next rotation"
# never actually becomes a bound. `LINEAGE_MAX_LIFETIME_DAYS` is the
# absolute ceiling fixed once, at the FIRST key of a lineage's `create()`
# time, and carried forward UNCHANGED by every `rotate()` call afterward
# (see `rotate()`'s docstring). It matches the existing per-request ceiling
# `REFRESH_EXPIRES_DAYS_MAX` in `mvp/me_api_keys.py` -- the same number
# already chosen as "the longest a single key should ever be allowed to
# claim," now also enforced as the longest a whole LINEAGE may claim across
# any number of rotations, not just a single request.
LINEAGE_MAX_LIFETIME_DAYS = 3650


def _lineage_pointer_key(lineage_id: str) -> str:
    return f"{LINEAGE_POINTER_PREFIX}{lineage_id}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _add_days(iso_str: str, days: int) -> str:
    """Add `days` to an ISO-8601 timestamp this module itself produced
    (always UTC-aware, via `_now_iso()` or an equivalent `.isoformat()`
    call), returning another ISO-8601 string. Used to compute a
    lineage's `not_after` ceiling from a fixed base time (either "now",
    for a brand-new lineage, or a legacy row's own historical
    `created_at`, so a pre-migration row does not get extra runway
    relative to a row created today)."""
    return (datetime.fromisoformat(iso_str) + timedelta(days=days)).isoformat()


def _table_name() -> str:
    return os.getenv("DYNAMODB_API_KEYS_TABLE", "stratoclave-api-keys")


class ApiKeyLimitExceededError(Exception):
    """Raised when a user has reached the active API key limit."""


class ApiKeyNotFoundError(Exception):
    """Raised when the specified key does not exist or is out of scope."""


# ---------------------------------------------------------------
# Key generation / hashing helpers
# ---------------------------------------------------------------
def generate_plain_key() -> str:
    """Generate a new plaintext key. Return it to the client once and then discard."""
    # base64url: 32 bytes = 43 chars (no padding), characters are [A-Za-z0-9_-].
    raw = secrets.token_urlsafe(KEY_RANDOM_LEN)
    # Truncate to ensure consistent length regardless of the platform.
    raw = raw[:KEY_RANDOM_LEN]
    return f"{KEY_PREFIX}{raw}"


def hash_key(plain: str) -> str:
    """SHA-256 hex."""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def build_key_id(plain: str) -> str:
    """Build a display-safe identifier by keeping the first 4 and last 4 characters, masking the middle."""
    body = plain[len(KEY_PREFIX):]
    if len(body) <= 8:
        return f"{KEY_PREFIX}{body}"
    return f"{KEY_PREFIX}{body[:4]}...{body[-4:]}"


def is_api_key(token: str) -> bool:
    return isinstance(token, str) and token.startswith(KEY_PREFIX)


# ---------------------------------------------------------------
# Repository
# ---------------------------------------------------------------
class ApiKeysRepository:
    def __init__(self, table_name: Optional[str] = None) -> None:
        self._table = get_dynamodb_resource().Table(table_name or _table_name())

    # ----- read -----
    def get_by_hash(self, key_hash: str) -> Optional[dict[str, Any]]:
        resp = self._table.get_item(Key={"key_hash": key_hash})
        return resp.get("Item")

    def list_by_user(
        self, user_id: str, *, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        resp = self._table.query(
            IndexName="user-id-index",
            KeyConditionExpression=Key("user_id").eq(user_id),
            ScanIndexForward=False,  # newest first
        )
        items = resp.get("Items", [])
        if include_revoked:
            return items
        return [it for it in items if not it.get("revoked_at")]

    def find_by_user_and_key_id(
        self, user_id: str, key_id: str
    ) -> Optional[dict[str, Any]]:
        """Resolve an owner's key by its masked `key_id` (the value shown
        in `api-key list` output).

        This indirection exists so that revoke endpoints do not need to
        put the SHA-256 `key_hash` in the URL path — the hash is the
        primary lookup key and putting it in ALB / CloudFront access
        logs creates a long-lived enumeration material even after the
        key is rotated.

        Returns None if no key matches — callers must always check ownership
        via this function before doing anything that reveals the row.
        """
        for item in self.list_by_user(user_id, include_revoked=True):
            if str(item.get("key_id")) == key_id:
                return item
        return None

    def find_by_key_id_under_user(
        self, *, user_id: str, key_id: str
    ) -> Optional[dict[str, Any]]:
        """Scoped lookup by masked `key_id` within a single owner.

        C-D (2026-04 critical sweep): the pre-C-D implementation did a
        full `Scan` of the api-keys table to let an admin revoke by
        `key_id` alone. That left the entire credential ledger (every
        SHA-256 key hash + owner + scopes) reachable from any backend
        RCE. The new admin flow requires the owning `user_id` in the
        URL — it is already shown in the admin UI next to every key —
        and we Query the existing `user-id-index` GSI instead.

        Linear over the user's own keys (≤ 5 active + a few revoked)
        so the cost is bounded.
        """
        for item in self.list_by_user(user_id, include_revoked=True):
            if str(item.get("key_id")) == key_id:
                return item
        return None

    def count_active(self, user_id: str) -> int:
        """Count the user's *persistent* active keys.

        P1-B: ephemeral wrapper keys (minted by `stratoclave claude`)
        are excluded from this count. They self-revoke on child exit
        and carry a short TTL, so counting them against the cap would
        lock humans out of minting their own keys whenever a claude
        session was alive.
        """
        now = _now_iso()
        active = 0
        for it in self.list_by_user(user_id, include_revoked=False):
            expires_at = it.get("expires_at")
            if expires_at and expires_at <= now:
                continue
            if it.get("ephemeral"):
                continue
            active += 1
        return active

    def list_all(
        self, *, cursor: Optional[dict[str, Any]] = None, limit: int = 100
    ) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
        """Admin-scope "every key" listing (`GET /api/mvp/admin/api-keys`,
        its only caller).

        Round-2 hardening (2026-12-22): excludes lineage-pointer rows via
        `record_type` -- those rows exist purely as `rotate()`'s O(1)
        reuse-detection bookkeeping (see `revoke_lineage_head()`) and were
        never a key an admin issued; surfacing them in this listing would
        both leak an internal implementation detail and break
        `ApiKeySummary(**api_key_to_public_dict(it))` (a pointer row has no
        `user_id`, `scopes`, etc.). Note like any `FilterExpression` +
        `Limit` Scan, a page can legitimately return fewer than `limit`
        real keys after filtering even though more exist past
        `LastEvaluatedKey` -- this is the existing, accepted behaviour of
        every Scan+Filter combinator in this file (see
        `find_any_by_key_id`'s own comment on Scan cost), not a new
        correctness gap; pointer rows are rare (one per lineage that has
        rotated at least once) so under-filled pages should be rare too.
        """
        kwargs: dict[str, Any] = {
            "Limit": min(limit, 200),
            "FilterExpression": Attr("record_type").not_exists(),
        }
        if cursor:
            kwargs["ExclusiveStartKey"] = cursor
        resp = self._table.scan(**kwargs)
        return resp.get("Items", []), resp.get("LastEvaluatedKey")

    def find_any_by_key_id(self, key_id: str) -> Optional[dict[str, Any]]:
        """Admin-scope lookup by masked `key_id` across every user.

        Sweep-4 C-Latent-1 (2026-04-30 round-5 review): this method used
        to exist pre-sweep-3 but was lost during a server-side squash,
        leaving ``admin_api_keys.revoke_any_api_key_by_key_id`` calling
        a NameError at runtime. Admins therefore could not revoke a
        compromised key via the supported ``DELETE /api/mvp/admin/
        api-keys/by-key-id/{key_id}`` path.

        Implementation notes:
          * Uses a full-table Scan with FilterExpression on ``key_id``.
            The ``api-keys`` table is in the backend task role's Scan
            allowlist (see ``iac/lib/ecs-stack.ts`` sweep-4 C-D comment)
            so this is authorised.
          * Scan is paginated (via ``ExclusiveStartKey``) to guarantee
            correctness if the table grows past 1 MB. In practice a
            Stratoclave deployment holds O(100) active keys, so the
            common case is a single page.
          * Auditors (us) chose Scan + Filter over a dedicated
            ``key-id-index`` GSI because the key-id is only ~16 chars
            of masked prefix / suffix and the administrative revoke
            path is rare enough that the Scan cost is acceptable. A
            future optimisation could add a GSI; we pin the Scan
            behaviour via a regression test in
            ``tests/test_api_keys.py``.
          * Returns None if no key matches.
        """
        kwargs: dict[str, Any] = {
            "FilterExpression": Attr("key_id").eq(key_id),
            "Limit": 200,
        }
        while True:
            resp = self._table.scan(**kwargs)
            for item in resp.get("Items", []):
                # Filter is server-side; but defensively re-check here
                # to avoid an empty-string collision on an unindexed
                # item shape.
                if str(item.get("key_id") or "") == key_id:
                    return item
            last = resp.get("LastEvaluatedKey")
            if not last:
                return None
            kwargs["ExclusiveStartKey"] = last

    # ----- write -----
    def create(
        self,
        *,
        user_id: str,
        name: str,
        scopes: list[str],
        expires_at: Optional[str],
        created_by: str,
        ephemeral: bool = False,
    ) -> tuple[dict[str, Any], str]:
        """Create a new API key. Returns a (DB item, plaintext) tuple.

        The plaintext can only be returned once — surface it immediately in
        the API response and then discard it. Only the key_hash is stored in DynamoDB.

        ``ephemeral=True`` (P1-B): caller is the CLI `claude` wrapper
        minting a throwaway key for a single child-process lifetime.
        Ephemeral keys:
            * do NOT count against the per-user ``MAX_ACTIVE_KEYS_PER_USER``
              cap (so running ``stratoclave claude`` repeatedly never
              locks out a human's ability to mint their own keys);
            * are marked ``ephemeral: true`` in DynamoDB so audit
              tooling can distinguish them from human-held keys;
            * should always carry a short ``expires_at`` (minutes-level)
              so even a missed revoke on abnormal exit decays quickly.
        """
        if not scopes:
            raise ValueError("scopes must not be empty")
        if not ephemeral and self.count_active(user_id) >= MAX_ACTIVE_KEYS_PER_USER:
            raise ApiKeyLimitExceededError(
                f"user {user_id} already has {MAX_ACTIVE_KEYS_PER_USER} active api keys"
            )
        plain = generate_plain_key()
        key_hash = hash_key(plain)
        now = _now_iso()
        # Coordinator finding (2026-12-22): `not_after` is the absolute,
        # lineage-wide ceiling -- fixed HERE, once, at this lineage's
        # first key, never moved forward by any later `rotate()` call
        # (see `rotate()`'s docstring for how it is carried forward and
        # enforced). Ephemeral keys never rotate at all (`rotate()`
        # refuses on `ephemeral`), so their own short `expires_at` IS
        # already their natural ceiling -- giving them the general
        # 3650-day ceiling instead would be meaningless (they die long
        # before it matters) but is still supplied as a defensive
        # fallback for the degenerate case of an ephemeral key minted
        # with no `expires_at` at all.
        if ephemeral:
            not_after = expires_at or _add_days(now, LINEAGE_MAX_LIFETIME_DAYS)
        else:
            not_after = _add_days(now, LINEAGE_MAX_LIFETIME_DAYS)
        item: dict[str, Any] = {
            "key_hash": key_hash,
            "key_id": build_key_id(plain),
            "user_id": user_id,
            "name": name or "",
            "scopes": list(scopes),
            "created_at": now,
            "expires_at": expires_at,  # None = no expiry
            "not_after": not_after,
            "revoked_at": None,
            "last_used_at": None,
            "created_by": created_by,
            "ephemeral": ephemeral,
            # Round-2 hardening (2026-12-22): every key gets a `lineage_id`
            # at mint time, not just at its first `rotate()`. This is what
            # lets `rotate()` maintain a single lineage-pointer row from
            # the very first rotation onward instead of having to special-
            # case "this is the first rotation this lineage has ever had."
            # Ephemeral keys get one too even though they can never rotate
            # (see `rotate()`'s refusal list) -- it costs nothing and keeps
            # every row in this table carrying the same shape.
            "lineage_id": str(uuid.uuid4()),
        }
        # DynamoDB cannot store None; drop keys whose value is None.
        db_item = {k: v for k, v in item.items() if v is not None}
        try:
            self._table.put_item(
                Item=db_item,
                ConditionExpression="attribute_not_exists(key_hash)",
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                # Extremely unlikely, but the generated key collided with an existing one (1 in 2^192).
                raise RuntimeError("api key collision, regenerate")
            raise
        return item, plain

    def revoke(self, key_hash: str, *, actor_user_id: str) -> dict[str, Any]:
        """Soft-delete the key. Succeeds idempotently if already revoked."""
        now = _now_iso()
        try:
            resp = self._table.update_item(
                Key={"key_hash": key_hash},
                UpdateExpression="SET revoked_at = if_not_exists(revoked_at, :now)",
                ExpressionAttributeValues={":now": now},
                ConditionExpression="attribute_exists(key_hash)",
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ApiKeyNotFoundError(key_hash)
            raise
        return resp.get("Attributes", {})

    def rotate(
        self, key_hash: str, *, new_expires_at: Optional[str]
    ) -> Optional[tuple[dict[str, Any], dict[str, Any], str]]:
        """Self-service rotation of the CALLING key (#345 item 1, rewritten
        2026-12-22). A security review of the original design -- which
        re-anchored the SAME secret's `expires_at` forward -- found two
        problems with extension: (a) it never checked `ephemeral`, so a
        cap-exempt wrapper key minted for one `stratoclave claude`
        child-process lifetime could extend itself to the 3650-day ceiling,
        defeating its own 60-minute design limit; (b) even with that gap
        closed, extending the same secret means a LEAKED copy of it stays
        valid for as long as the legitimate holder keeps extending it --
        documenting that as a residual risk is not a fix.

        Rotation replaces extension: this method revokes the calling key
        and, in the SAME `TransactWriteItems`, puts a brand-new key_hash /
        key_id / plaintext carrying the same `user_id`, `scopes` and
        `created_by` the old key had, plus a `lineage_id` that survives
        across any number of rotations (every key minted by `create()`
        already has one; a row that predates this field falls back to its
        own `key_hash` -- not `key_id`, which is a masked display string
        with no uniqueness guarantee -- and this call backfills that
        fallback value onto the OLD item too, in the same transaction, so
        a legacy key's reuse detection works from its very first rotation
        onward rather than only from its second). The OLD
        plaintext stops authenticating the instant this call succeeds
        (`deps.py` refuses any key with `revoked_at` set). This mirrors AWS's
        own IAM access-key rotation guidance (create the replacement, cut
        over, deactivate/delete the old key) in spirit -- create-then-cut-
        over -- but NOT in full: IAM's documented flow is overlap, verify
        the new key works, THEN deactivate (reversible) and only later
        delete the old one; this method revokes the old key in the SAME
        transaction that mints the new one, with no overlap window at all.
        That is closer to OAuth 2.0 refresh-token rotation (RFC 6819
        §5.2.2.3; OAuth 2.0 Security BCP §4.14), whose reuse-detection
        mitigation (presenting a rotated-away token revokes the whole
        token family) this design follows the PATTERN of below -- not a
        claim of full conformance to every detail of either RFC.
        The residual this does NOT close: a caller whose ROTATE response is
        lost in transit (network drop, client crash) after the transaction
        has already committed is left holding a dead key with no new one --
        unlike a lost CREATE response, which never destroys a working
        credential, a lost ROTATE response destroys one. Confirm-on-first-
        use (the model Secrets Manager's own rotation uses: a "pending"
        secret that only retires the current one once it is actually used,
        or a grace timeout elapses) would close this gap without
        reintroducing unbounded overlap, but is a materially larger change
        (a pending/current state machine, not a single transaction) than
        this hardening pass takes on; it is tracked as explicit follow-up
        work, not silently dropped.

        This method also writes `rotated_to` on the OLD item (informational
        only, for a human investigator tracing one secret to its successor
        by hand) and upserts a lineage-pointer row keyed on `lineage_id`
        (see `LINEAGE_POINTER_PREFIX`) whose `current_key_hash` always names
        the live tip of this lineage, in the same transaction. That pointer
        is what lets `deps.py`'s auth path and `revoke_all_for_user()` do
        O(1) REUSE DETECTION / race-closing via `revoke_lineage_head()`
        (see its docstring for why this replaced a bounded hop-chase over
        `rotated_to`). Note what this mechanism can and cannot tell: it
        cannot distinguish "the legitimate holder's own retry raced its
        earlier, already-committed rotation" from "someone else now holds
        the retired secret" -- both look identical (a revoked key is
        presented again). It still revokes the live tip in both cases,
        which is the right action under that ambiguity (a legitimate
        holder's retry needed the new secret anyway, since the old one is
        already dead; an attacker's reuse gets contained) -- but this is a
        fail-toward-containment response to an ambiguous signal, not proof
        that the presenter is not the legitimate holder.

        The Update's `ConditionExpression` also pins `scopes` to the exact
        value this method read: nothing in this codebase mutates `scopes`
        after `create()` today, but pinning it means a future mutation
        path fails a rotation closed instead of silently carrying a stale
        scope list onto the new secret.

        Refuses (returns None, never raises) when:
          - the key does not exist, or
          - it is already revoked, or
          - it is `ephemeral` -- ephemeral wrapper keys are never
            refreshable OR rotatable; they are meant to die with their
            child process, and being rotatable would let a wrapper outlive
            that lifetime indefinitely, the exact gap this rewrite closes, or
          - its own `expires_at` exists and has already passed (an expired
            key is not revived by rotating it after its deadline, the same
            invariant the original extension design enforced), or
          - its lineage's absolute `not_after` has already passed (coordinator
            finding, 2026-12-22): unlike `expires_at`, which `rotate()` itself
            re-anchors forward on every successful call, `not_after` is fixed
            ONCE at the lineage's first key and never moves -- scoped
            precisely: no `rotate()` call can ever grant an `expires_at`
            past `not_after`, regardless of how many times the lineage has
            already rotated or what any single request asks for. That
            still leaves a first-generation key minted with NO `expires_at`
            at all free to keep AUTHENTICATING past its own `not_after`
            forever -- `not_after` bounds what rotation can grant, not
            authentication directly (see `mvp/deps.py`, unaffected by this
            change). Scoped precisely (round-5 Fable finding): for any key
            that carries an `expires_at`, the worst-case undetected
            exposure window THROUGH REPEATED ROTATION is bounded by
            `LINEAGE_MAX_LIFETIME_DAYS` (3650 days today), not indefinite.
            A no-expiry key's exposure is NOT bounded by this mechanism at
            all, rotated or not: an attacker who simply keeps using the
            original leaked plaintext as-is, without ever calling
            `rotate()`, is never touched by `not_after` in the first
            place, since this ceiling only constrains what a rotation can
            grant. Past `not_after`, the only
            way to keep going is a brand-new `create()` call: `mvp/
            me_api_keys.py`'s `POST /api/mvp/me/api-keys` explicitly
            refuses an api_key-authenticated caller with 403 ("cannot be
            used to create other API keys"), so this really does require a
            human Cognito session, which starts a brand-new lineage with
            its own fresh `not_after`.

        When the key is not refused, the new item's `expires_at` is
        `min(new_expires_at, not_after)` -- or just `not_after` if
        `new_expires_at` is `None` (this repository's own public signature
        allows that, for callers other than the `/refresh` route, which
        always sends an explicit value; `None` means "the caller is not
        asking for a cap," not "ignore the lineage's own ceiling"). The
        SAME `not_after` value -- never recomputed, never extended -- is
        then carried onto the new item, backfilled onto the OLD item (for
        a legacy row that predates this field), and copied onto the
        lineage pointer, all in the same transaction below.

        On success, returns `(old_item_attrs, new_item, new_plaintext)`.
        The new plaintext is returned exactly once, same as `create()` --
        the route must hand it to the caller immediately and never store
        it.
        """
        now = _now_iso()
        old = self.get_by_hash(key_hash)
        if old is None:
            return None
        if old.get("revoked_at"):
            return None
        if old.get("ephemeral"):
            return None
        old_expires_at = old.get("expires_at")
        if old_expires_at and old_expires_at <= now:
            return None
        not_after = old.get("not_after")
        if not not_after:
            # Legacy row predating this field: the ceiling is computed from
            # this row's own REAL historical created_at, not from "now" --
            # otherwise a legacy key would get a full fresh 3650-day grant
            # at the moment of this rewrite's rollout, longer runway than a
            # key minted under this code would ever get. `or now` is a
            # defensive fallback for a row somehow missing even
            # created_at (every row create() has ever written has one);
            # it is the one case where this ceiling is NOT anchored to a
            # real historical timestamp, since there is none to anchor to.
            not_after = _add_days(
                old.get("created_at") or now, LINEAGE_MAX_LIFETIME_DAYS
            )
        if now >= not_after:
            return None

        plain = generate_plain_key()
        new_key_hash = hash_key(plain)
        new_key_id = build_key_id(plain)
        capped_new_expires_at = (
            not_after if new_expires_at is None else min(new_expires_at, not_after)
        )
        # Round-3 Fable finding (blocker 1): a `key_id` fallback is not
        # safe here -- it is a masked display identifier, not guaranteed
        # unique, so two legacy rows could collapse onto one lineage
        # pointer. `key_hash` is the table's own primary key and IS
        # unique by construction, so it is the only safe fallback for a
        # row that predates `lineage_id` being minted at `create()` time.
        lineage_id = old.get("lineage_id") or old["key_hash"]

        new_item: dict[str, Any] = {
            "key_hash": new_key_hash,
            "key_id": new_key_id,
            "user_id": old["user_id"],
            "name": old.get("name") or "",
            "scopes": list(old.get("scopes") or []),
            "created_at": now,
            "expires_at": capped_new_expires_at,
            "not_after": not_after,
            "revoked_at": None,
            "last_used_at": None,
            "created_by": old.get("created_by") or old["user_id"],
            "ephemeral": False,
            "lineage_id": lineage_id,
            "rotated_from": old["key_hash"],
        }
        db_new_item = {k: v for k, v in new_item.items() if v is not None}

        serializer = TypeSerializer()
        # A fresh low-level client, not `self._table.meta.client`: the
        # resource-bound client carries boto3's own request-transformation
        # injector (`boto3.dynamodb.transform`), which auto-serializes
        # Python-native values in Key/Item/ExpressionAttributeValues on the
        # way out. Handing it OUR already-TypeSerializer'd AttributeValue
        # dicts double-wraps them (a `{"S": "..."}` Key becomes a Map
        # containing that dict), which DynamoDB/moto cannot use as a key.
        # `dynamo/user_tenants.py`'s `switch_tenant` hit the same thing
        # first and is why this mirrors its "fresh client" comment.
        import os as _os
        import boto3 as _boto3

        from core.aws_pool import boto_config

        from .client import DYNAMODB_POOL_ENV

        region = _os.getenv("AWS_REGION", "us-east-1")
        dynamo = _boto3.client(
            "dynamodb", region_name=region, config=boto_config(DYNAMODB_POOL_ENV)
        )
        table_name = self._table.name

        transact_items: list[dict[str, Any]] = [
            # (1) Revoke the OLD key, re-checking the same refusal conditions
            # this method checked above so a concurrent caller cannot race
            # past them between the read and this write.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {"key_hash": serializer.serialize(key_hash)},
                    # `rotated_to` is informational only (a human tracing
                    # one secret to its successor by hand) -- NOT what
                    # reuse detection uses; see `revoke_lineage_head()`.
                    # `lineage_id = if_not_exists(...)` backfills the OLD
                    # row with the same lineage id the new item and
                    # pointer get, WITHOUT overwriting an existing value
                    # (idempotent across repeated rotations of the same
                    # family). Round-3 Fable finding (blocker 1): without
                    # this, a row that predates `lineage_id` being minted
                    # at `create()` time (any key that existed before this
                    # migration) would carry no `lineage_id` on ITSELF
                    # after this, its own first rotation -- `deps.py`'s
                    # reuse-detection read is `item.get("lineage_id")` on
                    # exactly this (now-revoked) row, so a missing value
                    # there silently skips reuse detection entirely for
                    # every legacy key's first rotation, the same silent-
                    # skip shape as the evasion this redesign closed.
                    # `not_after = if_not_exists(...)` backfills the lineage's
                    # absolute ceiling onto a legacy row the same way
                    # `lineage_id` is backfilled above -- WITHOUT overwriting
                    # an existing value, so a lineage's ceiling, once set,
                    # never moves even across repeated rotations.
                    "UpdateExpression": (
                        "SET revoked_at = :now, rotated_to = :newhash, "
                        "lineage_id = if_not_exists(lineage_id, :lid), "
                        "not_after = if_not_exists(not_after, :na)"
                    ),
                    # `scopes = :oldscopes`: the NEW item's scopes (below)
                    # were read from this same `old` snapshot. Nothing in
                    # this codebase updates `scopes` after `create()` today
                    # (verified: no `UpdateExpression` anywhere names it),
                    # but pinning it here means a future mutation path
                    # fails this rotation closed instead of silently
                    # carrying a stale scope list forward, rather than
                    # relying on that invariant holding forever by
                    # convention alone.
                    "ConditionExpression": (
                        "attribute_exists(key_hash) AND "
                        "attribute_not_exists(revoked_at) AND "
                        "(attribute_not_exists(ephemeral) OR ephemeral = :false) AND "
                        "(attribute_not_exists(expires_at) OR expires_at > :nowcmp) AND "
                        "scopes = :oldscopes"
                    ),
                    "ExpressionAttributeValues": {
                        ":now": serializer.serialize(now),
                        ":false": serializer.serialize(False),
                        ":nowcmp": serializer.serialize(now),
                        ":newhash": serializer.serialize(new_key_hash),
                        ":lid": serializer.serialize(lineage_id),
                        ":na": serializer.serialize(not_after),
                        ":oldscopes": serializer.serialize(list(old.get("scopes") or [])),
                    },
                }
            },
            # (2) Put the NEW key. `attribute_not_exists` guards the
            # (astronomically unlikely) key_hash collision, same as create().
            {
                "Put": {
                    "TableName": table_name,
                    "Item": {k: serializer.serialize(v) for k, v in db_new_item.items()},
                    "ConditionExpression": "attribute_not_exists(key_hash)",
                }
            },
            # (3) Upsert the lineage pointer so its `current_key_hash`
            # always names the live tip of this lineage -- the O(1)
            # replacement for the old `rotated_to` hop-chase. `Update`
            # (not `Put`) lets one expression cover both "this lineage has
            # never rotated before, create the pointer" (DynamoDB evaluates
            # a ConditionExpression against a nonexistent item as though
            # every attribute reference is "not exists", so the first
            # OR-branch is true and the SET creates the row) and "it has
            # rotated before, only advance it if it still names the key we
            # are rotating away from" -- the second branch is what makes
            # this safe under a concurrent rotation of the SAME lineage:
            # exactly one of two racing transactions can see the pointer
            # still naming `key_hash`, so exactly one wins and the other's
            # entire transaction (including its own key revoke/put) is
            # cancelled by DynamoDB, not left half-applied.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {
                        "key_hash": serializer.serialize(_lineage_pointer_key(lineage_id))
                    },
                    # `not_after` is set unconditionally (not
                    # `if_not_exists`) on every rotation: it carries the
                    # SAME value every single time for a given lineage
                    # (computed once, above, from the old item or its
                    # legacy fallback), so re-writing it is a harmless
                    # no-op once the pointer already has it, and is what
                    # populates it the very first time a lineage rotates
                    # (a brand-new pointer row has no prior value to keep).
                    "UpdateExpression": (
                        "SET current_key_hash = :newhash, "
                        "record_type = :rectype, updated_at = :now, "
                        "not_after = :na"
                    ),
                    "ConditionExpression": (
                        "attribute_not_exists(key_hash) OR current_key_hash = :oldhash"
                    ),
                    "ExpressionAttributeValues": {
                        ":newhash": serializer.serialize(new_key_hash),
                        ":oldhash": serializer.serialize(key_hash),
                        ":rectype": serializer.serialize(LINEAGE_POINTER_RECORD_TYPE),
                        ":now": serializer.serialize(now),
                        ":na": serializer.serialize(not_after),
                    },
                }
            },
        ]

        try:
            dynamo.transact_write_items(TransactItems=transact_items)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                # `CancellationReasons` carries one entry per transact item;
                # a non-cancelling item reads "None". Only treat this as the
                # expected "you cannot rotate this key" refusal when the
                # list is non-empty AND every reason is "None" or
                # "ConditionalCheckFailed" -- a transient
                # `TransactionConflict` or throttling reason looks
                # identical at the exception-class level but means "retry,"
                # not "refused," and must not come back to the caller as
                # the same permanent-looking 422 a real refusal gets. An
                # EMPTY `CancellationReasons` list is not evidence of a
                # legitimate refusal either (an empty list makes Python's
                # `all(...)` vacuously True, which used to misread "the SDK
                # or AWS gave us no reasons" as "every item failed its
                # condition check") -- fall through to `raise` so an
                # ambiguous signal surfaces as a 500/503 to retry, not a
                # silent, permanent-looking None.
                reasons = e.response.get("CancellationReasons", [])
                if reasons and all(
                    r.get("Code") in (None, "None", "ConditionalCheckFailed")
                    for r in reasons
                ):
                    return None
            raise
        return old, new_item, plain

    def revoke_all_for_user(self, user_id: str, *, actor_user_id: str) -> int:
        """Revoke every non-revoked API key owned by ``user_id``.

        Z-1 (2026-04 third blind review): when an admin deletes /
        reassigns a user, their access_token is invalidated via the
        ``token_revoked_after`` watermark plus Cognito
        ``global_sign_out``. The user's ``sk-stratoclave-*`` API keys,
        however, live in a separate table keyed on ``key_hash`` and
        are not addressed by either mechanism. Explicitly sweeping
        them here closes the gap: the watermark check in deps.py
        already stops pre-watermark keys at auth time (defence in
        depth), but revoking the row makes the state observable in
        admin listings and immediately idempotent on restore.

        Returns the count of rows transitioned from active to
        revoked (rows that were already revoked are left alone).

        2026-12-22 security review (rotation hardening, round 2 redesign):
        the enumeration above is a snapshot. A `rotate()` that commits for
        one of these keys between that snapshot and this loop produces a
        successor row the snapshot never saw -- unlike the extension design
        this replaced, where the row being revoked IS the row a concurrent
        call would have touched, rotation's successor is a DIFFERENT row
        with a different `key_hash`, so the old enumerate-then-revoke loop
        alone would leave that successor live after a user is supposedly
        fully locked out. For each enumerated item, `revoke_lineage_head()`
        does a FRESH consistent read of that item's lineage pointer at call
        time (not anything captured in this snapshot), so it always finds
        whatever the truly-current tip of the lineage is regardless of how
        many rotations happened after the snapshot was taken.

        Round-3 Fable finding (blocker 3 / B3d): round 2's version only
        chased the lineage of a row it found ACTIVE in the enumeration, so
        a rotation landing in the narrow window before `list_by_user`'s
        `Query` against the `user-id-index` GSI ran (whose successor row
        the GSI had not yet propagated) could leave that lineage entirely
        invisible to this sweep. The fix does not need a new index: the
        OLD (now-revoked) row of a rotated-away key has been sitting in
        the GSI since it was CREATED, well before any such race, and it
        carries the SAME `lineage_id` as its live successor (`rotate()`
        backfills it onto the old row -- see transact item (1) above). So
        this method now enumerates WITH revoked rows included, and chases
        every DISTINCT `lineage_id` it sees across ALL of them (active or
        not) exactly once via `revoke_lineage_head()`, which does its own
        fresh consistent read of the pointer rather than anything the GSI
        returned -- the GSI only needs to have ever shown ANY row from
        that lineage at any point in the past, not the specific row that
        is currently live. A key created moments before the sweep, with
        no prior row in the GSI at all yet, is a narrower residual this
        does not close (it predates this feature and is not specific to
        rotation).
        """
        revoked = 0
        seen_lineages: set[str] = set()
        for item in self.list_by_user(user_id, include_revoked=True):
            key_hash = str(item.get("key_hash") or "")
            if key_hash and not item.get("revoked_at"):
                try:
                    self.revoke(key_hash, actor_user_id=actor_user_id)
                    revoked += 1
                except ApiKeyNotFoundError:
                    # Row vanished between scan and revoke — skip quietly.
                    pass
            lineage_id = item.get("lineage_id")
            if lineage_id and lineage_id not in seen_lineages:
                seen_lineages.add(lineage_id)
                head_revoked = self.revoke_lineage_head(
                    lineage_id, actor_user_id=actor_user_id
                )
                if head_revoked:
                    revoked += 1
        return revoked

    def revoke_lineage_head(
        self, lineage_id: Optional[str], *, actor_user_id: str
    ) -> Optional[str]:
        """O(1) replacement for the round-1 `rotated_to` hop-chase
        (round-2 security review, 2026-12-22): looks up the lineage
        pointer `rotate()` maintains transactionally on every rotation
        (`current_key_hash`, read here with `ConsistentRead=True`) and
        revokes that key if it exists and is not already revoked.

        This exists because the hop-chase it replaced had a hard bound (10
        hops) that an attacker could trivially outrun: rotate a stolen key
        more than 10 times before the legitimate holder's next auth
        attempt or the next admin sweep, and the chase stopped 10 hops
        short of the actual live key -- silently, since the bound's exit
        condition is indistinguishable from "chain ended" at the call site.
        A single consistent read against the lineage pointer has no such
        bound: it always names the current tip, no matter how many
        rotations separate it from the key being investigated.

        Round-3 Fable finding (blocker 2): the earlier version of this
        method split "read the pointer, check the head is live" from "go
        revoke the head" into two separate, non-atomic steps -- a
        `rotate()` of that exact head landing in the gap between them
        would revoke the head as part of ITS OWN transaction, commit a
        NEW live head, and then this method's plain (unconditional-on-
        liveness) `revoke()` call on the now-already-revoked old head
        would still succeed idempotently and get returned as "the kill",
        while the actual current live secret stayed untouched. That is
        exactly as silent a miss as the 10-hop bound this method replaced.
        The fix: the revoke itself is now a single conditional
        `update_item` (`attribute_exists(key_hash) AND
        attribute_not_exists(revoked_at)`), which DynamoDB evaluates with
        a strongly-consistent read as part of the write -- there is no
        separate liveness pre-check to go stale. If that condition fails,
        the loop re-reads the pointer: if it now names a DIFFERENT head, a
        concurrent rotation is exactly the race this exists to close, and
        the loop retries against the fresh head; if it still names the
        SAME (now-revoked) head, something else independently revoked it
        (a benign double-kill, e.g. two concurrent presentations of the
        same retired secret) and there is nothing left to do. Bounded to 5
        attempts: unlike the round-1 hop bound (which an attacker could
        plan around because the interval it had to fit in was unbounded),
        this bound only has to absorb genuine write contention on ONE
        lineage within the span of a handful of DynamoDB round-trips, not
        an attacker-chosen rotation count over an attacker-chosen delay.

        Returns the `key_hash` revoked, or `None` if there was nothing to
        do (no pointer for this lineage, its current head is already
        revoked, or 5 attempts were exhausted by contention) -- callers
        use this to decide whether a reuse-detection audit event is
        warranted.

        `actor_user_id` is accepted but not persisted anywhere by this
        method's `update_item` call, matching `revoke()`'s own pre-
        existing behaviour (confirmed by reading it: its `UpdateExpression`
        never references the parameter either). It stays in the signature
        for interface symmetry with `revoke()` and because every caller
        of THIS method logs its own, correctly-attributed audit event
        separately (`deps.py` uses `system:reuse-detection`, never the
        victim's own id, for exactly that event) -- this parameter is not
        where attribution lives.
        """
        if not lineage_id:
            return None
        pointer_key = _lineage_pointer_key(lineage_id)
        previous_head: Optional[str] = None
        for _ in range(5):
            resp = self._table.get_item(
                Key={"key_hash": pointer_key},
                ConsistentRead=True,
            )
            pointer = resp.get("Item")
            if not pointer:
                return None
            head_hash = str(pointer.get("current_key_hash") or "")
            if not head_hash:
                return None
            if head_hash == previous_head:
                # The pointer did not advance since our last attempt, so
                # that attempt's failure was not a concurrent rotation
                # racing us -- this head was independently revoked by
                # someone else, and there is nothing left for this call
                # to do.
                return None
            previous_head = head_hash
            now = _now_iso()
            try:
                self._table.update_item(
                    Key={"key_hash": head_hash},
                    UpdateExpression="SET revoked_at = :now",
                    ConditionExpression=(
                        "attribute_exists(key_hash) AND attribute_not_exists(revoked_at)"
                    ),
                    ExpressionAttributeValues={":now": now},
                )
                return head_hash
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
        return None

    def touch_last_used(self, key_hash: str) -> None:
        """Update last_used_at on successful authentication. Failures are silently ignored (high-frequency path)."""
        try:
            self._table.update_item(
                Key={"key_hash": key_hash},
                UpdateExpression="SET last_used_at = :now",
                ExpressionAttributeValues={":now": _now_iso()},
            )
        except ClientError:
            # A last_used_at update failure must not fail the authentication itself.
            pass


# ---------------------------------------------------------------
# Public shape for UI/CLI (shared).
# Plaintext is only included in the create response, not in this dict.
# ---------------------------------------------------------------
def to_public_dict(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "key_id": item.get("key_id"),
        "name": item.get("name") or "",
        "user_id": item.get("user_id"),
        "scopes": list(item.get("scopes") or []),
        "created_at": item.get("created_at"),
        "expires_at": item.get("expires_at"),
        "revoked_at": item.get("revoked_at"),
        "last_used_at": item.get("last_used_at"),
        "created_by": item.get("created_by"),
    }
