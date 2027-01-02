"""#524 review: failure logging and status, key budgets with unobserved holds off,
the retry header when settling itself fails, listings, and throttle backoff."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import logging
import re

import pytest

from tests.embeddings_fixtures import (  # noqa: F401 — `env` is a fixture
    BEDROCK_ID,
    INVALID,
    MODEL,
    THROTTLED,
    TIMEOUT,
    env,
    ok,
    price,
    seed_pool,
    usage_rows,
)
from tests.test_embeddings_money import (  # noqa: F401 — `key_env` is a fixture
    _api_key,
    _bound,
    _one_at_a_time,
    key_env,
    put_admin,
)


def _failure_lines(caplog):
    plain = (re.sub(r"\x1b\[[0-9;]*m", "", r.getMessage()) for r in caplog.records)
    return [line for line in plain if "embeddings_request_failed" in line]


@pytest.mark.parametrize("third,code,unknown", [
    (INVALID, "ValidationException", 0), (TIMEOUT, "", 1)], ids=["rejected", "timeout"])
def test_a_failed_request_is_logged_once_and_its_row_marked(
        env, monkeypatch, caplog, third, code, unknown):
    _one_at_a_time(monkeypatch)
    caplog.set_level(logging.INFO, logger="mvp")
    seed_pool()
    env.bedrock.answer = lambda t, b: third if t[0] == "c" else ok(tokens=100)
    assert env.post(["a" * 10, "b" * 10, "c" * 10, "d" * 10]).status_code >= 400
    (line,) = _failure_lines(caplog)
    for part in ("error_code", code, "state", "sent", "succeeded", "unknown", "hold_id"):
        assert part in line, (part, line)
    plain = line.replace('"', "").replace("'", "")
    for field in ("sent: 3", "succeeded: 2", f"unknown: {unknown}"):
        assert field in plain or field.replace(": ", "=") in plain, line
    assert "SECRET-PROVIDER-TEXT" not in caplog.text
    (row,) = usage_rows()
    assert row["request_status"] == "failed"


def test_a_request_that_succeeds_is_neither_logged_nor_marked(env, caplog):
    caplog.set_level(logging.INFO, logger="mvp")
    assert env.post("a").status_code == 200
    assert _failure_lines(caplog) == []
    assert "request_status" not in usage_rows()[0]


def _key_used(headers):
    from dynamo import ApiKeysRepository, hash_api_key
    from mvp.routing import key_budget as kb

    item = ApiKeysRepository().get_by_hash(hash_api_key(headers["Authorization"][7:]))
    return int(kb.table().get_item(Key=kb.key(item["budget_id"]))["Item"]["used"])


@pytest.mark.parametrize("first_succeeds", [True, False])
def test_with_holds_off_an_unknown_calls_bound_stays_on_the_key_budget(
        key_env, monkeypatch, first_succeeds):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "false")
    _one_at_a_time(monkeypatch)
    seed_pool()
    headers = _api_key(key_env, budget_microusd=10**9)
    texts = ["a" * 4000, "b" * 4000, "c" * 4000]
    texts = texts if first_succeeds else texts[1:]
    key_env.bedrock.answer = lambda t, b: TIMEOUT if t[0] == "b" else ok(tokens=1000)
    assert key_env.post(texts, headers=headers).status_code == 504
    reported = 1000 if first_succeeds else 0
    assert _key_used(headers) == price(reported + _bound("b" * 4000))
    from tests.embeddings_fixtures import credit_used, pool

    assert pool() == (0, price(reported)) and credit_used() == reported


def test_a_retry_is_forbidden_even_when_settling_the_fault_fails(env, monkeypatch):
    import mvp.embeddings as emb

    real = emb._fan_out

    def fan_out_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("injected")

    def boom(*args, **kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(emb, "_fan_out", fan_out_then_fail)
    monkeypatch.setattr(emb, "settle_reservation_and_log", boom)
    r = env.post("a")
    assert r.status_code == 500, r.text
    assert r.headers["x-should-retry"] == "false"
    assert r.json()["error"]["code"] == "internal_error"


def test_listings_ignore_a_users_chat_chain_for_embedding_models(env):
    assert put_admin(env, allowlist=[MODEL, "claude-opus-5"],
                     chain=["claude-opus-5"]).status_code == 200
    assert put_admin(env, user=True, chain=["claude-opus-5"]).status_code == 200
    listed = env.client.get("/v1/models?kind=embedding").json()["data"]
    assert MODEL in {m["id"] for m in listed}
    rates = env.client.get("/api/mvp/me/rates?kind=embedding").json()["rates"]
    assert MODEL in {m for row in rates for m in row["models"]}


def test_throttling_backs_off_for_seconds_within_the_window(env, monkeypatch):
    import mvp.embeddings as emb

    slept = []
    monkeypatch.setattr(emb, "_sleep", slept.append)
    env.bedrock.answer = lambda t, b: THROTTLED
    assert env.post("a").status_code == 429
    assert len(slept) == len(env.bedrock.calls) - 1 >= 4
    assert 11 <= sum(slept) <= 23


def test_a_backoff_never_crosses_the_submit_window(env, monkeypatch):
    import mvp.embeddings as emb

    now = [0.0]
    monkeypatch.setattr(emb, "_clock", lambda: now[0])

    def sleep(seconds):
        now[0] += seconds

    def answer(text, body):
        assert now[0] < emb.SUBMIT_CUTOFF_SECONDS
        now[0] += 25
        return THROTTLED

    monkeypatch.setattr(emb, "_sleep", sleep)
    env.bedrock.answer = answer
    assert env.post("a").status_code == 429
    assert now[0] < emb.TOTAL_BUDGET_SECONDS


def test_a_failed_request_stops_retrying_its_other_calls(env, monkeypatch):
    import time

    import mvp.embeddings as emb

    monkeypatch.setattr(emb, "_sleep", lambda s: time.sleep(0.3))
    env.bedrock.answer = lambda t, b: THROTTLED if t == "a" else INVALID
    assert env.post(["a", "b"]).status_code in (400, 429)
    assert sorted(env.bedrock.texts()) == ["a", "b"]


def test_an_invalid_input_is_reported_rather_than_another_inputs_throttle(env, caplog):
    """The 429 invites a retry that the invalid input can never pass."""
    caplog.set_level(logging.INFO, logger="mvp")
    env.bedrock.answer = lambda t, b: THROTTLED if t == "a" else INVALID
    r = env.post(["a", "b"])
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "provider_rejected_input"
    assert "input[1]" in r.json()["error"]["message"]
    (line,) = _failure_lines(caplog)
    assert "ValidationException" in line and "ThrottlingException" not in line


def test_a_response_that_cannot_be_rendered_is_logged_and_its_row_marked(env, caplog):
    caplog.set_level(logging.INFO, logger="mvp")
    # Finite, so the response parses, but too large to pack as float32.
    env.bedrock.answer = lambda t, b: ok(tokens=7, value=1e39)
    r = env.post("a", encoding_format="base64")
    assert r.status_code == 500, r.text
    assert r.headers["x-should-retry"] == "false"
    (line,) = _failure_lines(caplog)
    assert "failed_after_calls" in line and "not_submitted" not in line, line
    (row,) = usage_rows()
    assert row["request_status"] == "failed"
    assert int(row["input_tokens"]) == 7
