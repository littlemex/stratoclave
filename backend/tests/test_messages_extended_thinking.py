"""Extended thinking on `/v1/messages`, end to end through the real handler.

`thinking` reaches Bedrock inside `additionalModelRequestFields`, and the
reasoning Converse returns comes back as the Messages API's own block types
(https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking):

- a `reasoningContent` block with `text`/`signature` legs is a `thinking` block
  (`thinking` + `signature`), streamed as `thinking_delta` / `signature_delta`;
- a `reasoningContent` block with a `redactedContent` leg is a
  `redacted_thinking` block whose `data` is that content in base64, delivered
  whole in its `content_block_start`;
- both block types, echoed back by the client on the next turn, map back to
  Converse `reasoningContent`, which multi-turn thinking with tools requires.

Only auth and the Bedrock clients are mocked; the event shapes are the ones
Converse / ConverseStream return for a Claude model with thinking enabled.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from typing import Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mvp import _converse_core as core
from mvp._wire import anthropic_wire as wire
from mvp.anthropic import (
    AnthropicMessagesRequest,
    _build_bedrock_kwargs,
    _convert_content_blocks,
    router as anthropic_router,
)
from mvp.authz import _PERMS_CACHE
from mvp.deps import get_current_user
from mvp.reservation_bound import survey_and_hash_converse_kwargs

#  #387: this file's `THINKING` payload (`"type": "enabled"`, a token budget)
# is the classic extended-thinking shape, and not every model accepts it --
# confirmed live against real Bedrock, `us.anthropic.claude-opus-4-7` accepts
# only `"adaptive"`/`"disabled"` and rejects `"enabled"` outright. This file
# is about how a reasoning response RENDERS, not about which `thinking.type`
# a given model accepts, so the fixture model is a generation that does
# accept `"enabled"` (`mvp/defaults/models.json`'s `thinking_types` for this
# id), rather than changing `THINKING`'s shape to dodge the capability check.
MODEL = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
THINKING = {"type": "enabled", "budget_tokens": 1024}
REDACTED = b"\x00\x01opaque-encrypted-reasoning\xff"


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


def _converse_reply(content):
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 40, "outputTokens": 90},
    }


_STREAM_THINKING_THEN_TEXT = [
    {"messageStart": {"role": "assistant"}},
    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "2 plus 2 "}}}},
    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "is 4."}}}},
    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig-abc"}}}},
    {"contentBlockStop": {"contentBlockIndex": 0}},
    {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "4"}}},
    {"contentBlockStop": {"contentBlockIndex": 1}},
    {"messageStop": {"stopReason": "end_turn"}},
    {"metadata": {"usage": {"inputTokens": 40, "outputTokens": 90}}},
]


@pytest.fixture
def api_client(dynamodb_mock, seed_active_tenant, monkeypatch):
    monkeypatch.setitem(_PERMS_CACHE, "user", (["messages:send", "usage:read-self"], time.time() + 3600))
    monkeypatch.setitem(
        _PERMS_CACHE, "admin", (["messages:send", "usage:read-self", "tenants:update"], time.time() + 3600)
    )
    app = FastAPI()
    app.include_router(anthropic_router)
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    with patch("mvp.anthropic._bedrock_client") as mock_bedrock, patch(
        "mvp.routing.infrarouter.bedrock_client"
    ) as mock_routing:
        yield TestClient(app), mock_bedrock, mock_routing


def _sse_events(body: str) -> list[tuple[str, dict]]:
    out = []
    for frame in body.split("\n\n"):
        if not frame.strip():
            continue
        lines = frame.split("\n")
        event = lines[0].removeprefix("event: ")
        data = json.loads(lines[1].removeprefix("data: "))
        out.append((event, data))
    return out


# ---------------------------------------------------------------------------
# Request side
# ---------------------------------------------------------------------------


def test_thinking_reaches_bedrock_in_additional_model_request_fields():
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking=THINKING,
    )
    kwargs = _build_bedrock_kwargs(body, MODEL)
    assert kwargs["additionalModelRequestFields"] == {"thinking": THINKING}


def test_thinking_history_blocks_map_back_to_reasoning_content():
    out = _convert_content_blocks([
        {"type": "thinking", "thinking": "step", "signature": "sig-1"},
        {"type": "redacted_thinking", "data": base64.b64encode(REDACTED).decode()},
        {"type": "tool_use", "id": "tu_1", "name": "calc", "input": {"x": 1}},
    ])
    assert out[0] == {"reasoningContent": {"reasoningText": {"text": "step", "signature": "sig-1"}}}
    assert out[1] == {"reasoningContent": {"redactedContent": REDACTED}}
    assert "toolUse" in out[2]


@pytest.mark.parametrize("data", ["", "not base64 !!", None])
def test_redacted_thinking_history_without_base64_data_is_a_400(api_client, data):
    client, mock_bedrock, _ = api_client
    resp = client.post("/v1/messages", json={
        "model": MODEL,
        "max_tokens": 2048,
        "thinking": THINKING,
        "messages": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": data}]},
            {"role": "user", "content": "go on"},
        ],
    })
    assert resp.status_code == 400, resp.text
    assert "redacted_thinking" in resp.text
    mock_bedrock.return_value.converse.assert_not_called()


@pytest.mark.parametrize("size", [30, 10_000])
def test_redacted_reasoning_history_counts_toward_the_reservation_bound(size):
    """The bytes Bedrock reads as input are priced, not skipped (hard-ceiling 3a).

    The payload byte count (the second return value) is what the reservation is
    computed from. `envelope_bytes` serialises any bytes value as "", so without the
    separate addition a 10,000-byte blob would cost exactly what a 30-byte one does.
    The count is the blob's base64 length, which is what the client sent for it and
    what the request cost before this route mapped the block to raw bytes.
    """
    blob = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
    base = {"modelId": MODEL, "messages": [{"role": "assistant", "content": [{"text": "x"}]}]}
    with_redacted = {"modelId": MODEL, "messages": [{"role": "assistant", "content": [
        {"reasoningContent": {"redactedContent": blob}}, {"text": "x"},
    ]}]}
    base_survey, base_bytes, base_hash = survey_and_hash_converse_kwargs(base)
    red_survey, red_bytes, red_hash = survey_and_hash_converse_kwargs(with_redacted)
    assert red_bytes >= base_bytes + len(base64.b64encode(blob))
    assert red_survey.text_bytes >= base_survey.text_bytes + size
    assert red_hash != base_hash


def test_redacted_thinking_history_payload_bytes_through_the_route():
    """The same, from an Anthropic request body through `_build_bedrock_kwargs`: the
    priced byte count grows with the redacted block, at least by what the client sent."""
    def kwargs_for(data_len):
        data = base64.b64encode(b"\x07" * data_len).decode()
        body = AnthropicMessagesRequest(
            model="claude-3-5-sonnet", max_tokens=2048, thinking=THINKING,
            messages=[
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": [{"type": "redacted_thinking", "data": data}]},
                {"role": "user", "content": "go on"},
            ],
        )
        return survey_and_hash_converse_kwargs(_build_bedrock_kwargs(body, MODEL))[1]

    small, large = kwargs_for(30), kwargs_for(30_000)
    assert large - small >= len(base64.b64encode(b"\x07" * 30_000)) - len(base64.b64encode(b"\x07" * 30))


# ---------------------------------------------------------------------------
# Non-streaming response
# ---------------------------------------------------------------------------


def test_non_streaming_reply_renders_thinking_before_text(api_client):
    client, mock_bedrock, _ = api_client
    mock_bedrock.return_value.converse.return_value = _converse_reply([
        {"reasoningContent": {"reasoningText": {"text": "2 plus 2 is 4.", "signature": "sig-abc"}}},
        {"text": "4"},
    ])
    resp = client.post("/v1/messages", json={
        "model": MODEL, "max_tokens": 2048, "thinking": THINKING,
        "messages": [{"role": "user", "content": "What is 2+2?"}],
    })
    assert resp.status_code == 200, resp.text
    kwargs = mock_bedrock.return_value.converse.call_args.kwargs
    assert kwargs["additionalModelRequestFields"] == {"thinking": THINKING}
    assert resp.json()["content"] == [
        {"type": "thinking", "thinking": "2 plus 2 is 4.", "signature": "sig-abc"},
        {"type": "text", "text": "4"},
    ]


def test_non_streaming_reply_renders_redacted_reasoning_as_redacted_thinking(api_client):
    client, mock_bedrock, _ = api_client
    mock_bedrock.return_value.converse.return_value = _converse_reply([
        {"reasoningContent": {"redactedContent": REDACTED}},
        {"text": "4"},
    ])
    resp = client.post("/v1/messages", json={
        "model": MODEL, "max_tokens": 2048, "thinking": THINKING,
        "messages": [{"role": "user", "content": "What is 2+2?"}],
    })
    assert resp.status_code == 200, resp.text
    content = resp.json()["content"]
    assert content[0] == {"type": "redacted_thinking", "data": base64.b64encode(REDACTED).decode()}
    assert content[1] == {"type": "text", "text": "4"}


def test_non_streaming_reply_spent_entirely_on_thinking_still_returns_the_thinking(api_client):
    """The case the old withholding guarded against: a reply whose output budget
    went to thinking. The caller now receives what it was billed for."""
    client, mock_bedrock, _ = api_client
    reply = _converse_reply([
        {"reasoningContent": {"reasoningText": {"text": "long reasoning", "signature": "sig"}}},
    ])
    reply["stopReason"] = "max_tokens"
    mock_bedrock.return_value.converse.return_value = reply
    resp = client.post("/v1/messages", json={
        "model": MODEL, "max_tokens": 1100, "thinking": THINKING,
        "messages": [{"role": "user", "content": "q"}],
    })
    body = resp.json()
    assert body["stop_reason"] == "max_tokens"
    assert body["content"] == [{"type": "thinking", "thinking": "long reasoning", "signature": "sig"}]


def test_non_streaming_unknown_reasoning_leg_is_reported(api_client):
    client, mock_bedrock, _ = api_client
    mock_bedrock.return_value.converse.return_value = _converse_reply([
        {"reasoningContent": {"reasoningText": {"text": "t", "signature": "s"}, "newLeg": "x"}},
        {"text": "4"},
    ])
    with patch("mvp.anthropic.logger") as log:
        resp = client.post("/v1/messages", json={
            "model": MODEL, "max_tokens": 2048, "thinking": THINKING,
            "messages": [{"role": "user", "content": "q"}],
        })
    assert resp.status_code == 200
    calls = [c for c in log.warning.call_args_list if c.args and c.args[0] == "unknown_reasoning_leg"]
    assert len(calls) == 1
    assert calls[0].kwargs["legs"] == ["newLeg"]


def test_request_without_thinking_is_unchanged(api_client):
    client, mock_bedrock, _ = api_client
    mock_bedrock.return_value.converse.return_value = _converse_reply([{"text": "4"}])
    resp = client.post("/v1/messages", json={
        "model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "q"}],
    })
    assert resp.status_code == 200
    assert "additionalModelRequestFields" not in mock_bedrock.return_value.converse.call_args.kwargs
    assert resp.json()["content"] == [{"type": "text", "text": "4"}]


# ---------------------------------------------------------------------------
# Streaming response
# ---------------------------------------------------------------------------


def test_streaming_reply_renders_thinking_and_signature_deltas(api_client):
    client, _, mock_routing = api_client
    mock_routing.return_value.converse_stream.side_effect = lambda **kw: {
        "stream": iter(_STREAM_THINKING_THEN_TEXT)
    }
    resp = client.post("/v1/messages", json={
        "model": MODEL, "max_tokens": 2048, "thinking": THINKING, "stream": True,
        "messages": [{"role": "user", "content": "What is 2+2?"}],
    })
    assert resp.status_code == 200, resp.text
    sent = mock_routing.return_value.converse_stream.call_args.kwargs
    assert sent["additionalModelRequestFields"] == {"thinking": THINKING}

    events = _sse_events(resp.text)
    names = [e for e, _ in events]
    assert names == [
        "message_start",
        "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_delta", "content_block_stop",
        "content_block_start", "content_block_delta", "content_block_stop",
        "message_delta", "message_stop",
    ]
    assert events[1][1] == {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    }
    assert [d["delta"] for _, d in events[2:5]] == [
        {"type": "thinking_delta", "thinking": "2 plus 2 "},
        {"type": "thinking_delta", "thinking": "is 4."},
        {"type": "signature_delta", "signature": "sig-abc"},
    ]
    assert events[6][1]["content_block"] == {"type": "text", "text": ""}
    assert events[6][1]["index"] == 1
    assert events[7][1]["delta"] == {"type": "text_delta", "text": "4"}


def _render(bedrock_events):
    import asyncio

    async def collect():
        return [ev async for ev in core.normalized_events(iter(bedrock_events))]

    state = wire.AnthropicStreamState(model=MODEL, message_id="msg_FIXED")
    frames = []
    for ev in asyncio.run(collect()):
        frames.extend(wire.render_stream_event(ev, state))
    return _sse_events(b"".join(frames).decode()), state


def test_streaming_redacted_reasoning_is_one_redacted_thinking_block():
    events, state = _render([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"redactedContent": REDACTED}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "4"}}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
    ])
    assert [e for e, _ in events] == [
        "content_block_start", "content_block_stop",
        "content_block_start", "content_block_delta", "content_block_stop",
    ]
    assert events[0][1] == {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "redacted_thinking", "data": base64.b64encode(REDACTED).decode()},
    }
    assert not state.redacted_parts and not state.reasoning_unstarted


def test_streaming_redacted_reasoning_in_several_legs_is_joined_as_bytes():
    first, second = REDACTED[:5], REDACTED[5:]
    events, _ = _render([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"redactedContent": first}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"redactedContent": second}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
    ])
    data = events[0][1]["content_block"]["data"]
    assert base64.b64decode(data) == REDACTED


def test_streaming_reasoning_block_with_no_leg_still_occupies_its_index():
    events, _ = _render([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": ""}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
    ])
    # A reasoning delta whose only leg is empty starts the block without any delta.
    assert [e for e, _ in events] == ["content_block_start", "content_block_stop"]
    assert events[0][1]["content_block"]["type"] == "thinking"


def test_streaming_signature_only_delta_is_not_dropped():
    """C13.4's observed shape: a delta with an empty `text` and a bare `signature`."""
    events, _ = _render([
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "a"}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "", "signature": "s"}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
    ])
    deltas = [d["delta"] for e, d in events if e == "content_block_delta"]
    assert deltas == [
        {"type": "thinking_delta", "thinking": "a"},
        {"type": "signature_delta", "signature": "s"},
    ]


def test_streaming_redacted_leg_after_thinking_started_is_reported_not_silent():
    with patch("mvp._wire.anthropic_wire.logger") as log:
        events, _ = _render([
            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "a"}}}},
            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"reasoningContent": {"redactedContent": b"z"}}}},
            {"contentBlockStop": {"contentBlockIndex": 0}},
        ])
    assert [e for e, _ in events] == ["content_block_start", "content_block_delta", "content_block_stop"]
    assert log.warning.call_args.args[0] == "reasoning_leg_unrenderable"
