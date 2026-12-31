"""Admin-scope API key management (Phase C).

GET    /api/mvp/admin/api-keys                      list every key (cursor paging)
GET    /api/mvp/admin/users/{user_id}/api-keys      list one user's keys (paged)
POST   /api/mvp/admin/users/{user_id}/api-keys      issue a key on behalf of a user
PATCH  /api/mvp/admin/api-keys/by-key-id/{key_id}   change a capped key's budget
DELETE /api/mvp/admin/api-keys/by-key-id/{key_id}   revoke any key (by masked id)
DELETE /api/mvp/admin/api-keys/{key_hash}           REMOVED — returns 410 Gone (P0-2')

Authorization:
  - list / issue / revoke all require `apikeys:*` (admin-only).
  - On behalf of a user, `scopes` must be a subset of the target user's role grants.
"""
from __future__ import annotations

import base64
import heapq
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal, Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dynamo import (
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    ApiKeysRepository,
    MAX_ACTIVE_KEYS_PER_USER,
    MAX_DERIVATION_DEPTH_CEILING,
    UsersRepository,
    api_key_to_public_dict,
    max_derivation_depth,
)

from .authz import has_permission, log_audit_event, require_permission
from .deps import AuthenticatedUser
from .me_api_keys import (
    _resolve_entries,
    ApiKeySummary,
    CreateApiKeyResponse,
    DEFAULT_EXPIRES_DAYS,
    DEFAULT_SCOPES,
    IDLE_TIMEOUT_MAX_MINUTES,
    KEY_PAGE_DEFAULT,
    KEY_PAGE_MAX,
    KeyPage,
)
from .routing import key_budget


router = APIRouter(prefix="/api/mvp/admin", tags=["mvp-admin-api-keys"])
_log = logging.getLogger(__name__)


# ---------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------
class AdminApiKeysListResponse(BaseModel):
    keys: list[ApiKeySummary]
    next_cursor: Optional[str] = None


class AdminCreateApiKeyRequest(BaseModel):
    """Request body for an admin issuing a key on behalf of an arbitrary user."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=64)
    scopes: Optional[list[str]] = Field(default=None, max_length=32)
    expires_in_days: Optional[int] = Field(default=DEFAULT_EXPIRES_DAYS, ge=0, le=3650)
    # See CreateApiKeyRequest.entries (me_api_keys.py).
    entries: Optional[list[Literal["private", "cloudfront"]]] = Field(default=None, min_length=1, max_length=2)
    # See CreateApiKeyRequest.idle_timeout_minutes (me_api_keys.py) — same meaning,
    # same bounds, here for an admin issuing on another user's behalf.
    idle_timeout_minutes: Optional[int] = Field(default=None, ge=1, le=IDLE_TIMEOUT_MAX_MINUTES)
    # #351: see CreateApiKeyRequest.derivations_remaining (me_api_keys.py) --
    # same meaning, same outer Field ceiling, here for an admin issuing a
    # key on another user's behalf. This is the shape the job-controller's
    # own PARENT key is expected to be minted through: an admin grants
    # devbox-job-controller a key with `derivations_remaining >= 1` (and
    # `apikeys:derive-self` among `scopes`), and that key then calls
    # `POST /api/mvp/me/api-keys/derive` itself for each job it spawns.
    derivations_remaining: int = Field(default=0, ge=0, le=MAX_DERIVATION_DEPTH_CEILING)
    # #347: the key's lifetime dollar cap. The owner's and tenant's limits apply
    # as they do without it.
    budget_microusd: Optional[int] = Field(default=None, ge=0, le=10**12)

    @model_validator(mode="after")
    def _idle_timeout_requires_an_absolute_expiry(self) -> "AdminCreateApiKeyRequest":
        """See CreateApiKeyRequest's validator of the same name (me_api_keys.py) —
        same reasoning, here for an admin issuing on another user's behalf."""
        if self.idle_timeout_minutes is not None and not self.expires_in_days:
            raise ValueError(
                "idle_timeout_minutes requires an absolute expiry (expires_in_days)"
            )
        return self


class AdminChangeKeyBudgetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    budget_microusd: int = Field(ge=0, le=10**12)


class AdminKeyBudgetResponse(BaseModel):
    key_id: str
    budget_microusd: int
    budget_used_microusd: int


# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------
def _list_position(row: dict) -> tuple[str, str, str]:
    """Where a key stands in the listing of every key: creation time, masked id, owner.
    Never the hash: the cursor travels in a URL."""
    return (str(row.get("created_at") or ""), str(row.get("key_id") or ""),
            str(row.get("user_id") or ""))


def _encode_cursor(row: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(_list_position(row)).encode()).decode()


def _decode_cursor(cursor: Optional[str]) -> Optional[tuple[str, str, str]]:
    if not cursor:
        return None
    try:
        after = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except ValueError:
        after = None
    if not (isinstance(after, list) and len(after) == 3
            and all(isinstance(part, str) for part in after)):
        raise HTTPException(status_code=400, detail="invalid cursor")
    return (after[0], after[1], after[2])


