"""Self-service API Key management (Phase C).

GET    /api/mvp/me/api-keys                       list own keys (plaintext not included)
POST   /api/mvp/me/api-keys                        create a key (plaintext returned once)
GET    /api/mvp/me/api-keys/by-key-id/{key_id}     read one of own keys by its masked id
DELETE /api/mvp/me/api-keys/by-key-id/{key_id}     revoke own key (preferred)
POST   /api/mvp/me/api-keys/refresh                rotate the CALLING key (new plaintext once)
POST   /api/mvp/me/api-keys/derive                 mint a narrower CHILD of the CALLING key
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

Derivation (`/derive`, Issue #351): lets a key presented as `auth_kind ==
"api_key"` mint a narrower CHILD of ITSELF -- an agent (e.g. `stratoclave
claude`/`codex`) that spawns a subagent and wants to hand it a key of its
own, narrower than the parent's, without needing a human Cognito login in
the loop. This is the ONE deliberate carve-out of "API keys cannot create
other API keys": `derive_api_key()` below does NOT reject
`auth_kind == "api_key"` the way `create_my_api_key` and
`create_api_key_on_behalf` do, and it is safe specifically because
`require_permission("apikeys:derive-self")` already forces the PRESENTED
KEY ITSELF (not just its owner's role) to carry that scope -- see
`mvp/authz.py::require_permission`'s AND-semantics for `auth_kind ==
"api_key"`. A JWT (Cognito) caller is refused outright: there is no
PARENT key to narrow.

  - `scopes: None` means INHERIT the parent key's own current scopes
    verbatim, never "unrestricted" -- a request that wants a scope-less
    child must say so explicitly with `scopes: []`. Every requested scope
    must be a CONCRETE member of `authz.ALL_SCOPES` (never a wildcard
    pattern -- `_permission_matches` tests a concrete permission against
    granted PATTERNS, which is not a valid subset test when the thing
    being tested is ITSELF a pattern) and must be held by the PARENT KEY'S
    OWN `scopes` (not the owner's role grants -- a narrowly-scoped key must
    not be able to derive a broader one just because the human who owns it
    has a role that would allow it).
  - `derive_self: bool = False`. Requesting `True` additionally requires
    the parent key itself to hold `apikeys:derive-self` AND to have
    `derivations_remaining >= 1`; the child's own `derivations_remaining`
    is capped at `parent.derivations_remaining - 1`, so the count can only
    shrink along a chain. NEVER implicitly inherited -- a derive request
    that omits it gets a leaf child, by design (a.md: "derive-self should
    never be inherited implicitly").
  - `expires_in_minutes` is REQUIRED, with no default: the caller decides
    the number every time, the gateway only bounds it. The resolved
    `expires_at` is capped at the parent key's own `expires_at` (a child
    key's lifetime can never outlive its parent's).
  - The child is authenticated normally afterward (`auth_kind == "api_key"`,
    same bearer/`x-api-key` header as any other key) -- `mvp/deps.py`'s
    `_authenticate_api_key()` additionally walks the child's own
    `ancestor_hashes` on EVERY request: if any ancestor is revoked,
    expired, or no longer exists, the child is rejected with the same
    opaque 401 every other dead-key reason gets (this is how revoking a
    parent also ends every one of its descendants, with no eager fan-out
    write at revoke time -- the same lazy, "checked again on the next
    request" idiom every other revocation-shaped guarantee in this
    codebase already uses). The EFFECTIVE scopes and expiry a derived key
    can actually exercise are the INTERSECTION/minimum across its whole
    ancestor chain, computed fresh at auth time -- not just at mint time --
    so a bug in this route's own subset check can never produce a
    PERMANENTLY over-scoped key (defense in depth; see `mvp/deps.py`).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.rate_limit import check_rotation_rate_limit

from dynamo import (
    ApiKeyDerivationConflict,
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    ApiKeysRepository,
    MAX_ACTIVE_KEYS_PER_USER,
    api_key_to_public_dict,
)

from .authz import (
    ALL_SCOPES,
    _grants,
    _permission_matches,
    _split_resource,
    has_permission,
    log_audit_event,
    require_permission,
)
from .deps import AuthenticatedUser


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

# Issue #351 (self-derived child keys): a derived child's own
# `expires_in_minutes` is always ALSO capped at the parent key's remaining
# lifetime below (so this is never the binding ceiling for a short-lived
# parent) -- this is only a defensive outer bound against a nonsensical or
# overflow-shaped request value on a parent that has no expiry of its own
# at all (e.g. a long-lived, human-minted root key), matching the spirit of
# `_LINEAGE_MAX_LIFETIME_DAYS_CEILING` (3650 days) in `dynamo/api_keys.py`.
DERIVE_EXPIRES_IN_MINUTES_MAX = 3650 * 24 * 60

# The one scope `derive_api_key()` treats specially (a.md finding A): it is
# the ONLY thing `derive_self` gates, so it must never arrive on a child by
# any path OTHER than that explicit flag -- not plain inheritance, not a
# wildcard that happens to cover it, not an explicit request without the
# flag set.
DERIVE_SELF_SCOPE = "apikeys:derive-self"


# ---------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------
class ApiKeySummary(BaseModel):
    """Safe public representation of an API key — does not include the plaintext."""

    key_id: str
    name: str = ""
    user_id: str
    scopes: list[str] = []
    created_at: Optional[str] = None
    expires_at: Optional[str] = None
    revoked_at: Optional[str] = None
    last_used_at: Optional[str] = None
    idle_timeout_minutes: Optional[int] = None
    created_by: Optional[str] = None


class ApiKeyList(BaseModel):
    keys: list[ApiKeySummary]
    active_count: int
    max_per_user: int


class CreateApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=64)
    scopes: Optional[list[str]] = Field(default=None, max_length=32)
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
    expires_at: Optional[str] = None
    created_at: str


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
    expires_at: Optional[str] = None
    created_at: str
    previous_key_id: str
    state: str = "pending"


class DeriveApiKeyRequest(BaseModel):
    """Issue #351: mint a narrower CHILD of the CALLING key. See this
    module's own docstring ("Derivation") for the full semantics; the
    fields below only state what each one means on THIS request shape.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=64)
    # `None` INHERITS the parent key's own current `scopes` verbatim.
    # An explicit `[]` is a deliberate, different request -- a scope-less
    # child -- and must never be read the same way (a.md Q1).
    scopes: Optional[list[str]] = Field(default=None, max_length=32)
    # Never implicitly inherited from the parent, even if the parent itself
    # holds `apikeys:derive-self` -- a derive request must ask for this
    # explicitly, or the child is a leaf (a.md: "derive-self should never
    # be inherited implicitly"). See `derive_api_key()`'s own checks for
    # what holding `True` here additionally requires of the parent.
    derive_self: bool = Field(default=False)
    # Required, no default: the caller decides the number every time, the
    # gateway only bounds it (against the parent's own remaining lifetime;
    # see `derive_api_key()`). Unlike `CreateApiKeyRequest.expires_in_minutes`
    # (capped at 60, for the UNRELATED ephemeral-wrapper-key shape), this has
    # no fixed per-field ceiling beyond `DERIVE_EXPIRES_IN_MINUTES_MAX` --
    # the real ceiling is always the parent's own remaining life, which this
    # Pydantic layer cannot see.
    expires_in_minutes: int = Field(..., ge=1, le=DERIVE_EXPIRES_IN_MINUTES_MAX)
    # Same meaning, same bounds, same "requires an absolute expiry" rule as
    # `CreateApiKeyRequest.idle_timeout_minutes` -- trivially satisfied here
    # since `expires_in_minutes` is itself required, never optional.
    idle_timeout_minutes: Optional[int] = Field(default=None, ge=1, le=IDLE_TIMEOUT_MAX_MINUTES)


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
    user: AuthenticatedUser = Depends(require_permission("apikeys:read-self")),
) -> ApiKeyList:
    repo = ApiKeysRepository()
    items = repo.list_by_user(user.user_id, include_revoked=include_revoked)
    active_count = repo.count_active(user.user_id)
    return ApiKeyList(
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
        },
    )
    return CreateApiKeyResponse(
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
    return ApiKeySummary(**api_key_to_public_dict(item))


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

    CAVEAT (Issue #351) if the calling key has EVER derived children via
    `POST /me/api-keys/derive`: once this rotation is PROMOTED (its new
    secret used once, not merely minted), every one of those children
    dies on its very next request -- see
    `ApiKeysRepository.promote_pending()`'s own docstring for why this is
    deliberate and safe (fail-closed), not a bug.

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
        # Decision A (coordinator + Fable 5.2, 2026-12-22): at most 10
        # rotations per LINEAGE per hour, not per key_hash -- the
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
        expires_at=new_item.get("expires_at"),
        created_at=new_item["created_at"],
        state=new_item.get("state") or "pending",
        previous_key_id=previous_key_id,
    )


@router.post("/derive", response_model=CreateApiKeyResponse, status_code=201)
def derive_api_key(
    body: DeriveApiKeyRequest,
    user: AuthenticatedUser = Depends(require_permission("apikeys:derive-self")),
) -> CreateApiKeyResponse:
    """Mint a narrower CHILD of the CALLING key (Issue #351). See this
    module's "Derivation" docstring section above for the full semantics;
    this docstring only narrates the handler's own steps.

    Unlike `create_my_api_key` / `create_api_key_on_behalf`, this route
    does NOT reject `auth_kind == "api_key"` -- it is the single,
    deliberate exception to "API keys cannot create other API keys," and
    it is safe because `require_permission("apikeys:derive-self")` above
    already forces the PRESENTED KEY ITSELF (not just its owner's role) to
    carry that scope (AND semantics; see `authz.require_permission` /
    `authz.user_has_permission`). A JWT caller is refused immediately
    below -- there is no parent key to narrow.

    CAVEAT a caller of this route should know: if the PARENT key (the one
    presented here) later rotates via `POST /me/api-keys/refresh`, every
    child this route ever minted from it dies the instant that rotation
    is PROMOTED (its new secret used once) -- see
    `ApiKeysRepository.promote_pending()`'s own docstring for why this is
    deliberate and safe (fail-closed), not a bug. A caller that both
    derives children AND self-rotates should plan for that: keep derived
    children short-lived relative to how often the parent rotates, or
    avoid holding `apikeys:refresh-self` on a key also used as a
    derivation root.

    Deliberately NOT exempt from `MAX_ACTIVE_KEYS_PER_USER` the way
    ephemeral wrapper keys are (`CreateApiKeyRequest.ephemeral`): a.md's
    Q4 flagged that an unbounded derivation breadth is possible if derived
    keys do not count against anything, and the existing per-OWNER cap
    (shared with every other key that owner holds, derived or not) is the
    bound this PR relies on rather than inventing a second, derivation-
    specific one -- a deliberate, documented narrower scope than a.md's
    suggested "per-root live-descendant cap and a rate limit," left for a
    follow-up if the shared cap proves insufficient in practice.
    """
    if user.auth_kind != "api_key" or not user.api_key_hash:
        raise HTTPException(
            status_code=403,
            detail=(
                "this endpoint derives a narrower CHILD of the calling API "
                "key; a Cognito session has no parent key to narrow. Use "
                "POST /api/mvp/me/api-keys to mint a fresh key instead."
            ),
        )

    repo = ApiKeysRepository()
    # Consistent read: this is a mint-time authority decision (how much
    # may be handed down), not the high-frequency auth path -- the extra
    # cost of a strongly consistent read is worth not basing it on a
    # possibly-stale replica of the parent's own scopes/expiry.
    parent = repo.get_by_hash(user.api_key_hash, consistent=True)
    parent_scopes_raw = parent.get("scopes") if parent else None
    if parent is None or not isinstance(parent_scopes_raw, list):
        # Fail closed (a.md Q1): a missing or malformed parent scopes list
        # must never be read as "no restriction" -- and a parent row that
        # has vanished since `require_permission` ran above (revoked a
        # moment ago, hard-deleted, or any other corrupt shape) must mint
        # nothing rather than fall through to some default.
        raise HTTPException(status_code=401, detail="Invalid API key")
    if parent.get("revoked_at"):
        raise HTTPException(status_code=401, detail="Invalid API key")
    now_iso = datetime.now(timezone.utc).isoformat()
    parent_expires_at = parent.get("expires_at")
    if parent_expires_at and parent_expires_at <= now_iso:
        raise HTTPException(status_code=401, detail="Invalid API key")

    parent_scopes = [str(s) for s in parent_scopes_raw]

    # --- scopes: None INHERITS; an explicit [] is a deliberate scope-less
    # child request, and the two must never be conflated (a.md Q1). ------
    if body.scopes is None:
        requested_scopes = list(parent_scopes)
        if not body.derive_self:
            # a.md finding A (2026-12-23 review of PR #377): plain
            # inheritance must never silently hand the child
            # `apikeys:derive-self` just because the parent happens to
            # hold it -- directly, or via a wildcard that happens to
            # cover it (e.g. an `apikeys:*` parent) -- when the caller did
            # not ask for `derive_self=true`. A wildcard that covers it is
            # EXPANDED into the concrete scopes it grants under the same
            # resource, minus derive-self itself, rather than dropped
            # wholesale (the child keeps every OTHER capability the
            # wildcard granted).
            narrowed_scopes: list[str] = []
            for scope in requested_scopes:
                if scope == DERIVE_SELF_SCOPE:
                    continue
                if scope.endswith(":*") and _grants(scope, DERIVE_SELF_SCOPE):
                    resource = _split_resource(scope)
                    narrowed_scopes.extend(
                        s
                        for s in ALL_SCOPES
                        if _split_resource(s) == resource and s != DERIVE_SELF_SCOPE
                    )
                    continue
                narrowed_scopes.append(scope)
            requested_scopes = sorted(set(narrowed_scopes))
    else:
        requested_scopes = [s.strip() for s in body.scopes if isinstance(s, str) and s.strip()]
        for scope in requested_scopes:
            if ":" not in scope:
                raise HTTPException(
                    status_code=422,
                    detail=f"invalid scope: {scope!r} (must be 'resource:action')",
                )
            if scope not in ALL_SCOPES:
                # a.md Q1 "pattern versus pattern": the requested scope must
                # be a CONCRETE member of the scope universe, never a
                # wildcard pattern passed straight through to
                # `_permission_matches` -- that function tests a concrete
                # permission against granted PATTERNS, which is not a valid
                # subset test when the thing being tested is itself a
                # pattern (e.g. requesting the literal string "apikeys:*"
                # would otherwise pass a parent that merely HOLDS
                # "apikeys:*" too, without ever proving the child is
                # actually narrower than the parent).
                raise HTTPException(status_code=422, detail=f"unknown scope: {scope!r}")
            if not _permission_matches(parent_scopes, scope):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"scope {scope!r} is not held by the calling key itself "
                        "(checked against the key's own scopes, not its owner's "
                        "role grants); cannot escalate via derivation"
                    ),
                )
        if DERIVE_SELF_SCOPE in requested_scopes and not body.derive_self:
            # a.md finding A: an EXPLICIT request for derive-self without
            # `derive_self=true` is rejected outright, not silently
            # dropped -- the caller asked for something it cannot have
            # this way and should be told, rather than getting a 201 for
            # a child that quietly doesn't have what it asked for.
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{DERIVE_SELF_SCOPE!r} requires derive_self=true; a plain "
                    "scope request cannot grant the capability to derive "
                    "further children"
                ),
            )
    if not requested_scopes:
        # Same invariant `ApiKeysRepository.create()` enforces for every
        # other key ("scopes must not be empty"): a genuinely scope-less
        # row could never exercise `require_permission` on anything at
        # all, including re-reaching THIS route, so it could not even
        # derive a leaf child of its own. A deliberate, narrower reading
        # of the design doc's "an explicit [] is a scope-less key" than
        # literally inserting a dead-on-arrival row into the table.
        raise HTTPException(
            status_code=422, detail="scopes must contain at least one permission"
        )

    # --- derive_self: never implicit, gated on the PARENT's own authority,
    # never the owner's role (a.md: "should never be inherited implicitly")
    parent_derivations_remaining = int(parent.get("derivations_remaining") or 0)
    if body.derive_self:
        if not _permission_matches(parent_scopes, "apikeys:derive-self"):
            raise HTTPException(
                status_code=403,
                detail=(
                    "the calling key does not itself hold apikeys:derive-self; "
                    "cannot grant the child the capability to derive further"
                ),
            )
        if parent_derivations_remaining < 1:
            raise HTTPException(
                status_code=403,
                detail="the calling key has no derivations_remaining left to hand down",
            )
        child_derivations_remaining = parent_derivations_remaining - 1
        if DERIVE_SELF_SCOPE not in requested_scopes:
            # a.md finding A ("ensure the child actually holds the scope"):
            # `derive_self: true` is the caller's explicit statement that
            # this child MUST be able to derive further children -- a
            # `derivations_remaining` counter on a key that doesn't even
            # hold `apikeys:derive-self` is a dead, useless grant (it could
            # never pass its own `require_permission("apikeys:derive-self")`
            # gate to spend that counter). Already proven safe two lines
            # above: the parent itself holds the scope, so handing it down
            # here is a narrowing, not an escalation.
            requested_scopes = sorted(set(requested_scopes) | {DERIVE_SELF_SCOPE})
    else:
        child_derivations_remaining = 0

    # --- expiry: always finite, always capped at the PARENT's own own
    # remaining lifetime -- never the lineage-wide `not_after` ceiling
    # (that bounds ROTATION within one lineage; derivation starts a brand
    # new one). `expires_in_minutes` being a REQUIRED field already rules
    # out an unbounded child outright; this is the "never wider than the
    # parent" half.
    requested_expires_at = (
        datetime.now(timezone.utc) + timedelta(minutes=body.expires_in_minutes)
    ).isoformat()
    if parent_expires_at:
        # Rounds down to the tighter of the two rather than rejecting the
        # request outright -- the same `min(...)` shape #349's own rotation
        # ceiling uses, so a caller that simply asks for "as long as you'll
        # let me" never has to learn the parent's exact remaining minutes
        # first. (The design doc explicitly left this choice to the
        # implementer; documented here rather than silently assumed.)
        expires_at = min(requested_expires_at, parent_expires_at)
    else:
        expires_at = requested_expires_at

    parent_ancestor_hashes = [str(h) for h in (parent.get("ancestor_hashes") or [])]
    child_ancestor_hashes = parent_ancestor_hashes + [user.api_key_hash]

    # --- idle timeout: a parent that opted into one must not be
    # bypassable by deriving a child with none at all (a.md "Other
    # findings": "a parent with an idle timeout can mint a child without
    # one ... default to the parent's value and cap requests at it"). A
    # parent with NO idle timeout leaves the child's own request
    # unconstrained -- there is nothing to cap against.
    parent_idle_timeout_minutes = parent.get("idle_timeout_minutes")
    if parent_idle_timeout_minutes is not None:
        parent_idle_timeout_minutes = int(parent_idle_timeout_minutes)
        if body.idle_timeout_minutes is None:
            child_idle_timeout_minutes: Optional[int] = parent_idle_timeout_minutes
        else:
            child_idle_timeout_minutes = min(
                body.idle_timeout_minutes, parent_idle_timeout_minutes
            )
    else:
        child_idle_timeout_minutes = body.idle_timeout_minutes

    try:
        item, plaintext = repo.create_derived(
            user_id=user.user_id,
            name=body.name,
            scopes=requested_scopes,
            expires_at=expires_at,
            created_by=user.user_id,
            parent_key_hash=user.api_key_hash,
            ancestor_hashes=child_ancestor_hashes,
            derivation_depth=len(child_ancestor_hashes),
            derivations_remaining=child_derivations_remaining,
            idle_timeout_minutes=child_idle_timeout_minutes,
        )
    except ApiKeyLimitExceededError as e:
        raise HTTPException(
            status_code=409,
            detail=f"active api key limit ({MAX_ACTIVE_KEYS_PER_USER}) reached: {e}",
        )
    except ApiKeyNotFoundError:
        # The transactional ConditionCheck on the parent failed -- it was
        # revoked in the narrow gap between this handler's own Python-level
        # read above and the write (a.md Q5). Same opaque 401 every other
        # "the key you presented turned out to be dead" path uses, not a
        # distinct error shape that would tell a caller WHICH check failed.
        raise HTTPException(status_code=401, detail="Invalid API key")
    except ApiKeyDerivationConflict:
        # a.md point 2 (2026-12-23 review): parallel subagent creation
        # racing on the SAME parent row can exhaust `create_derived()`'s
        # own bounded retries against `TransactionConflict` -- an
        # ambiguous, retryable contention signal, never "the parent is
        # dead" (that is `ApiKeyNotFoundError`, handled above, and stays a
        # 401). 503 tells the caller to retry the whole request, not
        # discard the credential it presented.
        raise HTTPException(
            status_code=503, detail="Could not derive API key, retry"
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    log_audit_event(
        event="api_key_derived",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=item["key_id"],
        target_type="api_key",
        details={
            "name": body.name,
            "scopes": requested_scopes,
            "expires_at": expires_at,
            "idle_timeout_minutes": child_idle_timeout_minutes,
            "parent_key_id": parent.get("key_id"),
            "derivation_depth": item.get("derivation_depth"),
            "derive_self": body.derive_self,
            "derivations_remaining": child_derivations_remaining,
        },
    )
    return CreateApiKeyResponse(
        key_id=item["key_id"],
        plaintext_key=plaintext,
        name=item.get("name") or "",
        scopes=requested_scopes,
        expires_at=expires_at,
        created_at=item["created_at"],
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
