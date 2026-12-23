"""#387: `/v1/messages` with `"thinking": {"type": "enabled", ...}` failed on
every model tried -- `message_start` arrived, then a mid-stream `error` event
carrying Bedrock's generic `ValidationException`. The issue's own report
tried two models and named neither: "the account's own default model and a
second model from a different family". `mvp.models.DEFAULT_MODEL` is
`us.anthropic.claude-opus-5` absent a `DEFAULT_BEDROCK_MODEL` override, and
direct Bedrock probing (both `InvokeModel` and `ConverseStream`) confirms
`enabled` genuinely fails on it ("adaptive"/"disabled" both succeed) --
consistent with the report's "default model" leg. An EARLIER version of this
file's docstring guessed the default model was Sonnet 4.5 instead; that
guess was wrong and is retracted here -- the same direct probing confirms
Sonnet 4.5 genuinely ACCEPTS `enabled` (both `InvokeModel` and
`ConverseStream` succeed), so it cannot be the model #387's report describes
failing on `enabled`. This file's `ADAPTIVE_ONLY_MODEL` test
(`test_the_bug_reports_own_minimal_repro_now_400s_cleanly`, using Opus 4.7 --
same adaptive-only bucket as the actual default model, Opus 5) reproduces
the report's failing shape directly; `ENABLED_ONLY_MODEL` (Sonnet 4.5) is
used purely as a distinct, independently-confirmed test case for the
OPPOSITE rejection direction, not as a claim about which model #387 named.

Root cause, confirmed live against real Bedrock (`InvokeModel`/`ConverseStream`,
us-east-1, 2026-12-23): the Claude 5.x Opus/Sonnet generation accepts
`thinking.type: "adaptive"` and rejects `"enabled"`; Claude Sonnet 4.5 (and
every model of that generation) is the opposite -- `"enabled"` (and
`"disabled"`), with `"adaptive"` rejected as "not supported on this model".
The gateway forwarded whichever `type` the caller sent to every model with no
capability check at all, and `_stream_messages`'s SSE prologue
(`message_start`) is always sent BEFORE the Bedrock call runs, so by the time
the synchronous Bedrock rejection was caught, the response had already
committed to a 200 streaming body -- the ONLY way left to report the failure
was a mid-stream `error` event.

The fix is two parts, both pinned here:

1. `ModelEntry.thinking_types` (`mvp/models.py`) -- a per-model capability
   fact from the registry/catalog, NOT a hard-coded model list in the request
   path -- and `rejected_thinking_type()` (`mvp/_converse_types.py`), the pure
   function both routes call with it.
2. Both `/v1/messages` (`mvp/anthropic.py`) and `/v1/chat/completions`
   (`mvp/chat_completions.py`) call that check AFTER the cascade resolves the
   final model but BEFORE either branches to `StreamingResponse` -- so a
   caller's unsupported `thinking.type` becomes an ordinary `400
   invalid_request_error`, the same status the real Anthropic Messages API
   returns for this exact case (confirmed against
   https://platform.claude.com/docs/en/build-with-claude/thinking/reference/configuration,
   checked 2026-12-23: "400 error" is the documented outcome, not a silent
   translation to the mode the model does support), with no SSE bytes sent at
   all -- proven below by asserting the Bedrock streaming call is never made
   and the response status is a plain 400, not a 200 whose body happens to
   carry an error frame.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp._converse_types import rejected_thinking_type
from mvp.anthropic import router as anthropic_router
from mvp.authz import _PERMS_CACHE
from mvp.chat_completions import router as chat_router
from mvp.deps import get_current_user
from mvp.models import ModelEntry, load_registry

# Real registry entries (see backend/mvp/defaults/models.json), chosen because
# they land on opposite sides of #387's split and both have `thinking_types`
# populated from the live probe in this fix's PR description. The names below
# mark which side of the #387 split each model is on, NOT its full
# `thinking_types` tuple -- `ADAPTIVE_ONLY_MODEL` also accepts `"disabled"`
# and `ENABLED_ONLY_MODEL` also accepts `"disabled"`; both reject the ONE
# type on the opposite side from their name, which is all these tests need.
# Per the CURRENT static registry (`mvp/defaults/models.json`, not
# independently exercised by this file beyond the two constants below):
#   - rejects "enabled" (accepts "adaptive", also "disabled"): Opus 4.7,
#     Opus 5, Sonnet 5.
#   - rejects "adaptive" (accepts "enabled", also "disabled"): Sonnet 4.5,
#     Opus 4.1/4.5, Haiku 4.5.
#   - rejects BOTH "enabled" and "disabled" (accepts only "adaptive" and
#     "between_tools"): Sonnet 5.5.
#   - rejects BOTH "enabled" and "disabled" (accepts only "adaptive", no
#     "between_tools"): Opus 5.5, Opus 5.6, Sonnet 5.6 -- these three gained
#     a static row (added separately from this fix) and were live-probed in
#     the same follow-on that populated `thinking_types` for them; before
#     that they had no static row at all, so `rejected_thinking_type` was a
#     no-op for them. A model served ONLY through the dynamic
#     discovery/activation path, with no row in `defaults/models.json`,
#     remains unprotected the same way those three briefly were -- see
#     `mvp.models.ModelEntry.thinking_types`'s own comment.
ADAPTIVE_ONLY_MODEL = "us.anthropic.claude-opus-4-7"
ENABLED_ONLY_MODEL = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"


# ---------------------------------------------------------------------------
# Pure function: rejected_thinking_type
# ---------------------------------------------------------------------------


class TestRejectedThinkingType:
    def test_unknown_capability_never_rejects(self):
        """`thinking_types=None` (not yet confirmed for this entry) is the
        pre-#387 behaviour: forward unchanged, never invent a rejection."""
        assert rejected_thinking_type(None, {"type": "enabled"}) is None
        assert rejected_thinking_type(None, {"type": "adaptive"}) is None
        assert rejected_thinking_type(None, "not even a dict") is None

    def test_a_type_the_model_declares_is_accepted(self):
        assert rejected_thinking_type(("adaptive",), {"type": "adaptive"}) is None

    def test_a_type_the_model_does_not_declare_is_rejected(self):
        assert rejected_thinking_type(("adaptive",), {"type": "enabled"}) == "enabled"

    def test_a_non_dict_thinking_value_is_left_to_bedrock(self):
        """A caller shape error (`thinking` is not even an object) has no
        `type` to check -- Bedrock itself is the right place to reject it, as
        it always was; this function must not invent a NEW error for a shape
        it has no opinion about."""
        assert rejected_thinking_type(("adaptive",), "enabled") is None
        assert rejected_thinking_type(("adaptive",), 123) is None

    def test_a_dict_with_no_type_key_is_left_to_bedrock(self):
        assert rejected_thinking_type(("adaptive",), {"budget_tokens": 1024}) is None

    def test_both_declared_types_are_each_individually_accepted(self):
        both = ("adaptive", "enabled")
        assert rejected_thinking_type(both, {"type": "adaptive"}) is None
        assert rejected_thinking_type(both, {"type": "enabled", "budget_tokens": 1}) is None

    def test_an_explicitly_empty_declaration_rejects_every_type(self):
        """`thinking_types=()` (declared to support none -- the default a
        `served_by="vllm"` registry entry gets, see
        `TestThinkingTypesRegistryField`) is NOT the same thing as `None`
        ("not yet confirmed"): `()` must reject, `None` must pass through."""
        assert rejected_thinking_type((), {"type": "adaptive"}) == "adaptive"
        assert rejected_thinking_type((), {"type": "enabled"}) == "enabled"
        # A caller shape error still has nothing to check against, same as #387.
        assert rejected_thinking_type((), {"budget_tokens": 1024}) is None


