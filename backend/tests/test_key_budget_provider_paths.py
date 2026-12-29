# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
"""#347: what a capped key pays on EVERY path to a provider, however the call ends.

A call that was answered with usage costs that usage. A call the provider refused
before doing anything costs nothing. Every other ending — the call left and its
cost is unknown — costs the whole reservation.
"""
from __future__ import annotations

import json

import httpx
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from mvp.routing import infrarouter
from mvp.routing import key_budget as kb
from tests.test_api_key_derive_models import (  # noqa: F401
    USER,
    _auth,
    env,
)

BUDGET = 10**9
_USAGE = {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}
_OAI_USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def _converse_error(code, status):
    return ClientError({"Error": {"Code": code, "Message": "x"},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "Converse")


def _converse(outcome):
    def call(**_kwargs):
        if outcome == "refused":
            raise _converse_error("ValidationException", 400)
        if outcome == "server_error":
            raise _converse_error("InternalServerException", 500)
        if outcome == "broken":
            raise ReadTimeoutError(endpoint_url="https://example.com")
        out = {"output": {"message": {"role": "assistant", "content": [{"text": "a"}]}},
               "stopReason": "end_turn"}
        return {**out, "usage": _USAGE} if outcome == "ok" else out
    return call


def _converse_stream(outcome):
    def call(**kwargs):
        if outcome in ("refused", "server_error", "broken"):
            _converse(outcome)(**kwargs)

        def events():
            yield {"messageStart": {"role": "assistant"}}
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "a"}}}
            if outcome == "cut":
                raise ReadTimeoutError(endpoint_url="https://example.com")
            yield {"messageStop": {"stopReason": "end_turn"}}
            if outcome == "ok":
                yield {"metadata": {"usage": _USAGE}}
        return {"stream": events()}
    return call


def _sse(*events):
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events)


def _openai_body(path, stream, outcome):
    responses = path.endswith("responses")
    if not stream:
        if responses:
            body = {"id": "r", "status": "completed", "output": []}
            usage = {"input_tokens": 3, "output_tokens": 2}
        else:
            body = {"id": "c", "choices": [{"message": {"content": "a"}}]}
            usage = _OAI_USAGE
        if outcome == "ok":
            body["usage"] = usage
        if outcome == "bad_usage":
            body["usage"] = {"total": "?"}
        return httpx.Response(200, json=body)
    if responses:
        first = {"type": "response.created", "response": {"id": "r"}}
        done = {"type": "response.completed", "response": {"id": "r", "status": "completed"}}
        if outcome in ("ok", "bad_usage"):
            done["response"]["usage"] = (
                {"input_tokens": 3, "output_tokens": 2} if outcome == "ok" else {"total": "?"})
        end = {"cut": [], "error_frame": [{"type": "response.failed", "response": {"id": "r"}}]}
        events = [first, *end.get(outcome, [done])]
    else:
        first = {"choices": [{"delta": {"content": "a"}}]}
        tail = {"ok": [{"choices": [], "usage": _OAI_USAGE}, "[DONE]"],
                "bad_usage": [{"choices": [], "usage": {"total": "?"}}, "[DONE]"],
                "error_frame": [{"error": {"message": "x"}}],
                "cut": []}
        events = [first, *tail.get(outcome, ["[DONE]"])]
    return httpx.Response(200, text=_sse(*events), headers={"content-type": "text/event-stream"})


def _openai_handler(stream, outcome):
    def handle(request):
        if outcome == "refused":
            return httpx.Response(400, json={"error": {"message": "x"}})
        if outcome == "server_error":
            return httpx.Response(500, json={"error": {"message": "x"}})
        if outcome == "broken":
            raise httpx.ReadTimeout("x", request=request)
        return _openai_body(request.url.path, stream, outcome)
    return handle


def _install(env, monkeypatch, stream, outcome):
    import mvp._bedrock_clients as clients
    import mvp._openai_transport as transport
    import mvp.anthropic as anthropic_mod
    import mvp.chat_completions as chat_mod

    upstream = env.upstream
    upstream.converse.side_effect = _converse(outcome)
    upstream.converse_stream.side_effect = _converse_stream(outcome)
    for name in ("bedrock_runtime_client", "client_for_model", "deployment_client",
                 "bedrock_stream_client"):
        monkeypatch.setattr(clients, name, lambda *a, **k: upstream)
    monkeypatch.setattr(anthropic_mod, "_bedrock_client", lambda: upstream)
    monkeypatch.setattr(chat_mod, "deployment_client", lambda *a, **k: upstream)
    mock = httpx.MockTransport(_openai_handler(stream, outcome))
    base = "https://upstream.example/v1"
    monkeypatch.setattr(transport, "sync_client",
                        lambda *a: httpx.Client(transport=mock, base_url=base))
    monkeypatch.setattr(transport, "async_client",
                        lambda *a: httpx.AsyncClient(transport=mock, base_url=base))

    async def _headers_async(*_a):
        return {}

    monkeypatch.setattr(transport, "auth_headers", lambda *a: {})
    monkeypatch.setattr(transport, "auth_headers_async", _headers_async)


