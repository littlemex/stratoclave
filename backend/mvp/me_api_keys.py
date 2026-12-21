"""Self-service API Key management (Phase C).

GET    /api/mvp/me/api-keys             list own keys (plaintext not included)
POST   /api/mvp/me/api-keys             create a key (plaintext returned once at creation time)
DELETE /api/mvp/me/api-keys/{key_hash}  revoke own key

Scope constraints:
  - `scopes` in the request must be a subset of the permissions granted by the
    caller's roles (prevents privilege escalation).
  - If `scopes` is unset (empty or null), the defaults are applied
    ("messages:send", "usage:read-self").

Expiry:
  - Specified via `expires_in_days`. Defaults to 30 days. Explicit `0` or `null` means no expiry.
  - Valid range: 1..3650 (10 years) + no expiry (null).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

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
# (this narrows the DEFAULT, not the ceiling; see _resolve_scopes). In its
# place, apikeys:refresh-self is now a default: item 1 (the self-refresh
# endpoint below) is useless to a freshly minted key that would need to be
# re-minted with a wider scope list just to reach it. A key minted before
# this change keeps whatever scopes it was given; this only changes what a
# NEW key gets when the caller specifies none.
DEFAULT_SCOPES = ["messages:send", "apikeys:refresh-self"]
DEFAULT_EXPIRES_DAYS = 30
# Same bound CreateApiKeyRequest.expires_in_days already uses; refresh
# re-anchors to now + N days the same way creation does, so it carries the
# same ceiling rather than a second, independently-tunable one.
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

    # Re-anchored to now + this many days, the same shape as
    # CreateApiKeyRequest.expires_in_days, but with no 0/None "no expiry"
    # case: refresh only ever MOVES an existing deadline, it cannot be used
    # to remove one that exists or create one on a key that has none.
    expires_in_days: int = Field(ge=1, le=REFRESH_EXPIRES_DAYS_MAX)


class RefreshApiKeyResponse(BaseModel):
    key_id: str
    expires_at: str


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
    """Self-service extension of the CALLING key's own `expires_at` (#345,
    item 1). Authenticated as the key itself (bearer auth) -- there is no
    path parameter naming a different key, so this can never be used to
    refresh a key other than the one presented on the request.

    401 if the caller is not API-key authenticated at all (a Cognito human
    session has no `api_key_hash` of its own to refresh -- that is a
    different endpoint's job). 422 if the key has nothing to refresh:
    `ApiKeysRepository.refresh_expiry` collapses "no expiry set",
    "already revoked", "already past its old deadline" and "the new value
    is not actually later" into one opaque rejection, by design (see its
    docstring) -- a caller cannot distinguish which applied, same as any
    other rejection on this table.

    Reads `key_id` and the PREVIOUS `expires_at` from the same conditional
    write that performs the refresh (`ReturnValues="ALL_OLD"`) rather than
    with a separate `get_by_hash` afterward: a second read is not atomic
    with the write it is meant to describe, and can throw after the
    deadline has already moved, leaving no audit record of a mutation that
    did happen.
    """
    if user.auth_kind != "api_key" or not user.api_key_hash:
        raise HTTPException(
            status_code=401,
            detail="this endpoint refreshes the calling API key itself; "
            "the caller must be authenticated with an API key",
        )

    new_expires_at = _resolve_expires_at(body.expires_in_days)
    if new_expires_at is None:
        # Unreachable given expires_in_days has ge=1 (never 0/None here), but
        # this is the one call site that feeds a request-scoped value into a
        # DynamoDB SET -- an explicit raise outlives an `assert` that
        # disappears under `python -O`, where this would instead become a
        # silent `SET expires_at = :null`.
        raise HTTPException(status_code=422, detail="expires_in_days did not resolve to a date")

    repo = ApiKeysRepository()
    old_item = repo.refresh_expiry(user.api_key_hash, new_expires_at=new_expires_at)
    if old_item is None:
        raise HTTPException(
            status_code=422,
            detail="this key has no expiry to refresh (already revoked, "
            "already past its deadline, minted with no absolute expiry, "
            "or the new value is not later than the current one)",
        )

    # `create()` always writes `key_id` (dynamo/api_keys.py), so every row this
    # condition could have matched has one; `or ""` is defensive for a row from
    # outside that path rather than an expected case.
    key_id = old_item.get("key_id") or ""

    log_audit_event(
        event="api_key_refreshed",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=key_id,
        target_type="api_key",
        details={
            "expires_at": new_expires_at,
            "previous_expires_at": old_item.get("expires_at"),
            "performed_via": "api_key",
        },
    )
    return RefreshApiKeyResponse(key_id=key_id, expires_at=new_expires_at)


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
