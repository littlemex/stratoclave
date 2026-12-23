"""End-to-end proof that a `served_by="vllm"` registry entry is reachable from
every route the Bedrock path already is, at the SAME standard: non-streaming
`/v1/messages` (previously the one gap `docs/LOCAL_MODELS.md` named as "does
not work today"), `/v1/chat/completions` in both modes (previously rejected
"by design" because neither of its branches went through InfraRouter), and
the per-model max_output_tokens / thinking-capability / credit-release checks
applying to a self-hosted entry exactly the way they already do to a Bedrock
one.

Drives the real FastAPI routers (`mvp.anthropic.router`, `mvp.chat_completions.
router`) through a `TestClient`, against a REAL `httpx.MockTransport` standing
in for the self-hosted endpoint -- `serving/vllm.py`'s own `_converse_to_openai`/
`_translate_sse`/`vllm_invoke`/`vllm_invoke_blocking` all run unmodified, the
same as `test_correlation_marker.py`'s identical pattern -- so this proves the
real wiring, not a mocked-away stand-in for it. Credit movement is checked
against a real (moto) DynamoDB-backed `UserTenantsRepository`, not a mock, so a
rejection path that forgot to release its hold would show up as a wrong
balance, not merely as "the mock was/wasn't called".
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Optional
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.anthropic import router as anthropic_router
from mvp.authz import _PERMS_CACHE
from mvp.chat_completions import router as chat_router
from mvp.deps import get_current_user
from mvp.models import ModelEntry, invalidate_composed_registry
from mvp.routing import chains
from mvp.serving import vllm as _vllm

VLLM_MODEL_ID = "vtest-7b-instruct"
VLLM_ALIAS = "vllm-e2e-test-model"
VLLM_ENDPOINT_KEY = "e2e-test-vllm"
# A second, `wire_protocol="responses"` vLLM entry -- not one any shipped
# registry entry actually combines (`served_by="vllm"` with `wire_protocol=
# "responses"`), but exactly the combination `chat_completions.chat_completions`'s
# own gate exists to keep unservable (see its module comment). A distinct
# alias/model id from the normal entry above, so registering it alongside
# cannot change any OTHER test's resolution.
VLLM_RESPONSES_MODEL_ID = "vtest-7b-instruct-responses-protocol"
VLLM_RESPONSES_ALIAS = "vllm-e2e-responses-protocol-model"


@dataclass
class _FakeUser:
    user_id: str = "user-11111111-1111-1111-1111-111111111111"
    org_id: str = "default-org"
    email: str = "test@example.com"
    roles: Optional[list] = None
    auth_kind: str = "jwt"
    key_scopes: Optional[list] = None

    def __post_init__(self):
        if self.roles is None:
            self.roles = ["user", "admin"]


def _vllm_entry(**over) -> ModelEntry:
    """`provider="anthropic"` so this ONE entry is reachable from both
    `/v1/messages` (`resolve_bedrock_model` filters on `provider`, not
    `served_by` -- see `docs/LOCAL_MODELS.md`) and `/v1/chat/completions`
    (which resolves the whole registry). `max_output_tokens=256` and
    `thinking_types=("disabled",)` are set explicitly rather than left to the
    loader's own defaults (this test constructs `ModelEntry` directly,
    bypassing `_parse_entry`), matching exactly what `models._parse_entry`/
    `_parse_thinking_types` compute for a loaded `served_by="vllm"` entry
    today (#400: `max_output_tokens` is required, `thinking_types` is always
    `("disabled",)` -- the one value a vLLM entry can truthfully claim to
    honor, since the adapter never forwards `thinking` in any configuration)."""
    base = dict(
        provider="anthropic", bedrock_model_id=VLLM_MODEL_ID, bedrock_region="",
        aliases=(VLLM_ALIAS,), wire_protocol="messages", pricing_key="vllm",
        served_by="vllm", endpoint_key=VLLM_ENDPOINT_KEY,
        max_output_tokens=256, thinking_types=("disabled",),
    )
    base.update(over)
    return ModelEntry(**base)


def _sse_ok(text: str = "pong", prompt_tokens: int = 7, completion_tokens: int = 2) -> bytes:
    chunks = [
        {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}},
    ]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode()


@pytest.fixture
def vllm_backend(monkeypatch):
    """A real `httpx.Client`/`MockTransport` standing in for the self-hosted
    endpoint, wired in the SAME way `vllm.vllm_invoke`'s own caller gets a
    client (`_client_for`) -- not a mock of `vllm_invoke` itself."""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"})

    client = httpx.Client(base_url="http://vllm.test", transport=httpx.MockTransport(handler))
    monkeypatch.setenv("HYBRID_SERVING_ENABLED", "true")
    monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({VLLM_ENDPOINT_KEY: "http://vllm.test"}))
    _vllm.reset_for_test()
    monkeypatch.setattr(_vllm, "_client_for", lambda key: (client, "http://vllm.test"))
    yield calls
    _vllm.reset_for_test()


@pytest.fixture
def api_client(dynamodb_mock, seed_active_tenant, monkeypatch, vllm_backend):
    """Same shape as `test_thinking_capability_387.py`'s fixture of the same
    name, plus the one `served_by="vllm"` entry this file needs and the fake
    self-hosted backend above. The Bedrock clients are mocked and asserted
    NEVER CALLED by every test below -- a vLLM-entry request reaching them
    would be exactly the #1 gap this file exists to close staying open."""
    monkeypatch.setitem(_PERMS_CACHE, "user", (["messages:send", "usage:read-self"], time.time() + 3600))

    monkeypatch.setattr("mvp.models._REGISTRY", (
        _vllm_entry(),
        _vllm_entry(
            bedrock_model_id=VLLM_RESPONSES_MODEL_ID, aliases=(VLLM_RESPONSES_ALIAS,),
            wire_protocol="responses",
        ),
    ))
    invalidate_composed_registry()
    chains.reset_catalog()

    app = FastAPI()
    app.include_router(anthropic_router)
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()

    with patch("mvp.anthropic._bedrock_client") as mock_bedrock, \
         patch("mvp.chat_completions.deployment_client") as mock_chat_bedrock, \
         patch("mvp.routing.infrarouter.bedrock_client") as mock_routing:
        yield TestClient(app), mock_bedrock, mock_chat_bedrock, mock_routing, vllm_backend

    invalidate_composed_registry()
    chains.reset_catalog()


