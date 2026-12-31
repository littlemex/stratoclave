"""Anthropic Messages API compatibility endpoint.

POST /v1/messages
    Accepts an Anthropic-shaped request, calls Bedrock
    `converse` / `converse_stream`, and returns an Anthropic-shaped
    response.

When `stream: true`, emits Anthropic-style SSE events:

    event: message_start
    data: {"type":"message_start", ...}

    event: content_block_start
    ...

    event: content_block_delta
    data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"..."}}

    ...

    event: content_block_stop
    event: message_delta
    event: message_stop

Credit handling (pessimistic reservation):

  - On request entry, atomically reserve `max_tokens + estimated_input`.
    Insufficient balance returns 402 immediately; the conditional write
    keeps N concurrent requests from racing past the budget.
  - After Bedrock returns, refund the difference between reservation
    and actual usage.
  - On an error path the reservation is returned only when the request
    cannot have been billed — see `mvp.provider_outcome`. "An error
    means Bedrock did not bill us" was the previous rule here and it is
    false: a call abandoned on a client read timeout is billed in full.
  - UsageLogs receives exactly one row per request, with the actual
    usage (never the reservation).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from typing import Annotated, Any, AsyncGenerator, Iterator, Optional

from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, FailFast, Field, field_validator

from core.logging import get_logger
from dynamo import UserTenantsRepository
from dynamo.user_tenants import CreditExhaustedError

from ._bedrock_clients import bedrock_runtime_client
from . import _converse_core
from ._converse_core import usage_from_bedrock
from ._converse_types import additional_model_request_fields as _additional_model_request_fields
from ._converse_types import bedrock_client_error_status_and_message
from ._converse_types import bedrock_error_code
from ._converse_types import rejected_thinking_type as _rejected_thinking_type
from . import _money
from .task_tag import asserted as _asserted_task_tag
from . import provider_outcome as _provider_outcome
from ._pipeline import (
    NoChainCapabilityRejection,
    eligibility_listing_context,
    release_pool as _release_pool,
    reserve_credit,
    reserve_credit_for_model,
    settle_reservation_and_log,
)
from ._sse_keepalive import ANTHROPIC as ANTHROPIC_WIRE, keep_alive
from .authz import require_permission
from .deps import AuthenticatedUser, extract_model_pin, get_current_user, get_request_context
from .eligibility import refusal_for
from .reservation_bound import (
    assess_boundability,
    dollar_pool_bound_should_compute,
    dollar_pool_bound_state,
    survey_and_hash_converse_kwargs,
)
from .observability.context import RequestContext, response_headers as _corr_headers
from .models import (
    max_output_tokens_rejection,
    registry_entries,
    resolve_bedrock_model,
    resolve_model,
)

# Backward-compatible aliases for tests that import the underscore-prefixed
# functions from this module. New code should import directly from
# `mvp._pipeline`.
_reserve_credit = reserve_credit
_settle_reservation_and_log = settle_reservation_and_log


def _reserve_credit_for_model(*args, **kwargs):
    """Thin wrapper around `mvp._pipeline.reserve_credit_for_model` (#397):
    translates its no-chain fast-fail's format-agnostic
    `NoChainCapabilityRejection` into THIS route's own flat
    `{"type": ..., "message": ...}` 400 shape — the same shape the existing,
    POST-cascade #395/#387 check below already builds around
    `max_output_tokens_rejection`/`rejected_thinking_type`'s plain message.
    Keeping the translation HERE, rather than around the large call site
    below, means that call site needs no reindentation and no exception
    handling of its own."""
    try:
        return reserve_credit_for_model(*args, **kwargs)
    except NoChainCapabilityRejection as exc:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_request_error", "message": exc.message},
        ) from None


logger = get_logger(__name__)


_run_ending = _money.run_ending


def _open_hold(**kwargs) -> _money.Hold:
    """The reservation this route just took, as the object that owns ending it.

    `settle` / `release` are passed as closures that resolve this module's globals
    at CALL time, so a suite patching `_settle_reservation_and_log` or
    `_release_pool` here still observes every write.
    """
    return _money.Hold(
        settle=lambda **kw: _settle_reservation_and_log(**kw),
        release=lambda ctx: _release_pool(ctx),
        # Records the departure on the durable hold when an ending keeps the
        # reservation instead of returning it. Resolved from the context the
        # route already has, so the retention the reaper later honours is
        # reachable from a real request rather than only from a test.
        mark_departed=_money.hold_departure_marker(kwargs.get("tenants_repo")),
        **kwargs,
    )


def _selected_bedrock_model(context, default_model_id: str) -> str:
    """Bedrock model id the reservation actually chose (P0-11 cascade).

    The reservation carries `selected_model` (a client-facing name); when the
    cascade fell back to a different model we must invoke THAT one so the
    Bedrock call matches the pool debit and quota charge. Falls back to the
    already-resolved default id when there's no selection or it can't be
    resolved (e.g. an out-of-allowlist chain entry) — safer to invoke the model
    we validated up front than to fail the request.
    """
    selected = getattr(context, "selected_model", None)
    if not selected:
        return default_model_id
    try:
        return resolve_bedrock_model(selected)
    except ValueError:
        logger.warning("cascade_model_unresolvable", selected_model=selected)
        return default_model_id


def _shadow_tenant_pref(org_id: str):
    """The tenant's per-tenant shadow_vsr preference (True/False/None) via the
    single shared, cached, rate-limited-fail-open helper. Thin wrapper kept so the
    call site reads locally; the logic lives in routing.config.tenant_shadow_pref."""
    from .routing.config import tenant_shadow_pref

    return tenant_shadow_pref(org_id)


def _saar_req_tool_result(body) -> bool:
    """Did THIS request carry a tool_result block? (tool-loop-lock trigger.)
    Fenced so a shape surprise never breaks the handler."""
    try:
        from .routing.saar import request_has_tool_result

        return request_has_tool_result(getattr(body, "messages", None))
    except Exception:  # noqa: BLE001
        return False


def _saar_finalize(sctx, response, context, committed_model_id, content_blocks, *,
                   request_had_tool_result: bool, cache_read_tokens: int) -> None:
    """Persist SAAR routing state + fire the provable claim + set the x-sc-saar-*
    replay headers. No-op when SAAR did not act (sctx is None). Entirely best-
    effort and money-neutral — the charge already settled. NEVER raises."""
    if sctx is None:
        return
    try:
        from .routing import saar as _saar
        from . import pricing as _pricing

        # The committed pricing_key + frozen rating version (so the claim's
        # micro-USD delta is recomputable — the "provable" property).
        pk = getattr(context, "pricing_key", None) or "default"
        snap = getattr(context, "rate_snapshot", None)
        rating_version = getattr(snap, "version", None) if snap else None
        had_tool_use = _saar.response_has_tool_use(content_blocks)
        # P0: warm_prefix_tokens is 0 (cache evidence lands in P1); the checkout
        # delta is therefore 0 and is honestly recorded as such in the claim.
        warm = int(sctx.decision.warm_prefix_tokens)
        try:
            delta = _pricing.switch_cost_delta_microusd(
                pricing_key=pk, warm_prefix_tokens=warm
            )
        except Exception:  # noqa: BLE001 — pricing miss ⇒ claim delta 0.
            delta = 0
        _saar.saar_post_settle(
            sctx=sctx,
            committed_model=committed_model_id,
            response_had_tool_use=had_tool_use,
            request_had_tool_result=request_had_tool_result,
            warm_prefix_tokens=warm,
            rating_version=rating_version,
            checkout_delta_microusd=delta,
            pricing_key=pk,
        )
        # Replay headers on the response (money-neutral, observational).
        for k, v in _saar.replay_headers(
            replay_id=sctx.replay_id, decision=sctx.decision,
            chosen_model=committed_model_id, checkout_delta_microusd=delta,
        ).items():
            response.headers[k] = v
    except Exception as e:  # noqa: BLE001 — SAAR finalize must never break a settled request.
        try:
            logger.warning("saar_finalize_failed", error=str(e))
        except Exception:
            pass


router = APIRouter(tags=["mvp-anthropic"])


# ---------------------------------------------------------------------------
# /v1/models — provider discovery for Claude Desktop (cowork) / Claude Code.
# ---------------------------------------------------------------------------
# Anthropic's `/v1/models` returns the shape:
#   {"data": [{"id":"claude-opus-4-7","display_name":"Claude Opus 4.7","type":"model",
#              "created_at":"2026-..."}], "has_more": false, "first_id":..., "last_id":...}
# The MVP returns the minimum viable shape (id + type only), plus `model_family`
# and `profile_scope` (C8) as ADDITIONAL fields — the array stays flat and every
# existing key survives, so an existing consumer keeps working unchanged.
# Claude Desktop cowork probes with `Authorization: Bearer ...`, so the
# endpoint requires auth — otherwise unauthenticated callers could
# enumerate the deployment's model list.
@router.get("/v1/models")
def list_models(
    # X-2 (2026-04 critical-sweep follow-up): `/v1/messages` and
    # `/v1/models` previously only called `get_current_user`, which
    # resolves the AuthenticatedUser but does not check scopes. An
    # API key minted with `scopes=["usage:read-self"]` could therefore
    # enumerate models and drive Bedrock invocations, completely
    # bypassing the advertised scope-based blast-radius guarantee.
    # Gating on `require_permission("messages:send")` routes both JWTs
    # and API keys through `user_has_permission`, which AND-checks
    # against `user.roles` AND `user.key_scopes` for API-key auth.
    _user: AuthenticatedUser = Depends(require_permission("messages:send")),
) -> dict:
    # C8: iterate `registry_entries()` filtered to this provider, not `_MAPPING` — the
    # alias→bedrock_id map loses the entry a filter needs to consult
    # (`model_family`, `profile_scope`, `access`), and it collapses two
    # entries that share an alias-less lookup into "whichever wrote last".
    # One row per alias, exactly as `openai_responses.list_openai_models`
    # already does, so an SDK probing either a short or fully-qualified id
    # gets the same answer either route would give it.
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tenant_cfg, user_cfg, ent_grants = eligibility_listing_context(_user)
    data = []
    for entry in registry_entries():
        if entry.provider != "anthropic":
            continue
        # An entry the caller cannot use is ABSENT, not present-and-marked.
        if refusal_for(entry, tenant_cfg=tenant_cfg, user_cfg=user_cfg,
                        grants=ent_grants,
                        key_models=getattr(_user, "key_models", None)) is not None:
            continue
        for alias in entry.aliases:
            data.append({
                "id": alias,
                "type": "model",
                "display_name": alias,
                "created_at": now,
                "model_family": entry.model_family,
                "profile_scope": entry.profile_scope,
            })
    return {
        "data": data,
        "has_more": False,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
    }


# ===== Anthropic-compatible request / response models =====


# C-H (2026-04 critical sweep): Pydantic hard caps. The body-size
# middleware (``main.MaxBodySizeASGIMiddleware``) rejects oversized requests
# outright; the caps below add a second layer that refuses malformed
# inputs that fit within the byte budget but still stress the
# credit-reservation math or copy-on-parse memory usage.
# #417: there is deliberately no per-message or `system` character cap. The
# Messages API has none, and one turn carrying several large tool results passes
# 200,000 characters routinely. Memory is bounded by the request body cap in
# `main.py`, input size by the model's context window, and cost by the credit
# reservation below.
# #416: the Anthropic Messages API's own documented limit. A long agent session
# passes 500 messages within hours, and once it does even the compaction call that
# would shorten it is refused. Memory is bounded by the request body cap in
# `main.py`, not by this count.
_MAX_MESSAGES = 100_000
_MAX_STOP_SEQUENCES = 4               # Bedrock Converse limit
_MAX_STOP_SEQUENCE_CHARS = 64


class AnthropicMessage(BaseModel):
    # Anthropic's Messages API is forward-evolving (tool_use /
    # tool_result / image blocks / cache_control etc.). Rejecting
    # unknown keys here would break every SDK upgrade, so we allow
    # passthrough and rely on the size validator + Bedrock's own
    # schema for structural enforcement.
    model_config = ConfigDict(extra="allow")

    role: str = Field(min_length=1, max_length=16)
    # content may be a plain string or an Anthropic content-block list.
    content: Any


class AnthropicMessagesRequest(BaseModel):
    # Anthropic's Messages API is not frozen: Claude Code / Claude
    # Desktop / the Anthropic SDKs routinely ship new top-level fields, and
    # ``extra="allow"`` is what keeps a new one from 422ing the request
    # outright. That is a narrower claim than this comment used to make:
    # "allowed to arrive" is not "forwarded to Bedrock", and for ``thinking``
    # those were false to conflate — `_build_bedrock_kwargs` built only
    # `modelId`/`messages`/`inferenceConfig`/`system`/`toolConfig` and never
    # `additionalModelRequestFields`, so a `thinking`-enabled request was
    # accepted and silently dropped (verified against real Bedrock: a
    # `{"type":"enabled","budget_tokens":2048}` request came back with a
    # single `text` block, `stop_reason: end_turn`, and no error).
    # What this gateway does with each field it has an opinion about is declared
    # in `_converse_types.FIELD_DISPOSITION`, not in this comment. That is
    # deliberate: the previous version of this comment listed ``thinking`` among
    # fields "we forward to Bedrock", and it was not forwarded, because prose
    # does not execute. `FIELD_DISPOSITION` does —
    # `test_request_field_disposition_is_executable.py` builds the payload and
    # checks each classification in both directions, so a field claimed as
    # forwarded and then dropped fails a test rather than a caller's request.
    #
    # ``thinking`` is forwarded, and the reasoning it produces comes back as
    # `thinking` / `redacted_thinking` content blocks.
    # Everything else outside those two groups (``metadata``,
    # ``service_tier``, and any field neither Anthropic nor this gateway has
    # invented yet) is accepted and genuinely unused: `extra="allow"` exists
    # so a new field never 422s a request, not so every field this gateway
    # does not understand silently reaches the model anyway.
    # Z-hotfix (2026-04): the original sweep-1 C-H locked this model
    # with ``extra="forbid"``, which meant every `stratoclave claude`
    # invocation 422'd the moment the CLI sent `tools`. The body
    # middleware (``MaxBodySizeASGIMiddleware``) still caps the raw
    # byte size and the field-level caps below still guard the
    # values we *do* read (messages / stop_sequences / system /
    # max_tokens / model). Forward-compat drift is the whole point
    # of a proxy gateway.
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=256)
    # `FailFast`: a list of 100,000 bad items would otherwise build an error
    # object for every one of them.
    messages: Annotated[list[AnthropicMessage], FailFast()] = Field(
        max_length=_MAX_MESSAGES
    )
    # #395: this field-level bound is NOT a per-model fact — it cannot be, since
    # which model applies is not known until `resolve_bedrock_model` runs further
    # down, after Pydantic has already parsed the body. It exists only to guard
    # `_estimate_reservation_tokens` against a pathological value (so a 32-bit
    # client typo or a malicious payload cannot make the reservation math do
    # something strange) and is set well above the highest real per-model
    # ceiling on record (262144, qwen3-next-80b — see `mvp.models.ModelEntry
    # .max_output_tokens`) so it never functions as the real limit for any model.
    # THE real limit is model-specific and enforced in `messages()` below, against
    # `mvp.models.max_output_tokens_rejection`, after the model is resolved — that
    # is the fix for #395 (every model previously shared this one flat 65536,
    # which rejected Claude Code 2.1.348's own `max_tokens=128000` default for
    # `claude-sonnet-5`, a model whose real Bedrock ceiling is 128000).
    max_tokens: int = Field(default=4096, ge=1, le=1_000_000)
    temperature: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    top_k: Optional[int] = Field(default=None, ge=1, le=500)
    stop_sequences: Optional[
        Annotated[list[str], Field(max_length=_MAX_STOP_SEQUENCES), FailFast()]
    ] = None
    system: Optional[Any] = None
    stream: bool = False

    @field_validator("stop_sequences")
    @classmethod
    def _stop_sequence_lengths(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        for item in v:
            if not isinstance(item, str):
                raise ValueError("stop_sequences must be a list of strings")
            if len(item) > _MAX_STOP_SEQUENCE_CHARS:
                raise ValueError(
                    f"stop_sequences entry exceeds {_MAX_STOP_SEQUENCE_CHARS} chars"
                )
        return v


def _bedrock_client():
    """Resolve the Bedrock client for the Anthropic Messages route.

    Claude family lives in `BEDROCK_REGION` (defaults to `us-east-1` per
    `iac/bin/iac.ts`). Per-model regions are encoded in the model registry
    but the Anthropic route here is single-region by design — the OpenAI
    Responses route consults `client_for_model(entry)` directly when it
    needs the the OpenAI-compatible endpoint endpoint in us-east-2/us-west-2.
    """
    from ._bedrock_clients import deployment_client

    return deployment_client()


def _decode_image_source(source: dict[str, Any]) -> dict[str, Any]:
    """Decode an Anthropic image source to Bedrock image block. Raises ValueError for unsupported."""
    import base64 as _b64
    import binascii

    if not isinstance(source, dict):
        raise ValueError("an image block's `source` must be an object")
    src_type = source.get("type", "")
    if src_type == "base64":
        media = source.get("media_type", "image/png")
        if not isinstance(media, str) or not isinstance(source.get("data", ""), str):
            raise ValueError("an image source's `media_type` and `data` must be strings")
        fmt = media.split("/", 1)[-1] if "/" in media else media
        try:
            raw = _b64.b64decode(source.get("data", ""))
        except (binascii.Error, ValueError) as e:
            raise ValueError(f"invalid base64 image data: {e}") from e
        return {"image": {"format": fmt, "source": {"bytes": raw}}}
    raise ValueError(
        f"unsupported image source type '{str(src_type)[:64]}'; only base64 data: URIs are accepted"
    )


def _decode_redacted_thinking(data: Any) -> bytes:
    """The raw bytes of an Anthropic `redacted_thinking` block's base64 `data`,
    as Converse `reasoningContent.redactedContent` takes them. Raises ValueError
    (a 400) for data that is not base64, as `_decode_image_source` does."""
    import base64 as _b64
    import binascii

    if not isinstance(data, str) or not data:
        raise ValueError("redacted_thinking block carries no base64 data")
    try:
        return _b64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"invalid base64 redacted_thinking data: {e}") from e


def _render_reasoning_block(legs: dict[str, Any]) -> dict[str, Any]:
    """One Anthropic Messages content block for a flat Converse reasoning-leg dict
    (`_converse_core.reasoning_legs_from_output_block`).

    A block whose leg is `redactedContent` is a `redacted_thinking` block with that
    content base64-encoded in `data`; otherwise it is a `thinking` block. Both are
    the Messages API's own types, so a client echoes the block back unchanged on the
    next turn, which multi-turn thinking with tools requires (`_convert_content_blocks`
    maps both back to `reasoningContent`). `signature` is always present on a
    `thinking` block, as in that API, empty when the provider sent none.
    """
    import base64 as _b64

    redacted = legs.get("redactedContent")
    if redacted:
        data = _b64.b64encode(redacted).decode("ascii") if isinstance(redacted, bytes) else redacted
        return {"type": "redacted_thinking", "data": data}
    return {
        "type": "thinking",
        "thinking": legs.get("text") or "",
        "signature": legs.get("signature") or "",
    }


def _text_of(block: dict, key: str = "text") -> str:
    """A block's text. Anything but a string is refused here: the SDK below would
    refuse it too, quoting the value."""
    value = block.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"a content block's `{key}` must be a string")
    return value


def _convert_content_blocks(content: Any) -> list[dict[str, Any]]:
    """Convert Anthropic-shaped content (str or list[dict]) into Bedrock Converse content."""
    if isinstance(content, str):
        return [{"text": content}]
    if isinstance(content, list):
        out: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                out.append({"text": _text_of(block)})
            elif btype == "image":
                source = block.get("source", {})
                out.append(_decode_image_source(source))
            elif btype == "tool_use":
                out.append({
                    "toolUse": {
                        "toolUseId": block.get("id", ""),
                        "name": block.get("name", ""),
                        "input": block.get("input", {}),
                    }
                })
            elif btype == "tool_result":
                raw_content = block.get("content", [])
                tr_content = []
                if isinstance(raw_content, str):
                    tr_content.append({"text": raw_content})
                elif isinstance(raw_content, list):
                    for sub in raw_content:
                        if isinstance(sub, str):
                            tr_content.append({"text": sub})
                        elif isinstance(sub, dict):
                            if sub.get("type") == "text":
                                tr_content.append({"text": _text_of(sub)})
                            elif sub.get("type") == "image":
                                tr_content.append(_decode_image_source(sub.get("source", {})))
                tr_entry: dict[str, Any] = {
                    "toolUseId": block.get("tool_use_id", ""),
                    "content": tr_content or [{"text": ""}],
                }
                if block.get("is_error"):
                    tr_entry["status"] = "error"
                out.append({"toolResult": tr_entry})
            elif btype == "thinking":
                entry: dict[str, Any] = {"text": _text_of(block, "thinking")}
                sig = block.get("signature")
                if sig:
                    entry["signature"] = sig
                out.append({"reasoningContent": {"reasoningText": entry}})
            elif btype == "redacted_thinking":
                # The block this route renders a Converse `redactedContent` leg
                # as, echoed back in history. Converse takes the raw bytes.
                out.append({"reasoningContent": {
                    "redactedContent": _decode_redacted_thinking(block.get("data", "")),
                }})
            else:
                out.append({"text": json.dumps(block)})
            if block.get("cache_control"):
                out.append({"cachePoint": {"type": "default"}})
        return out or [{"text": ""}]
    # fallback
    return [{"text": str(content)}]


def _convert_system(system: Any) -> Optional[list[dict[str, Any]]]:
    """Convert Anthropic-shaped `system` (a string, or a list of text blocks
    that may carry `cache_control`) into Bedrock Converse's `system` field.

    Mirrors `_convert_content_blocks`'s own translation: each text block
    becomes its own `{"text": ...}` entry, and a block carrying
    `cache_control` is followed by a `{"cachePoint": {"type": "default"}}`
    entry. The previous implementation merged every block into ONE string
    before returning, which silently dropped `cache_control` — and a system
    prompt placed one of the CLIENT's own per-block breakpoints here
    (distinct from the Messages API's separate TOP-LEVEL "automatic caching"
    field, see `_converse_types.ADDITIONAL_MODEL_REQUEST_FIELD_KEYS`'s own
    comment for that one) is typically the largest block that stays
    byte-identical across a whole session, so this is real cache value lost
    for any caller that places a breakpoint here.

    Confirmed on real Bedrock traffic through this exact gateway route (a
    direct `converse` call built from this function's own output, not
    mocked): a system-level `cache_control` wrote and then read back a
    4622-token cache entry once this fix emitted the cachePoint — before the
    fix, the identical request's `cache_creation_input_tokens` stayed 0 on
    every call, because no cachePoint ever reached Bedrock. `tool_config`
    below had the matching gap for `tools`, confirmed the same way (an
    8318-token write, then a read).

    What this does NOT establish on its own: a REAL incident session that
    sent zero cache activity across every turn could have been hitting this
    exact gap, a missing per-message breakpoint, the top-level automatic-
    caching gap `_converse_types.py` closes alongside this fix, or some
    combination — this function closes one confirmed, reproducible gap in
    the translation layer, not a diagnosis of which gap any specific caller
    hit.
    """
    if system is None:
        return None
    if isinstance(system, str):
        return [{"text": system}] if system else None
    if isinstance(system, list):
        out: list[dict[str, Any]] = []
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                text = _text_of(block)
                if text:
                    out.append({"text": text})
                    # Nested inside `if text`, not a sibling check: a
                    # cachePoint with nothing before it (an empty text block
                    # marked `cache_control`) has no prefix to cache and
                    # Bedrock rejects it — the same reason `elif isinstance
                    # (block, str): if block:` below only emits a non-empty
                    # string. An empty block's `cache_control` is simply
                    # dropped, matching "an empty prefix is never cached",
                    # not "an error".
                    if block.get("cache_control"):
                        out.append({"cachePoint": {"type": "default"}})
            elif isinstance(block, str):
                if block:
                    out.append({"text": block})
        return out or None
    return None


# Anthropic tool entries that the API executes on its own side. They carry a
# versioned `type` and no `input_schema`, because the caller never runs them.
_SERVER_SIDE_TOOL_PREFIXES = (
    "web_search",
    "web_fetch",
    "code_execution",
    "computer_",
    "bash_",
    "text_editor_",
)


def _reject_server_side_tools(tools: Any) -> None:
    """Refuse a request whose `tools` cannot be expressed on the Bedrock route.

    Bedrock's Converse API takes only client tools: `toolSpec` with a name and an
    input schema, invoked by the caller. Anthropic's server-side tools (web search
    first among them) have no input schema because Anthropic runs them, so the
    translation produced `inputSchema: {json: {}}`, Bedrock rejected it, and the
    caller got a bare `500 Internal Server Error` — which reads as "the gateway
    broke, retry later" when the truth is "this route cannot do that at all".

    Naming the tool in a 400 is the difference between a user disabling web search
    and a user waiting for a fix that is never coming.
    """
    unsupported: list[str] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        t_type = str(t.get("type") or "")
        if not t_type or "input_schema" in t:
            continue
        if t_type.startswith(_SERVER_SIDE_TOOL_PREFIXES):
            unsupported.append(t_type)
    if not unsupported:
        return
    raise HTTPException(
        status_code=400,
        detail={
            "type": "unsupported_tool",
            "tools": [_quoted(t) for t in sorted(set(unsupported))[:_MAX_NAMED]],
            "message": (
                "This route proxies Bedrock's Converse API, which executes only "
                "client-side tools. Anthropic's server-side tools "
                f"({', '.join([_quoted(t) for t in sorted(set(unsupported))[:_MAX_NAMED]])}) cannot run here — disable "
                "them in your client (for Claude Code: deny the WebSearch tool) and "
                "retry."
            ),
        },
    )


# Bedrock Converse's `toolSpec.name` constraints: a length cap of 64
# characters, OBSERVED DIRECTLY from its own ConverseStream
# `ValidationException` ("tool name must be <= 64 characters") against the
# real-machine reproduction above, and a character-set restriction to
# `[a-zA-Z0-9_-]+`, per the documented `toolSpec.name` pattern constraint
# (https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ToolSpec.html)
# — NOT independently observed against a live request the way the length
# cap was. BOTH are narrower than Anthropic's own Messages API limit for the
# same field (`^[a-zA-Z0-9_-]{1,128}$`, per
# https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools,
# which is already restricted to this character set, so only the length cap
# differs in practice for a name Anthropic's own API would accept at all).
# A name between 65 and 128 characters, in that shared character set, is
# therefore valid Anthropic API input that this Bedrock-backed route cannot
# actually carry.
_BEDROCK_TOOL_NAME_MAX_LEN = 64
_BEDROCK_TOOL_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


# A refusal names the offending values, not all of them in full.
_MAX_NAMED = 10
_MAX_NAMED_CHARS = 128


def _quoted(value: str) -> str:
    return value if len(value) <= _MAX_NAMED_CHARS else value[:_MAX_NAMED_CHARS] + "..."


def _tool_use_names_in_messages(messages: Any) -> list[str]:
    """Every `name` from a `tool_use` content block across `messages` — i.e.
    tool names that already appear in conversation HISTORY (a prior
    assistant turn), not just the current `tools` declaration array.

    Bedrock Converse applies the same `toolSpec.name` length and character
    constraints to `toolUse.name` wherever it appears in `messages`, not only
    to the declared `tools` list. A client can carry forward a `tool_use`
    block from an earlier turn — in a resumed or continued conversation —
    for a tool that has since been renamed or removed from its current
    `tools` list; checking only `tools` would let that stale, oversized or
    invalid name reach Bedrock unexamined and crash the request the same way
    the original defect did.
    """
    names: list[str] = []
    if not isinstance(messages, list):
        return names
    for msg in messages:
        content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name")
                if isinstance(name, str):
                    names.append(name)
    return names


def _reject_invalid_tool_names(tools: Any, messages: Any = None) -> None:
    """Refuse a request carrying a tool name Bedrock's Converse API will not
    accept — too long (over 64 characters) or outside its allowed character
    set (`[a-zA-Z0-9_-]+`) — with a 400 naming the tool, the violation and
    the limit, BEFORE the request ever reaches Bedrock. Checks both the
    current `tools` declaration array and any `tool_use` block already
    present in `messages` (conversation history) — see
    `_tool_use_names_in_messages`.

    Without this, Bedrock's own `ValidationException` ("tool name must be <= 64
    characters", or the character-set one for a name with e.g. a `.` or a
    space) came back as a bare upstream `api_error` — correct in the sense
    that it IS the real error, but naming neither which of the caller's
    tools was invalid nor that Anthropic's own API would have accepted the
    same name (it allows up to 128 characters in the same character set),
    which reads as "the gateway is broken" rather than "this one tool's name
    needs to change for this route". A name this long is realistic, not a
    crafted edge case: an MCP client that joins a server and tool name
    together (e.g. `<mcp-server>_<tool>___<long-command-name>`) can exceed 64
    characters without the user ever choosing a name themselves.

    Renaming the tool instead (truncate before sending, restore on the way
    back) was considered and rejected: Anthropic's own API never renames a
    caller's tool, so doing it here would make this route's behavior diverge
    further from the contract it mirrors, and a reversible rename has to
    stay correct across every `tool_use`/`tool_result` block in a multi-turn
    conversation, not just the first request — a truncation collision between
    two differently-named tools would be silent data corruption, not a 400.
    See https://github.com/littlemex/stratoclave/issues/366 for the full
    comparison against Anthropic's own tool-name limit.
    """
    too_long: list[str] = []
    invalid_chars: list[str] = []
    seen: set[str] = set()
    tool_names: set[str] = {
        t.get("name")
        for t in tools
        if isinstance(t, dict) and isinstance(t.get("name"), str)
    }

    def _check(name: Any) -> None:
        if not isinstance(name, str) or name in seen:
            return
        seen.add(name)
        if len(name) > _BEDROCK_TOOL_NAME_MAX_LEN:
            too_long.append(name)
        elif not _BEDROCK_TOOL_NAME_PATTERN.fullmatch(name):
            invalid_chars.append(name)

    for t in tools:
        if isinstance(t, dict):
            _check(t.get("name"))
    history_only_names = set(_tool_use_names_in_messages(messages)) - tool_names
    for name in _tool_use_names_in_messages(messages):
        _check(name)

    if not too_long and not invalid_chars:
        return

    parts = []
    if too_long:
        parts.append(
            f"over {_BEDROCK_TOOL_NAME_MAX_LEN} characters: "
            f"{', '.join(f'{_quoted(n)!r} ({len(n)} chars)' for n in too_long[:_MAX_NAMED])}"
        )
    if invalid_chars:
        parts.append(
            f"containing a character outside [a-zA-Z0-9_-]: "
            f"{', '.join(repr(_quoted(n)) for n in invalid_chars[:_MAX_NAMED])}"
        )
    flagged = too_long + invalid_chars
    history_only_flagged = [n for n in flagged if n in history_only_names]
    if history_only_flagged:
        # Renaming the tool in the client fixes nothing here: the invalid
        # name is already baked into a PAST `tool_use` block, not the
        # CURRENT `tools` declaration, so the client needs to be told that
        # explicitly rather than given advice that only applies to the
        # current-declaration case.
        parts.append(
            "found only in earlier conversation history (a prior `tool_use` "
            f"block), not in this request's current `tools` list: "
            f"{', '.join(repr(_quoted(n)) for n in history_only_flagged[:_MAX_NAMED])} — renaming the "
            "tool now will not fix this; start a new session instead"
        )
    raise HTTPException(
        status_code=400,
        detail={
            "type": "tool_name_too_long" if too_long and not invalid_chars else "invalid_tool_name",
            "tools": [_quoted(n) for n in (too_long + invalid_chars)[:_MAX_NAMED]],
            "max_length": _BEDROCK_TOOL_NAME_MAX_LEN,
            "message": (
                "This route proxies Bedrock's Converse API, which refuses a "
                f"tool name over {_BEDROCK_TOOL_NAME_MAX_LEN} characters or "
                "outside [a-zA-Z0-9_-] (Anthropic's own Messages API allows "
                "up to 128 characters in the same character set, so this is "
                "a Bedrock-specific limit, not an Anthropic one). Invalid: "
                f"{'; '.join(parts)}. "
                + (
                    "Shorten or rename the tool in your client (for an MCP "
                    "tool, this is often `<server>_<tool-name>` — a shorter "
                    "server alias or tool name fixes it) and retry."
                    if len(history_only_flagged) < len(flagged)
                    else "A tool already renamed or removed on your side "
                    "cannot be fixed by resending this request — start a "
                    "new session instead."
                )
            ),
        },
    )


def _convert_messages(
    entries: list, system_marks: Optional[list] = None
) -> list[dict[str, Any]]:
    """The Converse `messages` for an Anthropic `messages` list.

    Converse has only user and assistant turns. A `system` entry mid-conversation
    (#433) keeps its place by joining the user turn before it, cache marks and
    all, so the cached prefix does not move as the conversation grows. With no
    user turn before it, it follows the next one's blocks (a `tool_result` must
    stay first). After an assistant turn that asked for no tool, it stands as a
    user turn of its own as soon as another assistant turn follows, so that it
    does not move later. `system_marks` collects the cache points it adds.
    """
    messages: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for msg in entries:
        if msg.role == "system":
            # Text only, as the Messages API allows; other blocks stay dropped.
            content = msg.content
            if isinstance(content, list):
                content = [b for b in content if isinstance(b, dict)
                           and b.get("type") == "text"
                           and str(b.get("text") or "").strip()]
            elif isinstance(content, str) and not content.strip():
                content = None
            blocks = _convert_content_blocks(content) if content else []
            if system_marks is not None:
                system_marks.extend(b for b in blocks if "cachePoint" in b)
            if messages and messages[-1]["role"] == "user":
                messages[-1]["content"].extend(blocks)
            else:
                held.extend(blocks)
        elif msg.role in ("user", "assistant"):
            content = _convert_content_blocks(msg.content)
            if held and msg.role == "user":
                content, held = content + held, []
            elif held and not (messages and any(
                    "toolUse" in b for b in messages[-1]["content"])):
                messages.append({"role": "user", "content": held})
                held = []
            messages.append({"role": msg.role, "content": content})
    if held:
        messages.append({"role": "user", "content": held})
    return messages


_MAX_CACHE_POINTS = 4


def _drop_excess_cache_points(kwargs: dict, system_marks: list, automatic: Any) -> None:
    """The model refuses a fifth cache mark. Those that arrived on `system`
    entries give way, oldest first; the request's other marks are left alone."""
    blocks = list(kwargs.get("system") or [])
    blocks += (kwargs.get("toolConfig") or {}).get("tools") or []
    for message in kwargs["messages"]:
        blocks += message["content"]
    excess = sum("cachePoint" in b for b in blocks) + bool(automatic) - _MAX_CACHE_POINTS
    for mark in system_marks[: max(excess, 0)]:
        for message in kwargs["messages"]:
            message["content"] = [b for b in message["content"] if b is not mark]


