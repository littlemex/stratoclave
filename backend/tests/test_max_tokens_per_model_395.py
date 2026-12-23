"""#395: `max_tokens` was capped at a single flat 65536 for every model on
`/v1/messages`, `/v1/chat/completions` and `/openai/v1/responses`, as a
Pydantic field constraint evaluated before the request's model is even known.
Claude Code 2.1.348's own default `max_tokens` for `claude-sonnet-5` is
128000 -- higher than the flat cap -- so every Claude Code call through this
gateway 422'd on its first model call, before any output at all.

Root cause and real limits, confirmed live against real Bedrock (`converse`,
us-east-1, 2026-12-23): requesting an absurdly high `maxTokens` against every
Converse (`wire_protocol="messages"`) model family in the registry and
reading the real ceiling back out of Bedrock's own `ValidationException`
("The maximum tokens you requested exceeds the model limit of N"), then
confirming the boundary both ways (`N` accepted, `N+1` rejected) for every
directly-probed Claude entry, including `claude-sonnet-5` and
`claude-opus-5-6`. Six Claude 3.x / Opus-4 families could not be probed this
way -- Bedrock answers `ResourceNotFoundException` ("this model version has
reached the end of its life") for all six -- so they stay unconfirmed. The
OpenAI-compatible Responses surface (`wire_protocol="responses"`) enforces no
ceiling at all up to 50,000,000 for every `responses` entry the probe could
reach -- every one except `gpt-6.3-astra`, throttled at every value tried and
so never actually confirmed either way -- so every `responses` entry stays
unconfirmed too; see `mvp.models.ModelEntry.max_output_tokens`'s own
docstring for the full probe writeup.

The fix is the same shape as #387's `thinking_types`:

1. `ModelEntry.max_output_tokens` (`mvp/models.py`) -- a per-model fact from
   the registry/catalog, `None` meaning "not yet confirmed" -- plus two pure
   functions: `max_output_tokens_ceiling()` (the number alone, used by this
   file's own pure tests and anything that only needs the number) and
   `max_output_tokens_rejection()` (the `(ceiling, message)` pair every route
   actually raises with, so the three routes' rejections stay in the same
   words and an unconfirmed model's message does not falsely claim a probed
   fact about it). Both fall back to `UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING`
   (the same flat 65536 every model was validated against before this field
   existed) when unconfirmed -- including when the model cannot be resolved
   at all, so this check never fails OPEN to the much larger Pydantic guard.
2. Each Pydantic request field's `le=` bound moved from 65536 (a de facto
   per-model cap applied before any model was even resolved) to 1,000,000 (a
   pathological-input guard only, comfortably above the highest confirmed
   ceiling on record, 262144).
3. `/v1/messages` and `/v1/chat/completions` check `max_tokens` against the
   cascade-resolved FINAL model, next to their existing #387 thinking-type
   check (same reasoning, same release-on-reject mechanism). #397
   (`test_cascade_capability_filter_397.py`) removed the separate, earlier
   check this file originally also had against the NAMED model, before any
   reservation: that ordering could reject a request a cascade would have
   served fine on a different, cascade-resolved model, since it ran before
   the cascade ever got the chance to reroute — the exact bug #397 reports.
   The P0-11 cascade itself is now capability-aware instead
   (`required_max_output_tokens`/`required_thinking_type` on
   `reserve_credit_for_model`), so it already prefers a candidate whose own
   confirmed ceiling/`thinking_types` cover this request when one exists in
   the chain; the single check that remains here is therefore the backstop
   for when none does, not a second, redundant enforcement point.
   `/openai/v1/responses` checks only against the NAMED model, unchanged by
   #397 (see its own comment, and `mvp.chat_completions`'s identical one for
   the `responses` wire protocol there, for why the post-cascade case stays
   a documented, currently-inert gap for that protocol specifically).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Optional
from unittest.mock import patch

import pydantic
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp.anthropic import AnthropicMessagesRequest
from mvp.anthropic import router as anthropic_router
from mvp.authz import _PERMS_CACHE
from mvp.chat_completions import router as chat_router
from mvp.deps import get_current_user
from mvp.models import (
    ModelEntry,
    UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING,
    load_registry,
    max_output_tokens_ceiling,
    max_output_tokens_rejection,
    resolve_model,
)
from mvp.openai_responses import router as responses_router

# Real registry entries (see backend/mvp/defaults/models.json), independently
# probed live and pinned in this fix's PR description.
SONNET_5 = "us.anthropic.claude-sonnet-5"             # Claude Code's own default model; ceiling 128000
OPUS_5_6 = "us.anthropic.claude-opus-5-6"              # second #395 repro leg; ceiling 128000
OPUS_4_1 = "us.anthropic.claude-opus-4-1-20250805-v1:0"  # lowest confirmed ceiling among live models: 32000


# ---------------------------------------------------------------------------
# Pure function: max_output_tokens_ceiling
# ---------------------------------------------------------------------------


def _entry(**over) -> ModelEntry:
    base = dict(
        provider="anthropic",
        bedrock_model_id="us.anthropic.claude-opus-5",
        bedrock_region="us-east-1",
        aliases=("claude-opus-5",),
        wire_protocol="messages",
        pricing_key="opus",
        profile_scope="us",
        model_family="opus",
    )
    base.update(over)
    return ModelEntry(**base)


class TestMaxOutputTokensCeiling:
    def test_unconfirmed_entry_falls_back_to_the_legacy_flat_ceiling(self):
        """`max_output_tokens=None` (not yet confirmed) is the pre-#395
        behaviour: the same flat number every model was validated against,
        not an invented per-model fact."""
        assert max_output_tokens_ceiling(_entry()) == UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING

    def test_confirmed_entry_returns_its_own_number_not_the_fallback(self):
        entry = _entry(max_output_tokens=128000)
        assert max_output_tokens_ceiling(entry) == 128000

    def test_a_confirmed_ceiling_below_the_legacy_flat_number_is_still_honoured(self):
        """The fix must be able to LOWER the effective ceiling too, not just
        raise it -- Opus 4.1's real ceiling (32000) is below the legacy flat
        65536, and a confirmed fact must win over the fallback either way."""
        entry = _entry(max_output_tokens=32000)
        assert max_output_tokens_ceiling(entry) == 32000
        assert max_output_tokens_ceiling(entry) < UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING


class TestMaxOutputTokensRejection:
    """Direct tests of `max_output_tokens_rejection` itself -- added after
    Opus 5.6's second review of this PR pointed out that no test exercised
    this function directly: every route test below only exercises it
    THROUGH an HTTP call, so a break in its message wording or its `param`
    handling specifically -- as opposed to the ceiling number, which
    `TestMaxOutputTokensCeiling` above and this function's own internal call
    to `max_output_tokens_ceiling()` both cover -- would not necessarily be
    caught anywhere else."""

    def test_entry_none_fails_closed_to_the_legacy_flat_ceiling(self):
        """`entry=None` must behave exactly like a registered-but-
        unconfirmed entry, not fall through to some larger number -- this is
        the fail-closed behaviour #395's fix added for a model the registry
        itself could not resolve."""
        ceiling, message = max_output_tokens_rejection(None, 999_999, "some-unresolvable-id")
        assert ceiling == UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING
        assert str(UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING) in message

    def test_entry_none_message_does_not_claim_a_fact_about_the_model(self):
        """An unresolvable model's message must not claim the fallback
        number IS that model's real ceiling -- nothing was ever confirmed
        about it."""
        _, message = max_output_tokens_rejection(None, 999_999, "some-unresolvable-id")
        assert "has not been confirmed" in message
        assert "is the maximum" not in message

    def test_unconfirmed_entry_fails_closed_and_names_the_model(self):
        ceiling, message = max_output_tokens_rejection(_entry(), 999_999, "us.anthropic.claude-opus-5")
        assert ceiling == UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING
        assert "us.anthropic.claude-opus-5" in message
        assert "has not been confirmed" in message

    def test_confirmed_entry_uses_its_own_number_and_neutral_wording(self):
        """The confirmed branch must use Bedrock's own neutral framing
        ("exceeds the model limit of N") rather than asserting the number
        IS the model's maximum achievable output -- that stronger claim is
        true for most confirmed entries but false for
        `qwen.qwen3-next-80b-a3b`, whose confirmed 262144 is a shared
        input+output context window, not an independently usable output
        allowance (see that entry's own `notes`). One message shape has to
        be honest for every confirmed entry, Qwen included."""
        ceiling, message = max_output_tokens_rejection(_entry(max_output_tokens=32000), 40_000, "us.anthropic.claude-opus-5")
        assert ceiling == 32000
        assert "us.anthropic.claude-opus-5" in message
        assert "is the maximum" not in message
        assert "output limit" not in message
        assert "exceeds the model limit of 32000" in message

    def test_param_name_is_echoed_for_a_non_default_field(self):
        """`/openai/v1/responses` spells this field `max_output_tokens`, not
        `max_tokens` -- the message must name the field the CALLER actually
        sent, not assume the Anthropic spelling."""
        _, message = max_output_tokens_rejection(
            _entry(max_output_tokens=32000), 40_000, "us.anthropic.claude-opus-5", param="max_output_tokens",
        )
        assert "max_output_tokens" in message
        assert message.count("max_tokens") == 0


# ---------------------------------------------------------------------------
# Registry loader: max_output_tokens
# ---------------------------------------------------------------------------


def _write(tmp_path, doc, name="models.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


def _raw_entry(**over):
    base = {
        "provider": "anthropic",
        "bedrock_model_id": "us.anthropic.claude-opus-5",
        "bedrock_region": "us-east-1",
        "aliases": ["claude-opus-5"],
        "wire_protocol": "messages",
        "pricing_key": "opus",
        "profile_scope": "us",
        "model_family": "opus",
        "access": "general",
        "jurisdiction_bounded": False,
    }
    base.update(over)
    return base


def _doc(*entries):
    return {"schema_version": 1, "models": list(entries)}


class TestMaxOutputTokensRegistryField:
    def test_absent_max_output_tokens_defaults_to_none(self, tmp_path):
        path = _write(tmp_path, _doc(_raw_entry()))
        (entry,) = load_registry(path)
        assert entry.max_output_tokens is None

    def test_max_output_tokens_parses_to_an_int(self, tmp_path):
        path = _write(tmp_path, _doc(_raw_entry(max_output_tokens=128000)))
        (entry,) = load_registry(path)
        assert entry.max_output_tokens == 128000

    def test_zero_max_output_tokens_is_rejected(self, tmp_path):
        path = _write(tmp_path, _doc(_raw_entry(max_output_tokens=0)))
        with pytest.raises(ValueError, match="max_output_tokens"):
            load_registry(path)

    def test_negative_max_output_tokens_is_rejected(self, tmp_path):
        path = _write(tmp_path, _doc(_raw_entry(max_output_tokens=-1)))
        with pytest.raises(ValueError, match="max_output_tokens"):
            load_registry(path)

    def test_non_integer_max_output_tokens_is_rejected(self, tmp_path):
        path = _write(tmp_path, _doc(_raw_entry(max_output_tokens="128000")))
        with pytest.raises(ValueError, match="max_output_tokens"):
            load_registry(path)

    def test_boolean_max_output_tokens_is_rejected(self, tmp_path):
        """`True`/`False` are `int` subclasses in Python -- the loader must
        not silently accept `max_output_tokens: true` as `1`."""
        path = _write(tmp_path, _doc(_raw_entry(max_output_tokens=True)))
        with pytest.raises(ValueError, match="max_output_tokens"):
            load_registry(path)

    def test_the_shipped_registry_has_confirmed_ceilings_for_395s_two_models(self):
        """Pins the live-probe data this PR's description records, through
        the actual bundled `defaults/models.json` -- not a synthetic
        fixture. Both legs of #395's own report: Claude Code's default model
        (`claude-sonnet-5`) and the issue's second model (`claude-opus-5-6`)."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        assert entries[SONNET_5].max_output_tokens == 128000
        assert entries[OPUS_5_6].max_output_tokens == 128000

    def test_the_shipped_registry_has_a_lower_confirmed_ceiling_for_opus_4_1(self):
        """Not every confirmed ceiling is 128000 -- Opus 4.1's real Bedrock
        ceiling (32000) is confirmed BELOW the legacy flat 65536, which this
        fix must still enforce correctly (a regression here would silently
        let an over-large request through to a model that genuinely rejects
        it)."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        assert entries[OPUS_4_1].max_output_tokens == 32000

    def test_eol_claude_models_are_left_unconfirmed_not_guessed(self):
        """Six Claude 3.x / Opus-4 families answer `ResourceNotFoundException`
        ("reached the end of its life") on Bedrock -- there is no live
        ceiling to read for them, so the registry must not guess one."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        for model_id in (
            "us.anthropic.claude-3-7-sonnet-20250219-v1:0",
            "us.anthropic.claude-3-5-haiku-20241022-v1:0",
            "us.anthropic.claude-3-haiku-20240307-v1:0",
            "us.anthropic.claude-3-opus-20240229-v1:0",
            "us.anthropic.claude-3-sonnet-20240229-v1:0",
            "us.anthropic.claude-opus-4-20250514-v1:0",
        ):
            assert entries[model_id].max_output_tokens is None, model_id

    def test_responses_protocol_models_are_left_unconfirmed(self):
        """Bedrock's OpenAI-compatible Responses surface enforced no ceiling
        up to 50,000,000 for any `responses`-protocol model tried -- there is
        no live-confirmable number, so none of these entries invent one."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        for entry in entries.values():
            if entry.wire_protocol == "responses":
                assert entry.max_output_tokens is None, entry.bedrock_model_id


# ---------------------------------------------------------------------------
# Pydantic field bounds: pathological-input guard, not a per-model cap
# ---------------------------------------------------------------------------


class TestFieldBoundsAreNoLongerThePerModelCap:
    def test_messages_max_tokens_above_the_old_flat_cap_now_parses(self):
        """The exact value #395 reports Claude Code 2.1.348 sends by default
        for `claude-sonnet-5` -- 128000 -- must pass Pydantic parsing. Before
        this fix it 422'd here, before the request handler ever ran."""
        req = AnthropicMessagesRequest(
            model=SONNET_5,
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=128000,
        )
        assert req.max_tokens == 128000

    def test_messages_max_tokens_still_has_a_pathological_input_guard(self):
        with pytest.raises(pydantic.ValidationError):
            AnthropicMessagesRequest(
                model=SONNET_5,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1_000_001,
            )

    def test_the_guard_is_above_every_confirmed_ceiling_on_record(self):
        """The field bound must never be the thing that rejects a value a
        CONFIRMED model actually accepts -- that is the per-model check's
        job. Pins that invariant against the live registry rather than a
        hard-coded number, so a future model with a higher real ceiling
        trips this test instead of silently 422ing at the proxy layer.

        Checks BOTH `/v1/messages`'s field and `/v1/chat/completions`'s --
        the highest confirmed ceilings on record (262144: `qwen3-next-80b`,
        `nemotron-super-3-120b`; 131072: `ergo-1.0`) belong to non-Anthropic
        entries that the Claude-only Messages route can never resolve to in
        the first place, so checking only that route's field would miss
        them."""
        from mvp.anthropic import AnthropicMessagesRequest as _MessagesReq
        from mvp.chat_completions import ChatCompletionsRequest as _ChatReq

        confirmed = [
            e.max_output_tokens for e in load_registry() if e.max_output_tokens is not None
        ]
        assert confirmed, "expected at least one confirmed entry in the shipped registry"
        for req_cls in (_MessagesReq, _ChatReq):
            field = req_cls.model_fields["max_tokens"]
            guard = next((m.le for m in field.metadata if hasattr(m, "le")), None)
            assert guard is not None and guard > max(confirmed), req_cls.__name__


