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

Expiry:
  - Specified via `expires_in_days`. Defaults to 30 days. Explicit `0` or `null` means no expiry.
  - Valid range: 1..3650 (10 years) + no expiry (null).

Rotation (`/refresh`): issues a brand-new secret and revokes the old one
atomically. Ephemeral wrapper keys can never rotate. See
`ApiKeysRepository.rotate()` and `refresh_my_api_key()` below for why this
replaced in-place expiry extension.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from dynamo import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    ApiKeysRepository,
    MAX_ACTIVE_KEYS_PER_USER,
    api_key_to_public_dict,
)

from .authz import has_permission, log_audit_event, require_permission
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
# Same bound CreateApiKeyRequest.expires_in_days already uses -- this is
# the per-REQUEST ceiling a single rotate() call can ask for. It is a
# different number from (and always <=) `ApiKeysRepository.
# LINEAGE_MAX_LIFETIME_DAYS`, the per-LINEAGE absolute ceiling fixed once
# at a lineage's first key and never moved (coordinator finding,
# 2026-12-22): a rotation's actual stored expires_at is
# min(now + expires_in_days, that lineage's own not_after), so a request
# at this per-request maximum does not necessarily GRANT this many days --
# see `rotate()`'s docstring.
REFRESH_EXPIRES_DAYS_MAX = 3650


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


class CreateApiKeyResponse(BaseModel):
    """Special response that includes the plaintext key immediately after creation (only once)."""

    key_id: str
    plaintext_key: str
    name: str = ""
    scopes: list[str]
    expires_at: Optional[str] = None
    created_at: str


class RefreshApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The new secret's own expiry, the same shape as
    # CreateApiKeyRequest.expires_in_days. There is no 0/None "no expiry"
    # case: a rotated key always carries an explicit ceiling, same bound the
    # original key had to satisfy at creation time.
    expires_in_days: int = Field(ge=1, le=REFRESH_EXPIRES_DAYS_MAX)


