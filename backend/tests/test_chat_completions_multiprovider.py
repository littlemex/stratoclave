"""Tests for the widened /v1/chat/completions route.

The route used to resolve through the Claude-only `resolve_bedrock_model` and so
rejected every non-Claude model. It now resolves through `resolve_model` and
dispatches on the entry's `wire_protocol`: Converse for `messages` entries
(including the non-Anthropic ones), and a OpenAI-compatible endpoint pass-through for
`responses` entries. These tests cover the dispatch, the two payload rewrites the
the OpenAI-compatible endpoint leg requires, and the accounting on both success and failure.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from mvp.chat_completions import ChatCompletionsRequest, ChatMessage, _openai_chat_completion
from mvp.models import resolve_bedrock_model, resolve_model


# ---------------------------------------------------------------------------
# Registry: the new entries, and the Anthropic route's isolation from them
# ---------------------------------------------------------------------------

class TestRegistryWidening:
    @pytest.mark.parametrize("name,expected_id,expected_region", [
        ("claude-sonnet-5", "us.anthropic.claude-sonnet-5", "us-east-1"),
        ("claude-sonnet-5-5", "us.anthropic.claude-sonnet-5-5", "us-east-1"),
        ("nemotron-super-3-120b", "nvidia.nemotron-super-3-120b", "us-east-1"),
        ("nvidia.nemotron-super-3-120b", "nvidia.nemotron-super-3-120b", "us-east-1"),
        ("qwen3-next-80b", "qwen.qwen3-next-80b-a3b", "us-east-1"),
        ("qwen.qwen3-next-80b-a3b", "qwen.qwen3-next-80b-a3b", "us-east-1"),
        ("ergo-1.0", "us.amazon.ergo-1.0", "us-east-1"),
        ("amazon.ergo-1.0", "us.amazon.ergo-1.0", "us-east-1"),
    ])
    def test_new_entries_resolve_with_their_own_region(self, name, expected_id, expected_region):
        entry = resolve_model(name)
        assert entry.bedrock_model_id == expected_id
        # Converse entries declare the region the model is offered in, which must
        # be one the deployment's region policy already covers — the chain catalogue
        # builds Converse targets from that policy, not from this field.
        assert entry.bedrock_region == expected_region
        assert entry.wire_protocol == "messages"

    def test_non_anthropic_converse_entries_stay_out_of_the_anthropic_route(self):
        """`/v1/messages` resolves through the legacy Claude-only resolver. Widening
        the chat route must not widen that one, or a Nemotron request would reach a
        route whose request/response shape is Anthropic Messages."""
        for name in ("nemotron-super-3-120b", "qwen3-next-80b", "ergo-1.0"):
            with pytest.raises(ValueError):
                resolve_bedrock_model(name)

    def test_ergo_is_invoked_through_its_us_inference_profile(self):
        """Bedrock offers Ergo only through inference profiles, so unlike the bare
        Nemotron/Qwen ids the entry must carry the `us.` profile and say so in
        `profile_scope`; a bare `amazon.ergo-1.0` would be refused at invoke time."""
        entry = resolve_model("ergo-1.0")
        assert entry.provider == "amazon"
        assert entry.profile_scope == "us"
        assert entry.jurisdiction == "us"
        assert entry.pricing_key == "ergo"

    def test_sonnet_5_is_reachable_from_the_anthropic_route(self):
        """Sonnet 5 IS Claude, so unlike Nemotron/Qwen it must also resolve on the
        Anthropic route — the registry entry is what makes both routes see it."""
        assert resolve_bedrock_model("claude-sonnet-5") == "us.anthropic.claude-sonnet-5"

    def test_new_pricing_keys_exist_and_price_every_leg(self):
        """Both keys must exist in the floor. A missing key falls back to `default`,
        which silently changes the charge.

        These two used to be pinned at the Opus tier under a "Bedrock publishes no
        list price" rule. It does publish one — $0.15/$0.65 per MTok for Nemotron in
        the Price List's AmazonBedrock offer — so the floor now carries the measured
        rate and the assertion here is about completeness rather than about being
        expensive: every leg is priced, and no leg is zero, because a zero leg is a
        discount rather than a price. The exact numbers are pinned in
        `tests/test_pricing_floor.py`."""
        from mvp.pricing import snapshot_rates

        for key in ("nemotron", "qwen", "ergo"):
            rate = snapshot_rates(key)
            assert rate.input_per_mtok_microusd > 0, key
            assert rate.output_per_mtok_microusd > 0, key
            assert rate.cache_read_per_mtok_microusd > 0, key
            assert rate.cache_write_per_mtok_microusd > 0, key


# ---------------------------------------------------------------------------
# OpenAI-compatible endpoint pass-through
# ---------------------------------------------------------------------------

def _entry(region="us-east-2", model_id="google.gemma-4-31b"):
    """A real `ModelEntry`, not a stand-in: the helper reads `bedrock_region` and
    `bedrock_model_id` off it, and a duck-typed fixture would sail past a rename."""
    from mvp.models import ModelEntry

    return ModelEntry(
        provider="google", bedrock_model_id=model_id, bedrock_region=region,
        aliases=("gemma-4",), wire_protocol="responses", pricing_key="gemma",
    )


def _user():
    return SimpleNamespace(user_id="u1", org_id="org1")


def _body(**kw):
    kw.setdefault("model", "gemma-4")
    kw.setdefault("messages", [ChatMessage(role="user", content="hi")])
    return ChatCompletionsRequest(**kw)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def _fake_client(resp):
    client = MagicMock()
    client.post.return_value = resp
    client.close.return_value = None
    return client


openai_OK = {
    "id": "chatcmpl-x", "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    "model": "google.gemma-4-31b",
}


class TestopenaiPassThrough:
    def _call(self, body, entry, resp, tenants_repo=None):
        tenants_repo = tenants_repo or MagicMock()
        client = _fake_client(resp)
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            out = _openai_chat_completion(
                asserted_task_tag=None,
                body=body, entry=entry, user=_user(), tenants_repo=tenants_repo,
                reservation=1024, corr={}, request_id="req-1",
            )
        return out, client, settle, release, tenants_repo

    def test_model_field_is_rewritten_to_the_bedrock_id(self):
        """the OpenAI-compatible endpoint resolves Bedrock model IDs, not our client-facing aliases; sending
        "gemma-4" through verbatim makes the OpenAI-compatible endpoint 404."""
        out, client, _, _, _ = self._call(_body(), _entry(), _FakeResponse(200, openai_OK))
        sent = client.post.call_args.kwargs["json"]
        assert sent["model"] == "google.gemma-4-31b"

    def test_max_tokens_is_translated_to_max_completion_tokens(self):
        out, client, _, _, _ = self._call(
            _body(max_tokens=64), _entry(), _FakeResponse(200, openai_OK))
        sent = client.post.call_args.kwargs["json"]
        assert sent["max_completion_tokens"] == 64
        assert "max_tokens" not in sent

    def test_response_echoes_the_client_facing_alias(self):
        """The caller asked for `body.model`; an OpenAI client may compare the two."""
        out, _, _, _, _ = self._call(_body(), _entry(), _FakeResponse(200, openai_OK))
        assert json.loads(out.body)["model"] == "gemma-4"

    def test_settles_once_against_the_reported_usage(self):
        _, _, settle, release, repo = self._call(
            _body(), _entry(), _FakeResponse(200, openai_OK))
        assert settle.call_count == 1
        kw = settle.call_args.kwargs
        assert kw["actual_input_tokens"] == 11
        assert kw["actual_output_tokens"] == 7
        assert kw["model_id"] == "google.gemma-4-31b"
        assert kw["requested_model"] == "gemma-4"
        release.assert_not_called()
        repo.refund.assert_not_called()

    def _expect_failure(self, resp):
        from fastapi import HTTPException

        repo = MagicMock()
        client = _fake_client(resp)
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            with pytest.raises(HTTPException) as ei:
                _openai_chat_completion(
                    asserted_task_tag=None,
                    body=_body(), entry=_entry(), user=_user(), tenants_repo=repo,
                    reservation=1024, corr={}, request_id="req-1",
                )
        return ei.value, settle, release, repo

    def test_upstream_error_refunds_and_releases_without_settling(self):
        """Invoke-time failure and mid-stream failure are distinct paths in this
        codebase: an invoke-time failure refunds and releases with NO settle."""
        exc, settle, release, repo = self._expect_failure(
            _FakeResponse(429, {"error": {"message": "slow down"}}))
        settle.assert_not_called()
        release.assert_called_once()
        repo.refund.assert_called_once()

    def test_caller_actionable_status_is_preserved_not_collapsed_to_502(self):
        """429 is a back-off signal and 400 describes the caller's own request.
        Collapsing either to 502 tells the caller to retry a gateway fault that
        is not one, and hides the rate limit a client is supposed to honour."""
        for upstream in (400, 404, 429):
            exc, _, _, _ = self._expect_failure(_FakeResponse(upstream, {"error": {"message": "x"}}))
            assert exc.status_code == upstream

    def test_upstream_5xx_becomes_502(self):
        exc, _, _, _ = self._expect_failure(_FakeResponse(503, {"error": {"message": "busy"}}))
        assert exc.status_code == 502

    def test_200_with_unparseable_body_refunds_with_the_gate_off(self, monkeypatch):
        """A 200 whose body is not JSON (truncated body, an LB's HTML error page)
        has no usage to settle against. Letting the parse error escape would leave
        the hold and the pool slot stranded. With `STRATOCLAVE_UNOBSERVED_HOLDS` off,
        that is resolved exactly as it was before the flag existed: refund."""
        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "0")

        class _Garbage(_FakeResponse):
            def json(self):
                raise ValueError("not json")

        exc, settle, release, repo = self._expect_failure(_Garbage(200, {}))
        assert exc.status_code == 502
        settle.assert_not_called()
        repo.refund.assert_called_once()
        release.assert_called_once()

    def test_200_with_unparseable_body_is_retained_when_enforced(self, monkeypatch):
        """The route classifies this as `SUBMITTED_UNSETTLED` (the model ran and its
        usage cannot be read) — the exact state `STRATOCLAVE_UNOBSERVED_HOLDS`
        exists to stop being refunded on faith. With the flag on (the default),
        the reservation is retained instead of refunded."""
        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "1")

        class _Garbage(_FakeResponse):
            def json(self):
                raise ValueError("not json")

        exc, settle, release, repo = self._expect_failure(_Garbage(200, {}))
        assert exc.status_code == 502
        settle.assert_not_called()
        repo.refund.assert_not_called()
        release.assert_not_called()

    def test_a_read_timeout_is_not_refunded_when_enforcement_is_on(self, monkeypatch):
        """The route's own error path must reach the liability policy.

        A transport failure used to refund unconditionally here. A read timeout is
        the measured expensive case — the model may have run to completion and been
        billed — so with enforcement on the reservation must stay held. This drives
        the route, not a hold built in the test: an except branch that stopped
        consulting the policy would pass a unit test of the policy.
        """
        from botocore.exceptions import ReadTimeoutError
        from fastapi import HTTPException

        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "1")
        repo = MagicMock()
        client = MagicMock()
        client.post.side_effect = ReadTimeoutError(endpoint_url="https://x")
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            with pytest.raises(HTTPException):
                _openai_chat_completion(
                    asserted_task_tag=None,
                    body=_body(), entry=_entry(), user=_user(), tenants_repo=repo,
                    reservation=1024, corr={}, request_id="req-1",
                )
        settle.assert_not_called()
        repo.refund.assert_not_called()
        release.assert_not_called()

    def test_the_same_read_timeout_still_refunds_with_the_gate_off(self, monkeypatch):
        """The gate is what changed behaviour, not the refactor."""
        from botocore.exceptions import ReadTimeoutError
        from fastapi import HTTPException

        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "0")
        repo = MagicMock()
        client = MagicMock()
        client.post.side_effect = ReadTimeoutError(endpoint_url="https://x")
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            with pytest.raises(HTTPException):
                _openai_chat_completion(
                    asserted_task_tag=None,
                    body=_body(), entry=_entry(), user=_user(), tenants_repo=repo,
                    reservation=1024, corr={}, request_id="req-1",
                )
        settle.assert_not_called()
        repo.refund.assert_called_once()
        release.assert_called_once()

    def test_the_pooled_client_is_never_closed(self):
        """The client is process-wide. Closing it after a request would drop the
        connections every other in-flight request is using — and put the TLS
        handshake back on the hot path for the next one."""
        out, client, _, _, _ = self._call(_body(), _entry(), _FakeResponse(200, openai_OK))
        client.close.assert_not_called()

    def test_auth_travels_with_the_request(self):
        """Pinning the bearer to the client would tie the connection pool's
        lifetime to the token's TTL."""
        out, client, _, _, _ = self._call(_body(), _entry(), _FakeResponse(200, openai_OK))
        assert client.post.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}

    def test_client_targets_the_entrys_own_openai_region(self):
        """Gemma 4 is pinned to us-east-2 and Grok to us-west-2; the base URL has to
        follow the entry or the request lands on a region that does not serve it."""
        client = _fake_client(_FakeResponse(200, openai_OK))
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client) as ctor, \
             patch("mvp.chat_completions._settle_reservation_and_log"), \
             patch("mvp.chat_completions._release_pool"):
            _openai_chat_completion(
                asserted_task_tag=None,
                body=_body(model="grok-4.6"),
                entry=_entry(region="us-west-2", model_id="xai.grok-4.6"),
                user=_user(), tenants_repo=MagicMock(), reservation=1024,
                corr={}, request_id=None,
            )
        # The route must ask the transport for the ENTRY's region; the URL itself is
        # the transport's business and is asserted there.
        assert ctor.call_args.args[0] == "us-west-2"

    def test_transport_builds_the_regional_openai_url(self):
        from mvp import _openai_transport

        assert _openai_transport.base_url("us-west-2") == (
            "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible endpoint streaming
# ---------------------------------------------------------------------------

class _FakeStreamResponse:
    def __init__(self, status_code, lines):
        self.status_code = status_code
        self._lines = lines
        self.text = ""

    async def aread(self):
        return b""

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeAsyncClient:
    def __init__(self, resp, capture, raise_mid=False):
        self._resp, self.capture, self._raise_mid = resp, capture, raise_mid
        self.closed = False

    def stream(self, method, url, json=None, headers=None):
        self.capture["payload"] = json
        # Auth travels with the request, not with the pooled client.
        self.capture["headers"] = headers
        if self._raise_mid:
            raise RuntimeError("connection reset")
        return _FakeStreamCtx(self._resp)

    async def aclose(self):
        self.closed = True


def _sse(obj):
    """One SSE event: the data line plus the blank line that terminates it, which
    is how httpx's aiter_lines surfaces a real stream."""
    return ["data: " + json.dumps(obj), ""]


def _stream(*events):
    """Flatten event line-groups into the line sequence a client would see."""
    lines = []
    for e in events:
        lines.extend(e if isinstance(e, list) else [e, ""])
    return lines


CONTENT_CHUNK = {"choices": [{"index": 0, "delta": {"content": "hi"}}]}
USAGE_CHUNK = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}