# ---------------------------------------------------------------------------
# Route level: /v1/messages, /v1/chat/completions, /openai/v1/responses
# ---------------------------------------------------------------------------


@dataclass
class _FakeUser:
    # Must match `seed_active_tenant`'s seeded identity (user_id +
    # tenant_id="default-org"), the same pairing #387's own test file uses --
    # a mismatch here makes the identity-provisioning check 403 before this
    # fix's max_tokens check ever runs, independent of anything it does.
    user_id: str = "user-11111111-1111-1111-1111-111111111111"
    org_id: str = "default-org"
    email: str = "test@example.com"
    roles: Optional[list] = None
    auth_kind: str = "jwt"
    key_scopes: Optional[list] = None

    def __post_init__(self):
        if self.roles is None:
            self.roles = ["user", "admin"]


def _mock_converse(**kwargs):
    return {
        "output": {"message": {"content": [{"text": "OK"}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 10, "outputTokens": 2},
    }


def _mock_converse_stream(**kwargs):
    return {"stream": iter([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "OK"}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 8, "outputTokens": 1}}},
    ])}


@pytest.fixture
def seed_tenant_with_room_for_a_full_output_window(dynamodb_mock) -> dict:
    """The same identity `seed_active_tenant` seeds (same `user_id`, same
    `tenant_id="default-org"`), but with a budget big enough to reserve
    #395's own repro value -- `max_tokens=128000` -- without tripping
    `credit_exhausted`. `seed_active_tenant`'s fixed 10,000-token budget is
    smaller than that single request's own reservation."""
    from dynamo.user_tenants import UserTenantsRepository

    user_id = "user-11111111-1111-1111-1111-111111111111"
    tenant_id = "default-org"
    UserTenantsRepository().ensure(
        user_id=user_id, tenant_id=tenant_id, role="user", total_credit=10_000_000,
    )
    return {"user_id": user_id, "tenant_id": tenant_id, "total_credit": 10_000_000}


