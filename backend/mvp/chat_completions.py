"""OpenAI Chat Completions compatibility endpoint.

POST /v1/chat/completions
    Accepts an OpenAI-shaped request and returns an OpenAI-shaped response for
    ANY model in the registry, not just the Claude family.

Two upstream transports sit behind the one wire shape, selected by the
resolved entry's `wire_protocol` — the route adds no third transport:

  - `messages`  → Bedrock `converse` / `converse_stream` via the shared
                  budget-flow layer, in the DEPLOYMENT's Converse region, exactly
                  as /v1/messages does. `ModelEntry.bedrock_region` is authoritative
                  only for the the OpenAI-compatible endpoint leg: the Converse chain is built from the
                  operator's primary + failover regions (see routing/chains.py), so
                  a Converse model must be offered there or not be registered.
  - `responses` → the OpenAI-compatible endpoint's NATIVE OpenAI Chat Completions surface at
                  `/openai/v1/chat/completions`. OpenAI-compatible endpoint speaks Chat Completions
                  directly, so this is a pass-through: no Responses-API
                  round-trip and no shape translation to drift.

Widening this route is what lets an OpenAI-compatible client that cannot speak
the Responses API — vLLM Semantic Router, for one, whose only upstream formats
are `openai` and `anthropic` — reach the the OpenAI-compatible endpoint-served models through the
gateway, with the same reserve/settle accounting as every other route.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Annotated, Any, AsyncGenerator, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, FailFast, Field

from core.logging import get_logger

from . import _converse_core
from ._converse_types import additional_model_request_fields as _additional_model_request_fields
from ._converse_types import bedrock_client_error_status_and_message
from ._converse_types import bedrock_error_code
from ._converse_types import rejected_thinking_type as _rejected_thinking_type
from . import _money, _openai_transport
from . import provider_outcome as _provider_outcome
from .task_tag import asserted as _asserted_task_tag
from ._bedrock_clients import deployment_client
from ._timing import RequestTiming, phase as _timed_phase
from .anthropic import _utf8_len, _selected_bedrock_model
from ._pipeline import (
    NoChainCapabilityRejection,
    release_pool as _release_pool,
    reserve_credit_for_model as _raw_reserve_credit_for_model,
    settle_reservation_and_log as _settle_reservation_and_log,
)
from ._sse_keepalive import OPENAI_CHAT, keep_alive
from .authz import require_permission
from .deps import AuthenticatedUser, extract_model_pin, get_request_context
from .observability.context import RequestContext, response_headers as _corr_headers
from .models import ModelEntry, max_output_tokens_rejection, resolve_model
from .reservation_bound import (
    assess_boundability,
    dollar_pool_bound_should_compute,
    dollar_pool_bound_state,
    survey_and_hash_converse_kwargs,
    survey_and_hash_openai_chat_payload,
)


def reserve_credit_for_model(*args, **kwargs):
    """Thin wrapper around `mvp._pipeline.reserve_credit_for_model` (#397):
    translates its no-chain fast-fail's format-agnostic
    `NoChainCapabilityRejection` into THIS route's own OpenAI-shaped
    `{"error": {...}}` 400 — the same shape the existing, POST-cascade
    #395/#387 check below already builds around `max_output_tokens_
    rejection`/`rejected_thinking_type`'s plain message. Keeping the
    translation HERE, rather than around the large call site below, means
    that call site needs no reindentation and no exception handling of its
    own."""
    try:
        return _raw_reserve_credit_for_model(*args, **kwargs)
    except NoChainCapabilityRejection as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": {"type": "invalid_request_error", "message": exc.message}},
        ) from None

router = APIRouter(tags=["mvp-chat-completions"])

logger = get_logger(__name__)


_run_ending = _money.run_ending


def _open_hold(*, payload: Optional[dict] = None, **kwargs) -> _money.Hold:
    """The reservation this route just took, as the object that owns ending it.

    `settle` / `release` resolve this module's globals at CALL time so a suite
    patching `_settle_reservation_and_log` or `_release_pool` here still observes
    every write.

    `payload`, when given (the OpenAI-transport leg only — the Converse leg
    never passes it), is the canonical payload about to be sent; this is the
    ONE place `provider_outcome.stamp_attempt_id` is called from on this
    route (issue #247 / hard-ceiling section 3a), so it happens automatically
    for any call site that passes `payload=` rather than needing its own
    follow-up statement.
    """
    hold = _money.Hold(
        settle=lambda **kw: _settle_reservation_and_log(**kw),
        release=lambda ctx: _release_pool(ctx),
        # Records the departure on the durable hold when an ending keeps the
        # reservation instead of returning it. Resolved from the context the
        # route already has, so the retention the reaper later honours is
        # reachable from a real request rather than only from a test.
        mark_departed=_money.hold_departure_marker(kwargs.get("tenants_repo")),
        **kwargs,
    )
    if payload is not None:
        _provider_outcome.stamp_attempt_id(payload, hold.hold_id)
    return hold


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------

class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None
    name: Optional[str] = None
    # `FailFast` on every list: errors are built per bad item (#416).
    tool_calls: Optional[Annotated[list[dict[str, Any]], FailFast()]] = None
    tool_call_id: Optional[str] = None


class StreamOptions(BaseModel):
    """OpenAI's `stream_options` object. `include_usage` is the only field
    either transport reads; `extra="allow"` keeps a caller's other spellings
    (e.g. a future OpenAI addition) from being rejected outright, matching
    every other request sub-model in this file.
    """
    model_config = ConfigDict(extra="allow")
    include_usage: Optional[bool] = None


# #416/#417: no character cap (the body cap in `main.py` bounds memory, the
# model's context window bounds input), and a count guard no real session reaches.
_MAX_CHAT_MESSAGES = 100_000
_MAX_STOP = 64
_MAX_TOOLS = 10_000
# One source for the output cap default: the request-model field default, the
# reservation estimate and the Converse inferenceConfig all read it, and a second
# copy would let them disagree about what the caller asked for.
_DEFAULT_MAX_OUTPUT_TOKENS = 4096


class ChatCompletionsRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = Field(min_length=1, max_length=256)
    messages: Annotated[list[ChatMessage], FailFast()] = Field(
        max_length=_MAX_CHAT_MESSAGES
    )
    # #395: this bound is a pathological-input guard, not a per-model fact — see
    # `mvp.anthropic.AnthropicMessagesRequest.max_tokens`'s identical comment for
    # why and for the real per-model check this route makes further down against
    # `mvp.models.max_output_tokens_rejection`. `max_completion_tokens` (the modern
    # OpenAI spelling, preferred by `_requested_max_output`) is not a declared
    # field at all — it arrives through `extra="allow"` with NO Pydantic bound of
    # its own — so that check is the only enforcement either spelling gets.
    max_tokens: Optional[int] = Field(default=_DEFAULT_MAX_OUTPUT_TOKENS, ge=1, le=1_000_000)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    stop: Optional[Annotated[list[str], Field(max_length=_MAX_STOP), FailFast()]] = None
    stream: bool = False
    tools: Optional[
        Annotated[list[dict[str, Any]], Field(max_length=_MAX_TOOLS), FailFast()]
    ] = None
    tool_choice: Optional[Any] = None
    n: Optional[int] = None
    logprobs: Optional[bool] = None
    top_logprobs: Optional[int] = None
    response_format: Optional[dict[str, Any]] = None
    # Declared (not left to `extra="allow"`) so the route can validate it
    # against `stream` and so both transports read one typed field instead of
    # each re-parsing an untyped extra.
    stream_options: Optional[StreamOptions] = None


def _requested_max_output(body: ChatCompletionsRequest) -> int:
    """The caller's intended output cap, preferring the modern spelling.

    `max_tokens` has a non-None default on the request model, so its presence
    says nothing about intent. `max_completion_tokens` only appears when the
    caller actually sent it, so an explicit value there wins.
    """
    explicit = getattr(body, "max_completion_tokens", None)
    if isinstance(explicit, int) and explicit > 0:
        return explicit
    return body.max_tokens or _DEFAULT_MAX_OUTPUT_TOKENS


def _requested_max_output_param(body: ChatCompletionsRequest) -> str:
    """Which field name `_requested_max_output`'s value actually came from --
    for a #395 rejection message to name the parameter the caller sent
    instead of always saying `max_tokens` when they sent the modern
    `max_completion_tokens` spelling instead."""
    explicit = getattr(body, "max_completion_tokens", None)
    return "max_completion_tokens" if isinstance(explicit, int) and explicit > 0 else "max_tokens"


# ---------------------------------------------------------------------------
# Conversion: OpenAI Chat → Bedrock Converse kwargs
# ---------------------------------------------------------------------------

def _shadow_tenant_pref(org_id: str):
    """The tenant's per-tenant shadow_vsr preference (True/False/None) via the
    single shared, cached, rate-limited-fail-open helper (routing.config.
    tenant_shadow_pref). Thin wrapper kept so the call site reads locally."""
    from .routing.config import tenant_shadow_pref

    return tenant_shadow_pref(org_id)


def _part_text(part: dict) -> str:
    text = part.get("text", "")
    if not isinstance(text, str):
        raise ValueError("a content part's `text` must be a string")
    return text


def _function_of(entry: dict) -> dict:
    """The `function` object of a tool, tool call or tool choice."""
    function = entry.get("function", {})
    if not isinstance(function, dict):
        raise ValueError("`function` must be an object")
    return function


def _refuse_non_object_functions(body) -> None:
    """For the transport that is sent the request whole, so that no converter
    looks at it first. A `null` is left to the upstream to judge."""
    calls = [tc for m in body.messages for tc in (m.tool_calls or [])]
    for entry in [*calls, *(body.tools or []), getattr(body, "tool_choice", None)]:
        if isinstance(entry, dict) and entry.get("function") is not None:
            _function_of(entry)


def _forwarded_extra_chars(body) -> int:
    """Model input that only the OpenAI-compatible endpoint is sent: it gets the
    whole request, where Converse gets the converted fields."""
    values = [getattr(body, name, None)
              for name in ("response_format", "functions", "prediction")]
    for m in body.messages:
        values.append(getattr(m, "refusal", None))
        values.append(getattr(m, "function_call", None))
        values.append(getattr(m, "name", None))
        values.append(getattr(m, "reasoning_content", None))
        if isinstance(m.content, list):
            for part in m.content:
                if isinstance(part, dict):
                    values.append(part.get("refusal"))
                    values.append(part.get("file"))
        # A call with no `function` object (a `custom` one) is not counted above.
        values.extend(
            tc for tc in m.tool_calls or []
            if not (isinstance(tc, dict) and isinstance(tc.get("function"), dict))
        )
    return sum(
        _utf8_len(json.dumps(v, ensure_ascii=False)) for v in values if v is not None
    )


def _chat_input_chars(body, *, whole_request: bool = False) -> int:
    """UTF-8 bytes of input text the reservation is sized from, the unit
    `/v1/messages` counts in."""
    char_count = 0
    for m in body.messages:
        if isinstance(m.content, str):
            char_count += _utf8_len(m.content)
        elif m.role == "tool" and m.content is not None:
            char_count += _utf8_len(json.dumps(m.content))  # forwarded as its JSON
        elif isinstance(m.content, list):
            for part in m.content:
                if isinstance(part, dict):
                    text = part.get("text", "")
                    if isinstance(text, str):
                        char_count += _utf8_len(text)
        if m.tool_calls:
            for tc in m.tool_calls:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                if not isinstance(fn, dict):
                    continue  # refused further down, with a 400
                args = fn.get("arguments", "")
                name = fn.get("name", "")
                if isinstance(name, str):
                    char_count += _utf8_len(name)
                char_count += _utf8_len(args if isinstance(args, str) else json.dumps(args))
    if body.tools:
        char_count += sum(
            _utf8_len(json.dumps(t, ensure_ascii=False)) for t in body.tools
        )
    if whole_request:
        char_count += _forwarded_extra_chars(body)
    return char_count


def _convert_chat_messages(
    messages: list[ChatMessage],
) -> tuple[list[dict[str, Any]], Optional[list[dict[str, str]]]]:
    """Convert OpenAI chat messages to Bedrock Converse messages + system."""
    system_texts: list[str] = []
    converse_msgs: list[dict[str, Any]] = []

    for msg in messages:
        if msg.role == "system":
            if isinstance(msg.content, str):
                system_texts.append(msg.content)
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        system_texts.append(_part_text(part))
            continue

        if msg.role == "tool":
            tool_result = {
                "toolResult": {
                    "toolUseId": msg.tool_call_id or "",
                    "content": [{"text": msg.content if isinstance(msg.content, str) else json.dumps(msg.content)}],
                }
            }
            if converse_msgs and converse_msgs[-1]["role"] == "user":
                converse_msgs[-1]["content"].append(tool_result)
            else:
                converse_msgs.append({"role": "user", "content": [tool_result]})
            continue

        role = "assistant" if msg.role == "assistant" else "user"
        content_blocks: list[dict[str, Any]] = []

        if msg.content is not None:
            if isinstance(msg.content, str):
                if msg.content:
                    content_blocks.append({"text": msg.content})
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            content_blocks.append({"text": _part_text(part)})
                        elif part.get("type") == "image_url":
                            raise ValueError("image_url content parts are not supported; use the Anthropic /v1/messages endpoint with base64 images")

        if msg.tool_calls:
            for tc in msg.tool_calls:
                fn = _function_of(tc)
                args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(args) if isinstance(args, str) else args
                except (json.JSONDecodeError, TypeError):
                    parsed_args = {}
                content_blocks.append({
                    "toolUse": {
                        "toolUseId": tc.get("id", ""),
                        "name": fn.get("name", ""),
                        "input": parsed_args,
                    }
                })

        if content_blocks:
            converse_msgs.append({"role": role, "content": content_blocks})
        elif role == "assistant":
            converse_msgs.append({"role": "assistant", "content": [{"text": ""}]})

    system = [{"text": "\n".join(system_texts)}] if system_texts else None
    return converse_msgs, system


def _convert_chat_tools(tools: Optional[list[dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """Convert OpenAI tools array to Bedrock toolConfig."""
    if not tools:
        return None
    converse_tools = []
    for t in tools:
        if t.get("type") != "function":
            continue
        fn = _function_of(t)
        converse_tools.append({
            "toolSpec": {
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "inputSchema": {"json": fn.get("parameters", {})},
            }
        })
    if not converse_tools:
        return None
    return {"tools": converse_tools}


def _build_chat_bedrock_kwargs(
    body: ChatCompletionsRequest, model_id: str
) -> dict[str, Any]:
    """Build Bedrock Converse kwargs from an OpenAI Chat Completions request."""
    messages, system = _convert_chat_messages(body.messages)

    inference_config: dict[str, Any] = {"maxTokens": _requested_max_output(body)}
    if body.temperature is not None:
        inference_config["temperature"] = min(body.temperature, 1.0)
    if body.top_p is not None:
        inference_config["topP"] = body.top_p
    if body.stop:
        inference_config["stopSequences"] = body.stop[:4]

    kwargs: dict[str, Any] = {
        "modelId": model_id,
        "messages": messages,
        "inferenceConfig": inference_config,
    }
    if system:
        kwargs["system"] = system

    tool_config = _convert_chat_tools(body.tools)
    if tool_config:
        tc = body.tool_choice
        if tc is not None:
            if tc == "required" or (isinstance(tc, dict) and tc.get("type") == "required"):
                tool_config["toolChoice"] = {"any": {}}
            elif isinstance(tc, dict) and tc.get("type") == "function":
                tool_config["toolChoice"] = {"tool": {"name": _function_of(tc).get("name", "")}}
            else:
                tool_config["toolChoice"] = {"auto": {}}
        kwargs["toolConfig"] = tool_config

    # additionalModelRequestFields (thinking / top_k / anthropic_beta): the
    # ONLY Converse channel these travel on. Added here, inside the function
    # that builds the payload the hard-ceiling survey (below, in
    # `chat_completions`) reads, so the field is in `kwargs` before that
    # survey and before the reserve — mirrors `mvp.anthropic.
    # _build_bedrock_kwargs`'s identical placement, and the same shared
    # allowlist (`_converse_types.additional_model_request_fields`) is used
    # so the two Converse-shaped routes cannot drift on which fields this
    # channel carries. None of the three is a DECLARED field on
    # `ChatCompletionsRequest` — they arrive as extras (`extra="allow"`
    # above) and are reachable the same way regardless.
    amrf = _additional_model_request_fields(body)
    if amrf:
        kwargs["additionalModelRequestFields"] = amrf

    return kwargs


# ---------------------------------------------------------------------------
# Response rendering
# ---------------------------------------------------------------------------

_STOP_MAP = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "content_filtered": "content_filter",
}


