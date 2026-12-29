"""State machine over the life of a pool hold, driving the real money path.

Rules: reserve, settle, release, lose (ended with no usage), crash (never ended),
retry a settle, let time pass, sweep, resolve a retained hold, and a burst of
lost calls. The checks:

  P1  settled + reserved never exceeds the pool limit.
  P2  reserved equals the sum of the hold rows.
  P3  a hold is charged at most once, whatever is retried.
  P4  every hold eventually leaves reserved: after time has passed and the sweep
      has run, nothing is left that only the sweep can move, and resolving what
      it retained brings reserved to zero.
  P5  a call that ended with no usage keeps its reservation until an operator
      resolves it.
  P6  the caller's key has its own cap: its counter stays consistent, and once
      every hold has ended it has been charged what the pool was.

A request may have had an earlier attempt that may have been billed (the router
retried or failed over): a refusal then keeps the hold, and a success is charged
once.
"""
from __future__ import annotations

import os
import time
import uuid

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, ReadTimeoutError
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

MODEL = "claude-sonnet-5"
LIMIT = 300_000  # micro-USD: room for about twenty holds, then refusals
KEY_CAP = 10**9  # not the binding limit: the pool is what refuses


class _Clock:
    """`time`, running ahead of the real one by `offset` seconds."""

    def __init__(self):
        self.offset = 0

    def time(self):
        return time.time() + self.offset

    def __getattr__(self, name):
        return getattr(time, name)