@pytest.fixture
def api_client(dynamodb_mock, seed_tenant_with_room_for_a_full_output_window, monkeypatch):
    """All three routers, mocked auth, mocked Bedrock -- same shape as
    `test_thinking_capability_387.py`'s fixture of the same name, but with a
    larger seeded budget (see the fixture above) since this file's own
    requests ask for far more output than #387's ever did."""
    monkeypatch.setitem(_PERMS_CACHE, "user", (
        ["messages:send", "responses:send", "usage:read-self"], time.time() + 3600,
    ))
    monkeypatch.setitem(_PERMS_CACHE, "admin", (
        ["messages:send", "responses:send", "usage:read-self", "tenants:update"], time.time() + 3600,
    ))

    app = FastAPI()
    app.include_router(anthropic_router)
    app.include_router(chat_router)
    app.include_router(responses_router)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()

    with patch("mvp.anthropic._bedrock_client") as mock_bedrock:
        with patch("mvp.chat_completions.deployment_client") as mock_chat_bedrock:
            with patch("mvp.routing.infrarouter.bedrock_client") as mock_routing:
                mock_bedrock.return_value.converse.side_effect = _mock_converse
                mock_bedrock.return_value.converse_stream.side_effect = _mock_converse_stream
                mock_chat_bedrock.return_value.converse.side_effect = _mock_converse
                mock_chat_bedrock.return_value.converse_stream.side_effect = _mock_converse_stream
                mock_routing.return_value.converse_stream.side_effect = _mock_converse_stream
                yield TestClient(app), mock_bedrock, mock_chat_bedrock, mock_routing


