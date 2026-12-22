"""Leaf-level permission/scope matching (`_grants` and its supporting lattice),
extracted out of `mvp/authz.py` so it has NO dependency on `mvp/deps.py`.

Issue #351 (self-derived child keys) review finding B (a.md, 2026-12-23
Opus review of PR #377): the ancestor-chain effective-scope computation in
`mvp/deps.py::_authenticate_api_key` needs the EXACT SAME matching rule
`_grants`/`_permission_matches` use for every other scope check in this
codebase (same-resource `:*` wildcard, read-breadth implication edges) --
not a literal Python-set intersection, which denies a legitimate child
whose own scope is a CONCRETE permission the ancestor only holds as a
WILDCARD (e.g. an ancestor holding `apikeys:*` deriving a child scoped to
the concrete `apikeys:read-self` must not come out of auth with an empty
effective scope set).

`mvp/authz.py` previously defined this lattice directly and imported
`mvp/deps.py` for `AuthenticatedUser`/`get_current_user` -- `deps.py` could
not import `_grants` back from `authz.py` without a circular import. This
module is the shared leaf both import from: `authz.py` re-exports every
name below unchanged (so `from mvp.authz import _grants, _HELD_IMPLIES`,
used by existing tests, keeps working), and `deps.py` imports `_grants`
directly from here.
"""
from __future__ import annotations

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


def _split_resource(permission: str) -> str:
    """Extract the resource portion (everything before the first colon) of a permission string."""
    return permission.split(":", 1)[0]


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
    match rule shared by role checks and key-scope checks (and, as of #351,
    the derived-key ancestor-chain check) so they can never diverge: exact
    match, same-resource `:*` wildcard, or a read-breadth implication edge.
    Unknown/typo'd `held` falls through to exact-match only (fail-safe:
    never broadens)."""
    if held == requested:
        return True
    if held.endswith(":*") and _split_resource(held) == _split_resource(requested):
        return True
    return requested in _HELD_IMPLIES.get(held, _EMPTY)
