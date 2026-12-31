"""UserTenants table (credit balance management + Phase 2 status/credit_source/switch).

Phase 2 (v2.1) changes:
- Added `status` field: "active" | "archived"
- Added `credit_source` field: "user_override" | "tenant_default" | "global_default"
- `get()` returns only rows where `status == "active"` (archived rows are kept as history)
- `ensure()` promotes archived rows back to active (supports A→B→A re-membership)
- `switch_tenant()` performs atomic tenant switching via TransactWriteItems
  (Cognito Saga steps are handled by the caller)

Phase 3 changes (credit reservation):
- Removed `deduct()`; replaced with `reserve()` / `refund()` pair
- `reserve()`: atomically reserves max_tokens worth of credit **before** calling Bedrock.
    Because ConditionExpression supports only comparisons, uses snapshot consistency:
    checks `credit_used <= max_allowed_used` AND `total_credit = expected_total`.
    If total_credit was changed by an admin concurrently, ConditionCheckFailed
    triggers a re-read and retry (handles concurrent admin overwrites).
- `refund()`: returns the unused portion when actual consumption is less than reserved.
    Guards against underflow with `credit_used >= tokens`.
- Both streaming and non-streaming paths follow the pattern:
  reserve upfront → call Bedrock → refund the difference. Silent pass is prohibited.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from botocore.exceptions import ClientError

from .client import get_dynamodb_resource, user_tenants_table_name



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# "Unlimited" per-user token quota. Represented as an effectively-unbounded
# integer cap rather than a real bypass so the atomic reserve/settle path
# (and its Z3-proven money invariants) stay BYTE-IDENTICAL: reserve still does
# `credit_used <= total_credit - tokens`, it just never exhausts in practice.
# The tenant dollar pool and per-model quota still apply on top. 1e15 tokens is
# ~9 orders of magnitude beyond any real reservation (real reservations are
# 1e5–1e6 tokens), well under both DynamoDB's 38-digit Number and JS's
# Number.MAX_SAFE_INTEGER (~9e15), so clients that read the raw value do not
# lose precision.
UNLIMITED_CREDIT = 1_000_000_000_000_000  # 10**15


def is_unlimited(total_credit: int) -> bool:
    """True when a cap is the effectively-unbounded sentinel (or above). Used by
    API serializers / CLI to render "unlimited" instead of leaking the raw 1e15,
    and to exclude the sentinel from any cross-tenant cap/remaining aggregation."""
    return int(total_credit) >= UNLIMITED_CREDIT


# A single-item UpdateItem can be transiently cancelled with
# TransactionConflictException when a concurrent TransactWriteItems is touching
# the same row (e.g. a pooled reserve on this user's balance while a settle
# refunds it). It is transient and safe to retry — unlike the value-carrying
# reserve/settle transactions, a plain refund/overrun UpdateItem is idempotent
# per attempt and bounded. moto never raises this, so it only appears against
# real DynamoDB under contention.
_CONFLICT_RETRIES = 6
_CONFLICT_BACKOFF_SECONDS = 0.02


def _is_transaction_conflict(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") == "TransactionConflictException"


class CreditExhaustedError(Exception):
    """Raised when the credit balance is insufficient."""


class UserTenantsRepository:
    #: Historical constant. The live value comes from
    #: `dynamo.tenants.default_tenant_credit()`, which reads
    #: `DEFAULT_TENANT_CREDIT` at call time; this name is kept because external
    #: readers reference it, and it is deliberately the same default.
    DEFAULT_CREDIT = 10_000_000

    def __init__(self, table_name: Optional[str] = None) -> None:
        self._table = get_dynamodb_resource().Table(
            table_name or user_tenants_table_name()
        )

    # ----- read -----
    def get(
        self, user_id: str, tenant_id: str, *, consistent_read: bool = False
    ) -> Optional[dict[str, Any]]:
        """Return only active records (use get_including_archived() for archived rows).

        `consistent_read=True` forces a strongly-consistent GetItem; the credit
        pipeline needs it before an optimistic-lock reserve so it does not lock
        on a stale snapshot (which would cancel the transaction forever).
        """
        resp = self._table.get_item(
            Key={"user_id": user_id, "tenant_id": tenant_id},
            ConsistentRead=consistent_read,
        )
        item = resp.get("Item")
        if not item:
            return None
        # Backwards compatibility: rows without a status field are treated as active.
        if item.get("status", "active") != "active":
            return None
        return item

    def get_including_archived(
        self, user_id: str, tenant_id: str
    ) -> Optional[dict[str, Any]]:
        resp = self._table.get_item(Key={"user_id": user_id, "tenant_id": tenant_id})
        return resp.get("Item")

    # ----- write -----
    def ensure(
        self,
        *,
        user_id: str,
        tenant_id: str,
        role: str = "user",
        total_credit: Optional[int] = None,
        allow_resurrection: bool = False,
        seatless: bool = False,
    ) -> dict[str, Any]:
        """Create if missing, return as-is if already active.

        Archived rows are only flipped back to `active` when the caller
        opts in with `allow_resurrection=True`. Plain identity probes
        such as `/api/mvp/me` leave archived rows archived; only
        deliberate provisioning (admin re-add, SSO re-registration)
        should revive a membership. See P0-1 in SECURITY_REVIEW_2026-04
        for the incident that motivated this gate.

        `seatless` (#485) marks a membership that takes no seat (a service
        user). It is set when the row is first made and kept from then on: a
        resurrection or a tenant switch does not change it.

        total_credit precedence (§5.1):
          1. explicit `total_credit` argument  → user_override
          2. Tenants.default_credit            → tenant_default
          3. UserTenantsRepository.DEFAULT_CREDIT → global_default
        """
        existing = self.get_including_archived(user_id, tenant_id)

        credit: int
        credit_source: str
        if total_credit is not None:
            credit = int(total_credit)
            credit_source = "user_override"
        else:
            credit, credit_source = self._resolve_tenant_default(tenant_id)

        now = _now_iso()

        if existing is None:
            # New row.
            item: dict[str, Any] = {
                "user_id": user_id,
                "tenant_id": tenant_id,
                "role": role,
                "status": "active",
                "total_credit": Decimal(credit),
                "credit_used": Decimal(0),
                "credit_source": credit_source,
                "created_at": now,
                "updated_at": now,
            }
            if seatless:
                item["seatless"] = True
            self._table.put_item(Item=item)
            # A brand-new active membership is +1 seat (L4 membership delta).
            if not seatless:
                self._adjust_pool_seat_delta_best_effort(tenant_id=tenant_id, seat_delta=1)
            return item

        if existing.get("status") == "archived":
            # P0-1 (2026-04 security review): silently flipping an
            # archived UserTenants row back to `active` meant that a
            # user whose tenant an admin had just archived could resume
            # full credit simply by calling `/api/mvp/me` once. The row
            # would be revived with `credit_used=0`, and the next
            # `/v1/messages` would happily spend against it.
            #
            # Resurrection is now gated behind an explicit opt-in used
            # only by intentional provisioning paths (admin re-adding a
            # member, SSO re-registration). Implicit identity probes
            # must not have this side effect.
            #
            # Belt-and-braces: even with `allow_resurrection=True`, if
            # the parent `Tenants` record is archived, refuse. Admins
            # archive a tenant deliberately; reviving membership into
            # an archived tenant is almost certainly a mistake.
            if not allow_resurrection:
                return existing
            from .tenants import TenantsRepository

            tenant_rec = TenantsRepository().get(tenant_id)
            if tenant_rec and tenant_rec.get("status") == "archived":
                return existing
            resp = self._table.update_item(
                Key={"user_id": user_id, "tenant_id": tenant_id},
                UpdateExpression=(
                    "SET #s = :active, #role = :role, total_credit = :total, "
                    "credit_used = :zero, credit_source = :src, updated_at = :now"
                ),
                ExpressionAttributeNames={"#s": "status", "#role": "role"},
                ExpressionAttributeValues={
                    ":active": "active",
                    ":role": role,
                    ":total": Decimal(credit),
                    ":zero": Decimal(0),
                    ":src": credit_source,
                    ":now": now,
                },
                ReturnValues="ALL_NEW",
            )
            # A resurrected membership is also +1 seat (L4): it was archived
            # (0 seats) and is active again.
            if not existing.get("seatless"):
                self._adjust_pool_seat_delta_best_effort(tenant_id=tenant_id, seat_delta=1)
            return resp.get("Attributes", {})

        # Already active — return as-is (credit is not modified, and no
        # membership state changed, so no seat delta).
        return existing

    def _resolve_tenant_default(self, tenant_id: str) -> tuple[int, str]:
        """Look up Tenants.default_credit; fall back to the global default if absent."""
        try:
            from .tenants import TenantsRepository
            tenant = TenantsRepository().get(tenant_id)
        except Exception:
            tenant = None
        if tenant:
            default_credit = tenant.get("default_credit")
            if default_credit is not None:
                return int(default_credit), "tenant_default"
        from .tenants import default_tenant_credit

        # NOT `self.DEFAULT_CREDIT`: that constant is bound at import, so an
        # operator's `DEFAULT_TENANT_CREDIT` would move the value a tenant row is
        # stamped with at creation and leave this branch — the branch a tenant
        # row with no `default_credit` resolves through — at the old number.
        return default_tenant_credit(), "global_default"

    def _adjust_pool_seat_delta_best_effort(self, *, tenant_id: str, seat_delta: int) -> None:
        """Apply a membership change to `tenant_id`'s CURRENT-period dollar pool.

        THE ONE SEAT-DELTA WRITER. Every membership transition — a hire, a
        departure, a resurrection, a tenant switch, a user deletion — goes through
        here, and a path that archives a membership without calling it leaves the
        seat count stale by exactly that seat with nothing saying so.

        Best-effort and silent by design: a membership write (a user gaining or
        losing an active row) must never fail, or be forced to retry, because of
        the tenant pool's unrelated state.
        `TenantBudgetsRepository.adjust_pool_for_seat_delta` already no-ops safely
        when the row carries an operator's figure (moving the seat count and not
        the money) or has no row for the period at all; any OTHER, unexpected error
        is swallowed here rather than surfacing on a request whose own write (the
        membership row itself) already committed successfully.

        The period row is ensured first, so a membership change on the 1st lands on
        a rolled-forward row instead of on nothing. Without it the delta silently
        no-ops for the whole first membership change of every month.
        """
        try:
            from .tenant_budgets import TenantBudgetsRepository, current_period

            repo = TenantBudgetsRepository()
            period = current_period()
            repo.ensure_current_period_row(tenant_id=tenant_id, period=period)
            repo.adjust_pool_for_seat_delta(
                tenant_id=tenant_id,
                period=period,
                seat_delta=seat_delta,
            )
        except Exception:  # noqa: BLE001 — never fail a membership write for this
            pass

    def active_membership_counts(self) -> dict[str, int]:
        """Active membership count per tenant, from ONE strongly consistent pass.

        A `Scan` with `ConsistentRead=True` rather than a query per tenant on the
        tenant GSI, for two reasons that point the same way: a GSI read cannot be
        strongly consistent, and a seat count read eventually is a figure that was
        already stale when whoever asked for it wrote it down. One pass over this
        table also costs less than one query per tenant.

        A row with no `status` counts as active, matching every other reader here.

        This lives on the repository that OWNS memberships rather than beside
        either of its callers, because the migration's backfill and the daily
        reconciler must count seats the same way: two implementations of "how many
        seats does this tenant have" would eventually be two numbers, and the
        reconciler comparing against the other one would report the fleet broken.
        """
        counts: dict[str, int] = {}
        kwargs: dict[str, Any] = {"ConsistentRead": True}
        while True:
            resp = self._table.scan(**kwargs)
            for it in resp.get("Items", []):
                if str(it.get("status", "active")) != "active" or it.get("seatless"):
                    continue
                tid = str(it.get("tenant_id") or "")
                if tid:
                    counts[tid] = counts.get(tid, 0) + 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return counts
            kwargs["ExclusiveStartKey"] = lek

    def archive_membership(self, *, user_id: str, tenant_id: str) -> bool:
        """Archive one membership row and account for the seat it gave up.

        The seat-aware archive. A caller that sets `status = "archived"` with its
        own `update_item` does the same thing to the row and NOT the same thing to
        the tenant: the seat is gone and the ceiling still counts it, so a tenant
        that deletes users keeps a ceiling scaled to people who are not there. The
        error is upward — it admits spend rather than refusing it — which is why it
        is not cosmetic drift.

        Conditional on the row being ACTIVE, so the seat delta is applied at most
        once per transition: a second archive of an already-archived row returns
        False and moves nothing. That condition is what makes this safe to call on
        a retry, and it is why the caller must not pre-filter on a read.
        """
        try:
            archived = self._table.update_item(
                Key={"user_id": user_id, "tenant_id": tenant_id},
                ReturnValues="ALL_NEW",
                UpdateExpression="SET #s = :archived, updated_at = :now",
                ConditionExpression=(
                    "attribute_exists(user_id) AND "
                    "(#s = :active OR attribute_not_exists(#s))"),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":archived": "archived",
                    ":active": "active",
                    ":now": _now_iso(),
                },
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False  # already archived, or gone — no seat to give back
            raise
        if not archived.get("Attributes", {}).get("seatless"):
            self._adjust_pool_seat_delta_best_effort(tenant_id=tenant_id, seat_delta=-1)
        return True

    # ----- credit operations -----
    def remaining_credit(self, user_id: str, tenant_id: str) -> int:
        item = self.get(user_id, tenant_id)
        if not item:
            return 0
        total = int(item.get("total_credit", 0))
        used = int(item.get("credit_used", 0))
        return max(total - used, 0)

    _RESERVE_MAX_RETRIES = 5

    def reserve(self, *, user_id: str, tenant_id: str, tokens: int) -> int:
        """Atomically reserve credit (pessimistic reservation).

        Call this **before** invoking Bedrock to pre-claim max_tokens worth of credit.
        Call refund() afterward to return the unused portion.

        Atomicity:
          ConditionExpression does not support arithmetic, so we use the pattern:
          get → update with ConditionExpression (credit_used <= max_allowed_used AND
          total_credit = expected_total).
          If total_credit changes due to concurrent requests or an admin overwrite,
          ConditionCheckFailed triggers a re-read and retry (up to _RESERVE_MAX_RETRIES times).

          - Concurrent reserves under the same total_credit: ConditionExpression ensures
            credit_used never exceeds total_credit; the first request to breach the cap fails.
          - Concurrent admin overwrite_credit: the reserve side retries on CCF; the overwrite
            succeeds if the row is still active.
          - Archived tenant: excluded by (attribute_not_exists(#s) OR #s = :active).

        Args:
          tokens: Number of tokens to reserve (> 0).

        Raises:
          CreditExhaustedError: Insufficient balance, or retry limit reached due to
            concurrent updates. Also raised when the tenant does not exist or is archived.

        Returns:
          Remaining balance after reservation (total_credit - credit_used).
        """
        if tokens <= 0:
            return self.remaining_credit(user_id, tenant_id)

        last_total: Optional[int] = None
        last_used: Optional[int] = None
        for attempt in range(self._RESERVE_MAX_RETRIES):
            item = self.get(user_id, tenant_id)
            if not item:
                raise CreditExhaustedError(
                    f"Active UserTenant not found for user_id={user_id} "
                    f"tenant_id={tenant_id}"
                )
            total = int(item.get("total_credit", 0))
            used = int(item.get("credit_used", 0))
            last_total, last_used = total, used
            max_allowed_used = total - tokens

            if used > max_allowed_used:
                # Pre-check already shows exhaustion — return immediately even if
                # another concurrent request filled the gap (retry is pointless).
                raise CreditExhaustedError(
                    f"Insufficient credit for user_id={user_id} tenant_id={tenant_id} "
                    f"(total={total}, used={used}, requested={tokens})"
                )

            try:
                resp = self._table.update_item(
                    Key={"user_id": user_id, "tenant_id": tenant_id},
                    UpdateExpression=(
                        "ADD credit_used :tokens SET updated_at = :now"
                    ),
                    ConditionExpression=(
                        "credit_used <= :max_allowed_used AND "
                        "total_credit = :expected_total AND "
                        "(attribute_not_exists(#s) OR #s = :active)"
                    ),
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={
                        ":tokens": Decimal(tokens),
                        ":max_allowed_used": Decimal(max_allowed_used),
                        ":expected_total": Decimal(total),
                        ":active": "active",
                        ":now": _now_iso(),
                    },
                    ReturnValues="ALL_NEW",
                )
            except ClientError as e:
                if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    # Snapshot is stale (another reserve or admin overwrite) — re-read and retry.
                    continue
                # A concurrent TransactWriteItems on this row transiently
                # conflicts with this single-item reserve; re-read and retry
                # within the same bounded loop rather than surfacing a 500.
                if _is_transaction_conflict(e):
                    time.sleep(_CONFLICT_BACKOFF_SECONDS * (attempt + 1))
                    continue
                raise

            attrs = resp.get("Attributes", {})
            total_new = int(attrs.get("total_credit", 0))
            used_new = int(attrs.get("credit_used", 0))
            return max(total_new - used_new, 0)

        raise CreditExhaustedError(
            f"Credit reservation failed after {self._RESERVE_MAX_RETRIES} retries "
            f"for user_id={user_id} tenant_id={tenant_id} "
            f"(last_total={last_total}, last_used={last_used}, requested={tokens})"
        )

    def refund(self, *, user_id: str, tenant_id: str, tokens: int) -> int:
        """Return reserved credit (inverse of reserve).

        Atomically returns the unused portion of the reservation (reserved minus
        actual consumption). ConditionExpression guards against credit_used underflow.
        Refund is permitted even on archived tenants to avoid overcharging.

        Args:
          tokens: Number of tokens to return (> 0).

        Returns:
          Remaining balance after the refund.
        """
        if tokens <= 0:
            return self.remaining_credit(user_id, tenant_id)

        resp = None
        for _attempt in range(_CONFLICT_RETRIES):
            try:
                resp = self._table.update_item(
                    Key={"user_id": user_id, "tenant_id": tenant_id},
                    UpdateExpression="ADD credit_used :neg_tokens SET updated_at = :now",
                    ConditionExpression="credit_used >= :tokens",
                    ExpressionAttributeValues={
                        ":neg_tokens": Decimal(-tokens),
                        ":tokens": Decimal(tokens),
                        ":now": _now_iso(),
                    },
                    ReturnValues="ALL_NEW",
                )
                break
            except ClientError as e:
                if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    # Underflow guard: credit_used < tokens → clamp to 0.
                    item = self.get_including_archived(user_id, tenant_id)
                    if item:
                        return max(
                            int(item.get("total_credit", 0))
                            - int(item.get("credit_used", 0)),
                            0,
                        )
                    return 0
                # A concurrent TransactWriteItems on this row (e.g. a pooled
                # reserve) transiently conflicts with this single-item refund.
                # Retry a few times; a refund must not fail a live request.
                if _is_transaction_conflict(e) and _attempt < _CONFLICT_RETRIES - 1:
                    time.sleep(_CONFLICT_BACKOFF_SECONDS * (_attempt + 1))
                    continue
                raise

        attrs = (resp or {}).get("Attributes", {})
        total_new = int(attrs.get("total_credit", 0))
        used_new = int(attrs.get("credit_used", 0))
        return max(total_new - used_new, 0)

    # ----- transaction item builders (for atomic pool + per-user reserve) -----
    # These mirror reserve()/refund() but emit low-level TransactWriteItems
    # fragments so the pipeline can debit the per-user balance and the tenant
    # pool in a single all-or-nothing transaction. `reserve()` above stays the
    # single-table fast path used when a tenant has no pool budget.

    def reserve_txn_item(
        self, *, user_id: str, tenant_id: str, tokens: int, expected_total: int
    ) -> dict[str, Any]:
        """Transaction item reserving `tokens` against the per-user balance.

        `expected_total` is the caller's snapshot of `total_credit`; the same
        optimistic precondition as reserve() (unchanged total, room under it,
        active status) is enforced, so a lost race cancels the transaction and
        the caller retries with a fresh snapshot.
        """
        max_allowed_used = int(expected_total) - int(tokens)
        return {
            "Update": {
                "TableName": self._table.name,
                "Key": {
                    "user_id": {"S": user_id},
                    "tenant_id": {"S": tenant_id},
                },
                "UpdateExpression": "ADD credit_used :tokens SET updated_at = :now",
                "ConditionExpression": (
                    "credit_used <= :max_allowed_used AND "
                    "total_credit = :expected_total AND "
                    "(attribute_not_exists(#s) OR #s = :active)"
                ),
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": {
                    ":tokens": {"N": str(int(tokens))},
                    ":max_allowed_used": {"N": str(max_allowed_used)},
                    ":expected_total": {"N": str(int(expected_total))},
                    ":active": {"S": "active"},
                    ":now": {"S": _now_iso()},
                },
            }
        }

    def settle_txn_item(
        self, *, user_id: str, tenant_id: str, delta_tokens: int
    ) -> dict[str, Any]:
        """Transaction item adjusting per-user `credit_used` by `delta_tokens`.

        Positive delta tops up (actual > reservation), negative refunds. No
        ConditionExpression: settlement of a live request must not fail, and
        the amount is bounded by the prior reservation by construction.
        """
        return {
            "Update": {
                "TableName": self._table.name,
                "Key": {
                    "user_id": {"S": user_id},
                    "tenant_id": {"S": tenant_id},
                },
                "UpdateExpression": "ADD credit_used :delta SET updated_at = :now",
                "ExpressionAttributeValues": {
                    ":delta": {"N": str(int(delta_tokens))},
                    ":now": {"S": _now_iso()},
                },
            }
        }

    def reverse_reservation_txn_item(
        self, *, user_id: str, tenant_id: str, tokens: int
    ) -> dict[str, Any]:
        """Transaction item that gives back a LEAKED `credit_used` debit.

        For a reservation whose owning request died before it could settle or
        release itself (the reaper's reclaim), or whose reservation was
        deliberately retained past that point and is only now being resolved:
        neither caller is the request that made the reservation, so there is no
        live in-process amount to refund with — the amount has to come from
        wherever it was frozen when the reservation was made (the HOLD row; see
        `dynamo.tenant_budgets.hold_put_txn_item`'s `reserved_tokens`).

        Reuses `refund()`'s underflow guard (`credit_used >= tokens`) rather than
        settling for the unconditional pattern `settle_txn_item` uses: the
        request that made this reservation is not the one giving it back, so
        the "bounded by the prior reservation by construction" argument that
        justifies going unconditional there does not carry over here — the row
        may have been reset (an admin `overwrite_credit(reset_used=True)`) in
        the interim, and this must not be the write that drives it negative.
        A caller composing this into a larger TransactWriteItems (the reaper) is
        responsible for degrading gracefully when this item's condition is what
        cancels the transaction, exactly as a legacy hold with no facts to
        reverse is handled — never guess a smaller amount and retry with that.
        """
        return {
            "Update": {
                "TableName": self._table.name,
                "Key": {
                    "user_id": {"S": user_id},
                    "tenant_id": {"S": tenant_id},
                },
                "UpdateExpression": "ADD credit_used :neg_tokens SET updated_at = :now",
                "ConditionExpression": "credit_used >= :tokens",
                "ExpressionAttributeValues": {
                    ":neg_tokens": {"N": str(-int(tokens))},
                    ":tokens": {"N": str(int(tokens))},
                    ":now": {"S": _now_iso()},
                },
            }
        }

    def credit_summary(self, user_id: str, tenant_id: str) -> dict[str, int]:
        item = self.get(user_id, tenant_id)
        if not item:
            return {"total_credit": 0, "credit_used": 0, "remaining_credit": 0}
        total = int(item.get("total_credit", 0))
        used = int(item.get("credit_used", 0))
        return {
            "total_credit": total,
            "credit_used": used,
            "remaining_credit": max(total - used, 0),
        }

    def overwrite_credit(
        self,
        *,
        user_id: str,
        tenant_id: str,
        total_credit: Optional[int] = None,
        reset_used: bool = False,
        require_role: Optional[str] = None,
    ) -> dict[str, Any]:
        """Overwrite the per-user token cap and/or reset the used-counter atomically.

        `total_credit=None` performs a PARTIAL update that touches ONLY
        `credit_used` (reset-only). This avoids the read-modify-write of
        re-writing a previously-read cap, which would otherwise clobber a
        concurrent cap change (lost update) — the whole point of "clear the used
        counter but keep the cap". `reset_used=False` with `total_credit=None`
        is a no-op the caller must not issue (validated upstream).

        `require_role` (optional) folds a role guard INTO the conditional write so
        a check-then-write TOCTOU cannot let a target that was just promoted to
        admin/team_lead be modified: the write only lands if the row's `role`
        still equals `require_role`. A lost condition raises `CreditExhaustedError`
        (mapped to 404/409 by the caller).
        """
        if total_credit is None and not reset_used:
            raise ValueError("overwrite_credit is a no-op: set total_credit or reset_used")

        set_parts = ["credit_source = :src", "updated_at = :now"]
        values: dict[str, Any] = {
            ":src": "user_override",
            ":now": _now_iso(),
            ":active": "active",
        }
        if total_credit is not None:
            set_parts.append("total_credit = :total")
            values[":total"] = Decimal(total_credit)
        if reset_used:
            set_parts.append("credit_used = :zero")
            values[":zero"] = Decimal(0)

        names = {"#s": "status"}
        condition = "attribute_exists(user_id) AND (attribute_not_exists(#s) OR #s = :active)"
        if require_role is not None:
            condition += " AND #role = :require_role"
            names["#role"] = "role"
            values[":require_role"] = require_role

        try:
            resp = self._table.update_item(
                Key={"user_id": user_id, "tenant_id": tenant_id},
                UpdateExpression="SET " + ", ".join(set_parts),
                ExpressionAttributeNames=names,
                ConditionExpression=condition,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise CreditExhaustedError(
                    f"UserTenant not active/role-matched for user_id={user_id} tenant_id={tenant_id}"
                )
            raise
        return resp.get("Attributes", {})

    # ----- tenant switch -----
    def switch_tenant(
        self,
        *,
        user_id: str,
        old_tenant_id: str,
        new_tenant_id: str,
        new_role: str = "user",
        new_total_credit: Optional[int] = None,
    ) -> dict[str, Any]:
        """Atomically move a user from old_tenant to new_tenant.

        Executed as a TransactWriteItems operation (v2.1 §4.3):
          1. Set UserTenants[user_id, old_tenant_id] status=archived (active rows only).
          2. Put UserTenants[user_id, new_tenant_id] as active (if not already present).
          3. Update Users[user_id] org_id.

        After this method returns successfully, the caller must:
          - Cognito AdminUpdateUserAttributes(custom:org_id=new_tenant_id)
          - Cognito AdminUserGlobalSignOut(sub)  # immediately invalidate existing JWTs
        These steps follow the Saga pattern; on failure the admin is responsible for
        retrying.

        Returns:
          The new UserTenants record (dict).
        """
        from .client import users_table_name

        if old_tenant_id == new_tenant_id:
            raise ValueError("old_tenant_id == new_tenant_id")

        # Resolve default_credit for the new tenant.
        if new_total_credit is not None:
            credit = int(new_total_credit)
            credit_source = "user_override"
        else:
            credit, credit_source = self._resolve_tenant_default(new_tenant_id)

        now = _now_iso()
        # #485: fixed when the membership was made, so a read before the
        # transaction cannot be stale in a way that matters.
        old_row = self._table.get_item(
            Key={"user_id": user_id, "tenant_id": old_tenant_id}, ConsistentRead=True
        ).get("Item") or {}
        seatless = bool(old_row.get("seatless"))
        users_tbl = users_table_name()
        user_tenants_tbl = self._table.name
        # Use a low-level DynamoDB client for TransactWriteItems.
        # (resource.meta.client also works, but a fresh client avoids ResourceSerialization side effects.)
        import os as _os
        import boto3 as _boto3

        from core.aws_pool import boto_config

        from .client import DYNAMODB_POOL_ENV
        region = _os.getenv("AWS_REGION", "us-east-1")
        dynamo = _boto3.client(
            "dynamodb", region_name=region, config=boto_config(DYNAMODB_POOL_ENV))

        transact_items: list[dict[str, Any]] = [
            # (1) Archive the old UserTenants row.
            {
                "Update": {
                    "TableName": user_tenants_tbl,
                    "Key": {
                        "user_id": {"S": user_id},
                        "tenant_id": {"S": old_tenant_id},
                    },
                    "UpdateExpression": "SET #s = :archived, updated_at = :now",
                    "ConditionExpression": "attribute_exists(user_id) AND (#s = :active OR attribute_not_exists(#s))",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": {
                        ":archived": {"S": "archived"},
                        ":active": {"S": "active"},
                        ":now": {"S": now},
                    },
                }
            },
            # (2) Put the new UserTenants row as active (overwrites an existing archived row; blocks overwriting an active row).
            {
                "Put": {
                    "TableName": user_tenants_tbl,
                    "Item": {
                        "user_id": {"S": user_id},
                        "tenant_id": {"S": new_tenant_id},
                        "role": {"S": new_role},
                        "status": {"S": "active"},
                        "total_credit": {"N": str(credit)},
                        "credit_used": {"N": "0"},
                        "credit_source": {"S": credit_source},
                        "created_at": {"S": now},
                        "updated_at": {"S": now},
                        **({"seatless": {"BOOL": True}} if seatless else {}),
                    },
                    "ConditionExpression": "attribute_not_exists(user_id) OR #s = :archived",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": {
                        ":archived": {"S": "archived"},
                    },
                }
            },
            # (3) Update Users.org_id.
            {
                "Update": {
                    "TableName": users_tbl,
                    "Key": {
                        "user_id": {"S": user_id},
                        "sk": {"S": "PROFILE"},
                    },
                    "UpdateExpression": "SET org_id = :new_org, updated_at = :now",
                    "ConditionExpression": "attribute_exists(user_id)",
                    "ExpressionAttributeValues": {
                        ":new_org": {"S": new_tenant_id},
                        ":now": {"S": now},
                    },
                }
            },
        ]

        try:
            dynamo.transact_write_items(TransactItems=transact_items)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                # e.g. ConditionCheckFailed — caller should surface a 409 to prompt a retry.
                reasons = e.response.get("CancellationReasons", [])
                raise ValueError(
                    f"Tenant switch transaction failed: reasons={reasons}"
                )
            raise

        # A switch is a membership change on BOTH tenants at once (L4): the old
        # tenant loses the seat that just archived, the new one gains the seat
        # that just went active. The transaction above already guarantees the
        # old row WAS active (its ConditionExpression requires it, or this
        # would have raised above) and the new row IS active now, so both
        # deltas are unconditionally correct here — applied AFTER the
        # transaction commits, best-effort, exactly like ensure()'s.
        if not seatless:
            self._adjust_pool_seat_delta_best_effort(tenant_id=old_tenant_id, seat_delta=-1)
            self._adjust_pool_seat_delta_best_effort(tenant_id=new_tenant_id, seat_delta=1)

        # Fetch the newly written UserTenants record to return.
        resp = self._table.get_item(
            Key={"user_id": user_id, "tenant_id": new_tenant_id}
        )
        return resp.get("Item", {})
