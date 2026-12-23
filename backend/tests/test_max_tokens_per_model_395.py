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
confirming the boundary both ways (`N` accepted, `N+1` rejected) for a
sample including `claude-sonnet-5` and `claude-opus-5-6`. Six Claude 3.x /
Opus-4 families could not be probed this way -- Bedrock answers
`ResourceNotFoundException` ("this model version has reached the end of its
life") for all six -- so they stay unconfirmed. The OpenAI-compatible
Responses surface (`wire_protocol="responses"`) enforces no ceiling at all up
to 50,000,000 for any model tried, so every `responses` entry stays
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
   NAMED model before reserving credit, and again against the
   cascade-resolved FINAL model next to their existing #387 thinking-type
   check (same reasoning, same release-on-reject mechanism). That second
   check is a known, accepted limitation, not a full fix for the cascade
   case: narrowing the cascade's own candidate set to ceiling-eligible models
   is a change to cascade selection policy (P0-11), left for a follow-up.
   `/openai/v1/responses` checks only against the NAMED model (see its own
   comment for why the post-cascade case is a documented, currently-inert
   gap there).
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
        `nemotron-super-3-120b`, `ergo-1.0`) belong to non-Anthropic entries
        that the Claude-only Messages route can never resolve to in the
        first place, so checking only that route's field would miss them."""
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

    def test_early_rejection_never_reserves_so_nothing_is_released(self, api_client):
        """The NAMED-model check runs BEFORE any reservation, so a request it
        rejects never opens a hold -- there is nothing to release. Proven by
        asserting BOTH that no reservation function ran and that
        `_release_pool` was never called, so a regression that accidentally
        reserves first (making the lack-of-release call coincidental rather
        than structural) would trip this."""
        client, mock_bedrock, _, _ = api_client
        with patch("mvp.anthropic._reserve_credit_for_model") as mock_reserve, \
                patch("mvp.anthropic._release_pool") as mock_release:
            resp = client.post("/v1/messages", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128001,
            })

        assert resp.status_code == 400
        mock_bedrock.return_value.converse.assert_not_called()
        mock_reserve.assert_not_called()
        mock_release.assert_not_called()

    def test_cascade_to_a_lower_ceiling_model_releases_the_reservation_and_400s(
        self, api_client, monkeypatch,
    ):
        """The NAMED-model check passes `claude-sonnet-5`'s own 128000
        ceiling, so a reservation opens; forcing the cascade (P0-11) to land
        on Opus 4.1 (32000) afterwards must still 400, and -- unlike the
        early-rejection case above -- must go through the real release path
        since a hold now exists. This is the gap Opus 5.6's review of this
        PR found: both `test_rejection_releases_...` tests above only
        exercised the early, pre-reservation path and would still pass with
        the post-cascade check (or its `claim_not_submitted()` call) deleted
        entirely."""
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
        mock_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_called_once()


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

    def test_early_rejection_never_reserves_so_nothing_is_released(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        with patch("mvp.chat_completions.reserve_credit_for_model") as mock_reserve, \
                patch("mvp.chat_completions._release_pool") as mock_release:
            resp = client.post("/v1/chat/completions", json={
                "model": SONNET_5,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 128001,
            })

        assert resp.status_code == 400
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_reserve.assert_not_called()
        mock_release.assert_not_called()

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
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_called_once()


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