class TestMessagesRouteEnforcesThePerModelCeiling:
    def test_claude_codes_own_default_now_succeeds(self, api_client):
        """#395 itself: Claude Code 2.1.348's own default `max_tokens` for
        `claude-sonnet-5` (128000) must now reach Bedrock instead of 422ing
        at the proxy layer."""
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128000,
        })

        assert resp.status_code == 200
        mock_bedrock.return_value.converse.assert_called_once()
        kwargs = mock_bedrock.return_value.converse.call_args.kwargs
        assert kwargs["inferenceConfig"]["maxTokens"] == 128000

    def test_one_token_over_the_models_own_ceiling_is_a_clean_400_not_a_422(self, api_client):
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128001,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert "128001" in detail["message"]
        assert "128000" in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()

    def test_a_lower_ceiling_model_rejects_a_value_sonnet_5_would_accept(self, api_client):
        """Opus 4.1's real ceiling (32000) is below Sonnet 5's (128000) --
        the check must be genuinely per-model, not a single raised number
        that happens to cover every model tried in #395's own report."""
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": OPUS_4_1,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64000,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "32000" in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()

    def test_at_the_lower_ceiling_itself_still_succeeds(self, api_client):
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": OPUS_4_1,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 32000,
        })

        assert resp.status_code == 200
        mock_bedrock.return_value.converse.assert_called_once()

    def test_streaming_over_ceiling_is_a_plain_400_not_a_mid_stream_error(self, api_client):
        """Same proof shape as #387: the rejection must be an ordinary HTTP
        error response, with no `text/event-stream` body and no
        `message_start`, because the check runs before the route ever
        decides to return a `StreamingResponse`."""
        client, mock_bedrock, _, mock_routing = api_client
        resp = client.post("/v1/messages", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128001,
            "stream": True,
        })

        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        assert "message_start" not in resp.text
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        mock_bedrock.return_value.converse_stream.assert_not_called()
        mock_routing.return_value.converse_stream.assert_not_called()

    def test_an_unconfirmed_model_is_held_to_the_legacy_flat_ceiling_not_the_pydantic_guard(self, api_client):
        """Added after Opus 5.6's second review of this PR pointed out that
        every route test above only exercised a CONFIRMED model's ceiling --
        none proved the UNCONFIRMED branch's own number end to end. Picks an
        end-of-life Claude entry (`max_output_tokens=None`, genuinely
        unconfirmed, not a stand-in for a confirmed value) still resolvable
        by the registry even though Bedrock itself would now refuse to serve
        it; the mocked `converse` call here stands in for that real call, so
        this test is purely about the #395 check, not about EOL handling."""
        client, mock_bedrock, _, _ = api_client
        eol_claude = "us.anthropic.claude-opus-4-20250514-v1:0"

        resp = client.post("/v1/messages", json={
            "model": eol_claude,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING,
        })
        assert resp.status_code == 200
        mock_bedrock.return_value.converse.assert_called_once()

        resp = client.post("/v1/messages", json={
            "model": eol_claude,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING + 1,
        })
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert str(UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING) in detail["message"]
        assert "has not been confirmed" in detail["message"]

    def test_the_check_fails_closed_when_resolve_model_itself_raises(self, api_client, monkeypatch):
        """The (now sole, post-cascade — #397 removed the earlier, duplicate
        one) check's own `try/except ValueError` around `resolve_model` (the
        defensive branch `max_output_tokens_rejection`'s docstring says
        "cannot happen for an id the registry itself just resolved") is
        exercised directly here by forcing it to raise, rather than only
        trusted by reading the code -- proves the fail-CLOSED behaviour
        (65536, not the 1,000,000 Pydantic guard) end to end, not just in
        `max_output_tokens_rejection`'s own unit tests above."""
        client, mock_bedrock, _, _ = api_client

        def _boom(model_id):
            raise ValueError(f"no such model: {model_id}")

        monkeypatch.setattr("mvp.anthropic.resolve_model", _boom)
        resp = client.post("/v1/messages", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING + 1,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert str(UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING) in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()

    def test_a_rejection_with_no_cascade_still_reserves_and_releases(self, api_client):
        """#397 removed the old NAMED-model, pre-reservation check -- it was
        the exact bug #397 reports: it could reject a request a cascade would
        have served fine on a different model, since it ran before the
        cascade ever got a chance to run (see `mvp.anthropic.messages`'s own
        comment where that check used to be). There is now exactly ONE
        `max_tokens`-vs-ceiling check, against the FINAL, cascade-resolved
        model, reached AFTER a reservation always opens -- so a rejection
        with no cascade in play (the named model's own ceiling already too
        low for every candidate) now reserves and releases, rather than
        never reserving at all. `mock_reserve` is asserted CALLED here, the
        opposite of what this test asserted before #397."""
        client, mock_bedrock, _, _ = api_client
        import mvp.anthropic as anthropic_module

        real_reserve = anthropic_module._reserve_credit_for_model
        with patch("mvp.anthropic._reserve_credit_for_model", wraps=real_reserve) as mock_reserve, \
                patch("mvp.anthropic._release_pool") as mock_release:
            resp = client.post("/v1/messages", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128001,
            })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "128001" in detail["message"]
        assert "128000" in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()
        mock_reserve.assert_called_once()
        mock_release.assert_called_once()

    def test_reserve_mock_target_is_live_on_an_accepted_request(self, api_client):
        """Positive control for the patch target `mock_reserve.assert_not_
        called()` above relies on -- Opus 5.6's second review of this PR
        pointed out that an `assert_not_called()` passes vacuously if the
        patched name is not the one the route actually calls (this file's
        `mvp.anthropic` keeps underscore-aliased names for backward
        compatibility, so a stale alias is a real risk, not a hypothetical
        one). An ACCEPTED request must call the SAME patched name at least
        once, proving the mock is wired to the real call site rather than a
        name the route no longer uses. `wraps=` the real function rather than
        replacing it, so the request is accepted exactly as it would be
        unpatched -- this test is about the PATCH TARGET, not about
        reimplementing reservation."""
        import mvp.anthropic as anthropic_module

        client, mock_bedrock, _, _ = api_client
        real_reserve = anthropic_module._reserve_credit_for_model
        with patch("mvp.anthropic._reserve_credit_for_model", wraps=real_reserve) as mock_reserve:
            resp = client.post("/v1/messages", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128000,
            })

        assert resp.status_code == 200
        mock_bedrock.return_value.converse.assert_called_once()
        mock_reserve.assert_called_once()

    def test_cascade_to_a_lower_ceiling_model_releases_the_reservation_and_400s(
        self, api_client, monkeypatch,
    ):
        """The NAMED-model check passes `claude-sonnet-5`'s own 128000
        ceiling, so a reservation opens; forcing the cascade (P0-11) to land
        on Opus 4.1 (32000) afterwards must still 400, and -- unlike the
        early-rejection case above -- must go through the real release path
        since a hold now exists. This is the gap Opus 5.6's review of this
        PR found: `test_early_rejection_never_reserves_so_nothing_is_
        released` above, and its identical counterpart on the Chat
        Completions route elsewhere in this file, only exercised the early,
        pre-reservation path and would still pass with the post-cascade
        check (or its `claim_not_submitted()` call) deleted entirely."""
        client, mock_bedrock, _, _ = api_client
        monkeypatch.setattr(
            "mvp.anthropic._selected_bedrock_model", lambda *a, **kw: OPUS_4_1,
        )
        with patch("mvp.anthropic._release_pool") as mock_release:
            resp = client.post("/v1/messages", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128000,
            })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "32000" in detail["message"]
        # The message must say THIS request was rerouted -- a caller who
        # named `claude-sonnet-5` and gets rejected at Opus 4.1's 32000 is
        # not otherwise told the model that rejected them is not the one
        # they asked for.
        assert "rerouted" in detail["message"]
        assert SONNET_5 in detail["message"]
        assert OPUS_4_1 in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_called_once()

    def test_cascade_rejection_actually_refunds_the_balance_not_just_calls_release(
        self, api_client, monkeypatch,
    ):
        """Opus 5.6's second review of this PR pointed out that the test
        above only proves `_release_pool` was CALLED, not that the tenant's
        balance actually came back -- a broken release that still calls the
        function once (e.g. with the wrong amount, or against the wrong
        key) would pass it. Its THIRD review then pointed out that
        `after == before` also holds if the reservation never touched
        `credit_used` in the first place (e.g. the debit landing on a
        different row/field) -- a positive control is needed to prove the
        debit actually happened before proving the refund undoes it.

        This test does not mock `_release_pool` OR `_reserve_credit_for_model`
        with a replacement -- it `wraps=` the real reservation function so the
        request is reserved and released exactly as it would be unpatched,
        and reads the tenant's own `credit_used` field via the SAME
        `UserTenantsRepository` three times: before the request, immediately
        after the real reservation call returns (mid-request, proving the
        debit happened at all), and after the response (proving the release
        brought it back down)."""
        from dynamo.user_tenants import UserTenantsRepository
        import mvp.anthropic as anthropic_module

        user_id = "user-11111111-1111-1111-1111-111111111111"
        tenant_id = "default-org"
        repo = UserTenantsRepository()
        before = repo.get(user_id, tenant_id, consistent_read=True)["credit_used"]
        during: list[object] = []
        real_reserve = anthropic_module._reserve_credit_for_model

        def _reserve_then_snapshot(*args, **kwargs):
            result = real_reserve(*args, **kwargs)
            during.append(repo.get(user_id, tenant_id, consistent_read=True)["credit_used"])
            return result

        client, mock_bedrock, _, _ = api_client
        monkeypatch.setattr(
            "mvp.anthropic._selected_bedrock_model", lambda *a, **kw: OPUS_4_1,
        )
        with patch("mvp.anthropic._reserve_credit_for_model", side_effect=_reserve_then_snapshot):
            resp = client.post("/v1/messages", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128000,
            })

        assert resp.status_code == 400
        mock_bedrock.return_value.converse.assert_not_called()
        assert len(during) == 1, "the reservation must run exactly once"
        assert during[0] > before, (
            "the positive control: the reservation must actually debit "
            f"credit_used (was {before}, was {during[0]} immediately after "
            "reserving) -- otherwise the refund check below would pass "
            "vacuously even if release did nothing"
        )
        after = repo.get(user_id, tenant_id, consistent_read=True)["credit_used"]
        assert after == before, (
            "the reservation this rejected request opened must be fully "
            f"refunded, not left debited: credit_used was {before} before "
            f"and {after} after"
        )


