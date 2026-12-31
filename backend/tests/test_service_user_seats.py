"""A service user's membership takes no seat (#485): the pool follows people, and every path that moves a seat (hire,
departure, resurrection, tenant switch, the daily count) agrees on that."""
from __future__ import annotations

import pytest

from tests.test_api_key_derive_models import env  # noqa: F401 (fixture)

A, B = "seats-a", "seats-b"


@pytest.fixture
def world(env):  # noqa: F811
    from dynamo import TenantBudgetsRepository, UsersRepository, UserTenantsRepository
    from dynamo.tenant_budgets import current_period

    budgets, members = TenantBudgetsRepository(), UserTenantsRepository()
    for tenant in (A, B):
        budgets.create_seat_tracked_pool(tenant_id=tenant, period=current_period())
    for user in ("person", "robot"):
        UsersRepository().put_user(user_id=user, email=f"{user}@example.com", auth_provider="cognito",
                                   auth_provider_user_id=user, org_id=A, roles=["user"])

    def seats(tenant):
        row = budgets.get(tenant, current_period(), consistent_read=True)
        counted = members.active_membership_counts().get(tenant, 0)
        assert int(row["seat_count"]) == counted          # the row and the daily count say the same
        return counted, int(row["pool_limit_microusd"])
    return members, seats


def test_a_service_membership_adds_no_seat_and_no_money(world):
    members, seats = world
    members.ensure(user_id="person", tenant_id=A)
    one = seats(A)
    members.ensure(user_id="robot", tenant_id=A, seatless=True)
    assert seats(A) == one and one[0] == 1 and one[1] > 0
    assert members.archive_membership(user_id="robot", tenant_id=A)
    assert seats(A) == one
    members.ensure(user_id="robot", tenant_id=A, allow_resurrection=True)     # re-added without saying again
    assert seats(A) == one


def test_it_stays_seatless_where_it_moves_and_a_person_still_counts(world):
    members, seats = world
    members.ensure(user_id="robot", tenant_id=A, seatless=True)
    members.ensure(user_id="person", tenant_id=A)
    members.switch_tenant(user_id="robot", old_tenant_id=A, new_tenant_id=B)
    assert (seats(A)[0], seats(B)) == (1, (0, 0))
    members.switch_tenant(user_id="person", old_tenant_id=A, new_tenant_id=B)
    assert (seats(A)[0], seats(B)[0]) == (0, 1)


def test_the_admin_route_takes_the_kind():
    from pydantic import ValidationError

    from mvp.admin_users import CreateUserRequest

    assert CreateUserRequest(email="r@example.com").kind == "person"
    assert CreateUserRequest(email="r@example.com", kind="service").kind == "service"
    with pytest.raises(ValidationError):
        CreateUserRequest(email="r@example.com", kind="robot")


@pytest.mark.parametrize("kind, added", [("service", 0), ("person", 1)])
def test_the_route_gives_a_service_user_no_seat_and_records_the_kind(world, monkeypatch, kind, added):
    from mvp import admin_users
    from mvp.deps import AuthenticatedUser

    _, seats = world

    class _Cognito:
        def admin_create_user(self, **_):
            return {"User": {"Attributes": [{"Name": "sub", "Value": "new-sub"}]}}

        def admin_set_user_password(self, **_):
            return {}

    audit = []
    monkeypatch.setattr(admin_users, "_require_user_pool_id", lambda: "pool")
    monkeypatch.setattr(admin_users, "_cognito_client", _Cognito)
    monkeypatch.setattr(admin_users, "TenantsRepository", lambda: type("T", (), {"get": lambda self, t: {"tenant_id": t}})())
    monkeypatch.setattr(admin_users, "log_audit_event", lambda **event: audit.append(event))
    before = seats(A)[0]
    actor = AuthenticatedUser(user_id="u", email="a@example.com", org_id=A, roles=["admin"], auth_kind="jwt",
                              key_scopes=None)
    admin_users.create_user(admin_users.CreateUserRequest(email="n@example.com", tenant_id=A, kind=kind), actor=actor)
    assert seats(A)[0] == before + added
    assert audit[-1]["details"]["kind"] == kind