def _map_finish_reason(bedrock_reason: Optional[str]) -> str:
    return _STOP_MAP.get(bedrock_reason or "end_turn", "stop")


def _render_converse_usage_block(usage: Any) -> dict[str, Any]:
    """The OpenAI Chat Completions `usage` object for one settled Converse
    call (`usage` is a `_converse_types.Usage`), shared by the streaming
    terminal chunk and the non-streaming response.

    `prompt_tokens`/`completion_tokens` keep today's meaning (uncached input /
    output) and `total_tokens` keeps today's formula, `prompt_tokens +
    completion_tokens` — it EXCLUDES the cache legs, which is why the two
    cache fields are reported separately rather than folded in. NOTE this
    diverges from the official OpenAI meaning, where `prompt_tokens_details
    .cached_tokens` is a SUBSET of `prompt_tokens`, not additive — changing
    that would change a number every existing client of this endpoint already
    reads for cost math, which is out of scope for this interop-shape fix
    (left as a documented divergence, not silently matched).

    The two cache legs are nested under `prompt_tokens_details` —
    `{"cached_tokens": ..., "cache_write_tokens": ...}` — the SAME shape
    `mvp._openai_transport.extract_cache_usage` already reads off a GPT-family
    response's native Chat Completions usage block (see that function's own
    docstring: "`prompt_tokens_details.cached_tokens` on the Chat spelling"),
    so a caller does not need a second parser depending on whether the
    request was served by a GPT or a Claude model. Before this fix the two
    legs were top-level, Anthropic-shaped keys (`cache_read_input_tokens` /
    `cache_creation_input_tokens`) that do not exist in the OpenAI Chat
    Completions `usage` schema at all. vLLM Semantic Router 0.4.0 decodes an
    upstream response strictly and rejects an unknown field outright
    (measured: `field "usage": unknown field "cache_read_input_tokens"`,
    surfaced to its own caller as a 502 "The selected model returned an
    invalid response") — so every Claude-family call routed through it over
    this endpoint failed, while a GPT-family call (whose usage block already
    matched this nesting) passed. A client that was reading the old top-level
    keys off THIS endpoint (not `/v1/messages`, which is unaffected and keeps
    its native Anthropic shape) must move to `usage.prompt_tokens_details
    .cached_tokens` / `.cache_write_tokens`.

    A cache leg is present iff the provider reported it, and is OMITTED, never
    `0`, when it did not — including the whole `prompt_tokens_details` key
    when NEITHER leg was reported: on `origin/main` this block had no cache
    keys at all, so the measured defect (a call billed 3,538 tokens reporting
    `total_tokens: 14`) had no field to misreport in the first place. Reporting
    a `0` here would look like a fix while quietly reintroducing the same
    "plausible-looking wrong value" shape C8.1 closes for the input/output
    legs — a zero here is exactly as indistinguishable from a real zero as an
    absent-usage zero was from a measured one.
    """
    out: dict[str, Any] = {
        "prompt_tokens": usage.input,
        "completion_tokens": usage.output,
        "total_tokens": usage.input + usage.output,
    }
    details: dict[str, Any] = {}
    if usage.cache_read is not None:
        details["cached_tokens"] = usage.cache_read
    if usage.cache_write is not None:
        details["cache_write_tokens"] = usage.cache_write
    if details:
        out["prompt_tokens_details"] = details
    return out


#: The `format` OpenRouter-style `reasoning_details` entries carry for a Claude
#: reasoning block, so a client replaying them knows whose signature it holds.
REASONING_DETAIL_FORMAT = "anthropic-claude-v1"