def _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing):
    mock_bedrock.return_value.converse.assert_not_called()
    mock_bedrock.return_value.converse_stream.assert_not_called()
    mock_chat_bedrock.return_value.converse.assert_not_called()
    mock_chat_bedrock.return_value.converse_stream.assert_not_called()
    mock_routing.return_value.converse_stream.assert_not_called()


def _balance(tenant_id="default-org", user_id="user-11111111-1111-1111-1111-111111111111") -> int:
    from dynamo.user_tenants import UserTenantsRepository

    row = UserTenantsRepository().get(user_id=user_id, tenant_id=tenant_id, consistent_read=True)
    return int(row["credit_used"])


# ---------------------------------------------------------------------------
# Gap #1: non-streaming /v1/messages
# ---------------------------------------------------------------------------

class TestMessagesNonStreaming:
    def test_non_streaming_messages_reaches_the_self_hosted_endpoint(self, api_client):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "max_tokens": 16, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["content"] == [{"type": "text", "text": "pong"}]
        assert body["usage"]["input_tokens"] == 7
        assert body["usage"]["output_tokens"] == 2
        assert len(calls) == 1 and calls[0]["path"] == "/v1/chat/completions"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_non_streaming_messages_settles_real_token_counts_not_the_reservation(self, api_client):
        client, *_ = api_client
        before = _balance()
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "max_tokens": 200, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 200
        # The reservation covers up to 200 output tokens; the fake endpoint
        # only reported 2. Settling at the reservation (200) instead of the
        # real usage (2) is exactly the "reservation charged regardless of
        # the real token count" defect this assertion rules out.
        charged = _balance() - before
        assert 0 < charged < 50, f"charged {charged} microusd, expected close to the real 9-token usage"


# ---------------------------------------------------------------------------
# Gap #2: /v1/chat/completions, both modes
# ---------------------------------------------------------------------------