class PoolHoldMachine(RuleBasedStateMachine):
    clock: _Clock

    @initialize()
    def setup(self):
        from dynamo.tenant_budgets import TenantBudgetsRepository, current_period
        from dynamo.tenants import TenantsRepository
        from dynamo.user_tenants import UserTenantsRepository
        from mvp import _pipeline
        from mvp.deps import AuthenticatedUser
        from mvp.routing import key_budget

        getattr(_pipeline, "_sweep_cursor", {}).clear()
        self.clock.offset = 0
        self.tenant = f"verify-{uuid.uuid4().hex[:12]}"
        uid = f"u-{uuid.uuid4().hex[:12]}"
        TenantsRepository().create(
            tenant_id=self.tenant, name="verify", team_lead_user_id="admin-owned",
            default_credit=10**12, created_by="verify")
        self.period = current_period()
        self.budgets = TenantBudgetsRepository()
        self.budgets.set_manual_limit(
            tenant_id=self.tenant, period=self.period, manual_limit_microusd=LIMIT)
        UserTenantsRepository().ensure(
            user_id=uid, tenant_id=self.tenant, role="user", total_credit=10**12)
        self.budget_id = f"b-{uuid.uuid4().hex}"
        key_budget.table().put_item(Item=key_budget.new_budget_item(
            self.budget_id, KEY_CAP, expires_at=None))
        self.user = AuthenticatedUser(
            user_id=uid, email="v@example.com", org_id=self.tenant, roles=["user"],
            raw_claims={}, auth_kind="jwt", key_scopes=None, api_key_hash=None,
            key_budget_ids=[self.budget_id])
        self.open = []       # contexts of requests still running
        self.ended = []      # contexts whose request ended, one way or another
        self.charged = {}    # hold_id -> micro-USD charged (0 = released)
        self.lost = set()    # hold ids that ended with no usage
        self.crashed = set()
        self.key_extra = 0  # what the key was charged over the pool

    # -- the code under test ---------------------------------------------

    def _reserve(self):
        from fastapi import HTTPException
        from mvp import _pipeline

        try:
            return _pipeline.reserve_credit_for_model(
                self.user, reservation_tokens=2500, model_name=MODEL,
                input_tokens_est=2000, max_output_tokens=400,
                input_bytes=6000, payload_hash="0" * 8, extra_input_tokens=0)
        except HTTPException as e:
            assert e.status_code == 402, e.detail
            return None

    def _hold(self, ctx):
        from mvp import _money, _pipeline

        hold = _money.Hold(
            asserted_task_tag=None, user=self.user, tenants_repo=ctx,
            reservation=2500, model_id="us.anthropic.claude-sonnet-5",
            route="messages",
            settle=lambda **kw: _pipeline.settle_reservation_and_log(**kw),
            release=lambda c: _pipeline.release_pool(c),
            mark_departed=_money.hold_departure_marker(ctx))
        hold.provider_call_starting()
        return hold

    def _summary(self):
        s = self.budgets.pool_summary(self.tenant, self.period)
        return int(s["pool_reserved_microusd"]), int(s["pool_settled_microusd"])

    def _key_used(self):
        from mvp.routing import key_budget

        row = key_budget.table().get_item(
            Key=key_budget.key(self.budget_id), ConsistentRead=True)["Item"]
        assert row["remaining"] + row["used"] == row["limit_microusd"], "key books"
        return int(row["used"])

    def _rows(self):
        return self.budgets._table.query(
            KeyConditionExpression=Key("tenant_id").eq(self.tenant)
            & Key("sk").begins_with(f"HOLD#{self.period}#"),
            ConsistentRead=True)["Items"]

    def _charge(self, ctx, act):
        """Run an ending and record what it added to `settled` (P3)."""
        before = self._summary()[1]
        act()
        added = self._summary()[1] - before
        if ctx.hold_id in self.charged:
            assert added == 0, "a hold was charged twice"
        else:
            assert 0 <= added <= LIMIT
            self.charged[ctx.hold_id] = added

    # -- rules -------------------------------------------------------------

    @rule()
    def reserve(self):
        ctx = self._reserve()
        if ctx is not None:
            self.open.append(ctx)

    def _take(self, data):
        return self.open.pop(data % len(self.open))

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6), out=st.integers(1, 200))
    def settle(self, data, out):
        from mvp import _money

        ctx = self._take(data)
        usage = _money.Usage(input_tokens=500, output_tokens=out)
        self._charge(ctx, lambda: self._hold(ctx).claim_settle(usage).run())
        self.ended.append(ctx)

    @precondition(lambda self: self.ended)
    @rule(data=st.integers(0, 10**6))
    def retry_a_settle(self, data):
        from mvp import _money

        ctx = self.ended[data % len(self.ended)]
        if ctx.hold_id not in self.charged:
            return
        usage = _money.Usage(input_tokens=500, output_tokens=200)
        self._charge(ctx, lambda: self._hold(ctx).claim_settle(usage).run())

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6))
    def release(self, data):
        ctx = self._take(data)
        self._charge(ctx, lambda: self._hold(ctx).claim_unobserved(status_code=400).run())
        self.ended.append(ctx)

    @staticmethod
    def _after_a_lost_attempt(ctx):
        """What the router's callback records when it moves on from an attempt
        that may have been billed (`mvp.anthropic`)."""
        ctx.unobserved_attempt = True
        ctx.key_keeps_reservation = True

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6), out=st.integers(1, 200))
    def retried_then_answered(self, data, out):
        from mvp import _money

        ctx = self._take(data)
        self._after_a_lost_attempt(ctx)
        reserved_on_key = ctx.key_reserved_microusd
        usage = _money.Usage(input_tokens=500, output_tokens=out)
        self._charge(ctx, lambda: self._hold(ctx).claim_settle(usage).run())
        self.ended.append(ctx)
        # The key cannot know what the lost attempt cost: it keeps the reservation.
        self.key_extra += max(reserved_on_key - self.charged[ctx.hold_id], 0)

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6))
    def retried_then_refused(self, data):
        ctx = self._take(data)
        self._after_a_lost_attempt(ctx)
        self._hold(ctx).claim_unobserved(status_code=400).run()
        self.lost.add(ctx.hold_id)

    def _lose(self, ctx):
        self._hold(ctx).claim_unobserved(
            exc=ReadTimeoutError(endpoint_url="https://bedrock.example")).run()
        self.lost.add(ctx.hold_id)

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6))
    def lose(self, data):
        self._lose(self._take(data))

    @rule(n=st.integers(6, 14))
    def burst_of_lost_calls(self, n):
        for _ in range(n):
            ctx = self._reserve()
            if ctx is None:
                return
            self._lose(ctx)

    @precondition(lambda self: self.open)
    @rule(data=st.integers(0, 10**6))
    def crash(self, data):
        self.crashed.add(self._take(data).hold_id)

    @rule()
    def time_passes(self):
        from mvp import _pipeline

        # Past every hold's expiry; nothing still "running" survives that.
        self.clock.offset += _pipeline._HOLD_TTL_SECONDS + 60
        self.crashed.update(c.hold_id for c in self.open)
        self.open.clear()

    @rule()
    def sweep(self):
        from mvp import _pipeline

        _pipeline._sweep_expired_holds(self.budgets, self.tenant, self.period)

    @rule()
    def sweep_while_status_writes_are_throttled(self):
        from dynamo.tenant_budgets import TenantBudgetsRepository

        real = TenantBudgetsRepository.hold_retain

        def throttled(_self, **_kw):
            raise ClientError(
                {"Error": {"Code": "ThrottlingException"}}, "UpdateItem")

        TenantBudgetsRepository.hold_retain = throttled
        try:
            self.sweep()
        finally:
            TenantBudgetsRepository.hold_retain = real

    def _resolve(self, hold_id, release):
        from mvp import _pipeline

        row = next(r for r in self._rows() if r["hold_id"] == hold_id)
        before = self._summary()[1]
        _pipeline.resolve_retained_hold(
            self.tenant, self.period, hold_id, release=release,
            charge_microusd=None if release else int(row["amount_microusd"]))
        assert hold_id not in self.charged, "a hold was charged twice"
        self.charged[hold_id] = self._summary()[1] - before

    def _retained(self):
        return [r["hold_id"] for r in self._rows() if r.get("status") == "RETAINED"]

    @precondition(lambda self: self._retained())
    @rule(data=st.integers(0, 10**6), release=st.booleans())
    def resolve(self, data, release):
        held = self._retained()
        self._resolve(held[data % len(held)], release)

    # -- properties ----------------------------------------------------------

    @invariant()
    def p1_p2_p3(self):
        if not hasattr(self, "tenant"):
            return
        reserved, settled = self._summary()
        assert settled + reserved <= LIMIT
        assert reserved == sum(int(r["amount_microusd"]) for r in self._rows())
        assert settled == sum(self.charged.values())
        # P5: a call with an unknown cost is never refunded by the machinery.
        present = {r["hold_id"] for r in self._rows()}
        assert self.lost <= present | set(self.charged)
        # P6 (holds): the key's books balance at every step.
        self._key_used()

    def teardown(self):
        """P4."""
        if not hasattr(self, "tenant"):
            return
        self.time_passes()
        for _ in range(len(self._rows()) // 5 + 4):
            self.sweep()
        left = [r for r in self._rows() if r.get("status") != "RETAINED"]
        assert not left, f"{len(left)} holds the sweep never reached"
        for hold_id in self._retained():
            self._resolve(hold_id, release=True)
        reserved, settled = self._summary()
        assert reserved == 0
        # P6: released, reclaimed and resolved holds left the key as they left the
        # pool; only an answered request after a lost attempt left the key more.
        assert self._key_used() == settled + self.key_extra
        _empty_the_tables()


def _empty_the_tables():
    """moto copies a whole table for every transaction, so rows left behind make
    each later example slower than the one before."""
    from dynamo.client import get_dynamodb_resource

    for table in get_dynamodb_resource().tables.all():
        names = [k["AttributeName"] for k in table.key_schema]
        with table.batch_writer() as batch:
            for item in table.scan().get("Items", []):
                batch.delete_item(Key={n: item[n] for n in names})


def test_pool_holds(dynamodb_mock, monkeypatch):
    from mvp import _pipeline

    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    PoolHoldMachine.clock = _Clock()
    monkeypatch.setattr(_pipeline, "time", PoolHoldMachine.clock)
    # Shrinking a failure takes minutes: off unless asked for.
    phases = [Phase.explicit, Phase.reuse, Phase.generate]
    if os.getenv("VERIFY_SHRINK"):
        phases.append(Phase.shrink)
    run_state_machine_as_test(PoolHoldMachine, settings=settings(
        phases=phases, report_multiple_bugs=False,
        max_examples=int(os.getenv("VERIFY_EXAMPLES", "12")), stateful_step_count=25, deadline=None, derandomize=True,
        suppress_health_check=list(HealthCheck)))