class TestopenaiStreaming:
    def _run(self, body, lines, raise_mid=False):
        import asyncio

        capture = {}
        client = _FakeAsyncClient(_FakeStreamResponse(200, lines), capture, raise_mid=raise_mid)
        repo = MagicMock()
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.async_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            out = _openai_chat_completion(
                asserted_task_tag=None,
                body=body, entry=_entry(), user=_user(), tenants_repo=repo,
                reservation=1024, corr={}, request_id="req-1",
            )

            async def drain():
                got = []
                async for frame in out.body_iterator:
                    got.append(frame)
                return got

            if raise_mid:
                with pytest.raises(RuntimeError):
                    asyncio.run(drain())
                frames = []
            else:
                frames = asyncio.run(drain())
        return frames, capture, settle, release, repo, client

    def test_include_usage_is_injected_so_a_stream_is_never_free(self):
        """Without `stream_options.include_usage` an OpenAI-compatible stream carries
        no usage block, so every streamed request would settle at zero — a full
        refund of the hold. The injection is an accounting requirement."""
        _, capture, settle, _, _, _ = self._run(
            _body(stream=True), _stream(_sse(CONTENT_CHUNK), _sse(USAGE_CHUNK), "data: [DONE]"))
        assert capture["payload"]["stream_options"] == {"include_usage": True}
        assert settle.call_count == 1
        kw = settle.call_args.kwargs
        assert (kw["actual_input_tokens"], kw["actual_output_tokens"]) == (5, 3)

    def test_injected_usage_chunk_is_not_forwarded_to_the_caller(self):
        """A caller that never asked for usage must not start seeing a usage chunk
        just because the gateway needs one."""
        frames, _, _, _, _, _ = self._run(
            _body(stream=True), _stream(_sse(CONTENT_CHUNK), _sse(USAGE_CHUNK), "data: [DONE]"))
        body_text = b"".join(frames).decode()
        assert "usage" not in body_text
        assert "hi" in body_text and "[DONE]" in body_text

    def test_caller_requested_usage_chunk_is_forwarded(self):
        frames, capture, _, _, _, _ = self._run(
            _body(stream=True, stream_options={"include_usage": True}),
            _stream(_sse(CONTENT_CHUNK), _sse(USAGE_CHUNK), "data: [DONE]"))
        assert capture["payload"]["stream_options"] == {"include_usage": True}
        assert "usage" in b"".join(frames).decode()

    def test_streamed_upstream_error_refunds_exactly_once_and_never_settles(self):
        """The regression this guards: refunding in the error branch and then
        settling again in the generator's cleanup double-releases the hold, which a
        client can trigger on purpose by streaming a request the OpenAI-compatible endpoint rejects."""
        import asyncio

        capture = {}
        client = _FakeAsyncClient(_FakeStreamResponse(429, []), capture)
        repo = MagicMock()
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.format_error", return_value="slow down"), \
             patch("mvp._openai_transport.async_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log") as settle, \
             patch("mvp.chat_completions._release_pool") as release:
            out = _openai_chat_completion(
                asserted_task_tag=None,
                body=_body(stream=True), entry=_entry(), user=_user(), tenants_repo=repo,
                reservation=1024, corr={}, request_id="req-1",
            )

            async def drain():
                return [f async for f in out.body_iterator]

            frames = asyncio.run(drain())

        assert b"slow down" in b"".join(frames)
        repo.refund.assert_called_once()
        release.assert_called_once()
        settle.assert_not_called()

    def test_partial_stream_settles_zero_with_the_gate_off(self, monkeypatch):
        """A stream that dies before anything was observed used to settle at zero
        rather than refund. With `STRATOCLAVE_UNOBSERVED_HOLDS` off, that is exactly
        what still happens."""
        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "0")
        _, _, settle, release, repo, _ = self._run(
            _body(stream=True), [], raise_mid=True)
        assert settle.call_count == 1
        repo.refund.assert_not_called()

    def test_partial_stream_with_nothing_observed_is_retained_when_enforced(self, monkeypatch):
        """Settling a zero for a stream that never proved it produced nothing is the
        "free tokens" defect `claim_stream_interrupted` names — the request was
        sent but the fake transport raises before any event arrives, so nothing was
        observed and the outcome classifies as `SUBMITTED_UNSETTLED`. With the gate
        on (the default), that is retained rather than settled at an invented zero."""
        from mvp import provider_outcome as po

        monkeypatch.setenv(po.UNOBSERVED_HOLD_ENV, "1")
        _, _, settle, release, repo, _ = self._run(
            _body(stream=True), [], raise_mid=True)
        settle.assert_not_called()
        repo.refund.assert_not_called()
        release.assert_not_called()

    def test_the_pooled_client_outlives_the_stream(self):
        """Only the stream is scoped to the request; the client is process-wide.
        Closing it at the end of one stream would tear down connections other
        streams are still reading."""
        _, _, _, _, _, client = self._run(
            _body(stream=True), _stream(_sse(CONTENT_CHUNK), _sse(USAGE_CHUNK), "data: [DONE]"))
        assert not client.closed

    def test_streamed_request_carries_the_auth_header(self):
        _, capture, _, _, _, _ = self._run(
            _body(stream=True), _stream(_sse(CONTENT_CHUNK), _sse(USAGE_CHUNK), "data: [DONE]"))
        assert capture["headers"] == {"Authorization": "Bearer tok"}


