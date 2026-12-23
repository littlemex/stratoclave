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
    `thinking_types=()` are set explicitly rather than left to the loader's
    own defaults (this test constructs `ModelEntry` directly, bypassing
    `_parse_entry`), so this file's assertions hold regardless of whether
    the sibling PR that changes those loader defaults has landed yet."""
    base = dict(
        provider="anthropic", bedrock_model_id=VLLM_MODEL_ID, bedrock_region="",
        aliases=(VLLM_ALIAS,), wire_protocol="messages", pricing_key="vllm",
        served_by="vllm", endpoint_key=VLLM_ENDPOINT_KEY,
        max_output_tokens=256, thinking_types=(),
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

    monkeypatch.setattr("mvp.models._REGISTRY", (_vllm_entry(),))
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
# Gap #3: /v1/chat/completions, both modes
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


# ---------------------------------------------------------------------------
# Servability: flag off / endpoint not allowlisted -> clean 400, no charge
# ---------------------------------------------------------------------------

class TestServabilityRejectionReleasesCredit:
    def test_flag_off_rejects_before_dispatch_and_releases_credit(self, api_client, monkeypatch):
        client, mock_bedrock, mock_chat_bedrock, mock_routing, calls = api_client
        monkeypatch.setenv("HYBRID_SERVING_ENABLED", "false")
        _vllm.reset_for_test()
        before = _balance()
        resp = client.post("/v1/messages", json={
            "model": VLLM_ALIAS, "max_tokens": 16, "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        })
        assert resp.status_code == 400, resp.text
        assert calls == []
        _assert_bedrock_never_called(mock_bedrock, mock_chat_bedrock, mock_routing)
        assert _balance() == before
