"""#518: a tenant's budget is `monthly` (renews itself) or `prepaid` (one total, used until spent).

The month boundary is simulated by moving the clock the request path and the admin API read;
nothing else runs, which is the point: no scheduled job is needed.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi import HTTPException

from tests.test_admin_pool_budget import ADMIN_SCOPES, _make_app, _seed_tenant

USD = 1_000_000


@dataclass
class _User:
    user_id: str
    org_id: str
    email: str = "u@example.com"


class _World:
    def __init__(self, monkeypatch):
        from dynamo import UserTenantsRepository
        from mvp import _pipeline, admin_tenants

        self.month = "2027-01"
        for module in (_pipeline, admin_tenants):
            monkeypatch.setattr(module, "current_period", lambda: self.month)
        self.tid = _seed_tenant()
        self.client = _make_app(monkeypatch, allow=ADMIN_SCOPES)
        UserTenantsRepository().ensure(
            user_id="u1", tenant_id=self.tid, role="user", total_credit=10**12)

    def put(self, **body):
        r = self.client.put(f"/api/mvp/admin/tenants/{self.tid}/pool-budget", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def show(self):
        return self.client.get(f"/api/mvp/admin/tenants/{self.tid}/pool-budget").json()

    def spend(self, usd):
        """Reserve `usd` as a request would. Returns None, or the refusal's reason."""
        from mvp import _pipeline

        try:
            _pipeline.reserve_credit(_User("u1", self.tid), 10, cost_microusd=int(usd * USD))
        except HTTPException as e:
            return e.detail["reason"]
        return None

    def row(self, period):
        from dynamo import TenantBudgetsRepository

        return TenantBudgetsRepository().get(self.tid, period)


@pytest.fixture
def world(monkeypatch, dynamodb_mock):
    return _World(monkeypatch)


# ----- monthly -----

def test_a_new_month_is_served_from_the_standing_limit_with_nothing_scheduled(world):
    world.put(kind="monthly", limit_usd_cents=500_00)
    assert world.spend(400) is None
    world.month = "2027-02"
    assert world.spend(400) is None          # unused money does not carry, spend does not either
    assert int(world.row("2027-02")["pool_limit_microusd"]) == 500 * USD
    assert world.spend(200) == "tenant_pool_exhausted"


def test_a_month_nobody_used_does_not_end_the_budget(world):
    world.put(limit_usd_cents=500_00)
    world.month = "2027-04"
    assert world.spend(501) == "request_does_not_fit_pool_limit"
    assert world.spend(1) is None


def test_a_one_month_override_is_not_what_later_months_start_at(world):
    world.put(limit_usd_cents=500_00)
    world.put(limit_usd_cents=900_00, period="2027-02")
    world.month = "2027-02"
    assert world.show()["pool_limit_microusd"] == 900 * USD
    world.month = "2027-03"
    assert world.show()["pool_limit_microusd"] == 500 * USD


def test_a_budget_from_before_kinds_keeps_renewing_at_its_last_figure(world):
    from dynamo import TenantBudgetsRepository

    TenantBudgetsRepository().set_manual_limit(
        tenant_id=world.tid, period="2027-01", manual_limit_microusd=300 * USD)
    world.month = "2027-02"
    assert world.spend(1) is None
    assert world.show()["pool_limit_microusd"] == 300 * USD
    assert world.show()["kind"] == "monthly"


def test_a_suspended_budget_stays_suspended_in_the_new_month(world):
    world.put(limit_usd_cents=500_00, status="suspended")
    world.month = "2027-02"
    assert world.spend(1) == "tenant_pool_exhausted"


# ----- prepaid -----

def test_prepaid_is_spent_across_months_until_it_is_gone(world):
    body = world.put(kind="prepaid", total_usd_cents=100_00)
    assert (body["kind"], body["period"]) == ("prepaid", "0000-00")
    assert world.spend(60) is None
    world.month = "2027-02"
    assert world.spend(30) is None
    assert world.row("2027-02") is None      # no month row at all
    assert world.spend(20) == "tenant_prepaid_exhausted"
    assert world.show()["remaining_microusd"] == 10 * USD