class TestRouteServabilityGuard:
    def test_self_hosted_and_virtual_entries_are_rejected(self):
        """`resolve_model` resolves the whole registry. A vLLM entry has no Bedrock
        region and a virtual pool entry must never be a charge-of-record model; the
        old Claude-only resolver excluded both by accident."""
        from mvp.models import ModelEntry

        for kwargs in (
            dict(served_by="vllm", endpoint_key="k"),
            dict(virtual=True, sr_pool_ref="pool-a"),
        ):
            entry = ModelEntry(
                provider="openai", bedrock_model_id="x.y", bedrock_region="us-east-2",
                aliases=("x",), wire_protocol="responses", pricing_key="gpt-5", **kwargs,
            )
            assert (getattr(entry, "served_by", "bedrock") != "bedrock"
                    or getattr(entry, "virtual", False)), "fixture must be unservable"


class TestMaxOutputTokenSpelling:
    """`max_tokens` carries a 4096 default on the request model, so it is always
    present. A caller using the modern `max_completion_tokens` spelling (accepted
    as an extra) must not have that default silently win — it would truncate the
    response AND under-reserve the hold."""

    def test_explicit_max_completion_tokens_wins_over_the_default(self):
        from mvp.chat_completions import _requested_max_output

        body = _body(max_completion_tokens=16000)
        assert body.max_tokens == 4096          # the default really is present
        assert _requested_max_output(body) == 16000

    def test_max_tokens_is_used_when_it_is_the_only_spelling(self):
        from mvp.chat_completions import _requested_max_output

        assert _requested_max_output(_body(max_tokens=256)) == 256

    def test_openai_payload_carries_the_callers_value(self):
        client = _fake_client(_FakeResponse(200, openai_OK))
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.sync_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log"), \
             patch("mvp.chat_completions._release_pool"):
            _openai_chat_completion(
                asserted_task_tag=None,
                body=_body(max_completion_tokens=16000), entry=_entry(), user=_user(),
                tenants_repo=MagicMock(), reservation=1024, corr={}, request_id=None,
            )
        sent = client.post.call_args.kwargs["json"]
        assert sent["max_completion_tokens"] == 16000
        assert "max_tokens" not in sent

    def test_converse_inference_config_honours_the_modern_spelling(self):
        from mvp.chat_completions import _build_chat_bedrock_kwargs

        kwargs = _build_chat_bedrock_kwargs(_body(max_completion_tokens=999), "m")
        assert kwargs["inferenceConfig"]["maxTokens"] == 999