def _build_bedrock_kwargs(
    body: AnthropicMessagesRequest, model_id: str
) -> dict[str, Any]:
    system_marks: list = []
    messages = _convert_messages(body.messages, system_marks)

    inference_config: dict[str, Any] = {"maxTokens": body.max_tokens}
    if body.temperature is not None:
        inference_config["temperature"] = body.temperature
    if body.top_p is not None:
        inference_config["topP"] = body.top_p
    if body.stop_sequences:
        inference_config["stopSequences"] = body.stop_sequences

    kwargs: dict[str, Any] = {
        "modelId": model_id,
        "messages": messages,
        "inferenceConfig": inference_config,
    }
    system = _convert_system(body.system)
    if system:
        kwargs["system"] = system

    tools = getattr(body, "tools", None)
    # Checked even when the CURRENT request declares no `tools` at all: a
    # resumed conversation can still carry a `tool_use` block, from an
    # earlier turn, whose name Bedrock Converse will reject — see
    # `_tool_use_names_in_messages`.
    _reject_invalid_tool_names(tools or [], body.messages)
    if tools:
        _reject_server_side_tools(tools)
        # Built as an explicit loop, not a list comprehension, because a tool
        # entry carrying `cache_control` (Claude Code's other standing cache
        # breakpoint, alongside `system` above) needs a SIBLING
        # `{"cachePoint": {"type": "default"}}` entry appended into this same
        # `tools` list right after it (the Converse API shape for a tools-
        # section checkpoint) — a comprehension can only emit one output
        # entry per input tool, so this gap previously had no cachePoint at
        # all for `tools`, matching `_convert_system`'s own BUG-CACHE-SYSTEM
        # finding above (confirmed on real Bedrock traffic the same way:
        # `cache_creation_input_tokens` stayed 0 on both calls).
        tool_entries: list[dict[str, Any]] = []
        for t in tools:
            tool_entries.append({
                "toolSpec": {
                    "name": t.get("name", "") if isinstance(t, dict) else "",
                    "description": t.get("description", "") if isinstance(t, dict) else "",
                    "inputSchema": {
                        "json": t.get("input_schema", {}) if isinstance(t, dict) else {}
                    },
                }
            })
            if isinstance(t, dict) and t.get("cache_control"):
                tool_entries.append({"cachePoint": {"type": "default"}})
        tool_config: dict[str, Any] = {"tools": tool_entries}
        tool_choice = getattr(body, "tool_choice", None)
        if isinstance(tool_choice, dict):
            tc_type = tool_choice.get("type", "auto")
            if tc_type == "any":
                tool_config["toolChoice"] = {"any": {}}
            elif tc_type == "tool":
                tool_config["toolChoice"] = {"tool": {"name": tool_choice.get("name", "")}}
            else:
                tool_config["toolChoice"] = {"auto": {}}
        kwargs["toolConfig"] = tool_config

    # additionalModelRequestFields (thinking / top_k / anthropic_beta): the
    # ONLY Converse channel these travel on — there is no `inferenceConfig`
    # or `toolConfig` field for any of them. Added here, inside the function
    # that BUILDS the payload the hard-ceiling survey below reads, so the
    # field is in `kwargs` before that survey runs and before the reserve —
    # never appended afterward, which would price a smaller payload than the
    # one actually sent. See `_converse_types.additional_model_request_fields`
    # for the allowlist and why it is one, not "every extra field".
    #
    # `thinking` is forwarded because this route renders what it produces: the
    # non-streaming builder in `messages` and `_wire.anthropic_wire` turn a
    # Converse `reasoningContent` block into the Messages API's own `thinking` /
    # `redacted_thinking` block.
    _drop_excess_cache_points(kwargs, system_marks, getattr(body, "cache_control", None))
    amrf = _additional_model_request_fields(body)
    if amrf:
        kwargs["additionalModelRequestFields"] = amrf

    return kwargs


