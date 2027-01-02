"""#524: the `/v1/embeddings` wire contract, registry, listings and wrong-route refusals."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import base64
import json
import struct
import time

import pytest

from tests.embeddings_fixtures import (  # noqa: F401 — `env` is a fixture
    BEDROCK_ID,
    MODEL,
    TENANT,
    credit_used,
    env,
    ok,
    usage_rows,
)


def _refused(env, resp, status=400):
    assert resp.status_code == status, resp.text
    assert isinstance(resp.json()["error"]["message"], str)
    assert env.bedrock.calls == []
    assert credit_used() == 0
    assert usage_rows() == []


# ---- response ---------------------------------------------------------------


def test_data_is_in_input_order(env):
    def answer(text, body):
        time.sleep(0.05 * (5 - int(text)))  # later inputs finish first
        return ok(tokens=int(text) + 1, value=float(text))

    env.bedrock.answer = answer
    r = env.post([str(i) for i in range(5)])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "list" and body["model"] == MODEL
    assert [d["index"] for d in body["data"]] == [0, 1, 2, 3, 4]
    assert [d["embedding"][0] for d in body["data"]] == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert all(d["object"] == "embedding" for d in body["data"])
    assert body["usage"] == {"prompt_tokens": 15, "total_tokens": 15}


def test_base64_is_little_endian_float32(env):
    env.bedrock.answer = lambda t, b: ok(tokens=1, dims=b["dimensions"], value=0.25)
    r = env.post("x", encoding_format="base64", dimensions=256)
    assert r.status_code == 200, r.text
    raw = base64.b64decode(r.json()["data"][0]["embedding"])
    assert struct.unpack("<256f", raw) == (0.25,) * 256


def test_the_text_is_sent_unchanged_with_explicit_dimensions(env):
    text = "  Query: ｈｅｌｌｏ\n\t"
    assert env.post(text, user="u-1", dimensions=None, encoding_format=None,
                    input_type=None).status_code == 200
    (call,) = env.bedrock.calls
    assert call["body"] == {"inputText": text, "dimensions": 1024, "normalize": True}
    assert "titan-embed-text-v2" in call["url"]


# ---- the correlation marker, through real botocore --------------------------


def test_the_marker_is_a_json_string_header(env):
    assert env.post("x").status_code == 200
    header = env.bedrock.calls[0]["headers"]["X-Amzn-Bedrock-Request-Metadata"]
    header = header.decode() if isinstance(header, bytes) else header
    assert json.loads(header)["sc_tenant"] == TENANT


def test_an_empty_marker_is_omitted(env, monkeypatch):
    import mvp._money as money

    monkeypatch.setattr(money.Hold, "request_metadata", lambda self: {})
    assert env.post("x").status_code == 200
    assert "X-Amzn-Bedrock-Request-Metadata" not in env.bedrock.calls[0]["headers"]


# ---- refusals before any reservation ----------------------------------------


@pytest.mark.parametrize("body", [
    {"input": [1, 2, 3]},
    {"input": [[1, 2], [3]]},
    {"input": ["ok", 5]},
    {"input": []},
    {"input": ""},
    {"input": ["ok", ""]},
    {"input": 7},
    {},
    {"input": "x", "dimensions": 100},
    {"input": "x", "dimensions": "256"},
    {"input": "x", "dimensions": True},
    {"input": "x", "encoding_format": "int8"},
    {"input": "x", "input_type": "search_query"},
    {"input": "x", "truncate": "END"},
    {"input": "x", "user": 5},
    {"input": "x", "model": "no-such-model"},
    {"input": "x", "model": ""},
    {"input": "x", "model": None},
    {"input": "x", "model": "claude-opus-5"},
], ids=repr)
def test_an_invalid_request_is_a_400_with_nothing_reserved(env, body):
    payload = {"model": MODEL, **body}
    _refused(env, env.client.post("/v1/embeddings", json=payload))


def test_a_lone_surrogate_is_refused(env):
    r = env.client.post(
        "/v1/embeddings", content=b'{"model":"titan-embed-text-v2","input":"a\\ud800"}',
        headers={"content-type": "application/json"})
    _refused(env, r)


def test_a_refusal_does_not_echo_the_input(env):
    r = env.post("CANARY-TEXT", dimensions=99)
    _refused(env, r)
    assert "CANARY-TEXT" not in r.text


def test_a_huge_token_array_is_refused_without_listing_it(env):
    # About 1.8 MB each, just under the body cap.
    for payload in ([7] * 600_000, [[7] * 10] * 60_000, ["a"] * 300_000):
        r = env.post(payload)
        _refused(env, r)
        assert len(r.content) < 500


@pytest.mark.parametrize("name,value,input", [
    ("MAX_INPUTS", 2, ["a", "b", "c"]),
    ("MAX_TOTAL_BYTES", 5, ["abc", "abc"]),
])
def test_the_caps(env, monkeypatch, name, value, input):
    import mvp.embeddings as emb

    monkeypatch.setattr(emb, name, value)
    _refused(env, env.post(input))


def test_the_per_input_character_cap(env):
    _refused(env, env.post("a" * 50_001))


def test_a_required_input_type(env, monkeypatch):
    import dataclasses

    from mvp.models import EmbeddingSpec, resolve_model
    from tests.eligibility_fixtures import install_registry

    titan = resolve_model(MODEL)
    other = dataclasses.replace(
        titan, bedrock_model_id="vendor.typed-embed", aliases=("typed-embed",),
        model_family="typed-embed",
        embedding=EmbeddingSpec(
            dimensions=(1024,), default_dimensions=1024, max_chars_per_input=100,
            bound_overhead_tokens=8, input_types=("search_query", "search_document")))
    install_registry(monkeypatch, (other,))
    _refused(env, env.post("x", model="typed-embed"))
    _refused(env, env.post("x", model="typed-embed", input_type="clustering"))
    assert env.post("x", model="typed-embed", input_type="search_query").status_code == 200


# ---- wrong route ------------------------------------------------------------


@pytest.mark.parametrize("path,body", [
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}),
    ("/v1/messages", {"max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}),
    ("/openai/v1/responses", {"input": "hi"}),
])
def test_a_chat_route_refuses_an_embedding_model(env, monkeypatch, path, body):
    monkeypatch.setenv("STRATOCLAVE_CODEX_ENABLED", "true")
    r = env.client.post(path, json={"model": MODEL, **body})
    assert r.status_code == 400, r.text
    assert "/v1/embeddings" in r.text
    assert credit_used() == 0


# ---- registry and listings --------------------------------------------------


def test_the_registry_entry():
    from mvp.models import resolve_model

    entry = resolve_model(MODEL)
    assert entry is resolve_model(BEDROCK_ID)
    assert entry.kind == "embedding" and entry.wire_protocol == "embeddings"
    assert entry.inference_regions == ("us-east-1",)
    assert entry.embedding.dimensions == (256, 512, 1024)
    assert resolve_model("claude-opus-5").kind == "chat"


def test_the_default_model_may_not_be_an_embedding_model(monkeypatch):
    import mvp.models as models

    monkeypatch.setattr(models, "DEFAULT_MODEL", MODEL)
    with pytest.raises(ValueError, match="embedding"):
        models._validate_registry(models.registry_entries())


def test_v1_models_lists_embeddings_only_when_asked(env):
    default = env.client.get("/v1/models").json()["data"]
    assert default and MODEL not in {m["id"] for m in default}
    assert {m["kind"] for m in default} == {"chat"}
    asked = env.client.get("/v1/models?kind=embedding").json()["data"]
    assert {m["id"] for m in asked} >= {MODEL, BEDROCK_ID}
    assert {m["kind"] for m in asked} == {"embedding"}
    assert env.client.get("/v1/models?kind=audio").status_code in (400, 422)


def test_my_rates_lists_embeddings_only_when_asked(env):
    def models(url):
        return {m for row in env.client.get(url).json()["rates"] for m in row["models"]}

    assert MODEL not in models("/api/mvp/me/rates")
    assert models("/api/mvp/me/rates?kind=embedding") == {MODEL, BEDROCK_ID}


@pytest.mark.parametrize("config", [
    {"chain": [MODEL]},
    {"free_tier_model": MODEL},
])
def test_routing_config_refuses_an_embedding_model_in_a_chat_slot(config):
    from mvp.admin_routing import (
        RoutingValidationError,
        TenantRoutingConfigRequest,
        validate_tenant_routing,
    )

    with pytest.raises(RoutingValidationError, match="embedding"):
        validate_tenant_routing(TenantRoutingConfigRequest(**config))
    validate_tenant_routing(TenantRoutingConfigRequest(allowlist=[MODEL, "claude-opus-5"]))


def test_the_shadow_router_never_suggests_an_embedding_model():
    from mvp.models import resolve_model
    from mvp.vsr.shadow import _default_cheapest_for_tier

    assert _default_cheapest_for_tier(resolve_model(MODEL).pricing_key) is None


def test_the_body_cap_and_error_shape_cover_the_route():
    import main
    from mvp import request_errors

    assert main._INFERENCE_PERMISSIONS["/v1/embeddings"] == "messages:send"
    assert "/v1/embeddings" in request_errors._OPENAI_PATHS
