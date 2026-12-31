"""An administrator can put a removed member back (the archived row is made active again)."""
from __future__ import annotations

from tests.test_api_key_derive_models import env  # noqa: F401 (fixture)


def test_an_archived_member_is_made_active_again_with_the_role_given(env):  # noqa: F811
    from dynamo import UserTenantsRepository

    members = UserTenantsRepository()
    members.ensure(user_id="u-back", tenant_id="t-back", total_credit=10)
    assert members.archive_membership(user_id="u-back", tenant_id="t-back")

    row = members.ensure(user_id="u-back", tenant_id="t-back", role="team_lead", total_credit=7,
                         allow_resurrection=True)

    assert (row["status"], row["role"], int(row["total_credit"]), int(row["credit_used"])) == ("active", "team_lead", 7, 0)