# ===== Credit reservation =====


# Minimum reservation per request. We always pre-debit at least this much.
# max_tokens alone only covers the output side, so we also reserve a
# margin for input tokens.
_MIN_RESERVATION_TOKENS = 1024


# What an image reserves, in the same unit as text: about 1,600 tokens.
_IMAGE_BYTES = 4800


def _utf8_len(text: str) -> int:
    """A CJK character is about a token and three bytes, so bytes / 3 holds for
    it as characters / 3 does not."""
    return len(text.encode("utf-8", "surrogatepass"))


def _content_text_chars(blocks: list[dict[str, Any]]) -> int:
    """UTF-8 bytes of input the model will read in converted Converse blocks.

    Reads the converter's output, not the client's request, so that a block is
    counted as it is forwarded: an unlisted one as its JSON, a dropped one not
    at all. An image counts a fixed figure; redacted reasoning counts nothing.
    """
    total = 0
    for block in blocks:
        text = block.get("text")
        if isinstance(text, str):
            total += _utf8_len(text)
        elif "image" in block:
            total += _IMAGE_BYTES
        elif "toolResult" in block:
            total += _content_text_chars(block["toolResult"]["content"])
        elif "toolUse" in block:
            total += _utf8_len(json.dumps(block["toolUse"]["input"], ensure_ascii=False, default=str))
        elif "reasoningContent" in block:
            reasoning = block["reasoningContent"].get("reasoningText", {}).get("text")
            if isinstance(reasoning, str):
                total += _utf8_len(reasoning)
    return total


