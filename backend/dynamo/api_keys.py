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
                             min(now + rotation_ttl_days, not_after), and refuses
                             outright once now >= not_after, forcing re-creation
                             via create() (mvp/me_api_keys.py's POST
                             /api/mvp/me/api-keys explicitly refuses an
                             api_key-authenticated caller with 403 -- "cannot be
                             used to create other API keys" -- so this really does
                             require a human Cognito session, not just another
                             key). A fresh create() call starts a brand-new
                             lineage with its own fresh not_after. See rotate()'s
                             docstring and lineage_max_lifetime_days(). Rows
                             predating this field fall back to created_at (their
                             own, real historical timestamp, not "now") plus the
                             same ceiling, backfilled at their first rotate() call.
    revoked_at: str or None  None = authenticates; set = dead (see state below for
                             WHY it is dead -- a plain revoke, a completed
                             rotation, or a containment kill all set this the
                             same way).
    last_used_at: str or None
    idle_timeout_minutes: int or None  None = no idle timeout (opt-in, see below)
    created_by: str          normally user_id; actor.user_id for admin-issued keys
    ephemeral: bool          True for short-lived wrapper keys (see create()); never
                             refreshed or rotated, see ApiKeysRepository.rotate()
    rotation_ttl_days: int or None  Decision A (coordinator finding, 2026-12-22,
                             after consulting Fable 5.2). The fixed number of days
                             this lineage's rotations preserve -- set once, from the
                             caller's own request, at create() time (only for a key
                             minted with apikeys:refresh-self; None for a static or
                             ephemeral key, neither of which ever reaches rotate()),
                             and read back unchanged by every later rotate() call so
                             a stolen short-lived key cannot be rotated into a
                             long-lived one just by asking for more days. A row that
                             predates this field falls back to its own historical
                             created_at -> expires_at span at rotate() time, clamped
                             to today's per-key ceiling.
    state: str               Decision B (coordinator finding, 2026-12-22, after
                             consulting Fable 5.2): "active" (the live tip, or any
                             key that predates this redesign and has never been
                             touched by it), "pending" (a rotate()-minted candidate
                             that has not yet authenticated even once),  "rotated"
                             (was the ACTIVE tip; superseded the instant its
                             PENDING successor first authenticated --
                             promote_pending() sets this AND revoked_at together),
                             or "superseded" (a PENDING candidate that was replaced
                             by a newer rotation, or that timed out after
                             PENDING_WINDOW_MINUTES, before ever being used --
                             revoke_lineage_pending() also sets this on a
                             containment kill). mvp/deps.py::_authenticate_api_key
                             is the one place that reads this to decide whether a
                             presented-but-revoked key is a benign retry race or
                             genuine reuse; see its docstring for the exact rules.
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
    rotated_from: str        optional. The key_hash of the secret this one replaced
                             (its "parent"), set only on items produced by
                             rotate(). Decision B also uses this as the
                             superseded-retry check: a SUPERSEDED key presented
                             while its own parent is still the pointer's
                             current_key_hash is a benign race, not reuse.
    rotated_to: str          optional, informational only (not load-bearing for any
                             security check -- see current_key_hash below). Set on
                             the OLD item by promote_pending() (not rotate() --
                             the old tip is untouched until promotion, see
                             rotate()'s docstring), for a human investigator
                             tracing one secret to its immediate successor by hand.
    parent_key_hash: str or None  Issue #351 (self-derived child keys). The
                             key_hash of the key this one was DERIVED from
                             (`POST /api/mvp/me/api-keys/derive`) -- a
                             different relationship from `rotated_from` above:
                             rotation replaces a secret within one lineage,
                             derivation creates a brand-new, narrower lineage
                             one level under its parent. None for every key
                             minted via create() directly (every human-minted
                             key, every admin-issued key, and every root of a
                             derivation tree).
    ancestor_hashes: list[str]  Issue #351. The derivation chain above this
                             key, root-first: `parent.ancestor_hashes +
                             [parent_key_hash]`. Denormalised onto the CHILD
                             at mint time (a.md Q2) so
                             `mvp/deps.py::_authenticate_api_key` can validate
                             the whole chain and compute this key's EFFECTIVE
                             scopes/expiry in one `BatchGetItem` round trip
                             (`batch_get_by_hashes()` below) rather than
                             walking `parent_key_hash` one hop at a time on
                             every request. Empty for every key that is not a
                             derived child -- DynamoDB stores an empty List
                             attribute fine (unlike an empty String Set), so
                             this is always present, never dropped by the
                             None-filter below.
    derivation_depth: int   Issue #351. 0 for an ordinary key,
                             `len(ancestor_hashes)` for a derived one (a
                             root's own child is depth 1). Informational /
                             audit only -- nothing in the auth path branches
                             on this number; the real bound on how deep a
                             tree can grow is `derivations_remaining` below,
                             which a parent can only ever hand DOWN less of,
                             never more (a.md Q4: a per-key hop counter the
                             delegator itself can narrow, preferred over one
                             global constant every key is stuck with).
    derivations_remaining: int  Issue #351. How many more times a chain
                             rooted at this key may still mint a
                             `derive_self=True` grandchild. 0 still allows
                             this key to derive LEAF children
                             (`derive_self=False`, every derive request's own
                             default) but refuses to hand the
                             `apikeys:derive-self` capability itself onward --
                             a child's own value is capped at
                             `parent.derivations_remaining - 1`, so it can
                             only shrink along a chain, never be topped back
                             up. An ordinary (non-derived) key's value comes
                             from `default_derivations_remaining()` (an
                             operator-configured env var, default 0 -- the
                             capability to spawn a derivation subtree is an
                             explicit opt-in, not a silent grant every freshly
                             minted key gets for free) unless the caller of
                             create() passes an explicit value
                             (`mvp/me_api_keys.py`'s `derive_api_key()`
                             always does, computed from the parent rather
                             than this default).

  This table also holds a second kind of row, a lineage pointer, which is NOT
  a key a human or service ever authenticates with:
    key_hash: str            LINEAGE_POINTER_PREFIX ("lineage#") + lineage_id.
                              Can never collide with a real key_hash (a 64-char
                              lowercase hex SHA-256 digest never starts with
                              "lineage#").
    record_type: str         "lineage_pointer". list_all() filters rows with this
                              attribute out of the admin "every key" listing.
    current_key_hash: str    the key_hash of the CURRENT live ACTIVE tip of this
                              lineage. Only moves at promote_pending() time (NOT
                              at rotate() time -- see Decision B), and is read with
                              a consistent read by ApiKeysRepository.
                              revoke_lineage_head() -- the O(1) primitive
                              deps.py's reuse detection and revoke_all_for_user()'s
                              race-closing chase both use. Deliberately carries no
                              user_id, so it is invisible to the user-id-index GSI
                              query list_by_user() runs (DynamoDB GSIs are sparse)
                              and never appears there.
    pending_key_hash: str or None  Decision B. The key_hash of the current
                              unconfirmed PENDING candidate for this lineage, if
                              any -- set by rotate(), cleared by promote_pending()
                              on success, and simply overwritten (abandoning the
                              old value) by a newer rotate() call before the old
                              one was ever confirmed.
    pending_expires_at: str (ISO) or None  Decision B. When the current
                              pending_key_hash's confirmation window closes
                              (PENDING_WINDOW_MINUTES after that rotate() call).
                              Present iff pending_key_hash is.
    not_after: str (ISO)    the same lineage-wide ceiling carried on every row
                              of this lineage (see above). Kept here too so a
                              future reader of the pointer alone (without also
                              reading the current head) can answer "when does
                              this lineage stop being extendable" directly.
    updated_at: str (ISO)

Constraints:
  - Maximum 5 active keys per user (revoked_at is None and expires_at > now)
  - Revocation is logical (sets revoked_at, does not delete the row)

Idle timeout (separate from the absolute `expires_at`):
  - When `idle_timeout_minutes` is set, the key is rejected once that many minutes
    have passed since `last_used_at` (or `created_at` for a key never used), in
    addition to (not instead of) its absolute expiry. `create()` itself refuses to
    mint a key with `idle_timeout_minutes` set and no `expires_at` — idle timeout
    is never a key's only ceiling, enforced at the one place that cannot be
    bypassed by a request shape the Pydantic layer didn't anticipate.
  - The check and the `last_used_at` write happen together, in one DynamoDB
    conditional `UpdateItem` (`touch_last_used_checked`), rather than a plain
    read-then-write. This does NOT close a race on idleness itself — `last_used_at`
    only ever advances, so a read-time idle check that passes implies the same
    write-time check also passes; two concurrent requests near the idle boundary
    reach the same, correct answer either way. What it genuinely narrows (not
    closes — the fallback path below is a read then a separate write again) is the
    window in which a `revoked_at`/`expires_at` change can land between this
    request's own read and its touch, for a key that opted in. A key with no
    `idle_timeout_minutes` keeps using the old unconditional, best-effort
    `touch_last_used` — this feature adds no new write path for keys that don't
    opt in. This scoping (the stronger check only for opted-in keys, rather than
    for every key under the existing revoke/expiry contract) is a deliberate,
    reviewed choice, not an oversight: widening it is a separate, larger change.
"""
from __future__ import annotations

import hashlib
import os
import random
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError, ConnectionError as BotoConnectionError, HTTPClientError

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
# never actually becomes a bound. The ceiling (`lineage_max_lifetime_days()`
# below) is fixed once, at the FIRST key of a lineage's `create()` time, and
# carried forward UNCHANGED by every `rotate()` call afterward (see
# `rotate()`'s docstring).
#
# Decision A (coordinator, 2026-12-22, after consulting Fable 5.2): a flat
# 3650-day ceiling conflated two different clocks -- a secret's own age
# (which rotation already bounds) and how long a piece of automation runs
# without a human re-attesting via Cognito, which is closer to an annual
# access review. 365 is the default; 90 (a quarterly re-login per
# automation) was rejected because it pushes operators back toward static
# long-lived keys, which is worse; 3650 was rejected because a leaker who
# rotates first while the legitimate owner is dormant would hold the
# lineage for a decade. This is now a DEPLOYMENT setting, not a fixed
# constant -- an operator who genuinely needs a different figure sets
# `STRATOCLAVE_LINEAGE_MAX_LIFETIME_DAYS` (clamped to [1, 3650]) rather than
# editing this module.
_LINEAGE_MAX_LIFETIME_DAYS_DEFAULT = 365
_LINEAGE_MAX_LIFETIME_DAYS_ENV = "STRATOCLAVE_LINEAGE_MAX_LIFETIME_DAYS"
_LINEAGE_MAX_LIFETIME_DAYS_CEILING = 3650

# Decision B (coordinator, 2026-12-22, after consulting Fable 5.2):
# confirm-on-first-use rotation, the same shape AWS Secrets Manager uses
# for AWSPENDING -> AWSCURRENT and the IAM two-access-key procedure --
# create the replacement, let it overlap with the still-live original,
# and only retire the original once the replacement has actually proven
# itself, rather than this table's own previous design (round 2 of this
# same PR), which revoked the old secret in the SAME transaction that
# minted the new one, with no overlap at all. See `rotate()` and
# `mvp/deps.py::_authenticate_api_key` for the state machine this drives.
PENDING_WINDOW_MINUTES = 60
REUSE_LEEWAY_SECONDS = 10

# Issue #351 (self-derived child keys): the `derivations_remaining` an
# ORDINARY (non-derived) key is minted with, i.e. how many levels of
# `derive_self=True` grandchild-spawning a brand-new lineage starts able to
# hand out. Default 0 -- "this key may grow a derivation subtree" is an
# explicit per-key opt-in an operator or a caller of `create()` configures,
# not something every freshly minted key gets silently for free (the design
# review this feature came out of flagged exactly this failure mode for the
# PAIRED `apikeys:derive-self` scope: granting the SCOPE to a role is not by
# itself enough to derive anything if the key's own `derivations_remaining`
# is 0, a deliberate double gate). A deployment that wants self-service
# derivation on by default for newly minted keys sets
# `API_KEY_DEFAULT_DERIVATIONS_REMAINING` rather than this module being
# edited -- same pattern as `lineage_max_lifetime_days()` below.
_DERIVATIONS_REMAINING_DEFAULT_ENV = "API_KEY_DEFAULT_DERIVATIONS_REMAINING"
_DERIVATIONS_REMAINING_DEFAULT = 0


def default_derivations_remaining() -> int:
    """The `derivations_remaining` a brand-new, ORDINARY key (one minted by
    `create()` with no explicit value for the parameter -- i.e. every
    human-minted or admin-issued key, never a derived child, which always
    passes its own explicit value) starts with, as THIS PROCESS is
    configured. Read at call time, not cached at import time, same reasoning
    as `lineage_max_lifetime_days()`. A negative or malformed env var clamps
    to 0 rather than going negative -- a negative hop count has no meaning
    here (unlike a days-ceiling, there is no "unbounded" value this could be
    mistaken for) and must never be read as "more permissive than the
    default."""
    raw = os.getenv(_DERIVATIONS_REMAINING_DEFAULT_ENV, str(_DERIVATIONS_REMAINING_DEFAULT))
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = _DERIVATIONS_REMAINING_DEFAULT
    return max(0, n)


def lineage_max_lifetime_days() -> int:
    """How long a key lineage may claim via rotation before a human must
    re-mint it through Cognito, as THIS PROCESS is configured -- read at
    call time (not cached at import time) so a changed deployment setting
    takes effect on the next call without a restart-dependent cache to
    reason about. Clamped to [1, 3650]: a misconfigured or malformed
    env var must never silently produce zero/negative runway (every
    lineage would then be born already-expired) or a figure the operator
    did not actually choose to allow past the historical outer ceiling."""
    raw = os.getenv(_LINEAGE_MAX_LIFETIME_DAYS_ENV, str(_LINEAGE_MAX_LIFETIME_DAYS_DEFAULT))
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = _LINEAGE_MAX_LIFETIME_DAYS_DEFAULT
    return max(1, min(days, _LINEAGE_MAX_LIFETIME_DAYS_CEILING))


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
    relative to a row created today). `days` is cast to `int` because a
    value read back off a DynamoDB row (e.g. `rotation_ttl_days`) always
    comes back as `decimal.Decimal` via boto3's own deserializer -- not
    a moto artifact, real DynamoDB does this too -- and `timedelta`
    rejects `Decimal` outright."""
    return (datetime.fromisoformat(iso_str) + timedelta(days=int(days))).isoformat()


def _add_minutes(iso_str: str, minutes: int) -> str:
    """Same as `_add_days`, minute-grained -- used for the PENDING
    candidate's own 60-minute confirmation window (Decision B)."""
    return (datetime.fromisoformat(iso_str) + timedelta(minutes=minutes)).isoformat()


def _seconds_between(earlier_iso: str, later_iso: str) -> float:
    """later - earlier, in seconds, for two of this module's own ISO-8601
    timestamps. Used for the post-promotion reuse leeway (Decision B)."""
    return (
        datetime.fromisoformat(later_iso) - datetime.fromisoformat(earlier_iso)
    ).total_seconds()


def _table_name() -> str:
    return os.getenv("DYNAMODB_API_KEYS_TABLE", "stratoclave-api-keys")


class ApiKeyLimitExceededError(Exception):
    """Raised when a user has reached the active API key limit."""


class ApiKeyNotFoundError(Exception):
    """Raised when the specified key does not exist or is out of scope."""


class ApiKeyDerivationConflict(Exception):
    """Issue #351 (a.md point 2, 2026-12-23 review of PR #377):
    `create_derived()`'s transaction exhausted its bounded retry budget
    against ambiguous DynamoDB contention (`TransactionConflict`, or any
    other `TransactionCanceledException` reason that is NOT a confirmed
    `ConditionalCheckFailed` on the parent) on the SAME parent row --
    exactly the shape repeated parallel subagent derivation from one
    job-controller-held key produces. Deliberately a DIFFERENT exception
    from `ApiKeyNotFoundError`: the parent may well still be alive, the
    write just could not land; the route maps this to 503 (retry the
    whole request) rather than the opaque 401 a confirmed-dead parent
    gets (a caller must not discard a still-valid credential because of
    a transient write conflict)."""


class IdleTimeoutCheckUnavailable(Exception):
    """`touch_last_used_checked` could not get an answer at all: the conditional
    write failed with a transient DynamoDB fault, and the best-effort fallback
    read failed too. The caller has no basis to say the key is valid or
    invalid, so it must not answer either — see `touch_last_used_checked`."""


#: Transport-level faults `touch_last_used_checked` treats as transient and
#: worth a best-effort fallback: an actual connection or HTTP-client failure,
#: never a reason to doubt whether the request even reached DynamoDB in a
#: shape it understood. Deliberately NOT the whole `BotoCoreError` hierarchy —
#: that also covers `ParamValidationError`, `NoCredentialsError` and
#: `NoRegionError`, which are code or deploy bugs, not blips, and must
#: propagate for the same reason the DynamoDB error codes below split the
#: same way.
_TRANSIENT_BOTOCORE_ERRORS = (BotoConnectionError, HTTPClientError)

#: DynamoDB error codes `touch_last_used_checked` treats as a transient
#: infrastructure fault worth a best-effort fallback, never as proof the key
#: is fine. Anything else (AccessDenied, ValidationException, ...) is a
#: deploy-time bug, not a blip, and swallowing it would be actively harmful
#: here, not merely unhelpful: `last_used_at` would silently stop advancing,
#: so a LATER request's own read-time idle check (in `_authenticate_api_key`,
#: before this write ever runs) would eventually see a frozen, stale
#: `last_used_at` and wrongly reject an actively-used key as idle. Propagate
#: it so the break is visible instead.
_TRANSIENT_DYNAMODB_ERROR_CODES = frozenset(
    {
        "ProvisionedThroughputExceededException",
        "ThrottlingException",
        "RequestLimitExceeded",
        "InternalServerError",
        "ServiceUnavailable",
        "TransactionConflictException",
    }
)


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
    def get_by_hash(
        self, key_hash: str, *, consistent: bool = False
    ) -> Optional[dict[str, Any]]:
        resp = self._table.get_item(
            Key={"key_hash": key_hash}, ConsistentRead=consistent
        )
        return resp.get("Item")

    def batch_get_by_hashes(
        self, key_hashes: list[str], *, consistent: bool = True
    ) -> dict[str, dict[str, Any]]:
        """Issue #351 (self-derived child keys): fetch MULTIPLE key_hash
        rows in as few round trips as DynamoDB's BatchGetItem allows, for
        `mvp/deps.py::_authenticate_api_key`'s ancestor-chain validation
        (a.md Q2: "the chain is denormalised ... so auth does one
        consistent BatchGetItem rather than up to N sequential reads on
        every request").

        Returns a mapping from key_hash to its item, for every hash that
        was actually FOUND. A hash with no matching row is simply absent
        from the result -- never synthesised as `None` or any other
        placeholder. Callers MUST treat an absent hash as "this ancestor
        cannot be verified," the same as a revoked one, never as "no
        ancestor, so no restriction" (a.md: "a missing ancestor must be a
        401" -- a hard-deleted or TTL-expired row must not read as "there
        was never a parent here").

        Deduplicates the input: `ancestor_hashes` is an audit trail a
        reader already has, not something this method should assume is
        already a set, and DynamoDB would simply charge twice for the same
        key requested twice.

        Pages both directions a single call cannot cover on its own:
          - more than 100 keys (DynamoDB's own per-call BatchGetItem cap)
            is split into multiple requests;
          - `UnprocessedKeys` (a partial, throttled response) is retried a
            small bounded number of times. Unlike `revoke_lineage_head()`'s
            5-attempt loop (which absorbs WRITE contention on one lineage),
            this absorbs READ throttling across a call that can legitimately
            name many items, so exhausting the retry budget is not raised
            as an error -- it is surfaced by simply returning whatever WAS
            resolved; a caller that then finds one of its requested hashes
            missing from the result already treats that as unverifiable
            (fail closed) per the paragraph above, so there is nothing
            further for this method itself to signal.
        """
        unique_hashes = list(dict.fromkeys(h for h in key_hashes if h))
        if not unique_hashes:
            return {}
        resource = get_dynamodb_resource()
        tbl_name = self._table.name
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(unique_hashes), 100):
            chunk = unique_hashes[start : start + 100]
            pending: dict[str, Any] = {
                "Keys": [{"key_hash": h} for h in chunk],
                "ConsistentRead": consistent,
            }
            for attempt in range(5):
                resp = resource.batch_get_item(RequestItems={tbl_name: pending})
                for found in resp.get("Responses", {}).get(tbl_name, []):
                    out[str(found["key_hash"])] = found
                unprocessed = resp.get("UnprocessedKeys", {}).get(tbl_name)
                if not unprocessed:
                    break
                pending = unprocessed
                if attempt < 4:
                    # a.md point 4 (2026-12-23 review of PR #377):
                    # exponential backoff with jitter instead of an
                    # immediate back-to-back retry -- under sustained
                    # throttling, 5 retries with no delay at all can
                    # exhaust the budget fast enough to treat a real
                    # ancestor as "unverifiable" (the fail-closed 401
                    # this method's own docstring already documents as
                    # the deliberate outcome of exhaustion) when a short
                    # wait would have let it resolve.
                    time.sleep(min(0.05 * (2**attempt), 1.0) + random.uniform(0, 0.05))
        return out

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
        rotation_ttl_days: Optional[int] = None,
        idle_timeout_minutes: Optional[int] = None,
        parent_key_hash: Optional[str] = None,
        ancestor_hashes: Optional[list[str]] = None,
        derivation_depth: int = 0,
        derivations_remaining: Optional[int] = None,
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

        ``rotation_ttl_days`` (Decision A, coordinator + Fable 5.2,
        2026-12-22): the caller's own TTL request in days, frozen onto
        this row ONLY when this is the first key of a lineage meant to be
        self-rotating (the route passes this when ``apikeys:refresh-self``
        is among ``scopes``; ``None`` otherwise). `rotate()` reads it back
        from the row it is replacing and reuses the SAME number of days on
        every later rotation, rather than letting each rotation request
        its own fresh duration -- see `rotate()`'s docstring for why
        (a stolen short-lived key must not be rotatable into a long-lived
        one just by asking).

        ``parent_key_hash`` / ``ancestor_hashes`` / ``derivation_depth`` /
        ``derivations_remaining`` (Issue #351): passed ONLY by
        ``mvp/me_api_keys.py``'s ``derive_api_key()`` when minting a self-
        derived child -- every other caller (``create_my_api_key``,
        ``create_api_key_on_behalf``) leaves all four at their defaults, so
        this change needed no edit to either of them. ``derivations_remaining``
        defaults to ``default_derivations_remaining()`` (an operator-
        configured env var) when left ``None``, exactly like every other
        "resolve a None to a deployment setting at call time" default in
        this method; a derive call always passes its own explicit, already-
        bounded value instead.
        """
        if not scopes:
            raise ValueError("scopes must not be empty")
        if derivations_remaining is not None and derivations_remaining < 0:
            # Defence in depth, not the only thing enforcing this: the
            # derive route itself can never compute a negative value (it is
            # always `max(0, parent_value - 1)` at the smallest), but a
            # direct repository caller passing one must not silently widen
            # into something larger via an unexpected sign/overflow
            # interaction downstream.
            raise ValueError("derivations_remaining must not be negative")
        if idle_timeout_minutes is not None:
            if idle_timeout_minutes <= 0:
                # Enforced here too, not only at the Pydantic request
                # boundary (ge=1): a direct repository caller passing 0 must
                # not silently get "idle timeout disabled". (`deps.py` itself
                # now checks `is not None` rather than truthiness, so even a
                # 0 that reached storage some other way would fail closed —
                # this raise is defense in depth, not the only thing making
                # 0 safe.)
                raise ValueError("idle_timeout_minutes must be a positive integer")
            if expires_at is None:
                # The root enforcement of "idle timeout requires an absolute
                # expiry" belongs here, on the value this method actually
                # writes — not only on the request models' raw fields
                # (CreateApiKeyRequest/AdminCreateApiKeyRequest), which check
                # `expires_in_days`/`expires_in_minutes` rather than the
                # `expires_at` a handler computes from them. A caller whose
                # computed `expires_at` ends up `None` for any reason gets
                # refused here regardless.
                raise ValueError(
                    "idle_timeout_minutes requires an absolute expires_at"
                )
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
        # lineage ceiling instead would be meaningless (they die long
        # before it matters) but is still supplied as a defensive
        # fallback for the degenerate case of an ephemeral key minted
        # with no `expires_at` at all.
        max_days = lineage_max_lifetime_days()
        if ephemeral:
            not_after = expires_at or _add_days(now, max_days)
        else:
            not_after = _add_days(now, max_days)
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
            "idle_timeout_minutes": idle_timeout_minutes,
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
            # Decision A (2026-12-22): the fixed TTL (in days) this
            # lineage's rotations preserve, instead of each rotation
            # requesting its own. `None` for a non-refreshable (static)
            # key or an ephemeral key -- neither ever reaches `rotate()`.
            "rotation_ttl_days": rotation_ttl_days,
            # Decision B state machine (2026-12-22): a freshly create()'d
            # key is always the ACTIVE tip of a brand-new lineage, never a
            # PENDING candidate (only `rotate()` ever mints one of those).
            "state": "active",
            # Issue #351: derivation metadata. `parent_key_hash` is `None`
            # (dropped by the filter below) for every key that is not a
            # derived child -- the overwhelming majority. `ancestor_hashes`
            # is an empty list, not dropped, for the same population: an
            # empty List attribute is valid DynamoDB (unlike an empty String
            # Set), and `mvp/deps.py` reads it unconditionally, so it must
            # always be present, even as `[]`.
            "parent_key_hash": parent_key_hash,
            "ancestor_hashes": list(ancestor_hashes or []),
            "derivation_depth": derivation_depth,
            "derivations_remaining": (
                derivations_remaining
                if derivations_remaining is not None
                else default_derivations_remaining()
            ),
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

    def create_derived(
        self,
        *,
        user_id: str,
        name: str,
        scopes: list[str],
        expires_at: Optional[str],
        created_by: str,
        parent_key_hash: str,
        ancestor_hashes: list[str],
        derivation_depth: int,
        derivations_remaining: int,
        idle_timeout_minutes: Optional[int] = None,
    ) -> tuple[dict[str, Any], str]:
        """Issue #351 (self-derived child keys): like `create()`, but the
        PUT of the new child row is made ATOMIC with a `ConditionCheck`
        that the PARENT (`parent_key_hash`) is still unrevoked at write
        time, in the SAME `TransactWriteItems` (a.md Q5: "derive should be
        transactional. Write the child with a ConditionCheck that the
        parent is unrevoked. It is cheap defence in depth alongside the
        lazy check"). The caller (`mvp/me_api_keys.py::derive_api_key`)
        already re-reads and validates the parent in Python before calling
        this -- that check narrows the window a lot on its own, but this
        transaction is what actually CLOSES the remaining gap between that
        read and this write (a parent revoked in between would otherwise
        still let a child mint successfully, a child the lazy
        ancestor-chain check in `mvp/deps.py` would then immediately reject
        on its very first use anyway -- this does not create a SECOND kind
        of live-but-orphaned key, it just refuses to ever mint the
        already-dead one in the first place).

        A derived child never reaches `rotate()`'s own refusal list through
        anything this method writes: `rotation_ttl_days` is always `None`
        (a derived key is not, by this feature, made self-rotating --
        holding `apikeys:refresh-self` in `scopes`, inherited from an
        ancestor that holds it, is what would let it reach `/refresh` at
        all) and `ephemeral` is always `False` (a derived child has its own,
        independent lifetime; it is not a disposable ephemeral wrapper key
        in the P1-B sense, even though both tend to be short-lived in
        practice).

        Validated in PYTHON, before the transaction, not inside it -- same
        non-atomicity `MAX_ACTIVE_KEYS_PER_USER` already has in `create()`,
        an existing, accepted race this change does not widen or narrow.

        Raises ``ApiKeyLimitExceededError`` / ``ValueError`` the same way
        `create()` does, for the same reasons. Raises ``ApiKeyNotFoundError``
        (naming the parent's `key_hash`) if the transaction's re-check of
        the parent fails -- the caller maps this to the same opaque 401
        every other "the key you presented turned out to be dead" path in
        this codebase uses, never a distinct error shape that would tell an
        attacker WHICH check failed.
        """
        if not scopes:
            raise ValueError("scopes must not be empty")
        if derivations_remaining < 0:
            raise ValueError("derivations_remaining must not be negative")
        if idle_timeout_minutes is not None:
            if idle_timeout_minutes <= 0:
                raise ValueError("idle_timeout_minutes must be a positive integer")
            if expires_at is None:
                raise ValueError("idle_timeout_minutes requires an absolute expires_at")
        if self.count_active(user_id) >= MAX_ACTIVE_KEYS_PER_USER:
            raise ApiKeyLimitExceededError(
                f"user {user_id} already has {MAX_ACTIVE_KEYS_PER_USER} active api keys"
            )

        plain = generate_plain_key()
        key_hash = hash_key(plain)
        now = _now_iso()
        not_after = _add_days(now, lineage_max_lifetime_days())
        item: dict[str, Any] = {
            "key_hash": key_hash,
            "key_id": build_key_id(plain),
            "user_id": user_id,
            "name": name or "",
            "scopes": list(scopes),
            "created_at": now,
            "expires_at": expires_at,
            "not_after": not_after,
            "revoked_at": None,
            "last_used_at": None,
            "idle_timeout_minutes": idle_timeout_minutes,
            "created_by": created_by,
            "ephemeral": False,
            "lineage_id": str(uuid.uuid4()),
            "rotation_ttl_days": None,
            "state": "active",
            "parent_key_hash": parent_key_hash,
            "ancestor_hashes": list(ancestor_hashes),
            "derivation_depth": derivation_depth,
            "derivations_remaining": derivations_remaining,
        }
        db_item = {k: v for k, v in item.items() if v is not None}

        serializer = TypeSerializer()
        # A fresh low-level client, same reasoning as `rotate()`'s own
        # (see its comment on `switch_tenant`): a resource table's
        # `meta.client` would double-serialize an already-TypeSerializer'd
        # AttributeValue dict.
        import os as _os
        import boto3 as _boto3

        from core.aws_pool import boto_config

        from .client import DYNAMODB_POOL_ENV

        region = _os.getenv("AWS_REGION", "us-east-1")
        dynamo = _boto3.client(
            "dynamodb", region_name=region, config=boto_config(DYNAMODB_POOL_ENV)
        )
        table_name_ = self._table.name

        transact_items: list[dict[str, Any]] = [
            # (1) The parent must still exist and be unrevoked AT THE
            # INSTANT this transaction commits -- the defence-in-depth
            # re-check a.md Q5 asked for, closing the gap between the
            # caller's own Python-level parent read and this write. This is
            # an `Update`, not a plain `ConditionCheck`, for the same
            # reason `rotate()`'s item (1) is: it lets the same atomic step
            # backfill `ancestor_hashes` / `derivation_depth` /
            # `derivations_remaining` (`if_not_exists`, a no-op on any row
            # that already has them) onto a legacy parent row that predates
            # this feature and so was created with none of these
            # attributes at all. A transaction cannot target the same item
            # twice, so this is the one place that backfill can happen
            # alongside the rest of the derivation.
            {
                "Update": {
                    "TableName": table_name_,
                    "Key": {"key_hash": serializer.serialize(parent_key_hash)},
                    "UpdateExpression": (
                        "SET ancestor_hashes = if_not_exists(ancestor_hashes, :empty), "
                        "derivation_depth = if_not_exists(derivation_depth, :zero), "
                        "derivations_remaining = if_not_exists(derivations_remaining, :zero)"
                    ),
                    "ConditionExpression": (
                        "attribute_exists(key_hash) AND attribute_not_exists(revoked_at)"
                    ),
                    "ExpressionAttributeValues": {
                        ":empty": serializer.serialize([]),
                        ":zero": serializer.serialize(0),
                    },
                }
            },
            # (2) Put the new child. `attribute_not_exists` guards the
            # (astronomically unlikely) key_hash collision, same as
            # `create()`.
            {
                "Put": {
                    "TableName": table_name_,
                    "Item": {k: serializer.serialize(v) for k, v in db_item.items()},
                    "ConditionExpression": "attribute_not_exists(key_hash)",
                }
            },
        ]
        # a.md point 2 (2026-12-23 review of PR #377): parallel subagent
        # derivation hammers the SAME parent row's `Update` item, so
        # `TransactionConflict` here is the EXPECTED shape of the target
        # workload, not a rare edge case -- bounded, jittered retries
        # before giving up, same idiom `batch_get_by_hashes()` uses for
        # read-side throttling. Exhausting the budget raises
        # `ApiKeyDerivationConflict` (mapped to 503 by the route), a
        # DIFFERENT exception from `ApiKeyNotFoundError` (401): a 401
        # tells a caller its credential is dead, a 503 tells it to retry
        # the same request with the same credential.
        # A SINGLE token, generated once and reused for EVERY attempt
        # (2026-12-23, second review round of PR #377): without this, a
        # transaction that actually COMMITTED but returned an ambiguous
        # error (a dropped response, a server-side timeout after the
        # write landed) would be retried as a brand-new write on the next
        # attempt, which fails on the child row's OWN `Put` condition
        # (`reasons[1]`, "attribute_not_exists(key_hash)") -- reported as
        # a 503 for a derivation that actually succeeded, with the
        # caller's plaintext lost and a key slot silently consumed.
        # DynamoDB's own idempotency window (10 minutes) treats a retry
        # with the SAME token and the SAME request parameters as "did I
        # already do this," returning the original outcome instead of
        # re-attempting the write.
        client_request_token = uuid.uuid4().hex
        last_exc: Optional[ClientError] = None
        for attempt in range(5):
            try:
                dynamo.transact_write_items(
                    TransactItems=transact_items,
                    ClientRequestToken=client_request_token,
                )
                return item, plain
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code == "TransactionCanceledException":
                    reasons = e.response.get("CancellationReasons", [])
                    # a.md point 2 ("inspect reasons[0] specifically, since
                    # a child Put failure is currently reported as a dead
                    # parent"): `reasons[0]` names item (1) above, the
                    # PARENT's own `Update` -- only THAT item's code
                    # decides "the parent is dead." A child-row `Put`
                    # collision (`reasons[1]`, the astronomically unlikely
                    # key_hash collision) must never be folded into the
                    # same verdict; it falls through to the ambiguous/
                    # retryable path below like any other cancellation
                    # this method did not specifically recognize.
                    parent_reason = reasons[0].get("Code") if reasons else None
                    if parent_reason == "ConditionalCheckFailed":
                        raise ApiKeyNotFoundError(parent_key_hash) from e
                elif code not in _TRANSIENT_DYNAMODB_ERROR_CODES:
                    # Second review round, point "every ClientError is
                    # retried": a PERMANENT fault (AccessDeniedException,
                    # ValidationException, ResourceNotFoundException, ...)
                    # must surface immediately, not be hidden behind a
                    # "503, retry" that tells the caller to keep hammering
                    # a request that can never succeed.
                    raise
                last_exc = e
                if attempt < 4:
                    # Exponential backoff with jitter (a.md point 4's own
                    # request, applied here too): 50ms, 100ms, 200ms,
                    # 400ms plus up to 50ms of jitter, capped well under
                    # any client-facing timeout.
                    time.sleep(min(0.05 * (2**attempt), 1.0) + random.uniform(0, 0.05))
                    continue
                raise ApiKeyDerivationConflict(
                    f"could not derive a child of {parent_key_hash}: {e}"
                ) from e
        raise ApiKeyDerivationConflict(  # pragma: no cover -- loop always returns or raises above
            f"could not derive a child of {parent_key_hash}: {last_exc}"
        ) from last_exc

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
        self, key_hash: str
    ) -> Optional[tuple[dict[str, Any], dict[str, Any], str]]:
        """Self-service rotation of the CALLING key (#345 item 1; Decision B
        rewrite, 2026-12-22, coordinator decision after consulting
        Fable 5.2). `key_hash` must name the lineage's current ACTIVE tip --
        by the time this is called, a caller who presented a still-
        unconfirmed PENDING key has already been promoted to the tip by
        `mvp/deps.py::_authenticate_api_key` as a side effect of
        authenticating (see `promote_pending()`), so this never has to
        special-case "the presented key was pending."

        Round 1 and round 2 of this PR both minted the replacement AND
        revoked the original in the SAME transaction -- no overlap window
        at all. A security review (Decision B) found a residual neither
        round closed: a caller whose ROTATE response is lost in transit
        (network drop, client crash) after that transaction had already
        committed was left holding a dead key with no new one -- unlike a
        lost CREATE response, which never destroys a working credential, a
        lost ROTATE response destroyed one, with no way back.

        This rewrite replaces instant cutover with CONFIRM-ON-FIRST-USE,
        the shape AWS Secrets Manager's own rotation uses
        (AWSPENDING -> AWSCURRENT) and the pattern IAM's own two-access-
        key procedure follows: create the replacement, let it overlap with
        the still-live original, confirm it actually works, THEN retire
        the original -- overlap, not an instant swap.

          1. This call puts the new secret as PENDING (`state="pending"`,
             `rotated_from=<this lineage's current tip>`) and records it
             on the lineage pointer's `pending_key_hash` /
             `pending_expires_at` (`PENDING_WINDOW_MINUTES` from now). The
             OLD tip is NOT touched -- it keeps authenticating. A caller
             who never receives this response, or crashes before
             switching over, still holds a perfectly live key; there is
             nothing to recover, because nothing was destroyed.
          2. The first time the NEW secret successfully authenticates,
             `mvp/deps.py` calls `promote_pending()`: in one transaction,
             the OLD tip becomes ROTATED (stops authenticating) and the
             new secret becomes the ACTIVE tip.
          3. A PENDING candidate nobody ever uses simply expires after
             `PENDING_WINDOW_MINUTES`; the tip is unaffected either way --
             a caller who discards a rotation response just keeps using
             the key it already had.

        The REUSE-DETECTION pattern this still follows mirrors OAuth 2.0
        refresh-token rotation (RFC 6819 §5.2.2.3; OAuth 2.0 Security BCP
        §4.14: presenting a rotated-away token revokes the whole token
        family) -- not a claim of full conformance to either RFC, just the
        same pattern -- but moves WHEN the old secret actually dies from
        "the instant this call returns" to "the instant the new one is
        first used." See `_authenticate_api_key` for exactly which
        presentations now count as reuse, and which are a benign retry
        race (a `REUSE_LEEWAY_SECONDS` leeway right after promotion for
        the old tip; "is my parent still the tip" for a superseded
        PENDING candidate).

        `rotation_ttl_days` (Decision A): the new PENDING candidate's own
        `expires_at` preserves the SAME number of days the lineage was
        originally granted (`old.get("rotation_ttl_days")`, with a legacy
        fallback below), capped at `not_after`, rather than accepting a
        fresh duration on every call -- a stolen short-lived key must not
        be rotatable into a long-lived one just by asking for more days.
        This is also why `rotate()` no longer takes an `expires_in_days`-
        shaped parameter at all: there is nothing left for a caller to
        request.

        Refuses (returns None, never raises) when:
          - the key does not exist, or
          - it is not the live ACTIVE tip (already revoked/rotated/
            superseded), or
          - it is `ephemeral` -- ephemeral wrapper keys are never
            refreshable OR rotatable; they are meant to die with their
            child process, or
          - its own `expires_at` exists and has already passed, or
          - its lineage's absolute `not_after` has already passed -- see
            the module docstring and `lineage_max_lifetime_days()`; past
            that point the only way forward is a brand-new `create()`
            call through a human Cognito session (`mvp/me_api_keys.py`'s
            `POST /api/mvp/me/api-keys` refuses an api_key-authenticated
            caller with 403 for exactly this reason, which really does
            force a human login, confirmed against that route's own
            unconditional guard).

        Rate limiting (at most 10 rotations per lineage per hour,
        Decision A) is the ROUTE's job (`mvp/me_api_keys.py`, via
        `core.rate_limit.check_rotation_rate_limit`), not this method's --
        a 429 is a request-volume throttle, a different kind of refusal
        than any of the key-state reasons this method collapses into one
        opaque `None`.

        On success, returns `(old_item_attrs, new_pending_item,
        new_plaintext)`. The new plaintext is returned exactly once, same
        as `create()`. `new_pending_item["state"] == "pending"` -- callers
        must not assume it already authenticates the way a freshly
        `create()`d key does until it is actually used once; see the
        client contract in `CONTRACTS.md` C6.15 (store the new key
        alongside the old, call with the new key, discard the old only
        after a non-401 response, and on a timeout rotate again with the
        OLD key, never the unconfirmed new one).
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
            # otherwise a legacy key would get a full fresh grant at the
            # moment of this rewrite's rollout, longer runway than a key
            # minted under this code would ever get. `or now` is a
            # defensive fallback for a row somehow missing even
            # created_at (every row create() has ever written has one).
            not_after = _add_days(
                old.get("created_at") or now, lineage_max_lifetime_days()
            )
        if now >= not_after:
            return None

        # Decision A: preserve the lineage's own original TTL instead of
        # accepting a fresh one on every rotation. A row minted under this
        # rewrite always has `rotation_ttl_days` set by `create()`; a row
        # that predates it (any earlier round of this PR, or any row from
        # before Decision A shipped) falls back to its own historical
        # created_at -> expires_at span, clamped to today's per-key
        # ceiling so a pre-Decision-A row cannot carry forward a longer-
        # than-today's-rule TTL indefinitely. Imported lazily to avoid a
        # dynamo -> mvp import cycle (`mvp.me_api_keys` imports
        # `ApiKeysRepository` from this module at top level already).
        from mvp.me_api_keys import REFRESHABLE_KEY_MAX_EXPIRES_DAYS

        ttl_days = old.get("rotation_ttl_days")
        if ttl_days is None:
            if old_expires_at and old.get("created_at"):
                try:
                    # `.days` FLOORS the whole-day component, so a span
                    # that was granted as exactly N days but has since
                    # picked up a sub-second skew (the row's own
                    # `created_at` is always stamped a hair after
                    # whatever moment the expiry was computed from)
                    # would read back as N-1 days every single time.
                    # Round to the nearest day instead -- a faithful
                    # read of "how many days was this really granted
                    # for," not an off-by-one undercount of it.
                    span_seconds = (
                        datetime.fromisoformat(old_expires_at)
                        - datetime.fromisoformat(old["created_at"])
                    ).total_seconds()
                    span_days = round(span_seconds / 86400)
                except (TypeError, ValueError):
                    span_days = REFRESHABLE_KEY_MAX_EXPIRES_DAYS
                ttl_days = max(1, min(span_days, REFRESHABLE_KEY_MAX_EXPIRES_DAYS))
            else:
                ttl_days = REFRESHABLE_KEY_MAX_EXPIRES_DAYS

        plain = generate_plain_key()
        new_key_hash = hash_key(plain)
        new_key_id = build_key_id(plain)
        new_expires_at = min(_add_days(now, ttl_days), not_after)
        pending_expires_at = _add_minutes(now, PENDING_WINDOW_MINUTES)
        # Round-3 Fable finding (blocker 1), still true here: `key_id` is a
        # masked display identifier with no uniqueness guarantee, so it is
        # not a safe lineage-id fallback for a row that predates
        # `lineage_id` being minted at `create()` time -- `key_hash` is
        # this table's own primary key and IS unique by construction.
        lineage_id = old.get("lineage_id") or old["key_hash"]

        new_item: dict[str, Any] = {
            "key_hash": new_key_hash,
            "key_id": new_key_id,
            "user_id": old["user_id"],
            "name": old.get("name") or "",
            "scopes": list(old.get("scopes") or []),
            "created_at": now,
            "expires_at": new_expires_at,
            "not_after": not_after,
            "revoked_at": None,
            "last_used_at": None,
            # Idle timeout is a policy of the LINEAGE, not of one physical
            # secret: carried forward unchanged from `old`, same as
            # `scopes` and `rotation_ttl_days` above, so rotating a key
            # does not silently drop its idle-timeout protection (or add
            # one it never had). The new row's own `last_used_at` starts
            # `None` regardless, so its idle clock begins counting from
            # THIS row's `created_at` (`now`) rather than inheriting the
            # old secret's possibly-stale `last_used_at` -- a freshly
            # promoted secret should get a full idle window, not one
            # already partly spent by its predecessor's usage history.
            "idle_timeout_minutes": old.get("idle_timeout_minutes"),
            "created_by": old.get("created_by") or old["user_id"],
            "ephemeral": False,
            "lineage_id": lineage_id,
            "rotated_from": old["key_hash"],
            "rotation_ttl_days": ttl_days,
            "state": "pending",
            # Issue #351: carried forward UNCHANGED, same reasoning as
            # `scopes` and `idle_timeout_minutes` above -- rotation replaces
            # a SECRET, not the key's place in a derivation tree. This is
            # also a correctness requirement, not just a nicety: if a
            # derived child's `ancestor_hashes` were ever dropped on
            # rotation, `mvp/deps.py`'s effective-scope intersection would
            # stop seeing its ancestors at all, and the rotated secret would
            # silently regain its OWN full `scopes` as its effective
            # authority -- the exact privilege escalation the whole
            # ancestor-chain check exists to prevent.
            "parent_key_hash": old.get("parent_key_hash"),
            "ancestor_hashes": list(old.get("ancestor_hashes") or []),
            "derivation_depth": old.get("derivation_depth", 0),
            "derivations_remaining": old.get("derivations_remaining", 0),
        }
        db_new_item = {k: v for k, v in new_item.items() if v is not None}

        serializer = TypeSerializer()
        # A fresh low-level client, not `self._table.meta.client`: see
        # `dynamo/user_tenants.py`'s `switch_tenant` for why (double-
        # serialization of already-TypeSerializer'd AttributeValue dicts).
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
            # (1) Re-check the OLD tip's refusal conditions atomically with
            # the write below, so a concurrent caller cannot race past
            # them between the read above and this transaction -- but do
            # NOT otherwise mutate it: the old tip stays exactly as it
            # is, still the live ACTIVE tip, until `promote_pending()`
            # says otherwise. This is an `Update`, not a plain
            # `ConditionCheck`, ONLY so it can also backfill `lineage_id`
            # (`if_not_exists`, a no-op on any row that already has one)
            # onto a legacy row that predates Decision B's `lineage_id`
            # field -- a transaction cannot target the same item twice,
            # so this is the one and only place that backfill can happen
            # in the same atomic step as the rest of the rotation.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {"key_hash": serializer.serialize(key_hash)},
                    "UpdateExpression": (
                        "SET lineage_id = if_not_exists(lineage_id, :lid)"
                    ),
                    "ConditionExpression": (
                        "attribute_exists(key_hash) AND "
                        "attribute_not_exists(revoked_at) AND "
                        "(attribute_not_exists(ephemeral) OR ephemeral = :false) AND "
                        "(attribute_not_exists(expires_at) OR expires_at > :nowcmp) AND "
                        "scopes = :oldscopes"
                    ),
                    "ExpressionAttributeValues": {
                        ":lid": serializer.serialize(lineage_id),
                        ":false": serializer.serialize(False),
                        ":nowcmp": serializer.serialize(now),
                        ":oldscopes": serializer.serialize(list(old.get("scopes") or [])),
                    },
                }
            },
            # (2) Put the NEW key as PENDING. `attribute_not_exists` guards
            # the (astronomically unlikely) key_hash collision, same as
            # create().
            {
                "Put": {
                    "TableName": table_name,
                    "Item": {k: serializer.serialize(v) for k, v in db_new_item.items()},
                    "ConditionExpression": "attribute_not_exists(key_hash)",
                }
            },
            # (3) Record the new PENDING candidate on the lineage pointer.
            # `current_key_hash` is left UNTOUCHED (`if_not_exists` only
            # populates it the very first time a lineage ever rotates) --
            # the tip does not move until promotion. The condition "the
            # pointer still names key_hash as the tip" closes the same
            # concurrent-rotation race round 2's instant-cutover version
            # closed: exactly one of two racing `rotate()` calls on the
            # SAME lineage can see the pointer still naming `key_hash`.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {
                        "key_hash": serializer.serialize(_lineage_pointer_key(lineage_id))
                    },
                    "UpdateExpression": (
                        "SET pending_key_hash = :pendhash, "
                        "pending_expires_at = :pendexp, "
                        "current_key_hash = if_not_exists(current_key_hash, :oldhash), "
                        "record_type = :rectype, updated_at = :now, "
                        "not_after = :na"
                    ),
                    "ConditionExpression": (
                        "attribute_not_exists(key_hash) OR current_key_hash = :oldhash"
                    ),
                    "ExpressionAttributeValues": {
                        ":pendhash": serializer.serialize(new_key_hash),
                        ":pendexp": serializer.serialize(pending_expires_at),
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
                # See the identical comment this check had in round 2: an
                # EMPTY or ambiguous (throttle/TransactionConflict)
                # `CancellationReasons` must surface as a 500/503 to retry,
                # not a silent, permanent-looking None.
                reasons = e.response.get("CancellationReasons", [])
                if reasons and all(
                    r.get("Code") in (None, "None", "ConditionalCheckFailed")
                    for r in reasons
                ):
                    return None
            raise
        return old, new_item, plain

    def promote_pending(
        self, pending_key_hash: str, lineage_id: Optional[str]
    ) -> Optional[dict[str, Any]]:
        """First-successful-authentication promotion (Decision B,
        2026-12-22): called by `mvp/deps.py::_authenticate_api_key` the
        moment a PENDING candidate (`rotate()`'s own output) is presented
        and passes every other auth check. In ONE transaction: the
        lineage's OLD tip becomes ROTATED (stops authenticating from this
        instant on; its own `revoked_at` doubles as the promotion
        timestamp the `REUSE_LEEWAY_SECONDS` leeway in
        `_authenticate_api_key` reads back), the PENDING candidate becomes
        the new ACTIVE tip, and the lineage pointer's `pending_key_hash` /
        `pending_expires_at` are cleared.

        Returns the promoted item's attributes on success. Returns `None`
        when there is nothing (more) to do -- the transaction's condition
        failed, which happens in two benign cases this treats identically
        (re-reading the pointer, if a caller needs to tell them apart, is
        the caller's job, not this method's): (a) a concurrent duplicate
        promotion attempt for the SAME pending key already won moments
        earlier (two requests that both used the brand-new secret for the
        first time at nearly the same instant) -- idempotent, not an
        error, since the key is live either way; (b) this candidate has
        already been superseded by a newer rotation, or its own
        `PENDING_WINDOW_MINUTES` window has elapsed -- the caller should
        fall back to the superseded/expired rules for this presentation,
        not treat it as a successful promotion. Never swallows an
        ambiguous transient-vs-refused `TransactionCanceledException` for
        the same reason `rotate()` doesn't.

        Issue #351 interaction (a.md finding D, 2026-12-23 review of
        PR #377), DECIDED: this sets `revoked_at` on the OLD tip, which
        `mvp/deps.py`'s ancestor-chain check (Issue #351) treats
        identically to any other revocation -- so the instant a parent's
        rotation PROMOTES (i.e. the new secret is actually used once, not
        merely minted), EVERY descendant pinned to that old `key_hash` via
        `ancestor_hashes` stops authenticating on its very next request,
        even though nothing about the parent's own authority changed.
        This is DELIBERATE, not an oversight: a descendant that is NOT
        re-pinned to the new tip has no way to prove its chain of custody
        back to a key that still exists, and the alternative (leaving
        `ancestor_hashes` pointed at a `key_hash` DynamoDB no longer
        considers the lineage's tip) would require either rewriting every
        live descendant's `ancestor_hashes` at promotion time -- an
        unbounded fan-out write this table has never done for ANY
        revocation-shaped event (see this module's docstring on lazy,
        checked-again-next-request revocation) -- or inventing a second
        notion of "still valid predecessor," widening the ancestor check's
        attack surface for a case #351 did not need to support. Collateral
        revocation is the SAFE choice (fail closed), never a security
        escalation; it is an availability tradeoff a caller that derives
        children of a key it ALSO rotates must plan around -- e.g. by
        keeping derived children short-lived relative to how often the
        parent lineage rotates, or by not holding `apikeys:refresh-self`
        on a key it also uses as a derivation root. See
        `test_api_key_derive.py::test_parent_rotation_promotion_revokes_derived_children`
        for the exercised behavior.
        """
        pending_item = self.get_by_hash(pending_key_hash)
        if pending_item is None or pending_item.get("state") != "pending":
            return None
        old_tip_hash = pending_item.get("rotated_from")
        if not old_tip_hash or not lineage_id:
            return None

        now = _now_iso()
        serializer = TypeSerializer()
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
            # (1) The OLD tip becomes ROTATED. Condition: it still exists
            # and is not already revoked by anything (a manual revoke, a
            # reuse kill, or another concurrent promotion attempt that won
            # first) -- if it is, this whole transaction cancels rather
            # than resurrecting a decision someone else already made.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {"key_hash": serializer.serialize(old_tip_hash)},
                    "UpdateExpression": (
                        "SET revoked_at = :now, #st = :rotated, rotated_to = :newhash"
                    ),
                    "ExpressionAttributeNames": {"#st": "state"},
                    "ConditionExpression": (
                        "attribute_exists(key_hash) AND attribute_not_exists(revoked_at)"
                    ),
                    "ExpressionAttributeValues": {
                        ":now": serializer.serialize(now),
                        ":rotated": serializer.serialize("rotated"),
                        ":newhash": serializer.serialize(pending_key_hash),
                    },
                }
            },
            # (2) The PENDING candidate becomes ACTIVE. Condition: it is
            # still exactly PENDING and not independently revoked (e.g. by
            # `revoke_lineage_pending()` racing in from a reuse-kill on a
            # sibling presentation).
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {"key_hash": serializer.serialize(pending_key_hash)},
                    "UpdateExpression": "SET #st = :active",
                    "ExpressionAttributeNames": {"#st": "state"},
                    "ConditionExpression": (
                        "attribute_exists(key_hash) AND #st = :pending AND "
                        "attribute_not_exists(revoked_at)"
                    ),
                    "ExpressionAttributeValues": {
                        ":active": serializer.serialize("active"),
                        ":pending": serializer.serialize("pending"),
                    },
                }
            },
            # (3) The lineage pointer's tip advances and its pending
            # fields clear. Condition: it still names this exact
            # (tip, pending) pair -- otherwise either a newer rotation
            # already replaced this pending candidate, or someone else's
            # concurrent promotion of it already won.
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {
                        "key_hash": serializer.serialize(_lineage_pointer_key(lineage_id))
                    },
                    "UpdateExpression": (
                        "SET current_key_hash = :newhash, updated_at = :now "
                        "REMOVE pending_key_hash, pending_expires_at"
                    ),
                    "ConditionExpression": (
                        "current_key_hash = :oldhash AND pending_key_hash = :newhash"
                    ),
                    "ExpressionAttributeValues": {
                        ":newhash": serializer.serialize(pending_key_hash),
                        ":oldhash": serializer.serialize(old_tip_hash),
                        ":now": serializer.serialize(now),
                    },
                }
            },
        ]
        try:
            dynamo.transact_write_items(TransactItems=transact_items)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                reasons = e.response.get("CancellationReasons", [])
                if reasons and all(
                    r.get("Code") in (None, "None", "ConditionalCheckFailed")
                    for r in reasons
                ):
                    return None
            raise
        promoted = dict(pending_item)
        promoted["state"] = "active"
        return promoted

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
                # Decision B residual (2026-12-22): a PENDING candidate
                # minted by a `rotate()` that raced this sweep's own
                # enumeration (committed AFTER the snapshot was taken,
                # same race `head_revoked` above exists to close for the
                # ACTIVE tip) is invisible to the chase above -- the
                # lineage pointer's `current_key_hash` never names a
                # PENDING candidate, only `pending_key_hash` does, and
                # that candidate's OWN row carries no `revoked_at` for
                # this loop's primary per-item revoke (above) to have
                # caught either, since the stale enumeration never saw
                # it at all. Without this, a "lock this user out now"
                # sweep could leave one live, unconfirmed, user-owned
                # secret standing. `revoke_lineage_pending()` closes the
                # same gap `_kill_lineage` already closes for reuse
                # containment, applied here too for a full lockout.
                pending_revoked = self.revoke_lineage_pending(lineage_id)
                if pending_revoked:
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

    def get_lineage_pointer(self, lineage_id: Optional[str]) -> Optional[dict[str, Any]]:
        """Consistent read of a lineage's pointer row, or `None` if there
        is none (the lineage has never rotated) or `lineage_id` itself is
        falsy. Shared by `mvp/deps.py`'s Decision B state-machine checks
        (ACTIVE / PENDING / ROTATED / SUPERSEDED) and by this class's own
        `revoke_lineage_head()`/`revoke_lineage_pending()`, which inline
        their own reads rather than call this (each needs its own retry
        loop around the read-then-write, not a single snapshot)."""
        if not lineage_id:
            return None
        resp = self._table.get_item(
            Key={"key_hash": _lineage_pointer_key(lineage_id)},
            ConsistentRead=True,
        )
        return resp.get("Item")

    def revoke_lineage_pending(self, lineage_id: Optional[str]) -> Optional[str]:
        """Decision B (2026-12-22): a presented ROTATED or SUPERSEDED key
        that turns out to be genuine reuse (see `mvp/deps.py`) means the
        WHOLE lineage is compromised, not just its current tip -- a live
        PENDING candidate (a rotation nobody has confirmed yet) must die
        too, or an attacker's own in-flight rotation would survive
        `revoke_lineage_head()`'s kill of the tip and still be promotable
        moments later. Best-effort, single-shot (unlike
        `revoke_lineage_head()`'s 5-attempt race-closing loop): the tip
        kill is this containment's load-bearing half; a pending candidate
        that slips through a narrow concurrent window here is itself
        bounded by `PENDING_WINDOW_MINUTES` and can never become the tip
        without `promote_pending()` re-validating the pointer at that
        moment. Returns the `key_hash` revoked, or `None` if there was
        none to revoke."""
        pointer = self.get_lineage_pointer(lineage_id)
        pending_hash = str((pointer or {}).get("pending_key_hash") or "")
        if not pending_hash:
            return None
        try:
            self._table.update_item(
                Key={"key_hash": pending_hash},
                UpdateExpression="SET revoked_at = :now, #st = :superseded",
                ExpressionAttributeNames={"#st": "state"},
                ConditionExpression=(
                    "attribute_exists(key_hash) AND attribute_not_exists(revoked_at)"
                ),
                ExpressionAttributeValues={":now": _now_iso(), ":superseded": "superseded"},
            )
            return pending_hash
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            raise

    def mark_expiry_warned(self, key_hash: str, threshold_days: int) -> bool:
        """Decision A (coordinator + Fable 5.2, 2026-12-22): record that a
        key has been warned about its lineage's `not_after` crossing
        `threshold_days`. Conditional `update_item` -- only writes (and
        returns `True`) the FIRST time a given threshold is reached, or
        when IMPROVING to a tighter one (e.g. 30 -> 7); returns `False`
        on a `ConditionalCheckFailedException` (already warned at this
        threshold or tighter) and on any other error (fail silent, not
        fail loud -- this is observability, never load-bearing for auth).
        Called from `mvp/deps.py::_maybe_warn_expiry`, which decides
        the threshold; this method only enforces the dedup.
        """
        try:
            self._table.update_item(
                Key={"key_hash": key_hash},
                UpdateExpression="SET expiry_warned_days = :t",
                ConditionExpression=(
                    "attribute_not_exists(expiry_warned_days) OR expiry_warned_days > :t"
                ),
                ExpressionAttributeValues={":t": threshold_days},
            )
            return True
        except ClientError:
            return False

    def touch_last_used(self, key_hash: str) -> None:
        """Update last_used_at on successful authentication. Failures are silently ignored (high-frequency path)."""
        try:
            self._table.update_item(
                Key={"key_hash": key_hash},
                UpdateExpression="SET last_used_at = :now",
                ExpressionAttributeValues={":now": _now_iso()},
            )
        except (ClientError,) + _TRANSIENT_BOTOCORE_ERRORS:
            # A last_used_at update failure must not fail the authentication
            # itself — this touch is purely best-effort for every key,
            # opted into idle timeout or not. Any ClientError and any real
            # transport-level fault are both "the touch didn't happen", not
            # grounds to raise.
            pass

    def touch_last_used_checked(
        self,
        key_hash: str,
        *,
        has_expiry: bool,
        idle_deadline: Optional[str],
    ) -> bool:
        """Atomically re-verify the key is still valid and record this use, in one
        conditional write, for keys that opted into an idle timeout.

        Unlike `touch_last_used`, the result of this write gates admission: a
        caller MUST reject the request if this returns False. It re-checks
        `revoked_at`, (if `has_expiry`) `expires_at`, and whether `last_used_at`
        (or `created_at` if the key has never been used) is still inside
        `idle_deadline`, all in the same write that advances `last_used_at`.

        This does NOT close a race on idleness itself: `last_used_at` only
        ever moves forward, so if the caller's own read-time idle check just
        passed, the identical check re-evaluated here at write time cannot
        fail (a concurrent touch can only make `last_used_at` newer, never
        older). What this genuinely narrows — not closes; the fallback path
        below is a read then a separate write again, so it is only ever
        narrowed there too — is the window in which `revoked_at` or a fixed
        `expires_at` can flip between the caller's read and this write, for a
        key that opted into idle timeout. A plain `touch_last_used` leaves
        that window as wide as the whole request.

        `attribute_exists(key_hash)` guards against upserting a phantom row
        for a key_hash that does not exist: without it, every other condition
        here is also vacuously true against a non-existent item, and
        `update_item` would silently create one.

        Three different outcomes are NOT the same thing and must not be
        collapsed into one branch:

        - `ConditionalCheckFailedException` IS the answer (revoked, expired, or
          idle) — never fall back from it, or the rejection this write exists
          to produce gets silently swallowed into a success.
        - A transient fault — the DynamoDB error codes in
          `_TRANSIENT_DYNAMODB_ERROR_CODES`, or a transport-level failure
          (`_TRANSIENT_BOTOCORE_ERRORS`: a real connection or HTTP-client
          error, not the whole `BotoCoreError` hierarchy, which also covers
          code/deploy bugs like `ParamValidationError`) — must not lock out an
          otherwise-valid key over a blip. Fall back to a fresh, consistent
          read-and-judge in `_fallback_judge_after_transient_fault`, because
          the read this caller did earlier (before choosing `idle_deadline`)
          may by now be stale. If even that fallback read fails the same way,
          raise `IdleTimeoutCheckUnavailable`: there is no basis here to say
          the key is either valid or invalid, so the caller must answer
          something other than "accept" or "reject" (see
          `_authenticate_api_key`, which turns this into a 503 rather than a
          401 that would claim the key was checked and failed).
        - Anything else (`AccessDenied`, `ValidationException`, a schema or
          permissions mistake) is a deploy-time bug, not a blip, on EITHER the
          write or the fallback read. Swallowing it would be actively harmful:
          `last_used_at` would silently stop advancing, so a later request's
          own read-time idle check would eventually see a frozen, stale
          `last_used_at` and wrongly reject an actively-used key as idle.
          Propagate it instead, so the break is visible.

        **Residual:** a write outage longer than `idle_timeout_minutes` can
        idle out a key that was in active use throughout the outage, because a
        failed touch never advances `last_used_at`. Accepted for short-lived,
        machine-rotated keys; weigh this before giving a long idle window to a
        human-held one.
        """
        now = _now_iso()
        conditions = ["attribute_exists(key_hash)", "attribute_not_exists(revoked_at)"]
        values: dict[str, Any] = {":now": now}
        if has_expiry:
            conditions.append("expires_at > :now")
        if idle_deadline is not None:
            conditions.append(
                "("
                "(attribute_not_exists(last_used_at) AND created_at > :idle_deadline)"
                " OR "
                "(attribute_exists(last_used_at) AND last_used_at > :idle_deadline)"
                ")"
            )
            values[":idle_deadline"] = idle_deadline
        try:
            self._table.update_item(
                Key={"key_hash": key_hash},
                UpdateExpression="SET last_used_at = :now",
                ConditionExpression=" AND ".join(conditions),
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "ConditionalCheckFailedException":
                return False
            if code not in _TRANSIENT_DYNAMODB_ERROR_CODES:
                raise
            return self._fallback_judge_after_transient_fault(
                key_hash, has_expiry=has_expiry, idle_deadline=idle_deadline, now=now, cause=e
            )
        except _TRANSIENT_BOTOCORE_ERRORS as e:
            # A real transport-level fault (connection error, HTTP-client
            # error) never carries an Error/Code to inspect — it takes the
            # same fallback path as the DynamoDB-reported transient codes
            # above. NOT a bare `except BotoCoreError`: that hierarchy also
            # covers ParamValidationError, NoCredentialsError and
            # NoRegionError, which are code/deploy bugs and must propagate.
            return self._fallback_judge_after_transient_fault(
                key_hash, has_expiry=has_expiry, idle_deadline=idle_deadline, now=now, cause=e
            )

    def _fallback_judge_after_transient_fault(
        self,
        key_hash: str,
        *,
        has_expiry: bool,
        idle_deadline: Optional[str],
        now: str,
        cause: Exception,
    ) -> bool:
        """The transient-fault branch of `touch_last_used_checked`: re-read the
        item fresh (consistent read — the whole point is not to trust a
        possibly-stale value) and judge on that, rather than trust the
        caller's earlier read (which triggered this whole call and may by now
        be stale)."""
        try:
            item = self.get_by_hash(key_hash, consistent=True)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code not in _TRANSIENT_DYNAMODB_ERROR_CODES:
                # Same split as the write above: a deploy-time bug on the
                # read must propagate too, not be folded into "unavailable".
                raise
            raise IdleTimeoutCheckUnavailable(
                "idle timeout check could not be completed: the conditional "
                "write and the fallback read both failed"
            ) from cause
        except _TRANSIENT_BOTOCORE_ERRORS:
            raise IdleTimeoutCheckUnavailable(
                "idle timeout check could not be completed: the conditional "
                "write and the fallback read both failed"
            ) from cause
        if item is None or item.get("revoked_at"):
            return False
        if has_expiry:
            expires_at = item.get("expires_at")
            if expires_at and expires_at <= now:
                return False
        if idle_deadline is not None:
            last_seen = item.get("last_used_at") or item.get("created_at")
            if last_seen and last_seen <= idle_deadline:
                return False
        self.touch_last_used(key_hash)
        return True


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
        "idle_timeout_minutes": item.get("idle_timeout_minutes"),
        "created_by": item.get("created_by"),
    }
