"""Anthropic Messages wire adapter.

Renders the normalized StreamEvent sequence to Anthropic-style SSE frames.

Frame order per stream:
    message_start                                  <- prologue
    per content block, in Bedrock's index order:
        content_block_start                        <- text / tool_use / thinking /
                                                      redacted_thinking
        content_block_delta*                       <- text_delta / input_json_delta /
                                                      thinking_delta / signature_delta
        content_block_stop
    message_delta (stop_reason + usage)            <- epilogue
    message_stop                                   <- epilogue

Reasoning blocks are rendered with the Messages API's own block types
(https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking):
a Converse `reasoningContent` block whose legs are `text`/`signature` becomes a
`thinking` block streamed as `thinking_delta` and `signature_delta`, and one
whose leg is `redactedContent` becomes a `redacted_thinking` block, which that
API delivers whole in its `content_block_start` (it has no delta type). Bedrock
does not say which of the two a reasoning block is until its first delta, so
the `content_block_start` of a reasoning block is held until then.
"""
from __future__ import annotations

import base64
import binascii
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from core.logging import get_logger

from .. import _converse_types as t

logger = get_logger(__name__)


def _sse_event(event: str, data: dict[str, Any]) -> bytes:
    """Frame one SSE event. Identical to mvp.anthropic._sse_event."""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


_STOP_REASON_MAP = {
    "end_turn": "end_turn",
    "max_tokens": "max_tokens",
    "stop_sequence": "stop_sequence",
    "tool_use": "tool_use",
    "content_filtered": "refusal",
}


def map_stop_reason(bedrock_reason: Optional[str]) -> str:
    """Map a Bedrock stop reason to the Anthropic vocabulary (identity-ish).

    Matches mvp.anthropic._map_stop_reason, including its default of `end_turn`
    for None/unknown (today's `_map_stop_reason(stop_reason_bedrock or "end_turn")`).
    """
    return _STOP_REASON_MAP.get(bedrock_reason or "end_turn", "end_turn")


@dataclass
class AnthropicStreamState:
    """Per-stream render state. `model` echoes the client's requested alias."""

    model: str
    message_id: str = field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:24]}")
    input_tokens: int = 0
    output_tokens: int = 0
    # `None` = the provider has not reported this leg on this stream, distinct
    # from a reported zero (C8.4, same "absence is not zero" rule as
    # `_converse_core.cache_tokens_from_usage`). Bedrock's `metadata.usage` is
    # already validated by `usage_from_bedrock` before it reaches
    # `normalized_events`'s `Usage` event, so this state only ever sees a
    # leg the provider actually reported or nothing at all.
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    stop_reason: Optional[str] = None
    # Reasoning blocks whose `content_block_start` is held until the first leg
    # says whether the block is `thinking` or `redacted_thinking`.
    reasoning_unstarted: set[int] = field(default_factory=set)
    # Reasoning blocks rendered as `thinking` (their start frame is out).
    thinking_started: set[int] = field(default_factory=set)
    # `redacted_thinking` blocks, with their base64 `redactedContent` legs in
    # arrival order. The Messages API carries that data in the block's start
    # frame, so the frame is emitted when the block stops.
    redacted_parts: dict[int, list[str]] = field(default_factory=dict)


def _thinking_block_start(index: int) -> bytes:
    return _sse_event(
        "content_block_start",
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
    )


def _join_redacted(parts: list[str]) -> str:
    """One base64 string for a redacted block's legs.

    Each leg was base64-encoded on its own by `_converse_core.normalized_events`,
    so two legs cannot be concatenated as text (the first one's padding would
    end the string). One leg, the case Bedrock produces, is returned unchanged.
    """
    if len(parts) == 1:
        return parts[0]
    try:
        raw = b"".join(base64.b64decode(p, validate=True) for p in parts)
    except (binascii.Error, ValueError):
        return "".join(parts)
    return base64.b64encode(raw).decode("ascii")


def _render_reasoning_delta(
    event: t.ContentReasoningDelta, state: AnthropicStreamState
) -> Iterable[bytes]:
    idx = event.index
    if event.kind == "redacted":
        if idx in state.reasoning_unstarted:
            state.reasoning_unstarted.discard(idx)
            state.redacted_parts[idx] = [event.value]
            return
        if idx in state.redacted_parts:
            state.redacted_parts[idx].append(event.value)
            return
        # A redacted leg on a block already streamed as `thinking`: the
        # Messages API has no delta that carries it, and the block's type is
        # already on the wire. Reported, not dropped in silence (C13.4).
        logger.warning("reasoning_leg_unrenderable", index=idx, leg="redactedContent")
        return
    if idx in state.redacted_parts:
        logger.warning(
            "reasoning_leg_unrenderable", index=idx,
            leg="text" if event.kind == "text" else event.kind,
        )
        return
    if idx in state.reasoning_unstarted:
        state.reasoning_unstarted.discard(idx)
        state.thinking_started.add(idx)
        yield _thinking_block_start(idx)
    if event.kind == "text":
        delta = {"type": "thinking_delta", "thinking": event.value}
    elif event.kind == "signature":
        delta = {"type": "signature_delta", "signature": event.value}
    else:
        logger.warning("reasoning_leg_unrenderable", index=idx, leg=event.kind)
        return
    yield _sse_event(
        "content_block_delta",
        {"type": "content_block_delta", "index": idx, "delta": delta},
    )


