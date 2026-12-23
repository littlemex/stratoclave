"""Hybrid serving (self-hosted vLLM) seam — P0.

Proves the seam is correct AND that it is inert with the flag off:

  * flag OFF  => `_attempt_invoke` never touches the vLLM branch and calls the
    Bedrock client, byte-for-byte the old path (differential guard);
  * catalog   => a vLLM entry expands to exactly ONE self-hosted target (no
    cross-region fan-out);
  * servability => a vLLM entry is unservable unless the flag is on AND its
    endpoint_key is in the operator allowlist (SSRF guard);
  * SSE translation => an OpenAI chat.completions stream becomes the SAME
    Bedrock event dicts `normalized_events` consumes, incl. the 4-key usage
    metadata with cache fields hard-zero;
  * exception taxonomy => connect/5xx/timeout -> FAILOVER-classed exceptions;
    4xx -> FATAL-classed; a clean 200 with no usage yields no metadata event;
  * cleanup => the HTTP response is closed on abandonment.

No GPU and no real vLLM: the SSE is fed from in-memory fakes.
"""
from __future__ import annotations

import json

import pytest

from mvp import _bedrock_clients
from mvp.routing import chains
from mvp.routing.classify import classify
from mvp.routing.types import Disposition, Target
from mvp.serving import vllm


# --------------------------------------------------------------------------
# Read/connect timeout (first-event budget symmetry with Bedrock)
# --------------------------------------------------------------------------

def test_vllm_timeouts_are_derived_from_bedrocks_own_budget_not_a_second_number():
    """These used to be an independently-chosen 2.0/8.0 pair, short enough
    that a real (non-trivial) self-hosted model's first token under load
    could exceed it and fail over as if the endpoint were dead. They must
    track `_bedrock_clients`'s own constants -- the same documented
    "longest plausible silent stretch before a first token" the router's own
    `_FIRST_EVENT_TIMEOUT_S` derives from -- rather than hold a second, independent
    copy that can silently drift back to something too short."""
    assert vllm._CONNECT_TIMEOUT_S == float(_bedrock_clients.CONNECT_TIMEOUT_SECONDS)
    assert vllm._READ_TIMEOUT_S == float(_bedrock_clients.READ_TIMEOUT_SECONDS)
    # Not merely equal by coincidence of two small literals: both must be
    # the real, nontrivial production budget (minutes, not single-digit
    # seconds) for this assertion to mean what it says.
    assert vllm._READ_TIMEOUT_S >= 60.0


def test_the_real_constructed_client_actually_carries_the_new_timeouts(monkeypatch):
    """The assertions above compare two MODULE-LEVEL CONSTANTS to each other --
    they would still pass even if `_client_for` never read `_CONNECT_TIMEOUT_S`/
    `_READ_TIMEOUT_S` at all (a copy/paste typo using a literal instead of the
    name, say). This drives the real `_client_for` -- the one function every
    vLLM call site actually gets its `httpx.Client` from -- and reads the
    `httpx.Timeout` it built, so a drift between "the constant is right" and
    "the constant is USED" fails here instead of silently shipping."""
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    vllm.reset_for_test()
    client, _base = vllm._client_for("vllm-primary")
    try:
        assert client.timeout.connect == float(_bedrock_clients.CONNECT_TIMEOUT_SECONDS)
        assert client.timeout.read == float(_bedrock_clients.READ_TIMEOUT_SECONDS)
    finally:
        vllm.reset_for_test()


# --------------------------------------------------------------------------
# Endpoint allowlist / servability (SSRF guard)
# --------------------------------------------------------------------------

def test_endpoint_unservable_when_flag_off(monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    vllm.reset_for_test()
    assert vllm.hybrid_serving_enabled() is False
    assert vllm.endpoint_is_servable("vllm-primary") is False


def test_endpoint_servable_only_with_flag_and_allowlisted_key(monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    vllm.reset_for_test()
    assert vllm.endpoint_is_servable("vllm-primary") is True
    # A key NOT in the allowlist is never servable — no URL can be invented.
    assert vllm.endpoint_is_servable("evil-key") is False
    assert vllm.endpoint_is_servable(None) is False


def test_endpoints_rejects_non_http_and_malformed(monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    # file:// scheme is dropped (SSRF); a non-JSON value yields an empty map.
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"bad": "file:///etc/passwd", "ok": "http://h:8000"}))
    vllm.reset_for_test()
    assert vllm.endpoints() == {"ok": "http://h:8000"}
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", "not json")
    vllm.reset_for_test()
    assert vllm.endpoints() == {}