def _render_reasoning(legs: dict[str, Any]) -> dict[str, Any]:
    """The message (or stream-delta) fields for a flat leg dict in the
    `_converse_core.REASONING_LEGS` vocabulary (`text`/`signature`/
    `redactedContent`).

    Two fields, because the two conventions OpenAI-compatible clients read
    split the legs this way: `reasoning_content` is a STRING (the thinking
    text, as vLLM and DeepSeek emit it), and `reasoning_details` is the
    OpenRouter list that carries what a string cannot -- the signature and
    redacted content -- as `reasoning.text` / `reasoning.encrypted` entries
    with a `format`. This route used to emit `reasoning_content` as an object
    of legs, which no such client reads, and which a strict decoder (vLLM
    Semantic Router) refuses outright: `cannot unmarshal object into ...
    reasoning_content of type string`, surfaced to its caller as a 502.

    Only legs actually present are emitted -- an absent leg is omitted, not a
    `null` placeholder, matching the "absence is not zero" rule this route
    applies everywhere else. The SAME rendering serves the streaming
    per-delta chunk and the non-streaming aggregated message, so the two
    transports cannot drift on what a leg is called.
    """
    out: dict[str, Any] = {}
    details: list[dict[str, Any]] = []
    if legs.get("text"):
        out["reasoning_content"] = legs["text"]
    if legs.get("text") or legs.get("signature"):
        entry: dict[str, Any] = {"type": "reasoning.text", "format": REASONING_DETAIL_FORMAT, "index": 0}
        if legs.get("text"):
            entry["text"] = legs["text"]
        if legs.get("signature"):
            entry["signature"] = legs["signature"]
        details.append(entry)
    if legs.get("redactedContent"):
        details.append({"type": "reasoning.encrypted", "format": REASONING_DETAIL_FORMAT,
                        "index": len(details), "data": legs["redactedContent"]})
    if details:
        out["reasoning_details"] = details
    return out


def _warn_answerless_billed(
    *,
    model_id: str,
    request_id: Optional[str],
    stop_reason: Optional[str],
    output_tokens: Optional[int],
    saw_nonempty_text: bool,
    saw_tool_use: bool,
    block_types: frozenset[str],
    reasoning_text_present: bool,
) -> None:
    """Emit `answerless_billed_reply` once, iff `_converse_core.
    answerless_billed` says so, shared by both transports.

    `answerless_billed` is called here and ONLY here for this route — never
    re-derived at either call site below — because the filed defect is three
    verified consequences of computing this predicate twice: it warned on
    every tool-use-only (agentic) turn; the two transports disagreed on what
    "text was seen" means (the non-streaming path appends an empty text
    block to its parts list, which is truthy, while the streaming path drops
    an empty delta, which is falsy, for the identical reply); and it fired
    when nothing was billed at all. One call site removes all three ways for
    the two transports to drift on the next provider shape.

    The condition is DELIBERATELY a catch-all, not a diagnosis of one
    provider shape: reading every instance of "billed output, no answer" as
    the SAME known cause is exactly how the next distinct cause gets
    silently merged into this one and misdiagnosed. Two shapes are already
    known to produce this symptom independently — an empty
    `reasoningText.text` with a bare `signature` present, and, measured on
    real Bedrock, a `budget_tokens=4096` thinking config paired with
    `maxTokens=4097`, which yields `stopReason=max_tokens`, 4,097 billed
    output tokens, 7,159 characters of reasoning, and zero characters of
    answer.

    Every field below is passed as a STRUCTURED structlog key, never
    interpolated into the message string: a value folded into the message
    string is invisible to `core/logging.mask_sensitive_data`'s scrub — the
    exact defect C12.6 exists to close for the audit writer elsewhere in
    this change. This warning must not reintroduce that same shape one file
    over.
    """
    if not _converse_core.answerless_billed(
        output_tokens=output_tokens,
        saw_nonempty_text=saw_nonempty_text,
        saw_tool_use=saw_tool_use,
        block_types=block_types,
    ):
        return
    logger.warning(
        "answerless_billed_reply",
        model_id=model_id,
        request_id=request_id,
        stop_reason=stop_reason,
        output_tokens=output_tokens,
        saw_reasoning_text=reasoning_text_present,
        block_types=sorted(block_types),
    )


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

