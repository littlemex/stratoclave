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


def test_a_pin_refusal_does_not_assume_the_caller_set_the_pin():
    """The gateway's own routing pins models too."""
    message = _pipeline._err_403("model_pin_not_allowed", model="m").detail["message"]
    assert "if you sent a model pin" in message


def test_nothing_servable_on_the_route_is_not_reported_as_a_disallowed_model():
    detail = _pipeline._err_403(MODEL_NOT_ALLOWED, model="m", unservable=True).detail
    assert detail["reason"] == MODEL_NOT_ALLOWED
    assert "can be served on this route" in detail["message"]