class TestChatCompletionsRouteEnforcesThePerModelCeiling:
    """Same check, same reasoning, on the OpenAI-shaped route."""

    def test_claude_codes_own_default_now_succeeds(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128000,
        })

        assert resp.status_code == 200
        mock_chat_bedrock.return_value.converse.assert_called_once()
        kwargs = mock_chat_bedrock.return_value.converse.call_args.kwargs
        assert kwargs["inferenceConfig"]["maxTokens"] == 128000

    def test_one_token_over_the_models_own_ceiling_is_a_clean_400(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128001,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["error"]["type"] == "invalid_request_error"
        assert "128000" in detail["error"]["message"]
        mock_chat_bedrock.return_value.converse.assert_not_called()

    def test_the_modern_max_completion_tokens_spelling_is_checked_too(self, api_client):
        """`max_completion_tokens` is not a declared field at all (it arrives
        through `extra=\"allow\"`), so the flat Pydantic bound never covered
        it even before this fix -- the per-model check is its ONLY
        enforcement, and must not skip it. The rejection message also must
        name the parameter the caller actually sent, not always `max_tokens`."""
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 128001,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "128000" in detail["error"]["message"]
        assert "max_completion_tokens" in detail["error"]["message"]
        mock_chat_bedrock.return_value.converse.assert_not_called()

    def test_the_modern_spelling_also_succeeds_at_exactly_the_ceiling(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 128000,
        })

        assert resp.status_code == 200
        mock_chat_bedrock.return_value.converse.assert_called_once()
        kwargs = mock_chat_bedrock.return_value.converse.call_args.kwargs
        assert kwargs["inferenceConfig"]["maxTokens"] == 128000

    def test_streaming_over_ceiling_is_a_plain_400_not_a_mid_stream_error(self, api_client):
        """Same proof shape as the Messages route's own test and as #387:
        no `text/event-stream` body, no partial chunk, because the check
        runs before `StreamingResponse` is ever constructed."""
        client, _, mock_chat_bedrock, mock_routing = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128001,
            "stream": True,
        })

        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        assert "data:" not in resp.text
        mock_chat_bedrock.return_value.converse_stream.assert_not_called()
        mock_routing.return_value.converse_stream.assert_not_called()

    def test_a_rejection_with_no_cascade_still_reserves_and_releases(self, api_client):
        """Same change, same reasoning, as the Messages route's identical
        test (see its docstring for why): #397 removed the early,
        pre-reservation NAMED-model check, so a rejection now always reserves
        first and releases via the one remaining, post-cascade check."""
        client, _, mock_chat_bedrock, _ = api_client
        import mvp.chat_completions as chat_module

        real_reserve = chat_module.reserve_credit_for_model
        with patch("mvp.chat_completions.reserve_credit_for_model", wraps=real_reserve) as mock_reserve, \
                patch("mvp.chat_completions._release_pool") as mock_release:
            resp = client.post("/v1/chat/completions", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128001,
            })

        assert resp.status_code == 400
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_reserve.assert_called_once()
        mock_release.assert_called_once()

    def test_the_check_fails_closed_when_resolve_model_itself_raises(self, api_client, monkeypatch):
        """Mirrors `TestMessagesRouteEnforcesThePerModelCeiling`'s identical
        test -- see its own docstring for the full reasoning. The sole
        remaining check's `try/except ValueError` around the post-cascade
        `resolve_model` call used to be guarded by `if _capability_entry is
        not None`, skipping the check entirely when resolution raised; that
        was harmless before #397 because the (now-removed) early check
        against the NAMED model had already enforced the flat UNCONFIRMED
        ceiling in that same, practically-unreachable case. With the early
        check gone, skipping here would fail OPEN to the much larger Pydantic
        absolute guard instead -- exactly what #397 says never to do -- so
        the check now runs unconditionally and must still 400 at the flat
        ceiling (65536), not let `max_tokens=65537` through to Bedrock."""
        client, _, mock_chat_bedrock, _ = api_client
        import mvp.chat_completions as chat_module

        # Unlike the Messages route (where `resolve_model` has exactly one
        # call site, the post-cascade check itself), this route's handler
        # ALSO calls `resolve_model` once up front to validate `body.model`
        # (`entry = resolve_model(body.model)`, before any reservation) --
        # that call must keep succeeding, or the request 400s on
        # `invalid_model` before ever reaching reservation, which would prove
        # nothing about the check under test here. With no routing config
        # (this fixture's own `api_client`), the cascade never reroutes, so
        # `resolve_model` is called exactly twice: once for that up-front
        # validation (must succeed), once for the post-cascade check this
        # test targets (must raise). A call-counting side effect lets the
        # first call through to the real function and only booms the second.
        real_resolve_model = chat_module.resolve_model
        calls = {"n": 0}

        def _boom_after_first_call(model_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_resolve_model(model_id)
            raise ValueError(f"no such model: {model_id}")

        monkeypatch.setattr(chat_module, "resolve_model", _boom_after_first_call)
        resp = client.post("/v1/chat/completions", json={
            "model": SONNET_5,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING + 1,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]["error"]
        assert str(UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING) in detail["message"]
        assert calls["n"] == 2
        mock_chat_bedrock.return_value.converse.assert_not_called()

    def test_cascade_to_a_lower_ceiling_model_releases_the_reservation_and_400s(
        self, api_client, monkeypatch,
    ):
        """Same proof as the Messages route's identical test: the NAMED-model
        check passes, a reservation opens, and only the POST-cascade check
        (next to #387's own thinking-type re-check) catches the final,
        cascade-selected model's lower ceiling -- and must release the hold
        it caught it after."""
        client, _, mock_chat_bedrock, _ = api_client
        monkeypatch.setattr(
            "mvp.chat_completions._selected_bedrock_model", lambda *a, **kw: OPUS_4_1,
        )
        with patch("mvp.chat_completions._release_pool") as mock_release:
            resp = client.post("/v1/chat/completions", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128000,
            })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "32000" in detail["error"]["message"]
        assert "rerouted" in detail["error"]["message"]
        assert SONNET_5 in detail["error"]["message"]
        assert OPUS_4_1 in detail["error"]["message"]
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_called_once()

    def test_reserve_mock_target_is_live_on_an_accepted_request(self, api_client):
        """Same positive control as the Messages route's identical test --
        proves `mvp.chat_completions.reserve_credit_for_model` (imported
        unaliased here, unlike `mvp.anthropic`'s own underscore alias) is the
        name the route actually calls."""
        import mvp.chat_completions as chat_module

        client, _, mock_chat_bedrock, _ = api_client
        real_reserve = chat_module.reserve_credit_for_model
        with patch("mvp.chat_completions.reserve_credit_for_model", wraps=real_reserve) as mock_reserve:
            resp = client.post("/v1/chat/completions", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128000,
            })

        assert resp.status_code == 200
        mock_chat_bedrock.return_value.converse.assert_called_once()
        mock_reserve.assert_called_once()

    def test_a_responses_protocol_model_still_checks_the_named_model_here(
        self, api_client, monkeypatch,
    ):
        """#397 removed the early, pre-reservation check for a `messages`
        request on THIS route, but kept it, unchanged, for a `responses` one
        -- that branch forks to `_openai_chat_completion` before any
        post-cascade checkpoint exists (see the comment at this route's own
        early check for why), so removing its only ceiling check would leave
        it with none. No shipped `responses` entry has a confirmed ceiling
        (see `ModelEntry.max_output_tokens`'s docstring), so this proves the
        mechanism with a monkeypatched one, the same way `TestResponses
        RouteEnforcesThePerModelCeilingWhenOneIsConfirmed` proves it on
        `/openai/v1/responses` itself."""
        client, _, mock_chat_bedrock, _ = api_client
        import mvp.chat_completions as chat_module

        real_entry = resolve_model("us.openai.gpt-6-sol")
        capped_entry = _entry(
            provider="openai", bedrock_model_id=real_entry.bedrock_model_id,
            bedrock_region=real_entry.bedrock_region, aliases=real_entry.aliases,
            wire_protocol="responses", pricing_key=real_entry.pricing_key,
            model_family=real_entry.model_family, max_output_tokens=50000,
        )
        monkeypatch.setattr(chat_module, "resolve_model", lambda name: capped_entry)

        with patch("mvp.chat_completions.reserve_credit_for_model") as mock_reserve:
            resp = client.post("/v1/chat/completions", json={
                "model": "us.openai.gpt-6-sol",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 50001,
            })

        assert resp.status_code == 400
        detail = resp.json()["detail"]["error"]
        assert "50000" in detail["message"]
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_reserve.assert_not_called()