def _target_user_roles(user_id: str) -> list[str]:
    users_repo = UsersRepository()
    rec = users_repo.get_by_user_id(user_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"user not found: {user_id}")
    roles_raw = rec.get("roles") or []
    if isinstance(roles_raw, str):
        return [roles_raw]
    return [str(r) for r in roles_raw]


def _resolve_scopes_for(roles: list[str], requested: Optional[list[str]]) -> list[str]:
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
        if not has_permission(roles, scope):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"scope {scope!r} is not within target user's roles "
                    f"({', '.join(roles)})"
                ),
            )
    return final


def _resolve_expires_at(expires_in_days: Optional[int]) -> Optional[str]:
    if expires_in_days is None or expires_in_days == 0:
        return None
    return (datetime.now(timezone.utc) + timedelta(days=expires_in_days)).isoformat()


# ---------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------
@router.get("/api-keys", response_model=AdminApiKeysListResponse)
def list_all_api_keys(
    cursor: Annotated[Optional[str], Query(max_length=1024)] = None,
    limit: int = Query(50, ge=1, le=100),
    include_revoked: bool = False,
    _admin: AuthenticatedUser = Depends(require_permission("apikeys:read")),
) -> AdminApiKeysListResponse:
    after = _decode_cursor(cursor)
    # Every page reads the whole table and holds one page of it: the table has no
    # order of its own that a cursor could name without the hash.
    rows = heapq.nlargest(limit + 1, (
        row for row in ApiKeysRepository().iter_all()
        if (include_revoked or not row.get("revoked_at"))
        and (after is None or _list_position(row) < after)), key=_list_position)
    return AdminApiKeysListResponse(
        keys=[ApiKeySummary(**api_key_to_public_dict(it)) for it in rows[:limit]],
        next_cursor=_encode_cursor(rows[limit - 1]) if len(rows) > limit else None,
    )


@router.get("/users/{user_id}/api-keys", response_model=list[ApiKeySummary])
def list_user_api_keys(
    user_id: str,
    response: Response,
    include_revoked: bool = False,
    limit: Annotated[int, Query(ge=1, le=KEY_PAGE_MAX)] = KEY_PAGE_DEFAULT,
    cursor: Annotated[Optional[str], Query(max_length=512)] = None,
    _admin: AuthenticatedUser = Depends(require_permission("apikeys:read")),
) -> list[ApiKeySummary]:
    # Verify target user exists (unified 404 on miss).
    _target_user_roles(user_id)
    repo = ApiKeysRepository()
    page = KeyPage(limit=limit, cursor=cursor, include_revoked=include_revoked)
    for row in page.rows_of(repo, user_id):
        if not page.offer(row):
            break  # the rest of the user's keys are not read
    items, next_cursor = page.result()
    # The body stays a bare list for existing clients; the cursor is a header.
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    return [ApiKeySummary(**api_key_to_public_dict(it)) for it in items]


@router.post(
    "/users/{user_id}/api-keys",
    response_model=CreateApiKeyResponse,
    status_code=201,
)
def create_api_key_on_behalf(
    user_id: str,
    body: AdminCreateApiKeyRequest,
    actor: AuthenticatedUser = Depends(require_permission("apikeys:create")),
) -> CreateApiKeyResponse:
    # Disallow issuing keys via an API key to prevent privilege escalation.
    if actor.auth_kind == "api_key":
        raise HTTPException(
            status_code=403,
            detail="API keys cannot issue keys on behalf of users. Use Cognito login.",
        )

    target_roles = _target_user_roles(user_id)
    scopes = _resolve_scopes_for(target_roles, body.scopes)
    expires_at = _resolve_expires_at(body.expires_in_days)

    # #351: same gate as `create_my_api_key`'s self-service equivalent --
    # a key issued ABLE to derive children must ALSO be issued holding
    # `apikeys:derive-self` among its own resolved scopes, never a free
    # capability granted just by setting a depth number. The Field bound
    # on `derivations_remaining` is only the outer sanity ceiling; the
    # real, operator-tunable one is `max_derivation_depth()`.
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

    entries = _resolve_entries(body.entries, None)
    repo = ApiKeysRepository()
    try:
        item, plaintext = repo.create(
            user_id=user_id,
            name=body.name,
            scopes=scopes,
            expires_at=expires_at,
            created_by=actor.user_id,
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
        actor_id=actor.user_id,
        actor_email=actor.email,
        target_id=item["key_id"],
        target_type="api_key",
        details={
            "name": body.name,
            "scopes": scopes,
            "expires_at": expires_at,
            "idle_timeout_minutes": body.idle_timeout_minutes,
            "on_behalf_of": user_id,
            "derivations_remaining": body.derivations_remaining,
            "budget_microusd": body.budget_microusd,
        },
    )
    return CreateApiKeyResponse(
        entries=entries,
        key_id=item["key_id"],
        plaintext_key=plaintext,
        name=item.get("name") or "",
        scopes=scopes,
        expires_at=expires_at,
        created_at=item["created_at"],
        budget_microusd=body.budget_microusd,
    )


