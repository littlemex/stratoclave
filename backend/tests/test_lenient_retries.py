"""A throttled stream is retried with back-off instead of failing, a cooled-down
only target is still tried, and a slow non-streaming GPT call is not cut early."""
from __future__ import annotations

import asyncio

import pytest
from botocore.exceptions import ClientError

from mvp import _openai_transport, provider_outcome
from mvp.routing import infrarouter as router
from mvp.routing.types import Chain, RouteRequest, Target

TARGET = Target(model_id="m", region="us-east-1", cost_tier=1, price_key="k")


def _error(code):
    return ClientError({"Error": {"Code": code}}, "ConverseStream")


@pytest.fixture
def upstream(monkeypatch):
    """`answers` are what successive attempts do; returns the delays slept."""
    state = {"answers": [], "delays": [], "calls": 0}

    async def attempt(_target, _payload):
        state["calls"] += 1
        answer = state["answers"].pop(0) if state["answers"] else "ok"
        if answer != "ok":
            raise _error(answer)
        return {"stream": iter([{"messageStart": {}}])}

    real_sleep = asyncio.sleep

    async def sleep(seconds, *a, **k):
        state["delays"].append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(router, "resolve_chain", lambda *a, **k: Chain(targets=(TARGET,)))
    monkeypatch.setattr(router, "_attempt_invoke", attempt)
    monkeypatch.setattr(router, "_cooldowns", {})
    monkeypatch.setattr(router, "_throttled", set())
    monkeypatch.setattr(router.random, "uniform", lambda _low, high: high)
    monkeypatch.setattr(router.asyncio, "sleep", sleep)
    return state


def _route():
    return asyncio.run(router.route_stream(RouteRequest(
        alias="a", payload={}, tenant_id="t", request_id="r")))


def test_the_defaults():
    assert router._THROTTLE_MAX_ATTEMPTS == 5
    assert (router._BASE_DELAY_S, router._MAX_DELAY_S) == (0.5, 8.0)
    assert router._MAX_RETRIES_PER_TARGET == 2  # a 5xx may have been billed
    assert _openai_transport.DEFAULT_NONSTREAM_READ_TIMEOUT == 95.0


def test_a_throttled_only_target_is_retried_with_growing_delays(upstream):
    upstream["answers"] = ["ThrottlingException"] * 4
    assert _route().target == TARGET
    assert upstream["calls"] == 5
    assert upstream["delays"] == [0.5, 1.0, 2.0, 4.0]


def test_the_attempts_are_bounded(upstream, monkeypatch):
    monkeypatch.setattr(router, "_THROTTLE_MAX_ATTEMPTS", 2)
    upstream["answers"] = ["ThrottlingException"] * 9
    with pytest.raises(ClientError):
        _route()
    assert upstream["calls"] == 2


def test_a_server_error_is_not_retried_more_than_before(upstream):
    upstream["answers"] = ["InternalServerException"] * 9
    with pytest.raises(ClientError):
        _route()
    assert upstream["calls"] == 2


def test_another_target_is_preferred_to_waiting(upstream, monkeypatch):
    other = Target(model_id="m", region="us-west-2", cost_tier=1, price_key="k")
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **k: Chain(targets=(TARGET, other)))
    upstream["answers"] = ["ThrottlingException"]
    assert _route().target == other and upstream["delays"] == []


def test_a_target_resting_after_a_throttle_is_still_tried(upstream):
    router._mark_cooldown(TARGET, throttled=True)
    assert _route().target == TARGET


def test_a_target_resting_after_another_failure_still_sheds_load(upstream):
    router._mark_cooldown(TARGET)
    with pytest.raises(RuntimeError, match="Chain exhausted") as refused:
        _route()
    assert upstream["calls"] == 0
    # Nothing was sent, so nothing may be kept for it.
    assert provider_outcome.classify_exception(refused.value) == provider_outcome.NOT_SUBMITTED


def test_resting_targets_are_each_tried_once_before_any_wait(upstream, monkeypatch):
    other = Target(model_id="m", region="us-west-2", cost_tier=1, price_key="k")
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **k: Chain(targets=(TARGET, other)))
    for target in (TARGET, other):
        router._mark_cooldown(target, throttled=True)
    upstream["answers"] = ["ThrottlingException"]
    assert _route().target == other and upstream["delays"] == []


def test_the_delays_are_jittered(monkeypatch):
    monkeypatch.setattr(router.random, "uniform", lambda low, _high: low)
    assert [router._backoff(n) for n in (1, 2, 5, 9)] == [0.25, 0.5, 4.0, 4.0]


@pytest.mark.parametrize("value, expected", [("9", 9), ("0", 5), ("x", 5), (None, 5)])
def test_the_throttle_attempts_setting(value, expected, monkeypatch):
    if value is None:
        monkeypatch.delenv("STRATOCLAVE_THROTTLE_MAX_ATTEMPTS", raising=False)
    else:
        monkeypatch.setenv("STRATOCLAVE_THROTTLE_MAX_ATTEMPTS", value)
    assert router._positive_int("STRATOCLAVE_THROTTLE_MAX_ATTEMPTS", 5) == expected
