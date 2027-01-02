"""#525: `/v1/embeddings` on a self-hosted TEI endpoint (`served_by="vllm"`).

The HTTP client is a real `httpx.Client` over a local transport, so nothing is
mocked above the wire.
"""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import threading
import time

import httpx
import pytest

from tests.eligibility_fixtures import install_registry, put_tenant_routing
from tests.embeddings_fixtures import (  # noqa: F401 — `env` is a fixture
    TENANT,
    credit_used,
    env,
    pool,
    seed_pool,
    usage_rows,
)
from tests.test_embeddings_money import put_admin

ALIAS = "e5-test"
MODEL_ID = "intfloat/multilingual-e5-small"
KEY = "selfhosted-embed-test"
SHA = "0123456789abcdef0123456789abcdef01234567"
RATE = 1_000_000  # 1 micro-USD a token, so a charge reads as a token count


class Tei:
    def __init__(self):
        self.info = {"served_model_name": MODEL_ID, "model_sha": SHA,
                     "auto_truncate": False, "max_input_length": 512}
        self.requests: list[httpx.Request] = []
        self.inputs: list[str] = []
        self.infos = 0
        self.answer = lambda text: self.ok(tokens=3)
        self._lock = threading.Lock()

    def ok(self, tokens=3, dims=384, model=MODEL_ID, index=0, value=0.5):
        body = {"object": "list", "model": model,
                "data": [{"object": "embedding", "index": index, "embedding": [value] * dims}]}
        if tokens is not None:
            body["usage"] = {"prompt_tokens": tokens, "total_tokens": tokens}
        return httpx.Response(200, json=body)

    def handle(self, request):
        if request.url.path == "/info":
            self.infos += 1
            return httpx.Response(200, json=self.info)
        assert request.url.path == "/v1/embeddings"
        body = json.loads(request.content)
        (text,) = body["input"]
        with self._lock:
            self.requests.append(request)
            self.inputs.append(text)
        return self.answer(text)


def entry(**spec):
    from mvp.models import EmbeddingSpec, resolve_model

    values = dict(dimensions=(384,), default_dimensions=384, max_chars_per_input=20_000,
                  bound_overhead_tokens=8, revision=SHA, max_input_tokens=512,
                  tokens_per_second=10_000)
    values.update(spec)
    return dataclasses.replace(
        resolve_model("titan-embed-text-v2"), provider="intfloat",
        bedrock_model_id=MODEL_ID, bedrock_region="local", aliases=(ALIAS,),
        pricing_key=KEY, served_by="vllm", endpoint_key="tei", model_family="e5-test",
        profile_scope="no_profile", inference_regions=("local",),
        jurisdiction_bounded=False, jurisdiction=None,
        embedding=EmbeddingSpec(**values))


def reinstall(monkeypatch, replacement):
    """Replace the entry the `tei` fixture installed."""
    import mvp.models as models

    monkeypatch.setattr(models, "_REGISTRY", tuple(
        e for e in models._REGISTRY if ALIAS not in e.aliases))
    install_registry(monkeypatch, (replacement,))


def set_rate(input_rate, version="v1"):
    from dynamo.pricing_config import PricingConfigRepository
    from mvp.pricing import Rate, reset_cache

    PricingConfigRepository().set_rates(
        version=version, rates={KEY: Rate(input_rate, 0, 0, 0)})
    reset_cache()


@pytest.fixture
def tei(env, monkeypatch):
    from mvp.serving import tei as transport
    from mvp.serving import vllm

    fake = Tei()
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", '{"tei": "http://tei.internal"}')
    vllm.reset_for_test()
    transport.reset_for_test()
    monkeypatch.setattr(transport, "_transport", httpx.MockTransport(fake.handle))
    install_registry(monkeypatch, (entry(),))
    set_rate(RATE)
    fake.env = env
    fake.post = lambda input="hello", **kw: env.post(input, model=ALIAS, **kw)
    yield fake
    transport.reset_for_test()
    vllm.reset_for_test()


def _row():
    (row,) = usage_rows()
    return row