# ---------------------------------------------------------------------------
# Registry loader: thinking_types
# ---------------------------------------------------------------------------


def _write(tmp_path, doc, name="models.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


def _entry(**over):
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


class TestThinkingTypesRegistryField:
    def test_absent_thinking_types_defaults_to_none(self, tmp_path):
        path = _write(tmp_path, _doc(_entry()))
        (entry,) = load_registry(path)
        assert entry.thinking_types is None

    def test_absent_thinking_types_on_a_vllm_entry_defaults_to_disabled_only(self, tmp_path):
        """A Bedrock entry's `None` means "not yet confirmed, forward it and let
        Bedrock's own schema validate it" -- there is no such downstream
        validator for a self-hosted endpoint (`serving/vllm.py` never forwards
        `thinking` to it at all), so a `served_by="vllm"` entry always computes
        `("disabled",)` instead: every type that needs the adapter to actually
        DO something (`enabled`, `adaptive`, `between_tools`) 400s before
        dispatch rather than being silently dropped, but `disabled` -- which
        needs no forwarding to be true, since an adapter that never thinks
        already satisfies "please don't think" -- is not a capability this
        entry lacks, and an explicit opt-out should not be rejected as if it
        were."""
        path = _write(tmp_path, _doc(_entry(
            served_by="vllm", endpoint_key="k", max_output_tokens=4096)))
        (entry,) = load_registry(path)
        assert entry.thinking_types == ("disabled",)

    def test_a_vllm_entry_may_not_declare_thinking_types_explicitly(self, tmp_path):
        """`["enabled"]` is a value the loader's own vocabulary accepts, so
        declaring it on a `served_by="vllm"` entry would load fine and then
        silently misbehave exactly the way the no-support default exists to
        prevent -- `serving/vllm.py` still would not forward `thinking` to the
        endpoint. There is no honest value an operator could write here today,
        so the key itself is rejected at load time rather than trusted."""
        path = _write(tmp_path, _doc(_entry(
            served_by="vllm", endpoint_key="k", max_output_tokens=4096,
            thinking_types=["enabled"])))
        with pytest.raises(ValueError, match="must not declare thinking_types"):
            load_registry(path)

    def test_thinking_types_parses_to_a_sorted_tuple(self, tmp_path):
        path = _write(tmp_path, _doc(_entry(thinking_types=["enabled", "adaptive"])))
        (entry,) = load_registry(path)
        assert entry.thinking_types == ("adaptive", "enabled")

    def test_unknown_thinking_type_value_is_rejected(self, tmp_path):
        path = _write(tmp_path, _doc(_entry(thinking_types=["not_a_real_type"])))
        with pytest.raises(ValueError, match="thinking_types"):
            load_registry(path)

    def test_duplicate_thinking_type_value_is_rejected(self, tmp_path):
        path = _write(tmp_path, _doc(_entry(thinking_types=["adaptive", "adaptive"])))
        with pytest.raises(ValueError, match="thinking_types"):
            load_registry(path)

    def test_empty_thinking_types_list_is_rejected(self, tmp_path):
        """Empty means 'this model accepts no thinking mode at all', which is
        never true -- every model accepts at least 'disabled' implicitly by
        omitting the field. An author who means 'unconfirmed' should omit the
        key entirely (-> None), not write []."""
        path = _write(tmp_path, _doc(_entry(thinking_types=[])))
        with pytest.raises(ValueError, match="thinking_types"):
            load_registry(path)

    def test_the_shipped_registry_has_confirmed_capability_for_387s_two_models(self):
        """Pins the live-probe data this PR's description records, through the
        actual bundled `defaults/models.json` -- not a synthetic fixture."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        assert entries[ADAPTIVE_ONLY_MODEL].thinking_types is not None
        assert "enabled" not in entries[ADAPTIVE_ONLY_MODEL].thinking_types
        assert "adaptive" in entries[ADAPTIVE_ONLY_MODEL].thinking_types
        assert entries[ENABLED_ONLY_MODEL].thinking_types is not None
        assert "adaptive" not in entries[ENABLED_ONLY_MODEL].thinking_types
        assert "enabled" in entries[ENABLED_ONLY_MODEL].thinking_types

    def test_the_shipped_registry_gives_sonnet_5_5_between_tools_but_no_one_else(self):
        """Pins the one `between_tools` fact this PR adds (per Anthropic's
        Thinking configuration docs, cited in this entry's own `notes`):
        Sonnet 5.5 is the only model that accepts it, and every OTHER
        populated entry correctly has no `between_tools` in its tuple. A
        regression here would either silently re-introduce the false
        rejection this PR fixes for Sonnet 5.5, or silently grant the value
        to a model that does not actually accept it."""
        entries = {e.bedrock_model_id: e for e in load_registry()}
        sonnet_5_5 = entries["us.anthropic.claude-sonnet-5-5"]
        assert sonnet_5_5.thinking_types is not None
        assert "between_tools" in sonnet_5_5.thinking_types
        jp_sonnet_5_5 = entries["jp.anthropic.claude-sonnet-5-5"]
        assert jp_sonnet_5_5.thinking_types is not None
        assert "between_tools" in jp_sonnet_5_5.thinking_types
        for model_id, entry in entries.items():
            if model_id in ("us.anthropic.claude-sonnet-5-5", "jp.anthropic.claude-sonnet-5-5"):
                continue
            if entry.thinking_types is not None:
                assert "between_tools" not in entry.thinking_types, (
                    f"{model_id} should not accept between_tools per the "
                    "Thinking configuration docs"
                )


# ---------------------------------------------------------------------------
# Route level: /v1/messages and /v1/chat/completions
# ---------------------------------------------------------------------------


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


def _mock_converse(**kwargs):
    return {
        "output": {"message": {"content": [{"text": "hi"}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 10, "outputTokens": 5},
    }


def _mock_converse_stream(**kwargs):
    return {"stream": iter([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "hi"}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 8, "outputTokens": 3}}},
    ])}


@pytest.fixture
def api_client(dynamodb_mock, seed_active_tenant, monkeypatch):
    """Both routers, mocked auth, mocked Bedrock -- same shape as
    `test_e2e_api_streaming.py`'s fixture of the same name, kept local so this
    file's assertions about whether Bedrock was called are unambiguous."""
    monkeypatch.setitem(_PERMS_CACHE, "user", (["messages:send", "usage:read-self"], time.time() + 3600))
    monkeypatch.setitem(_PERMS_CACHE, "admin", (["messages:send", "usage:read-self", "tenants:update"], time.time() + 3600))

    app = FastAPI()
    app.include_router(anthropic_router)
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()

    with patch("mvp.anthropic._bedrock_client") as mock_bedrock:
        with patch("mvp.chat_completions.deployment_client") as mock_chat_bedrock:
            # `/v1/messages` streaming goes through `mvp.routing.route_stream`,
            # which calls Bedrock through `mvp.routing.infrarouter.bedrock_client`
            # -- a DIFFERENT seam from the non-streaming path's `_bedrock_client`
            # above (see `test_e2e_api_streaming.py`'s `api_client` fixture,
            # which mocks the identical third seam for the identical reason).
            with patch("mvp.routing.infrarouter.bedrock_client") as mock_routing:
                mock_bedrock.return_value.converse.side_effect = _mock_converse
                mock_bedrock.return_value.converse_stream.side_effect = _mock_converse_stream
                mock_chat_bedrock.return_value.converse.side_effect = _mock_converse
                mock_chat_bedrock.return_value.converse_stream.side_effect = _mock_converse_stream
                mock_routing.return_value.converse_stream.side_effect = _mock_converse_stream
                yield TestClient(app), mock_bedrock, mock_chat_bedrock, mock_routing


class TestMessagesRouteRejectsBeforeAnyStreamByte:
    def test_nonstreaming_rejected_type_is_400_and_bedrock_is_never_called(self, api_client):
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert "enabled" in detail["message"]
        assert ADAPTIVE_ONLY_MODEL in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()

    def test_nonstreaming_accepted_type_reaches_bedrock(self, api_client):
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
            "thinking": {"type": "adaptive"},
        })

        assert resp.status_code == 200
        mock_bedrock.return_value.converse.assert_called_once()
        kwargs = mock_bedrock.return_value.converse.call_args.kwargs
        assert kwargs["additionalModelRequestFields"]["thinking"] == {"type": "adaptive"}

    def test_streaming_rejected_type_is_a_plain_400_not_a_200_with_a_mid_stream_error(
        self, api_client,
    ):
        """This is #387 itself: before this fix, this exact request got a 200
        with `message_start` followed by a mid-stream `error` event, because
        `_budget_flow.run_stream`'s SSE prologue is always sent before Bedrock
        is ever called. The fix moves the capability check to BEFORE the
        route decides to return a `StreamingResponse` at all, so the rejection
        is an ordinary HTTP error response -- no `text/event-stream` body, no
        `message_start`, and the streaming Bedrock call is never reached."""
        client, mock_bedrock, _, mock_routing = api_client
        resp = client.post("/v1/messages", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "stream": True,
        })

        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        assert "message_start" not in resp.text
        assert "event: error" not in resp.text
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert "enabled" in detail["message"]
        # Streaming goes through the routing seam (`mvp.routing.infrarouter
        # .bedrock_client`), not the non-streaming `_bedrock_client` -- assert
        # neither was ever reached.
        mock_bedrock.return_value.converse_stream.assert_not_called()
        mock_routing.return_value.converse_stream.assert_not_called()

    def test_streaming_accepted_type_reaches_bedrock_and_streams(self, api_client):
        client, _, _, mock_routing = api_client
        resp = client.post("/v1/messages", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
            "thinking": {"type": "adaptive"},
            "stream": True,
        })

        assert resp.status_code == 200
        assert "message_start" in resp.text
        # `/v1/messages` streaming calls Bedrock through
        # `mvp.routing.route_stream`, which uses
        # `mvp.routing.infrarouter.bedrock_client` -- a different seam from
        # the non-streaming path's `_bedrock_client` (see the `api_client`
        # fixture's comment and `test_e2e_api_streaming.py`).
        mock_routing.return_value.converse_stream.assert_called_once()

    def test_the_opposite_split_rejects_adaptive_on_an_enabled_only_model(self, api_client):
        """The SAME mechanism must reject the opposite direction too, not
        just the adaptive-only one the other tests in this class use --
        Sonnet 4.5 is picked for this because it is independently confirmed
        live to reject `adaptive` (NOT because it is #387's own repro model;
        see the module docstring's retraction of that earlier, wrong guess:
        Sonnet 4.5 genuinely ACCEPTS `enabled`)."""
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": ENABLED_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 50,
            "thinking": {"type": "adaptive"},
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["type"] == "invalid_request_error"
        assert "adaptive" in detail["message"]
        mock_bedrock.return_value.converse.assert_not_called()

    def test_the_bug_reports_own_minimal_repro_now_400s_cleanly(self, api_client):
        """The exact fixture #387 quoted as the passing test case that still
        failed live: `{"type": "enabled", "budget_tokens": 1024}`, a two-word
        user message, `max_tokens` above `budget_tokens`, nothing else
        unusual -- against the adaptive-only model family #387 named."""
        client, mock_bedrock, _, _ = api_client
        resp = client.post("/v1/messages", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi there"}],
            "max_tokens": 4096,
            "temperature": 1,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        })

        assert resp.status_code == 400
        mock_bedrock.return_value.converse.assert_not_called()

    def test_nonstreaming_rejection_never_reserves_so_nothing_is_released(
        self, api_client,
    ):
        """#397 review (Finding 4): this test used to prove a 400 from the
        #387 check released a credit hold `_reserve_credit_for_model` had
        already opened. `api_client`'s own fixture (`seed_active_tenant`)
        seeds no routing config at all, so there is PROVABLY no cascade this
        specific request could ever have been rerouted through --
        `reserve_credit_for_model`'s own no-chain fast-fail (`mvp._pipeline`,
        #397) now rejects it before a hold is ever opened, exactly like the
        #395 ceiling check's identical no-chain case. `_release_pool`
        asserted never called is the proof that matters now: nothing was
        ever reserved, so there was nothing to leak and nothing to
        release."""
        client, mock_bedrock, _, _ = api_client
        with patch("mvp.anthropic._release_pool") as mock_release:
            resp = client.post("/v1/messages", json={
                "model": ADAPTIVE_ONLY_MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 50,
                "thinking": {"type": "enabled", "budget_tokens": 1024},
            })

        assert resp.status_code == 400
        mock_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_not_called()

    def test_streaming_rejection_never_reserves_so_nothing_is_released(
        self, api_client,
    ):
        """Same change, same reasoning, as the non-streaming case above --
        the no-chain fast-fail runs before the `if body.stream:` branch
        splits, so neither side ever opens a hold for this fixture's
        requests."""
        client, mock_bedrock, _, mock_routing = api_client
        with patch("mvp.anthropic._release_pool") as mock_release:
            resp = client.post("/v1/messages", json={
                "model": ADAPTIVE_ONLY_MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 50,
                "thinking": {"type": "enabled", "budget_tokens": 1024},
                "stream": True,
            })

        assert resp.status_code == 400
        mock_bedrock.return_value.converse_stream.assert_not_called()
        mock_routing.return_value.converse_stream.assert_not_called()
        mock_release.assert_not_called()


