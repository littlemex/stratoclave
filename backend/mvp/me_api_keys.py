"""Self-service API Key management (Phase C).

GET    /api/mvp/me/api-keys                       list own keys (plaintext not included)
POST   /api/mvp/me/api-keys                        create a key (plaintext returned once)
GET    /api/mvp/me/api-keys/by-key-id/{key_id}     read one of own keys by its masked id
DELETE /api/mvp/me/api-keys/by-key-id/{key_id}     revoke own key (preferred)
POST   /api/mvp/me/api-keys/refresh                rotate the CALLING key (new plaintext once)
DELETE /api/mvp/me/api-keys/{key_hash}             removed (410) -- use by-key-id instead

Scope constraints:
  - `scopes` in the request must be a subset of the permissions granted by the
    caller's roles (prevents privilege escalation).
  - If `scopes` is unset (empty or null), the default is applied
    ("messages:send" only). `apikeys:refresh-self` is never defaulted: a
    key must ask for it explicitly to be able to rotate itself later.

Expiry (Decision A, coordinator + Fable 5.2, 2026-12-22 -- BREAKING):
  - Specified via `expires_in_days`. A brand-new, non-ephemeral key can no
    longer request no expiry (`0`/`null`) at all -- every new key must carry
    a bounded `expires_in_days`. A key minted before this change that has no
    expiry keeps it; this is not retroactive.
  - A key WITHOUT `apikeys:refresh-self`: 1..`STATIC_KEY_MAX_EXPIRES_DAYS`
    (365; was 3650) days.
  - A key WITH `apikeys:refresh-self`: 1..`REFRESHABLE_KEY_MAX_EXPIRES_DAYS`
    (90) days, default `REFRESHABLE_KEY_DEFAULT_EXPIRES_DAYS` (30) -- a
    self-rotating key's own per-mint TTL is deliberately tighter than a
    static key's, since it is also bounded by the lineage-wide
    `lineage_max_lifetime_days()` ceiling (default 365, a deployment
    setting) in `dynamo/api_keys.py`.

Rotation (`/refresh`, Decision B, 2026-12-22): confirm-on-first-use, the
same shape AWS Secrets Manager's own rotation uses. Issues a brand-new
PENDING secret that overlaps with the still-live old one; the old one keeps
authenticating until the new one is actually used for the first time, at
which point `mvp/deps.py` promotes it and the old one stops. No more
`expires_in_days` on this request -- a rotation always preserves the
lineage's own original TTL (`rotation_ttl_days`), never a fresh one a
caller could ask to extend. Ephemeral wrapper keys can never rotate. See
`ApiKeysRepository.rotate()`, `ApiKeysRepository.promote_pending()` and
`refresh_my_api_key()` below.

Idle timeout:
  - Optional `idle_timeout_minutes` rejects the key once that many minutes pass with
    no successful use, in addition to (not instead of) the absolute `expires_in_days`
    ceiling above. Default is `null` (no idle timeout); existing keys are unaffected.
  - Carried forward unchanged by `/refresh` the same way `rotation_ttl_days` and
    `scopes` are -- idle timeout is a policy of the key's LINEAGE, not of one
    physical secret, so rotating a key neither drops its idle protection nor adds
    one it never had. See `ApiKeysRepository.rotate()`.
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Iterator, Literal, Optional

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.forwarded_port import has_cloudfront_entry, has_private_entry
from core.rate_limit import (
    check_derive_rate_limit,
    check_derived_caller_rate_limit,
    check_key_replace_owner_rate_limit,
    check_key_replace_rate_limit,
    check_rotation_rate_limit,
)

from dynamo import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    ApiKeysRepository,
    MAX_ACTIVE_DERIVED_KEYS_PER_USER,
    MAX_ACTIVE_KEYS_PER_USER,
    MAX_DERIVATION_DEPTH_CEILING,
    api_key_to_public_dict,
    max_derivation_depth,
)

from .authz import ALL_SCOPES, has_permission, log_audit_event, require_permission
from .deps import AuthenticatedUser
from .eligibility import intersect_key_models, key_allows
from .routing import key_budget
from .models import canonical_model_id, resolve_model


router = APIRouter(prefix="/api/mvp/me/api-keys", tags=["mvp-me-api-keys"])
_log = logging.getLogger(__name__)


# #345 item 2: narrowed from the original ["messages:send", "usage:read-self"].
# usage:read-self is no longer implicit -- an automated caller whose only job
# is to send messages does not also need to read its own usage history by
# default, and can still ask for it explicitly via `scopes=[...]` at creation
# (this narrows the DEFAULT, not the ceiling; see _resolve_scopes).
#
# apikeys:refresh-self is deliberately NOT a default (security review,
# 2026-12-22): a scope that lets a key extend or rotate its own lifetime is
# opt-in at mint time, same as every other scope. Granting it to every key by
# default means every key minted without an explicit list -- including one an
# attacker later leaks -- gets self-extension for free. A caller that wants
# this capability asks for it explicitly via `scopes=["messages:send",
# "apikeys:refresh-self"]`; a key minted before this change keeps whatever
# scopes it was given.
DEFAULT_SCOPES = ["messages:send"]
DEFAULT_EXPIRES_DAYS = 30
# Upper bound for idle_timeout_minutes (90 days): large enough to express a
# common "revoke an unused credential after 30/60/90 days" hygiene policy,
# while still bounded — an unbounded idle timeout is indistinguishable from
# not setting one. Shared with AdminCreateApiKeyRequest (admin_api_keys.py).
IDLE_TIMEOUT_MAX_MINUTES = 90 * 24 * 60
# #351: the same 60-minute ceiling `CreateApiKeyRequest.expires_in_minutes`
# already enforces for an ephemeral wrapper key, reused here so an ephemeral
# DERIVED child cannot be minted with a long-lived expiry and still bypass
# `MAX_ACTIVE_KEYS_PER_USER` -- a missed revoke on an ephemeral key must stay
# a minutes-level leak, not a long-lived, cap-exempt one.
EPHEMERAL_CHILD_MAX_EXPIRES_MINUTES = 60

# Decision A (coordinator + Fable 5.2, 2026-12-22, BREAKING): two different
# per-MINT ceilings now apply to `CreateApiKeyRequest.expires_in_days`,
# depending on whether the requested scopes include `apikeys:refresh-self`.
# Neither is the lineage-wide ceiling (`dynamo.api_keys.
# lineage_max_lifetime_days()`, a deployment setting, default 365) -- that
# one bounds how long a LINEAGE may claim across any number of rotations;
# these two bound a single key's own requested TTL at the moment it is
# minted. A static key (no `apikeys:refresh-self`) never reaches `rotate()`
# at all, so it has no lineage ceiling to interact with; a refreshable key's
# requested TTL is also what `rotate()` preserves unchanged on every later
# rotation (`rotation_ttl_days`) rather than letting each rotation request
# a fresh one -- see `ApiKeysRepository.rotate()`'s docstring for why.
STATIC_KEY_MAX_EXPIRES_DAYS = 365
REFRESHABLE_KEY_MAX_EXPIRES_DAYS = 90
REFRESHABLE_KEY_DEFAULT_EXPIRES_DAYS = 30


# ---------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------
class ApiKeySummary(BaseModel):
    """Safe public representation of an API key — does not include the plaintext."""

    key_id: str
    name: str = ""
    user_id: str
    scopes: list[str] = []
    # #487: the entries the key is limited to; `None` for every entry.
    entries: Optional[list[str]] = None
    created_at: Optional[str] = None
    expires_at: Optional[str] = None
    revoked_at: Optional[str] = None
    last_used_at: Optional[str] = None
    idle_timeout_minutes: Optional[int] = None
    created_by: Optional[str] = None
    # #351. Surfaced so a holder listing its own keys (or an admin listing
    # a user's keys) can tell which ones can still derive a child, without
    # this model ever carrying `parent_key_hash`/`ancestor_hashes`
    # themselves (raw key_hash enumeration risk -- P0-2').
    derivations_remaining: int = 0
    # #347: this key's own dollar cap and what has been charged to it, including
    # requests still in flight. Filled by the single-key read only; `None` for a
    # key without a cap. Replacements and rotations of a key share one figure.
    budget_microusd: Optional[int] = None
    budget_used_microusd: Optional[int] = None
    # devbox#196: what requests sent with this key itself have cost, capped or not; its derived keys count their
    # own. A report, not a wall: nothing is refused by it, and an update that failed is missing from it.
    # `metered_unpriced_requests` are in `metered_requests` and not in the sum. It is a lower figure than the cap's:
    # requests that ended without reported usage may be missing or 0, and a rotated or refreshed key starts at 0 (the
    # old key keeps its own, which a signed-in owner can read and the new key cannot). Filled by the single-key read only.
    metered_microusd: Optional[int] = None
    metered_requests: Optional[int] = None
    metered_unpriced_requests: Optional[int] = None


class ApiKeyList(BaseModel):
    keys: list[ApiKeySummary]
    active_count: int
    max_per_user: int
    # #463: pass back as `cursor` for the next page; None on the last one.
    next_cursor: Optional[str] = None


# #463: large enough that nearly every owner's keys fit in one response.
KEY_PAGE_DEFAULT = 500
KEY_PAGE_MAX = 1000
# Rows asked of the table at a time, however small the page: rows the filter
# drops (revoked ones) would otherwise cost a round trip every few.
KEY_QUERY_MIN = 100


def _position(item: dict) -> tuple[str, str]:
    return str(item.get("created_at") or ""), str(item.get("key_id") or "")


class KeyPage:
    """One page of a key listing: `limit` rows, newest first, after `cursor`.

    The cursor names the last row returned by its creation time and masked id
    (never the hash: it travels in a URL), so keys made or revoked between two
    pages move nothing. Rows are offered newest first, and only the page's own
    are held."""

    def __init__(self, *, limit: int, cursor: Optional[str], include_revoked: bool):
        self.limit, self.include_revoked = limit, include_revoked
        self.after: Optional[tuple[str, str]] = None
        self._rows: list[dict] = []
        if cursor is None:
            return
        try:
            after = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        except ValueError:
            after = None
        if not (isinstance(after, list) and len(after) == 2
                and all(isinstance(part, str) for part in after) and after[0]):
            raise HTTPException(status_code=400, detail="invalid cursor")
        self.after = (after[0], after[1])

    def offer(self, row: dict) -> bool:
        """Take `row` if it belongs. False once no later row can: rows created at
        one instant arrive in no particular order, so all of them are taken."""
        if len(self._rows) > self.limit and (
                _position(row)[0] < _position(self._rows[-1])[0]):
            return False
        if ((self.include_revoked or not row.get("revoked_at"))
                and (self.after is None or _position(row) < self.after)):
            self._rows.append(row)
        return True

    def result(self) -> tuple[list[dict], Optional[str]]:
        ordered = sorted(self._rows, key=_position, reverse=True)
        page = ordered[:self.limit]
        if len(ordered) <= self.limit:
            return page, None
        cursor = json.dumps(_position(page[-1])).encode()
        return page, base64.urlsafe_b64encode(cursor).decode()

    def rows_of(self, repo: ApiKeysRepository, user_id: str) -> Iterator[dict]:
        return repo.iter_by_user(
            user_id, not_after=None if self.after is None else self.after[0],
            # the page, the cursor's own row, one more and the one that ends it
            page_size=max(self.limit + 3, KEY_QUERY_MIN))


def _resolve_entries(
    requested: Optional[list[str]], allowed: Optional[list[str]]
) -> Optional[list[str]]:
    """#487: the entries of a new key. Omitted takes `allowed` (the parent's, or
    None for no limit); a given list may only narrow it."""
    if requested is None:
        return allowed
    entries = sorted(set(requested))
    if allowed is not None and not set(entries) <= set(allowed):
        raise HTTPException(
            status_code=422,
            detail=f"entries may only narrow the parent key's, which are {sorted(allowed)}",
        )
    if "private" in entries and not has_private_entry():
        raise HTTPException(
            status_code=422,
            detail="this deployment has no private entry: a key limited to it could not be used",
        )
    if entries == ["cloudfront"] and not has_cloudfront_entry():
        raise HTTPException(
            status_code=422,
            detail="this deployment has no CloudFront entry: a key limited to it could not be used",
        )
    return entries


class CreateApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=64)
    scopes: Optional[list[str]] = Field(default=None, max_length=32)
    # #487: limit the key to these entries. Omitted: every entry (a derived key: its parent's).
    entries: Optional[list[Literal["private", "cloudfront"]]] = Field(default=None, min_length=1, max_length=2)
    # None or 0 = no expiry; any other value specifies days (1..3650).
    expires_in_days: Optional[int] = Field(default=DEFAULT_EXPIRES_DAYS, ge=0, le=3650)
    # P1-B: ephemeral wrapper keys minted by `stratoclave claude`. These
    # keys bypass the per-user active-key cap (so launching claude
    # never locks humans out of minting their own keys), and should
    # always be accompanied by a short expiry (minutes-level) plus an
    # explicit revoke on child-process exit. The wrapper sends both.
    ephemeral: bool = Field(default=False)
    # Short-lived minute-grained expiry for ephemeral keys. When set,
    # `expires_in_days` is ignored. Max 60 minutes so a missed revoke
    # cannot become a long-lived leak.
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=60)
    # Reject the key once this many minutes pass with no successful use,
    # separate from (and in addition to) the absolute expiry above. None
    # (default) = no idle timeout, the pre-existing behaviour. 0 is rejected
    # outright rather than read as "disabled" (ge=1).
    idle_timeout_minutes: Optional[int] = Field(default=None, ge=1, le=IDLE_TIMEOUT_MAX_MINUTES)
    # #351: how many times THIS key may itself derive a narrower child via
    # `POST /api/mvp/me/api-keys/derive`. 0 (default) is an ordinary leaf,
    # unchanged pre-#351 behaviour. A positive value is refused in the
    # handler unless `apikeys:derive-self` is among the RESOLVED `scopes`
    # this key is being minted with (never silently granted) -- the Field
    # bound here is only the outer sanity ceiling; the real, operator-tunable
    # one is `dynamo.max_derivation_depth()`, checked in the handler because
    # it can change at runtime via an env var this static Field cannot read.
    derivations_remaining: int = Field(default=0, ge=0, le=MAX_DERIVATION_DEPTH_CEILING)
    # #347: this key's lifetime dollar cap, in micro-USD. Omitted = none of
    # its own; 0 refuses every request.
    budget_microusd: Optional[int] = Field(default=None, ge=0, le=10**12)

    @model_validator(mode="after")
    def _idle_timeout_requires_an_absolute_expiry(self) -> "CreateApiKeyRequest":
        """Idle timeout is hygiene, not an attack control (CONTRACTS.md C6.16):
        it does nothing once whoever holds the key keeps using it. A key must
        not rely on idle timeout as its only ceiling, so creation requires an
        absolute expiry (`expires_in_days` or the ephemeral `expires_in_minutes`)
        alongside it. This is the fast-fail check on the request's own fields;
        the enforcement that actually matters is `ApiKeysRepository.create`
        refusing a `None` computed `expires_at`, which this cannot see."""
        if self.idle_timeout_minutes is not None:
            has_absolute_expiry = bool(self.expires_in_days) or self.expires_in_minutes is not None
            if not has_absolute_expiry:
                raise ValueError(
                    "idle_timeout_minutes requires an absolute expiry "
                    "(expires_in_days or expires_in_minutes)"
                )
        return self


class CreateApiKeyResponse(BaseModel):
    """Special response that includes the plaintext key immediately after creation (only once)."""

    key_id: str
    plaintext_key: str
    name: str = ""
    scopes: list[str]
    entries: Optional[list[str]] = None
    expires_at: Optional[str] = None
    created_at: str
    budget_microusd: Optional[int] = None


class RefreshApiKeyRequest(BaseModel):
    """Decision B (2026-12-22): empty on purpose. Rotation no longer
    accepts an `expires_in_days` of its own -- the new secret always
    preserves the lineage's own original TTL (`rotation_ttl_days`), never
    a fresh one a caller could request (a stolen short-lived key must not
    be rotatable into a long-lived one just by asking). `extra="forbid"`
    still applies, so a pre-Decision-B client that sends the old
    `{"expires_in_days": N}` body gets an explicit 422, not a silently
    ignored field."""

    model_config = ConfigDict(extra="forbid")


class RefreshApiKeyResponse(BaseModel):
    """Rotation response (#345 item 1; Decision B rewrite, 2026-12-22):
    unlike round 2 (where this call revoked the old key atomically with
    minting the new one), `previous_key_id` has NOT stopped authenticating
    yet when this response is sent -- it keeps working until
    `plaintext_key` is used for the first time. The client contract
    (`CONTRACTS.md` C6.15) is: store the new key alongside the old, call
    with the new key, and only discard the old key after a non-401
    response confirms the new one actually works. On a timeout, rotate
    again using the OLD key (still live), never this unconfirmed new one.
    """

    key_id: str
    plaintext_key: str
    scopes: list[str]
    entries: Optional[list[str]] = None
    expires_at: Optional[str] = None
    created_at: str
    previous_key_id: str
    state: str = "pending"


class DeriveApiKeyRequest(BaseModel):
    """Request body for `POST /api/mvp/me/api-keys/derive` (#351).

    Deliberately non-defaulting (Issue #351's own wording): omitting `scopes`
    inherits the parent's own scopes unchanged -- never "unrestricted" -- but
    the caller MUST state a number for the expiry and for
    `derivations_remaining`; there is no silent default for either, because
    the whole point of derivation is to narrow, and a default here would
    narrow to whatever the implementation happened to pick rather than what
    the caller decided a given child task actually needs.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=64)
    # Omitted (None) = inherit the parent's own scopes, verbatim. Never
    # defaults to something NARROWER or WIDER than the parent chose.
    scopes: Optional[list[str]] = Field(default=None, max_length=32)
    # #487: limit the key to these entries. Omitted: every entry (a derived key: its parent's).
    entries: Optional[list[Literal["private", "cloudfront"]]] = Field(default=None, min_length=1, max_length=2)
    # Exactly one of these two must be given (see the validator below) --
    # the caller states a number, the route only bounds it against the
    # parent's own `expires_at`. `expires_in_minutes` exists specifically for
    # an `ephemeral` child (a subagent's own short-lived task window);
    # `expires_in_days` is the day-grained equivalent for a longer-lived,
    # non-ephemeral child.
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=IDLE_TIMEOUT_MAX_MINUTES)
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=STATIC_KEY_MAX_EXPIRES_DAYS)
    # Required (Issue #351's own wording): how many times the CHILD may
    # itself derive a grandchild. Must be strictly less than the parent's
    # own `derivations_remaining` (checked in the handler, against the
    # parent's live value, not against this static Field bound alone).
    derivations_remaining: int = Field(..., ge=0, le=MAX_DERIVATION_DEPTH_CEILING)
    # Same meaning as `CreateApiKeyRequest.ephemeral` (P1-B): the child
    # bypasses `MAX_ACTIVE_KEYS_PER_USER` and can never hold
    # `apikeys:refresh-self` meaningfully (see `_resolve_scopes`-equivalent
    # check below) -- the expected shape for a subagent's own narrow,
    # short-lived child key, minted in volume without exhausting the
    # parent user's active-key cap.
    ephemeral: bool = Field(default=False)
    # littlemex/devbox Issue #139: the masked `key_id` of an EXISTING, direct,
    # ephemeral child of the CALLING key that this new derivation stands in
    # for -- e.g. a long-running job's own key, about to expire, being
    # replaced before it does. Optional and omitted by every caller that is
    # minting a brand-new child (unaffected by anything below). When given,
    # the handler bills this call to a per-chain rate limit instead of the
    # owner-wide mint budget (`check_key_replace_rate_limit` vs
    # `check_derive_rate_limit` -- see that route's own docstring below
    # for the full design). Does NOT revoke the
    # named key -- the caller keeps doing that itself, on its own schedule.
    replaces_key_id: Optional[str] = Field(default=None, max_length=128)
    # #424: the only models the child may call, under any spelling the
    # registry knows. Omitted = the parent's own list, or no limit if the
    # parent has none. An empty list is refused rather than read as either.
    models: Optional[
        list[Annotated[str, StringConstraints(min_length=1, max_length=256)]]
    ] = Field(default=None, min_length=1, max_length=128)
    # #347: this key's lifetime dollar cap, in micro-USD. Omitted = none of
    # its own; 0 refuses every request.
    budget_microusd: Optional[int] = Field(default=None, ge=0, le=10**12)

    @model_validator(mode="after")
    def _exactly_one_expiry_unit(self) -> "DeriveApiKeyRequest":
        have_minutes = self.expires_in_minutes is not None
        have_days = self.expires_in_days is not None
        if have_minutes == have_days:
            raise ValueError(
                "exactly one of expires_in_minutes or expires_in_days must be "
                "given (derivation is deliberately non-defaulting: state a "
                "number for how long this child should live)"
            )
        if self.ephemeral:
            # Review finding (#351): `ephemeral` exists to bypass
            # `MAX_ACTIVE_KEYS_PER_USER` for a subagent's own short-lived
            # task window -- the same meaning `CreateApiKeyRequest.ephemeral`
            # already has, where `expires_in_minutes` is capped at 60
            # (`EPHEMERAL_CHILD_MAX_EXPIRES_MINUTES`). Without this check, an
            # `ephemeral=true, expires_in_days=365` request passed every
            # OTHER check (narrower scopes, no-later-than-parent expiry) and
            # minted a cap-EXEMPT child that lived as long as any ordinary
            # key -- unbounded breadth at the rate-limit's own ceiling, not
            # the one this field's own cap-exemption was reasoned about.
            if not have_minutes:
                raise ValueError(
                    "ephemeral requires expires_in_minutes, not expires_in_days "
                    "(an ephemeral child is a short-lived task window, not a "
                    "cap-exempt long-lived key)"
                )
            if self.expires_in_minutes > EPHEMERAL_CHILD_MAX_EXPIRES_MINUTES:
                raise ValueError(
                    "ephemeral's expires_in_minutes must be at most "
                    f"{EPHEMERAL_CHILD_MAX_EXPIRES_MINUTES} "
                    "(the same ceiling CreateApiKeyRequest.expires_in_minutes "
                    "already enforces for an ephemeral wrapper key)"
                )
        return self