def test_a_top_up_restores_service_at_once(world):
    world.put(kind="prepaid", total_usd_cents=10_00)
    assert world.spend(10) is None
    assert world.spend(1) == "tenant_prepaid_exhausted"
    r = world.client.post(f"/api/mvp/admin/tenants/{world.tid}/pool-budget/top-up",
                          json={"amount_usd_cents": 5_00})
    assert r.status_code == 200, r.text
    assert r.json()["pool_limit_microusd"] == 15 * USD
    assert world.spend(1) is None


def test_prepaid_past_its_expiry_is_refused_by_name(world):
    world.put(kind="prepaid", total_usd_cents=100_00, expires_at="2000-01-01")
    assert world.spend(1) == "tenant_prepaid_expired"
    world.put(kind="prepaid", total_usd_cents=100_00, expires_at="2999-01-01")
    assert world.spend(1) is None


def test_switching_from_monthly_stops_spending_the_months_row_and_back_again(world):
    world.put(limit_usd_cents=500_00)
    assert world.spend(5) is None
    world.put(kind="prepaid", total_usd_cents=10_00)
    assert world.spend(11) != None                       # noqa: E711 -- 500 no longer applies
    assert world.spend(10) is None
    assert int(world.row("2027-01")["pool_reserved_microusd"]) == 5 * USD
    back = world.put(kind="monthly", limit_usd_cents=200_00)
    assert (back["kind"], back["period"]) == ("monthly", "2027-01")
    assert world.spend(100) is None


def test_a_membership_change_gives_a_prepaid_tenant_no_month_row(world):
    from dynamo import UserTenantsRepository

    world.put(limit_usd_cents=500_00)
    world.put(kind="prepaid", total_usd_cents=10_00)
    world.month = "2027-02"
    UserTenantsRepository().ensure(
        user_id="u2", tenant_id=world.tid, role="user", total_credit=1)
    assert world.spend(11) != None                       # noqa: E711
    assert world.row("2027-02") is None


def test_a_monthly_write_on_a_prepaid_tenant_says_so_instead_of_switching(world):
    world.put(kind="prepaid", total_usd_cents=10_00)
    r = world.client.put(f"/api/mvp/admin/tenants/{world.tid}/pool-budget",
                         json={"limit_usd_cents": 1})
    assert r.status_code == 409
    assert r.json()["detail"]["type"] == "tenant_is_prepaid"


@pytest.mark.parametrize("body", [
    {"kind": "prepaid"},
    {"kind": "prepaid", "total_usd_cents": 1, "limit_usd_cents": 1},
    {"kind": "prepaid", "total_usd_cents": 1, "period": "2027-01"},
    {"limit_usd_cents": 1, "expires_at": "2027-01-01"},
    {"limit_usd_cents": 1, "period": "0000-00"},
])
def test_requests_that_mix_the_two_kinds_are_refused(world, body):
    r = world.client.put(f"/api/mvp/admin/tenants/{world.tid}/pool-budget", json=body)
    assert r.status_code == 422, r.text


def test_the_scheduled_rollover_leaves_a_prepaid_tenant_alone(world):
    from mvp.observability import quota_reconciler

    world.put(limit_usd_cents=500_00)
    world.put(kind="prepaid", total_usd_cents=10_00)
    done = quota_reconciler.roll_forward_all_tenants(period="2027-02")
    assert done["clean"], done
    assert world.row("2027-02") is None


# ----- found in review -----

def test_a_row_created_while_the_tenant_turns_prepaid_is_not_spent_from(world, monkeypatch):
    """The first request of a month reads `monthly`, the switch lands, then the row is written."""
    from dynamo import TenantBudgetsRepository

    world.put(limit_usd_cents=500_00)
    world.month = "2027-02"
    real, switched = TenantBudgetsRepository._seed_pool_row, []

    def switch_then_seed(self, **kw):
        if kw["period"] == "2027-02" and not switched:
            switched.append(True)
            world.put(kind="prepaid", total_usd_cents=10_00)
        return real(self, **kw)

    monkeypatch.setattr(TenantBudgetsRepository, "_seed_pool_row", switch_then_seed)
    world.spend(1)
    assert world.spend(400) is not None
    assert world.show()["kind"] == "prepaid"