class TestChatCompletions:
    def test_non_streaming_chat_completions_reaches_the_self_hosted_endpoint(self, api_client):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "pong"
        assert body["usage"]["prompt_tokens"] == 7
        assert body["usage"]["completion_tokens"] == 2
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_streaming_chat_completions_reaches_the_self_hosted_endpoint(self, api_client):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        with client.stream("POST", "/v1/chat/completions", json={
            "model": VLLM_ALIAS, "stream": True, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        }) as resp:
            assert resp.status_code == 200, resp.read()
            lines = [ln for ln in resp.iter_lines() if ln.startswith("data: ") and ln != "data: [DONE]"]
        chunks = [json.loads(ln[len("data: "):]) for ln in lines]
        text = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks if c.get("choices")
        )
        assert text == "pong"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_omitted_max_tokens_falls_back_to_chat_completions_own_4096_default_and_is_rejected(
        self, api_client,
    ):
        """`/v1/chat/completions`'s request model defaults `max_tokens` to 4096
        when the field is absent entirely -- a default ABOVE this entry's own
        256 ceiling. The omitted-field request must be rejected the SAME way
        an explicit `max_tokens=4097` would be (#395's check runs on the
        resolved value either way), not silently coerced down to the ceiling
        and not exempted from the check for having named no value at all."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        resp = client.post("/v1/chat/completions", json={
            "model": VLLM_ALIAS, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert "256" in json.dumps(resp.json())
        assert calls == [], "a request rejected on the default max_tokens must never reach the endpoint"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before

    def test_responses_protocol_on_a_vllm_entry_is_rejected_before_dispatch(self, api_client):
        """A `served_by="vllm"` entry only becomes servable here on
        `wire_protocol="messages"` (#401's whole point) -- `wire_protocol=
        "responses"` has no self-hosted equivalent (`_openai_chat_completion`
        speaks Bedrock's own OpenAI-Responses surface directly) and must stay
        rejected exactly the way it already was before this entry became
        servable at all."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": VLLM_RESPONSES_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert "messages" in json.dumps(resp.json()).lower()
        assert calls == []
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)


# ---------------------------------------------------------------------------
# #395 / #387 apply uniformly to a vLLM entry
# ---------------------------------------------------------------------------

class TestCapabilityChecksApplyToVllmEntries:
    @pytest.mark.parametrize("path,body_extra", [
        ("/v1/messages", {"max_tokens": 16}),
        ("/v1/chat/completions", {"max_tokens": 16}),
    ])
    def test_thinking_is_rejected_cleanly_not_forwarded(self, api_client, path, body_extra):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        payload = {
            "model": VLLM_ALIAS, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
            "thinking": {"type": "enabled", "budget_tokens": 128},
            **body_extra,
        }
        resp = client.post(path, json=payload)
        assert resp.status_code == 400, resp.text
        assert "thinking" in json.dumps(resp.json()).lower()
        assert calls == [], "the self-hosted endpoint must never be called for a rejected request"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before, "a pre-dispatch rejection must not move the ledger at all"

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_over_ceiling_max_tokens_is_rejected_before_dispatch(self, api_client, path):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 257,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert "256" in json.dumps(resp.json())
        assert calls == []
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before

    def test_at_ceiling_max_tokens_is_accepted(self, api_client):
        client, *_ = api_client
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 256,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_thinking_disabled_is_accepted_not_rejected(self, api_client, path):
        """The loader computes `thinking_types=("disabled",)` for every
        `served_by="vllm"` entry (#400) specifically so an explicit, honest
        `thinking.type="disabled"` request is NOT caught by the same check
        that rejects `"enabled"` -- this entry never thinks, so "please
        don't think" is already true by construction. A fixture that
        defaulted to `thinking_types=()` (plain membership test, matches
        nothing) would make this request fail for the wrong reason; this
        test is the one that would have caught that."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
            "thinking": {"type": "disabled"},
        })
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)


# ---------------------------------------------------------------------------
# Servability: flag off / endpoint not allowlisted -> clean 400, no charge
# ---------------------------------------------------------------------------

class TestServabilityRejectionReleasesCredit:
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_flag_off_rejects_before_dispatch_and_releases_credit(self, api_client, monkeypatch, path):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
        _vllm.reset_for_test()
        before = _balance()
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "max_tokens": 16, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert calls == []
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_endpoint_not_allowlisted_rejects_before_dispatch_and_releases_credit(
        self, api_client, monkeypatch, path,
    ):
        """Distinct from the flag-off case above: hybrid serving stays ON, but
        the operator's own `STRATOCLAVE_VLLM_ENDPOINTS` allowlist no longer
        names this entry's `endpoint_key` (e.g. the endpoint was decommissioned
        from config without the registry entry being removed). `endpoint_is_
        servable` must catch this the same way it catches the flag being off --
        both are "not currently servable", and the direct-dispatch check this
        file exists to prove re-checks the SAME function flag-off does."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        monkeypatch.setenv("STRATOCLAVE_VLLM_ENDPOINTS", json.dumps({}))
        _vllm.reset_for_test()
        before = _balance()
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "max_tokens": 16, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert calls == []
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before


# ---------------------------------------------------------------------------
# Upstream failure modes on the direct, non-streaming dispatch
# (`vllm_invoke_blocking`): every one of these previously fell into the same
# unconditional 502 `bedrock_error_code(e) is None` fallback, which could not
# tell a deterministic bad request (`VllmClientError`, a 4xx the self-hosted
# endpoint itself raised) apart from a genuine transport/connectivity failure.
# ---------------------------------------------------------------------------

def _broken_backend(monkeypatch, handler):
    """Same wiring `vllm_backend` uses, with a caller-supplied handler so each
    failure mode below can drive its own upstream behaviour."""
    client = httpx.Client(base_url="http://vllm.test", transport=httpx.MockTransport(handler))
    _vllm.reset_for_test()
    monkeypatch.setattr(_vllm, "_client_for", lambda key: (client, "http://vllm.test"))


class TestUpstreamFailureModesOnDirectDispatch:
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_upstream_4xx_is_a_clean_400_not_a_retryable_502(self, api_client, monkeypatch, path):
        """A `VllmClientError` (the endpoint's own 4xx -- e.g. prompt +
        max_tokens over its `--max-model-len`) means the request was rejected,
        never ran, and cannot be fixed by retrying or failing over. Getting a
        502 for this would look retryable to a client that retries 5xx,
        reserving credit again for a request that can never succeed. Billing
        must match: `provider_outcome.classify_exception` reads `VllmClient
        Error.status_code` through `classify_http_status` (the same table
        `chat_completions.py`'s other OpenAI-compatible proxy already uses
        for an identical shape), which maps a `400` to `REJECTED_PRE_
        INFERENCE` -- liability `none`, refunded immediately -- instead of
        the generic `SUBMITTED_UNSETTLED` catch-all a `VllmClientError`
        fell into before that classification existed, which kept a full-
        ceiling hold exactly like a genuine transport failure and
        contradicted `docs/LOCAL_MODELS.md`'s own claim that this case "is
        released the same way" a pre-dispatch 400 is."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            return httpx.Response(400, json={"error": "prompt too long for --max-model-len"})

        _broken_backend(monkeypatch, handler)
        before = _balance()
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert json.dumps(resp.json()).count("invalid_request_error") == 1
        assert len(calls) == 1
        assert _balance() == before, "a 4xx the endpoint itself returned must release the hold, not keep it"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    @pytest.mark.parametrize("upstream_status", [500, 429])
    def test_upstream_5xx_and_429_are_502_not_400(self, api_client, monkeypatch, path, upstream_status):
        """A 5xx or a 429 from the endpoint is a transport/capacity failure,
        not a rejected request -- it must stay an `api_error`/502, the
        opposite classification from the 4xx case above, so a caller cannot
        confuse "fix your request" with "try again"."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            return httpx.Response(upstream_status, text="unavailable")

        _broken_backend(monkeypatch, handler)
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        assert json.dumps(resp.json()).count("api_error") == 1
        assert len(calls) == 1
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_connect_failure_is_a_502_failover_class_error(self, api_client, monkeypatch, path):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        _broken_backend(monkeypatch, handler)
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_empty_stream_is_a_502_not_a_fabricated_empty_success(self, api_client, monkeypatch, path):
        """A 200 that closes with zero SSE data frames must not come back as
        a successful, empty response -- `_translate_sse`'s own "empty stream:
        vllm" RuntimeError exists for exactly this, and this is the direct
        (non-router) path's only test of it."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})

        _broken_backend(monkeypatch, handler)
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_malformed_sse_frame_is_a_502(self, api_client, monkeypatch, path):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            body = b'data: {"choices": [{"delta": {"role": "assistant"}}]}\n\ndata: not-json\n\n'
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

        _broken_backend(monkeypatch, handler)
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_malformed_usage_chunk_is_a_502_not_a_billed_zero(self, api_client, monkeypatch, path):
        """A non-numeric `prompt_tokens`/`completion_tokens` in the usage
        chunk must not crash into an unhandled 500, and must not be coerced
        into a silently-wrong charge -- it is a broken stream, the same
        FAILOVER-class error a malformed SSE frame is."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": "pong"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": "not-a-number", "completion_tokens": 2}},
            ]
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

        _broken_backend(monkeypatch, handler)
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_clean_end_without_usage_holds_rather_than_settles_zero(self, api_client, monkeypatch):
        """A stream that ends cleanly (role, content, `finish_reason: stop`,
        `[DONE]`) but never sends vLLM's own usage chunk must not settle as a
        free call -- `anthropic.messages`'s own comment calls that exact shape
        (a billed call recorded as free and fully observed) the C8.1 defect.
        The existing `usage_from_bedrock(None) -> 502 + claim_unobserved`
        handling, already proven for a malformed Bedrock response, must run
        unchanged when `vllm_invoke_blocking` is the one that omitted the key."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": "pong"}, "finish_reason": "stop"}]},
            ]
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

        _broken_backend(monkeypatch, handler)
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 502, resp.text
        assert "usage" in json.dumps(resp.json()).lower()
        assert len(calls) == 1, "the endpoint WAS reached -- this is an observed-but-unbillable call"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        # Whether SUBMITTED_UNSETTLED then holds the reservation or returns it
        # is `_money.Hold.claim_unobserved`'s own policy (`STRATOCLAVE_
        # UNOBSERVED_HOLDS`, `_outcome.refunds_immediately`), already covered
        # by `test_credit_ledger_stateful.py` -- not re-asserted here with a
        # guessed figure. This test's job is only the 502 + "no readable
        # usage" + "the endpoint really was called once" proof above.


# ---------------------------------------------------------------------------
# `_converse_to_openai`'s own tool-use / non-text-content rejection, exercised
# through the real routes rather than as a unit call. The happy-path
# `vllm_backend` fixture is reused on purpose (not `_broken_backend`): the
# proof that this is a LOCAL rejection, not an upstream round trip that
# merely answered fast, is that `calls` (the fake endpoint's own call log)
# stays EMPTY even though the endpoint would have answered normally.
# ---------------------------------------------------------------------------

_ONE_PIXEL_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUB"
    "AScY42YAAAAASUVORK5CYII="
)