class DeriveApiKeyResponse(BaseModel):
    """#351. Carries the new child's plaintext exactly once, the same
    one-shot contract every other mint path on this router has."""

    key_id: str
    plaintext_key: str
    name: str = ""
    scopes: list[str]
    entries: Optional[list[str]] = None
    expires_at: Optional[str] = None
    created_at: str
    derivations_remaining: int
    # #424: the list the child is bound by; None = not limited.
    models: Optional[list[str]] = None
    # The PARENT's own masked key_id, so a holder of the child can tell
    # which of its own several keys (if it holds more than one) it was
    # derived from, without this response ever carrying a raw key_hash.
    parent_key_id: str
    budget_microusd: Optional[int] = None


# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------
def _resolve_scopes(
    user: AuthenticatedUser, requested: Optional[list[str]]
) -> list[str]:
    """Validate that the requested scopes are a subset of the caller's role permissions."""
    final = list(requested) if requested else list(DEFAULT_SCOPES)
    final = [s.strip() for s in final if isinstance(s, str) and s.strip()]
    if not final:
        raise HTTPException(
            status_code=422, detail="scopes must contain at least one permission"
        )
    for scope in final:
        if ":" not in scope:
            raise HTTPException(
                status_code=422,
                detail=f"invalid scope: {scope!r} (must be 'resource:action')",
            )
        if not has_permission(user.roles, scope):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"scope {scope!r} is not included in your roles "
                    f"({', '.join(user.roles)}); cannot escalate"
                ),
            )
    return final