@router.post("/v1/chat/completions")
def chat_completions(
    body: ChatCompletionsRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_permission("messages:send")),
    ctx: RequestContext = Depends(get_request_context),
):
    # P0-12: echo the correlation ids so a client can stitch calls into a run.
    corr = _corr_headers(ctx)
    response.headers.update(corr)

    # P0-15: optional VSR hard pin (see anthropic.messages). Absent -> unchanged.
    model_pin = extract_model_pin(request)

    # Reject unsupported parameters explicitly (no silent drops)
    if body.n is not None and body.n > 1:
        raise HTTPException(status_code=400, detail={"error": {"message": "n > 1 is not supported", "type": "invalid_request_error", "code": "unsupported_parameter"}})
    if body.logprobs:
        raise HTTPException(status_code=400, detail={"error": {"message": "logprobs is not supported", "type": "invalid_request_error", "code": "unsupported_parameter"}})
    if body.stream_options is not None and not body.stream:
        # `stream_options` only means anything on a streamed request; accepting
        # it silently on a non-streamed one would tell the caller its usage
        # preference was honoured when there is no stream to carry it on.
        raise HTTPException(status_code=400, detail={"error": {"message": "stream_options requires stream=true", "type": "invalid_request_error", "code": "unsupported_parameter"}})
    # Resolve against the WHOLE registry (not the Claude-only legacy resolver) and
    # keep the entry: its `wire_protocol` picks the upstream transport below and
    # its `bedrock_region` binds the Converse client, so a us-west-2 model is never
    # invoked against the Claude family's us-east-1.
    try:
        entry = resolve_model(body.model)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"error": {"message": str(e), "type": "invalid_request_error", "code": "invalid_model"}})
    # `resolve_model` resolves the WHOLE registry, including entries this route
    # cannot serve at all: a virtual semantic-router pool entry is a
    # candidate-chain placeholder that must never be a charge-of-record
    # model. The old Claude-only resolver excluded it by accident; now it is
    # explicit.
    #
    # A `served_by="vllm"` entry IS servable here (see the dispatch branches
    # below, next to `deployment_client().converse(...)` and
    # `client.converse_stream(...)`) -- but only on the `messages` wire
    # protocol: `serving/vllm.py`'s `_converse_to_openai` expects a Converse-
    # shaped kwargs dict, which only the `messages` branch below builds. A
    # `responses` entry forks into `_openai_chat_completion` further down,
    # which speaks Bedrock's own OpenAI-Responses surface directly and has no
    # self-hosted equivalent; a `served_by="vllm", wire_protocol="responses"`
    # combination (not one any shipped entry uses) stays unservable here for
    # that reason, not because of `served_by` alone.
    _entry_served_by = getattr(entry, "served_by", "bedrock")
    if (
        _entry_served_by not in ("bedrock", "vllm")
        or (_entry_served_by == "vllm" and entry.wire_protocol != "messages")
        or getattr(entry, "virtual", False)
    ):
        if _entry_served_by == "vllm" and entry.wire_protocol != "messages":
            _msg = (
                f"model '{body.model}' is not servable by this route: self-hosted "
                f"models require wire_protocol=\"messages\" here"
            )
        else:
            _msg = f"model '{body.model}' is not servable by this route"
        raise HTTPException(status_code=400, detail={"error": {"message": _msg, "type": "invalid_request_error", "code": "invalid_model"}})
    if entry.wire_protocol not in ("messages", "responses"):
        # Fail fast rather than defaulting to a transport: a new wire_protocol that
        # silently fell through to one of these two would be misrouted.
        raise HTTPException(status_code=500, detail={"error": {"message": f"unsupported transport for model '{body.model}'", "type": "api_error"}})
    model_id = entry.bedrock_model_id

    # #395/#397: this USED to be one check here, against the NAMED model,
    # shared by both wire protocols before any reservation. #397 found the
    # real cost of running it here for `messages`: a cascade (P0-11) can
    # reroute to a model with a HIGHER ceiling than the one the caller named,
    # and a check run before the cascade ever gets that chance rejects a
    # request the model it ends up on would have served fine — see
    # `mvp.anthropic.messages`'s identical comment at its own former early
    # check for the full reasoning. For `messages`, this is now checked
    # exactly once, against the FINAL, cascade-resolved model, further down
    # next to the #387 thinking-type check — the cascade itself is also now
    # capability-aware (`required_max_output_tokens` on
    # `reserve_credit_for_model`, below), so it already prefers a candidate
    # whose own confirmed ceiling covers this request.
    #
    # The `responses` branch keeps this exact check, unchanged: it forks to
    # `_openai_chat_completion` before any hold exists and has no post-cascade
    # checkpoint of its own (see `mvp.anthropic`'s module for why `responses`
    # has no confirmed ceiling to make this live today), so removing its ONLY
    # ceiling check here would leave that branch with none at all — the #397
    # reroute problem does not apply to a branch whose every entry currently
    # shares the identical unconfirmed fallback ceiling.
    _requested_out = _requested_max_output(body)
    if entry.wire_protocol == "responses":
        _named_ceiling, _named_message = max_output_tokens_rejection(
            entry, _requested_out, model_id, param=_requested_max_output_param(body),
        )
        if _requested_out > _named_ceiling:
            raise HTTPException(status_code=400, detail={"error": {
                "message": _named_message,
                "type": "invalid_request_error",
                "code": "max_tokens_exceeds_model_limit",
            }})

    char_count = _chat_input_chars(
        body, whole_request=entry.wire_protocol != "messages"
    )
    input_est = max(char_count // 3, 0)
    # `max_tokens` defaults to 4096, so it is ALWAYS set; a caller using the modern
    # OpenAI spelling sends `max_completion_tokens`, which arrives as an extra
    # (the request model allows extras). Taking the default over an explicit
    # caller value would both truncate the response and under-reserve the hold.
    # Reused from the #395 ceiling check above (`_requested_out`) rather than
    # calling `_requested_max_output` a second time — it is a pure function of
    # `body`, which has not changed, so a second call could only ever agree.
    max_out = _requested_out
    reservation = max(max_out + input_est, 1024)

    # Build the Bedrock kwargs BEFORE the reserve. `_build_chat_bedrock_kwargs`
    # is pure, and it is the single place that rejects unsupported content
    # (image_url, etc.). Doing it pre-reserve turns every conversion error into
    # a clean 400 request error instead of a post-reserve 502, avoids a needless
    # hold, and removes the twin-validation drift hazard (no separate pre-check
    # that can diverge from the converter). The same kwargs are reused by both
    # the streaming and non-streaming paths below.
    # Only the Converse transport needs Bedrock kwargs. The the OpenAI-compatible endpoint transport
    # forwards the client's OpenAI body verbatim, so building (and its content
    # restrictions) would be dead work that also wrongly rejects payloads the OpenAI-compatible endpoint
    # accepts natively.
    kwargs: dict[str, Any] = {}
    openai_payload: Optional[dict] = None
    injected_usage = False
    # #347: as on the Responses route. The Converse conversion below forwards
    # only text and function tools, so this is the forwarded body's check.
    if getattr(user, "key_budget_ids", None) and entry.wire_protocol != "messages":
        unsized = _unsized_chat_context(body.model_dump(exclude_none=True))
        if unsized:
            raise HTTPException(status_code=400, detail={"error": {
                "message": f"a capped key cannot use {unsized}; send all input in the request",
                "type": "invalid_request_error"}})
    if entry.wire_protocol == "messages":
        # Converse has no equivalent for these two, so they are rejected here
        # rather than route-wide: the OpenAI-compatible endpoint serves both natively and rejecting them
        # for every transport would deny structured output to the models that
        # support it.
        if body.top_logprobs is not None:
            raise HTTPException(status_code=400, detail={"error": {"message": "top_logprobs is not supported", "type": "invalid_request_error", "code": "unsupported_parameter"}})
        if body.response_format is not None:
            raise HTTPException(status_code=400, detail={"error": {"message": "response_format is not supported", "type": "invalid_request_error", "code": "unsupported_parameter"}})
        try:
            kwargs = _build_chat_bedrock_kwargs(body, model_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"error": {"message": str(e), "type": "invalid_request_error", "code": "unsupported_content"}})
    else:
        # docs/design/hard-ceiling.md section 3a: the the OpenAI-compatible endpoint transport's canonical
        # payload, built ONCE here (pre-reserve) rather than inside
        # `_openai_chat_completion` — same reasoning as the Converse `kwargs`
        # above: one payload, surveyed and then sent, not two independently
        # built copies.
        try:
            _refuse_non_object_functions(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail={"error": {"message": str(e), "type": "invalid_request_error", "code": "unsupported_content"}})
        openai_payload, injected_usage = _build_openai_chat_payload(
            body, entry, getattr(user, "org_id", None), user_id=getattr(user, "user_id", None),
            asserted_task_tag=_asserted_task_tag(ctx))

    # Hard-ceiling reservation bound (docs/design/hard-ceiling.md section 0/7b):
    # survey whichever canonical payload this request will actually send —
    # Converse `kwargs` or the the OpenAI-compatible endpoint `payload` — but ONLY when enforcement
    # might use it (`dollar_pool_bound_should_compute`); see `mvp.anthropic`'s
    # identical gate for why paying for this survey is real per-request work
    # with no purpose for a tenant whose bound can never gate admission.
    # `_bound_state` is computed ONCE (mirroring `mvp.anthropic`) and reused
    # for both the refusal check and `shadow_mode` below, so the two can never
    # disagree about which of `measured`/`shadow`/`enforced` this request is
    # in — see `mvp.reservation_bound.dollar_pool_bound_state`.
    _survey = _boundability = None
    _payload_hash: Optional[str] = None
    _bound_state: Optional[str] = None
    if dollar_pool_bound_should_compute(user.org_id):
        if entry.wire_protocol == "messages":
            _survey, _payload_bytes, _payload_hash = survey_and_hash_converse_kwargs(kwargs)
        else:
            _survey, _payload_bytes, _payload_hash = survey_and_hash_openai_chat_payload(
                openai_payload or {}
            )
        _boundability = assess_boundability(_survey)
        _bound_state = dollar_pool_bound_state(user.org_id)
        if _boundability.refused and _bound_state == "enforced":
            raise HTTPException(
                status_code=400,
                detail={"error": {
                    "message": (
                        "One or more images in this request could not be sized "
                        "from their header (unsupported/malformed format, a "
                        "remote reference, or a data URI this gateway cannot "
                        "decode); the request cannot be admitted under a "
                        "budget-safe reservation."
                    ),
                    "type": "invalid_request_error",
                    "code": _boundability.refusal_reason,
                }},
            )

    # Shadow VSR (litellm wedge): this endpoint has no external-VSR consult, so the
    # local rule judge is the only advisory. Dark by default + fail-open +
    # advisory-only: it never sets a pin (no vsr_hard_model) and emits no response
    # header; it only attaches a shadow-advised block to the decision record so the
    # offline savings certificate can show the POTENTIAL saving. Never on money path.
    # Suppressed when a pin decides routing (a deliberate pin is not a downgrade
    # candidate); shadow_enabled() checked FIRST so a dark deploy extracts no
    # features on the hot path (Fable review-2 (d)/(e)).
    _shadow_vsr = None
    if model_pin is None:
        try:
            from .vsr import shadow as _shadow
            # cheap env-only force-off before the per-tenant config read so a
            # fleet-wide dark deploy pays no lookup (Fable per-tenant review Low).
            _tenant_shadow = (None if _shadow.shadow_globally_forced_off()
                              else _shadow_tenant_pref(user.org_id))
            if _shadow.shadow_enabled(_tenant_shadow):
                _shadow_vsr = _shadow.shadow_vsr_decision(
                    requested_model=body.model,
                    tenant_shadow=_tenant_shadow,
                    features=_shadow.extract_features_openai(
                        approx_input_tokens=input_est,
                        tools=getattr(body, "tools", None), messages=body.messages),
                )
        except Exception:  # noqa: BLE001 — advisory + fail-open; never break a request.
            _shadow_vsr = None

    # Phase timing for this request. See `_timing`: the load balancer can see that
    # a request was slow but not which part of it waited, and that is the only
    # question worth asking when CPU is idle and every dependency is fast.
    timing = RequestTiming()

    with _timed_phase(timing, "reserve"):
        tenants_repo = reserve_credit_for_model(
            user, reservation,
            model_name=body.model,
            input_tokens_est=input_est,
            max_output_tokens=max_out,
            wire_protocol=entry.wire_protocol,
            vsr_hard_model=model_pin,
            # L5-d: per-run billing attribution.
            workflow_run_id=ctx.workflow_run_id if ctx else None,
            group_id=ctx.group_id if ctx else None,
            request_id=ctx.request_id if ctx else None,
            task_tag=ctx.task_tag if ctx else None,
            task_tag_source=ctx.task_tag_source if ctx else None,
            vsr_decision=_shadow_vsr,
            # Hard-ceiling reservation bound: this route has no reasoning-
            # effort concept (unlike openai_responses.py), so effort_multiplier
            # is omitted and defaults to 1 — the contract's own rule for "a
            # route with no notion of it".
            # The SERIALISED payload length, not `survey.text_bytes`. The survey's
            # text count covers only the request's content strings, and the provider
            # bills for the chat template it wraps around them — a two-character
            # message surveyed 2 bytes and settled 8 input tokens, above its own
            # bound. `envelope_bytes` explains the measurement; passing the wrong
            # element of the survey tuple is what made the fix invisible the first
            # time.
            input_bytes=_payload_bytes if _survey is not None else None,
            payload_hash=_payload_hash,
            extra_input_tokens=_boundability.extra_input_tokens if _boundability is not None else 0,
            # `shadow` (section 9b): reserve the legacy estimate, not the
            # bound — see the note above `_bound_state`.
            shadow_mode=(_bound_state == "shadow"),
            # #397: steer the P0-11 cascade towards a candidate that can serve
            # THIS request — see `mvp.anthropic.messages`'s identical call for
            # why. `None` for a `responses` request: that branch has no
            # post-cascade checkpoint for the filter to be a backstop for (see
            # the comment above this function's own early-check removal), and
            # no entry on that protocol has a confirmed ceiling to filter on
            # today either way.
            required_max_output_tokens=(max_out if entry.wire_protocol == "messages" else None),
            # The no-chain fast-fail's own rejection message must name the
            # parameter the caller actually sent (`max_tokens` or
            # `max_completion_tokens`), the same way the POST-cascade check
            # below already does via this same helper — otherwise a caller
            # who only ever used the modern spelling would be told about a
            # field they never set.
            required_max_output_param=_requested_max_output_param(body),
            required_thinking_type=(
                body.thinking.get("type")
                if entry.wire_protocol == "messages" and isinstance(getattr(body, "thinking", None), dict)
                else None
            ),
        )

    # The reservation may have cascaded to a fallback model (P0-11). Re-point
    # both the invoke target and the pre-built kwargs at the model actually
    # priced/quota-charged so the Bedrock call agrees with the pool + quota.
    # The cascade only selects registry-resolvable `messages`-protocol models,
    # so a cross-protocol / typo'd chain entry can never win here.
    # The the OpenAI-compatible endpoint transport forks here, AFTER the reservation, so it inherits the
    # identical reserve/settle/refund accounting as the Converse path — and, like
    # the Converse path, it must invoke whatever the reservation actually selected.
    # `reserve_credit_for_model` cascades and honours a hard pin WITHIN a protocol,
    # so a `responses` request whose quota cascaded to another the OpenAI-compatible endpoint model would
    # otherwise charge one model and invoke another.
    if entry.wire_protocol == "responses":
        selected_id = _selected_bedrock_model(tenants_repo, entry.bedrock_model_id)
        if selected_id != entry.bedrock_model_id:
            try:
                selected_entry = resolve_model(selected_id)
            except ValueError:
                selected_entry = None
            # Only follow a selection that is still the OpenAI-compatible endpoint-served: a cross-protocol
            # selection cannot be invoked here, and invoking the originally
            # validated model is safer than guessing a transport.
            if selected_entry is not None and selected_entry.wire_protocol == "responses":
                entry = selected_entry
        # Content bytes never depend on which model was selected — only this
        # one field does (same reasoning as `kwargs["modelId"]` below) — so
        # the already-built, already-surveyed `openai_payload` is re-stamped
        # and reused rather than rebuilt.
        assert openai_payload is not None
        openai_payload["model"] = entry.bedrock_model_id
        return _openai_chat_completion(
            body=body, entry=entry, user=user, tenants_repo=tenants_repo,
            reservation=reservation, corr=corr,
            payload=openai_payload, injected_usage=injected_usage,
            request_id=ctx.request_id if ctx else None,
            asserted_task_tag=_asserted_task_tag(ctx),
            timing=timing,
        )

    selected_id = _selected_bedrock_model(tenants_repo, model_id)
    # Kept only so the #395 re-check below can name the reroute in its
    # rejection message when one actually happened; `None` means it did not.
    _cascaded_from_model_id = model_id if selected_id != model_id else None
    if selected_id != model_id:
        model_id = selected_id
        kwargs["modelId"] = model_id
        # Re-resolve so the Bedrock client follows the model the cascade actually
        # chose. Before this route served non-Claude Converse models every entry
        # shared us-east-1 and `entry` could safely go stale; now a cascade across
        # entries would otherwise invoke a us-west-2 model on a us-east-1 client.
        try:
            entry = resolve_model(selected_id)
        except ValueError:
            # An unresolvable selection means the cascade produced something the
            # registry does not know. Keep the entry we validated up front rather
            # than invoking against a guessed region.
            pass

    # The hold is opened HERE — before the #387 check below, not after it as
    # originally written — because the reserve above already committed a real
    # reservation against `tenants_repo`. A check that raises without ever
    # touching `hold` would leak that reservation until the reaper runs (see
    # `mvp.anthropic.messages`'s identical comment on its own `hold`).
    # Constructing a `Hold` has no side effect by itself — only a `claim_*`
    # call does — so opening it early costs nothing, and both outcomes below
    # can use the same object: `claim_not_submitted()` if rejected, or reuse
    # by the non-streaming invoke further down if accepted. The streaming
    # branch (`_stream_chat`) builds its own independent hold from the same
    # `tenants_repo`/`reservation`/`model_id` when the request is ACCEPTED, so
    # this one is simply never claimed in that case.
    hold = _open_hold(
        user=user, tenants_repo=tenants_repo, reservation=reservation,
        model_id=model_id, request_id=ctx.request_id if ctx else None,
        route="chat_completions", asserted_task_tag=_asserted_task_tag(ctx),
    )

    # #387 / #395 share this re-resolve — see `mvp.anthropic.messages`'s
    # identical comment for why both checks below must run against the
    # FINAL, cascade-resolved `model_id`, not the originally named model.
    #
    # Re-resolved from `model_id` (not reused from `entry`) ON PURPOSE: when
    # the cascade re-resolve just above (`resolve_model(selected_id)`) hits its
    # own `except ValueError: pass`, `entry` is deliberately left pointing at
    # the ORIGINALLY-validated model while `model_id` has already moved on to
    # `selected_id` — the comment on that `except` says invoking the original
    # entry is "safer than guessing a transport" for the Bedrock CLIENT choice,
    # but `entry.thinking_types`/`max_output_tokens` in that state describe a
    # model Bedrock is NOT about to be asked to serve. Checking it there would
    # pair the wrong model's facts with `model_id` in both the accept/reject
    # decision and the error message. A second, independent `resolve_model`
    # call — identical in shape to `mvp.anthropic.messages`'s own re-resolve,
    # and to the same failure mode every other post-cascade re-resolve in this
    # file treats the same way: skip the check rather than fail a request
    # Bedrock itself might still accept.
    try:
        _capability_entry = resolve_model(model_id)
    except ValueError:
        _capability_entry = None

    # #395/#397: the ONLY `max_tokens`-vs-ceiling check for a `messages`
    # request on this route (see the removed early check's own comment,
    # above, for why there is no longer a second one against the named
    # model) — same reasoning as `mvp.anthropic.messages`'s identical check.
    # `reserve_credit_for_model`'s `required_max_output_tokens` already
    # steered the cascade away from a candidate that cannot serve this value
    # when a servable one existed, so reaching a rejection here means every
    # admissible candidate's own confirmed ceiling is below `_requested_out` —
    # a fact about the request, not a routing accident. `_cascaded_from_
    # model_id` lets the message below name the reroute when one actually
    # happened.
    #
    # Called UNCONDITIONALLY on `_capability_entry`, including when it is
    # `None` — see `mvp.anthropic.messages`'s identical comment at its own
    # sibling check for why: `max_output_tokens_rejection(None, ...)` already
    # falls back to the UNCONFIRMED ceiling rather than skipping, and skipping
    # here (the removed early check's `if entry is not None` guard used to
    # make this harmless) would now silently fail OPEN to the much larger
    # Pydantic absolute guard instead, on the ONLY ceiling check this route
    # has left for a `messages` request.
    _final_ceiling, _final_message = max_output_tokens_rejection(
        _capability_entry, _requested_out, model_id, param=_requested_max_output_param(body),
    )
    if _requested_out > _final_ceiling:
        if _cascaded_from_model_id is not None:
            _final_message += (
                f" (This request was rerouted from '{_cascaded_from_model_id}' "
                f"to '{model_id}' before this check ran, so this limit is "
                f"'{model_id}'s, not the model you named.)"
            )
        # Nothing left this process — the provider was never called — so
        # the reservation is returned, not settled as a zero-cost call.
        # See the comment on `hold` above.
        _run_ending(hold.claim_not_submitted())
        raise HTTPException(status_code=400, detail={"error": {
            "message": _final_message,
            "type": "invalid_request_error",
            "code": "max_tokens_exceeds_model_limit",
        }})

    # #387: same check as `mvp.anthropic.messages` (see its own comment) — a
    # `thinking.type` this model's registry entry declares it does not accept
    # must 400 here, before `StreamingResponse` below ever gets constructed,
    # not as a mid-stream SSE `error` event.
    _thinking = getattr(body, "thinking", None)
    if _thinking is not None:
        if _capability_entry is not None:
            _bad_type = _rejected_thinking_type(_capability_entry.thinking_types, _thinking)
            if _bad_type is not None:
                # Nothing left this process — the provider was never called —
                # so the reservation is returned, not settled as a zero-cost
                # call. See the comment on `hold` above.
                _run_ending(hold.claim_not_submitted())
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": {
                            "message": (
                                f"{model_id} does not support thinking.type="
                                f"{_bad_type!r}; this model accepts "
                                f"{sorted(_capability_entry.thinking_types)}."
                            ),
                            "type": "invalid_request_error",
                            "code": "unsupported_parameter",
                        }
                    },
                )

    # Hybrid serving (P0): a served_by="vllm" entry has no route through
    # `deployment_client().converse()`/`.converse_stream()` at all -- see
    # `mvp.anthropic.messages`'s identical check for why this is checked HERE
    # (bypasses the chain/catalog entirely, so the flag/allowlist must be
    # re-checked) rather than relying on `_build_catalog` the way the
    # ROUTED (InfraRouter) paths can. Checked against `_capability_entry`
    # (the FINAL, cascade-resolved model), not the possibly-stale `entry`
    # resolved before the cascade, for the same reason #395/#387 above use it.
    _is_vllm = _capability_entry is not None and _capability_entry.served_by == "vllm"
    if _is_vllm:
        from .serving import vllm as _vllm

        if not _vllm.endpoint_is_servable(_capability_entry.endpoint_key):
            _run_ending(hold.claim_not_submitted())
            raise HTTPException(status_code=400, detail={"error": {
                "message": f"model '{model_id}' is not currently servable",
                "type": "invalid_request_error",
                "code": "invalid_model",
            }})

    if body.stream:
        return StreamingResponse(
            keep_alive(
                _stream_chat(body, model_id, user, tenants_repo, reservation, kwargs,
                             entry=_capability_entry,
                             request_id=ctx.request_id if ctx else None,
                             asserted_task_tag=_asserted_task_tag(ctx),
                             timing=timing),
                OPENAI_CHAT,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **corr,
            },
        )

    # Non-streaming path. `hold` was already opened above, before the #387
    # check, so it is reused here rather than reconstructed.
    # The marker that lets an abandoned call be found in the provider's own
    # invocation log. Bedrock does not tokenise it, so it cannot move the token
    # bound the payload was priced against — see `Hold.request_metadata`.
    _attempt_md = hold.request_metadata()
    if _attempt_md:
        kwargs["requestMetadata"] = _attempt_md
    try:
        with _timed_phase(timing, "upstream"):
            # About to reach the provider transport: from here a failure may have
            # been billed, before here it cannot have been. See
            # `Hold.provider_call_starting`.
            hold.provider_call_starting()
            if _is_vllm:
                from .routing.types import Target as _Target

                target = _Target(model_id=model_id, region="self-hosted", served_by="vllm",
                                  endpoint_key=_capability_entry.endpoint_key)
                resp = _vllm.vllm_invoke_blocking(target, kwargs)
            else:
                resp = deployment_client().converse(**kwargs)
    except Exception as e:
        _run_ending(hold.claim_unobserved(exc=e))
        from core.error_handler import sanitize_exception_message
        # `bedrock_error_code` rather than `except ClientError`: this route has
        # always caught bare `Exception` here, because a `ReadTimeoutError` is
        # not a `ClientError`. It DOES carry a `.response` attribute (`None`,
        # not missing), so a plain `getattr(e, "response", {}).get(...)` would
        # call `.get` on `None` and crash inside this `except` block instead of
        # returning the intended 502 -- `bedrock_error_code` checks the shape
        # at every step rather than assuming it.
        #
        # `VllmClientError` is split out first, same reasoning as `mvp.
        # anthropic.messages`'s identical branch: it means the self-hosted
        # endpoint rejected the REQUEST (a 4xx it returned), not that the
        # transport failed, and `bedrock_error_code` returning `None` for it
        # must not fall into the generic "every other non-ClientError
        # exception here is a 502" path below.
        if _is_vllm and isinstance(e, _vllm.VllmClientError):
            status, message = 400, sanitize_exception_message(str(e))
        else:
            status, message = bedrock_client_error_status_and_message(
                error_code=bedrock_error_code(e),
                sanitized_message=sanitize_exception_message(str(e)),
                forwarded_fields=tuple(sorted((kwargs.get("additionalModelRequestFields") or {}).keys())),
            )
        # "invalid_request_error" when the REQUEST was the problem (400): the
        # existing "api_error"/"upstream_error" labels both say "it broke
        # upstream", which is false for a request Bedrock rejected outright and
        # would mislabel exactly the class of error this status split exists to
        # distinguish from a real upstream/transport failure.
        error_type = "invalid_request_error" if status == 400 else "api_error"
        timing.emit(route="chat_completions", transport="converse", model=body.model,
                    outcome="invalid_request" if status == 400 else "upstream_error")
        raise HTTPException(status_code=status, detail={"error": {"message": message, "type": error_type}})

    usage_event = _converse_core.usage_from_bedrock(resp.get("usage"))
    if usage_event is None:
        # The provider responded (we have a 200 and a `resp` dict), but its
        # usage block is absent/empty/malformed: settling this as a zero would
        # be exactly the C8.1 defect (a billed call recorded as free and
        # fully observed). This is the same "reached the model, cannot read
        # what it billed" case `_openai_chat_completion`'s malformed-JSON
        # branch already reports as `SUBMITTED_UNSETTLED` — the ceiling stays
        # held rather than a zero being invented, and no response is returned
        # for a call whose cost we cannot state.
        _run_ending(hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED))
        timing.emit(route="chat_completions", transport="converse", model=body.model,
                    outcome="unobserved_usage")
        raise HTTPException(status_code=502, detail={"error": {"message": "upstream response carried no readable usage", "type": "api_error"}})

    with _timed_phase(timing, "settle"):
        _run_ending(hold.claim_settle(_money.Usage(
            input_tokens=usage_event.input, output_tokens=usage_event.output,
            cache_read_tokens=usage_event.cache_read, cache_write_tokens=usage_event.cache_write,
        )))
    timing.emit(route="chat_completions", transport="converse", model=body.model,
                outcome="ok", input_tokens=usage_event.input, output_tokens=usage_event.output)

    content_blocks = resp.get("output", {}).get("message", {}).get("content", [])
    text_parts = []
    tool_calls_out = []
    tc_idx = 0
    # Aggregated across every reasoning block in the reply (Bedrock's output
    # can interleave more than one). `signature`/`redacted` take the LAST
    # block that reports them, mirroring `UsageAccumulator.absorb`'s "take the
    # latest report" rule rather than the first.
    reasoning_text_parts: list[str] = []
    reasoning_signature: Optional[str] = None
    reasoning_redacted: Optional[str] = None
    # For `answerless_billed`: `saw_nonempty_text` is deliberately NOT
    # `bool(text_parts)` — an appended EMPTY text block makes `text_parts`
    # truthy while carrying no answer, which is one of the three filed
    # defects of computing this condition ad hoc. `block_types` uses the same
    # "text"/"tool_use"/"reasoning" vocabulary `ContentBlockStart.block_type`
    # already uses, so the streaming and non-streaming warnings' payloads are
    # directly comparable.
    saw_nonempty_text = False
    saw_tool_use = False
    block_types_seen: set[str] = set()
    # Unknown reasoning legs across every reasoningContent block in this ONE
    # response, so the warning below fires once per response even when more
    # than one reasoning block is present — this loop is the only place with
    # response-level visibility; `unknown_reasoning_legs_in_output_block`
    # itself sees only one block at a time.
    unknown_reasoning_legs: set[str] = set()
    for block in content_blocks:
        if "text" in block:
            text_parts.append(block["text"])
            block_types_seen.add("text")
            if block["text"]:
                saw_nonempty_text = True
        elif "toolUse" in block:
            tu = block["toolUse"]
            tool_calls_out.append({
                "id": tu.get("toolUseId", f"call_{uuid.uuid4().hex[:24]}"),
                "type": "function",
                "function": {
                    "name": tu.get("name", ""),
                    "arguments": json.dumps(tu.get("input", {})),
                },
                "index": tc_idx,
            })
            tc_idx += 1
            block_types_seen.add("tool_use")
            saw_tool_use = True
        elif "reasoningContent" in block:
            raw_reasoning = block["reasoningContent"] or {}
            # MUST run before the flatten below: `reasoning_legs_from_
            # output_block`'s `candidate` dict only ever has the three known
            # names, so a fourth leg is never even constructed into it and
            # there is nothing left there to detect (C13.4).
            unknown_reasoning_legs |= _converse_core.unknown_reasoning_legs_in_output_block(raw_reasoning)
            legs = _converse_core.reasoning_legs_from_output_block(raw_reasoning)
            block_types_seen.add("reasoning")
            if legs.get("text"):
                reasoning_text_parts.append(legs["text"])
            if legs.get("signature"):
                reasoning_signature = legs["signature"]
            if legs.get("redactedContent"):
                reasoning_redacted = legs["redactedContent"]

    if unknown_reasoning_legs:
        # Same event name and shape as the streaming path's set-difference
        # warning (`_converse_core.normalized_events`) — one provider-
        # vocabulary defect, one event name, regardless of transport.
        logger.warning("unknown_reasoning_leg", legs=sorted(unknown_reasoning_legs))

    stop_reason = resp.get("stopReason", "end_turn")
    finish_reason = _map_finish_reason(stop_reason)

    _warn_answerless_billed(
        model_id=model_id,
        request_id=ctx.request_id if ctx else None,
        stop_reason=stop_reason,
        output_tokens=usage_event.output,
        saw_nonempty_text=saw_nonempty_text,
        saw_tool_use=saw_tool_use,
        block_types=frozenset(block_types_seen),
        reasoning_text_present=bool("".join(reasoning_text_parts)),
    )

    message_out: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else None}
    if tool_calls_out:
        message_out["tool_calls"] = tool_calls_out
    if reasoning_text_parts or reasoning_signature or reasoning_redacted:
        # Separate from `content`, on the message — not accepted back on a
        # subsequent request: multi-turn thinking with tools remains
        # unsupported and is named as a debt (interface note).
        message_out.update(_render_reasoning({
            "text": "".join(reasoning_text_parts),
            "signature": reasoning_signature,
            "redactedContent": reasoning_redacted,
        }))

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.model,
        "choices": [
            {
                "index": 0,
                "message": message_out,
                "finish_reason": finish_reason,
            }
        ],
        "usage": _render_converse_usage_block(usage_event),
    }