def _tool_definition_chars(tools: Any) -> int:
    """Characters of the tool definitions that are forwarded as `toolConfig`:
    name, description and input schema. Other keys on a tool are not sent."""
    if not isinstance(tools, list):
        return 0
    return sum(
        _utf8_len(json.dumps(
            [t.get("name"), t.get("description"), t.get("input_schema")],
            ensure_ascii=False,
        ))
        for t in tools
        if isinstance(t, dict)
    )


def _estimate_reservation_tokens(body: AnthropicMessagesRequest) -> int:
    """Estimate how many tokens to pre-reserve before calling Bedrock.

    Anthropic's `max_tokens` caps output, but input tokens are billed
    too. We do not tokenize precisely (no BPE) — a simple char-count
    heuristic is enough because the refund step reconciles any over- or
    under-estimate against the actual Bedrock-reported usage.
    """
    char_count = 0
    for msg in _convert_messages(body.messages):  # what is actually forwarded
        char_count += _content_text_chars(msg["content"])
    char_count += _content_text_chars(_convert_system(body.system) or [])

    char_count += _tool_definition_chars(getattr(body, "tools", None))

    # Rough heuristic: 3 chars per token (conservative for mixed JP/EN text).
    input_estimate = max(char_count // 3, 0)
    reservation = body.max_tokens + input_estimate
    return max(reservation, _MIN_RESERVATION_TOKENS)


# docs/design/hard-ceiling.md section 3a: the bound must be computed over the
# CANONICAL payload the gateway is about to send to Bedrock — the CONVERSE
# kwargs `_build_bedrock_kwargs` produces — not over the raw Anthropic request
# body. The two are not always the same bytes: `_build_bedrock_kwargs` decodes
# base64 image data to raw bytes, merges `system` blocks, and shapes
# `tool_result`/`tool_use` into Converse's `toolResult`/`toolUse`. Surveying
# the CONVERSE shape (via the SHARED `mvp.reservation_bound.
# survey_and_hash_converse_kwargs` — also used by `/v1/chat/completions`'s
# Converse leg) instead of the Anthropic shape (an earlier version of this
# module walked the raw body) closes that gap by construction: there is only
# ONE walk, over the SAME dict that is handed to `converse(**kwargs)`, so the
# measured bytes cannot drift from the sent bytes.
#
# This also fixes a real ordering defect this change found in the existing
# code: `messages()` used to reserve credit BEFORE calling
# `_build_bedrock_kwargs`, and that call raises a bare `ValueError` on
# unsupported/malformed image content with NO try/except at either of its two
# call sites — an uncaught exception that, critically, sits OUTSIDE the
# try/except that refunds the reservation around the `.converse()` call. A
# malformed image therefore used to leak the hold (recovered only by the
# reaper, minutes later) on every single occurrence. Building kwargs BEFORE
# reserving — see `messages()` — means that failure now surfaces as a clean
# 400 with no hold ever created, which is what acceptance criterion 2 ("a
# request that cannot be bounded ... is refused before any upstream call")
# requires anyway.

# Backward-compatible local name: this used to be defined here; it is now a
# shared function in `reservation_bound` (also used by `chat_completions.py`)
# so the two Converse-shaped routes cannot drift into two subtly different
# byte-counting rules.
_survey_and_hash_converse_kwargs = survey_and_hash_converse_kwargs


# Credit reservation and settlement live in `mvp._pipeline` and are
# imported above as `reserve_credit` / `settle_reservation_and_log`.
# The underscore-prefixed aliases at the top of this module preserve
# backward compatibility for tests that import the private names.


# ===== Non-streaming path =====


@router.post("/v1/messages")
def messages(
    body: AnthropicMessagesRequest,
    request: Request,
    response: Response,
    # X-2 (2026-04 critical-sweep follow-up): enforce the scope layer
    # on the Bedrock invocation path. See list_models() for the full
    # rationale.
    user: AuthenticatedUser = Depends(require_permission("messages:send")),
    ctx: RequestContext = Depends(get_request_context),
):
    # Echo the correlation ids (server-assigned span, workflow run) so a client
    # can stitch its calls into one run. Set on `response`; StreamingResponse
    # below copies them into its own header block (P0-12).
    corr = _corr_headers(ctx)
    response.headers.update(corr)

    # Allowlist check first; reject with 400 before reserving credit.
    try:
        model_id = resolve_bedrock_model(body.model)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_model", "message": str(e)},
        )

    # #395/#397: there used to be a `max_tokens`-vs-ceiling check HERE, against
    # the NAMED model, before any reservation — on the theory that the common,
    # non-cascaded case would never pay for a reservation it was only going to
    # release. #397 found the real cost of that ordering: a cascade (P0-11) can
    # reroute a request to a DIFFERENT model with a HIGHER ceiling than the one
    # the caller named (quota exhaustion, a breaker downgrade, SAAR/VSR), and a
    # check run here, before the cascade ever gets to make that choice, would
    # reject a request the model it ends up on would have served just fine —
    # the exact bug #397 reports. The cascade itself is now capability-aware
    # (`required_max_output_tokens` on `reserve_credit_for_model`, below), so it
    # already prefers a candidate whose own confirmed ceiling covers this
    # request; the single remaining check, against the FINAL, cascade-resolved
    # model, runs further down next to the #387 thinking-type check — see its
    # own comment for why that is now the ONLY point this is checked, not a
    # second one layered on top of it.

    # Hard-ceiling reservation bound (docs/design/hard-ceiling.md section 3a):
    # build the CANONICAL Bedrock payload NOW, before anything else — routing
    # (SAAR/VSR) only reads `body.messages`, so nothing between here and the
    # reserve call below can mutate it. This is also where an unsupported
    # image source / malformed content 400s (this used to happen much later,
    # AFTER a hold was reserved, with no refund path — see the comment on
    # `_survey_and_hash_converse_kwargs` for that finding). `kwargs["modelId"]`
    # is re-stamped after the cascade resolves the actually-selected model
    # (content bytes never depend on `model_id`, only this one field does).
    # Building kwargs itself is unconditional — the invoke needs it regardless
    # of budget enforcement, and this ordering fix (versus building it after
    # reserve, as the pre-existing code did) is independently worth having.
    try:
        kwargs = _build_bedrock_kwargs(body, model_id)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_request", "message": str(e)},
        )

    # docs/design/hard-ceiling.md section 0/7b: budget enforcement is opt-in, and
    # "the bound is not computed where it cannot be enforced unless a
    # measurement flag is on". Surveying the payload (walking every message,
    # parsing every image header) is real per-request work with no purpose
    # for a tenant whose bound can never gate anything — so this check runs
    # BEFORE that work, not after. `_survey`/`_boundability` stay None for the
    # `accounting` state (no pool, no measurement flag); `reserve_credit_for_model`
    # below then takes the pre-existing legacy-heuristic path
    # (`input_bytes=None`), unaffected by this change, exactly as it did
    # before it shipped.
    #
    # `should_compute` and the STATE are DELIBERATELY separate checks, not one
    # flag: the measurement flag alone (the `measured` state — no pool, flag
    # on) must compute and record the bound WITHOUT ever refusing on it —
    # there is no dollar limit for it to protect. Only `enforced` (a real pool
    # exists AND the gate flag is on) may turn `_boundability.refused` into an
    # actual 400. `shadow` (a real pool exists, gate flag off) sits between
    # the two: computed and recorded, same as `measured`, but ALSO threaded
    # into `reserve_credit_for_model` below as `shadow_mode` so admission
    # reserves the legacy estimate instead of the bound (section 9b's rollout
    # requirement — see `mvp.reservation_bound.dollar_pool_bound_state`).
    # `_bound_state` is computed ONCE here and reused for both decisions so
    # the refusal check and the reservation amount can never disagree about
    # which state this request is in.
    _survey = _boundability = None
    _payload_hash: Optional[str] = None
    _bound_state: Optional[str] = None
    if dollar_pool_bound_should_compute(user.org_id):
        _survey, _payload_bytes, _payload_hash = _survey_and_hash_converse_kwargs(kwargs)
        _boundability = assess_boundability(_survey)
        _bound_state = dollar_pool_bound_state(user.org_id)
        if _boundability.refused and _bound_state == "enforced":
            raise HTTPException(
                status_code=400,
                detail={
                    "type": "unbounded_content",
                    "reason": _boundability.refusal_reason,
                    "message": (
                        "One or more images in this request could not be sized "
                        "from their header (unsupported/malformed format, or a "
                        "reference this gateway does not fetch); the request "
                        "cannot be admitted under a budget-safe reservation."
                    ),
                },
            )

    fault_spec = request.headers.get("x-sc-fault")

    # P0-15: optional VSR hard pin. Absent -> today's behavior; present -> the
    # request is pinned to exactly that model (no cascade/fallback/downgrade),
    # validated against the allowlist + servability downstream (403 / 400).
    model_pin = extract_model_pin(request)

    # SAAR (session-aware routing). Runs ONLY when the client did not send an
    # explicit x-sc-model-pin (an explicit pin always wins — Fable design
    # precedence #1). saar_pre_reserve checks SAAR_ENABLED FIRST and fetches
    # routing config internally, so a flag-off deployment touches nothing here
    # (C1). It yields a HARD pin (tool-loop lock only → vsr_hard_model, disables
    # cascade) and/or a SOFT preference (sticky → heads the cascade but keeps
    # fallback, so SAAR can never turn a servable request into a 402/403). Fail-
    # open: sctx None ⇒ pre-SAAR cascade, nothing touched.
    sctx = None
    saar_hard = None
    saar_prefer = None
    if model_pin is None:
        from .routing import saar as _saar

        sctx = _saar.saar_pre_reserve(
            ctx=ctx,
            org_id=user.org_id,
            user_id=user.user_id,
            request_messages=body.messages,
        )
        if sctx is not None:
            saar_hard = sctx.decision.hard_model
            saar_prefer = sctx.decision.prefer_model

    # External VSR consult (task #13). Runs ONLY when the client sent no explicit
    # pin AND SAAR produced no hard lock (both are stronger, local signals). It
    # is off by default (EXTERNAL_VSR_ENABLED) and version-pinned + fail-open:
    # a missing/slow/version-skewed VSR yields no advice, routing = today. The
    # suggestion is fed into the SAME resolver inputs as an x-sc-model-pin, so it
    # passes the SAME allowlist/servability enforcement — the VSR is an untrusted
    # advisor, never a bypass.
    vsr_hard = None
    vsr_decision = None   # dict attached to the reserve-time decision record
    vsr_headers = {}      # x-sc-vsr-* observational response headers
    if model_pin is None and saar_hard is None:
        try:
            from .vsr import client as _vsr

            # Only DO anything (and only LOG anything) when the feature is on:
            # flag off => zero new work AND zero new log lines (dark ship). The
            # consult itself is fail-open and never on the money path.
            if _vsr.external_vsr_enabled():
                sk = ctx.session_key() if ctx else None
                result = _vsr.consult_ex(
                    tenant_id=user.org_id, session_key=sk, requested_model=body.model,
                )
                suggestion = result.suggestion
                saar_prefer_present = saar_prefer is not None
                # The decision the gateway can prove AT CONSULT TIME (routing
                # quality itself belongs to the VSR's own metrics stack). The
                # post-reserve enforcement split (allowlist reject) is derivable
                # offline from the committed model. classify/decision_record/
                # decision_headers are pure + unit-tested.
                decision = _vsr.classify_consult_decision(
                    result, saar_prefer_present=saar_prefer_present)
                vsr_decision = _vsr.decision_record(
                    result, saar_prefer_present=saar_prefer_present)
                vsr_headers = _vsr.decision_headers(
                    result, saar_prefer_present=saar_prefer_present)
                if suggestion is not None and suggestion.mode == "hard":
                    vsr_hard = suggestion.model
                elif (suggestion is not None and suggestion.mode == "prefer"
                      and saar_prefer is None):
                    saar_prefer = suggestion.model
                # tenant_id is auth-derived; we log the advised model id (bound
                # for the same allowlist enforcement as a client pin) + the VSR's
                # echoed effective-config id, but NEVER the raw session key, the
                # VSR url, or the tenant config blob. The config_version rides the
                # log so a metric filter / offline join can flag validate-serve
                # skew (written S3 version vs the version actually served).
                logger.info(
                    "vsr_consult_decision",
                    tenant_id=user.org_id,
                    decision=decision,
                    suggested_model=(suggestion.model if suggestion else None),
                    mode=(suggestion.mode if suggestion else None),
                    requested_model=body.model,
                    config_version=result.config_version,
                    request_id=(ctx.request_id if ctx else None),
                )
        except Exception:  # noqa: BLE001 — advisory + fail-open; never break a request.
            vsr_hard = None

    # Echo the VSR decision on the non-streaming response (the streaming branch
    # merges vsr_headers into its own StreamingResponse header block below).
    # Empty when the feature is off => no new headers (dark ship).
    if vsr_headers:
        response.headers.update(vsr_headers)

    reservation = _estimate_reservation_tokens(body)

    # Shadow VSR (litellm wedge): ONLY when the real external VSR said nothing
    # actionable (vsr_decision is None) AND no pin decides routing do we let the
    # local rule judge propose a cheaper counterfactual. Advisory-only + dark by
    # default + fail-open: it never changes the pin/routing (it does NOT feed
    # vsr_hard_model) and emits NO response header (observability-only; the
    # x-sc-vsr-* echo stays real-VSR only). Kept in a SEPARATE variable (Fable
    # review-2 (b)): the real `vsr_decision` is never reassigned, so no later read
    # can mistake shadow for a real VSR decision; they merge only at the reserve
    # kwarg. shadow_enabled() is checked FIRST so a dark deploy extracts no
    # features on the hot path (Fable review-2 (e)). At most one vsr block is
    # attached per request => no double-count into `potential`.
    _shadow_vsr = None
    if (vsr_decision is None and model_pin is None and saar_hard is None
            and vsr_hard is None):
        try:
            from .vsr import shadow as _shadow
            # per-tenant toggle: read from the 60s-TTL-cached routing config the
            # reserve already loaded for this tenant (no extra hot-path read);
            # None => global env default. The cheap env-only force-off is checked
            # BEFORE the config read so a fleet-wide dark deploy pays no lookup;
            # shadow_enabled() is then checked before feature extraction.
            _tenant_shadow = (None if _shadow.shadow_globally_forced_off()
                              else _shadow_tenant_pref(user.org_id))
            if _shadow.shadow_enabled(_tenant_shadow):
                _shadow_vsr = _shadow.shadow_vsr_decision(
                    requested_model=body.model,
                    tenant_shadow=_tenant_shadow,
                    features=_shadow.extract_features_anthropic(
                        approx_input_tokens=max(reservation - body.max_tokens, 0),
                        tools=getattr(body, "tools", None), messages=body.messages),
                )
        except Exception:  # noqa: BLE001 — advisory + fail-open; never break a request.
            _shadow_vsr = None
    tenants_repo = _reserve_credit_for_model(
        user,
        reservation,
        model_name=body.model,
        input_tokens_est=max(reservation - body.max_tokens, 0),
        max_output_tokens=body.max_tokens,
        wire_protocol="messages",
        # Hard-pin precedence: explicit client pin > SAAR tool-loop lock >
        # external VSR hard suggestion. All three land on the same enforced pin.
        vsr_hard_model=model_pin or saar_hard or vsr_hard,
        saar_prefer_model=saar_prefer,
        # L5-d: carry request attribution so settle keys the ledger run-index on
        # the client's workflow_run_id (per-run billing).
        workflow_run_id=ctx.workflow_run_id if ctx else None,
        group_id=ctx.group_id if ctx else None,
        request_id=ctx.request_id if ctx else None,
        task_tag=ctx.task_tag if ctx else None,
        task_tag_source=ctx.task_tag_source if ctx else None,
        # Observability: the VSR consult decision, joined to the committed model
        # on the reserve-time decision record (None when the feature is off). The
        # real VSR wins; shadow only fills in when the real VSR was silent (the
        # guard above guarantees at most one of the two is non-None). `is not None`
        # (not `or`) so a real VSR decision that is falsy-but-present is never
        # silently dropped in favour of shadow (Fable review-3 B).
        vsr_decision=vsr_decision if vsr_decision is not None else _shadow_vsr,
        # Hard-ceiling reservation bound (docs/design/hard-ceiling.md section 3):
        # priced from the CANONICAL payload surveyed above, not the legacy
        # char-count heuristic — but ONLY when section 7b's enforcement gate
        # (above) actually ran the survey. `_survey is None` (no pool, no
        # measurement flag) means `input_bytes=None`, which is what makes
        # `reserve_credit_for_model` take the pre-existing legacy-heuristic
        # path unchanged. `payload_hash` pins section 3a's hash onto the hold.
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
        # `shadow` (section 9b): reserve the legacy estimate, not the bound —
        # see the note above `_bound_state`.
        shadow_mode=(_bound_state == "shadow"),
        # #397: steer the P0-11 cascade itself towards a candidate that can
        # actually serve THIS request, instead of only finding out after the
        # fact — see `reserve_credit_for_model`'s own docstring for exactly
        # what these two narrow and when they do not.
        required_max_output_tokens=body.max_tokens,
        required_thinking_type=(
            body.thinking.get("type")
            if isinstance(getattr(body, "thinking", None), dict) else None
        ),
    )

    # The reservation may have cascaded to a fallback model (P0-11). Invoke the
    # model the reservation actually priced/quota-charged, not the requested one,
    # so the Bedrock call, the pool debit, and the per-model quota all agree. The
    # cascade only ever selects a registry-resolvable `messages`-protocol model
    # (servability filter), so this re-resolve cannot land on the wrong model.
    # `_pre_cascade_model_id` is kept only so the #395 re-check below can say,
    # honestly, whether THIS request was rerouted — not to change the
    # reservation/invoke logic, which already used the cascaded id either way.
    _pre_cascade_model_id = model_id
    model_id = _selected_bedrock_model(tenants_repo, model_id)
    # Content bytes never depend on which model was selected — only this one
    # field does (see `_survey_and_hash_converse_kwargs`'s module comment) —
    # so the ALREADY-BUILT, already-surveyed `kwargs` is re-stamped and reused
    # for the non-streaming invoke below rather than rebuilt from `body`. The
    # streaming path (`_stream_messages`) still rebuilds its own kwargs
    # further down (unchanged): that rebuild is redundant work, not a
    # soundness gap, because `_build_bedrock_kwargs` is a pure function of
    # `(body, model_id)` and neither has been (or can be) mutated since this
    # point — but it is real duplicated work a follow-up should remove by
    # threading `kwargs` through `_stream_messages` too.
    kwargs["modelId"] = model_id

    # The hold is opened HERE — before the #387 check below, not after it as
    # originally written — because `_reserve_credit_for_model` above already
    # committed a real reservation against `tenants_repo`. A check that raises
    # without ever touching `hold` would leak that reservation until the reaper
    # runs: exactly the defect this file's own comment on
    # `_survey_and_hash_converse_kwargs` already names once ("AFTER a hold was
    # reserved, with no refund path"), now reachable again through a second
    # gap unless the check releases what it rejects. Opening the hold early
    # costs nothing (constructing a `Hold` has no side effect — only a
    # `claim_*` call does), and lets BOTH outcomes of the check use the same
    # object: `claim_not_submitted()` below if rejected (`hold
    # .provider_call_starting()` is never called on this path, so the
    # underlying reservation is returned exactly as if the request had been
    # refused before this point, which it was), or reuse by the non-streaming
    # invoke further down if accepted. The streaming branch (`_stream_messages`)
    # builds its own independent hold from the same `tenants_repo`/
    # `reservation`/`model_id` primitives when the request is ACCEPTED, so
    # this one is simply never claimed in that case — harmless, since claiming
    # is what writes anything, not construction.
    hold = _open_hold(
        user=user, tenants_repo=tenants_repo, reservation=reservation,
        model_id=model_id, request_id=ctx.request_id if ctx else None,
        route="messages", asserted_task_tag=_asserted_task_tag(ctx),
    )

    # #387 / #395 share this re-resolve: both checks below must be evaluated
    # against the FINAL, cascade-resolved `model_id` (immediately above), not
    # the originally requested one — a cascade can land on a different model
    # with different thinking support AND a different real max_tokens
    # ceiling. `resolve_model` falls back to the alias map when the bedrock id
    # map misses, which cannot happen for an id this registry itself just
    # selected, but a defensive `ValueError` is still handled the same way
    # every other post-cascade re-resolve in this file treats one (see
    # `_build_chat_bedrock_kwargs`'s sibling in `chat_completions.py`): skip
    # the check rather than fail a request Bedrock itself might still accept.
    try:
        _entry = resolve_model(model_id)
    except ValueError:
        _entry = None

    # #395/#397: the ONLY `max_tokens`-vs-ceiling check on this route, run
    # against the FINAL, cascade-resolved model — see the removed early check's
    # own comment, above, for why there is no longer a second one against the
    # named model. `reserve_credit_for_model`'s `required_max_output_tokens`
    # already steered the cascade away from a candidate that cannot serve this
    # value when a servable one existed in the chain, so reaching a rejection
    # here means EVERY admissible candidate's own confirmed ceiling is below
    # `body.max_tokens` — a fact about the request, not a routing accident.
    # This is therefore a safety net, not the primary enforcement point.
    #
    # Called UNCONDITIONALLY on `_entry`, including when it is `None` —
    # `max_output_tokens_rejection(None, ...)` already falls back to the
    # UNCONFIRMED ceiling rather than skipping (that is the whole point of its
    # own fail-CLOSED design, see its docstring). The #387 thinking-type
    # re-check right below this one DOES still skip on `_entry is None`, and
    # that is intentionally left alone — an unconfirmed `thinking_types` is
    # #388's own deliberate "forward unvalidated" policy, not a flat ceiling
    # this function already knows how to apply safely without an entry. Before
    # #397, this skip-on-`None` was harmless here too: the EARLY check against
    # the NAMED model (removed above) had already enforced the flat ceiling in
    # that same, practically-unreachable case. Now that this is the ONLY
    # ceiling check on the route, skipping here would silently fail OPEN to
    # the much larger Pydantic absolute guard instead — exactly what #397
    # itself says never to do. The message below names the reroute when
    # `_pre_cascade_model_id` shows one actually happened, so a caller who
    # gets this 400 is not left thinking the model they named is the one
    # that rejected them.
    _final_ceiling, _final_message = max_output_tokens_rejection(
        _entry, body.max_tokens, model_id,
    )
    if body.max_tokens > _final_ceiling:
        if _pre_cascade_model_id != model_id:
            _final_message += (
                f" (This request was rerouted from '{_pre_cascade_model_id}' "
                f"to '{model_id}' before this check ran, so this limit is "
                f"'{model_id}'s, not the model you named.)"
            )
        # Nothing left this process — the provider was never called — so
        # the reservation is returned, not settled as a zero-cost call.
        # See the comment on `hold` above.
        _run_ending(hold.claim_not_submitted())
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_request_error", "message": _final_message},
        )

    # #387: a `thinking.type` Bedrock's own schema for THIS model rejects (e.g.
    # `"enabled"` on a model that only accepts `"adaptive"`) must 400 here, before
    # either branch below ever reaches Bedrock — not as a mid-stream SSE `error`
    # event after `message_start` already went out.
    _thinking = getattr(body, "thinking", None)
    if _thinking is not None:
        if _entry is not None:
            _bad_type = _rejected_thinking_type(_entry.thinking_types, _thinking)
            if _bad_type is not None:
                # Nothing left this process — the provider was never called —
                # so the reservation is returned, not settled as a zero-cost
                # call. See the comment on `hold` above.
                _run_ending(hold.claim_not_submitted())
                raise HTTPException(
                    status_code=400,
                    detail={
                        "type": "invalid_request_error",
                        "message": (
                            f"{model_id} does not support thinking.type="
                            f"{_bad_type!r}; this model accepts "
                            f"{sorted(_entry.thinking_types)}."
                        ),
                    },
                )

    if body.stream:
        # SAAR replay headers are known BEFORE the stream (replay id, chosen
        # model, phase, decision) since the reserve already committed the model;
        # the checkout delta is 0 in P0. Persist + claim happen in _on_finalized.
        saar_hdrs = {}
        if sctx is not None:
            try:
                from .routing import saar as _saar
                saar_hdrs = _saar.replay_headers(
                    replay_id=sctx.replay_id, decision=sctx.decision,
                    chosen_model=model_id, checkout_delta_microusd=0,
                )
            except Exception:  # noqa: BLE001 — headers are best-effort.
                saar_hdrs = {}
        return StreamingResponse(
            keep_alive(
                _stream_messages(body, model_id, user, tenants_repo, reservation, fault_spec=fault_spec, ctx=ctx, sctx=sctx),
                ANTHROPIC_WIRE,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **saar_hdrs,
                **vsr_headers,
                **corr,
            },
        )

    # `kwargs` was built (and surveyed/hashed) BEFORE the reserve above, then
    # re-stamped with the actually-selected model id — reused here rather
    # than rebuilt, so this is provably the SAME payload the bound was priced
    # against. `hold` was already opened above, before the #387 check, so it
    # is reused here rather than reconstructed.
    #
    # `requestMetadata` is added after that survey on purpose. It is not model
    # input: Bedrock does not tokenise it, so it cannot move the token bound the
    # hash was computed to pin. What it does buy is the only way to attribute a
    # charge this request never saw — Bedrock echoes it into model invocation log
    # records, verified on real Bedrock against a call abandoned on read timeout,
    # whose record was retrieved by this marker alone and carried the exact token
    # counts. The pinned hash therefore covers the priced CONTENT, not every byte
    # on the wire.
    _attempt_md = hold.request_metadata()
    if _attempt_md:
        kwargs["requestMetadata"] = _attempt_md

    # Hybrid serving (P0): a served_by="vllm" entry has no route through
    # `_bedrock_client().converse()` at all -- only the STREAMING branch
    # above reaches `serving/vllm.py`, via the router. This mirrors that
    # servability check (`chains._build_catalog`'s own: flag off, or
    # `endpoint_key` not in the operator allowlist, is unservable) here,
    # because this call bypasses the chain/catalog entirely and would
    # otherwise dispatch to a self-hosted endpoint regardless of the master
    # switch. Checked AFTER the hold is opened (same reasoning as the #395/
    # #387 checks above) but BEFORE `provider_call_starting()`, so a request
    # rejected here is "never dispatched" (`claim_not_submitted`), not
    # "dispatched, outcome unknown" (`claim_unobserved`).
    _is_vllm = _entry is not None and _entry.served_by == "vllm"
    # Empty when `_is_vllm` is False: `except () as e:` matches nothing, so the
    # Bedrock branch's error handling is completely unchanged (a bare
    # `ConnectionError`/`TimeoutError` there still falls through to the
    # generic `except Exception` below, exactly as before this file ever
    # knew about vLLM). Populated inside the `if _is_vllm:` block below so a
    # name lookup in the `except` clause for the Bedrock branch can never
    # depend on an import that branch never ran.
    _vllm_exc_types: tuple = ()
    if _is_vllm:
        from .serving import vllm as _vllm

        _vllm_exc_types = (ConnectionError, TimeoutError, RuntimeError, _vllm.VllmClientError)
        if not _vllm.endpoint_is_servable(_entry.endpoint_key):
            _run_ending(hold.claim_not_submitted())
            raise HTTPException(
                status_code=400,
                detail={"type": "invalid_model", "message": f"model '{model_id}' is not currently servable"},
            )

    try:
        # About to reach the provider transport: from here a failure may have
        # been billed, before here it cannot have been. See
        # `Hold.provider_call_starting`.
        hold.provider_call_starting()
        if _is_vllm:
            from .routing.types import Target as _Target

            target = _Target(model_id=model_id, region="self-hosted", served_by="vllm",
                              endpoint_key=_entry.endpoint_key)
            resp = _vllm.vllm_invoke_blocking(target, kwargs)
        else:
            resp = _bedrock_client().converse(**kwargs)
    except ClientError as e:
        _run_ending(hold.claim_unobserved(exc=e))
        # Sanitize the upstream message before returning it: Bedrock errors
        # can leak account IDs, inference-profile ARNs, and internal paths.
        from core.error_handler import sanitize_exception_message

        status, message = bedrock_client_error_status_and_message(
            error_code=bedrock_error_code(e),
            sanitized_message=sanitize_exception_message(str(e)),
            forwarded_fields=tuple(sorted((kwargs.get("additionalModelRequestFields") or {}).keys())),
        )
        # "invalid_request_error" for a 400 (the REQUEST was rejected),
        # "api_error" for a 502 (Anthropic's own wire vocabulary either way)
        # -- every OTHER error this file raises uses this SAME structured
        # `{"type": ..., "message": ...}` detail (see `invalid_model`/
        # `invalid_request`/`unsupported_tool` above, and the "upstream
        # response carried no readable usage" 502 below), and this route's
        # previous bare `f"Bedrock error: {message}"` string for the 502
        # case was the one error here a caller parsing `detail["type"]`
        # could not handle the same way as every other one.
        error_type = "invalid_request_error" if status == 400 else "api_error"
        detail: Any = {"type": error_type, "message": message}
        raise HTTPException(status_code=status, detail=detail)
    except _vllm_exc_types as e:
        # vLLM's own exception taxonomy (serving/vllm.py's module docstring):
        # connect failure/timeout, a dead-stream RuntimeError, a malformed
        # SSE/usage frame, or a VllmClientError (a 4xx the self-hosted
        # endpoint itself raised). `bedrock_error_code(e)` returns `None`
        # for all of these (no `.response` attribute), which is the SAME
        # fallback the streaming path's `_sse_error_type_and_message`
        # already takes for them -- reusing it here keeps the status/
        # message mapping identical across both transports for the one
        # error taxonomy that is not `ClientError`-shaped.
        #
        # `VllmClientError` is split out FIRST, ahead of that shared
        # fallback: it means the self-hosted endpoint rejected the REQUEST
        # (a 4xx it returned), not that the connection/transport failed, and
        # the generic `error_code is None -> 502` path below cannot tell the
        # two apart. A deterministic bad request reported as 502 looks
        # retryable to an SDK that retries 5xx, which would reserve credit
        # again for a request that can never succeed -- see
        # `_sse_error_type_and_message`'s identical reasoning.
        _run_ending(hold.claim_unobserved(exc=e))
        from core.error_handler import sanitize_exception_message

        if isinstance(e, _vllm.VllmClientError):
            status, message = 400, sanitize_exception_message(str(e))
        else:
            status, message = bedrock_client_error_status_and_message(
                error_code=bedrock_error_code(e),
                sanitized_message=sanitize_exception_message(str(e)),
                forwarded_fields=tuple(sorted((kwargs.get("additionalModelRequestFields") or {}).keys())),
            )
        error_type = "invalid_request_error" if status == 400 else "api_error"
        raise HTTPException(status_code=status, detail={"type": error_type, "message": message})
    except (BotoConnectionError, HTTPClientError) as e:
        # #510: the call failed at the transport (closed, timed out, unreachable),
        # so its outcome is unknown and there is no `ClientError` to map. The
        # message is fixed: botocore's carries the upstream URL.
        _run_ending(hold.claim_unobserved(exc=e))
        raise HTTPException(
            status_code=502,
            detail={"type": "api_error", "message": "the upstream model call failed before a response was received"},
        )
    except Exception as e:
        _run_ending(hold.claim_unobserved(exc=e))
        raise

    usage_event = usage_from_bedrock(resp.get("usage"))
    if usage_event is None:
        # The provider responded (we have a 200 and a `resp` dict) but its
        # usage block is absent/empty/malformed. Settling this as a zero
        # would be the exact C8.1 defect: a billed call recorded as free and
        # fully observed, not as unobserved. This is the identical case
        # `chat_completions.py`'s non-streaming Converse path reports as
        # `SUBMITTED_UNSETTLED` — the ceiling stays held (subject to
        # `STRATOCLAVE_UNOBSERVED_HOLDS`) rather than a zero being invented,
        # and the same provider response must cost the same money regardless
        # of which wire format it arrived on.
        _run_ending(hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED))
        raise HTTPException(
            status_code=502,
            detail={"type": "api_error", "message": "upstream response carried no readable usage"},
        )
    input_tokens = usage_event.input
    output_tokens = usage_event.output
    cache_read = usage_event.cache_read
    cache_write = usage_event.cache_write
    _run_ending(hold.claim_settle(_money.Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )))

    content_blocks: list[dict[str, Any]] = []
    # Across every reasoning block of this ONE response, so the warning below
    # fires once per response (the per-block helper sees one block only).
    unknown_reasoning_legs: set[str] = set()
    for block in resp.get("output", {}).get("message", {}).get("content", []):
        if "text" in block:
            content_blocks.append({"type": "text", "text": block["text"]})
        elif "toolUse" in block:
            tu = block["toolUse"]
            content_blocks.append({
                "type": "tool_use",
                "id": tu.get("toolUseId", ""),
                "name": tu.get("name", ""),
                "input": tu.get("input", {}),
            })
        elif "reasoningContent" in block:
            raw_reasoning = block["reasoningContent"] or {}
            # Before the flatten, which cannot see a leg outside the known three.
            unknown_reasoning_legs |= _converse_core.unknown_reasoning_legs_in_output_block(
                raw_reasoning
            )
            content_blocks.append(_render_reasoning_block(
                _converse_core.reasoning_legs_from_output_block(raw_reasoning)
            ))
    if unknown_reasoning_legs:
        # Same event name as the streaming path and the OpenAI-shaped route (C13.4).
        logger.warning("unknown_reasoning_leg", legs=sorted(unknown_reasoning_legs))

    stop_reason_bedrock = resp.get("stopReason", "end_turn")
    stop_reason = _map_stop_reason(stop_reason_bedrock)

    # SAAR: persist the session's new routing state + fire the provable claim, and
    # echo the x-sc-saar-* replay headers. All best-effort / money-neutral (the
    # settle above already committed the charge). Only runs when SAAR chose to act.
    _saar_finalize(
        sctx, response, tenants_repo, model_id, content_blocks,
        request_had_tool_result=_saar_req_tool_result(body),
        cache_read_tokens=cache_read,
    )

    # `input_tokens`/`output_tokens` keep today's meaning. The two cache legs
    # use the field names the Anthropic Messages API itself defines
    # (`cache_read_input_tokens`/`cache_creation_input_tokens`) — there is no
    # naming choice to make here, unlike the OpenAI-shaped route. A leg the
    # provider did not report is OMITTED, never `0` (C8.4's rule: a zero is
    # a plausible-looking wrong value, and this is the same "billed 3,538,
    # reported 14" shape for whichever field would have carried the missing
    # amount).
    usage_out: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if cache_read is not None:
        usage_out["cache_read_input_tokens"] = cache_read
    if cache_write is not None:
        usage_out["cache_creation_input_tokens"] = cache_write

    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": body.model,
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage_out,
    }