def stream_prologue(state: AnthropicStreamState) -> Iterable[bytes]:
    """Leading SSE: message_start only.

    content_block_start is emitted lazily when the first ContentBlockStart or
    ContentToolUseStart event arrives — this prevents a phantom text block
    at index 0 when the model's first block is a toolUse.
    """
    yield _sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": state.message_id,
                "type": "message",
                "role": "assistant",
                "model": state.model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )


def render_stream_event(
    event: t.StreamEvent, state: AnthropicStreamState
) -> Iterable[bytes]:
    """Render one normalized event to zero or more Anthropic SSE frames.

    Text, tool-use and reasoning events render to their content-block frames.
    Usage/MessageStop only update state; they are rendered on the epilogue
    frames, where usage and stop_reason ride the trailing message_delta.
    """
    if isinstance(event, t.ContentTextDelta):
        if event.text:
            yield _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": event.index,
                    "delta": {"type": "text_delta", "text": event.text},
                },
            )
    elif isinstance(event, t.ContentBlockStart):
        if event.block_type == "tool_use":
            pass  # tool_use block_start rendered via ContentToolUseStart
        elif event.block_type == "reasoning":
            # Held: `thinking` or `redacted_thinking` is decided by the first leg.
            state.reasoning_unstarted.add(event.index)
        else:
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": event.index,
                    "content_block": {"type": event.block_type, "text": ""}
                    if event.block_type == "text"
                    else {"type": event.block_type},
                },
            )
    elif isinstance(event, t.ContentToolUseStart):
        yield _sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": event.index,
                "content_block": {
                    "type": "tool_use",
                    "id": event.tool_use_id,
                    "name": event.name,
                    "input": {},
                },
            },
        )
    elif isinstance(event, t.ContentToolUseDelta):
        yield _sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": event.index,
                "delta": {"type": "input_json_delta", "partial_json": event.partial_json},
            },
        )
    elif isinstance(event, t.ContentReasoningDelta):
        yield from _render_reasoning_delta(event, state)
    elif isinstance(event, t.ContentBlockStop):
        if event.index in state.reasoning_unstarted:
            # A reasoning block that carried no leg at all: still a block the
            # model produced at this index, so it is not skipped (skipping it
            # would leave a gap in the indices the client sees).
            state.reasoning_unstarted.discard(event.index)
            state.thinking_started.add(event.index)
            yield _thinking_block_start(event.index)
        elif event.index in state.redacted_parts:
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": event.index,
                    "content_block": {
                        "type": "redacted_thinking",
                        "data": _join_redacted(state.redacted_parts.pop(event.index)),
                    },
                },
            )
        yield _sse_event(
            "content_block_stop",
            {"type": "content_block_stop", "index": event.index},
        )
    elif isinstance(event, t.Usage):
        state.input_tokens = event.input or state.input_tokens
        state.output_tokens = event.output or state.output_tokens
        # An explicit report — including a reported zero — is what the
        # provider said; `or` would treat that zero as "keep the previous
        # value" (same rule as `_converse_types.UsageAccumulator.absorb`).
        if event.cache_read is not None:
            state.cache_read_tokens = event.cache_read
        if event.cache_write is not None:
            state.cache_write_tokens = event.cache_write
    elif isinstance(event, t.MessageStop):
        state.stop_reason = event.stop_reason


def stream_epilogue(state: AnthropicStreamState) -> Iterable[bytes]:
    """Trailing SSE: message_delta (usage + stop), message_stop.

    `input_tokens`/`output_tokens` keep today's meaning. The two cache legs
    render under the field names the Anthropic Messages API itself defines
    (`cache_read_input_tokens`/`cache_creation_input_tokens`) and are OMITTED,
    never `0`, when the provider did not report them — the same rule
    `chat_completions._render_converse_usage_block` applies on the OpenAI-shaped
    route, so the same Bedrock response costs the same money and reports the
    same shape of truth regardless of which wire format carried it.
    """
    usage_out: dict[str, Any] = {
        "input_tokens": state.input_tokens,
        "output_tokens": state.output_tokens,
    }
    if state.cache_read_tokens is not None:
        usage_out["cache_read_input_tokens"] = state.cache_read_tokens
    if state.cache_write_tokens is not None:
        usage_out["cache_creation_input_tokens"] = state.cache_write_tokens
    yield _sse_event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": map_stop_reason(state.stop_reason),
                "stop_sequence": None,
            },
            "usage": usage_out,
        },
    )
    yield _sse_event("message_stop", {"type": "message_stop"})


def error_event(message: str, error_type: str = "api_error") -> Iterable[bytes]:
    """Wire-shaped SSE error frame. Identical shape to today's inline error yield.

    `error_type` defaults to "api_error" (this frame's only value before
    `_budget_flow._sse_error_type_and_message` started distinguishing a
    Bedrock `ValidationException` -- the REQUEST was rejected, Anthropic's own
    wire vocabulary calls that "invalid_request_error" -- from an actual
    upstream/transport failure).
    """
    yield _sse_event(
        "error",
        {
            "type": "error",
            "error": {"type": error_type, "message": message},
        },
    )