# ---------------------------------------------------------------------------
# the OpenAI-compatible endpoint pass-through (entries whose wire_protocol is not "messages")
# ---------------------------------------------------------------------------

# Upstream statuses that describe the CALLER's request (or ask it to back off) and
# are therefore worth preserving. Anything else collapses to 502: it describes the
# gateway's own upstream problem, not something the caller can act on.
# 401/403 are deliberately absent: from the OpenAI-compatible endpoint they mean the GATEWAY's credential
# is wrong, which the caller can do nothing about, so they surface as 502.
_openai_PASSTHROUGH_STATUSES = frozenset({400, 404, 408, 409, 413, 422, 429})

# the OpenAI-compatible endpoint's Chat Completions path, relative to the transport's `/openai/v1` base.
_openai_CHAT_PATH = "/chat/completions"


def _openai_status(upstream: int) -> int:
    """Map an upstream status onto the one the caller should see."""
    return upstream if upstream in _openai_PASSTHROUGH_STATUSES else 502


def _build_openai_chat_payload(
    body: ChatCompletionsRequest,
    entry: "ModelEntry",
    tenant_id: Optional[str],
    *,
    user_id: Optional[str],
    asserted_task_tag: Optional[str],
) -> tuple[dict, bool]:
    """The exact JSON `payload` `/v1/chat/completions` sends to the OpenAI-compatible endpoint
    (`(payload, injected_usage)`), extracted so it can be built ONCE, BEFORE
    the reserve call — docs/design/hard-ceiling.md section 3a requires the bound
    to be computed over the canonical payload the gateway is about to send,
    and this is that payload for the the OpenAI-compatible endpoint transport (as
    `mvp.anthropic._build_bedrock_kwargs` is for the Converse transport).
    Building it pre-reserve also means `_openai_chat_completion` below no
    longer rebuilds it — one canonical payload, surveyed and then sent,
    rather than two independently-constructed copies that could drift.

    Also merges the issue #247 correlation marker into `metadata`, inside
    this same build — see `mvp.openai_responses._build_openai_responses_payload`
    (identical reasoning, mirrored here) and
    `provider_outcome.stamp_openai_metadata_marker`/`stamp_attempt_id`.
    Takes `tenant_id` (`user.org_id`), not the whole `user` object — see
    `_build_openai_responses_payload`'s docstring for why (this body shape
    also has its own `user` field, which is a different thing and is NOT
    echoed by Bedrock — see the issue's own measurement). `tenant_id` is
    optional only for the standalone-call fallback in
    `_openai_chat_completion` and for unit tests exercising this function
    alone; the real route always supplies it.
    """
    payload = body.model_dump(exclude_none=True)
    payload["model"] = entry.bedrock_model_id
    # Collapse to the modern spelling without letting `max_tokens`'s default
    # overwrite a value the caller actually asked for.
    payload.pop("max_tokens", None)
    payload["max_completion_tokens"] = _requested_max_output(body)
    # This dict is sent to the OpenAI-compatible endpoint as-is (see
    # `_openai_chat_completion`'s raw `client.post(..., json=payload, ...)`
    # below) -- nothing re-validates `max_completion_tokens` against any
    # Pydantic bound downstream of this function. Before #395, THAT meant a
    # `responses`-model caller sending `max_completion_tokens` through this
    # route had no cap at all on this field: `ChatCompletionsRequest` never
    # declared it, so `extra="allow"` let any value through untouched --
    # `_requested_max_output`'s own `isinstance(explicit, int) and explicit >
    # 0` guard only decides whether to PREFER this spelling over `max_tokens`,
    # it enforces no ceiling of its own. #395's early check (above this
    # function's call site, in `chat_completions`) is therefore this field's
    # FIRST UPPER BOUND on this route, not a tightening of an existing one.
    # For a `responses` model it now rejects
    # above the flat `UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING` fallback (same
    # as every other unconfirmed model gets) even though the live probe this
    # fix's PR records found the real upstream accepts up to 50,000,000 for
    # most of them -- a deliberately conservative choice (closing a
    # previously-wide-open gap, consistent with every other unconfirmed
    # model's own behavior) over a correct one (we do not know each
    # `responses` entry's real per-model ceiling, only a lower bound on it).

    # Inject usage reporting only when the caller did not already ask for it, so
    # we know whether the terminal usage chunk is ours to swallow or theirs to see.
    injected_usage = False
    if body.stream:
        opts = payload.get("stream_options")
        opts = dict(opts) if isinstance(opts, dict) else {}
        if not opts.get("include_usage"):
            opts["include_usage"] = True
            injected_usage = True
        payload["stream_options"] = opts
    _provider_outcome.stamp_openai_metadata_marker(
        payload, tenant_id, user_id=user_id, asserted_task_tag=asserted_task_tag)
    return payload, injected_usage