# ===== Streaming =====


async def _stream_messages(
    body: AnthropicMessagesRequest,
    model_id: str,
    user: AuthenticatedUser,
    tenants_repo: UserTenantsRepository,
    reservation: int,
    fault_spec: Optional[str] = None,
    ctx: Optional[RequestContext] = None,
    sctx=None,
) -> AsyncGenerator[bytes, None]:
    """Delegation shim — forwards to `_budget_flow.run_stream`.

    Closures resolve module globals (`_bedrock_client`, `_settle_reservation_and_log`,
    `_release_pool`) AT CALL TIME so existing monkeypatches pass straight through.
    """
    import time as _time

    from . import _budget_flow
    from ._wire import anthropic_wire as wire

    # Resolve the request_id ONCE so RouteRequest and the span record agree.
    request_id = ctx.request_id if ctx else f"msg_{uuid.uuid4().hex[:12]}"
    _routed_box: dict = {}          # filled by _invoke once routing commits
    _started_at_ms = int(_time.time() * 1000)

    def _note_an_unobserved_attempt() -> None:
        # An attempt the router gave up on may still have been billed.
        tenants_repo.unobserved_attempt = True
        if getattr(tenants_repo, "key_budget_ids", None):
            tenants_repo.key_keeps_reservation = True

    def _note_waiting(waiting: bool) -> None:
        tenants_repo.waiting_to_retry = waiting

    async def _invoke(*, body, model_id, request_metadata):
        from .routing import route_stream as _route
        from .routing.types import RouteRequest

        kwargs = _build_bedrock_kwargs(body, model_id)
        kwargs.pop("modelId", None)
        # After the survey, as on the non-streaming path: not model input (C13.6).
        if request_metadata:
            kwargs["requestMetadata"] = request_metadata

        # P0-12: propagate the edge-minted correlation ids as opaque pass-through
        # (the routing layer must NOT read them).
        req = RouteRequest(
            alias=model_id,
            payload=kwargs,
            tenant_id=user.org_id,
            request_id=request_id,
            span_id=(ctx.span_id if ctx else None),
            group_id=(ctx.group_id if ctx else None),
            workflow_run_id=(ctx.workflow_run_id if ctx else None),
            fault_spec=fault_spec,
            on_unknown_cost=_note_an_unobserved_attempt,
            on_waiting=_note_waiting,
        )

        routed = await _route(req)
        _routed_box["routed"] = routed  # commit-time routing facts for the span
        return {"stream": routed.events}

    def _on_finalized(status: str, acc) -> None:
        # P0-13/14: runs on the event loop right after the finalizer claim is
        # won (money-neutral; see _budget_flow._notify + the Z3 emit proofs).
        # Builds the frozen span draft from commit-time routing facts and hands
        # off to the fire-and-forget writer. When routing never committed
        # (invoke_error), committed_* stay empty and breaker_stage is "unknown".
        # Import here (not at the request-path top) so nothing observability-
        # related can raise into the request before the hook's own swallow (F1).
        # The SIGNALS import is deliberately deferred into the P0-16 try block
        # below (N1): it pulls a private cross-package symbol, and an ImportError
        # here would take the AUTHORITATIVE span emit down with the best-effort
        # signal — inverting the record hierarchy.
        from .observability.store import SpanDraft, emit_span_and_rollup
        from .task_tag import SENTINEL as _TASK_TAG_SENTINEL
        from .task_tag import Source as _TaskTagSource

        routed = _routed_box.get("routed")
        target = routed.target if routed else None
        attempts = routed.attempt_facts if routed else []
        draft = SpanDraft(
            tenant_id=user.org_id,          # auth-derived; NEVER a client header
            request_id=request_id,
            span_id=(ctx.span_id if ctx else None) or request_id,
            group_id=(ctx.group_id if ctx else None),
            workflow_run_id=(ctx.workflow_run_id if ctx else None),
            model_alias=body.model,
            committed_model_id=(target.model_id if target else ""),
            committed_region=(getattr(target, "region", "") if target else ""),
            breaker_stage=(routed.breaker_stage if routed else "unknown"),
            attempts_total=len(attempts),
            targets_distinct=len({a.target for a in attempts}),
            stream=True,
            started_at_ms=_started_at_ms,
            # Read from `ctx` (resolved once at the edge), not re-read here.
            task_tag=(ctx.task_tag if ctx else _TASK_TAG_SENTINEL),
            task_tag_source=(
                ctx.task_tag_source if ctx else _TaskTagSource.ABSENT.value
            ),
        )
        emit_span_and_rollup(draft, status, acc)

        # P0-16 (learning-signals seam): a write-only routing signal for the
        # FUTURE offline evaluator. Rides the SAME at-most-once finalizer claim
        # as the span (this closure runs once), takes no second claim, and is
        # fire-and-forget (never raises/blocks; money path untouched). The
        # partial/cancel classification is derived from the SAME acc snapshot
        # semantics the store uses (saw_final_usage), NOT from acc attributes
        # that don't exist. First-event latency comes from the committed
        # attempt's record. `route_exhausted` refinement of `status` is deferred
        # with the span-status rename (needs a run_stream money-path increment).
        try:
            from .learning.signals import category_for_model, emit_signal

            saw_final = bool(getattr(acc, "saw_final_usage", False))
            # N2: dedupe targets by (model_id, region) value, not object identity
            # or hashability — always hashable, and value equality is what a
            # "distinct chain hop" means (robust even if Target ever changes).
            targets_distinct = len({
                (getattr(a.target, "model_id", ""), getattr(a.target, "region", ""))
                for a in attempts
            })
            # F3a: first-event latency belongs to the COMMITTED attempt only —
            # attempts[-1] is the success record (route_stream measures t0->first
            # peeked event = TTFB). Zero when routing never committed, so we never
            # report a failed attempt's latency under this name.
            committed_latency = (
                int(getattr(attempts[-1], "latency_ms", 0) or 0)
                if (target and attempts) else 0
            )
            # F2: chain position = number of DISTINCT chain hops ATTEMPTED before
            # the committed one. Same-target retries append extra AttemptRecords,
            # so len(attempts)-1 overcounts; targets_distinct-1 is the true hop
            # index. N5 (semantics, documented for the consumer): this counts
            # hops that produced an AttemptRecord — a breaker-open hop skipped
            # WITHOUT an attempt is not counted, so this is "attempted-hop index",
            # not "resolved-chain index". -1 == routing never committed.
            chain_position = (targets_distinct - 1) if (target and routed) else -1
            emit_signal(
                tenant_id=user.org_id,      # auth-derived; NEVER a client header
                group_id=(ctx.group_id if ctx else None) or "",
                workflow_run_id=(ctx.workflow_run_id if ctx else None) or "",
                span_id=(ctx.span_id if ctx else None) or request_id,
                category=category_for_model(body.model, target.model_id if target else ""),
                committed_model_id=(target.model_id if target else ""),
                committed_region=(getattr(target, "region", "") if target else ""),
                cost_tier=(getattr(target, "cost_tier", 0) if target else 0),
                chain_position_served=chain_position,
                status=status,
                usage_is_partial=not saw_final,
                canceled_by_client=(status == "client_disconnect" and not saw_final),
                output_tokens=int(getattr(acc, "output_tokens", 0) or 0),
                latency_first_event_ms=committed_latency,
                attempts_total=len(attempts),
                targets_distinct=targets_distinct,
                breaker_stage=(routed.breaker_stage if routed else "unknown"),
            )
        except Exception as _sig_exc:  # noqa: BLE001 — F6: never-raises stays
            # LOCAL to this block. N2a: log (guarded) so a SYSTEMATIC failure
            # (kwargs drift, import error) isn't invisible — it fails 100% of the
            # time otherwise, silently.
            try:
                logger.warning("routing_signal_block_failed", error=str(_sig_exc))
            except Exception:
                pass

        # SAAR: persist the session's routing state + fire the provable claim on
        # the SAME at-most-once finalizer claim (money-neutral, fire-and-forget).
        # Anthropic signals a tool call via stop_reason == "tool_use", so the next
        # turn's phase is derived from that. No-op when SAAR did not act.
        if sctx is not None:
            try:
                from .routing import saar as _saar
                from . import pricing as _pricing

                committed = (target.model_id if target else model_id)
                pk = getattr(tenants_repo, "pricing_key", None) or "default"
                snap = getattr(tenants_repo, "rate_snapshot", None)
                rating_version = getattr(snap, "version", None) if snap else None
                had_tool_use = str(getattr(acc, "stop_reason", "")) == "tool_use"
                warm = int(sctx.decision.warm_prefix_tokens)
                try:
                    delta = _pricing.switch_cost_delta_microusd(
                        pricing_key=pk, warm_prefix_tokens=warm
                    )
                except Exception:  # noqa: BLE001
                    delta = 0
                _saar.saar_post_settle(
                    sctx=sctx,
                    committed_model=committed,
                    response_had_tool_use=had_tool_use,
                    request_had_tool_result=_saar_req_tool_result(body),
                    warm_prefix_tokens=warm,
                    rating_version=rating_version,
                    checkout_delta_microusd=delta,
                    pricing_key=pk,
                )
            except Exception as _saar_exc:  # noqa: BLE001 — never-raises stays local.
                try:
                    logger.warning("saar_stream_finalize_failed", error=str(_saar_exc))
                except Exception:
                    pass

    class _AnthropicAdapter:
        def __init__(self):
            self.state = wire.AnthropicStreamState(model=body.model)

        def prologue(self):
            return wire.stream_prologue(self.state)

        def render_event(self, event):
            from . import _converse_types as t
            if isinstance(event, (t.Usage, t.MessageStop)):
                list(wire.render_stream_event(event, self.state))
                return ()
            return wire.render_stream_event(event, self.state)

        def epilogue(self):
            return wire.stream_epilogue(self.state)

        def error_event(self, message, error_type="api_error"):
            return wire.error_event(message, error_type)

    async for frame in _budget_flow.run_stream(
        body=body,
        model_id=model_id,
        hold=_open_hold(
            user=user, tenants_repo=tenants_repo, reservation=reservation,
            model_id=model_id, request_id=ctx.request_id if ctx else None,
            route="messages_stream", asserted_task_tag=_asserted_task_tag(ctx),
            on_finalized=_on_finalized,
        ),
        invoke_stream=_invoke,
        adapter=_AnthropicAdapter(),
    ):
        yield frame