class TestChatCompletionsRouteRejectsBeforeAnyStreamByte:
    """Same check, same reasoning, on the OpenAI-shaped route -- `thinking` is
    accepted there too (`mvp._converse_types.FORWARDED_FIELDS` is shared by
    both routes), so it carries the identical #387 bug and the identical fix."""

    def test_nonstreaming_rejected_type_is_400_and_bedrock_is_never_called(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["error"]["type"] == "invalid_request_error"
        assert "enabled" in detail["error"]["message"]
        mock_chat_bedrock.return_value.converse.assert_not_called()

    def test_streaming_rejected_type_is_a_plain_400_not_a_mid_stream_error(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "stream": True,
        })

        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        detail = resp.json()["detail"]
        assert detail["error"]["type"] == "invalid_request_error"
        assert "enabled" in detail["error"]["message"]
        assert "data:" not in resp.text
        mock_chat_bedrock.return_value.converse_stream.assert_not_called()

    def test_accepted_type_reaches_bedrock(self, api_client):
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive"},
        })

        assert resp.status_code == 200
        mock_chat_bedrock.return_value.converse.assert_called_once()
        kwargs = mock_chat_bedrock.return_value.converse.call_args.kwargs
        assert kwargs["additionalModelRequestFields"]["thinking"] == {"type": "adaptive"}

    def test_streaming_accepted_type_reaches_bedrock_and_streams(self, api_client):
        """Mirrors `test_e2e_api_streaming.py`'s `test_streaming_chunk_format`:
        an accepted `thinking.type` must still reach Bedrock and produce a real
        SSE body on this route, not just 200 -- otherwise the rejection tests'
        `assert_not_called()` checks would be meaningless (they would pass even
        if this route's capability check vacuously rejected everything)."""
        client, _, mock_chat_bedrock, _ = api_client
        resp = client.post("/v1/chat/completions", json={
            "model": ADAPTIVE_ONLY_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive"},
            "stream": True,
        })

        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        lines = [ln for ln in resp.text.split("\n") if ln.startswith("data:")]
        assert lines, "expected at least one SSE data line"
        assert lines[-1] == "data: [DONE]"
        mock_chat_bedrock.return_value.converse_stream.assert_called_once()
        kwargs = mock_chat_bedrock.return_value.converse_stream.call_args.kwargs
        assert kwargs["additionalModelRequestFields"]["thinking"] == {"type": "adaptive"}

    def test_nonstreaming_rejection_never_reserves_so_nothing_is_released(
        self, api_client,
    ):
        """Same change, same reasoning, as the Messages route's identical
        test (see its docstring for why): `api_client`'s fixture seeds no
        routing config, so `reserve_credit_for_model`'s own no-chain
        fast-fail (`mvp._pipeline`, #397) rejects this request before any
        hold is opened, exactly as the route's own now-removed early check
        used to."""
        client, _, mock_chat_bedrock, _ = api_client
        with patch("mvp.chat_completions._release_pool") as mock_release:
            resp = client.post("/v1/chat/completions", json={
                "model": ADAPTIVE_ONLY_MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "enabled", "budget_tokens": 1024},
            })

        assert resp.status_code == 400
        mock_chat_bedrock.return_value.converse.assert_not_called()
        mock_release.assert_not_called()

    def test_streaming_rejection_never_reserves_so_nothing_is_released(
        self, api_client,
    ):
        client, _, mock_chat_bedrock, _ = api_client
        with patch("mvp.chat_completions._release_pool") as mock_release:
            resp = client.post("/v1/chat/completions", json={
                "model": ADAPTIVE_ONLY_MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "enabled", "budget_tokens": 1024},
                "stream": True,
            })

        assert resp.status_code == 400
        mock_chat_bedrock.return_value.converse_stream.assert_not_called()
        mock_release.assert_not_called()