def test_vllm_endpoints_deprecated_bare_name_is_honoured_as_fallback(monkeypatch):
    """The old, unnamespaced `VLLM_ENDPOINTS` still works when the new name is
    unset, so an un-migrated deployment does not lose its allowlist on
    upgrade — but the new name always wins when both are set."""
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.delenv("STRATOCLAVE_VLLM_ENDPOINTS", raising=False)
    monkeypatch.setenv("VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://legacy:8000"}))
    vllm.reset_for_test()
    assert vllm.endpoints() == {"vllm-primary": "http://legacy:8000"}

    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://new:8000"}))
    vllm.reset_for_test()
    assert vllm.endpoints() == {"vllm-primary": "http://new:8000"}  # new name wins


def test_vllm_endpoints_deprecated_bare_name_warns(monkeypatch):
    """Using the deprecated bare name logs a deprecation warning. Unlike the
    codex flag, this is not read at request time (the parsed map is cached by
    `endpoints()`/`reset_for_test()`), so no separate once-per-process guard
    is needed here — the cache itself makes `_load_endpoints()` run rarely."""
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.delenv("STRATOCLAVE_VLLM_ENDPOINTS", raising=False)
    monkeypatch.setenv("VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://legacy:8000"}))
    vllm.reset_for_test()

    calls: list[str] = []
    monkeypatch.setattr(vllm.logger, "warning", lambda event, **kw: calls.append(event))
    assert vllm.endpoints() == {"vllm-primary": "http://legacy:8000"}
    assert calls == ["vllm_endpoints_env_deprecated"]

    # Setting only the new name never warns.
    calls.clear()
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://new:8000"}))
    vllm.reset_for_test()
    assert vllm.endpoints() == {"vllm-primary": "http://new:8000"}
    assert calls == []


# --------------------------------------------------------------------------
# Catalog gate: vLLM entry -> exactly one self-hosted target
# --------------------------------------------------------------------------

def _vllm_registry():
    from mvp.models import ModelEntry

    return (
        ModelEntry(
            provider="openai", bedrock_model_id="vllm-llama-3", bedrock_region="",
            aliases=("vllm-llama-3",), wire_protocol="messages",
            pricing_key="vllm", served_by="vllm", endpoint_key="vllm-primary",
        ),
    )