def _resolve_child_models(
    requested: Optional[list[str]], parent_models: Optional[list[str]]
) -> Optional[list[str]]:
    """#424: the child's model list. Omitted inherits `parent_models`; a given
    list is stored under each model's one canonical spelling and must be inside
    the parent's, compared by registry entry."""
    if requested is None:
        return parent_models
    child: list[str] = []
    for name in requested:
        try:
            entry = resolve_model(name)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if not key_allows(entry, parent_models):
            raise HTTPException(
                status_code=403,
                detail=f"model {name!r} is not allowed to the parent key; "
                "cannot widen",
            )
        canonical = canonical_model_id(name)
        if canonical not in child:
            child.append(canonical)
    return child


def _resolve_expires_at(expires_in_days: Optional[int]) -> Optional[str]:
    """Convert days to an ISO 8601 timestamp. 0 or None means no expiry (returns None)."""
    if expires_in_days is None or expires_in_days == 0:
        return None
    return (datetime.now(timezone.utc) + timedelta(days=expires_in_days)).isoformat()


def _resolve_ephemeral_expires_at(expires_in_minutes: Optional[int]) -> str:
    """Minute-grained expiry for ephemeral wrapper keys (P1-B).

    Defaults to 5 minutes if the caller supplies no explicit value.
    The key is refreshed on every `stratoclave claude` invocation, so a
    short window is enough for the child process lifetime while keeping
    the blast radius of a missed revoke tiny.
    """
    minutes = expires_in_minutes if expires_in_minutes and expires_in_minutes > 0 else 5
    return (
        datetime.now(timezone.utc) + timedelta(minutes=minutes)
    ).isoformat()