#: Each route's OWN tools wire shape -- `/v1/messages` takes Anthropic's
#: `{"name", "input_schema"}`; `/v1/chat/completions` takes OpenAI's
#: `{"type": "function", "function": {"name", "parameters"}}`
#: (`chat_completions._convert_chat_tools` skips anything else, so the
#: wrong shape would build no `toolConfig` at all and this test would prove
#: nothing). Keyed by path so the single parametrized test below exercises
#: each route with a request that route actually accepts as tool-bearing.
_TOOLS_BY_PATH = {
    "/v1/messages": [{
        "name": "get_weather", "description": "current weather",
        "input_schema": {"type": "object", "properties": {}},
    }],
    "/v1/chat/completions": [{
        "type": "function",
        "function": {"name": "get_weather", "description": "current weather",
                      "parameters": {"type": "object", "properties": {}}},
    }],
}


class TestLocalTranslationRejectionsReleaseCreditImmediately:
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_tool_use_is_rejected_before_any_upstream_call_and_credit_is_released(
        self, api_client, path,
    ):
        """A `toolConfig`/`tools` declaration is rejected by `_converse_to_
        openai` before `vllm_invoke`/`vllm_invoke_blocking` ever calls
        `_client_for` -- `calls` staying at 0 is the proof. Billing must
        match `docs/LOCAL_MODELS.md`'s "No charge" claim for this row: the
        hold is released, not kept, exactly like the pre-dispatch #387/#395
        checks above it in that same table."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        resp = client.post(path, json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": "what's the weather in Tokyo?"}],
            "tools": _TOOLS_BY_PATH[path],
        })
        assert resp.status_code == 400, resp.text
        assert "tool" in json.dumps(resp.json()).lower()
        assert len(calls) == 0, "a tool-use request must never reach the self-hosted endpoint"
        assert _balance() == before
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_image_content_block_is_rejected_before_any_upstream_call(self, api_client):
        """Multimodal content is the OTHER non-text shape `_converse_to_
        openai` rejects (P0 is text-only on this transport). An `image`
        block, unlike `cachePoint`/`reasoningContent` below, carries real
        caller content this adapter cannot represent, so it must be
        rejected rather than silently rendered as empty text."""
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": _ONE_PIXEL_PNG_B64,
                }},
            ]}],
        })
        assert resp.status_code == 400, resp.text
        assert "non-text" in json.dumps(resp.json()).lower()
        assert len(calls) == 0, "an image-bearing request must never reach the self-hosted endpoint"
        assert _balance() == before
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)


# ---------------------------------------------------------------------------
# `cachePoint` (prompt-cache marker) and `reasoningContent` (echoed prior-
# turn thinking) carry no content of their own -- `_converse_to_openai` must
# drop them silently rather than reject the request, unlike `toolUse`/
# `image` above. Both reach `_convert_content_blocks` on an ordinary,
# otherwise-plain-text Anthropic Messages request: `cache_control` on any
# content block becomes a `cachePoint` block ALONGSIDE the text block it
# marks, and a `thinking` block from a prior assistant turn becomes a
# `reasoningContent` block.
# ---------------------------------------------------------------------------

class TestCacheAndReasoningMarkersAreDroppedNotRejected:
    def test_cache_control_on_a_text_block_is_not_rejected_as_non_text(self, api_client):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "remember this system prompt",
                 "cache_control": {"type": "ephemeral"}},
            ]}],
        })
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1
        sent_messages = calls[0]["body"]["messages"]
        user_msg = next(m for m in sent_messages if m["role"] == "user")
        assert user_msg["content"] == "remember this system prompt"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    def test_prior_turn_thinking_block_is_dropped_not_rejected(self, api_client):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "stream": False, "max_tokens": 16,
            "messages": [
                {"role": "user", "content": "what is 2+2?"},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "2+2 is 4, a basic sum", "signature": "sig-abc"},
                    {"type": "text", "text": "4"},
                ]},
                {"role": "user", "content": "and 3+3?"},
            ],
        })
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1
        sent_messages = calls[0]["body"]["messages"]
        roles = [m["role"] for m in sent_messages]
        assert roles.count("assistant") == 1
        assistant_msg = next(m for m in sent_messages if m["role"] == "assistant")
        # Only the visible answer survives -- the hidden reasoning trace is
        # dropped, not forwarded as a separate (and unsupported) turn.
        assert assistant_msg["content"] == "4"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)


# ---------------------------------------------------------------------------
# The streaming half of the same two proofs above (upstream 4xx billing,
# local-rejection billing) -- `provider_outcome.classify_exception` is
# shared code, not duplicated per wire, but the two wires dispatch
# differently: `/v1/messages` streaming still goes through InfraRouter
# (`routing.classify`'s FATAL disposition is what stops a `VllmClientError`
# from being retried/failed-over there, see `test_vllm_exceptions_classify_
# correctly`); `/v1/chat/completions` streaming dispatches directly to
# `vllm.vllm_invoke` (this PR's own change). Both land in `_budget_flow.
# run_stream`'s "invoke-time failure" branch, since `vllm_invoke` raises
# `VllmClientError` synchronously -- before returning any stream -- for the
# SAME reason its own docstring gives: "All connect-phase failures raise
# BEFORE returning any stream."
# ---------------------------------------------------------------------------

class TestUpstreamFailureModesOnStreamingDispatch:
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_streaming_upstream_4xx_is_an_in_band_sse_error_and_releases_credit(
        self, api_client, monkeypatch, path,
    ):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path})
            return httpx.Response(400, json={"error": "prompt too long for --max-model-len"})

        _broken_backend(monkeypatch, handler)
        before = _balance()
        with client.stream("POST", path, json={
            "model": VLLM_ALIAS, "stream": True, "max_tokens": 16,
            "messages": [{"role": "user", "content": "ping"}],
        }) as resp:
            assert resp.status_code == 200, resp.read()
            body = resp.read().decode()
        assert "invalid_request_error" in body, body
        assert len(calls) == 1
        assert _balance() == before, "an in-band SSE 4xx error must release the hold, not keep it"
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
    def test_streaming_tool_use_is_rejected_before_any_upstream_call_and_releases_credit(
        self, api_client, path,
    ):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        before = _balance()
        with client.stream("POST", path, json={
            "model": VLLM_ALIAS, "stream": True, "max_tokens": 16,
            "messages": [{"role": "user", "content": "what's the weather in Tokyo?"}],
            "tools": _TOOLS_BY_PATH[path],
        }) as resp:
            assert resp.status_code == 200, resp.read()
            body = resp.read().decode()
        assert "invalid_request_error" in body, body
        assert "tool" in body.lower()
        assert len(calls) == 0, "a tool-use request must never reach the self-hosted endpoint"
        assert _balance() == before
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)