def _charged(tokens, flagged=None):
    row = _row()
    assert (int(row["input_tokens"]), int(row["cost_microusd"])) == (tokens, tokens)
    assert row.get("metering_fault") == flagged
    assert pool() == (0, tokens)


def _nothing_happened(tei, response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert tei.requests == [] and credit_used() == 0 and usage_rows() == []


# -- the call ----------------------------------------------------------------


def test_one_call_per_input_in_order_with_the_text_unchanged(tei):
    seed_pool()
    tei.answer = lambda t: tei.ok(tokens=2, value=float(len(t)))
    texts = ["query: a", "passage:  bb ", "ccc"]
    r = tei.post(texts)
    assert r.status_code == 200, r.text
    assert sorted(tei.inputs) == sorted(texts)
    assert [d["embedding"][0] for d in r.json()["data"]] == [float(len(t)) for t in texts]
    sent = json.loads(tei.requests[0].content)
    assert set(sent) == {"model", "input", "encoding_format"}
    assert tei.requests[0].headers["x-stratoclave-tenant"] == TENANT
    assert "authorization" not in tei.requests[0].headers
    _charged(6)


@pytest.mark.parametrize("extra,code", [
    ({"dimensions": 256}, "unsupported_dimensions"),
    ({"input_type": "search_query"}, "unsupported_parameter")])
def test_unsupported_parameters(tei, extra, code):
    _nothing_happened(tei, tei.post(**extra), 400, code)


# -- the rate ----------------------------------------------------------------


def test_an_unpriced_model_is_refused(tei, monkeypatch):
    reinstall(monkeypatch, dataclasses.replace(entry(), pricing_key="no-row"))
    _nothing_happened(tei, tei.post(), 503, "pricing_unavailable")
    assert tei.env.client.get("/api/mvp/me/rates?kind=embedding").status_code == 200


def test_a_zero_admin_override_is_refused(tei):
    set_rate(0, version="v2")
    seed_pool()
    _nothing_happened(tei, tei.post(), 503, "pricing_unavailable")


def test_a_zero_row_in_the_price_document_is_refused(tei, monkeypatch, tmp_path):
    from mvp import price_sources
    from mvp.pricing import reset_cache

    doc = json.loads(open(price_sources.pricing_path()).read())
    doc["rates"]["zero-key"] = dict.fromkeys(doc["rates"]["default"], 0)
    doc["rates"]["zero-key"].pop("notes", None)
    path = tmp_path / "pricing.json"
    path.write_text(json.dumps(doc))
    monkeypatch.setenv("STRATOCLAVE_PRICING_PATH", str(path))
    monkeypatch.setitem(price_sources._SOURCES, "json", price_sources.JsonPriceSource())
    reset_cache()
    reinstall(monkeypatch, dataclasses.replace(entry(), pricing_key="zero-key"))
    _nothing_happened(tei, tei.post(), 503, "pricing_unavailable")


# -- the endpoint check ------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("auto_truncate", True), ("auto_truncate", None), ("max_input_length", 8192),
    ("max_input_length", None), ("served_model_name", "other/model"),
    ("model_sha", "f" * 40), ("model_sha", None)])
def test_an_unverified_endpoint_is_refused(tei, field, value):
    tei.info[field] = value
    _nothing_happened(tei, tei.post(), 503, "embeddings_endpoint_unverified")


def test_the_check_is_cached_and_repeated(tei, monkeypatch):
    from mvp.serving import tei as transport

    now = [100.0]
    monkeypatch.setattr(transport, "_clock", lambda: now[0])
    assert tei.post().status_code == 200
    assert tei.post().status_code == 200
    assert tei.infos == 1
    tei.info["auto_truncate"] = True
    now[0] += transport.VERIFY_TTL_SECONDS + 1
    assert tei.post().status_code == 503
    assert tei.post().status_code == 503 and tei.infos == 3