def test_a_switch_back_that_failed_half_way_is_finished_by_sending_it_again(world, monkeypatch):
    from dynamo import TenantBudgetsRepository

    world.put(limit_usd_cents=500_00)
    world.put(kind="prepaid", total_usd_cents=10_00)
    real = TenantBudgetsRepository.resume_monthly
    monkeypatch.setattr(TenantBudgetsRepository, "resume_monthly",
                        lambda self, **kw: (_ for _ in ()).throw(RuntimeError("throttled")))
    with pytest.raises(RuntimeError):
        world.put(kind="monthly", limit_usd_cents=200_00)
    monkeypatch.setattr(TenantBudgetsRepository, "resume_monthly", real)
    assert world.put(kind="monthly", limit_usd_cents=200_00)["kind"] == "monthly"
    assert world.show()["kind"] == "monthly"
    assert world.spend(100) is None


def test_seats_joined_while_prepaid_count_after_switching_back(world):
    from dynamo import UserTenantsRepository

    from dynamo import TenantBudgetsRepository

    TenantBudgetsRepository().create_seat_tracked_pool(
        tenant_id=world.tid, period="2027-01", seat_count=1)
    world.put(follow_seats=True)
    seats = world.show()["seat_count"]
    world.put(kind="prepaid", total_usd_cents=10_00)
    world.month = "2027-03"
    for user in ("u2", "u3"):
        UserTenantsRepository().ensure(
            user_id=user, tenant_id=world.tid, role="user", total_credit=1)
    back = world.put(kind="monthly", follow_seats=True)
    assert back["seat_count"] == seats + 2
    assert back["pool_limit_microusd"] == (seats + 2) * back["seat_rate_microusd"]


def test_a_committed_authorize_is_replayed_after_the_balance_expires(world):
    from mvp import _pipeline

    world.put(kind="prepaid", total_usd_cents=100_00)

    def authorize():
        return _pipeline.reserve_external_authorization(
            tenant_id=world.tid, amount_microusd=USD, idempotency_key="k-1",
            request_fingerprint="f", ttl_seconds=600,
            authorization_id_factory=lambda hold_id, period, hold_sk: f"auth-{hold_id}")

    first = authorize()
    world.put(kind="prepaid", total_usd_cents=100_00, expires_at="2000-01-01")
    assert authorize().authorization_id == first.authorization_id


def test_no_unmarked_month_row_is_left_behind_if_the_process_dies_mid_switch(world, monkeypatch):
    """Creating the row and checking the kind are one write: there is no step after it to lose."""
    from dynamo import TenantBudgetsRepository

    world.put(limit_usd_cents=500_00)
    world.month = "2027-02"
    real, switched = TenantBudgetsRepository._seed_pool_row, []

    def switch_then_seed(self, **kw):
        if kw["period"] == "2027-02" and not switched:
            switched.append(True)
            world.put(kind="prepaid", total_usd_cents=10_00)
            monkeypatch.setattr(self._table, "update_item",
                                lambda **_: (_ for _ in ()).throw(RuntimeError("died")))
        return real(self, **kw)

    monkeypatch.setattr(TenantBudgetsRepository, "_seed_pool_row", switch_then_seed)
    refused = world.spend(400)
    assert refused is not None          # the racing request itself is held to the prepaid balance
    assert world.row("2027-02") is None
    assert world.show()["kind"] == "prepaid"


def test_a_monthly_write_that_lost_to_a_prepaid_switch_does_not_undo_it(world, monkeypatch):
    from dynamo import TenantBudgetsRepository

    world.put(limit_usd_cents=500_00)
    real, switched = TenantBudgetsRepository.set_manual_limit, []

    def switch_meanwhile(self, **kw):
        out = real(self, **kw)
        if kw["period"] == "2027-01" and not switched:
            switched.append(True)
            world.put(kind="prepaid", total_usd_cents=10_00)
        return out

    monkeypatch.setattr(TenantBudgetsRepository, "set_manual_limit", switch_meanwhile)
    r = world.client.put(f"/api/mvp/admin/tenants/{world.tid}/pool-budget",
                         json={"limit_usd_cents": 900_00})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["type"] == "tenant_is_prepaid"
    assert world.show()["kind"] == "prepaid"
    assert world.spend(400) is not None
