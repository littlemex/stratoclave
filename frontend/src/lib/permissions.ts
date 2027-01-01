/**
 * Frontend permissions (Phase 2)
 *
 * Must stay in sync with `backend/permissions.json`.
 * The backend is the source of truth; frontend checks are for UI display switching only.
 * Actual authorization is enforced by the backend via 403/404 responses.
 */

import type { UserRole } from '@/types/auth'

// Kept BYTE-FOR-BYTE in sync with backend/permissions.json (the source of
// truth). Drift here only mis-renders UI affordances — the backend still
// enforces via 403/404 — but a stale copy hides/shows the wrong controls. A
// vitest (permissions.test.ts) asserts this map equals permissions.json so the
// two cannot silently diverge.
export const ROLE_PERMISSIONS: Record<UserRole, string[]> = {
  admin: [
    'users:*',
    'tenants:*',
    'usage:*',
    'permissions:*',
    'accounts:*',
    'apikeys:*',
    'billing:*',
    // Money-ceiling raises: filing one, and deciding one for any tenant.
    'limits:*',
    // The entitlement store (C4/C17): granting/revoking a tenant's per-model-
    // family access, and reading what a tenant may use. Split into two scopes
    // upstream for the same reason as `limits:*` above; the admin role holds
    // both via this wildcard.
    'entitlements:*',
    // Discovery's own authority (see `backend/mvp/authz.py`'s `ALL_SCOPES`
    // comment for the fuller account): seeing a discovered record and its
    // blockers is `models:discover`; creating/activating a promotion
    // candidate is the separate, `admin`-only `models:promote`. The admin
    // role holds both via `models:*`.
    'models:*',
    'messages:send',
    'responses:send',
    'members:*',
  ],
  team_lead: [
    'tenants:create',
    'tenants:read-own',
    // A write on an owned tenant (the pool budget). Separate from `tenants:update`
    // (any tenant) and deliberately not a reuse of `tenants:read-own`: a write
    // gated on a read permission is a lie the permission table tells its readers.
    'tenants:update-own',
    'users:update-own-tenant',
    'usage:read-own-tenant',
    'usage:read-self',
    'apikeys:read-self',
    'apikeys:create-self',
    'apikeys:revoke-self',
    'apikeys:refresh-self',
    // #351: narrow an ALREADY-HELD key into a child -- granted to team_lead
    // and admin only, not to user, matching backend/permissions.json.
    'apikeys:derive-self',
    'billing:read',
    'billing:write',
    // Filing a raise for one's own tenant, and deciding raises for a tenant one
    // OWNS. The second is a different authority from deciding for any tenant, so it
    // is a separate scope rather than a reuse: the routes it reaches bind the
    // approval to tenant ownership inside the transaction, and the routes
    // `limits:approve` reaches do not.
    'limits:raise-self',
    // Seeing one's own remaining capacity.
    'limits:read-self',
    'limits:approve-own',
    // See discovered records, their blockers and their evidence -- not the
    // authority to act on one (`models:promote`, admin-only).
    'models:discover',
    'messages:send',
    'responses:send',
    'members:read-own-tenant',
  ],
  user: [
    'messages:send',
    'responses:send',
    // Every end user may ask for more of their own tenant's money ceiling; only an
    // approver may decide it.
    'limits:raise-self',
    // Seeing one's own remaining capacity.
    'limits:read-self',
    'usage:read-self',
    'apikeys:read-self',
    'apikeys:create-self',
    'apikeys:revoke-self',
    'apikeys:refresh-self',
    'members:read-own-tenant',
  ],
}

export function hasPermission(
  roles: UserRole[],
  permission: string,
): boolean {
  const targetResource = permission.split(':', 1)[0]
  for (const role of roles) {
    const perms = ROLE_PERMISSIONS[role] ?? []
    for (const p of perms) {
      if (p === permission) return true
      if (p.endsWith(':*')) {
        const [resource] = p.split(':', 1)
        if (resource === targetResource) return true
      }
    }
  }
  return false
}

export function hasAnyRole(
  roles: UserRole[],
  wanted: UserRole[],
): boolean {
  return roles.some((r) => wanted.includes(r))
}

export function isAdmin(roles: UserRole[]): boolean {
  return roles.includes('admin')
}

export function isTeamLead(roles: UserRole[]): boolean {
  return roles.includes('team_lead')
}

export function isAdminOrTeamLead(roles: UserRole[]): boolean {
  return isAdmin(roles) || isTeamLead(roles)
}