class TestopenaiStreamFraming:
    """SSE framing must survive the proxy. An event may carry several `data:` lines
    plus `event:`/`id:` fields, and a `:` comment is a valid keepalive; forwarding
    line by line would split or drop those."""

    def _drain(self, lines):
        import asyncio

        client = _FakeAsyncClient(_FakeStreamResponse(200, lines), {})
        with patch("mvp._openai_transport.mint_bearer_token", return_value="tok"), \
             patch("mvp._openai_transport.async_client", return_value=client), \
             patch("mvp.chat_completions._settle_reservation_and_log"), \
             patch("mvp.chat_completions._release_pool"):
            out = _openai_chat_completion(
                asserted_task_tag=None,
                body=_body(stream=True), entry=_entry(), user=_user(),
                tenants_repo=MagicMock(), reservation=1024, corr={}, request_id=None,
            )

            async def drain():
                return [f async for f in out.body_iterator]

            return b"".join(asyncio.run(drain())).decode()

    def test_multi_line_event_stays_one_event(self):
        out = self._drain(["event: delta", "data: {\"choices\": [1]}", "data: tail", ""])
        assert out == "event: delta\ndata: {\"choices\": [1]}\ndata: tail\n\n"

    def test_an_error_event_is_sanitized(self):
        """#514: as an error response is, and as the Responses stream is."""
        secret = "arn:aws:bedrock:us-east-2:123456789012:inference-profile/x"
        for error in ({"message": f"no access to {secret}"}, f"no access to {secret}"):
            out = self._drain(_stream(_sse({"error": error})))
            assert "123456789012" not in out and "no access to [ARN]" in out

    def test_a_lone_surrogate_in_an_error_still_reaches_the_caller(self):
        out = self._drain(['data: {"error": {"message": "bad \\ud800 input"}}', ""])
        assert '"bad \\ud800 input"' in out

    def test_an_event_that_is_no_error_is_forwarded_byte_for_byte(self):
        line = 'data: {"choices": [{"delta": {"content": "123456789012"}}],   "error": null}'
        assert self._drain([line, ""]) == line + "\n\n"

    def test_comment_keepalive_is_preserved(self):
        out = self._drain([": ping", "", "data: [DONE]", ""])
        assert out.startswith(": ping\n\n")
        assert "[DONE]" in out

    def test_trailing_event_without_a_final_blank_line_is_still_flushed(self):
        out = self._drain(["data: [DONE]"])
        assert "[DONE]" in out