def test_hybrid_off_is_refused(tei, monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    _nothing_happened(tei, tei.post(), 400, "invalid_model")


# -- the money ---------------------------------------------------------------


@pytest.mark.parametrize("tokens", [None, 0, -1, True, 1.5])
def test_an_unusable_count_charges_the_bound(tei, tokens):
    seed_pool()
    tei.answer = lambda t: tei.ok(tokens=tokens)
    assert tei.post("a" * 100).status_code == 200
    _charged(108, "embeddings_usage_not_reported")


def test_a_count_over_the_bound_is_capped_and_flagged(tei):
    seed_pool()
    tei.answer = lambda t: tei.ok(tokens=10_000)
    r = tei.post("a")
    assert r.status_code == 200 and r.json()["usage"]["prompt_tokens"] == 9
    _charged(9, "embeddings_usage_exceeds_bound")


def test_the_reservation_is_capped_at_the_input_limit(tei, monkeypatch):
    import mvp.embeddings as emb

    reserved = []
    real = emb.reserve_credit_for_model

    def spy(*args, **kwargs):
        context = real(*args, **kwargs)
        reserved.append((context.pool_reserved_microusd, kwargs["input_bytes"],
                         kwargs["extra_input_tokens"]))
        return context

    monkeypatch.setattr(emb, "reserve_credit_for_model", spy)
    seed_pool()
    tei.answer = lambda t: tei.ok(tokens=None)
    assert tei.post(["a" * 5000, "b"]).status_code == 200
    ((cost, input_bytes, extra),) = reserved
    # The strict bound rounds up by a token or two; the byte count would be 5001.
    assert 521 <= cost <= 523 and input_bytes + extra == 521 and extra >= 0
    _charged(521, "embeddings_usage_not_reported")


def test_the_total_input_limit_follows_the_throughput(tei, monkeypatch):
    reinstall(monkeypatch, entry(tokens_per_second=10))
    _nothing_happened(tei, tei.post(["a" * 1000] * 2), 400, "input_too_large")


@pytest.mark.parametrize("bad", [
    {"model": "other"}, {"dims": 383}, {"index": 1}, {"value": "x"}], ids=repr)
def test_a_rejected_response_is_502_and_charges_the_bound(tei, bad):
    seed_pool()
    tei.answer = lambda t: tei.ok(**bad)
    r = tei.post("a" * 100)
    assert r.status_code == 502, r.text
    _charged(108, "embeddings_usage_not_reported")


def test_an_oversized_response_is_502_and_charges_the_bound(tei, monkeypatch):
    from mvp.serving import tei as transport

    monkeypatch.setattr(transport, "MAX_RESPONSE_BYTES", 1000)
    seed_pool()
    assert tei.post("a" * 100).status_code == 502
    _charged(108, "embeddings_usage_not_reported")


@pytest.mark.parametrize("upstream,status,code", [
    (400, 400, "provider_rejected_input"), (413, 400, "provider_rejected_input"),
    (422, 400, "provider_rejected_input"), (429, 429, "provider_throttled"),
    (401, 502, "provider_error"), (403, 502, "provider_error"),
    (404, 502, "provider_error")])
def test_refusals_are_free(tei, upstream, status, code):
    seed_pool()
    tei.answer = lambda t: httpx.Response(upstream, json={"message": "SECRET-TEXT"})
    r = tei.post("a")
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text
    assert "SECRET-TEXT" not in r.text and pool() == (0, 0)


def _raise(exc):
    def answer(text):
        raise exc("injected")
    return answer


@pytest.mark.parametrize("answer,status,charged", [
    (lambda t: httpx.Response(302, headers={"location": "http://elsewhere/"}), 502, 108),
    (lambda t: httpx.Response(424), 502, 108),
    (_raise(httpx.ReadTimeout), 504, 108),
    (_raise(httpx.RemoteProtocolError), 502, 108),
    (_raise(httpx.ConnectError), 502, 0)], ids=["302", "424", "timeout", "cut", "connect"])
def test_unknown_outcomes_charge_the_bound(tei, answer, status, charged):
    seed_pool()
    tei.answer = answer
    assert tei.post("a" * 100).status_code == status
    assert len(tei.requests) == 1, "no retry, no redirect followed"
    assert pool() == (0, charged)


def test_a_slow_response_body_is_cut_off(tei, monkeypatch):
    from mvp.serving import tei as transport

    async def body():
        for _ in range(100):
            await asyncio.sleep(0.05)
            yield b" "

    assert tei.post("a").status_code == 200  # the endpoint check is cached
    monkeypatch.setattr(transport, "CALL_SECONDS", 0.3)
    tei.answer = lambda t: httpx.Response(200, content=body())
    started = time.monotonic()
    assert tei.post("a" * 100).status_code == 504
    assert time.monotonic() - started < 2


def test_slow_response_headers_are_cut_off(tei, monkeypatch):
    """Each byte arrives well inside the read timeout; only a deadline stops it."""
    from mvp.serving import tei as transport

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def drip():
        conn, _ = listener.accept()
        conn.recv(65536)
        try:
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 100:
                conn.sendall(bytes([byte]))
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            conn.close()

    threading.Thread(target=drip, daemon=True).start()
    monkeypatch.setattr(transport, "_transport", None)
    monkeypatch.setattr(transport, "CALL_SECONDS", 0.5)
    monkeypatch.setitem(
        transport.vllm.endpoints(), "tei", f"http://127.0.0.1:{listener.getsockname()[1]}")
    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        transport.embed(entry(), "a", marker=None)
    assert time.monotonic() - started < 2
    listener.close()


def test_the_client_ignores_proxy_variables(monkeypatch):
    from mvp.serving import tei as transport

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    client = transport._new_client("http://tei.internal")
    assert client.trust_env is False and client.follow_redirects is False


def test_slots_are_separate_from_bedrock(tei, monkeypatch):
    import mvp.embeddings as emb

    full = emb._Slots(process=0, tenant=0)
    monkeypatch.setattr(emb, "_slots", full)
    assert tei.post().status_code == 200
    monkeypatch.setattr(emb, "_self_hosted_slots", full)
    assert tei.post().json()["error"]["code"] == "embeddings_busy"


# -- policy and registry -----------------------------------------------------


def test_a_profile_scope_restriction_does_not_exclude_it(tei):
    assert put_admin(tei.env, profile_scopes=["us"]).status_code == 200
    assert tei.post().status_code == 200
    listed = tei.env.client.get("/v1/models?kind=embedding").json()["data"]
    assert ALIAS in {m["id"] for m in listed}


def test_listing_includes_it_when_unservable_as_chat_does(tei, monkeypatch):
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
    listed = tei.env.client.get("/v1/models?kind=embedding").json()["data"]
    assert ALIAS in {m["id"] for m in listed}


def test_an_unpriced_entry_does_not_break_the_chat_cache_rate_check(tei, monkeypatch):
    from mvp.models import assert_vllm_cache_rates_zero

    reinstall(monkeypatch, dataclasses.replace(entry(), pricing_key="no-row"))
    assert_vllm_cache_rates_zero()


def _raw(**changes):
    raw = {
        "provider": "intfloat", "bedrock_model_id": MODEL_ID, "bedrock_region": "local",
        "aliases": [ALIAS], "wire_protocol": "embeddings", "served_by": "vllm",
        "endpoint_key": "tei", "pricing_key": KEY, "profile_scope": "no_profile",
        "model_family": "e5-test", "access": "general", "jurisdiction_bounded": False,
        "embedding": {"dimensions": [384], "default_dimensions": 384,
                      "max_chars_per_input": 8000, "bound_overhead_tokens": 8,
                      "revision": SHA, "max_input_tokens": 512,
                      "tokens_per_second": 1000},
    }
    raw.update(changes)
    return raw


def test_the_registry_loads_a_self_hosted_embedding_entry():
    from mvp.models import _parse_entry

    parsed = _parse_entry("t", 0, _raw())
    assert parsed.served_by == "vllm" and parsed.embedding.revision == SHA


@pytest.mark.parametrize("drop", ["revision", "max_input_tokens", "tokens_per_second"])
def test_the_registry_requires_the_self_hosted_facts(drop):
    from mvp.models import _parse_entry

    raw = _raw()
    del raw["embedding"][drop]
    with pytest.raises(ValueError, match="embedding"):
        _parse_entry("t", 0, raw)


def test_the_registry_requires_an_endpoint_key():
    from mvp.models import _parse_entry

    with pytest.raises(ValueError, match="endpoint_key"):
        _parse_entry("t", 0, _raw(endpoint_key=None))


# -- the pricing key ---------------------------------------------------------


@pytest.mark.parametrize("key", ["vllm", "default", "shared-with-chat"])
def test_a_borrowed_pricing_key_is_refused_at_load(key):
    from mvp.models import _validate_registry, registry_entries, resolve_model

    if key == "shared-with-chat":
        key = resolve_model("claude-sonnet-4-6").pricing_key
    bad = dataclasses.replace(entry(), pricing_key=key)
    with pytest.raises(ValueError, match="pricing_key"):
        _validate_registry(tuple(registry_entries()) + (bad,))
    _validate_registry(tuple(registry_entries()) + (entry(),))


def test_an_embedding_entry_never_zeroes_a_chat_cache_rate(tei, monkeypatch):
    from mvp.models import resolve_model
    from mvp.pricing import effective_rates, reset_cache

    key = resolve_model("claude-sonnet-4-6").pricing_key
    reset_cache()
    before = effective_rates()[1][key]
    reinstall(monkeypatch, dataclasses.replace(entry(), pricing_key=key))
    reset_cache()
    assert effective_rates()[1][key] == before


# -- more of the route -------------------------------------------------------


@pytest.mark.parametrize("bad", [{"model": "other"}, {"dims": 383}, {"index": 1}], ids=repr)
def test_a_wrong_response_drops_the_passed_check(tei, bad):
    assert tei.post("a").status_code == 200
    tei.info["served_model_name"] = "other"
    tei.answer = lambda t: tei.ok(**bad)
    assert tei.post("a").status_code == 502
    computed = len(tei.requests)
    r = tei.post("a")
    assert r.json()["error"]["code"] == "embeddings_endpoint_unverified", r.text
    assert len(tei.requests) == computed and tei.infos == 2


def test_a_partial_failure_returns_no_vectors_and_charges_what_ran(tei, monkeypatch):
    import mvp.embeddings as emb

    monkeypatch.setattr(emb, "SELF_HOSTED_REQUEST_CONCURRENCY", 1)
    seed_pool()
    tei.answer = lambda t: httpx.Response(422) if t == "bad" else tei.ok(tokens=3)
    r = tei.post(["a", "b", "bad", "c"])
    assert r.status_code == 400 and "input[2]" in r.text and "data" not in r.json()
    assert r.headers["x-should-retry"] == "false"
    assert tei.inputs == ["a", "b", "bad"]
    _charged(6)
    assert _row()["request_status"] == "failed"


def test_a_throttled_call_is_retried_and_charged_once(tei):
    seed_pool()
    replies = iter([httpx.Response(429), httpx.Response(429), tei.ok(tokens=4)])
    tei.answer = lambda t: next(replies)
    assert tei.post("abcdef").status_code == 200
    assert len(tei.requests) == 3
    _charged(4)


def test_the_live_source_charges_the_self_hosted_rate(tei, monkeypatch, tmp_path):
    from mvp import price_sources
    from mvp.pricing import reset_cache
    from mvp.pricing_feeds.composite import LivePriceSource
    from mvp.pricing_feeds.selfhosted import PATH_ENV, SelfHostedFeed

    rates = tmp_path / "rates.json"
    rates.write_text(json.dumps({"schema_version": 1, "rates": {
        "tei": {"input_per_mtok_usd": "2", "output_per_mtok_usd": "0"}}}))
    reg = (dataclasses.replace(entry(), pricing_key="live-only-key"),)
    reinstall(monkeypatch, reg[0])
    source = LivePriceSource(registry=reg, feeds=(SelfHostedFeed(registry=reg),))
    monkeypatch.setenv(PATH_ENV, str(rates))
    monkeypatch.setitem(price_sources._SOURCES, source.name, source)
    monkeypatch.setenv("STRATOCLAVE_PRICE_SOURCE", source.name)
    reset_cache()
    seed_pool()
    assert tei.post("a").status_code == 200
    assert pool() == (0, 6)  # 3 tokens at 2 micro-USD
    reset_cache()
