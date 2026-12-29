"""Requests, endings and the sweep running at the same time.

Threads drive the real reserve, settle, release and sweep code for a caller whose
key has a parent with its own cap, on a tenant with a pool and on one without.
Writes are serialised inside moto as DynamoDB serialises them; the interleaving of
whole writes is left to the threads.

After everything has ended:
  C1  no counter passed its limit (pool, parent cap, child cap), except where the
      sweep was let loose on requests still running;
  C2  the pool's reserved equals its hold rows;
  C3  every request is charged exactly once, to the pool and to both caps.
  C4  once the holds expire, a request that never ended is returned by the sweep
      and one that ended with no usage stays held.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ReadTimeoutError
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from tests.dynamo_serial import serialise_writes

MODEL = "claude-sonnet-5"
ENDINGS = st.sampled_from(["settle", "settle", "settle_twice", "release", "lose", "crash"])
PLANS = st.lists(st.lists(ENDINGS, min_size=1, max_size=3), min_size=2, max_size=8)
EXAMPLES = settings(max_examples=12, deadline=None, derandomize=True,
                    suppress_health_check=list(HealthCheck))


class World:
    def __init__(self, *, pooled, limit, parent_cap, child_cap):
        from dynamo.tenant_budgets import TenantBudgetsRepository, current_period
        from dynamo.tenants import TenantsRepository
        from dynamo.user_tenants import UserTenantsRepository
        from mvp import _pipeline
        from mvp.deps import AuthenticatedUser
        from mvp.routing import key_budget

        getattr(_pipeline, "_sweep_cursor", {}).clear()
        self.pooled, self.limit = pooled, limit
        self.tenant = f"race-{uuid.uuid4().hex[:12]}"
        uid = f"u-{uuid.uuid4().hex[:12]}"
        TenantsRepository().create(
            tenant_id=self.tenant, name="race", team_lead_user_id="admin-owned",
            default_credit=10**12, created_by="race")
        self.period = current_period()
        self.budgets = TenantBudgetsRepository()
        if pooled:
            self.budgets.set_manual_limit(
                tenant_id=self.tenant, period=self.period, manual_limit_microusd=limit)
        UserTenantsRepository().ensure(
            user_id=uid, tenant_id=self.tenant, role="user", total_credit=10**12)
        self.caps = {}
        for name, cap in (("parent", parent_cap), ("child", child_cap)):
            budget_id = f"{name}-{uuid.uuid4().hex}"
            key_budget.table().put_item(Item=key_budget.new_budget_item(
                budget_id, cap, expires_at=None))
            self.caps[budget_id] = cap
        self.user = AuthenticatedUser(
            user_id=uid, email="r@example.com", org_id=self.tenant, roles=["user"],
            raw_claims={}, auth_kind="jwt", key_scopes=None, api_key_hash=None,
            key_budget_ids=list(self.caps))

    def reserve(self):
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

    def hold(self, ctx):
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

    def end(self, ctx, how):
        """What the request was charged, or None if only an operator can say."""
        from mvp import _money

        usage = _money.Usage(input_tokens=500, output_tokens=100)
        if how.startswith("settle"):
            # A second settle from another copy of the request's state, as a
            # recovery path holds: nothing in memory tells it the first ran.
            again = copy.copy(ctx)
            self.hold(ctx).claim_settle(usage).run()
            if how == "settle_twice":
                self.hold(again).claim_settle(usage).run()
            return "usage"
        if how == "release":
            self.hold(ctx).claim_unobserved(status_code=400).run()
            return "nothing"
        if how == "lose":
            self.hold(ctx).claim_unobserved(
                exc=ReadTimeoutError(endpoint_url="https://bedrock.example")).run()
        return None

    def sweep(self):
        from mvp import _pipeline

        _pipeline._sweep_expired_holds(self.budgets, self.tenant, self.period)

    def rows(self):
        return self.budgets._table.query(
            KeyConditionExpression=Key("tenant_id").eq(self.tenant)
            & Key("sk").begins_with(f"HOLD#{self.period}#"),
            ConsistentRead=True)["Items"]

    def pool(self):
        s = self.budgets.pool_summary(self.tenant, self.period)
        return int(s["pool_reserved_microusd"]), int(s["pool_settled_microusd"])

    def used(self):
        from mvp.routing import key_budget

        out = []
        for budget_id, cap in self.caps.items():
            row = key_budget.table().get_item(
                Key=key_budget.key(budget_id), ConsistentRead=True)["Item"]
            assert row["remaining"] + row["used"] == cap == row["limit_microusd"]
            out.append(int(row["used"]))
        return out


class _SweepersRunLate:
    """`time`, running ahead in the threads that set `late.on`. Requests keep the
    real clock, so their holds are stamped as usual."""

    def __init__(self, ahead):
        self.ahead, self.late = ahead, threading.local()

    def time(self):
        return time.time() + (self.ahead if getattr(self.late, "on", False) else 0)

    def __getattr__(self, name):
        return getattr(time, name)


def _empty_the_tables():
    """moto copies a whole table for every transaction."""
    from dynamo.client import get_dynamodb_resource

    for table in get_dynamodb_resource().tables.all():
        names = [k["AttributeName"] for k in table.key_schema]
        with table.batch_writer() as batch:
            for item in table.scan().get("Items", []):
                batch.delete_item(Key={n: item[n] for n in names})


def _cost():
    """What one settled request costs, measured through the same code. Also the
    start of every example, so the tables are emptied here."""
    _empty_the_tables()
    world = World(pooled=True, limit=10**9, parent_cap=10**9, child_cap=10**9)
    ctx = world.reserve()
    reserved = world.pool()[0]
    world.end(ctx, "settle")
    return reserved, world.pool()[1]


def _run(world, plans, *, sweeper, think=lambda: time.sleep(0.001)):
    """Each plan is one client; returns `(ending, reserved amount)` of every
    admitted request."""
    done = []

    def client(plan):
        for how in plan:
            ctx = world.reserve()
            if ctx is None:
                continue
            think()
            done.append((how, world.end(ctx, how), ctx.key_reserved_microusd))

    with ThreadPoolExecutor(len(plans) + 2) as pool:
        running = [pool.submit(client, p) for p in plans]
        swept = [pool.submit(sweeper) for _ in range(2)]
        for f in running + swept:
            f.result()
    return done


def _expire_and_sweep(patcher, world, holds):
    from mvp import _pipeline

    clock = _SweepersRunLate(_pipeline._HOLD_TTL_SECONDS + 60)
    clock.late.on = True
    with patcher.context() as patch:
        patch.setattr(_pipeline, "time", clock)
        for _ in range(holds // 5 + 4):
            world.sweep()


def _check(world, done, settled_cost):
    settled = sum(1 for _, charge, _ in done if charge == "usage")
    open_ = [amount for _, charge, amount in done if charge is None]
    if world.pooled:
        reserved, pool_settled = world.pool()
        assert reserved == sum(int(r["amount_microusd"]) for r in world.rows())
        assert pool_settled == settled * settled_cost
    # A cap keeps what no one can account for, and nothing else.
    for used in world.used():
        assert used == settled * settled_cost + sum(open_)


@pytest.fixture
def serial(dynamodb_mock, monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    serialise_writes(monkeypatch)
    return monkeypatch


@EXAMPLES
@given(plans=PLANS, room=st.tuples(st.integers(1, 12), st.integers(1, 12), st.integers(1, 12)))
def test_concurrent_requests_stay_within_every_limit(serial, plans, room):
    reserved, cost = _cost()
    limit, parent_cap, child_cap = (n * reserved for n in room)
    world = World(pooled=True, limit=limit, parent_cap=parent_cap, child_cap=child_cap)
    done = _run(world, plans, sweeper=world.sweep)
    _check(world, done, cost)
    pool_reserved, pool_settled = world.pool()
    assert pool_reserved + pool_settled <= limit
    assert all(u <= cap for u, cap in zip(world.used(), world.caps.values()))
    _expire_and_sweep(serial, world, len(done))
    # A request that never ended sent nothing anyone recorded: returned. One that
    # ended with no usage stays held, in the pool and on both caps.
    lost = [amount for how, _, amount in done if how == "lose"]
    settled = sum(charge == "usage" for _, charge, _ in done)
    assert len(world.rows()) == len(lost)
    assert world.pool()[0] == sum(int(r["amount_microusd"]) for r in world.rows())
    assert all(used == settled * cost + sum(lost) for used in world.used())


@EXAMPLES
@given(plans=PLANS)
def test_a_sweep_racing_running_requests_keeps_the_books(serial, plans):
    """Expiry is longer than any call, so this should not happen; if it does, the
    reaper and the request's own ending still charge it once."""
    from mvp import _pipeline

    reserved, cost = _cost()
    world = World(pooled=True, limit=10**9, parent_cap=10**9, child_cap=10**9)
    clock = _SweepersRunLate(_pipeline._HOLD_TTL_SECONDS + 60)

    def sweeper():
        clock.late.on = True
        for _ in range(6):
            world.sweep()
            time.sleep(0.002)

    with serial.context() as patch:
        patch.setattr(_pipeline, "time", clock)
        done = _run(world, plans, sweeper=sweeper)
        clock.late.on = True
        for _ in range(len(done) // 5 + 4):
            world.sweep()
        clock.late.on = False
    reserved_now, settled_now = world.pool()
    assert reserved_now == sum(int(r["amount_microusd"]) for r in world.rows())
    assert settled_now == sum(c == "usage" for _, c, _ in done) * cost
    assert all(r.get("status") == "RETAINED" for r in world.rows())


KNOWN = st.sampled_from(["settle", "settle_twice", "release"])


@EXAMPLES
@given(plans=st.lists(st.lists(KNOWN, min_size=1, max_size=3), min_size=1, max_size=6))
def test_a_request_the_sweep_returned_early_is_still_charged_to_its_caps(serial, plans):
    """Every request here sweeps its own hold away before it ends, so each
    settle is a late one: it has to charge what the reaper gave back."""
    from mvp import _pipeline

    _, cost = _cost()
    world = World(pooled=True, limit=10**9, parent_cap=10**9, child_cap=10**9)
    clock = _SweepersRunLate(_pipeline._HOLD_TTL_SECONDS + 60)

    def overtaken():
        clock.late.on = True
        world.sweep()
        clock.late.on = False

    with serial.context() as patch:
        patch.setattr(_pipeline, "time", clock)
        done = _run(world, plans, sweeper=lambda: None, think=overtaken)
    settled = sum(charge == "usage" for _, charge, _ in done)
    assert world.rows() == []
    assert world.pool() == (0, settled * cost)
    assert world.used() == [settled * cost] * len(world.caps)


@EXAMPLES
@given(plans=PLANS, room=st.tuples(st.integers(1, 12), st.integers(1, 12)))
def test_a_tenant_without_a_pool_stays_within_the_caps(serial, plans, room):
    reserved, cost = _cost()
    parent_cap, child_cap = (n * reserved for n in room)
    world = World(pooled=False, limit=0, parent_cap=parent_cap, child_cap=child_cap)
    done = _run(world, plans, sweeper=world.sweep)
    _check(world, done, cost)
    assert all(u <= cap for u, cap in zip(world.used(), world.caps.values()))
