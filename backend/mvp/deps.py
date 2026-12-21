"""FastAPI dependencies for MVP (Phase 2 v2.1 + Phase C).

Accepts a Bearer token and distinguishes between two auth types:
  - Starts with `sk-stratoclave-*` → long-lived API Key (Phase C)
  - Anything else → Cognito access_token (Phase 2)

Changes (v1 → v2.1):
- `cognito:groups` / `roles` claims are **completely ignored**.
- `token_use == "access"` is required; id_token returns 401.
- roles / email / org_id are sourced from the DynamoDB Users table (RBAC source of truth).
- If email is missing from the access_token, it is backfilled from the Users table;
  if still missing, fetched via `cognito-idp:AdminGetUser` and written to Users (idempotent).

Changes (v2.1 → Phase C):
- Added `auth_kind`, `key_scopes` and `key_expires_at` to `AuthenticatedUser`.
- Tokens with the `sk-stratoclave-*` prefix are SHA-256-hashed and looked up in the
  ApiKeys table. expires_at / revoked_at are validated; on success, AuthenticatedUser
  is built from the key owner's roles combined with the key's scopes, and carries the
  key's own `expires_at` so a holder of the key can be told when it expires (surfaced
  read-only via `GET /api/mvp/me/permissions`; nothing new is exposed about keys other
  than the one presented on the request).
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Optional

if TYPE_CHECKING:
    from .observability.context import RequestContext

import boto3
import jwt as pyjwt
from botocore.exceptions import ClientError
from fastapi import Depends, Header, HTTPException, Request, status
from jwt import PyJWKClient
from jwt.exceptions import PyJWTError

from dynamo import (
    ApiKeysRepository,
    UsersRepository,
    hash_api_key,
    is_api_key,
)


DEFAULT_ORG_ID = os.getenv("DEFAULT_ORG_ID", "default-org")


def validate_default_org_id() -> None:
    """Refuse to start when `DEFAULT_ORG_ID` cannot be carried in the correlation
    marker (C13.6). Its calls would still succeed, but without `sc_tenant`, so
    an unobserved charge for that tenant could not be attributed: reconciliation
    needs it, which is why this stops startup rather than logging. Runs before
    the seed writes the tenant row."""
    from .provider_outcome import _MARKER_VALUE_MAX, marker_value_ok

    if not marker_value_ok(DEFAULT_ORG_ID):
        raise RuntimeError(
            f"DEFAULT_ORG_ID={DEFAULT_ORG_ID!r} cannot be carried in the correlation "
            f"marker: use 1 to {_MARKER_VALUE_MAX} ASCII letters, digits and "
            "':_@$#=/+,.-' (inner spaces allowed, none leading or trailing).")

_log = logging.getLogger(__name__)


AuthKind = Literal["jwt", "api_key"]


@dataclass(frozen=True)
class AuthenticatedUser:
    """Authenticated user information sourced from the DynamoDB Users table."""

    user_id: str          # Cognito sub
    email: str
    org_id: str
    roles: list[str]      # From DynamoDB Users.roles; Cognito Groups are not used.
    raw_claims: dict[str, Any] = field(default_factory=dict)
    # Added in Phase C: auth type and API Key scopes.
    auth_kind: AuthKind = "jwt"
    key_scopes: Optional[list[str]] = None
    api_key_hash: Optional[str] = None
    # The key's own `expires_at` (ISO 8601), carried the same way `key_scopes`
    # is: loaded once in `_authenticate_api_key` and never re-read from
    # DynamoDB for the rest of the request. `None` means the key has no
    # expiry, not that the field is unknown — the API-key path above has
    # already resolved the item before this object is built. Unset (`None`)
    # on the JWT path, where there is no key to expire.
    key_expires_at: Optional[str] = None

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles

    @property
    def is_team_lead(self) -> bool:
        return "team_lead" in self.roles


def is_user_deleted(user_record: Optional[dict[str, Any]]) -> bool:
    """Predicate for X-1: has this user been soft-deleted?

    Returning ``True`` means the auth layer must reject any token
    for this user with 401 *and must not* attempt to backfill a row
    — otherwise the physically-gone user is resurrected as a
    fresh ``user`` under ``default-org``. Biased towards "not
    deleted" on any unexpected shape so a corrupt row cannot lock
    out every user.
    """
    if user_record is None:
        return False
    status = user_record.get("status")
    return isinstance(status, str) and status == "deleted"


def is_token_revoked(
    *,
    user_record: Optional[dict[str, Any]],
    token_iat: Optional[int],
) -> bool:
    """Predicate for C-C: is this access_token older than the last
    forced-logout watermark written by
    :py:meth:`UsersRepository.revoke_all_sessions`?

    The function is intentionally simple and biases towards "not
    revoked" on any unexpected shape (missing record, missing / malformed
    watermark, missing iat). The strict path lives in the route layer
    via ``get_current_user``: we want auth to keep working for users
    with no Users row yet (backfill flow), and a corrupt watermark
    must not turn every request into a 401.
    """
    if user_record is None:
        return False
    raw = user_record.get("token_revoked_after")
    if raw is None:
        return False
    try:
        watermark = int(raw)
    except (TypeError, ValueError):
        # Structural inconsistency: log and fall open.
        _log.warning("token_revoked_after_malformed", extra={"value": repr(raw)})
        return False
    if token_iat is None:
        # Defensive: Cognito always sets iat, but we do not want to
        # invent 0 and wipe every session on a spec change.
        return False
    return int(token_iat) < watermark


@lru_cache(maxsize=1)
def _jwks_client() -> PyJWKClient:
    issuer = os.getenv("OIDC_ISSUER_URL")
    if not issuer:
        raise HTTPException(
            status_code=500,
            detail="OIDC_ISSUER_URL is not configured on the server",
        )
    return PyJWKClient(issuer.rstrip("/") + "/.well-known/jwks.json", cache_keys=True)


def _decode_cognito_access_token(token: str) -> dict[str, Any]:
    """Accept only Cognito access_tokens (id_token is rejected).

    v2.1 §3.8, Security H1:
    - token_use="access" is required.
    - access_token has no aud claim, so the client_id claim is used for validation.
    """
    issuer = os.getenv("OIDC_ISSUER_URL")
    client_id = os.getenv("OIDC_AUDIENCE") or os.getenv("COGNITO_CLIENT_ID")
    if not issuer or not client_id:
        raise HTTPException(
            status_code=500,
            detail="OIDC_ISSUER_URL / OIDC_AUDIENCE must be configured",
        )

    try:
        signing_key = _jwks_client().get_signing_key_from_jwt(token).key
    except PyJWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid JWT: {e}")

    try:
        claims = pyjwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=issuer,
            options={"verify_aud": False},  # access_token has no aud claim; validated manually via client_id.
        )
    except PyJWTError as e:
        raise HTTPException(status_code=401, detail=f"JWT verification failed: {e}")

    # Cognito token_use claim is one of: access / id / refresh.
    token_use = claims.get("token_use")
    if token_use != "access":
        raise HTTPException(
            status_code=401,
            detail=f"Only access_token is accepted (got token_use={token_use!r})",
        )

    token_client_id = claims.get("client_id")
    if token_client_id != client_id:
        raise HTTPException(
            status_code=401,
            detail="JWT client_id does not match expected audience",
        )

    return claims


_cognito_idp_client: Optional[Any] = None


def _get_cognito_idp():
    global _cognito_idp_client
    if _cognito_idp_client is None:
        region = os.getenv("COGNITO_REGION") or os.getenv("AWS_REGION", "us-east-1")
        _cognito_idp_client = boto3.client("cognito-idp", region_name=region)
    return _cognito_idp_client


def _fetch_email_from_cognito(sub: str) -> Optional[str]:
    """Resolve an email from the sub extracted from an access_token (last resort when the Users table has no email)."""
    pool_id = os.getenv("COGNITO_USER_POOL_ID")
    if not pool_id:
        return None
    try:
        resp = _get_cognito_idp().admin_get_user(UserPoolId=pool_id, Username=sub)
    except ClientError as e:
        _log.warning(
            "cognito_admin_get_user_failed",
            extra={"sub": sub, "error": e.response.get("Error", {}).get("Code")},
        )
        return None
    for attr in resp.get("UserAttributes", []):
        if attr.get("Name") == "email":
            return attr.get("Value")
    return None


# ---------------------------------------------------------------
# API Key path (Phase C)
# ---------------------------------------------------------------
def _authenticate_api_key(plain_key: str) -> AuthenticatedUser:
    """Validate a `sk-stratoclave-*` plaintext key and return the owner's AuthenticatedUser.

    Validation checks:
      - key_hash exists in the DB
      - revoked_at is None
      - expires_at is unset or in the future
      - owner exists in the Users table
    On success, updates last_used_at on a best-effort basis.
    """
    repo = ApiKeysRepository()
    key_hash = hash_api_key(plain_key)
    item = repo.get_by_hash(key_hash)

    # A-04-authn: every API-key 401 path MUST surface the same opaque
    # message to the caller so an attacker cannot enumerate which
    # `sk-stratoclave-*` prefixes are unknown vs. revoked vs. expired.
    # The structured server-side log keeps the precise reason for ops.
    def _reject(reason: str) -> "HTTPException":
        _log.info("api_key_rejected", extra={"reason": reason})
        return HTTPException(status_code=401, detail="Invalid API key")

    if not item:
        raise _reject("not_found")
    if item.get("revoked_at"):
        # Reuse of an already-revoked secret (2026-12-22 security review,
        # #345 item 1 hardening, round-2 redesign): presenting a revoked
        # key could mean a legitimate holder's own retry raced an earlier
        # rotation of theirs, or that someone else now holds a copy of a
        # secret that has moved on -- the two look identical at this point
        # (see `ApiKeysRepository.rotate()`'s docstring on this
        # ambiguity). Either way, killing the live tip of this lineage is
        # the right response: a legitimate retrier needed the new secret
        # anyway, and a leak gets contained. `revoke_lineage_head()` is an
        # O(1) lookup against the lineage pointer `rotate()` maintains, and
        # replaces round 1's bounded (10-hop) `rotated_to` chase, which an
        # attacker rotating a stolen key more than 10 times could outrun.
        #
        # This whole block is best-effort: it runs on the hot auth path,
        # and an unexpected DynamoDB error here (throttling, a transient
        # fault) must not turn an otherwise-correct 401 into an uncaught
        # 500 -- the presented key is ALREADY known-revoked regardless of
        # whether this side effect succeeds, so auth still correctly
        # refuses either way.
        try:
            from .authz import log_audit_event  # local: authz imports deps

            lineage_id = item.get("lineage_id")
            head_revoked = repo.revoke_lineage_head(
                lineage_id, actor_user_id=str(item.get("user_id") or "")
            )
            if head_revoked:
                head_item = repo.get_by_hash(head_revoked)
                # Round-3 Fable finding ("audit: raw hashes"): `target_id`
                # must be the masked `key_id`, matching every other audit
                # event in this file -- the raw `key_hash` is exactly the
                # long-lived enumeration material `find_any_by_key_id`'s
                # own docstring (C-D sweep) already treats as something
                # that must not accumulate in logs. `or head_revoked` is
                # defensive only, for the practically-unreachable case
                # where the row vanished between the revoke and this read.
                revoked_key_id = (head_item or {}).get("key_id") or head_revoked
                log_audit_event(
                    event="api_key_reuse_detected",
                    # Round-2 fix: this is a system-triggered containment
                    # action, not something the victim did -- logging it
                    # under the victim's own actor_id made an
                    # attacker-triggered chain-kill look like a self-revoke
                    # in the audit trail.
                    actor_id="system:reuse-detection",
                    actor_email="",
                    target_id=revoked_key_id,
                    target_type="api_key",
                    details={
                        "victim_user_id": str(item.get("user_id") or ""),
                        "lineage_id": lineage_id,
                        "presented_key_id": item.get("key_id"),
                        # Lets an investigator tell "revoked 200ms ago by
                        # the legitimate holder's own rotation (a race)"
                        # from "revoked three weeks ago (a real leak sat
                        # unused)".
                        "presented_key_revoked_at": item.get("revoked_at"),
                        "revoked_key_id": revoked_key_id,
                    },
                )
        except Exception:
            _log.exception("api_key_reuse_detection_failed")
        raise _reject("revoked")
    expires_at = item.get("expires_at")
    if expires_at:
        now_iso = datetime.now(timezone.utc).isoformat()
        if expires_at <= now_iso:
            raise _reject("expired")

    owner_id = str(item.get("user_id") or "")
    scopes_raw = item.get("scopes") or []
    scopes = [str(s) for s in scopes_raw] if isinstance(scopes_raw, list) else []
    if not owner_id:
        raise _reject("missing_owner")

    users_repo = UsersRepository()
    user_rec = users_repo.get_by_user_id(owner_id)
    if not user_rec:
        raise _reject("owner_missing")

    # Z-1 (2026-04 third blind review): the tombstone + watermark
    # checks used to live only on the Cognito JWT path, so a
    # long-lived sk-stratoclave-* key outlived a ``mark_deleted`` on
    # its owner. A deleted admin's API key kept calling /v1/messages
    # for up to the key's own expires_at (often no expiry at all).
    # We now apply the same two checks here before trusting the key:
    #
    #   (a) is_user_deleted     → owner has a tombstone row → 401
    #   (b) key created before   → owner was force-signed-out after
    #       token_revoked_after    the key was minted → 401. This
    #                              catches tenant switch / demote
    #                              resets that should have invalidated
    #                              all credentials belonging to the
    #                              user, not just Cognito bearers.
    if is_user_deleted(user_rec):
        raise _reject("owner_tombstone")
    wm_raw = user_rec.get("token_revoked_after")
    created_raw = item.get("created_at")
    if wm_raw is not None and created_raw:
        try:
            watermark = int(wm_raw)
        except (TypeError, ValueError):
            watermark = None
        if watermark is not None:
            try:
                created_epoch = int(
                    datetime.fromisoformat(str(created_raw).replace("Z", "+00:00")).timestamp()
                )
            except (TypeError, ValueError):
                created_epoch = None
            if created_epoch is not None and created_epoch < watermark:
                raise _reject("predates_revocation_watermark")

    email = str(user_rec.get("email") or "")
    org_id = str(user_rec.get("org_id") or DEFAULT_ORG_ID)
    roles_raw = user_rec.get("roles") or []
    roles: list[str] = (
        [roles_raw] if isinstance(roles_raw, str) else [str(r) for r in roles_raw]
    )

    # Update last_used_at (failures are silently ignored).
    repo.touch_last_used(key_hash)

    return AuthenticatedUser(
        user_id=owner_id,
        email=email,
        org_id=org_id,
        roles=roles,
        raw_claims={},
        auth_kind="api_key",
        key_scopes=scopes,
        api_key_hash=key_hash,
        key_expires_at=expires_at,
    )


def cognito_auto_provision_enabled() -> bool:
    """Whether authenticating an unregistered Cognito subject registers it.

    Default OFF: registration is an operator act, not a side effect of a
    successful token verification. Symmetric with the SSO path, where
    `invite_only` is the default and auto-provisioning is an explicit
    per-account policy (`mvp/sso_gate.py`). Read per call so an operator can
    flip it without a rebuild, and named in DEPLOYMENT.md because it changes who
    can spend the default tenant's budget.
    """
    return os.getenv("STRATOCLAVE_COGNITO_AUTO_PROVISION", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ---------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------
def get_current_user(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="x-api-key"),
    request: Request = None,  # injected by FastAPI; None only for a direct call
) -> AuthenticatedUser:
    """The authenticated caller, recorded on `request.state.rate_principal` so the
    rate limiter buckets this request by the verified user rather than by an
    address or a header the caller chose (`core.rate_limit._request_key`)."""
    user = _resolve_current_user(authorization, x_api_key)
    if request is not None:
        request.state.rate_principal = user.user_id
    return user


def _resolve_current_user(
    authorization: Optional[str], x_api_key: Optional[str],
) -> AuthenticatedUser:
    """Accept `Authorization: Bearer <token>` or `x-api-key: <token>`.

    Tokens with a `sk-stratoclave-` prefix are treated as long-lived API Keys;
    all others are treated as Cognito access_tokens.
    """
    token: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(None, 1)[1].strip()
    elif x_api_key:
        token = x_api_key.strip()

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Phase C: API Key path
    if is_api_key(token):
        return _authenticate_api_key(token)

    # Phase 2: Cognito access_token path
    claims = _decode_cognito_access_token(token)
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(status_code=401, detail="JWT has no 'sub' claim")

    # ---- Resolve roles / email / org_id from DynamoDB Users as the source of truth. ----
    users_repo = UsersRepository()
    user_record = users_repo.get_by_user_id(sub)

    email: str = ""
    roles: list[str] = []
    org_id: str = DEFAULT_ORG_ID
    needs_backfill = False

    # X-1 (2026-04 critical-sweep follow-up): soft-delete tombstone.
    # If the row is marked deleted we refuse the token immediately.
    # Doing this BEFORE the backfill path is essential — otherwise
    # deps.py would happily rebuild the row as a fresh ``user`` and
    # resurrect the victim for up to one access_token lifetime.
    if is_user_deleted(user_record):
        raise HTTPException(
            status_code=401,
            detail="User has been deleted — authentication refused",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if user_record:
        email = str(user_record.get("email") or "")
        roles_raw = user_record.get("roles") or []
        if isinstance(roles_raw, str):
            roles = [roles_raw]
        else:
            roles = [str(r) for r in roles_raw]
        org_id = str(user_record.get("org_id") or DEFAULT_ORG_ID)
    elif cognito_auto_provision_enabled():
        # Explicit operator policy: authenticating an unregistered pool member
        # registers it into the default tenant with the `user` role. Off by
        # default — see `cognito_auto_provision_enabled`. The role is granted HERE,
        # on the branch the operator opted into, rather than by a later fill-in that
        # also caught rows nobody meant to grant anything to.
        roles = ["user"]
        needs_backfill = True
    else:
        # AUTHENTICATION IS NOT REGISTRATION. A valid token from the Cognito pool
        # proves the pool knows this subject; it does not say the operator granted
        # it a tenant or a budget. This branch used to synthesize `roles=["user"]`
        # and `org_id=DEFAULT_ORG_ID` and write the row, so any pool member — one
        # created for another purpose, or self-signed-up — could spend the default
        # tenant's dollar pool by calling an inference route once. The SSO path made
        # the opposite choice on purpose (invite-only by default, auto-provisioning
        # an explicit per-account policy); this is the same rule for the password
        # path. Registration happens through the admin API or an SSO invite.
        _log.info("cognito_identity_not_registered", extra={"sub": sub})
        raise HTTPException(
            status_code=403,
            detail=(
                "This identity is not registered with the gateway. Ask an "
                "administrator to create your user."
            ),
        )

    # C-C (2026-04 critical sweep): DB-owned session revocation.
    # Cognito's AdminUserGlobalSignOut only kills refresh tokens; the
    # already-issued access_token is live until exp. Whenever an admin
    # reassigns tenants / demotes / deletes a user, we stamp
    # ``token_revoked_after = now()`` on the Users row. Here we refuse
    # any JWT whose ``iat`` is earlier than that watermark so the
    # stale tab cannot keep acting with the new org_id / roles.
    try:
        token_iat_claim = claims.get("iat")
        token_iat = int(token_iat_claim) if token_iat_claim is not None else None
    except (TypeError, ValueError):
        token_iat = None
    if is_token_revoked(user_record=user_record, token_iat=token_iat):
        raise HTTPException(
            status_code=401,
            detail="Session has been revoked — please sign in again",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # If email is empty (access_token has no email claim — fix #1):
    # 1. Use the value from the Users table if available (already resolved above).
    # 2. Fetch from Cognito AdminGetUser and backfill into Users (idempotent).
    if not email:
        fetched = _fetch_email_from_cognito(sub)
        if fetched:
            email = fetched
            needs_backfill = True

    # A row carrying no roles is not a registration either. Filling it in with the
    # `user` role granted spending authority — `user` holds `messages:send` — as a
    # side effect of authenticating, which is the same defect as synthesizing the
    # whole row. Refuse; an operator grants the role explicitly.
    if not roles:
        _log.info("cognito_identity_has_no_roles", extra={"sub": sub})
        raise HTTPException(
            status_code=403,
            detail=(
                "This identity has no roles assigned. Ask an administrator to "
                "grant one."
            ),
        )

    if needs_backfill:
        try:
            users_repo.put_user(
                user_id=sub,
                email=email,
                auth_provider="cognito",
                auth_provider_user_id=sub,
                org_id=org_id,
                roles=roles,
            )
        except Exception as e:
            # Return the auth result even if the write fails; me.py will retry the backfill on the next request.
            _log.warning("users_backfill_failed", extra={"sub": sub, "error": str(e)})

    return AuthenticatedUser(
        user_id=sub,
        email=email,
        org_id=org_id,
        roles=roles,
        raw_claims=claims,
        auth_kind="jwt",
        key_scopes=None,
        api_key_hash=None,
    )


# ---------------------------------------------------------------
# Request-scoped correlation context (P0-12)
# ---------------------------------------------------------------
def get_request_context(
    request: Request,
    user: "AuthenticatedUser" = Depends(get_current_user),
) -> "RequestContext":
    """FastAPI dependency: build the request's correlation context.

    Mints the ``request_id``/``span_id`` at the edge (moved out of the handlers)
    and parses the optional ``x-sc-group-id`` / ``x-sc-workflow-run-id`` headers.
    ``tenant_id`` is taken from the authenticated principal, never a header, so
    correlation ids can never address another tenant's records. A malformed
    (present but out-of-grammar) header is a 400; absence is the compatible
    default and never errors.

    ``x-sc-task-tag`` is a different kind of header: it is resolved by
    ``mvp.task_tag.resolve``, which never raises, so a malformed tag never
    turns into a 400 here — it is recorded as dropped instead (see
    ``mvp.task_tag``).
    """
    from .observability.context import (
        HDR_GROUP_ID,
        HDR_SESSION_ID,
        HDR_WORKFLOW_RUN_ID,
        InvalidCorrelationHeader,
        build_request_context,
    )
    from .task_tag import HDR_TASK_TAG

    try:
        return build_request_context(
            tenant_id=user.org_id,
            group_id_header=request.headers.get(HDR_GROUP_ID),
            workflow_run_id_header=request.headers.get(HDR_WORKFLOW_RUN_ID),
            session_id_header=request.headers.get(HDR_SESSION_ID),
            task_tag_header=request.headers.get(HDR_TASK_TAG),
        )
    except InvalidCorrelationHeader as e:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_correlation_header", "message": str(e)},
        )


# ---------------------------------------------------------------
# VSR hard model pin (P0-15)
# ---------------------------------------------------------------
# Model-id grammar for the pin: the usual id characters plus '/' (bedrock ARNs)
# and ':' (versioned ids). Length-capped. Deliberately looser than the
# correlation grammar (a model id is not a DynamoDB key), but still bounded and
# newline-free so it can't be abused. Absent header -> no pin -> today's behavior.
_MODEL_PIN_GRAMMAR = re.compile(r"\A[A-Za-z0-9._:/-]{1,128}\Z")
HDR_MODEL_PIN = "x-sc-model-pin"


def extract_model_pin(request: Request) -> Optional[str]:
    """Return the VSR hard model pin from ``x-sc-model-pin``, or None if absent.

    Grammar-validated at the edge (malformed -> 400). Allowlist + servability
    enforcement happen downstream in reserve_credit_for_model (403 / 400) where
    the tenant config is in scope. See P0-15.

    NOTE (product decision, default A): ANY authenticated caller may pin, gated
    by the tenant allowlist. If chains are ever used as a hard COST-CONTROL
    mechanism (not just availability optimization), restrict this to a trusted
    principal instead — the adapter is otherwise unchanged.
    """
    raw = request.headers.get(HDR_MODEL_PIN)
    if raw is None:
        return None
    raw = raw.strip()
    if raw == "":
        return None
    if not _MODEL_PIN_GRAMMAR.match(raw):
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_request", "reason": "invalid_model_pin"},
        )
    return raw