def _unsized_chat_context(payload: dict) -> Optional[str]:
    """`_unsized_context` for a chat body that is forwarded as it came."""
    from .openai_responses import _unsized_context

    if payload.get("web_search_options") is not None:
        return "web_search_options"
    messages = payload.get("messages") or []
    for message in messages:
        audio = message.get("audio")
        if isinstance(audio, dict) and audio.get("id"):
            return "an audio reference"
    return _unsized_context({**payload, "input": messages})


def _openai_chat_completion(
    *,
    body: ChatCompletionsRequest,
    entry: "ModelEntry",
    user: AuthenticatedUser,
    tenants_repo: Any,
    reservation: int,
    corr: dict[str, str],
    payload: Optional[dict] = None,
    injected_usage: Optional[bool] = None,
    request_id: Optional[str] = None,
    asserted_task_tag: Optional[str],
    timing: Optional[RequestTiming] = None,
):
    """Forward an OpenAI Chat Completions request to the OpenAI-compatible endpoint unchanged.

    the OpenAI-compatible endpoint serves `/openai/v1/chat/completions` natively, so there is no shape
    translation. Three rewrites are applied and all are mechanical: the `model`
    field carries the resolved Bedrock model ID (the OpenAI-compatible endpoint 404s on our client-facing
    aliases); `max_tokens` becomes `max_completion_tokens`, the spelling the OpenAI-compatible endpoint's
    reasoning-capable tiers accept; and on a streamed request
    `stream_options.include_usage` is forced on.

    That last one is an accounting requirement, not a nicety. An OpenAI-compatible
    stream carries no usage block unless the caller asks for it, so without the
    injection every streamed request would settle at zero — a full refund of the
    hold, i.e. free tokens. When we inject it ourselves the terminal usage-only
    chunk is swallowed instead of forwarded, so a caller that did not ask for
    usage sees the stream it expected.

    `payload`/`injected_usage` are now built ONCE, pre-reserve, by the caller
    (`_build_openai_chat_payload`) — see that function's docstring.

    Accounting is exclusive by construction: the hold below is the only object
    that can end the reservation and it ends exactly once. A failure reports what
    was seen and `mvp.provider_outcome` decides whether the reservation may go
    back; a response that arrived settles against reported usage.
    """
    if payload is None:
        # Standalone-call fallback (e.g. a caller/test exercising this
        # function in isolation, pre-reserve survey never having run): build
        # it here exactly as the route used to, byte-identically to
        # `_build_openai_chat_payload`. The real route path always supplies
        # `payload` pre-built, so this branch is never taken there.
        payload, injected_usage = _build_openai_chat_payload(
            body, entry, getattr(user, "org_id", None), user_id=getattr(user, "user_id", None),
            asserted_task_tag=asserted_task_tag)

    # The hold's latch is what keeps a 4xx on a streamed request from being
    # refunded by the error branch and then settled again by the generator's
    # cleanup: whichever ending arrives first wins and the rest are no-ops.
    # `payload=` makes `_open_hold` swap the real hold id in for the
    # placeholder `_build_openai_chat_payload` surveyed (issue #247 /
    # hard-ceiling section 3a — see `provider_outcome.stamp_attempt_id`).
    # Covers both the streaming and non-streaming branches below: this hold
    # is the only one either opens.
    hold = _open_hold(
        user=user, tenants_repo=tenants_repo, reservation=reservation,
        model_id=entry.bedrock_model_id, requested_model=body.model,
        request_id=request_id, route="chat_completions_openai",
        payload=payload, asserted_task_tag=asserted_task_tag,
    )

    def _settle(
        input_tokens: int,
        output_tokens: int,
        *,
        cache_read: Optional[int] = None,
        cache_write: Optional[int] = None,
    ) -> None:
        # `None` for a cache leg means this transport did not report it. It is passed
        # explicitly rather than left to a default so the record says what was read.
        _run_ending(hold.claim_settle(
            _money.Usage(
                input_tokens=input_tokens, output_tokens=output_tokens,
                cache_read_tokens=cache_read, cache_write_tokens=cache_write,
            )
        ))

    def _fail(status: int, message: str, *, upstream_status: Optional[int] = None,
              exc: Optional[BaseException] = None, state: Optional[str] = None) -> HTTPException:
        _run_ending(hold.claim_unobserved(
            exc=exc, status_code=upstream_status, state=state
        ))
        return HTTPException(status_code=status, detail={"error": {"message": message, "type": "api_error"}})

    if not body.stream:
        from core.error_handler import sanitize_exception_message

        # Pooled, process-wide client: not closed here, and auth travels with the
        # request rather than with the client (see `_openai_transport`).
        client = _openai_transport.sync_client(entry.bedrock_region)
        auth = _openai_transport.auth_headers(entry.bedrock_region)
        try:
            with _timed_phase(timing, "upstream"):
                # Deadline per request, below the CDN's, so a slow upstream becomes
                # our JSON 502 rather than the CDN's HTML 504.
                # About to reach the provider transport: from here a failure may
                # have been billed, before here it cannot have been. See
                # `Hold.provider_call_starting`.
                hold.provider_call_starting()
                resp = client.post(
                    _openai_CHAT_PATH, json=payload, headers=auth,
                    timeout=_openai_transport.nonstream_timeout(),
                )
        except Exception as e:  # noqa: BLE001 — a transport failure, which may or
            # may not have been billed: a read timeout here is the measured
            # expensive case, so the classifier reads the exception rather than
            # this branch assuming the request was free.
            if timing is not None:
                timing.emit(route="chat_completions", transport="the OpenAI-compatible endpoint",
                            model=body.model, outcome="upstream_error")
            raise _fail(502, sanitize_exception_message(str(e)), exc=e)
        if resp.status_code >= 400:
            # 401/403 mean OUR bearer was rejected, so the cached one must go: it
            # would otherwise be handed to every request in this region until its
            # TTL ran out.
            if resp.status_code in (401, 403):
                _openai_transport.invalidate_token(entry.bedrock_region, auth)
            raise _fail(_openai_status(resp.status_code), _openai_transport.format_error(resp),
                        upstream_status=resp.status_code)
        # A 200 with an unparseable body means the model RAN and we cannot read
        # what it did — the one case that is neither a settle nor a free failure.
        # Letting the exception escape would strand the hold and the pool slot.
        try:
            data = resp.json()
            _usage_block = data.get("usage") or {}
            input_tokens, output_tokens = _openai_transport.extract_usage(_usage_block)
            _cache_read, _cache_write = _openai_transport.extract_cache_usage(_usage_block)
        except Exception as e:  # noqa: BLE001
            raise _fail(502, f"malformed upstream response: {sanitize_exception_message(str(e))}",
                        state=_provider_outcome.SUBMITTED_UNSETTLED)

        with _timed_phase(timing, "settle"):
            if _openai_transport.usage_was_reported(_usage_block):
                _settle(input_tokens, output_tokens,
                        cache_read=_cache_read, cache_write=_cache_write)
            else:
                # The model ran and did not say what it used: not a zero charge.
                _run_ending(hold.claim_unobserved(
                    state=_provider_outcome.SUBMITTED_UNSETTLED))
        if timing is not None:
            timing.emit(route="chat_completions", transport="the OpenAI-compatible endpoint", model=body.model,
                        outcome="ok", input_tokens=input_tokens,
                        output_tokens=output_tokens)
        # Echo the client-facing alias, not the Bedrock ID: the caller asked for
        # `body.model` and an OpenAI client may compare the two.
        data["model"] = body.model
        return Response(content=json.dumps(data, ensure_ascii=False),
                        media_type="application/json", headers=corr)

    async def _proxy() -> AsyncGenerator[bytes, None]:
        # Async client on purpose. A sync generator would hold an anyio worker for
        # the whole stream (up to the 600 s timeout), and the workload this route
        # exists for is many concurrent streams — that starves every other sync
        # route, Converse included. The blocking DynamoDB accounting calls are the
        # part that must not run on the event loop, so they go to a thread.
        import asyncio

        input_tokens = output_tokens = 0
        usage_reported = False
        # Absent until a usage frame reports them; `None` records "not reported"
        # rather than a measured zero (contract C8.1).
        cache_read: Optional[int] = None
        cache_write: Optional[int] = None
        # `sent`: the upstream request was started, so a charge may exist.
        # `provider_responded`: at least one event came back. The endings need both
        # because a stream cut before the usage chunk leaves the counts at zero
        # while the request demonstrably reached the model service.
        sent = False
        provider_responded = False
        # Pooled and process-wide, so it outlives this stream and is not closed
        # here; only the stream itself is scoped by `async with`.
        client = _openai_transport.async_client(entry.bedrock_region)
        try:
            try:
                auth = await _openai_transport.auth_headers_async(entry.bedrock_region)
                sent = True
                # About to reach the provider transport: from here a failure may have
                # been billed, before here it cannot have been. See
                # `Hold.provider_call_starting`.
                hold.provider_call_starting()
                async with client.stream(
                    "POST", _openai_CHAT_PATH, json=payload, headers=auth,
                ) as resp:
                    if resp.status_code >= 400:
                        if resp.status_code in (401, 403):
                            _openai_transport.invalidate_token(entry.bedrock_region, auth)
                        await resp.aread()
                        msg = _openai_transport.format_error(resp)
                        ending = hold.claim_unobserved(status_code=resp.status_code)
                        yield f"data: {json.dumps({'error': {'message': msg, 'type': 'api_error'}})}\n\n".encode()
                        if ending is not None:
                            await ending.awaited()
                        return
                    # Buffer whole SSE events (lines up to a blank separator) rather
                    # than forwarding line by line. An event can carry several
                    # `data:` lines plus `event:`/`id:`/`retry:` fields, and a `:`
                    # comment is a valid keepalive; re-framing per line would split
                    # or drop those. Buffering also gives the granularity needed to
                    # drop a usage event we asked for on the caller's behalf.
                    event: list[str] = []

                    def _render(lines: list[str]) -> bytes:
                        return ("\n".join(lines) + "\n\n").encode()

                    def _is_ours(lines: list[str]) -> bool:
                        """True when this event is the terminal usage-only chunk that
                        exists solely because we injected `include_usage`."""
                        nonlocal input_tokens, output_tokens
                        nonlocal cache_read, cache_write, usage_reported
                        ours = False
                        for line in lines:
                            if not line.startswith("data:"):
                                continue
                            chunk = line[5:].strip()
                            if not chunk or chunk == "[DONE]":
                                continue
                            try:
                                parsed = json.loads(chunk) or {}
                            except json.JSONDecodeError:
                                continue
                            usage = parsed.get("usage")
                            if usage:
                                if _openai_transport.usage_was_reported(usage):
                                    usage_reported = True
                                    input_tokens, output_tokens = (
                                        _openai_transport.extract_usage(usage))
                                # Reported on the terminal usage frame, or not at
                                # all — in which case these stay None and the ledger
                                # records "not reported" rather than a zero.
                                _cr, _cw = _openai_transport.extract_cache_usage(usage)
                                if _cr is not None:
                                    cache_read = _cr
                                if _cw is not None:
                                    cache_write = _cw
                                if injected_usage and not parsed.get("choices"):
                                    ours = True
                        return ours

                    async for raw in resp.aiter_lines():
                        if raw:
                            event.append(raw)
                            continue
                        if event and not _is_ours(event):
                            provider_responded = True
                            yield _render(event)
                        event = []
                    if event and not _is_ours(event):
                        provider_responded = True
                        yield _render(event)
            except Exception as e:  # noqa: BLE001 — transport/read failure mid-stream
                # Charge what the model already produced; a partial stream is not
                # a free request. `provider_responded` is the caller's own fact: the
                # usage chunk is the last one, so token counts cannot answer it.
                ending = hold.claim_stream_interrupted(
                    _money.Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                                 cache_read_tokens=cache_read,
                                 cache_write_tokens=cache_write),
                    provider_responded=provider_responded, sent=sent, exc=e,
                )
                if ending is not None:
                    await ending.awaited()
                raise
            if usage_reported:
                ending = hold.claim_settle(
                    _money.Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                                 cache_read_tokens=cache_read,
                                 cache_write_tokens=cache_write)
                )
            else:
                # A clean close that never said what the model used (no usage
                # chunk, or an error frame): the reservation stands.
                ending = hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED)
            if ending is not None:
                await ending.awaited()
        finally:
            # Reached on a client disconnect (GeneratorExit) or a cancellation at an
            # await that `except Exception` does not see. Which ending that is
            # depends on how far the request got. Awaiting in a closing async
            # generator is unsafe, so the claimed write is detached. The client is
            # pooled, so nothing is closed here — only the accounting.
            hold.close(
                _money.Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                             cache_read_tokens=cache_read,
                             cache_write_tokens=cache_write),
                sent=sent, provider_responded=provider_responded,
            )

    return StreamingResponse(
        keep_alive(_proxy(), OPENAI_CHAT), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no", **corr},
    )


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------

