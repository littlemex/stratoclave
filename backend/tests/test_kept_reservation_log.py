"""#407: a reservation kept for a call of unknown cost can be traced to whose it is."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ReadTimeoutError

from mvp import _money


@pytest.mark.parametrize("retention, returned", [("1", False), ("0", True)])
def test_the_line_names_the_user_the_tenant_and_the_amount(
        monkeypatch, caplog, retention, returned):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", retention)
    hold = _money.Hold(
        asserted_task_tag=None,
        user=SimpleNamespace(user_id="u-407", org_id="t-407"),
        tenants_repo=MagicMock(pool_budget_active=False), reservation=2500, model_id="m", route="messages",
        settle=lambda **_kw: None, release=lambda _c: None)
    hold.provider_call_starting()
    with caplog.at_level(logging.INFO, logger="mvp._money"):
        hold.claim_unobserved(
            exc=ReadTimeoutError(endpoint_url="https://example.com")).run()
    record = next(r for r in caplog.records if r.getMessage() == "provider_attempt_failed")
    assert (record.user_id, record.tenant_id, record.reservation_tokens) == (
        "u-407", "t-407", 2500)
    assert record.reservation_returned is returned