def test_vllm_entry_expands_to_single_self_hosted_target(monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    monkeypatch.setattr("mvp.models._REGISTRY", _vllm_registry())
    # The alias and id maps a resolver reads are served from a composed cache
    # seeded from the registry, so patching the registry alone leaves the cache
    # holding the bundled entries. Drop it so this test's registry is the one in
    # force.
    __import__("mvp.models", fromlist=["x"]).invalidate_composed_registry()
    vllm.reset_for_test()
    chains.reset_catalog()
    cat = chains.get_catalog()
    targets = cat["vllm-llama-3"]
    assert len(targets) == 1  # NO cross-region fan-out
    t = targets[0]
    assert t.served_by == "vllm"
    assert t.region == "self-hosted"
    assert t.endpoint_key == "vllm-primary"
    chains.reset_catalog()


def test_vllm_registry_requires_endpoint_key():
    from mvp.models import ModelEntry, _validate_registry

    bad = (
        ModelEntry(
            provider="openai", bedrock_model_id="vllm-x", bedrock_region="",
            aliases=("vllm-x",), wire_protocol="messages",
            served_by="vllm", endpoint_key=None,
        ),
    )
    with pytest.raises(ValueError, match="endpoint_key"):
        _validate_registry(bad)


# --------------------------------------------------------------------------
# _attempt_invoke differential: flag OFF => Bedrock path, vLLM branch dead
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_attempt_invoke_flag_off_uses_bedrock(monkeypatch):
    # Low-level defense-in-depth: even if a vLLM target somehow reached
    # _attempt_invoke with the flag off, it must NOT enter the vLLM branch. (At
    # the SYSTEM level a vLLM entry never even gets catalogued when the flag is
    # off — see test_vllm_entry_not_catalogued_when_flag_off — so this target is
    # unreachable in practice; this pins the guard anyway.)
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    vllm.reset_for_test()
    from mvp.routing import infrarouter

    called = {"bedrock": False, "vllm": False}

    class _FakeClient:
        def converse_stream(self, **kw):
            called["bedrock"] = True
            return {"stream": iter([])}

    monkeypatch.setattr(infrarouter, "bedrock_client", lambda region: _FakeClient())
    monkeypatch.setattr(vllm, "vllm_invoke", lambda *a, **k: called.__setitem__("vllm", True))

    target = Target(model_id="vllm-x", region="self-hosted", served_by="vllm",
                    endpoint_key="vllm-primary")
    await infrarouter._attempt_invoke(target, {"messages": []})
    assert called["bedrock"] is True
    assert called["vllm"] is False


def test_vllm_entry_not_catalogued_when_flag_off(monkeypatch):
    # SYSTEM-level flag-off inertness: a vLLM registry entry must NOT appear in
    # the routing catalog at all when hybrid serving is off, so a client naming
    # it cannot route a bogus "self-hosted" region into the Bedrock client — it
    # simply resolves as an unknown model.
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    monkeypatch.setattr("mvp.models._REGISTRY", _vllm_registry())
    # The alias and id maps a resolver reads are served from a composed cache
    # seeded from the registry, so patching the registry alone leaves the cache
    # holding the bundled entries. Drop it so this test's registry is the one in
    # force.
    __import__("mvp.models", fromlist=["x"]).invalidate_composed_registry()
    vllm.reset_for_test()
    chains.reset_catalog()
    cat = chains.get_catalog()
    assert "vllm-llama-3" not in cat
    chains.reset_catalog()


def test_vllm_entry_not_catalogued_when_key_not_allowlisted(monkeypatch):
    # Flag on but the endpoint_key is NOT in STRATOCLAVE_VLLM_ENDPOINTS => still unservable
    # (SSRF guard: no invented URL), so still absent from the catalog.
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"other-key": "http://h:8000"}))
    monkeypatch.setattr("mvp.models._REGISTRY", _vllm_registry())
    # The alias and id maps a resolver reads are served from a composed cache
    # seeded from the registry, so patching the registry alone leaves the cache
    # holding the bundled entries. Drop it so this test's registry is the one in
    # force.
    __import__("mvp.models", fromlist=["x"]).invalidate_composed_registry()
    vllm.reset_for_test()
    chains.reset_catalog()
    cat = chains.get_catalog()
    assert "vllm-llama-3" not in cat
    chains.reset_catalog()


def test_vllm_pin_rejected_400_when_flag_off(monkeypatch):
    # A client x-sc-model-pin naming a vLLM model must be rejected (400
    # unservable) pre-reserve when the flag is off — never routed with a bogus
    # region. _validate_model_pin is the pre-reserve gate.
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    monkeypatch.setattr("mvp.models._REGISTRY", _vllm_registry())
    # The alias and id maps a resolver reads are served from a composed cache
    # seeded from the registry, so patching the registry alone leaves the cache
    # holding the bundled entries. Drop it so this test's registry is the one in
    # force.
    __import__("mvp.models", fromlist=["x"]).invalidate_composed_registry()
    vllm.reset_for_test()
    from fastapi import HTTPException

    from mvp import _pipeline
    from mvp.routing.model_resolver import RoutingConfig

    # C6: `_validate_model_pin` grew a `user_cfg` positional (between
    # `tenant_cfg` and `wire_protocol`) and a keyword-only `tenant_id`, so
    # eligibility can be consulted at this call site too. Servability is
    # checked BEFORE eligibility (this test's own 400 fires there), so
    # neither new parameter's VALUE matters here -- only that both are
    # supplied in the new shape.
    with pytest.raises(HTTPException) as ei:
        _pipeline._validate_model_pin(
            "vllm-llama-3", RoutingConfig(), None, "messages", tenant_id="hybrid-serving-test-tenant",
        )
    assert ei.value.status_code == 400
    assert ei.value.detail["reason"] == "invalid_model_pin"