class TestResponsesRouteEnforcesThePerModelCeilingWhenOneIsConfirmed:
    """No `responses`-protocol registry entry has a confirmed ceiling today
    (see `ModelEntry.max_output_tokens`'s docstring for why), so this proves
    the mechanism itself works by monkeypatching a confirmed value onto a
    real entry -- not a claim that any shipped model enforces one yet."""

    def test_a_confirmed_responses_entry_rejects_over_its_ceiling(self, api_client, monkeypatch):
        client, _, _, _ = api_client
        import mvp.openai_responses as orr

        real_entry = resolve_model("us.openai.gpt-6-sol")
        capped_entry = _entry(
            provider="openai", bedrock_model_id=real_entry.bedrock_model_id,
            bedrock_region=real_entry.bedrock_region, aliases=real_entry.aliases,
            wire_protocol="responses", pricing_key=real_entry.pricing_key,
            model_family=real_entry.model_family, max_output_tokens=50000,
        )
        monkeypatch.setattr(orr, "resolve_model", lambda name: capped_entry)

        resp = client.post("/openai/v1/responses", json={
            "model": "us.openai.gpt-6-sol",
            "input": "hi",
            "max_output_tokens": 50001,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert "50001" in detail["message"]
        assert "50000" in detail["message"]

    def test_the_check_runs_before_any_reservation_or_provider_call(self, api_client, monkeypatch):
        """The rejection above happens at the very top of the route, right
        after the model is resolved — before `reserve_credit_for_model` and
        before the OpenAI-compatible transport client is ever constructed.
        Proven directly rather than inferred on BOTH counts: patching
        `_openai_client` to raise would fail this test if the route reached
        it, and asserting `reserve_credit_for_model` was never called would
        fail this test if a hold were opened first (Opus 5.6's review of
        this PR noted the original version of this test only proved the
        transport half)."""
        client, _, _, _ = api_client
        import mvp.openai_responses as orr

        real_entry = resolve_model("us.openai.gpt-6-sol")
        capped_entry = _entry(
            provider="openai", bedrock_model_id=real_entry.bedrock_model_id,
            bedrock_region=real_entry.bedrock_region, aliases=real_entry.aliases,
            wire_protocol="responses", pricing_key=real_entry.pricing_key,
            model_family=real_entry.model_family, max_output_tokens=50000,
        )
        monkeypatch.setattr(orr, "resolve_model", lambda name: capped_entry)

        def _boom(*a, **kw):
            raise AssertionError("the provider transport must not be reached")

        monkeypatch.setattr(orr, "_openai_client", _boom)

        with patch("mvp.openai_responses.reserve_credit_for_model") as mock_reserve:
            resp = client.post("/openai/v1/responses", json={
                "model": "us.openai.gpt-6-sol",
                "input": "hi",
                "max_output_tokens": 50001,
            })

        mock_reserve.assert_not_called()
        assert resp.status_code == 400
