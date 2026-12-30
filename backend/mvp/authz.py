"""Phase 2 RBAC / Tenant authorization logic.

Follows design doc §3:
- DynamoDB Permissions table is the source of truth, seeded from permissions.json.
- Cognito Groups are not used; the `cognito:groups` claim is ignored.
- Wildcards match only on exact resource name (users:* covers users:create but not
  users-admin:create; resource names must not contain - or _).
- is_tenant_owner is the one tenant-ownership rule; the route gates built on it
  return a unified 404 (enumeration defense).
- High-risk admin operations emit structured audit JSON to CloudWatch.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from fastapi import Depends, HTTPException, Request

from dynamo import PermissionsRepository, TenantsRepository
from dynamo.usage_logs import hash_user_email

from .deps import AuthenticatedUser, get_current_user


# -----------------------------------------------------------------
# Permissions cache (TTL 10 seconds, minimizes consistency lag across ECS tasks)
# -----------------------------------------------------------------
_PERMS_CACHE: dict[str, tuple[list[str], float]] = {}
_PERMS_TTL = 10.0


def _get_permissions_for_role(role: str) -> list[str]:
    now = time.time()
    cached = _PERMS_CACHE.get(role)
    if cached and cached[1] > now:
        return cached[0]
    perms = PermissionsRepository().get(role) or []
    _PERMS_CACHE[role] = (perms, now + _PERMS_TTL)
    return perms


def _clear_permissions_cache() -> None:
    """Primarily for use in tests."""
    _PERMS_CACHE.clear()


def _split_resource(permission: str) -> str:
    """Extract the resource portion (everything before the first colon) of a permission string."""
    return permission.split(":", 1)[0]


# --- Read-breadth implication lattice (security-sensitive) ------------------
# A broader read permission grants the narrower ones on the SAME resource, so a
# caller who may read ALL usage can also read their OWN usage (previously
# denied — a `usage:read-all` key 403'd on `usage:read-self`).
#
# DIRECTION IS LOAD-BEARING: KEY = permission HELD; VALUES = the strictly
# narrower permissions it ALSO grants. A value must NEVER be broader than its
# key — a reversed edge here is privilege escalation (e.g. read-self ⇒ read-all).
# The set is transitively closed by hand (usage:read-all lists read-self
# directly) and proved exhaustively in tests/test_authz_lattice.py. Only the
# read breadth ladder — NO cross-action edges (update does NOT imply read).
_HELD_IMPLIES: dict[str, frozenset[str]] = {
    "tenants:read-all": frozenset({"tenants:read-own"}),
    "usage:read-all": frozenset({"usage:read-own-tenant", "usage:read-self"}),
    "usage:read-own-tenant": frozenset({"usage:read-self"}),
}
_EMPTY: frozenset[str] = frozenset()

# Per-resource breadth RANK (higher = broader). Encoding DIRECTION explicitly
# (not just edge shape) is what makes the import-time guard reject a *swapped*
# edge — e.g. replacing `read-all: {read-own}` with `read-own: {read-all}` — and
# any cycle, which a pairwise "is the reverse also present" check would miss.
# NOTE the shared rank 2: no resource today has BOTH `read-own-tenant` and
# `read-own`, so the tie never blocks a real edge. If one ever gains both
# (tenant-wide is broader than own), split the ranks — until then the guard
# would fail LOUDLY at import (fail-closed) on such an edge, which is safe.
_BREADTH_RANK: dict[str, int] = {
    "read-all": 3,
    "read-own-tenant": 2,
    "read-own": 2,
    "read-self": 1,
}


def _action(permission: str) -> str:
    return permission.split(":", 1)[1] if ":" in permission else permission


# Import-time guards. Use `raise` (NOT `assert`, which `python -O` strips) so
# these run in optimized deployments too: every edge must stay within one
# resource, never target a wildcard or itself, and — the security property —
# only ever point to a STRICTLY NARROWER permission (lower breadth rank).
for _held, _implied in _HELD_IMPLIES.items():
    for _n in _implied:
        if _split_resource(_n) != _split_resource(_held):
            raise ValueError(f"cross-resource implication edge: {_held} -> {_n}")
        if _n.endswith(":*") or _n == _held:
            raise ValueError(f"illegal implication edge (wildcard/self): {_held} -> {_n}")
        _hr = _BREADTH_RANK.get(_action(_held))
        _nr = _BREADTH_RANK.get(_action(_n))
        if _hr is None or _nr is None:
            raise ValueError(f"implication edge over unranked action: {_held} -> {_n}")
        if _nr >= _hr:
            raise ValueError(
                f"broadening/level implication edge (rank {_hr} -> {_nr}): {_held} -> {_n}"
            )


def _grants(held: str, requested: str) -> bool:
    """True iff holding permission `held` satisfies `requested`. The single
    match rule shared by role checks and key-scope checks so they can never
    diverge: exact match, same-resource `:*` wildcard, or a read-breadth
    implication edge. Unknown/typo'd `held` falls through to exact-match only
    (fail-safe: never broadens)."""
    if held == requested:
        return True
    if held.endswith(":*") and _split_resource(held) == _split_resource(requested):
        return True
    return requested in _HELD_IMPLIES.get(held, _EMPTY)


def has_permission(roles: Iterable[str], permission: str) -> bool:
    """Return True if any of the given roles grants the specified permission.

    - Exact match, or a same-resource `:*` wildcard (e.g. `users:*` covers
      `users:create`/`users:read`, but not `users-admin:*`).
    - Read-breadth implication (e.g. `usage:read-all` grants `usage:read-self`).
    - Multiple roles are evaluated as a union.
    """
    return any(
        _grants(p, permission)
        for role in roles
        for p in _get_permissions_for_role(role)
    )


def _permission_matches(perms: Iterable[str], permission: str) -> bool:
    """Check a permission directly against a list of permission strings (no role
    resolution). Used for API Key scope checks; shares `_grants` with
    `has_permission` so scope semantics match role semantics exactly."""
    return any(_grants(p, permission) for p in perms)


# #424: all a key with a model allow list may do, whatever scopes it inherited.
# Anything that manages the deployment could be used to get round the list.
_MODEL_LIMITED_PERMISSIONS = frozenset({
    "messages:send", "responses:send", "usage:read-self", "apikeys:derive-self",
    "apikeys:read-self", "apikeys:revoke-self", "apikeys:refresh-self",
})

# All a key with an audience may do, whatever its scopes: read, and look after
# itself (derive and refresh keep the audience). A list of what is allowed, not of
# what spends, so that a scope added later is refused until it is listed here.
_AUDIENCED_PERMISSIONS = frozenset({
    "accounts:read", "apikeys:read", "apikeys:read-self", "billing:read",
    "entitlements:read", "limits:read-self", "models:discover", "tenants:read-all",
    "tenants:read-own",
    "usage:read-all", "usage:read-own-tenant", "usage:read-self", "users:read",
    "apikeys:derive-self", "apikeys:refresh-self", "apikeys:revoke-self",
})


def _key_grants(user: AuthenticatedUser, permission: str) -> bool:
    """Whether an API key itself carries `permission`. A missing scope list
    grants nothing."""
    # #347: a capped key likewise: it must not mint, or manage, its way past it.
    limited = user.key_models is not None or bool(user.key_budget_ids)
    if limited and permission not in _MODEL_LIMITED_PERMISSIONS:
        return False
    if user.key_audience is not None and permission not in _AUDIENCED_PERMISSIONS:
        return False
    return _permission_matches(user.key_scopes or [], permission)


def user_has_permission(user: AuthenticatedUser, permission: str) -> bool:
    """Evaluate a permission uniformly for both JWT (Cognito) and API Key (sk-stratoclave) auth.

    - JWT auth: returns True if user.roles grants the permission.
    - API Key auth: requires **both** user.roles and user.key_scopes to grant the permission
      (API Key scopes are effective only as a subset of the owner's role grants).
    """
    if user.auth_kind == "api_key":
        # An API key is ONLY ever a subset of its owner's roles. If the scope
        # list is missing (None) — a malformed record, a deserialize failure, or
        # a future code path that forgets to populate it — fail CLOSED rather
        # than fall through to the owner's full role grants. Treating None as an
        # empty scope set denies everything, the safe default for a bearer
        # credential whose capabilities we cannot determine. (Fable capability
        # audit: fail-open hardening)
        if not _key_grants(user, permission):
            return False
        # Also verify the owner's roles include the permission (AND semantics).
        return has_permission(user.roles, permission)
    return has_permission(user.roles, permission)


# The canonical concrete-scope universe (no wildcards): every scope a request
# can be gated on. This is the authoritative list — test_authz_lattice.py's
# `test_universe_is_complete` greps every require_permission literal in mvp/ and
# asserts it is a subset of this set, so a new gated endpoint that forgets to
# add its scope here fails CI. effective_permissions() projects onto this set.
ALL_SCOPES: tuple[str, ...] = (
    "accounts:create", "accounts:delete", "accounts:read", "accounts:update",
    "apikeys:create", "apikeys:create-self", "apikeys:read", "apikeys:read-self",
    "apikeys:revoke", "apikeys:revoke-self", "apikeys:refresh-self",
    # #351: narrow an ALREADY-HELD key into a child, deliberately NOT
    # bundled 1:1 with `apikeys:create-self` -- the two are different
    # authorities (mint fresh with whatever the role allows, versus narrow a
    # key you are already holding), and conflating them on rollout would
    # hand every `create-self` holder's EXISTING keys a new power on deploy.
    "apikeys:derive-self",
    "billing:read", "billing:write",
    # C17: the entitlement store's own authority, separate from `tenants:*`.
    # `entitlements:grant` creates/revokes a tenant's per-model-family grant;
    # `entitlements:read` only sees what a tenant may use. Split for the same
    # reason `limits:approve`/`limits:raise-self` are split below: seeing a
    # tenant's entitlements is not the authority to change them.
    "entitlements:grant", "entitlements:read",
    # Money-ceiling raises. Three scopes, and the split is the point rather than
    # granularity for its own sake: filing a raise is something every end user
    # does for their own tenant, deciding one is an authority, and deciding one
    # for a tenant you own is a DIFFERENT authority from deciding one for any
    # tenant. `limits:approve` is deployment-global at the write path -- which is
    # why the approval transaction also binds the tenant it read from the row --
    # and `limits:approve-own` is the form a team lead holds, paired with the
    # ownership check on its routes. There is no implication edge between them:
    # the ladder here is read breadth, and neither of these is a read.
    "limits:approve", "limits:approve-own", "limits:raise-self",
    # Seeing one's own remaining capacity, for a caller that files nothing.
    "limits:read-self",
    "messages:send", "responses:send",
    # Discovery's own authority, separate from `entitlements:*` above for the
    # same reason `entitlements:grant`/`entitlements:read` are split from each
    # other: `models:discover` only lets a caller SEE a discovered record, its
    # blockers and its evidence -- it grants no tenant anything and activates
    # nothing. `models:promote` is the authority to create a promotion
    # candidate and activate one, which is a DIFFERENT act from seeing what
    # discovery found, and is deliberately `admin`-only (see
    # `permissions.json`): promotion widens the public API surface -- a new
    # model becomes servable fleet-wide -- and that is not a team-lead act,
    # unlike `models:discover`, which team_lead also holds. Seeing is not the
    # authority to change.
    "models:discover", "models:promote",
    "tenants:create", "tenants:delete", "tenants:read-all", "tenants:read-own",
    # `tenants:update-own` is a WRITE on a tenant the actor owns, deliberately
    # separate from `tenants:update` (any tenant) and deliberately NOT a reuse of
    # `tenants:read-own`: a write gated on a read permission is a lie the
    # permission table tells every future reader of it. No implication edge —
    # the ladder is read-breadth only, and `tenants:*` already covers this for
    # an admin.
    "tenants:update", "tenants:update-own",
    "usage:read-all", "usage:read-own-tenant", "usage:read-self",
    "users:assign-tenant", "users:create", "users:delete", "users:read",
    "users:update", "users:update-own-tenant",
)


def effective_permissions(user: AuthenticatedUser) -> list[str]:
    """The complete, sorted list of concrete scopes `user` can actually exercise.

    Computed by projecting `user_has_permission` over ALL_SCOPES — it is BY
    CONSTRUCTION identical to what the request path enforces (same function,
    same AND-semantics for API keys, same lattice/wildcard expansion). This is
    the ONLY correct way to answer "what can this subject do"; re-deriving it
    from roles/scopes independently would drift from enforcement. The result is
    a projection onto the known-scope universe (wildcards a role holds are
    reflected via the scopes they cover, not as `*` entries).
    """
    return [s for s in ALL_SCOPES if user_has_permission(user, s)]


# -----------------------------------------------------------------
# FastAPI dependency helpers
# -----------------------------------------------------------------
def require_permission(permission: str) -> Callable[..., AuthenticatedUser]:
    """FastAPI dependency that allows only users holding the specified permission.

    For API Key auth, requires both user.roles and user.key_scopes to grant
    the permission (evaluated via user_has_permission).
    """

    def _dep(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if not user_has_permission(user, permission):
            raise HTTPException(status_code=403, detail=f"Missing permission: {permission}")
        return user

    return _dep


def require_any_permission(*permissions: str) -> Callable[..., AuthenticatedUser]:
    """`require_permission` for a read that more than one permission admits to."""

    def _dep(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if not any(user_has_permission(user, p) for p in permissions):
            raise HTTPException(
                status_code=403, detail=f"Missing permission: {' or '.join(permissions)}")
        return user

    return _dep


def require_any_role(
    *allowed_roles: str, scope: Optional[str] = None
) -> Callable[..., AuthenticatedUser]:
    """Allow only principals holding one of `allowed_roles` — AND, for an API key,
    the `scope` this gate names.

    An API key carries its OWNER's roles (`_authenticate_api_key` copies them), so
    a role test alone hands a key issued with `scopes=["messages:send"]` everything
    its owner can do, defeating the scope narrowing the key was issued for. This
    dependency cannot know which scope an endpoint needs unless the endpoint says
    so, and a gate that cannot evaluate the intersection must not admit: an API-key
    principal is refused outright when `scope` is not named.

    `require_permission` remains the gate to reach for; every shipped route uses
    it. This one exists for the coarser cases and is now fail-closed rather than a
    quieter way around the same check.
    """

    def _dep(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if not any(r in user.roles for r in allowed_roles):
            raise HTTPException(status_code=403, detail="Forbidden role")
        if user.auth_kind == "api_key" and scope is None:
            raise HTTPException(
                status_code=403,
                detail=(
                    "This endpoint cannot be reached with an API key: its "
                    "authorization is role-based and the key's scopes cannot "
                    "be evaluated against it."
                ),
            )
        if scope is not None:
            ensure_key_scope(user, scope)
        return user

    return _dep


def ensure_key_scope(user: AuthenticatedUser, scope: str) -> None:
    """Refuse an API key that does not carry `scope`; a bearer token passes.

    A gate that tests roles or ownership cannot see a key's narrowing on its own,
    because a key carries its owner's roles. Every such gate that is not
    `require_permission` calls this first (contract C6.1)."""
    if user.auth_kind == "api_key" and not _key_grants(user, scope):
        raise HTTPException(status_code=403, detail=f"Missing permission: {scope}")


def is_tenant_owner(tenant: Optional[dict[str, Any]], user: AuthenticatedUser) -> bool:
    """The tenant-ownership rule, and its only statement: the tenant names the
    caller as `team_lead_user_id` AND the caller holds the `team_lead` role. A
    user demoted out of `team_lead` loses owner power at once, even while a stale
    pointer still names them. Admin reach is not part of it; the two route gates
    below differ only in that."""
    return bool(tenant) and tenant.get("team_lead_user_id") == user.user_id \
        and "team_lead" in user.roles


def _tenant_or_404(tenant_id: str) -> dict[str, Any]:
    tenant = TenantsRepository().get(tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant


def owned_tenant_or_404(tenant_id: str, user: AuthenticatedUser) -> dict[str, Any]:
    """The route gate for the ownership path: the caller must own the tenant by
    `is_tenant_owner`, and an admin is no exception (the team-lead limit-raise
    routes, where an admin uses the admin routes instead). Returns the tenant.

    A tenant the caller does not own and a tenant that does not exist both raise
    the same 404, so the tenant space cannot be enumerated. This decides ownership
    only, not an API key's scopes: call it from a route gated by
    `require_permission`, or call `ensure_key_scope` first.
    `test_tenant_ownership_has_one_implementation.py` checks both."""
    tenant = _tenant_or_404(tenant_id)
    if not is_tenant_owner(tenant, user):
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant


def owned_or_admin_tenant_or_404(tenant_id: str, user: AuthenticatedUser) -> dict[str, Any]:
    """The route gate for a tenant an owner manages and an admin may also reach:
    an admin passes for every tenant that exists, anyone else by `is_tenant_owner`.
    The same 404 and the same scope caveat as `owned_tenant_or_404`."""
    tenant = _tenant_or_404(tenant_id)
    if "admin" in user.roles or is_tenant_owner(tenant, user):
        return tenant
    raise HTTPException(status_code=404, detail="Tenant not found")


# -----------------------------------------------------------------
# Admin creation gate (Critical C-D) — P1-A hardening (2026-04 review)
# -----------------------------------------------------------------
#
# The first-admin bootstrap path opens `POST /api/mvp/admin/users` to
# anyone who can reach the backend, because the very first user has to
# be created before anyone can authenticate. The old flag
# `ALLOW_ADMIN_CREATION=true` was global and sticky: if an operator
# forgot to unset it after bootstrap, any unauthenticated caller could
# mint themselves an admin. That is the single biggest operational
# footgun in the current threat model.
#
# P1-A keeps the env var for dev ergonomics, but in `ENVIRONMENT=production`
# the flag alone is insufficient — the operator must also set
# `ALLOW_ADMIN_CREATION_UNTIL=<epoch seconds>` to a future instant. The
# gate auto-closes when `now > epoch`, so even "oops I shipped with the
# flag on" stops being a permanent exposure.
#
# Dev / staging keep the old sticky-flag behaviour so `stratoclave
# auth login` smoke tests don't grow a new ceremony. The warn log on
# every request (plus the startup warn) makes the state impossible to
# miss in CloudWatch.
def _is_production() -> bool:
    # Default to production when unset. `main.py` already fails closed
    # if ENVIRONMENT is missing in prod-critical env validation, but
    # centralising the default here means any helper that reads
    # ENVIRONMENT agrees with the rest of the backend.
    return os.getenv("ENVIRONMENT", "production").lower() == "production"


def _admin_creation_until_epoch() -> int:
    """Return the expiry epoch (seconds) for the admin bootstrap window,
    or 0 if unset / malformed. Callers interpret 0 as "no time-bound
    window configured" and combine it with the sticky boolean flag.
    """
    raw = os.getenv("ALLOW_ADMIN_CREATION_UNTIL", "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        # A malformed value fails closed in production: the sticky
        # boolean is not enough on its own there, and a bad number
        # here cannot satisfy the `now <= epoch` check.
        return 0


def admin_creation_allowed() -> bool:
    """Return True when `POST /api/mvp/admin/users` may create an admin.

    * Development / staging: the classic sticky `ALLOW_ADMIN_CREATION=true`
      still works, to keep local smoke tests ergonomic.
    * Production: the boolean is NOT enough. The operator must ALSO set
      `ALLOW_ADMIN_CREATION_UNTIL=<future-epoch>`; the gate auto-closes
      at that instant. A missing or past epoch means admin creation is
      denied even if the boolean is on.
    """
    flag = os.getenv("ALLOW_ADMIN_CREATION", "false").lower() == "true"
    if not flag:
        return False
    if not _is_production():
        return True
    until = _admin_creation_until_epoch()
    if until <= 0:
        return False
    import time

    return int(time.time()) <= until


_LAST_ADMIN_GATE_WARN_AT: float = 0.0
_ADMIN_GATE_WARN_INTERVAL_SECONDS: int = 300


def warn_if_admin_creation_enabled_in_production(logger: logging.Logger) -> None:
    """Emit an audit-level warning if the bootstrap gate is open.

    Called from `main.py` on startup and (if present) from the
    `create_user` handler. To avoid flooding CloudWatch with the same
    epoch on every request (A-11-log), the warning is rate-limited to
    once per ``_ADMIN_GATE_WARN_INTERVAL_SECONDS`` per process.
    """
    if not _is_production():
        return
    if not admin_creation_allowed():
        return
    import time

    global _LAST_ADMIN_GATE_WARN_AT
    now = time.time()
    if now - _LAST_ADMIN_GATE_WARN_AT < _ADMIN_GATE_WARN_INTERVAL_SECONDS:
        return
    _LAST_ADMIN_GATE_WARN_AT = now

    until = _admin_creation_until_epoch()
    remaining = max(0, until - int(now)) if until else 0
    logger.warning(
        "allow_admin_creation_enabled_in_production",
        extra={
            "event": "allow_admin_creation_warning",
            "environment": "production",
            "expires_at": until,
            "seconds_remaining": remaining,
        },
    )


# -----------------------------------------------------------------
# Audit log (structured JSON to CloudWatch; will be promoted to a dedicated table in Phase 3)
# -----------------------------------------------------------------
_audit_logger = logging.getLogger("stratoclave.audit")


# Email-address pattern used to scrub the SERIALISED audit line (see
# `log_audit_event` below), not a payload tree. Three properties are
# deliberate:
#
# - Loose on the local part, anchored on a DOTTED domain (a required
#   first label, optional further `.label` groups, then a mandatory `.` +
#   a 2+ letter TLD). Missing a real address leaves plaintext PII in a
#   durable log; matching a string that merely looks like one costs
#   nothing worse than an extra marker in a log line. The asymmetry says:
#   bias towards matching.
# - Every quantified group draws from a character class that EXCLUDES the
#   literal that follows it (the label class excludes "."), so for a
#   FIXED starting position there is only one way to split a given run of
#   characters between two adjacent groups, and a rejected candidate at
#   that position backtracks past at most one prior group, not an
#   interleaving of both.
# - That is not sufficient by itself: `_audit_logger.info()` is called
#   with attacker-influenced text (a `reason` string, a `details` value),
#   and `.sub()` calls `.search()` from EVERY offset in the line. Each
#   offset's failed attempt still does up to O(labels) internal
#   backtracking before giving up, and a payload can control how many
#   labels a bogus "almost-domain" has — one long run of
#   "a." repeated with no valid TLD at the end reproduced a multi-SECOND
#   scan on a payload of a few tens of KB. Every quantifier is therefore
#   given an explicit upper bound (RFC 5321 sizes: 64-octet local part,
#   63-octet label, generous label count, a real TLD is under 25 chars).
#   The bound makes the worst-case backtrack at any one offset O(1)
#   rather than O(n), which is what keeps the total scan O(n) rather than
#   O(n^2); it does not change which real address is matched, since no
#   real local part, label, or TLD is anywhere near these lengths.
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,20}\.[A-Za-z]{2,24}"
)


def log_audit_event(
    *,
    event: str,
    actor_id: str,
    actor_email: Optional[str] = None,
    target_id: Optional[str] = None,
    target_type: Optional[str] = None,
    tenant_id: Optional[str] = None,
    before: Optional[dict[str, Any]] = None,
    after: Optional[dict[str, Any]] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Emit an audit log entry for high-risk admin operations to CloudWatch.

    Example `event` values: "admin_created", "tenant_owner_changed",
    "user_tenant_switched", "credit_overwritten", "user_deleted".

    PII (C12.4): this writer serialises the whole `payload` into ONE
    string and hands that string to `_audit_logger.info()` as the log
    MESSAGE, not as structured fields. `core/logging.mask_sensitive_data`
    masks a KEY named `actor_email` in `event_dict`; by the time that
    processor runs there is no such key left anywhere in this call's
    output for it to find, so relying on it here would be discipline —
    the exact thing C12.4's own note already says does not hold. An
    address can also reach this call by more routes than the one named
    kwarg: inside `details`, inside a human-readable `reason` sentence,
    AS `target_id` itself (an SSO invite is keyed by the address it
    invites — see `admin_sso_invites.py`), as a dict KEY rather than a
    value (same site), or inside a non-str leaf that only becomes text
    because `json.dumps(..., default=str)` stringifies it (e.g. an
    exception message). Two measures, covering all of the above:

      1. `actor_email`, if given, is replaced on THIS dict — before
         serialisation — by `actor_email_hash`: the SAME deterministic
         `pii:<sha256>` digest `dynamo.usage_logs.hash_user_email` writes
         into UsageLogs rows, not the 8-character ephemeral marker
         `core/logging.mask_sensitive_data` uses for in-flight app logs.
         Both tables are durable, and the only reason to keep any form of
         the address at all is so the same actor hashes to the same
         marker in both (acceptance P-E3) — a shorter or salted digest
         would throw that correlation away for nothing.

      2. Every other route is caught by scrubbing the fully SERIALISED
         line, once, with `_EMAIL_RE`, after `json.dumps` has already
         run — not by recursing over the payload tree beforehand. A
         pre-serialisation walk of dict/list VALUES (the shape the
         filed fix used) cannot see a dict KEY at all, and it runs
         BEFORE `default=str` turns an arbitrary object into text, so it
         is blind to whatever `json.dumps` itself produces afterward. By
         the time the string exists, a key, a value, a sentence, and a
         coerced exception message are all just characters, and the same
         pass finds an address in any of them. Each match is replaced by
         `hash_user_email(match)` IN PLACE, so a sentence like "<address>
         already has a password-based account" keeps every word except
         the address. An email address contains no `"`, so a match can
         never straddle — and corrupt — a JSON string boundary, and the
         replacement text (`pii:` + hex) introduces no `"` or `\\` either,
         so the result stays valid JSON.

    This digest is a correlation marker and a log-hygiene measure, NOT
    anonymisation: it is unsalted and deterministic on purpose (P-E3
    needs the same actor to land on the same marker in both tables), and
    is therefore reversible by anyone who hashes a candidate address list
    and checks for a match — exactly as easy as looking up a phone number
    by its hash. Do not describe it as anonymisation in a doc or an
    incident write-up.
    """
    payload: dict[str, Any] = {
        "event": event,
        "actor_id": actor_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if actor_email:
        payload["actor_email_hash"] = hash_user_email(actor_email)
    if target_id:
        payload["target_id"] = target_id
    if target_type:
        payload["target_type"] = target_type
    if tenant_id:
        payload["tenant_id"] = tenant_id
    if before is not None:
        payload["before"] = before
    if after is not None:
        payload["after"] = after
    if details:
        payload["details"] = details

    # Using structlog, but audit entries are written as explicit single-line JSON for clarity.
    serialized = json.dumps(payload, default=str, ensure_ascii=False)
    # One pass over the finished line catches every route an address can
    # take into `payload` (see the docstring above) — a dict key, a
    # `default=str`-coerced leaf, or plain text — that a walk over the
    # dict before serialisation would miss.
    scrubbed = _EMAIL_RE.sub(lambda m: hash_user_email(m.group(0)), serialized)
    _audit_logger.info(scrubbed)


def refuse_api_key_writes(
    request: Request, actor: AuthenticatedUser = Depends(get_current_user)
) -> None:
    """A router-level dependency for records that decide who someone becomes at a
    later sign-in: reading them is a permission, writing them takes a person."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and actor.auth_kind == "api_key":
        raise HTTPException(
            status_code=403,
            detail="This change requires an interactive session, not an API key",
        )