_PATHS = {
    "messages": ("/v1/messages", "widget-a"),
    "chat-converse": ("/v1/chat/completions", "widget-a"),
    "chat-openai": ("/v1/chat/completions", "widget-r"),
    "responses": ("/openai/v1/responses", "widget-r"),
}


def _outcomes(path, stream):
    out = ["ok", "refused", "server_error", "broken", "no_usage"]
    if stream:
        out.append("cut")
    if path in ("chat-openai", "responses"):
        out.append("bad_usage")
        if stream:
            out.append("error_frame")
    return out


_TABLE = [(p, s, o) for p in _PATHS for s in (False, True) for o in _outcomes(p, s)]


@pytest.mark.parametrize("retention", ["0", "1"], ids=["release", "retain"])
@pytest.mark.parametrize(
    "path, stream, outcome", _TABLE,
    ids=[f"{p}-{'stream' if s else 'plain'}-{o}" for p, s, o in _TABLE])
def test_what_the_key_pays(env, monkeypatch, path, stream, outcome, retention):
    from datetime import datetime, timedelta, timezone

    from dynamo import ApiKeysRepository

    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", retention)
    # A target left resting by an earlier case would be refused without a call.
    monkeypatch.setattr(infrarouter, "_cooldowns", {})
    item, plain = ApiKeysRepository().create(
        user_id=USER, name="capped", scopes=["messages:send", "responses:send"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        created_by=USER, budget_microusd=BUDGET)
    _install(env, monkeypatch, stream, outcome)
    reserved = []
    real = kb.build_reserve_txn_items
    monkeypatch.setattr(kb, "build_reserve_txn_items", lambda **kw: (
        reserved.append(kw["amount"]), real(**kw))[1])

    url, model = _PATHS[path]
    body = {"model": model, "stream": stream}
    if path == "responses":
        body.update(input="hi", max_output_tokens=4000)
    else:
        body.update(max_tokens=4000, messages=[{"role": "user", "content": "hi"}])
    env.client.post(url, headers=_auth(plain), json=body)

    assert reserved, "the request never reached the reservation"
    row = kb.table().get_item(Key=kb.key(item["budget_id"]), ConsistentRead=True)["Item"]
    used = int(row["used"])
    if outcome == "refused":
        assert used == 0
    elif outcome == "ok":
        assert 0 < used < reserved[0] / 10
    else:
        assert used == reserved[0]


def _capped():
    from datetime import datetime, timedelta, timezone

    from dynamo import ApiKeysRepository

    return ApiKeysRepository().create(
        user_id=USER, name="capped", scopes=["messages:send", "responses:send"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        created_by=USER, budget_microusd=BUDGET)


# (what each successive provider attempt does, what the key pays)
_SEQUENCES = {
    "500-then-throttled": (["server_error", "throttled", "throttled"], "all"),
    "500-then-invalid": (["server_error", "refused"], "all"),
    "500-then-ok": (["server_error", "ok"], "all"),
    "timeout-then-ok": (["broken", "ok"], "all"),
    "timeout-then-throttled": (["broken", "throttled"], "all"),
    "hang-then-ok": (["hang", "ok"], "all"),
    "throttled": (["throttled", "throttled"], "nothing"),
    "throttled-then-ok": (["throttled", "ok"], "actual"),
}


@pytest.mark.parametrize("name", _SEQUENCES)
def test_what_the_key_pays_across_retries_and_failover(env, monkeypatch, name):
    import threading

    import mvp.routing.infrarouter as router
    from mvp.routing.types import Target

    steps, pays = _SEQUENCES[name]
    item, plain = _capped()
    _install(env, monkeypatch, True, "ok")
    release = threading.Event()
    remaining = list(steps)

    def attempt(**kwargs):
        step = remaining.pop(0)
        if step == "throttled":
            raise _converse_error("ThrottlingException", 429)
        if step == "hang":
            release.wait(2)
            raise ReadTimeoutError(endpoint_url="https://example.com")
        return _converse_stream(step)(**kwargs)

    env.upstream.converse_stream.side_effect = attempt
    real_chain = router.resolve_chain

    def two_targets(*a, **kw):
        chain = real_chain(*a, **kw)
        first = chain.targets[0]
        other = Target(**{**first.__dict__, "region": "us-east-2"})
        return type(chain)(**{**chain.__dict__, "targets": type(chain.targets)([first, other])})

    monkeypatch.setattr(router, "resolve_chain", two_targets)
    monkeypatch.setattr(router, "_cooldowns", {})
    monkeypatch.setattr(router, "_THROTTLE_MAX_ATTEMPTS", 1)  # about money, not patience
    if "hang" in steps:
        monkeypatch.setattr(router, "_FIRST_EVENT_TIMEOUT_S", 0.3)
        monkeypatch.setattr(router, "_CHAIN_DEADLINE_S", 30.0)
    reserved = []
    real = kb.build_reserve_txn_items
    monkeypatch.setattr(kb, "build_reserve_txn_items", lambda **kw: (
        reserved.append(kw["amount"]), real(**kw))[1])

    env.client.post("/v1/messages", headers=_auth(plain), json={
        "model": "widget-a", "stream": True, "max_tokens": 4000,
        "messages": [{"role": "user", "content": "hi"}]})
    release.set()

    assert not remaining, "not every step was attempted"
    used = int(kb.table().get_item(
        Key=kb.key(item["budget_id"]), ConsistentRead=True)["Item"]["used"])
    if pays == "all":
        assert used == reserved[0]
    elif pays == "nothing":
        assert used == 0
    else:
        assert 0 < used < reserved[0] / 10


@pytest.mark.parametrize("usage, reported", [
    ({"prompt_tokens": 3, "completion_tokens": 2}, True),
    ({"prompt_tokens": 3}, False),
    ({"completion_tokens": 2}, False),
    ({"total_tokens": 5}, False),
    ({"prompt_tokens": None, "completion_tokens": 2}, False),
])
def test_the_self_hosted_translation_invents_no_token_count(usage, reported):
    from mvp.serving.vllm import _translate_sse

    text = _sse({"choices": [{"delta": {"content": "a"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": usage}, "[DONE]")
    events = list(_translate_sse(httpx.Response(200, text=text)))
    assert any("metadata" in e for e in events) is reported


@pytest.mark.parametrize("steps, kept", [
    (["server_error", "throttled", "throttled"], True),
    (["throttled", "throttled"], False),
])
def test_the_router_reports_an_unobserved_attempt_to_the_hold(env, monkeypatch, steps, kept):
    """Any key, capped or not: the pool's reservation follows the same rule."""
    import mvp._money as money
    import mvp.routing.infrarouter as router
    from mvp.routing.types import Target

    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    _, plain = _capped()
    _install(env, monkeypatch, True, "ok")
    remaining = list(steps)

    def attempt(**_kwargs):
        step = remaining.pop(0)
        if step == "throttled":
            raise _converse_error("ThrottlingException", 429)
        raise _converse_error("InternalServerException", 500)

    env.upstream.converse_stream.side_effect = attempt
    real_chain = router.resolve_chain

    def two_targets(*a, **kw):
        chain = real_chain(*a, **kw)
        first = chain.targets[0]
        other = Target(**{**first.__dict__, "region": "us-east-2"})
        return type(chain)(**{**chain.__dict__, "targets": type(chain.targets)([first, other])})

    monkeypatch.setattr(router, "resolve_chain", two_targets)
    monkeypatch.setattr(router, "_cooldowns", {})
    monkeypatch.setattr(router, "_THROTTLE_MAX_ATTEMPTS", 1)  # about money, not patience
    held = []
    real = money.Hold._keep_reservation
    monkeypatch.setattr(money.Hold, "_keep_reservation",
                        lambda self, state: (held.append(state), real(self, state))[1])

    env.client.post("/v1/messages", headers=_auth(plain), json={
        "model": "widget-a", "stream": True, "max_tokens": 4000,
        "messages": [{"role": "user", "content": "hi"}]})

    assert not remaining and bool(held) is kept


@pytest.mark.parametrize("last, held_states", [("ok", 0), ("throttled", 1)])
def test_an_uncapped_key_after_an_unobserved_attempt(env, monkeypatch, last, held_states):
    """A key with no cap: a success ends as usual, a failure keeps the reservation."""
    from datetime import datetime, timedelta, timezone

    import mvp._money as money
    import mvp.routing.infrarouter as router
    from dynamo import ApiKeysRepository
    from mvp.routing.types import Target

    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    _, plain = ApiKeysRepository().create(
        user_id=USER, name="uncapped", scopes=["messages:send"],
        expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        created_by=USER)
    _install(env, monkeypatch, True, "ok")
    remaining = ["server_error", "throttled", last] if last == "throttled" else ["server_error", "ok"]

    def attempt(**kwargs):
        step = remaining.pop(0)
        if step == "throttled":
            raise _converse_error("ThrottlingException", 429)
        return _converse_stream(step)(**kwargs)

    env.upstream.converse_stream.side_effect = attempt
    real_chain = router.resolve_chain

    def two_targets(*a, **kw):
        chain = real_chain(*a, **kw)
        first = chain.targets[0]
        other = Target(**{**first.__dict__, "region": "us-east-2"})
        return type(chain)(**{**chain.__dict__, "targets": type(chain.targets)([first, other])})

    monkeypatch.setattr(router, "resolve_chain", two_targets)
    monkeypatch.setattr(router, "_cooldowns", {})
    monkeypatch.setattr(router, "_THROTTLE_MAX_ATTEMPTS", 1)  # about money, not patience
    held = []
    real = money.Hold._keep_reservation
    monkeypatch.setattr(money.Hold, "_keep_reservation",
                        lambda self, state: (held.append(state), real(self, state))[1])

    r = env.client.post("/v1/messages", headers=_auth(plain), json={
        "model": "widget-a", "stream": True, "max_tokens": 4000,
        "messages": [{"role": "user", "content": "hi"}]})

    assert r.status_code == 200 and not remaining
    assert len(held) == held_states