@router.patch(
    "/api-keys/by-key-id/{key_id:path}", response_model=AdminKeyBudgetResponse
)
def change_api_key_budget(
    key_id: str,
    body: AdminChangeKeyBudgetRequest,
    actor: AuthenticatedUser = Depends(require_permission("apikeys:create")),
) -> AdminKeyBudgetResponse:
    """Raise or lower a capped key's cap (#347). Rotations and replacements of the
    key share the figure, and keys derived from it draw on it.

    An uncapped key is refused: keys already derived from it would not be under a
    cap added now."""
    if actor.auth_kind == "api_key":
        raise HTTPException(
            status_code=403,
            detail="API keys cannot change a key's budget. Use Cognito login.",
        )
    item = ApiKeysRepository().find_any_by_key_id(key_id)
    if not item or item.get("revoked_at"):
        raise HTTPException(status_code=404, detail="api key not found")
    if not item.get("budget_id"):
        raise HTTPException(
            status_code=409,
            detail="this key has no cap; issue a new key with budget_microusd",
        )
    try:
        changed = key_budget.set_limit(str(item["budget_id"]), body.budget_microusd)
    except key_budget.KeyBudgetBusy:
        raise HTTPException(
            status_code=503, detail="this key's cap is busy; try again",
            headers={"Retry-After": "1"})
    if changed is None:
        raise HTTPException(status_code=409, detail="this key's cap has expired")
    previous, used = changed
    log_audit_event(
        event="api_key_budget_changed",
        actor_id=actor.user_id,
        actor_email=actor.email,
        target_id=item.get("key_id") or "(unknown)",
        target_type="api_key",
        before={"budget_microusd": previous},
        after={"budget_microusd": body.budget_microusd},
        details={"owner_user_id": item.get("user_id")},
    )
    return AdminKeyBudgetResponse(
        key_id=str(item.get("key_id") or ""),
        budget_microusd=body.budget_microusd,
        budget_used_microusd=used,
    )


@router.delete("/api-keys/by-key-id/{key_id:path}")
def revoke_any_api_key_by_key_id(
    key_id: str,
    actor: AuthenticatedUser = Depends(require_permission("apikeys:revoke")),
) -> Response:
    """Admin revoke-any-key using the masked `key_id`.

    P0-2' (2026-04 security review): the old path accepted the full
    SHA-256 `key_hash` in the URL, which persisted it in CloudFront /
    ALB access logs and made the endpoint itself a revoke oracle for
    anyone with log-read access. The short `sk-stratoclave-xxxx...yyyy`
    `key_id` is already shown in every admin listing, so using it as
    the identifier here does not trade away anything new while removing
    a long-lived enumeration surface.
    """
    repo = ApiKeysRepository()
    item = repo.find_any_by_key_id(key_id)
    if not item or item.get("revoked_at"):
        raise HTTPException(status_code=404, detail="api key not found")
    key_hash = str(item.get("key_hash") or "")
    if not key_hash:
        raise HTTPException(status_code=404, detail="api key not found")
    try:
        repo.revoke(key_hash, actor_user_id=actor.user_id)
    except ApiKeyNotFoundError:
        raise HTTPException(status_code=404, detail="api key not found")
    log_audit_event(
        event="api_key_revoked",
        actor_id=actor.user_id,
        actor_email=actor.email,
        target_id=item.get("key_id") or "(unknown)",
        target_type="api_key",
        details={"owner_user_id": item.get("user_id"), "by_admin": True},
    )
    return Response(status_code=204)


@router.delete(
    "/api-keys/{key_hash}",
    deprecated=True,
    include_in_schema=False,
)
def revoke_any_api_key_legacy(
    key_hash: str,  # noqa: ARG001
    _actor: AuthenticatedUser = Depends(require_permission("apikeys:revoke")),
) -> Response:
    """REMOVED. Use `DELETE /api/mvp/admin/api-keys/by-key-id/{key_id}`.

    P0-2' (2026-04 security review): this path exposed the SHA-256
    `key_hash` in the URL, which (a) left it in every CloudFront / ALB
    access log and (b) turned the endpoint into a revoke oracle for any
    principal with log-read access. Rather than patch it, we return
    410 Gone for every caller and keep the handler only to avoid a
    silent 405 for stale scripts. Clients already migrated to the
    `by-key-id` path above.
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "This endpoint has been removed. Use "
            "`DELETE /api/mvp/admin/api-keys/by-key-id/{key_id}` instead."
        ),
    )