# ---------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------
@router.get("", response_model=ApiKeyList)
def list_my_api_keys(
    include_revoked: bool = False,
    limit: Annotated[int, Query(ge=1, le=KEY_PAGE_MAX)] = KEY_PAGE_DEFAULT,
    cursor: Annotated[Optional[str], Query(max_length=512)] = None,
    user: AuthenticatedUser = Depends(require_permission("apikeys:read-self")),
) -> ApiKeyList:
    repo = ApiKeysRepository()
    page = KeyPage(limit=limit, cursor=cursor, include_revoked=include_revoked)

    # One walk for both: the count is of every key, and only the page is held.
    def walk() -> Iterator[dict]:
        for row in repo.iter_by_user(user.user_id):
            page.offer(row)
            yield row

    active_count = repo.count_active(user.user_id, rows=walk())
    items, next_cursor = page.result()
    return ApiKeyList(
        next_cursor=next_cursor,
        keys=[ApiKeySummary(**api_key_to_public_dict(it)) for it in items],
        active_count=active_count,
        max_per_user=MAX_ACTIVE_KEYS_PER_USER,
    )


@router.post("", response_model=CreateApiKeyResponse, status_code=201)
def create_my_api_key(
    body: CreateApiKeyRequest,
    user: AuthenticatedUser = Depends(require_permission("apikeys:create-self")),
) -> CreateApiKeyResponse:
    # Disallow creating API keys via an API key to prevent privilege escalation.
    if user.auth_kind == "api_key":
        raise HTTPException(
            status_code=403,
            detail="API keys cannot be used to create other API keys. Use Cognito login.",
        )

    scopes = _resolve_scopes(user, body.scopes)
    entries = _resolve_entries(body.entries, None)
    is_refreshable = "apikeys:refresh-self" in scopes
    rotation_ttl_days: Optional[int] = None
    if body.ephemeral:
        # P1-B: ephemeral wrapper key minted by `stratoclave claude`.
        # Always on a minute-level TTL, always cap-exempt. Scopes are
        # still validated against the caller's roles so a wrapper
        # cannot grant itself more than the user already has.
        if is_refreshable:
            # Decision A (2026-12-22): `rotate()` already refuses outright
            # on `ephemeral` regardless of scopes, so granting this scope
            # here would be a dead letter -- refuse loudly instead of
            # silently handing out a scope that can never do anything.
            raise HTTPException(
                status_code=422,
                detail="apikeys:refresh-self is meaningless on an ephemeral key "
                "(ephemeral keys can never be rotated; see ApiKeysRepository.rotate())",
            )
        expires_at = _resolve_ephemeral_expires_at(body.expires_in_minutes)
    else:
        if body.expires_in_minutes is not None:
            raise HTTPException(
                status_code=422,
                detail="expires_in_minutes is only valid with ephemeral=true",
            )
        # Decision A (coordinator + Fable 5.2, 2026-12-22, BREAKING): a
        # brand-new, non-ephemeral key can no longer request no expiry at
        # all -- `body.expires_in_days` is falsy only when the caller
        # EXPLICITLY sent `0` or `null` (omitting the field entirely
        # already resolves to `DEFAULT_EXPIRES_DAYS` via the Field
        # default, never 0/None), which this closes off going forward. A
        # key minted before this change that already has no expiry is
        # untouched -- this only governs NEW creates.
        if not body.expires_in_days:
            raise HTTPException(
                status_code=422,
                detail="expires_in_days must be set for a new key (no-expiry keys "
                "are no longer allowed for new creates; a key minted before this "
                "change keeps its own expiry unchanged)",
            )
        ceiling = (
            REFRESHABLE_KEY_MAX_EXPIRES_DAYS if is_refreshable else STATIC_KEY_MAX_EXPIRES_DAYS
        )
        if body.expires_in_days > ceiling:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"expires_in_days must be at most {ceiling} for a key "
                    f"{'with' if is_refreshable else 'without'} apikeys:refresh-self "
                    f"(got {body.expires_in_days})"
                ),
            )
        expires_at = _resolve_expires_at(body.expires_in_days)
        if is_refreshable:
            rotation_ttl_days = body.expires_in_days

    # #351: a key may only be minted ABLE to derive children if it is ALSO
    # being minted with `apikeys:derive-self` among its own resolved scopes
    # -- never a free capability a caller gets just by asking for a depth
    # number. The Field bound on `derivations_remaining` is only the outer
    # sanity ceiling; the real, operator-tunable one is checked here because
    # it can change at runtime (an env var) this far below Pydantic.
    if body.derivations_remaining > 0 and "apikeys:derive-self" not in scopes:
        raise HTTPException(
            status_code=422,
            detail="derivations_remaining > 0 requires apikeys:derive-self "
            "among this key's own scopes",
        )
    cap = max_derivation_depth()
    if body.derivations_remaining > cap:
        raise HTTPException(
            status_code=422,
            detail=f"derivations_remaining must be at most {cap}",
        )

    repo = ApiKeysRepository()
    try:
        item, plaintext = repo.create(
            user_id=user.user_id,
            name=body.name,
            scopes=scopes,
            expires_at=expires_at,
            created_by=user.user_id,
            ephemeral=body.ephemeral,
            rotation_ttl_days=rotation_ttl_days,
            idle_timeout_minutes=body.idle_timeout_minutes,
            derivations_remaining=body.derivations_remaining,
            budget_microusd=body.budget_microusd,
            entries=entries,
        )
    except ApiKeyLimitExceededError as e:
        raise HTTPException(
            status_code=409,
            detail=f"active api key limit ({MAX_ACTIVE_KEYS_PER_USER}) reached: {e}",
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    log_audit_event(
        event="api_key_created",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=item["key_id"],
        target_type="api_key",
        details={
            "name": body.name,
            "scopes": scopes,
            "expires_at": expires_at,
            "idle_timeout_minutes": body.idle_timeout_minutes,
            "on_behalf_of": user.user_id,
            "derivations_remaining": body.derivations_remaining,
        },
    )
    return CreateApiKeyResponse(
        entries=entries,
        budget_microusd=body.budget_microusd,
        key_id=item["key_id"],
        plaintext_key=plaintext,
        name=item.get("name") or "",
        scopes=scopes,
        expires_at=expires_at,
        created_at=item["created_at"],
    )


@router.get("/by-key-id/{key_id:path}", response_model=ApiKeySummary)
def get_my_api_key_by_key_id(
    key_id: str,
    user: AuthenticatedUser = Depends(require_permission("apikeys:read-self")),
) -> ApiKeySummary:
    """Read one of the caller's own keys by its masked `key_id`.

    The wrapper subcommands use this to answer "did this session reach the
    gateway at all" from `last_used_at`. Reading the whole listing for that made
    the answer depend on the key being on the first page, so the check would go
    quiet for anyone holding many keys — and quietly, since a detector that
    cannot find its key has nothing to report.

    Scoped to the caller and 404 for anything else, matching the revoke route:
    the masked id is safe to log, unlike the SHA-256 hash.
    """
    repo = ApiKeysRepository()
    item = repo.find_by_user_and_key_id(user.user_id, key_id)
    if not item:
        # Unify with 404 for non-owners (enumeration defense).
        raise HTTPException(status_code=404, detail="api key not found")
    summary = ApiKeySummary(**api_key_to_public_dict(item))
    # A key sees spend only for itself and the keys it derived.
    own = user.auth_kind != "api_key" or user.api_key_hash in (
        item.get("key_hash"), *(item.get("ancestor_hashes") or []))
    if own:
        summary.metered_microusd = int(item.get("metered_microusd") or 0)
        summary.metered_requests = int(item.get("metered_requests") or 0)
        summary.metered_unpriced_requests = int(item.get("metered_unpriced_requests") or 0)
    if item.get("budget_id") and own:
        figures = key_budget.read_figures(str(item["budget_id"]))
        if figures is not None:
            summary.budget_microusd, summary.budget_used_microusd = figures
    return summary


@router.delete("/by-key-id/{key_id:path}")
def revoke_my_api_key_by_key_id(
    key_id: str,
    user: AuthenticatedUser = Depends(require_permission("apikeys:revoke-self")),
) -> Response:
    """Preferred revoke endpoint (P1-8).

    Accepts the masked `key_id` (`sk-stratoclave-XXXX...YYYY`) shown in
    `api-key list` instead of the SHA-256 hash. URL-path values end up in
    ALB / CloudFront access logs, and the hash is also DynamoDB's primary
    key — so leaking it via access logs is a long-lived enumeration
    material. The masked id is safe to log and is the only value the UI /
    CLI ever sees.
    """
    repo = ApiKeysRepository()
    item = repo.find_by_user_and_key_id(user.user_id, key_id)
    if not item:
        # Unify with 404 for non-owners (enumeration defense).
        raise HTTPException(status_code=404, detail="api key not found")

    key_hash = str(item["key_hash"])
    try:
        repo.revoke(key_hash, actor_user_id=user.user_id)
    except ApiKeyNotFoundError:
        raise HTTPException(status_code=404, detail="api key not found")

    log_audit_event(
        event="api_key_revoked",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=item.get("key_id") or "(unknown)",
        target_type="api_key",
        details={"owner_user_id": item.get("user_id")},
    )
    return Response(status_code=204)


@router.post("/refresh", response_model=RefreshApiKeyResponse)
def refresh_my_api_key(
    body: RefreshApiKeyRequest,
    user: AuthenticatedUser = Depends(require_permission("apikeys:refresh-self")),
) -> RefreshApiKeyResponse:
    """Self-service ROTATION of the CALLING key (#345, item 1; Decision B
    rewrite, 2026-12-22, coordinator decision after consulting Fable 5.2).
    Authenticated as the key itself (bearer auth) -- there is no path
    parameter naming a different key, so this can never be used to rotate
    a key other than the one presented on the request, and reaching it
    does not imply `apikeys:create-self` (that scope is independent and
    gates the unrelated `POST /api/mvp/me/api-keys` route).

    Round 2 of this PR revoked the old secret in the SAME transaction that
    minted the new one -- no overlap window at all. A security review
    found a residual that closed: a caller whose response here was lost
    in transit (network drop, client crash) after that transaction had
    already committed was left holding a dead key with no new one.
    `ApiKeysRepository.rotate()` now mints the new secret as PENDING,
    overlapping with the still-live old one, and only retires the old one
    the first time the new one is actually used (`mvp/deps.py` does that
    promotion) -- the same confirm-on-first-use shape AWS Secrets Manager's
    own rotation uses. See `rotate()`'s docstring.

    No more `expires_in_days` on this request: a rotation always preserves
    the lineage's own original TTL, never a fresh one a caller could ask
    to extend (Decision A).

    401 if the caller is not API-key authenticated at all (a Cognito human
    session has no `api_key_hash` of its own to rotate -- that is a
    different endpoint's job). 429 if this lineage has already rotated 10
    times in the past hour (Decision A rate limit). 422 if the key cannot
    be rotated: `ApiKeysRepository.rotate()` collapses "does not exist",
    "already revoked", "ephemeral", and "already past its own deadline"
    into one opaque rejection, by design (see its docstring) -- a caller
    cannot distinguish which applied, same as any other rejection on this
    table.

    The response carries the NEW plaintext secret exactly once, the same
    one-shot contract `CreateApiKeyResponse` already has -- there is no
    second read of it, ever. `previous_key_id` is informational only, and
    -- unlike round 2 -- that key_hash has NOT stopped authenticating by
    the time this response is sent; see `RefreshApiKeyResponse`'s own
    docstring for the client contract this implies.
    """
    if user.auth_kind != "api_key" or not user.api_key_hash:
        raise HTTPException(
            status_code=401,
            detail="this endpoint rotates the calling API key itself; "
            "the caller must be authenticated with an API key",
        )

    repo = ApiKeysRepository()
    attempted = repo.get_by_hash(user.api_key_hash)
    if attempted and attempted.get("lineage_id"):
        # Decision A (coordinator + Fable 5.2, 2026-12-22): rotations are
        # limited per LINEAGE per hour, not per key_hash -- the
        # key_hash changes on every rotation, so limiting by it would
        # reset to a fresh bucket each time, the one case this exists to
        # bound (a leaker who holds the tip burning through rotations
        # while the legitimate owner is dormant).
        check_rotation_rate_limit(str(attempted["lineage_id"]))

    try:
        result = repo.rotate(user.api_key_hash)
    except ClientError:
        # Round-2 hardening (2026-12-22): `rotate()` now re-raises a
        # `ClientError` instead of swallowing it when the transaction's
        # `CancellationReasons` do not unambiguously say "refused" (a
        # throttle or a `TransactionConflict`, not a failed condition
        # check). That is correctly NOT a permanent "this key cannot be
        # rotated" 422 -- it means "try again" -- so map it to a 503
        # rather than let it surface as an unhandled 500.
        _log.exception("api_key_rotate_transient_failure")
        raise HTTPException(
            status_code=503,
            detail="could not rotate this key right now, please retry",
        )
    if result is None:
        # Read-only, for the audit signal alone: `rotate()` deliberately
        # collapses every refusal reason into one opaque None (same
        # philosophy as the old `refresh_expiry`), but an ephemeral key
        # attempting this at all is worth a distinct, named signal rather
        # than disappearing into the same bucket as a routine "already
        # revoked" or "already expired" 422.
        if attempted and attempted.get("ephemeral"):
            log_audit_event(
                event="api_key_ephemeral_rotation_refused",
                actor_id=user.user_id,
                actor_email=user.email,
                target_id=attempted.get("key_id") or "",
                target_type="api_key",
                details={},
            )
        raise HTTPException(
            status_code=422,
            detail="this key cannot be rotated (already revoked, already "
            "past its deadline, or minted as an ephemeral wrapper key -- "
            "ephemeral keys are never refreshable or rotatable)",
        )
    old_item, new_item, plaintext = result

    # `create()` and `rotate()` both always write `key_id`, so every row
    # either could have matched has one; `or ""` is defensive for a row from
    # outside that path rather than an expected case.
    previous_key_id = old_item.get("key_id") or ""

    # Round-3 Fable finding (blocker 4), still relevant under Decision B:
    # unlike round 2, `plaintext` is no longer the ONLY surviving copy of
    # a now-dead secret by the time we reach here (the old key is still
    # live until promotion) -- but it IS still the only copy of the NEW
    # secret that will ever exist, so a logging failure must not be
    # allowed to cost the caller their one chance to read it.
    try:
        log_audit_event(
            event="api_key_rotated",
            actor_id=user.user_id,
            actor_email=user.email,
            target_id=new_item["key_id"],
            target_type="api_key",
            details={
                "previous_key_id": previous_key_id,
                "lineage_id": new_item.get("lineage_id"),
                "expires_at": new_item.get("expires_at"),
                "rotation_ttl_days": new_item.get("rotation_ttl_days"),
                "not_after": new_item.get("not_after"),
                "previous_expires_at": old_item.get("expires_at"),
                "state": new_item.get("state"),
                "performed_via": "api_key",
            },
        )
    except Exception:
        _log.exception("api_key_rotated_audit_log_failed")
    return RefreshApiKeyResponse(
        key_id=new_item["key_id"],
        plaintext_key=plaintext,
        scopes=list(new_item.get("scopes") or []),
        entries=new_item.get("entries"),
        expires_at=new_item.get("expires_at"),
        created_at=new_item["created_at"],
        state=new_item.get("state") or "pending",
        previous_key_id=previous_key_id,
    )


@router.post("/derive", response_model=DeriveApiKeyResponse, status_code=201)
def derive_my_api_key(
    body: DeriveApiKeyRequest,
    user: AuthenticatedUser = Depends(require_permission("apikeys:derive-self")),
) -> DeriveApiKeyResponse:
    """#351: mint a CHILD key strictly narrower than the CALLING key.

    This is the one deliberate exception among every route on this router:
    every other mint path (`POST ""`, the admin `POST .../api-keys`) refuses
    an `auth_kind == "api_key"` caller outright to prevent privilege
    escalation. This route is for exactly that caller -- an agent holding
    only its own `sk-stratoclave-*` key, with no Cognito session to fall
    back to, that wants to hand a spawned subagent a key of its own, no
    wider and no longer-lived than its own. A JWT (human Cognito) caller is
    refused here just as deliberately, in the other direction: there is no
    parent KEY to narrow from a human login, and `POST ""` above is already
    that caller's path.

    Reads the caller's own presented key via `ApiKeysRepository.get_by_hash(
    user.api_key_hash)` (the "parent") and enforces, against that read:

      1. **Depth.** The parent's own `derivations_remaining` must be a
         positive integer -- zero (the default for every key not explicitly
         minted able to derive) refuses with 403, not a 422: this is an
         authority the parent key itself does not hold, the same shape as a
         missing scope, not a malformed request.
      2. **Scope.** Every requested scope (or, if omitted, the parent's own
         scopes verbatim) must be a concrete member of `authz.ALL_SCOPES`
         -- a wildcard is refused outright, a subset test against patterns
         is not the same thing as a subset test against concrete values --
         and must be held in the parent's own stored `scopes`. Fails closed
         if the parent's `scopes` is missing or malformed.
      3. **Expiry.** The resolved `expires_at` (from whichever of
         `expires_in_minutes`/`expires_in_days` the caller gave) must be no
         later than the parent's own `expires_at`; a parent with no expiry
         at all still forces a finite child expiry, since derivation exists
         specifically to narrow.
      4. **Depth, again -- the CHILD's own value.** The requested
         `derivations_remaining` must be strictly less than the parent's own
         (never equal, never greater) -- the parent chooses to delegate
         LESS than it holds, the same shape an IAM/STS session policy
         narrows on each hop.

    `ApiKeysRepository.derive()` then writes the child, conditioned (in the
    same `TransactWriteItems`) on the parent still being unrevoked at write
    time -- cheap defence in depth alongside the LAZY ancestor-chain check
    `mvp/deps.py::_authenticate_api_key` enforces on every one of the
    child's later requests (CONTRACTS.md C6.17). `derive()` returns `None`
    (never raises) if that race is lost; this surfaces as 409, not the
    opaque 401 the request path uses, because the CALLER's own auth already
    succeeded moments earlier in this very request -- the parent died in the
    gap between that and this write, a distinct, nameable race rather than
    "your credential was never valid."

    Rate-limited per CALLER (owner `user_id`, via `check_derive_rate_limit`
    -- the same explicit-call shape `refresh_my_api_key` already uses for
    `check_rotation_rate_limit`, not the `@limiter.limit` decorator) rather
    than per-lineage: a compromised key with `derive-self` must not be able
    to mint descendants in an unbounded loop even though each individual
    child is narrow, and one owner may hold several parent keys deriving
    children concurrently, so the bound that matters is per-owner mint
    volume, not any one lineage's own churn.

    littlemex/devbox Issue #139: a caller supplying `replaces_key_id` -- naming an existing,
    direct, ephemeral child of its own key that it wants a fresh
    replacement for, e.g. a long-running job's own key about to expire --
    is billed to a DIFFERENT pair of limits instead: a per-chain budget
    (`check_key_replace_rate_limit`, keyed on a stable identifier threaded
    across however many times this one logical slot gets replaced) plus a
    coarser per-owner backstop (`check_key_replace_owner_rate_limit`, run
    before the lookup so even a bogus `replaces_key_id` is bounded). This
    exists because the owner-wide mint budget does not scale with how many
    jobs one owner is concurrently running (littlemex/devbox Issue #139). The replacement
    must still be no wider than EITHER the parent (every check above,
    unchanged) OR the key it replaces (new, additional checks just below
    this docstring) -- it never revokes the key it replaces; that stays
    the caller's own job, on its own schedule.

    Breadth: a derived key counts toward `MAX_ACTIVE_KEYS_PER_USER` unless
    marked `ephemeral`. Keys derived by a key that was itself derived are
    counted apart from the owner's (devbox#481, `count_active`).

    #424: an optional `models` list limits which models the child may call.
    It is inherited when omitted and only ever narrowed (`_resolve_child_models`),
    and a replacement is held to the replaced key's list as well.

    #347: an optional `budget_microusd` caps the child in dollars, and a
    derived key is also charged against every cap above it (CONTRACTS C6.18).
    """
    if user.auth_kind != "api_key" or not user.api_key_hash:
        raise HTTPException(
            status_code=401,
            detail="this endpoint derives a narrower CHILD of the CALLING "
            "key; the caller must be authenticated with an API key, not a "
            "Cognito session",
        )

    # #351 / littlemex/devbox Issue #139: a REPLACE-shaped call (one naming `replaces_key_id`)
    # is billed to the owner-wide REPLACE backstop, not the ordinary mint
    # budget -- see `check_key_replace_owner_rate_limit`'s own docstring.
    # This runs BEFORE the lookup below (and
    # before `replaces_key_id` is known to even resolve to a real key), so
    # a flood of calls naming a bogus/foreign id is still bounded. An
    # ordinary derive (no `replaces_key_id`) is unaffected: bucketed by
    # OWNER via `check_derive_rate_limit`, exactly as before this Issue,
    # run before any other validation so a flooding caller is stopped as
    # cheaply as possible, the same ordering `check_identity_rate_limit`'s
    # callers use.
    #
    # devbox#481: which budgets these are depends on the calling key itself,
    # so it is read first. A caller that was derived never touches the owner's.
    # Read consistently, as authentication does: a key made a moment ago and not
    # yet on the replica would otherwise count as the owner's own. No row, no
    # budget spent.
    repo = ApiKeysRepository()
    parent = repo.get_by_hash(user.api_key_hash, consistent=True)
    if parent is None:
        # The caller's own key vanished between authenticating this request
        # and this read -- same opaque shape every other "the credential
        # that got me here is no longer good" case in this module uses.
        raise HTTPException(status_code=401, detail="Invalid API key")
    derived_caller = bool(parent.get("parent_key_hash"))
    if derived_caller:
        # A derived key that cannot derive is refused before it spends the
        # budget it shares with the owner's other derived callers.
        if int(parent.get("derivations_remaining") or 0) <= 0:
            raise HTTPException(
                status_code=403,
                detail="this key has no derivations_remaining",
            )
        check_derived_caller_rate_limit(
            user.user_id, str(parent.get("replacement_chain_id") or parent["key_hash"])
        )
    elif body.replaces_key_id is not None:
        check_key_replace_owner_rate_limit(user.user_id)
    else:
        check_derive_rate_limit(user.user_id)

    if derived_caller and parent.get("ephemeral") and not body.ephemeral:
        # A short-lived key may not leave lasting ones behind: they would outlive
        # what made them and hold places in the derived keys' own cap
        # (`count_active`; the owner's cap is counted apart).
        raise HTTPException(
            status_code=403,
            detail="an ephemeral derived key may only derive ephemeral keys",
        )

    # littlemex/devbox Issue #139: resolve and validate the key being REPLACED, if any, as
    # early as possible (right after the owner-wide backstop above, before
    # any of the normal parent-side validation below spends more work on a
    # request that is about to 404 anyway). `replacement_chain_id` stays
    # `None` for an ordinary derive and is threaded into `repo.derive()`
    # unchanged at the bottom of this handler.
    replacement_target = None
    replacement_chain_id: Optional[str] = None
    if body.replaces_key_id is not None:
        replacement_target = repo.find_by_user_and_key_id(user.user_id, body.replaces_key_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        target_expires_at = replacement_target.get("expires_at") if replacement_target else None
        eligible = (
            replacement_target is not None
            and str(replacement_target.get("parent_key_hash")) == user.api_key_hash
            and replacement_target.get("ephemeral") is True
            and body.ephemeral is True
            and not replacement_target.get("revoked_at")
            and (target_expires_at is None or target_expires_at > now_iso)
        )
        if not eligible:
            # Unified 404 (not "found but ineligible" vs "not found"): the
            # same enumeration-defense shape `by-key-id` already uses --
            # this must not tell a caller whether a given key_id exists
            # under a DIFFERENT owner, or exists but has already expired.
            raise HTTPException(
                status_code=404,
                detail="replaces_key_id not found, not a direct ephemeral "
                "child of the calling key, or no longer live -- mint a "
                "brand-new key instead (omit replaces_key_id)",
            )
        replacement_chain_id = str(
            replacement_target.get("replacement_chain_id") or replacement_target["key_hash"]
        )
        # Bucketed by the CHAIN (littlemex/devbox Issue #139), not the owner -- see
        # `check_key_replace_rate_limit`'s own docstring. Run before the
        # rest of this handler's normal parent-side validation, same
        # "stop a flooding caller as cheaply as possible" ordering as the
        # owner-wide check above.
        check_key_replace_rate_limit(replacement_chain_id)

    parent_scopes_raw = parent.get("scopes")
    if not isinstance(parent_scopes_raw, list):
        # Fail CLOSED, matching `user_has_permission`'s own treatment of a
        # missing/malformed `key_scopes` (mvp/authz.py): a parent with no
        # readable scope list grants nothing to derive from.
        raise HTTPException(
            status_code=403,
            detail="parent key has no readable scopes on record; cannot derive",
        )
    parent_scopes = [str(s) for s in parent_scopes_raw]

    try:
        parent_derivations_remaining = int(parent.get("derivations_remaining") or 0)
    except (TypeError, ValueError):
        parent_derivations_remaining = 0
    if parent_derivations_remaining <= 0:
        raise HTTPException(
            status_code=403,
            detail="this key cannot derive further children "
            "(derivations_remaining is 0)",
        )

    # Review finding (#351): `max_derivation_depth()`'s own docstring
    # promises 0 "disables derivation fleet-wide," an operator's kill
    # switch for an incident response -- but nothing on THIS route ever
    # read it; only `create()`'s own Field ceiling did, which bounds a
    # brand-new key's STARTING value, not a live parent's ability to keep
    # deriving. Without this check, setting the env var to 0 did nothing
    # to a parent key minted before the change, the exact moment an
    # operator reaching for this switch needs it to actually bite.
    current_depth_cap = max_derivation_depth()
    if current_depth_cap <= 0:
        raise HTTPException(
            status_code=403,
            detail="derivation is disabled fleet-wide "
            "(STRATOCLAVE_API_KEY_MAX_DERIVATION_DEPTH is 0)",
        )

    # `is not None`, not truthiness: an explicit `scopes: []` must fall
    # through to the empty-list 422 just below, the same as an explicit
    # `[""]` already does -- treating `[]` the same as omitted (`None`)
    # would silently hand the caller EVERY one of the parent's scopes,
    # the opposite of what an explicit empty list asks for.
    requested_scopes = list(body.scopes) if body.scopes is not None else list(parent_scopes)
    requested_scopes = [s.strip() for s in requested_scopes if isinstance(s, str) and s.strip()]
    if not requested_scopes:
        raise HTTPException(
            status_code=422, detail="scopes must contain at least one permission"
        )
    for scope in requested_scopes:
        if scope.endswith(":*") or scope not in ALL_SCOPES:
            raise HTTPException(
                status_code=422,
                detail=f"unknown or wildcard scope: {scope!r} -- a derived "
                "key may only request a concrete scope from authz.ALL_SCOPES",
            )
        if scope not in parent_scopes:
            raise HTTPException(
                status_code=403,
                detail=f"scope {scope!r} is not held by the parent key; cannot escalate",
            )

    if body.derivations_remaining >= parent_derivations_remaining:
        raise HTTPException(
            status_code=422,
            detail="derivations_remaining must be strictly less than the "
            f"parent's own ({parent_derivations_remaining})",
        )
    if body.derivations_remaining > current_depth_cap:
        # The REQUEST-level Field bound (`MAX_DERIVATION_DEPTH_CEILING`, a
        # static constant) cannot see a lower, operator-tuned
        # `max_derivation_depth()` set at runtime -- a deployment that
        # lowered the env var after depth-3 keys already existed must not
        # let a still-capable parent mint a child at the OLD, wider depth.
        raise HTTPException(
            status_code=422,
            detail=f"derivations_remaining must be at most {current_depth_cap} "
            "(the fleet's current STRATOCLAVE_API_KEY_MAX_DERIVATION_DEPTH)",
        )

    if body.ephemeral and "apikeys:refresh-self" in requested_scopes:
        # Same reasoning as `create_my_api_key`'s identical check: rotate()
        # refuses outright on `ephemeral` regardless of scopes, so granting
        # this here would be a dead letter.
        raise HTTPException(
            status_code=422,
            detail="apikeys:refresh-self is meaningless on an ephemeral "
            "key (ephemeral keys can never be rotated)",
        )

    if replacement_target is not None:
        # littlemex/devbox Issue #139, Opus 5.6 review round 1 (blocker): the checks above
        # narrow against the PARENT only -- the same checks every ordinary
        # derive already passes. A replace-shaped call must ALSO be no
        # wider than the key it claims to be standing in for; otherwise a
        # caller could legitimately hold a narrow leaf and use
        # `replaces_key_id` to swap in anything else the PARENT alone could
        # authorize, at the cheaper per-chain rate, defeating the "this is
        # just a narrow key's own rotation" premise the cheaper bucket
        # relies on. These are ADDITIONAL ceilings on top of the
        # parent-side ones above, never a substitute for them.
        target_scopes = [str(s) for s in (replacement_target.get("scopes") or [])]
        for scope in requested_scopes:
            if scope not in target_scopes:
                raise HTTPException(
                    status_code=403,
                    detail=f"scope {scope!r} is not held by the key being "
                    "replaced; a replacement must be no wider than what it "
                    "replaces",
                )
        try:
            target_derivations_remaining = int(
                replacement_target.get("derivations_remaining") or 0
            )
        except (TypeError, ValueError):
            target_derivations_remaining = 0
        if body.derivations_remaining > target_derivations_remaining:
            raise HTTPException(
                status_code=422,
                detail="derivations_remaining must be at most the replaced "
                f"key's own ({target_derivations_remaining})",
            )

    # #424: `user.key_models` is the caller's list as authentication narrowed
    # it over the whole chain; the parent row is read again beside it.
    child_models = _resolve_child_models(
        body.models,
        intersect_key_models([parent.get("allowed_models"), user.key_models]),
    )
    if replacement_target is not None:
        # A replacement is no wider than what it replaces, on this axis too.
        target_models = intersect_key_models([replacement_target.get("allowed_models")])
        if target_models is not None and (
            child_models is None
            or intersect_key_models([child_models, target_models]) != child_models
        ):
            raise HTTPException(
                status_code=403,
                detail="models must be within the list of the key being "
                "replaced; a replacement must be no wider than what it replaces",
            )

    # #347: a child may not ask for more than any cap above it. It draws on those
    # caps as well as its own, so this is about what it is told it has.
    if body.budget_microusd is not None:
        for budget_id in user.key_budget_ids:
            limit = key_budget.read_limit_microusd(budget_id)
            if limit is None or body.budget_microusd > limit:
                raise HTTPException(
                    status_code=422,
                    detail="budget_microusd must not exceed the parent key's own cap",
                )
    carried_budget_id = None
    if replacement_target is not None and replacement_target.get("budget_id"):
        # A new cap here would reset what the replaced key has spent.
        if body.budget_microusd is not None:
            raise HTTPException(
                status_code=422,
                detail="a replacement keeps the replaced key's budget; omit "
                "budget_microusd",
            )
        carried_budget_id = str(replacement_target["budget_id"])

    # #487: within the caller's list over its chain, and within the replaced key's.
    allowed_entries = user.key_entries
    if replacement_target is not None and replacement_target.get("entries") is not None:
        target_entries = {str(e) for e in replacement_target["entries"]}
        allowed_entries = sorted(
            target_entries if allowed_entries is None else target_entries & set(allowed_entries)
        )
    child_entries = _resolve_entries(body.entries, allowed_entries)

    if body.expires_in_minutes is not None:
        expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=body.expires_in_minutes)
        ).isoformat()
    else:
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)
        ).isoformat()
    parent_expires_at = parent.get("expires_at")
    if parent_expires_at and expires_at > parent_expires_at:
        raise HTTPException(
            status_code=422,
            detail="expires_at must not be later than the parent key's own "
            f"expires_at ({parent_expires_at})",
        )

    try:
        result = repo.derive(
            parent_key_hash=user.api_key_hash,
            scopes=requested_scopes,
            expires_at=expires_at,
            derivations_remaining=body.derivations_remaining,
            name=body.name,
            ephemeral=body.ephemeral,
            replacement_chain_id=replacement_chain_id,
            allowed_models=child_models,
            entries=child_entries,
            budget_microusd=body.budget_microusd,
            budget_id=carried_budget_id,
        )
    except ApiKeyLimitExceededError as e:
        raise HTTPException(
            status_code=409,
            detail="active api key limit "
            f"({MAX_ACTIVE_DERIVED_KEYS_PER_USER if derived_caller else MAX_ACTIVE_KEYS_PER_USER})"
            f" reached: {e}",
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if result is None:
        raise HTTPException(
            status_code=409,
            detail="the parent key was revoked or removed before this "
            "derivation committed; retry if the parent is still live",
        )
    item, plaintext = result

    # #351 item 10: the audit log carries the masked `parent_key_id` and the
    # resolved `derivations_remaining` -- in ADDITION to the durable
    # `parent_key_hash`/`ancestor_hashes` fields `derive()` already wrote
    # onto the item itself, which is what makes the lineage queryable later
    # rather than visible only in this one point-in-time log line.
    log_audit_event(
        event="api_key_created",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=item["key_id"],
        target_type="api_key",
        details={
            "name": body.name,
            "scopes": requested_scopes,
            "expires_at": expires_at,
            "on_behalf_of": user.user_id,
            "parent_key_id": parent.get("key_id"),
            "derivations_remaining": body.derivations_remaining,
            "derived": True,
            "models": child_models,
            # littlemex/devbox Issue #139: None except on a replace-shaped call, where it is
            # the masked key_id this new child stands in for, so an audit
            # trail can follow one job's key across however many times it
            # was replaced without ever logging a raw key_hash.
            "replaced_key_id": (
                replacement_target.get("key_id") if replacement_target else None
            ),
        },
    )
    return DeriveApiKeyResponse(
        entries=child_entries,
        key_id=item["key_id"],
        plaintext_key=plaintext,
        name=item.get("name") or "",
        scopes=requested_scopes,
        expires_at=expires_at,
        created_at=item["created_at"],
        derivations_remaining=body.derivations_remaining,
        models=child_models,
        budget_microusd=(
            body.budget_microusd if carried_budget_id is None
            else key_budget.read_limit_microusd(carried_budget_id)
        ),
        parent_key_id=str(parent.get("key_id") or ""),
    )


@router.delete("/{key_hash}", deprecated=True, include_in_schema=False)
def revoke_my_api_key_by_hash(
    key_hash: str,  # noqa: ARG001 — accepted for compatibility, never used
    user: AuthenticatedUser = Depends(require_permission("apikeys:revoke-self")),  # noqa: ARG001
) -> Response:
    """REMOVED. Use `DELETE /api/mvp/me/api-keys/by-key-id/{key_id}` instead.

    Security review (2026-04) flagged two issues with this legacy path:

      1. Putting the SHA-256 hash of an active API key in the URL leaves
         it in CloudFront / ALB access logs indefinitely. Anyone with
         log read access could harvest hashes and (a) correlate them
         with the ApiKeys table for enumeration, or (b) feed them back
         to this endpoint to revoke arbitrary keys.
      2. The ownership check was a simple Python `!=` comparison rather
         than a conditional DynamoDB write. Racing the compare-and-write
         window was theoretically exploitable.

    Rather than patch it, the route now returns 410 Gone for every
    caller. Clients on the `by-key-id` migration path (CLI + web
    console) already moved over; anything still hitting this URL is a
    stale script that should be updated.
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "This endpoint has been removed. Use "
            "`DELETE /api/mvp/me/api-keys/by-key-id/{key_id}` instead."
        ),
    )