async def _aiter_blocking_stream(
    stream: Iterator[dict[str, Any]],
) -> AsyncGenerator[dict[str, Any], None]:
    """Wrap a blocking iterator (boto3 EventStream) for use under asyncio.

    Each `next(it)` is dispatched to the default thread executor, so the
    uvicorn event loop is free to service other coroutines while the
    underlying socket waits for the next Bedrock SSE chunk. The function
    yields one event per loop iteration; when the upstream iterator
    raises `StopIteration` (i.e. Bedrock closed the stream cleanly) we
    return normally.
    """
    sentinel = object()
    it = iter(stream)

    def _next_or_sentinel() -> Any:
        # `StopIteration` cannot cross thread boundaries cleanly; convert
        # to a sentinel so the caller terminates without re-raising
        # `RuntimeError: generator raised StopIteration`.
        try:
            return next(it)
        except StopIteration:
            return sentinel

    while True:
        item = await asyncio.to_thread(_next_or_sentinel)
        if item is sentinel:
            return
        yield item


def _sse_event(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def _map_stop_reason(bedrock_reason: str) -> str:
    """Map Bedrock stop reasons to Anthropic ones."""
    mapping = {
        "end_turn": "end_turn",
        "max_tokens": "max_tokens",
        "stop_sequence": "stop_sequence",
        "tool_use": "tool_use",
        "content_filtered": "refusal",
    }
    return mapping.get(bedrock_reason, "end_turn")


# `_settle_reservation_and_log` is the alias for `mvp._pipeline.settle_reservation_and_log`
# declared near the top of this module. The implementation moved to
# `mvp/_pipeline.py` so the OpenAI Responses route shares it byte-for-byte.
