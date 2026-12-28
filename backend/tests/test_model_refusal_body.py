"""A model refusal says which model was refused and what would change it (#408)."""
from __future__ import annotations

import pytest

from mvp import _pipeline
from mvp.eligibility import MODEL_NOT_ALLOWED, MODEL_NOT_ENTITLED, SCOPE_NOT_ALLOWED


@pytest.mark.parametrize("reason", [
    MODEL_NOT_ALLOWED, MODEL_NOT_ENTITLED, SCOPE_NOT_ALLOWED, "model_pin_not_allowed",
])
def test_the_body_names_the_model_and_the_way_out(reason):
    detail = _pipeline._err_403(reason, model="claude-x").detail
    assert (detail["type"], detail["reason"], detail["model"]) == (
        "forbidden", reason, "claude-x")
    assert "claude-x" in detail["message"]


def test_a_refusal_that_is_not_about_a_model_is_unchanged():
    assert _pipeline._err_403("identity_not_provisioned").detail == {
        "type": "forbidden", "reason": "identity_not_provisioned"}


def test_every_model_refusal_passes_the_model():
    import inspect
    import re

    calls = re.findall(r"raise _err_403\(([^)]*)\)", inspect.getsource(_pipeline))
    assert [c for c in calls
            if "identity_not_provisioned" not in c and "model=" not in c] == []