@pytest.mark.asyncio
async def test_attempt_invoke_flag_on_uses_vllm_for_vllm_target(monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    vllm.reset_for_test()
    from mvp.routing import infrarouter

    called = {"bedrock": False, "vllm": False}
    monkeypatch.setattr(infrarouter, "bedrock_client",
                        lambda region: (_ for _ in ()).throw(AssertionError("bedrock hit")))
    monkeypatch.setattr(vllm, "vllm_invoke",
                        lambda t, p: called.__setitem__("vllm", True) or {"stream": iter([])})

    target = Target(model_id="vllm-x", region="self-hosted", served_by="vllm",
                    endpoint_key="vllm-primary")
    await infrarouter._attempt_invoke(target, {"messages": []})
    assert called["vllm"] is True

    # A bedrock target with the flag on still goes to Bedrock.
    monkeypatch.setattr(infrarouter, "bedrock_client",
                        lambda region: type("C", (), {"converse_stream": lambda self, **k: called.__setitem__("bedrock", True) or {"stream": iter([])}})())
    await infrarouter._attempt_invoke(Target(model_id="m", region="us-east-1"), {"messages": []})
    assert called["bedrock"] is True


# --------------------------------------------------------------------------
# Converse -> OpenAI payload translation
# --------------------------------------------------------------------------

def test_converse_to_openai_maps_system_and_inference():
    payload = {
        "system": [{"text": "be terse"}],
        "messages": [{"role": "user", "content": [{"text": "hi"}]}],
        "inferenceConfig": {"maxTokens": 64, "temperature": 0.2, "topP": 0.9,
                            "stopSequences": ["X"]},
    }
    out = vllm._converse_to_openai("vllm-llama-3", payload)
    assert out["model"] == "vllm-llama-3"
    assert out["stream"] is True
    assert out["stream_options"] == {"include_usage": True}
    assert out["messages"][0] == {"role": "system", "content": "be terse"}
    assert out["messages"][1] == {"role": "user", "content": "hi"}
    assert out["max_tokens"] == 64
    assert out["temperature"] == 0.2
    assert out["top_p"] == 0.9
    assert out["stop"] == ["X"]


def test_converse_to_openai_rejects_tool_config_instead_of_silently_dropping_it():
    """A `toolConfig` key means the CALLER asked for tool use. There is no
    pre-reserve filter anywhere in `models.py`/`chains.py` that inspects a
    REQUEST's own `tools` and makes a vLLM entry unservable for carrying them
    -- only this function's own check does, so this is the one place in the
    whole vLLM path a tool-bearing request is rejected rather than silently
    answered as plain text with the tools quietly discarded."""
    payload = {
        "messages": [{"role": "user", "content": [{"text": "hi"}]}],
        "toolConfig": {"tools": [{"toolSpec": {"name": "get_weather"}}]},
    }
    with pytest.raises(vllm.VllmClientError, match="tool use"):
        vllm._converse_to_openai("vllm-llama-3", payload)


def test_converse_to_openai_rejects_non_text_content_blocks_instead_of_emitting_them_as_empty():
    """A `toolUse`/`toolResult` block from an earlier turn of an agentic loop
    can appear even when the CURRENT request's own top-level `tools` is
    absent (the check above only catches a request that currently declares
    `tools`). Silently rendering it as empty text would make that turn's real
    content vanish without a trace -- the same shape of defect C13.1 names
    for a dropped parameter -- so it is rejected instead."""
    payload = {
        "messages": [{"role": "assistant", "content": [
            {"toolUse": {"toolUseId": "t1", "name": "get_weather", "input": {}}},
        ]}],
    }
    with pytest.raises(vllm.VllmClientError, match="non-text content"):
        vllm._converse_to_openai("vllm-llama-3", payload)


def test_converse_to_openai_still_accepts_plain_text_only_messages():
    """The two rejections above must not have widened into rejecting the
    ordinary case this function exists to serve."""
    payload = {"messages": [{"role": "user", "content": [{"text": "hi"}]}]}
    out = vllm._converse_to_openai("vllm-llama-3", payload)
    assert out["messages"] == [{"role": "user", "content": "hi"}]


def test_converse_to_openai_drops_cache_point_blocks_instead_of_rejecting_them():
    """A `cachePoint` block is a zero-byte prompt-cache marker -- Anthropic's
    `cache_control` becomes exactly this, ALONGSIDE the text block it marks,
    in `anthropic.py`'s Messages->Converse translation. It carries no
    content of its own, so treating it as a `toolUse`/image-shaped non-text
    block (and rejecting an otherwise ordinary text-only request for it)
    would be a false positive, not the C13.1 protection the rejection
    above exists for."""
    payload = {"messages": [{"role": "user", "content": [
        {"text": "remember this"}, {"cachePoint": {"type": "default"}},
    ]}]}
    out = vllm._converse_to_openai("vllm-llama-3", payload)
    assert out["messages"] == [{"role": "user", "content": "remember this"}]


def test_converse_to_openai_drops_reasoning_content_blocks_instead_of_rejecting_them():
    """A `reasoningContent` block is a PRIOR turn's thinking echoed back for
    conversation history, not new content the caller is asking this request
    to use -- the visible answer from that same turn is its own separate
    `text` block and must survive; only the hidden reasoning trace is
    dropped, since this endpoint has no thinking mode to replay it into."""
    payload = {"messages": [{"role": "assistant", "content": [
        {"reasoningContent": {"reasoningText": {"text": "2+2 is 4"}}},
        {"text": "4"},
    ]}]}
    out = vllm._converse_to_openai("vllm-llama-3", payload)
    assert out["messages"] == [{"role": "assistant", "content": "4"}]


# --------------------------------------------------------------------------
# SSE translation -> Bedrock event dicts
# --------------------------------------------------------------------------

class _FakeResp:
    """Minimal stand-in for httpx.Response.iter_lines() + close()."""

    def __init__(self, lines, status=200):
        self._lines = lines
        self.status_code = status
        self.closed = False

    def iter_lines(self):
        yield from self._lines

    def close(self):
        self.closed = True


def _sse(*objs):
    return [f"data: {json.dumps(o)}" for o in objs] + ["data: [DONE]"]


def test_translate_sse_happy_path_with_usage():
    resp = _FakeResp(_sse(
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5}},
    ))
    events = list(vllm._translate_sse(resp))
    assert events[0] == {"messageStart": {"role": "assistant"}}
    # text deltas present
    texts = [e["contentBlockDelta"]["delta"]["text"] for e in events
             if "contentBlockDelta" in e]
    assert texts == ["Hel", "lo"]
    stop = next(e for e in events if "messageStop" in e)
    assert stop["messageStop"]["stopReason"] == "end_turn"
    meta = next(e for e in events if "metadata" in e)
    usage = meta["metadata"]["usage"]
    assert usage == {"inputTokens": 12, "outputTokens": 5,
                     "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0}
    assert resp.closed is True


def test_translate_sse_missing_usage_emits_no_metadata():
    resp = _FakeResp(_sse(
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
    ))
    events = list(vllm._translate_sse(resp))
    assert not any("metadata" in e for e in events)  # finalizer settles at reserve
    stop = next(e for e in events if "messageStop" in e)
    assert stop["messageStop"]["stopReason"] == "max_tokens"
    assert resp.closed is True


def test_translate_sse_empty_stream_raises_failover():
    resp = _FakeResp(["data: [DONE]"])
    with pytest.raises(RuntimeError, match="empty stream"):
        list(vllm._translate_sse(resp))
    # empty-stream RuntimeError is classified FAILOVER by the existing branch
    assert classify(RuntimeError("empty stream: vllm"),
                    Target(model_id="m", region="self-hosted")) == Disposition.FAILOVER
    assert resp.closed is True


def test_translate_sse_malformed_frame_raises_connectionerror():
    resp = _FakeResp(["data: {not json"])
    with pytest.raises(ConnectionError):
        list(vllm._translate_sse(resp))
    assert resp.closed is True


def test_translate_sse_malformed_usage_numeric_fails_over_not_fatal():
    # A non-numeric usage field must NOT raise a raw ValueError/TypeError (which
    # classify() would map to FATAL=500); it must become a FAILOVER-classed
    # ConnectionError so a misbehaving self-hosted endpoint fails over cleanly.
    resp = _FakeResp(_sse(
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": "n/a", "completion_tokens": 5}},
    ))
    with pytest.raises(ConnectionError):
        list(vllm._translate_sse(resp))
    assert classify(ConnectionError("vllm malformed usage chunk: x"),
                    Target(model_id="m", region="self-hosted")) == Disposition.FAILOVER
    assert resp.closed is True


# --------------------------------------------------------------------------
# Exception taxonomy: vLLM boundary errors classify to the right disposition
# --------------------------------------------------------------------------

@pytest.mark.parametrize("exc,expected", [
    (ConnectionError("vllm 503"), Disposition.FAILOVER),
    (TimeoutError("vllm read timeout"), Disposition.FAILOVER),
    (OSError("connreset"), Disposition.FAILOVER),
    (vllm.VllmClientError("vllm 400"), Disposition.FATAL),
])
def test_vllm_exceptions_classify_correctly(exc, expected):
    assert classify(exc, Target(model_id="m", region="self-hosted")) == expected


# --------------------------------------------------------------------------
# `VllmClientError.status_code` and the billing classification that reads it
# (`provider_outcome.classify_exception`). The routing classifier above
# (FATAL vs FAILOVER) answers a DIFFERENT question -- whether to fail over --
# from the money classifier here, which answers what a failed attempt obliges
# the pool to hold.
# --------------------------------------------------------------------------

def test_vllm_client_error_defaults_status_code_to_400():
    """Every site that raises this WITHOUT reading a real response
    (`_converse_to_openai`'s tool/non-text checks, an unknown endpoint_key)
    is itself a request-shaped refusal that never reached the wire -- 400 is
    the right default for all of them, not a placeholder."""
    assert vllm.VllmClientError("vllm: tool use is not supported").status_code == 400


def test_vllm_client_error_carries_the_real_status_it_was_given():
    assert vllm.VllmClientError("vllm 404", status_code=404).status_code == 404


@pytest.mark.parametrize("status_code,expected_state", [
    # In `provider_outcome._REJECTION_STATUSES_BY_SHAPE`: a known
    # request-shaped refusal, refunded immediately.
    (400, "rejected_pre_inference"),
    (404, "rejected_pre_inference"),
    (422, "rejected_pre_inference"),
    # NOT in that set: an unrecognised 4xx is not assumed cheap, and keeps
    # the module's own "unknown is expensive by default" posture rather than
    # being refunded on a guess.
    (402, "submitted_unsettled"),
])
def test_classify_exception_reads_vllm_client_error_status_not_the_generic_catch_all(
    status_code, expected_state,
):
    """Before this, EVERY `VllmClientError` fell into `classify_exception`'s
    generic catch-all (`SUBMITTED_UNSETTLED`, a kept full-ceiling hold) --
    the SAME reading as a genuine connect failure or read timeout, even
    though the endpoint's own 4xx means the request was rejected and never
    ran. That contradicted `docs/LOCAL_MODELS.md`'s claim that this case
    "is released the same way" a pre-dispatch 400 is. Reading the status
    through `classify_http_status` -- the SAME function `chat_completions.
    py`'s other OpenAI-compatible proxy already uses for an identical shape
    -- makes the two agree."""
    from mvp import provider_outcome

    exc = vllm.VllmClientError(f"vllm {status_code}", status_code=status_code)
    assert provider_outcome.classify_exception(exc) == expected_state


# --------------------------------------------------------------------------
# End-to-end (router): a single-target vLLM whose endpoint is down exhausts the
# chain and RAISES (no silent success, no fan-out to nonexistent regions).
# --------------------------------------------------------------------------

def test_vllm_dead_endpoint_exhausts_chain_and_raises(monkeypatch):
    import asyncio

    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({"vllm-primary": "http://vsr:8000"}))
    monkeypatch.setattr("mvp.models._REGISTRY", _vllm_registry())
    # The alias and id maps a resolver reads are served from a composed cache
    # seeded from the registry, so patching the registry alone leaves the cache
    # holding the bundled entries. Drop it so this test's registry is the one in
    # force.
    __import__("mvp.models", fromlist=["x"]).invalidate_composed_registry()
    vllm.reset_for_test()
    chains.reset_catalog()

    from mvp.routing.infrarouter import route_stream
    from mvp.routing.types import RouteRequest

    # The vLLM endpoint is down: vllm_invoke raises a FAILOVER-classed error.
    def _dead(target, payload):
        raise ConnectionError("vllm connect failed: refused")

    monkeypatch.setattr(vllm, "vllm_invoke", _dead)
    # Guard: Bedrock must NEVER be hit for a vLLM target.
    monkeypatch.setattr("mvp.routing.infrarouter.bedrock_client",
                        lambda region: (_ for _ in ()).throw(AssertionError("bedrock hit for vllm")))

    req = RouteRequest(
        alias="vllm-llama-3",
        payload={"messages": [], "inferenceConfig": {"maxTokens": 16}},
        tenant_id="t", request_id="rv1",
    )
    # Single self-hosted target, no cross-region alternates => chain exhausts
    # and the FAILOVER exception is re-raised (a clean request failure, never a
    # silent success or a settle against a different model).
    with pytest.raises(ConnectionError):
        asyncio.run(route_stream(req))

    chains.reset_catalog()
