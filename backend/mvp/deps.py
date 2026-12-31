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
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Optional

if TYPE_CHECKING:
    from .observability.context import RequestContext

import boto3
import jwt as pyjwt
from botocore.exceptions import ClientError
from fastapi import Depends, Header, HTTPException, Request, Response, status
from jwt import PyJWKClient
from jwt.exceptions import PyJWTError

from core.forwarded_port import authenticating, current_entry
from dynamo import (
    ApiKeysRepository,
    AncestorChainCheckUnavailable,
    IdleTimeoutCheckUnavailable,
    REUSE_LEEWAY_SECONDS,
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
    # The key's lineage-wide absolute ceiling (Decision A, 2026-12-22),
    # loaded the same way `key_expires_at` is -- `None` on the JWT path or
    # for a legacy row with neither this nor a rotate() to backfill it
    # from. Used only to drive the expiry-warning header/audit event in
    # `get_current_user()`; never returned verbatim anywhere else.
    key_not_after: Optional[str] = None
    # #424: the models this key is limited to (registry spellings), already
    # intersected over its ancestor chain. `None` means not limited (and is
    # the only value on the JWT path); an empty list allows nothing.
    key_models: Optional[list[str]] = None
    # #487: the entries this key may be used on, over its chain; None = all.
    key_entries: Optional[list[str]] = None
    # #347: the dollar counters the key draws on: its own and its ancestors'.
    key_budget_ids: list[str] = field(default_factory=list)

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
    human_client_id = os.getenv("OIDC_AUDIENCE") or os.getenv("COGNITO_CLIENT_ID")
    # #345 item 3: an access token minted through `mvp/sso_exchange.py`'s
    # machine-client path (`COGNITO_MACHINE_CLIENT_ID`) carries THAT
    # client's id in its `client_id` claim, never the human one -- so
    # the allowlist below is a set of two, not a single value, or every
    # call this backend itself makes after a successful SSO exchange
    # would 401 here (caught by review, confirmed against
    # `iac/bin/iac.ts`'s `OIDC_AUDIENCE: cognitoStack.clientId`, which
    # this PR deliberately leaves unchanged -- the fix belongs here,
    # not in the IaC default).
    machine_client_id = os.getenv("COGNITO_MACHINE_CLIENT_ID")
    allowed_client_ids = {c for c in (human_client_id, machine_client_id) if c}
    if not issuer or not allowed_client_ids:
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
    if token_client_id not in allowed_client_ids:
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
def _kill_lineage(repo: ApiKeysRepository, item: dict, *, reason: str) -> None:
    """Shared containment action for genuine reuse (Decision B,
    2026-12-22): revoke the lineage's live tip AND any live PENDING
    candidate -- a kill that only closed the tip would leave an
    in-flight, unconfirmed rotation (an attacker's own, or anyone else's)
    still promotable moments later. Best-effort and exception-swallowing,
    same as the block this factors out of: the presented key is already
    known-dead regardless of whether this side effect succeeds, so auth
    refuses either way; an unexpected DynamoDB error here must not turn an
    otherwise-correct 401 into an uncaught 500.
    """
    try:
        from .authz import log_audit_event  # local: authz imports deps

        lineage_id = item.get("lineage_id")
        head_revoked = repo.revoke_lineage_head(
            lineage_id, actor_user_id=str(item.get("user_id") or "")
        )
        pending_revoked = repo.revoke_lineage_pending(lineage_id)
        if head_revoked or pending_revoked:
            head_item = repo.get_by_hash(head_revoked) if head_revoked else None
            # Round-3 Fable finding ("audit: raw hashes"): `target_id` must
            # be the masked `key_id`, matching every other audit event in
            # this file -- the raw `key_hash` is exactly the long-lived
            # enumeration material `find_any_by_key_id`'s own docstring
            # (C-D sweep) already treats as something that must not
            # accumulate in logs. `or head_revoked` is defensive only, for
            # the practically-unreachable case where the row vanished
            # between the revoke and this read.
            revoked_key_id = (head_item or {}).get("key_id") or head_revoked or ""
            log_audit_event(
                event="api_key_reuse_detected",
                # Round-2 fix: this is a system-triggered containment
                # action, not something the victim did -- logging it under
                # the victim's own actor_id made an attacker-triggered
                # chain-kill look like a self-revoke in the audit trail.
                actor_id="system:reuse-detection",
                actor_email="",
                target_id=revoked_key_id,
                target_type="api_key",
                details={
                    "victim_user_id": str(item.get("user_id") or ""),
                    "lineage_id": lineage_id,
                    "presented_key_id": item.get("key_id"),
                    "presented_key_state": item.get("state"),
                    "reason": reason,
                    # Lets an investigator tell "revoked 200ms ago by the
                    # legitimate holder's own rotation (a race)" from
                    # "revoked three weeks ago (a real leak sat unused)".
                    "presented_key_revoked_at": item.get("revoked_at"),
                    "revoked_key_id": revoked_key_id,
                    "pending_also_revoked": bool(pending_revoked),
                },
            )
    except Exception:
        _log.exception("api_key_reuse_detection_failed")


def _parent_still_tip(repo: ApiKeysRepository, item: dict) -> bool:
    """Decision B (2026-12-22): is the parent (`rotated_from`) of this
    SUPERSEDED-or-abandoned PENDING candidate still the lineage's current
    ACTIVE tip? If so, nothing has actually moved since this candidate
    died (or was abandoned) -- a benign retry race, not reuse. Shared by
    both call sites that need this exact question answered: a presented
    key already marked `state == "superseded"` (set by
    `revoke_lineage_pending()` during a reuse containment), and a
    presented PENDING key that turns out to have been silently abandoned
    by a newer rotation or to have outlived its own confirmation window
    without ever having been marked anything (see `_authenticate_api_key`
    below) -- both reduce to the identical question."""
    lineage_id = item.get("lineage_id")
    parent_hash = item.get("rotated_from")
    if not (lineage_id and parent_hash):
        return False
    pointer = repo.get_lineage_pointer(lineage_id)
    return bool(pointer) and pointer.get("current_key_hash") == parent_hash


def _effective_entries(rows: list[dict]) -> Optional[list[str]]:
    """The entries every row of a key's chain allows; None where none names any."""
    limits = [set(map(str, row["entries"])) for row in rows if row.get("entries") is not None]
    return sorted(set.intersection(*limits)) if limits else None


def _authenticate_api_key(plain_key: str) -> AuthenticatedUser:
    """Validate a `sk-stratoclave-*` plaintext key and return the owner's AuthenticatedUser.

    Validation checks:
      - key_hash exists in the DB
      - revoked_at is None, OR the Decision B state machine below says
        this presentation is a benign retry race rather than dead
      - expires_at is unset or in the future
      - owner exists in the Users table
    On success:
      - if the key is a PENDING candidate, this is its first successful
        authentication -- `ApiKeysRepository.promote_pending()` cuts it
        over to the ACTIVE tip (Decision B)
      - updates last_used_at on a best-effort basis
    """
    repo = ApiKeysRepository()
    key_hash = hash_api_key(plain_key)
    # Consistent: revocation is decided from this row and its lineage, and a
    # lagging replica can make a just-promoted key look abandoned.
    item = repo.get_by_hash(key_hash, consistent=True)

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
        # Decision B (coordinator + Fable 5.2, 2026-12-22): a dead key can
        # be dead for three different reasons, and only one of them is a
        # free pass. The ambiguity round 2's single kill-everything
        # behaviour already had (see `ApiKeysRepository.rotate()`'s
        # docstring) still applies within each branch below -- "my own
        # retry raced my own earlier action" and "someone else now holds a
        # copy that has moved on" look identical at this point; this code
        # only narrows WHICH actions count as "moved on" at all.
        state = item.get("state")
        lineage_id = item.get("lineage_id")

        if state == "rotated":
            # This key WAS the ACTIVE tip; a PENDING successor was
            # promoted over it. `revoked_at` doubles as the promotion
            # timestamp (`promote_pending()` sets both together) -- within
            # `REUSE_LEEWAY_SECONDS` of that instant, a presentation is
            # the legitimate holder's own in-flight request sent before it
            # learned to switch, not reuse: 401, a light audit trail, no
            # kill. Past the leeway, it is reuse.
            within_leeway = False
            promoted_at = item.get("revoked_at")
            if promoted_at:
                try:
                    age = (
                        datetime.now(timezone.utc)
                        - datetime.fromisoformat(str(promoted_at))
                    ).total_seconds()
                    time_ok = 0 <= age <= REUSE_LEEWAY_SECONDS
                except (TypeError, ValueError):
                    time_ok = False
                # Time alone is not enough: `revoked_at` is stamped ONCE,
                # the moment THIS key was first superseded, and never
                # touched again -- a key that was superseded 15 rotations
                # ago still reads as "promoted a moment ago" if the whole
                # chain happened to run fast (a raw repo-level rotate()
                # loop with no rate limit in between, exactly what an
                # attacker racing ahead of the legitimate holder would
                # produce). The leeway is only for "my own in-flight
                # request raced my own single switch" -- that is true
                # only while nothing has moved PAST the one successor
                # that superseded this exact key, i.e. the lineage's live
                # tip must still be that immediate successor.
                if time_ok:
                    pointer = repo.get_lineage_pointer(lineage_id)
                    tip_hash = (pointer or {}).get("current_key_hash")
                    tip_item = (
                        repo.get_by_hash(tip_hash, consistent=True) if tip_hash else None
                    )
                    within_leeway = bool(tip_item) and tip_item.get(
                        "rotated_from"
                    ) == item.get("key_hash")
            if within_leeway:
                try:
                    from .authz import log_audit_event

                    log_audit_event(
                        event="api_key_reuse_within_leeway",
                        actor_id="system:reuse-detection",
                        actor_email="",
                        target_id=item.get("key_id") or "",
                        target_type="api_key",
                        details={
                            "victim_user_id": str(item.get("user_id") or ""),
                            "lineage_id": lineage_id,
                        },
                    )
                except Exception:
                    _log.exception("api_key_reuse_detection_failed")
                raise _reject("rotated_recent")
            _kill_lineage(repo, item, reason="rotated_key_reused_past_leeway")
            raise _reject("revoked")
        if state == "superseded":
            # A PENDING candidate that was either replaced by a newer
            # rotation or timed out before ever being confirmed. Benign
            # (401, no kill) exactly while its own parent is still the
            # lineage's tip -- that is a retry race, nothing has moved.
            # Reuse once the tip has moved on, because something else was
            # also rotating.
            if _parent_still_tip(repo, item):
                raise _reject("superseded_retry")
            _kill_lineage(repo, item, reason="superseded_key_reused_after_tip_moved")
            raise _reject("revoked")
        # Legacy shape (a row predating Decision B) or a plain manual
        # revoke (admin revoke, user self-revoke, revoke_all_for_user) --
        # unchanged from round 2: any presentation of an already-revoked
        # key with no Decision-B state to narrow it is treated as reuse.
        _kill_lineage(repo, item, reason="revoked_key_reused")
        raise _reject("revoked")
    expires_at = item.get("expires_at")
    if expires_at:
        now_iso = datetime.now(timezone.utc).isoformat()
        if expires_at <= now_iso:
            raise _reject("expired")

    # #351 (CONTRACTS.md C6.17): the ancestor-chain check -- lazy, re-run on
    # EVERY request, the exact standing idiom C6.4 already states for every
    # other revocation-shaped guarantee in this module. A key not itself
    # derived (the overwhelming common case) carries an empty/absent
    # `ancestor_hashes`, so this is a single `bool([])` test and NO
    # DynamoDB call beyond the one `get_by_hash` already made above.
    #
    # A derived key's `ancestor_hashes` is root-first: parent, grandparent,
    # ... Revoking ANY of them must kill every descendant on its NEXT
    # request (invariant 4 of #351) -- one `BatchGetItem`
    # (`get_many_by_hash`) reads the whole chain at once rather than
    # walking it hop by hop, bounded only by how many hops are actually
    # stored on THIS item, never by the CURRENT value of
    # `max_derivation_depth()` (lowering that constant after depth-3 keys
    # already exist must not shorten the walk below a revoked root).
    ancestor_hashes_raw = item.get("ancestor_hashes") or []
    ancestor_hashes = [str(h) for h in ancestor_hashes_raw if h]
    ancestor_items: dict[str, dict] = {}
    if ancestor_hashes:
        try:
            ancestor_items = repo.get_many_by_hash(ancestor_hashes, consistent=True)
        except AncestorChainCheckUnavailable as e:
            # Review finding (#351): a throttled `BatchGetItem` must not
            # read as "ancestor missing, therefore revoked" -- the exact
            # shape `IdleTimeoutCheckUnavailable` already names for a
            # conditional write with no definitive answer. 503, never the
            # opaque 401, which would falsely claim the chain was checked.
            _log.warning(
                "api_key_ancestor_chain_check_unavailable", extra={"error": str(e)}
            )
            raise HTTPException(
                status_code=503, detail="Could not verify API key, retry"
            ) from e
        now_iso = datetime.now(timezone.utc).isoformat()
        for ancestor_hash in ancestor_hashes:
            ancestor_item = ancestor_items.get(ancestor_hash)
            if ancestor_item is None:
                # A hard-deleted or TTL'd ancestor row counts as revoked,
                # NEVER as "no parent so skip" (#351 item 6).
                raise _reject("ancestor_missing")
            if ancestor_item.get("revoked_at"):
                raise _reject("ancestor_revoked")
            ancestor_expires_at = ancestor_item.get("expires_at")
            if ancestor_expires_at and ancestor_expires_at <= now_iso:
                raise _reject("ancestor_expired")

    # #487: a key limited to some entries, itself or by an ancestor. Checked
    # once the chain has proved valid and before anything below writes (idle
    # state, promotion, last_used_at): a leaked copy tried from outside must not
    # keep the key alive. `entry` None matches no limit.
    key_entries = _effective_entries([item] + [ancestor_items[h] for h in ancestor_hashes])
    entry = current_entry()
    if key_entries is not None and entry not in key_entries:
        _log.warning("api_key_entry_refused", extra={"entry": entry or "unknown"})
        try:
            from .authz import log_audit_event

            log_audit_event(
                event="api_key_entry_refused",
                actor_id="system:entry-check",
                actor_email="",
                target_id=item.get("key_id") or "",
                target_type="api_key",
                details={"victim_user_id": str(item.get("user_id") or ""), "entry": entry or "unknown"},
            )
        except Exception:
            _log.exception("api_key_entry_audit_failed")
        raise HTTPException(status_code=403, detail="This API key may not be used on this entry")

    # Idle timeout (separate from the absolute expires_at above): rejects a key
    # that has gone unused for longer than idle_timeout_minutes, even though its
    # absolute expiry is still far off. Opt-in via idle_timeout_minutes on the
    # key record; a key without it takes the unchanged path below.
    #
    # Computed HERE -- before the PENDING block -- but NOT enforced yet for a
    # PENDING candidate: enforcing it immediately, ahead of that block's own
    # abandoned/reuse classification, would let an idle-but-abandoned
    # candidate exit via the opaque "idle_timeout" 401 before reuse detection
    # ever ran, silently swallowing a kill #349 intends. Enforcing it only
    # AFTER promote_pending() would be worse: the review round that found
    # this (2026-12-22) traced a request where `idle_timeout_minutes` was
    # shorter than `PENDING_WINDOW_MINUTES` (60) -- the candidate's own idle
    # clock runs from its `created_at` (mint time), since a PENDING row is
    # never used before this, its first presentation, so its *effective*
    # confirmation window is `min(60, idle_timeout_minutes)` minutes, not the
    # full 60. A candidate presented for the first time just past that
    # shorter window would otherwise get PROMOTED (killing the old tip, which
    # may have been in active use the whole time) and only THEN rejected as
    # idle on the very same request -- destroying the one live credential
    # Decision B's whole confirm-on-first-use design exists to never destroy.
    # So: classify reuse/abandonment first (below), reject idle next, and
    # only call promote_pending() last -- for both the PENDING and the
    # already-ACTIVE path.
    idle_timeout_minutes = item.get("idle_timeout_minutes")
    idle_deadline_iso: Optional[str] = None
    is_idle = False
    if idle_timeout_minutes is not None:
        # `is not None`, not truthiness: a stored 0 (which `create()` and the
        # request models both refuse to mint, but a future direct write
        # could still produce) must fail closed — a 0-minute idle timeout
        # rejecting immediately — rather than be silently read as "disabled".
        idle_timeout_minutes = int(idle_timeout_minutes)  # Decimal-safe (DynamoDB numeric)
        idle_deadline_iso = (
            datetime.now(timezone.utc) - timedelta(minutes=idle_timeout_minutes)
        ).isoformat()
        last_seen = item.get("last_used_at") or item.get("created_at")
        is_idle = bool(last_seen and last_seen <= idle_deadline_iso)

    if item.get("state") == "pending":
        # Decision B: either this is the PENDING candidate's first
        # successful authentication (every check above already passed),
        # or it is a candidate nobody ever confirmed that a NEWER rotation
        # has since abandoned, or whose own `PENDING_WINDOW_MINUTES`
        # window has elapsed -- `rotate()` never writes anything onto an
        # abandoned PENDING row itself (only the pointer's
        # `pending_key_hash` moves on), so this is the one place that
        # notices "this specific candidate is no longer the one anybody
        # is waiting on" and applies the SAME superseded rule
        # `_parent_still_tip` already gives a presented-and-revoked
        # SUPERSEDED key: benign (401, no kill) while its own parent is
        # still the tip -- a retry race, nothing has moved -- reuse once
        # the tip has moved on. Without this check, an abandoned or timed-
        # out PENDING secret would keep authenticating as itself forever
        # (it was never revoked), only ever silently failing to promote --
        # exactly the unbounded-pending residual Decision B's 60-minute
        # window was meant to close.
        lineage_id = item.get("lineage_id")
        pointer = repo.get_lineage_pointer(lineage_id) if lineage_id else None
        # Compared against "", not skipped when empty: once ANYTHING has
        # promoted this lineage (even a sibling candidate), the pointer's
        # `pending_key_hash` is REMOVED entirely (`promote_pending()`'s
        # transact item (3)) -- that is just as much "not the candidate
        # anybody is still waiting on" as the pointer naming a newer
        # sibling instead, so it must not be read as "no information,
        # assume still pending."
        pending_hash = str((pointer or {}).get("pending_key_hash") or "")
        pending_expires_at = (pointer or {}).get("pending_expires_at")
        now_iso = datetime.now(timezone.utc).isoformat()
        # A concurrent first use may have promoted this key since its row was
        # read; that makes it the tip, not abandoned.
        promoted = (pointer or {}).get("current_key_hash") == key_hash
        abandoned = pending_hash != key_hash and not promoted
        timed_out = bool(pending_expires_at) and str(pending_expires_at) <= now_iso
        if abandoned or timed_out:
            if _parent_still_tip(repo, item):
                raise _reject("superseded_retry")
            _kill_lineage(repo, item, reason="superseded_key_reused_after_tip_moved")
            raise _reject("revoked")
        # Idle timeout, enforced here -- AFTER the abandoned/reuse
        # classification above, so an idle-and-abandoned candidate still
        # gets the reuse-detection kill it would otherwise have silently
        # skipped, and BEFORE promote_pending() below, so an idle candidate
        # is never promoted at all (see the long comment where `is_idle` was
        # computed, above this block, for why promoting-then-rejecting would
        # destroy the lineage's only live credential).
        if is_idle:
            raise _reject("idle_timeout")
        # This is the PENDING candidate's first successful authentication
        # -- promote it to the ACTIVE tip now, before building the
        # response. Best-effort: a failed/raced promotion does not fail
        # THIS request -- the presented key was valid and unrevoked at
        # the top of this function regardless of whether the promotion
        # transaction itself won the race (see `promote_pending()`'s own
        # docstring for the benign reasons it can return None).
        try:
            repo.promote_pending(key_hash, lineage_id)
        except Exception:
            _log.exception("api_key_promote_pending_failed")
    elif is_idle:
        # Not a PENDING candidate (either a plain ACTIVE key, or a legacy
        # row with no `state` at all) -- nothing to classify first, so the
        # same rejection applies directly.
        raise _reject("idle_timeout")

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

    # Update last_used_at. For a key with no idle_timeout_minutes this is still
    # the original unconditional, best-effort touch on the same call pattern as
    # before (touch_last_used itself now also treats a transport-level fault as
    # "the touch didn't happen" rather than letting it propagate — a strictly
    # more forgiving failure mode, not a behaviour change this key type relies
    # on). For a
    # key that opted in, the touch and a re-check of revoked_at/expires_at (NOT
    # idleness — the read-time check above already settled that, and the
    # write-time one can only agree, see touch_last_used_checked) happen in
    # one atomic conditional write instead. A ConditionalCheckFailedException
    # there must never be treated as a reason to fall back (it IS the
    # rejection), while an unavailable check (both the write and its fallback
    # read failed) must answer neither "valid" nor "invalid" — raised here as
    # a 503 rather than folded into the opaque 401, which would otherwise
    # falsely claim the key was checked.
    if idle_timeout_minutes is not None:
        try:
            admitted = repo.touch_last_used_checked(
                key_hash, has_expiry=bool(expires_at), idle_deadline=idle_deadline_iso
            )
        except IdleTimeoutCheckUnavailable as e:
            _log.warning("api_key_idle_timeout_check_unavailable", extra={"error": str(e)})
            raise HTTPException(
                status_code=503, detail="Could not verify API key, retry"
            ) from e
        if not admitted:
            # Not an idle-specific race (last_used_at only advances, so the
            # read-time idle check above and this write-time one always agree
            # on idleness) — this is `revoked_at`/`expires_at` changing
            # between the read above and this write, narrowed only for a key
            # that opted into idle timeout. See touch_last_used_checked.
            raise _reject("revoked_or_expired_between_read_and_touch")
    else:
        repo.touch_last_used(key_hash)

    not_after = item.get("not_after")
    if not_after:
        _maybe_warn_expiry(repo, item, not_after)

    # #351 item 7 (CONTRACTS.md C6.17): effective authority is computed HERE,
    # at READ time, from the whole stored ancestor chain -- not trusted from
    # the mint-time subset check `mvp/me_api_keys.py::derive_my_api_key`
    # already ran once. For a key with a non-empty `ancestor_hashes`, what is
    # actually enforced for the REST of this request is the INTERSECTION of
    # this key's own stored `scopes` with every ancestor's own stored
    # `scopes`, and the MINIMUM `expires_at` across the whole chain -- never
    # just this key's own stored values. This is defence in depth against a
    # single bug in that mint-time check ever producing a permanently
    # over-scoped key: invariants 1 (expiry) and 3 (scope subset) of #351
    # then hold BY CONSTRUCTION on every request, the same way an AWS STS
    # session policy intersects with the role policy underneath it rather
    # than trusting a one-time check at AssumeRole time. A key with no
    # ancestors (the common case) takes neither branch below, so this is a
    # no-op loop over an empty list for every non-derived key.
    effective_scopes = scopes
    effective_expires_at = expires_at
    # #424: the model list is narrowed over the same chain as the scopes.
    from .eligibility import intersect_key_models

    key_models = intersect_key_models(
        [item.get("allowed_models")]
        + [ancestor_items[h].get("allowed_models") for h in ancestor_hashes]
    )
    # #347: every cap along the chain binds, and each is charged.
    key_budget_ids = [
        str(row["budget_id"])
        for row in [ancestor_items[h] for h in ancestor_hashes] + [item]
        if row.get("budget_id")
    ]
    if ancestor_hashes:
        scope_sets = [set(scopes)]
        expiry_candidates = [expires_at] if expires_at else []
        for ancestor_hash in ancestor_hashes:
            ancestor_item = ancestor_items[ancestor_hash]
            ancestor_scopes_raw = ancestor_item.get("scopes") or []
            scope_sets.append(
                {str(s) for s in ancestor_scopes_raw}
                if isinstance(ancestor_scopes_raw, list)
                else set()
            )
            ancestor_expires_at = ancestor_item.get("expires_at")
            if ancestor_expires_at:
                expiry_candidates.append(ancestor_expires_at)
        effective_scopes = sorted(set.intersection(*scope_sets))
        effective_expires_at = min(expiry_candidates) if expiry_candidates else None

    return AuthenticatedUser(
        user_id=owner_id,
        email=email,
        org_id=org_id,
        roles=roles,
        raw_claims={},
        auth_kind="api_key",
        key_scopes=effective_scopes,
        api_key_hash=key_hash,
        key_expires_at=effective_expires_at,
        key_not_after=not_after,
        key_models=key_models,
        key_budget_ids=key_budget_ids,
        key_entries=key_entries,
    )


_EXPIRY_WARNING_THRESHOLDS_DAYS = (30, 7)


def _maybe_warn_expiry(repo: ApiKeysRepository, item: dict, not_after: str) -> None:
    """Decision A (coordinator + Fable 5.2, 2026-12-22): emit an audit
    event the first time a key's lineage crosses 30, then 7, days out
    from its own `not_after`. Best-effort and exception-swallowing, same
    rationale as `_kill_lineage` -- this never gates auth success.

    Deduplicated so a high-traffic key does not log once per request: the
    lowest threshold already warned about is recorded on the KEY's own
    row (`expiry_warned_days`) via a conditional `update_item` that only
    succeeds the FIRST time a given threshold is crossed (or improves
    from 30 to 7); `get_current_user()` reads `AuthenticatedUser.
    key_not_after` on every call to set the response header regardless of
    whether this fires.
    """
    try:
        days_remaining = (
            datetime.fromisoformat(str(not_after)) - datetime.now(timezone.utc)
        ).days
    except (TypeError, ValueError):
        return
    # The TIGHTEST (smallest) threshold `days_remaining` qualifies for,
    # not the first one in tuple order -- at 5 days remaining, both 30
    # and 7 qualify, and picking 30 (first in `(30, 7)`) would re-record
    # the SAME threshold already warned about, so `mark_expiry_warned`'s
    # own "already warned at this or a tighter one" guard would then
    # silently swallow the tighter 7-day warning that should fire.
    qualifying = [t for t in _EXPIRY_WARNING_THRESHOLDS_DAYS if days_remaining <= t]
    if not qualifying:
        return
    threshold = min(qualifying)
    if not repo.mark_expiry_warned(item["key_hash"], threshold):
        return  # already warned at this threshold or a tighter one (or a write error)
    try:
        from .authz import log_audit_event

        log_audit_event(
            event="api_key_expiry_warning",
            actor_id="system:expiry-warning",
            actor_email="",
            target_id=item.get("key_id") or "",
            target_type="api_key",
            details={
                "owner_user_id": str(item.get("user_id") or ""),
                "lineage_id": item.get("lineage_id"),
                "not_after": not_after,
                "threshold_days": threshold,
            },
        )
    except Exception:
        _log.exception("api_key_expiry_warning_audit_failed")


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
    response: Response = None,  # injected by FastAPI; None only for a direct call
) -> AuthenticatedUser:
    """The authenticated caller, recorded on `request.state.rate_principal` so the
    rate limiter buckets this request by the verified user rather than by an
    address or a header the caller chose (`core.rate_limit._request_key`)."""
    with authenticating(request):
        user = _resolve_current_user(authorization, x_api_key)
    if request is not None:
        request.state.rate_principal = user.user_id
    if response is not None and user.auth_kind == "api_key" and user.key_not_after:
        # Decision A (2026-12-22): surface the SAME 30/7-day warning the
        # audit event in `_maybe_warn_expiry` fires, on every response, so
        # a holder that only reads headers (not audit logs) still gets
        # told. Informational only -- never blocks the request.
        try:
            days_remaining = (
                datetime.fromisoformat(str(user.key_not_after)) - datetime.now(timezone.utc)
            ).days
            threshold = next(
                (t for t in (7, 30) if days_remaining <= t), None
            )
            if threshold is not None:
                response.headers["X-StratoClave-Key-Not-After"] = str(user.key_not_after)
                response.headers["X-StratoClave-Key-Expiry-Warning-Days"] = str(threshold)
        except (TypeError, ValueError):
            pass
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