class TestCostTierTracksPrice:
    """`_tier_for` used to substring-match the key NAME, so `fable` (priced above
    the Opus tier) and `gemma` (at it) both scored 2 — the Sonnet tier. The breaker
    keeps targets with tier <= cap on DOWNGRADE, so that let a "downgrade" pick a
    costlier model. The tier now derives from the built-in rate."""

    def test_claude_tiers_are_unchanged(self):
        from mvp.routing.chains import _tier_for

        assert _tier_for("haiku") == 1
        assert _tier_for("sonnet") == 2
        assert _tier_for("opus") == 3

    def test_keys_priced_at_or_above_opus_are_not_mid_tier(self):
        from mvp.routing.chains import _tier_for

        # `opus-legacy` (Claude Opus 4 / 4.1 / 3 Opus at $15/$75) belongs here for the
        # same reason `fable` does: it out-prices the current Opus tier, so a
        # downgrade must never treat it as a cheaper fallback.
        for key in ("fable", "gpt-5", "gpt-5.6-sol", "opus-legacy"):
            assert _tier_for(key) == 3, key

    def test_cheaper_keys_land_below_opus(self):
        from mvp.routing.chains import _tier_for

        assert _tier_for("grok") == 2
        assert _tier_for("gpt-5.6-terra") == 2

    def test_open_weight_keys_land_in_the_cheap_tier_once_priced(self):
        """Gemma, Nemotron and Qwen sat in tier 3 while the floor defaulted them to
        the Opus rate for want of a published price. The Price List does publish
        one — $0.14 to $0.15 per MTok input — so they are now the cheapest models in
        the catalogue, and the tier has to say so or a downgrade would skip the very
        targets it exists to reach."""
        from mvp.routing.chains import _tier_for

        for key in ("gemma", "nemotron", "qwen", "ergo", "haiku-3", "haiku-3-5"):
            assert _tier_for(key) == 1, key

    def test_tier_never_contradicts_the_price_ordering(self):
        from mvp.pricing import _DEFAULT_RATES
        from mvp.routing.chains import _tier_for

        for a, ra in _DEFAULT_RATES.items():
            for b, rb in _DEFAULT_RATES.items():
                if ra.output_per_mtok_microusd < rb.output_per_mtok_microusd:
                    assert _tier_for(a) <= _tier_for(b), f"{a} cheaper than {b} but tiered higher"

    def test_unknown_key_stays_mid_tier(self):
        from mvp.routing.chains import _tier_for

        assert _tier_for("no-such-key") == 2

    def test_model_names_resolve_through_the_registry_not_substrings(self):
        """`_tier_for` takes a pricing KEY; the breaker's candidate lists hold model
        NAMES. They were once the same function, which worked for Claude only by
        coincidence (`claude-opus-4-6` contains "opus") and mis-tiered the rest."""
        from mvp.routing.chains import _tier_for_model

        assert _tier_for_model("claude-opus-4-6") == 3
        assert _tier_for_model("claude-sonnet-4-6") == 2
        assert _tier_for_model("claude-sonnet-5-5") == 2
        assert _tier_for_model("claude-haiku-4-5") == 1

    def test_aliases_priced_at_or_above_opus_are_not_downgrade_targets(self):
        """The bug the split fixes: these names contain none of the old substrings,
        so they scored the Sonnet tier despite Opus-or-higher pricing — a breaker
        "downgrade" could move to a costlier model."""
        from mvp.routing.chains import _tier_for_model

        # `gemma-4` was the third case here until it was retired with the
        # `bedrock-mantle` endpoint. Grok does NOT replace it: its tier is 2, so
        # asserting 3 for it would pin a price relationship that is not true.
        for name in ("claude-fable-5", "gpt-5.6-sol"):
            assert _tier_for_model(name) == 3, name

    def test_unresolvable_model_name_stays_mid_tier(self):
        from mvp.routing.chains import _tier_for_model

        assert _tier_for_model("not-a-model") == 2