async def _stream_chat(
    body: ChatCompletionsRequest,
    model_id: str,
    user: AuthenticatedUser,
    tenants_repo: Any,
    reservation: int,
    kwargs: dict,
    *,
    entry: Any,
    request_id: Optional[str] = None,
    asserted_task_tag: Optional[str],
    timing: Optional[RequestTiming] = None,
) -> AsyncGenerator[bytes, None]:
    """SSE stream via the shared _budget_flow.run_stream + ChatAdapter.

    `kwargs` is the pre-built Bedrock converse payload (built once, pre-reserve,
    by the caller) so conversion errors surface as a 400 before any hold and
    the build isn't duplicated on the streaming path.
    """
    from . import _budget_flow

    chat_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    # `stream_options.include_usage` is the caller's opt-in to OpenAI's usage
    # chunk convention: every non-terminal chunk carries `"usage": null` and a
    # separate, final `choices: []` chunk carries the real usage — emitted
    # only if the provider actually reported one. Absent
    # `stream_options` (the default), behaviour is byte-identical to before
    # this change: no `usage` key anywhere, no extra chunk.
    include_usage = bool(body.stream_options and body.stream_options.include_usage)

    def _sse(data: dict) -> bytes:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()

    class _ChatAdapter:
        def __init__(self):
            from . import _converse_types as t
            self._t = t
            self.stop_reason = None
            self._tool_calls: list[dict] = []
            self._tc_idx = 0
            # Bedrock reports usage at most once per stream (the metadata
            # event); a later report just replaces this rather than
            # accumulating, so a second `metadata` event still produces only
            # one terminal chunk (interface: "two metadata events produce one
            # chunk").
            self._final_usage = None
            # For `answerless_billed`, gathered across the whole
            # stream so `epilogue` can call the shared predicate exactly
            # once, on generator exhaustion — the same "billed but no
            # answer" question the non-streaming path asks over its
            # `content_blocks` loop, asked here over the event sequence
            # instead since there is no such list on this transport.
            self._saw_nonempty_text = False
            self._saw_tool_use = False
            self._block_types_seen: set[str] = set()
            self._reasoning_text_present = False

        def _usage_field(self) -> dict:
            return {"usage": None} if include_usage else {}

        def prologue(self):
            yield _sse({
                "id": chat_id, "object": "chat.completion.chunk",
                "created": created, "model": body.model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
                **self._usage_field(),
            })

        def render_event(self, event):
            t = self._t
            if isinstance(event, t.ContentTextDelta):
                # `normalized_events` only yields `ContentTextDelta` for
                # non-empty text (`if text:` guard) — see its docstring — so
                # reaching here already means non-empty; no separate falsy
                # check is needed, unlike the non-streaming path where an
                # appended EMPTY text block would otherwise read as "seen".
                self._saw_nonempty_text = True
                self._block_types_seen.add("text")
                yield _sse({
                    "id": chat_id, "object": "chat.completion.chunk",
                    "created": created, "model": body.model,
                    "choices": [{"index": 0, "delta": {"content": event.text}, "finish_reason": None}],
                    **self._usage_field(),
                })
            elif isinstance(event, t.ContentReasoningDelta):
                # `event.kind` is "text" | "signature" | "redacted"; the same
                # renderer as the non-streaming message maps each to its
                # field, so the two transports cannot disagree.
                self._block_types_seen.add("reasoning")
                if event.kind == "text":
                    self._reasoning_text_present = True
                yield _sse({
                    "id": chat_id, "object": "chat.completion.chunk",
                    "created": created, "model": body.model,
                    "choices": [{"index": 0, "delta": _render_reasoning(
                        {{"redacted": "redactedContent"}.get(event.kind, event.kind): event.value}),
                        "finish_reason": None}],
                    **self._usage_field(),
                })
            elif isinstance(event, t.ContentToolUseStart):
                self._saw_tool_use = True
                self._block_types_seen.add("tool_use")
                tc = {"index": self._tc_idx, "id": event.tool_use_id, "type": "function",
                      "function": {"name": event.name, "arguments": ""}}
                self._tc_idx += 1
                yield _sse({
                    "id": chat_id, "object": "chat.completion.chunk",
                    "created": created, "model": body.model,
                    "choices": [{"index": 0, "delta": {"tool_calls": [tc]}, "finish_reason": None}],
                    **self._usage_field(),
                })
            elif isinstance(event, t.ContentToolUseDelta):
                yield _sse({
                    "id": chat_id, "object": "chat.completion.chunk",
                    "created": created, "model": body.model,
                    "choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": self._tc_idx - 1, "function": {"arguments": event.partial_json}}
                    ]}, "finish_reason": None}],
                    **self._usage_field(),
                })
            elif isinstance(event, t.MessageStop):
                self.stop_reason = event.stop_reason
            elif isinstance(event, t.Usage):
                # Not rendered here — buffered until `epilogue`, which is the
                # only place a terminal usage-only chunk is emitted (at most
                # once, and only on clean completion; see `epilogue` and
                # `error_event`).
                self._final_usage = event

        def epilogue(self):
            # Reached only on generator exhaustion (see the note on the
            # `[DONE]` line below), which is exactly "once per request" for
            # this transport — the same guarantee the non-streaming path
            # gets for free by sitting after its one content-blocks loop.
            _warn_answerless_billed(
                model_id=model_id,
                request_id=request_id,
                stop_reason=self.stop_reason,
                output_tokens=self._final_usage.output if self._final_usage is not None else None,
                saw_nonempty_text=self._saw_nonempty_text,
                saw_tool_use=self._saw_tool_use,
                block_types=frozenset(self._block_types_seen),
                reasoning_text_present=self._reasoning_text_present,
            )
            finish_reason = _map_finish_reason(self.stop_reason)
            yield _sse({
                "id": chat_id, "object": "chat.completion.chunk",
                "created": created, "model": body.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                **self._usage_field(),
            })
            if include_usage and self._final_usage is not None:
                # The terminal usage-only chunk: `choices: []` (not a delta),
                # emitted iff the provider actually reported usage — a stream
                # that ended without one invents nothing (C8.1's rule applied
                # to this transport's own framing).
                yield _sse({
                    "id": chat_id, "object": "chat.completion.chunk",
                    "created": created, "model": body.model,
                    "choices": [],
                    "usage": _render_converse_usage_block(self._final_usage),
                })
            # Reached only on generator exhaustion (the normal end of the
            # `for event in normalized_events(...)` loop in `_budget_flow.
            # run_stream`), never on `MessageStop` itself — `MessageStop` only
            # sets `self.stop_reason` above and yields nothing.
            yield b"data: [DONE]\n\n"

        def error_event(self, message, error_type="api_error"):
            # An error-terminated stream gets its error frame and NO usage
            # chunk: `epilogue` is not called on this path (see
            # `_budget_flow.run_stream`'s `except` branches), so there is
            # nothing here that could invent one. `error_type` defaults to
            # "api_error" (this frame's only value before `_budget_flow.
            # _sse_error_type_and_message` started distinguishing a Bedrock
            # `ValidationException` -- the request was rejected, which is
            # "invalid_request_error" on the OpenAI wire too -- from an actual
            # upstream/transport failure).
            yield _sse({"error": {"message": message, "type": error_type}})

    def _invoke(*, body, model_id, request_metadata):
        # kwargs was built (and validated) pre-reserve by the caller. Honour the
        # model_id run_stream passes so the payload can't drift from the caller
        # (today they always match — this path does not go through InfraRouter,
        # so there is no model failover — but keeping model_id load-bearing
        # avoids a silent same-model re-invoke if that ever changes).
        #
        # Hybrid serving (P0): `entry` is the FINAL, cascade-resolved
        # ModelEntry the caller already checked `endpoint_is_servable` for
        # (see `chat_completions`'s own pre-dispatch check) — a
        # `served_by="vllm"` entry has no Bedrock `converse_stream` to call
        # at all, so this is the non-InfraRouter-routed sibling of
        # `infrarouter._attempt_invoke`'s identical branch. `_invoke` itself
        # runs under `asyncio.to_thread` already (`_budget_flow.run_stream`'s
        # `inspect.iscoroutinefunction` check — this is a plain `def`), so
        # `vllm_invoke`'s own synchronous, blocking HTTP call is made from
        # the same kind of worker thread the router uses it from.
        if getattr(entry, "served_by", "bedrock") == "vllm":
            from .routing.types import Target as _Target
            from .serving import vllm as _vllm

            marker_payload = {**kwargs, "requestMetadata": request_metadata} if request_metadata else kwargs
            target = _Target(model_id=model_id, region="self-hosted", served_by="vllm",
                              endpoint_key=entry.endpoint_key)
            return _vllm.vllm_invoke(target, marker_payload)
        client = deployment_client(stream=True)
        marker = {"requestMetadata": request_metadata} if request_metadata else {}
        return client.converse_stream(**{**kwargs, **marker, "modelId": model_id})

    async for frame in _budget_flow.run_stream(
        body=body,
        model_id=model_id,
        hold=_open_hold(
            user=user, tenants_repo=tenants_repo, reservation=reservation,
            model_id=model_id, request_id=request_id,
            route="chat_completions_stream", asserted_task_tag=asserted_task_tag,
        ),
        invoke_stream=_invoke,
        adapter=_ChatAdapter(),
    ):
        yield frame