class RefreshApiKeyResponse(BaseModel):
    """Rotation response (#345 item 1, rewritten 2026-12-22): this call
    issues a brand-new secret and revokes the old one in the same atomic
    write, so -- unlike `CreateApiKeyResponse`, where the old key kept
    working too -- `previous_key_id` has ALREADY stopped authenticating by
    the time this response is sent. There is no overlap/grace window:
    callers must swap to `plaintext_key` immediately.
    """

    key_id: str
    plaintext_key: str
    scopes: list[str]
    expires_at: Optional[str] = None
    created_at: str
    previous_key_id: str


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
    if body.ephemeral:
        # P1-B: ephemeral wrapper key minted by `stratoclave claude`.
        # Always on a minute-level TTL, always cap-exempt. Scopes are
        # still validated against the caller's roles so a wrapper
        # cannot grant itself more than the user already has.
        expires_at = _resolve_ephemeral_expires_at(body.expires_in_minutes)
    else:
        if body.expires_in_minutes is not None:
            raise HTTPException(
                status_code=422,
                detail="expires_in_minutes is only valid with ephemeral=true",
            )
        expires_at = _resolve_expires_at(body.expires_in_days)
    repo = ApiKeysRepository()
    try:
        item, plaintext = repo.create(
            user_id=user.user_id,
            name=body.name,
            scopes=scopes,
            expires_at=expires_at,
            created_by=user.user_id,
            ephemeral=body.ephemeral,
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
    """Self-service ROTATION of the CALLING key (#345, item 1, rewritten
    2026-12-22). Authenticated as the key itself (bearer auth) -- there is
    no path parameter naming a different key, so this can never be used to
    rotate a key other than the one presented on the request, and reaching
    it does not imply `apikeys:create-self` (that scope is independent and
    gates the unrelated `POST /api/mvp/me/api-keys` route).

    This used to extend the SAME secret's `expires_at` in place. A security
    review found that design let an `ephemeral` wrapper key escape its own
    60-minute cap (the old `refresh_expiry` never checked `ephemeral`), and
    that even with that gap closed, a leaked copy of the same secret stays
    valid for as long as the legitimate holder keeps extending it -- an
    unbounded exposure window that documenting as "residual risk" does not
    close. `ApiKeysRepository.rotate()` fixes both: it refuses outright on
    an `ephemeral` key, and it issues a brand-new secret while revoking the
    old one in the SAME `TransactWriteItems`, so a leaked old secret stops
    working the moment the legitimate holder rotates, not after some
    ceiling the leaker could also ride to. See `rotate()`'s docstring for
    the AWS IAM / OAuth 2.0 rotation guidance this mirrors.

    401 if the caller is not API-key authenticated at all (a Cognito human
    session has no `api_key_hash` of its own to rotate -- that is a
    different endpoint's job). 422 if the key cannot be rotated:
    `ApiKeysRepository.rotate()` collapses "does not exist", "already
    revoked", "ephemeral", and "already past its own deadline" into one
    opaque rejection, by design (see its docstring) -- a caller cannot
    distinguish which applied, same as any other rejection on this table.

    The response carries the NEW plaintext secret exactly once, the same
    one-shot contract `CreateApiKeyResponse` already has -- there is no
    second read of it, ever. `previous_key_id` is informational only: by
    the time this response is sent, that key_hash is already revoked and
    no longer authenticates anything.
    """
    if user.auth_kind != "api_key" or not user.api_key_hash:
        raise HTTPException(
            status_code=401,
            detail="this endpoint rotates the calling API key itself; "
            "the caller must be authenticated with an API key",
        )

    new_expires_at = _resolve_expires_at(body.expires_in_days)
    if new_expires_at is None:
        # Unreachable given expires_in_days has ge=1 (never 0/None here), but
        # this is the one call site that feeds a request-scoped value into a
        # DynamoDB write -- an explicit raise outlives an `assert` that
        # disappears under `python -O`.
        raise HTTPException(status_code=422, detail="expires_in_days did not resolve to a date")

    repo = ApiKeysRepository()
    try:
        result = repo.rotate(user.api_key_hash, new_expires_at=new_expires_at)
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
        # attempting this at all is exactly the behaviour finding 1 of the
        # 2026-12-22 security review was about, and is worth a distinct,
        # named signal rather than disappearing into the same bucket as a
        # routine "already revoked" or "already expired" 422.
        attempted = repo.get_by_hash(user.api_key_hash)
        if attempted and attempted.get("ephemeral"):
            log_audit_event(
                event="api_key_ephemeral_rotation_refused",
                actor_id=user.user_id,
                actor_email=user.email,
                target_id=attempted.get("key_id") or "",
                target_type="api_key",
                details={"requested_expires_in_days": body.expires_in_days},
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

    # Round-3 Fable finding (blocker 4): by the time we reach this line,
    # `rotate()`'s transaction has ALREADY committed -- the old secret is
    # dead and `plaintext` is the only copy of the new one that will ever
    # exist. Unlike every other `log_audit_event` call in this file (where
    # a failure here leaves a mutation unaudited but otherwise harmless),
    # letting an exception here propagate would mean the response the
    # caller is about to receive never gets sent, so the caller is left
    # holding a dead key with no way to recover the new plaintext -- the
    # exact "lost ROTATE response" failure mode this design's own residual
    # section already treats as serious, except self-inflicted by our own
    # logging rather than a network drop. Audit logging is valuable but
    # must not be allowed to cost the caller their only copy of the secret
    # it is trying to log.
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
                # Coordinator finding (2026-12-22): `new_item["expires_at"]`,
                # NOT the request-local `new_expires_at` -- `rotate()` caps
                # the stored value to the lineage's absolute `not_after`
                # ceiling, so if a caller requests more than the ceiling
                # allows, `new_expires_at` is the value they ASKED for, not
                # the value they actually GOT. Logging/returning the
                # requested value here would tell both the audit trail and
                # the caller themselves a false expiry.
                "expires_at": new_item.get("expires_at"),
                "requested_expires_at": new_expires_at,
                "not_after": new_item.get("not_after"),
                "previous_expires_at": old_item.get("expires_at"),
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
        previous_key_id=previous_key_id,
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
