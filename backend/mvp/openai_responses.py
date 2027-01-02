"""OpenAI Responses API compatible endpoint.

POST /openai/v1/responses
    Accepts an OpenAI Responses-API request and forwards it to Bedrock's
    OpenAI-compatible endpoint at `bedrock-runtime.{region}.amazonaws.com/openai/v1`.
    Supports both non-streaming and `stream: true` (SSE pass-through).

GET /openai/v1/models
    Returns the OpenAI-family entries from the model registry. The shape
    mirrors OpenAI's `/v1/models` response (`{"data": [...], "object":
    "list"}`) so codex / openai SDK clients can probe model availability.

Credit semantics are identical to the Anthropic Messages route — the
shared `mvp._pipeline` module owns the reserve / settle / log flow. The
only OpenAI-specific bits in this module are:

  - request shape (Responses API: `input`, `reasoning`, `max_output_tokens`)
  - reservation multiplier driven by `reasoning.effort` (xhigh runs can
    emit 8x the output tokens of a no-effort run)
  - the OpenAI-compatible endpoint wire transport (httpx + short-lived bearer token from
    `aws-bedrock-token-generator.provide_token`)
  - SSE event-name parsing (`response.completed` → final `usage`)

All three caller authentication paths (Cognito password, Vouch-by-STS,
`sk-stratoclave-*`) reach this route through `mvp.deps.get_current_user`
and are gated by the new `responses:send` scope.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import timedelta
from typing import Any, AsyncGenerator, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.error_handler import sanitize_exception_message
from core.logging import get_logger
from dynamo import UserTenantsRepository

from . import _money, _openai_transport
from . import _responses_wire as _wire
from ._responses_wire import (  # re-exported: this module's own tests name them
    METERED_TERMINAL_TYPES as _METERED_TERMINAL_TYPES,
    ResponsesUsageShapeError,
    SSEFrameConflict,
    drain_events as _drain_events,
    parse_sse_frame as _parse_sse_frame,
    sse_event_type,
)
from . import provider_outcome as _provider_outcome
from .task_tag import asserted as _asserted_task_tag
from ._pipeline import (
    eligibility_listing_context,
    release_pool as _release_pool,
    reserve_credit,
    reserve_credit_for_model,
    settle_reservation_and_log,
)
from ._sse_keepalive import OPENAI_RESPONSES, keep_alive
from .authz import require_permission
from .deps import AuthenticatedUser, extract_model_pin, get_request_context
from .eligibility import refusal_for
from .models import ModelEntry, max_output_tokens_rejection, registry_entries, resolve_model
from .observability.context import RequestContext, response_headers as _corr_headers
from .reservation_bound import (
    assess_boundability,
    dollar_pool_bound_should_compute,
    dollar_pool_bound_state,
    survey_and_hash_openai_responses_payload,
)


logger = get_logger(__name__)
router = APIRouter(tags=["mvp-openai-responses"])


def _open_hold(*, payload: Optional[dict] = None, **kwargs) -> _money.Hold:
    """The reservation this route just took, as the object that owns ending it.

    `settle` / `release` resolve this module's globals at CALL time so a suite
    patching `settle_reservation_and_log` or `_release_pool` here still observes
    every write.

    `payload`, when given, is the canonical OpenAI-shape payload this request
    is about to send — the ONE place `provider_outcome.stamp_attempt_id` is
    called from on this route (issue #247 / hard-ceiling section 3a), so a
    future caller of `_open_hold` on this route gets the swap automatically
    just by passing `payload=`, rather than needing to remember a second
    statement after every call site (review finding: the swap used to be
    duplicated at each call site, which is exactly the shape of defect where a
    future route silently ships the placeholder instead of the real hold id).
    """
    hold = _money.Hold(
        settle=lambda **kw: settle_reservation_and_log(**kw),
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
# Feature flag — true rollback gate
# ---------------------------------------------------------------------------
# `STRATOCLAVE_CODEX_ENABLED` is checked at request time (not module load) so
# an operator can flip the flag via ECS task-definition env without
# re-importing the module. Matches the `ENABLE_WAF` / `ENABLE_ECS_EXEC`
# pattern in `iac/bin/iac.ts`.
#
# Default is TRUE. This flag exposes an OpenAI-compatible route surface, but
# it does not itself gate money or safety the way STRATOCLAVE_HARD_CEILING_GATE,
# STRATOCLAVE_UNOBSERVED_HOLDS, STRATOCLAVE_RESIDENCY, and
# STRATOCLAVE_RESERVE_PROTOCOL do: every request through this route still runs
# through the same reservation/settlement pipeline and the same pool/quota
# walls as the Anthropic route (`mvp/anthropic.py`). Defaulting this flag off
# does not make anything safer; it only makes `stratoclave codex` return a
# bare 503 for an operator who deployed this gateway and never separately
# discovered and set an extra env var, with nothing at deploy time saying so.
# Codex is one of this gateway's two supported CLIs, not an optional add-on,
# so it now ships the way the Anthropic route always has: on by default. The
# explicit opt-out remains STRATOCLAVE_CODEX_ENABLED=false (e.g. for an
# operator under strict residency, since this route's model registry pins the
# call to us-east-2/us-west-2 regardless of the deploy region — see
# `iac/lib/region-config.ts`'s residency analysis).
#
# `CODEX_ENABLED` (bare, unnamespaced) is the deprecated predecessor name.
# It is honoured as a fallback so an existing deployment does not silently
# lose the route on upgrade, but only when the new name is unset — and only
# logged once per process, since this function is read on every request.

_codex_enabled_alias_warned = False


def _shadow_tenant_pref(org_id: str):
    """The tenant's per-tenant shadow_vsr preference (True/False/None) via the
    single shared, cached, rate-limited-fail-open helper (routing.config.
    tenant_shadow_pref). Thin wrapper kept so the call site reads locally."""
    from .routing.config import tenant_shadow_pref

    return tenant_shadow_pref(org_id)


def _codex_enabled() -> bool:
    global _codex_enabled_alias_warned

    value = os.getenv("STRATOCLAVE_CODEX_ENABLED")
    if value is None:
        legacy = os.getenv("CODEX_ENABLED")
        if legacy is not None:
            value = legacy
            if not _codex_enabled_alias_warned:
                _codex_enabled_alias_warned = True
                logger.warning(
                    "codex_enabled_env_deprecated",
                    old_name="CODEX_ENABLED",
                    new_name="STRATOCLAVE_CODEX_ENABLED",
                )
    # `value if value is not None else "true"`, NOT `value or "true"`: an
    # explicit empty string on either env var name must still evaluate to
    # disabled (region-config.ts's iac-side resolver treats `''` the same
    # way — "set, evaluates to disabled" — and the two must agree on every
    # explicit value). `or` would treat `''` as falsy and silently re-enable
    # codex for an operator who explicitly set the var to nothing.
    return (value if value is not None else "true").lower() == "true"


# ---------------------------------------------------------------------------
# Request schema
# ---------------------------------------------------------------------------
# We intentionally do NOT validate the full Responses-API surface. Bedrock
# is the source of truth for what fields the upstream model accepts; we
# pass extra fields through (`extra="allow"`) and only enforce the bits
# that affect *our* invariants: model allowlist, body size, image/file
# rejection, and the reservation math inputs.

_MAX_INPUT_CHARS = 200_000          # mirrors Anthropic route's body cap
_MAX_INPUT_ITEMS = 500              # absurd-upper-bound guard
_MAX_TOTAL_INPUT_TEXT_CHARS = 200_000  # aggregate cap across list items
_MIN_RESERVATION_TOKENS_OPENAI = 8192


def _refuse_images_and_files(value: Any) -> None:
    """Refuse them as items or as `content`, however nested. A tool's `output`
    is not walked."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            if item.get("type") in ("input_image", "input_file"):
                raise ValueError("image/file inputs are not supported by this proxy (MVP)")
            pending.append(item.get("content"))


class OpenAIResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1, max_length=256)
    input: Any
    reasoning: Optional[dict[str, Any]] = None
    # #395: a pathological-input guard, not a per-model fact — see
    # `mvp.anthropic.AnthropicMessagesRequest.max_tokens`'s identical comment.
    # The real per-model check is in `create_response()` below, against
    # `mvp.models.max_output_tokens_rejection`.
    max_output_tokens: int = Field(default=4096, ge=1, le=1_000_000)
    stream: bool = False

    @field_validator("input")
    @classmethod
    def _validate_input(cls, v: Any) -> Any:
        # Reject unsupported block types up-front. Image/file inputs are
        # not blocked at the IAM layer (the OpenAI-compatible endpoint accepts them) but
        # token accounting for image tokens is not modelled by stratoclave
        # yet — letting them through would silently undercount credit.
        #
        # The per-element + aggregate length checks are belt-and-suspenders
        # against the ASGI body cap in `main.MaxBodySizeASGIMiddleware`:
        # the middleware bounds total request bytes, but a future relaxation
        # of that cap should not silently widen the per-route surface here.
        _refuse_images_and_files(v)
        if isinstance(v, str):
            if len(v) > _MAX_INPUT_CHARS:
                raise ValueError(
                    f"input exceeds maximum length of {_MAX_INPUT_CHARS} characters"
                )
            return v
        if isinstance(v, list):
            if len(v) > _MAX_INPUT_ITEMS:
                raise ValueError(
                    f"input exceeds maximum item count of {_MAX_INPUT_ITEMS}"
                )
            total_text_chars = 0
            for item in v:
                if not isinstance(item, dict):
                    continue
                content = item.get("content")
                blocks = content if isinstance(content, list) else None
                # Walk the text-bearing blocks, enforce per-block + aggregate caps.
                for block in blocks or []:
                    if isinstance(block, dict):
                        text = block.get("text", "")
                        if isinstance(text, str):
                            if len(text) > _MAX_INPUT_CHARS:
                                raise ValueError(
                                    f"input element exceeds {_MAX_INPUT_CHARS} characters"
                                )
                            total_text_chars += len(text)
                    elif isinstance(block, str):
                        if len(block) > _MAX_INPUT_CHARS:
                            raise ValueError(
                                f"input element exceeds {_MAX_INPUT_CHARS} characters"
                            )
                        total_text_chars += len(block)
                    if total_text_chars > _MAX_TOTAL_INPUT_TEXT_CHARS:
                        raise ValueError(
                            f"aggregate input text exceeds "
                            f"{_MAX_TOTAL_INPUT_TEXT_CHARS} characters"
                        )
            return v
        # Anything else (None, ints, etc.) is rejected by Bedrock; let it
        # through so the upstream error message is the canonical one.
        return v


# ---------------------------------------------------------------------------
# Reservation math
# ---------------------------------------------------------------------------
# Reasoning effort can amplify output tokens by ~8x at xhigh. Reserving
# only `max_output_tokens` would routinely under-debit and force the
# `_settle_reservation_and_log` clamp path — the multiplier is the
# pessimistic upfront debit so refunds dominate over overruns.

_REASONING_MULTIPLIERS: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 4,
    "xhigh": 8,
}


# Base64 payloads, by the item or part type that carries them. Their length says
# nothing about their tokens.
_BINARY_KEYS = {
    "input_image": "image_url",
    "image_url": "image_url",
    "image": "url",
    "computer_screenshot": "image_url",
    "image_generation_call": "result",
    "input_file": "file_data",
    "input_audio": "input_audio",
}
_BINARY_PART_CHARS = 4_800          # about 1,600 tokens at chars // 3


def _binary_part_chars(kind: str, item: dict) -> int:
    """What one image, file or audio part counts. A file may be text, so it
    grows with its decoded size; audio grows far more slowly."""
    if kind == "input_file":
        data, per_char = item.get("file_data"), 1
    elif kind == "input_audio":
        nested = item.get("input_audio")
        data = nested.get("data") if isinstance(nested, dict) else item.get("data")
        per_char = 100
    else:
        return _BINARY_PART_CHARS
    size = len(data) * 3 // 4 if isinstance(data, str) else 0
    return max(_BINARY_PART_CHARS, size // per_char)


def _input_text_chars(value: Any) -> int:
    """Characters of every string in a Responses `input`: items keep text under
    many keys, so all are counted. `encrypted_content` is opaque and is not, and
    an encoded part counts `_binary_part_chars`.

    Walked with a list rather than by recursion: the nesting is the caller's."""
    total = 0
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            total += len(item)
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            kind = item.get("type")
            binary = _BINARY_KEYS.get(kind) if isinstance(kind, str) else None
            skipped = {"encrypted_content", binary}
            if binary is not None:
                total += _binary_part_chars(kind, item)
                if kind == "input_audio":
                    skipped.add("data")
            pending.extend(v for k, v in item.items() if k not in skipped)
    return total


def _estimate_reservation_tokens(body: OpenAIResponsesRequest) -> int:
    """Estimate the upfront credit debit for a Responses request.

    Uses the same `chars // 3` heuristic as the Anthropic route for input
    tokens (BPE-free, deliberately conservative for mixed JP/EN text).
    Output budget is `max_output_tokens × reasoning_multiplier`, floored
    at `_MIN_RESERVATION_TOKENS_OPENAI = 8192` to keep tiny requests
    from racing through the floor and leaving credit unreserved on a
    runaway reasoning trace.
    """
    chars = _input_text_chars(body.input)
    instructions = getattr(body, "instructions", None)
    if isinstance(instructions, str):
        chars += len(instructions)
    tools = getattr(body, "tools", None)
    if tools:
        chars += len(json.dumps(tools, ensure_ascii=False))

    multiplier = _reasoning_multiplier(body)

    return max(
        (chars // 3) + body.max_output_tokens * multiplier,
        _MIN_RESERVATION_TOKENS_OPENAI,
    )


def _reasoning_multiplier(body: "OpenAIResponsesRequest") -> int:
    """Reasoning-effort output multiplier (1/2/4/8) for a request.

    Extracted so both the token reservation estimate and the dollar pool cost
    estimate use the same multiplier for the output leg. TOTAL and
    deterministic from the request body alone (an unrecognised/absent effort
    falls back to 1 via `.get(effort, 1)`) — docs/design/hard-ceiling.md section 3's
    "refuse rather than assume 1 where [effort_multiplier] cannot be determined
    before the call" therefore never applies to this route: there is no case
    where this function cannot produce a value before the call.
    """
    effort = "none"
    if body.reasoning:
        raw = body.reasoning.get("effort")
        if isinstance(raw, str):
            effort = raw.lower()
    return _REASONING_MULTIPLIERS.get(effort, 1)


def _build_openai_responses_payload(
    body: "OpenAIResponsesRequest",
    entry: "ModelEntry",
    *,
    stream: bool,
    tenant_id: Optional[str],
    user_id: Optional[str],
    asserted_task_tag: Optional[str],
) -> dict:
    """The exact JSON `payload` `/openai/v1/responses` sends to the OpenAI-compatible endpoint,
    extracted so it can be built ONCE, BEFORE the reserve call
    (docs/design/hard-ceiling.md section 3a: the bound must be computed over the
    canonical payload the gateway is about to send) — mirroring
    `mvp.chat_completions._build_openai_chat_payload`. Forwards the RESOLVED
    Bedrock model id, not the client-facing alias, because the endpoint only knows
    ids like "xai.grok-4.6" / "openai.gpt-5.6-sol".

    Also merges the issue #247 correlation marker into `metadata`, in the SAME
    build so it is inside what the survey below measures — see
    `provider_outcome.stamp_openai_metadata_marker` for why `sc_attempt_id` is
    a placeholder here and `stamp_attempt_id` for where it becomes real.
    Takes `tenant_id` (`user.org_id`), not the whole `user` object: a bare
    string is all this function needs, and the Responses API's OWN `user`
    body field is a different thing entirely — passing the `AuthenticatedUser`
    object through a parameter literally named `user` invited exactly that
    confusion (review finding). `tenant_id` is optional only for the
    standalone-call fallback paths that have no request in flight (e.g. a
    unit test exercising this function alone); the real route always
    supplies it.
    """
    payload = body.model_dump(exclude_none=True)
    payload["model"] = entry.bedrock_model_id
    payload["stream"] = stream
    _provider_outcome.stamp_openai_metadata_marker(
        payload, tenant_id, user_id=user_id, asserted_task_tag=asserted_task_tag)
    return payload


# ---------------------------------------------------------------------------
# the OpenAI-compatible endpoint client
# ---------------------------------------------------------------------------
# `provide_token(region=..., expiry=timedelta(seconds=900))` mints a
# short-lived bearer (15 min cap; library default is 1h with a 12h max).
# The 15-min cap is intentional: the bearer lives in the ECS task heap as
# a plain string; a smaller window bounds the blast radius after a task
# compromise. A SigV4-from-task-role migration is tracked as a P1
# follow-up — see plan's Out of scope.

_DEFAULT_TOKEN_TTL = _openai_transport.DEFAULT_TOKEN_TTL


def _openai_client(region: str) -> httpx.AsyncClient:
    """The pooled async OpenAI-transport client for `region` (see `_openai_transport`).

    Process-wide: do NOT wrap it in `async with`, which would close the shared
    connection pool out from under every other in-flight request. Auth travels
    per request via `_openai_auth`.
    """
    return _openai_transport.async_client(region)


async def _openai_auth(region: str) -> dict[str, str]:
    """The Authorization header for `region` (cached under its own TTL).

    Async because a cache miss mints, and minting must not happen on the event
    loop: see `_openai_transport.auth_headers_async`.
    """
    return await _openai_transport.auth_headers_async(region)


# ---------------------------------------------------------------------------
# Usage extraction
# ---------------------------------------------------------------------------
# the OpenAI-compatible endpoint returns Responses-API-shaped JSON. We guard against the
# Chat-Completions field names because some intermediate proxies and the
# OpenAI SDK normalise inconsistently — defaulting to 0 on missing keys
# is safer than relying on either name being present.

def _extract_usage(usage: dict[str, Any]) -> tuple[int, int]:
    """Return `(input_tokens, output_tokens)` from a usage block.

    NOT used by this route's settle any more, and must not be: it answers `(0, 0)` for
    a missing block and 0 for a missing leg, which on a money path turns a counter
    nobody read into a measured zero. The settle reads
    `mvp._responses_wire.usage_from_responses`, which raises instead. Kept because it
    is the lax reading the Chat spelling shares and its own tests name it.

    Delegates to `_openai_transport`, which accepts both the Responses and Chat
    Completions spellings — the two the OpenAI-compatible endpoint routes share one parser.
    """
    return _openai_transport.extract_usage(usage)


def _unsized_context(payload: dict) -> Optional[str]:
    """What in this request would make the provider bill input that is not in
    it, or `None`."""
    for name in ("previous_response_id", "conversation", "prompt"):
        if payload.get(name) is not None:
            return name
    if payload.get("service_tier") not in (None, "default"):
        return "service_tier"  # priced differently from what the cap charges
    if payload.get("background"):
        return "background"  # answered before its cost exists
    for tool in payload.get("tools") or []:
        # Hosted tools put their own results into the context.
        if not isinstance(tool, dict) or tool.get("type") not in ("function", "custom"):
            return "tools other than function tools"
    items = payload.get("input")
    for item in items if isinstance(items, list) else []:
        # An item that names an id and says nothing else is a reference.
        if isinstance(item, dict) and "id" in item and not (
                item.get("type") or item.get("role") or item.get("content")):
            return "item_reference"
        # So does a reasoning item that does not carry its reasoning.
        if isinstance(item, dict) and item.get("type") == "reasoning" and "id" in item \
                and not (item.get("content") or item.get("encrypted_content")):
            return "item_reference"
    pending = [items]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, dict):
            if value.get("type") == "item_reference":
                return "item_reference"
            if value.get("file_url") or value.get("file_id"):
                return "file_url or file_id"
            url = value.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            if isinstance(url, str) and not url.startswith("data:"):
                return "a remote image_url"
            pending.extend(value.values())
    return None


def _previous_response_id(body: OpenAIResponsesRequest) -> Optional[str]:
    """The `previous_response_id` this request references, if any. The Responses
    request model allows extra fields, so the continuation id (non-portable
    provider state) arrives as an extra attr / model_extra entry. Returns a
    non-empty string or None — the trigger for SAAR's provider-state lock."""
    v = getattr(body, "previous_response_id", None)
    if v is None:
        extra = getattr(body, "model_extra", None) or {}
        v = extra.get("previous_response_id")
    return v if isinstance(v, str) and v.strip() else None


def _response_id(data: dict[str, Any]) -> Optional[str]:
    """The `id` a Responses result minted (the referenceable continuation id).
    Its presence means the NEXT turn that references it must hard-lock to the
    backend that produced it (provider-state)."""
    rid = data.get("id") if isinstance(data, dict) else None
    return rid if isinstance(rid, str) and rid.strip() else None


# ---------------------------------------------------------------------------
# Error sanitization
# ---------------------------------------------------------------------------
# Both the non-streaming response body and SSE `event: error` lines are
# fed through `core.error_handler.sanitize_exception_message` before they
# reach the client. The sanitizer scrubs ARNs, account IDs, and internal
# request IDs that the OpenAI-compatible endpoint's error envelopes can include.

def _format_openai_error(resp: httpx.Response) -> str:
    """A sanitized error message from a non-2xx the OpenAI-compatible endpoint response."""
    return _openai_transport.format_error(resp)


def _sanitize_sse_error_line(line: str) -> str:
    """Sanitize an SSE `data:` line that follows an `event: error` line.

    The line is parsed as JSON, the `error.message` field is sanitized in
    place, and the line is re-encoded. On any parse failure the original
    line is returned — `sanitize_exception_message` is a regex sweep, so
    a malformed payload that bypasses parsing is still passed through it
    as a string of last resort.
    """
    if not line.startswith("data:"):
        return line
    payload_str = line[5:].lstrip()
    try:
        payload = json.loads(payload_str)
    except (json.JSONDecodeError, TypeError):
        return f"data: {sanitize_exception_message(payload_str)}"
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str):
                err["message"] = sanitize_exception_message(msg)
                payload["error"] = err
                return f"data: {json.dumps(payload, ensure_ascii=False)}"
    return line


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/openai/v1/models")
def list_openai_models(
    _user: AuthenticatedUser = Depends(require_permission("responses:send")),
) -> dict[str, Any]:
    """Return the OpenAI-family entries from the model registry the caller is
    eligible for (C8) — additive `model_family`/`profile_scope` fields per
    element, same flat `data` array, an entry the caller cannot use simply
    absent rather than present-and-marked."""
    if not _codex_enabled():
        raise HTTPException(
            status_code=503,
            detail="OpenAI Responses API is not enabled on this deployment",
        )
    tenant_cfg, user_cfg, ent_grants = eligibility_listing_context(_user)
    now = int(time.time())
    data = []
    for entry in registry_entries():
        if entry.provider != "openai":
            continue
        if refusal_for(entry, tenant_cfg=tenant_cfg, user_cfg=user_cfg,
                        grants=ent_grants,
                        key_models=getattr(_user, "key_models", None)) is not None:
            continue
        # Surface every alias as its own row so SDK clients that probe
        # for either short or fully-qualified IDs both succeed.
        for alias in entry.aliases:
            data.append(
                {
                    "id": alias,
                    "object": "model",
                    "created": now,
                    "owned_by": "stratoclave",
                    "model_family": entry.model_family,
                    "profile_scope": entry.profile_scope,
                }
            )
    return {"object": "list", "data": data}


def _saar_finalize_responses(
    sctx,
    response: Response,
    *,
    committed_model: str,
    minted_response_id: Optional[str],
) -> None:
    """Persist SAAR routing state + emit replay headers for a Responses turn.
    ``minted_response_id`` is the id THIS response actually produced (or None);
    it is stored so the next turn can only lock by echoing it back exactly.
    No-op when SAAR did not act (sctx is None). Entirely best-effort: a failure
    here never affects the response (money-neutrality + fail-open)."""
    if sctx is None:
        return
    try:
        from .routing import saar as _saar

        _saar.saar_post_settle(
            sctx=sctx,
            committed_model=committed_model,
            response_had_tool_use=False,          # Responses tool calls are a P1 concern
            request_had_tool_result=False,
            minted_response_id=minted_response_id,
        )
        for k, v in _saar.replay_headers(
            replay_id=sctx.replay_id, decision=sctx.decision,
            chosen_model=committed_model,
        ).items():
            response.headers[k] = v
    except Exception:  # noqa: BLE001 — observability/persist must never break a request.
        pass


@router.post("/openai/v1/responses")
async def create_response(
    body: OpenAIResponsesRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_permission("responses:send")),
    ctx: RequestContext = Depends(get_request_context),
):
    # P0-12: echo the correlation ids so a client can stitch calls into a run.
    corr = _corr_headers(ctx)
    response.headers.update(corr)

    # P0-15: optional VSR hard pin. wire_protocol="responses" so a pin that
    # resolves to a non-responses model is rejected (400), never misrouted.
    model_pin = extract_model_pin(request)

    if not _codex_enabled():
        raise HTTPException(
            status_code=503,
            detail="OpenAI Responses API is not enabled on this deployment",
        )

    # Allowlist check before credit reservation, mirroring the Anthropic route.
    try:
        entry = resolve_model(body.model)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_model", "message": str(e)},
        )
    if entry.kind == "embedding":
        raise HTTPException(status_code=400, detail={
            "type": "invalid_request_error",
            "message": f"model '{body.model}' is an embedding model; use /v1/embeddings",
        })
    if entry.wire_protocol != "responses":
        # The model exists but speaks a different wire protocol (e.g. a
        # Claude entry typed in by mistake). Reject rather than silently
        # routing to the wrong path.
        raise HTTPException(
            status_code=400,
            detail={
                "type": "invalid_model",
                "message": (
                    f"model '{body.model}' uses the {entry.wire_protocol} "
                    "protocol; use the matching route instead"
                ),
            },
        )

    # #395: reject a `max_output_tokens` above THIS model's own real ceiling
    # here, against the NAMED model, before any reservation is attempted —
    # mirrors `mvp.anthropic.messages`'s identical early check. Checked
    # against `entry` (the originally named model), not a cascade-resolved
    # one: the cascade re-resolve further down (`_selected`/`_sel_entry`)
    # happens AFTER the reservation, and this route builds its
    # `StreamingResponse` for `body.stream` before any hold exists to release
    # from, so a second, post-cascade check here would need restructuring this
    # route's hold lifecycle to add safely. That gap is real but currently
    # inert: no `responses`-protocol entry has a confirmed `max_output_tokens`
    # yet (the live probe found the OpenAI-compatible endpoint enforces no
    # ceiling up to 50,000,000 for every `responses` entry it could reach —
    # all but `gpt-6.3-astra`, which was throttled at every value tried and so
    # was never actually confirmed either way; see `ModelEntry
    # .max_output_tokens`), so `max_output_tokens_rejection` falls back to the
    # same flat number for every one and a cascade between two `responses`
    # entries can never disagree. "Currently" is load-bearing, same as in
    # `mvp.chat_completions`'s identical gap: an operator activating
    # `max_output_tokens` on a `responses` entry (the loader accepts this
    # today with no extra restriction for that wire protocol) would make a
    # cascade on THIS route able to under-reject from that moment on — the
    # operator action flips this from inert to live, not a code change.
    _named_ceiling, _named_message = max_output_tokens_rejection(
        entry, body.max_output_tokens, entry.bedrock_model_id, param="max_output_tokens",
    )
    if body.max_output_tokens > _named_ceiling:
        raise HTTPException(
            status_code=400,
            detail={"type": "invalid_request_error", "message": _named_message},
        )

    # SAAR pre-pass (session-aware routing). Fail-open: sctx None => pre-SAAR
    # cascade, nothing touched. This is the Responses route's provider-state
    # lock: a request carrying `previous_response_id` references non-portable
    # continuation state that lives only on the backend that minted it, so a
    # stored provider-state phase hard-locks it back to the origin model.
    sctx = None
    saar_hard = None
    saar_prefer = None
    prev_response_id = _previous_response_id(body)
    # #347: context the gateway cannot size is billed as input all the same, so
    # a dollar cap could not hold against it.
    if user.key_budget_ids:
        unsized = _unsized_context(body.model_dump(exclude_none=True))
        if unsized:
            raise HTTPException(status_code=400, detail=(
                f"a capped key cannot use {unsized}; send all input in the request"))
    try:
        from .routing import saar as _saar

        sctx = _saar.saar_pre_reserve(
            ctx=ctx,
            org_id=user.org_id,
            user_id=user.user_id,
            request_messages=[],  # Responses input is not the Converse message list
            previous_response_id=prev_response_id,
        )
        if sctx is not None:
            saar_hard = sctx.decision.hard_model
            saar_prefer = sctx.decision.prefer_model
    except Exception:  # noqa: BLE001 — SAAR must never break the request.
        sctx = None

    reservation = _estimate_reservation_tokens(body)
    _multiplier = _reasoning_multiplier(body)
    _input_est = max(reservation - body.max_output_tokens * _multiplier, 0)

    # docs/design/hard-ceiling.md section 3a: build the canonical the OpenAI-compatible endpoint payload
    # NOW, before the reserve below — SAAR only reads `body.input`/
    # `previous_response_id` above, so nothing between here and reserve can
    # mutate it. Built with the ORIGINALLY resolved `entry`; re-stamped with
    # the cascade's actual selection further down (content bytes never depend
    # on which model was selected, only this one field does — same reasoning
    # as `mvp.anthropic`/`mvp.chat_completions`).
    openai_payload = _build_openai_responses_payload(
        body, entry, stream=body.stream,
        tenant_id=getattr(user, "org_id", None),
        user_id=getattr(user, "user_id", None),
        asserted_task_tag=_asserted_task_tag(ctx),
    )

    # Hard-ceiling reservation bound (docs/design/hard-ceiling.md section 0/7b):
    # survey the canonical payload, but ONLY when enforcement might use it —
    # see `mvp.anthropic`'s identical gate. `input_image`/`input_file` are
    # already refused unconditionally by `OpenAIResponsesRequest`'s own
    # field validator (this route has no image-bounding path to exercise:
    # every request that reaches here is text-only by construction), so the
    # survey below only ever measures text and tool schemas on this route.
    # `_bound_state` is computed ONCE (mirroring `mvp.anthropic`) and reused
    # for both the refusal check and `shadow_mode` below, so the two can never
    # disagree about which of `measured`/`shadow`/`enforced` this request is
    # in — see `mvp.reservation_bound.dollar_pool_bound_state`.
    _survey = _boundability = None
    _payload_hash: Optional[str] = None
    _bound_state: Optional[str] = None
    if dollar_pool_bound_should_compute(user.org_id):
        _survey, _payload_bytes, _payload_hash = survey_and_hash_openai_responses_payload(
            openai_payload
        )
        _boundability = assess_boundability(_survey)
        _bound_state = dollar_pool_bound_state(user.org_id)
        if _boundability.refused and _bound_state == "enforced":
            raise HTTPException(
                status_code=400,
                detail={
                    "type": "unbounded_content",
                    "reason": _boundability.refusal_reason,
                    "message": (
                        "This request cannot be admitted under a budget-safe "
                        "reservation."
                    ),
                },
            )

    # Shadow VSR (litellm wedge): no external-VSR consult on this route, so let the
    # local rule judge propose a cheaper counterfactual UNLESS a real pin already
    # decides routing (a deliberate pin is not a candidate for downgrade advice —
    # Fable review-2 (a)/(d)). Dark by default + fail-open + advisory-only: no pin,
    # no response header, decision-record only. The shadow_enabled() gate is read
    # FIRST so a dark deploy does ZERO feature-extraction work on the hot path
    # (Fable review-2 (e)); shadow_vsr_decision re-checks it (defence in depth).
    _shadow_vsr = None
    if model_pin is None and saar_hard is None:
        try:
            from .vsr import shadow as _shadow
            # cheap env-only force-off before the per-tenant config read so a
            # fleet-wide dark deploy pays no lookup (Fable per-tenant review Low).
            _tenant_shadow = (None if _shadow.shadow_globally_forced_off()
                              else _shadow_tenant_pref(user.org_id))
            if _shadow.shadow_enabled(_tenant_shadow):
                _msgs = body.input if isinstance(body.input, list) else None
                _shadow_vsr = _shadow.shadow_vsr_decision(
                    requested_model=body.model,
                    tenant_shadow=_tenant_shadow,
                    features=_shadow.extract_features_openai(
                        approx_input_tokens=_input_est,
                        # The Responses API carries tools; a tool-bearing request
                        # must NOT be advised down: the cheaper counterfactual might
                        # not handle tool use, which would make the certificate lie.
                        tools=getattr(body, "tools", None), messages=_msgs),
                )
        except Exception:  # noqa: BLE001 — advisory + fail-open; never break a request.
            _shadow_vsr = None

    tenants_repo = reserve_credit_for_model(
        user,
        reservation,
        model_name=body.model,
        input_tokens_est=_input_est,
        max_output_tokens=body.max_output_tokens,
        effort_multiplier=_multiplier,
        wire_protocol="responses",
        # Hard-pin precedence: explicit client pin > SAAR provider-state lock.
        vsr_hard_model=model_pin or saar_hard,
        saar_prefer_model=saar_prefer,
        # L5-d: per-run billing attribution.
        workflow_run_id=ctx.workflow_run_id if ctx else None,
        group_id=ctx.group_id if ctx else None,
        request_id=ctx.request_id if ctx else None,
        task_tag=ctx.task_tag if ctx else None,
        task_tag_source=ctx.task_tag_source if ctx else None,
        vsr_decision=_shadow_vsr,
        # Hard-ceiling reservation bound: `_multiplier` above is this route's
        # own effort_multiplier (contract section 3: "resolve it from that
        # route's own source"), already computed and total, so no separate
        # inject-or-refuse handling is needed here.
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
    )

    # The reservation may have cascaded to a fallback model (P0-11). Invoke the
    # model actually priced/quota-charged. The cascade's servability filter only
    # ever selects a registry-resolvable `responses`-protocol model, so the
    # selection is always servable on this route (a cross-protocol / typo'd chain
    # entry is dropped before it can win). Re-resolve defensively all the same.
    _selected = getattr(tenants_repo, "selected_model", None)
    if _selected and _selected != body.model:
        try:
            _sel_entry = resolve_model(_selected)
            if _sel_entry.wire_protocol == "responses":
                entry = _sel_entry
            else:  # pragma: no cover — filtered out upstream
                logger.warning("cascade_model_wrong_protocol",
                               selected_model=_selected,
                               wire_protocol=_sel_entry.wire_protocol)
        except ValueError:  # pragma: no cover — filtered out upstream
            logger.warning("cascade_model_unresolvable", selected_model=_selected)

    # Content bytes never depend on which model was selected — only this one
    # field does — so the already-built, already-surveyed `openai_payload` is
    # re-stamped and reused below rather than rebuilt.
    openai_payload["model"] = entry.bedrock_model_id

    if body.stream:
        return StreamingResponse(
            keep_alive(
                _stream_response(body, entry, user, tenants_repo, reservation,
                                 request_id=ctx.request_id if ctx else None,
                                 asserted_task_tag=_asserted_task_tag(ctx),
                                 sctx=sctx, payload=openai_payload),
                OPENAI_RESPONSES,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **corr,
            },
        )

    # Non-streaming path. `openai_payload` was built (and surveyed) BEFORE the
    # reserve above, then re-stamped with the actually-selected model — reused
    # here rather than rebuilt (it already carries the resolved Bedrock model
    # id and `stream=False`; the OpenAI-compatible endpoint only knows ids like "xai.grok-4.6" /
    # "openai.gpt-5.6-sol", never the client-facing alias).
    payload = openai_payload
    hold = _open_hold(
        user=user, tenants_repo=tenants_repo, reservation=reservation,
        model_id=entry.bedrock_model_id,
        request_id=ctx.request_id if ctx else None, route="responses",
        payload=payload, asserted_task_tag=_asserted_task_tag(ctx),
    )
    sent = False
    try:
        client = _openai_client(entry.bedrock_region)
        auth = await _openai_auth(entry.bedrock_region)
        sent = True
        # About to reach the provider transport: from here a failure may have been
        # billed, before here it cannot have been. See `Hold.provider_call_starting`.
        hold.provider_call_starting()
        resp = await client.post(
            "/responses", json=payload, headers=auth,
            timeout=_openai_transport.nonstream_timeout(),
        )
    except asyncio.CancelledError:
        # A client that gives up mid-request. There is no `finally` on this path
        # and `except Exception` does not see this, so without the branch the hold
        # would be left for the reaper — and if the request was already on the wire
        # it may have been billed, which is the measured expensive case.
        ending = (
            hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED)
            if sent else hold.claim_not_submitted()
        )
        if ending is not None:
            ending.detached()
        raise
    except httpx.HTTPError as e:
        # A transport failure is not evidence that nothing was billed: a read
        # timeout is the measured expensive case. The hold asks the classifier.
        # `awaited()` because this route is async: the write is blocking boto3 and
        # must not run on the event loop, where it would freeze every co-located
        # stream.
        ending = hold.claim_unobserved(exc=e)
        if ending is not None:
            await ending.awaited()
        raise HTTPException(
            status_code=502,
            detail=f"Bedrock OpenAI error: {sanitize_exception_message(str(e))}",
        )
    except Exception as e:
        ending = hold.claim_unobserved(exc=e)
        if ending is not None:
            await ending.awaited()
        raise

    if resp.status_code >= 400:
        # 401/403 mean OUR bearer was rejected. Dropping it here is what keeps a
        # dead credential from being served to every request in this region for
        # the rest of the token's life.
        if resp.status_code in (401, 403):
            _openai_transport.invalidate_token(entry.bedrock_region, auth)
        ending = hold.claim_unobserved(status_code=resp.status_code)
        if ending is not None:
            await ending.awaited()
        # Map upstream 4xx to our 502 (the client did not directly cause
        # this — it's a downstream/IAM/region issue from the proxy's
        # perspective). 4xx-vs-5xx upstream classification is left to the
        # error message after sanitisation.
        raise HTTPException(
            status_code=502,
            detail=f"Bedrock OpenAI error: {_format_openai_error(resp)}",
        )

    # A 200 whose body will not parse means the model RAN and we cannot read what
    # it did — neither a settle nor a free failure. Letting the exception escape
    # would strand the hold and the pool slot until the reaper.
    # A 200 whose usage block will not parse is the same case as a body that will not
    # parse: the model RAN and we cannot read what it did. `_responses_settled_usage`
    # raises rather than reporting a zero for an unread counter, which is what puts this
    # on the unobserved path instead of settling a charge nobody measured.
    try:
        data = resp.json()
        settled = _responses_settled_usage(data.get("usage"))
    except Exception as e:  # noqa: BLE001
        ending = hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED)
        if ending is not None:
            await ending.awaited()
        raise HTTPException(
            status_code=502,
            detail=f"malformed upstream response: {sanitize_exception_message(str(e))}",
        )
    ending = hold.claim_settle(settled)
    if ending is not None:
        await ending.awaited()
    # SAAR post-settle: persist the session's routing state. A minted response id
    # marks non-portable continuation state, so the NEXT turn that references it
    # hard-locks to this backend (provider-state). Emit replay headers. Best-
    # effort throughout — never affects the response.
    _saar_finalize_responses(
        sctx, response, committed_model=entry.bedrock_model_id,
        minted_response_id=_response_id(data),
    )
    return data


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------

async def _stream_response(
    body: OpenAIResponsesRequest,
    entry: ModelEntry,
    user: AuthenticatedUser,
    tenants_repo: UserTenantsRepository,
    reservation: int,
    request_id: Optional[str] = None,
    *,
    asserted_task_tag: Optional[str],
    sctx=None,
    payload: Optional[dict] = None,
) -> AsyncGenerator[bytes, None]:
    """Stream the Responses-API SSE feed back to the caller.

    Implementation note — why bytes, not lines
    -----------------------------------------
    The previous version of this generator iterated the upstream stream
    via ``resp.aiter_lines()`` and re-emitted each line with a single
    ``"\\n"`` appended. That was fragile in two ways the codex CLI hit
    in the wild ("stream closed before response.completed"):

      1. ``aiter_lines`` discards the original line terminator (``\\n``,
         ``\\r\\n``, or ``\\r``) and there is no guarantee that the
         upstream's blank-line event boundaries survive a re-emit that
         always adds exactly one ``\\n`` per line. Clients expect a
         literal blank line (``\\n\\n``) between events; if even one
         boundary collapses, the SSE parser stalls until the connection
         drops, surfacing as the "stream closed" error.
      2. The Responses API splits long JSON payloads onto multiple
         ``data:`` lines per the SSE spec — the parser is supposed to
         join them with ``\\n`` and then JSON-decode the whole thing.
         The line-by-line parse used here for usage extraction missed
         every multi-line ``response.completed`` event, which silently
         settled with usage=(0, 0).

    The fix is to switch to byte-level pass-through with an
    event-boundary buffer:

      - chunks are appended to a buffer and the buffer is scanned for
        ``\\n\\n`` / ``\\r\\n\\r\\n`` event terminators;
      - each completed event is emitted *as the bytes the upstream
        sent* (preserving terminator, line endings, and any comment
        lines), with the only exception being ``event: error`` events
        which are still rebuilt through the sanitizer;
      - the same completed event is parsed in-memory to recover the
        ``response.completed`` usage block (concatenating multi-line
        data per the SSE spec).
    """
    # One value, not two ints: the cache legs have to reach every settle site below or
    # the stream charges the cached portion of its prompt at the full input rate.
    # Spelled out rather than `_money.Usage()` so this is visibly the same "nothing
    # observed yet" state the three sites built from two zeroes before.
    settled = _money.Usage(input_tokens=0, output_tokens=0)
    # Whether a terminal event ever handed us a usage block we could READ. Separate from
    # `settled` being all-zero, because a model that answered nothing and a model whose
    # counters we could not parse are different facts and only one of them may be
    # settled. Without this flag the post-loop `claim_settle` charges a measured zero
    # for a stream whose terminal frame was unreadable, contradicted itself, or never
    # arrived -- exactly what the parser refuses to do, undone one layer up.
    terminal_usage_observed = False
    # `sent`: the upstream request was started, so a charge may exist.
    # `provider_responded`: at least one event came back (see claim_stream_interrupted).
    sent = False
    provider_responded = False

    if payload is None:
        # Standalone-call fallback (e.g. a caller/test exercising this
        # generator in isolation, pre-reserve survey never having run): build
        # it here exactly as the route used to. The real route path always
        # supplies `payload` pre-built (via `_build_openai_responses_payload`),
        # so this branch is never taken there. Built BEFORE `_open_hold`
        # below so the placeholder it carries can be swapped for the real
        # hold id in the same place the non-streaming path does it.
        payload = _build_openai_responses_payload(
            body, entry, stream=True,
            tenant_id=getattr(user, "org_id", None),
            user_id=getattr(user, "user_id", None),
            asserted_task_tag=asserted_task_tag,
        )

    hold = _open_hold(
        user=user, tenants_repo=tenants_repo, reservation=reservation,
        model_id=entry.bedrock_model_id, request_id=request_id,
        route="responses_stream", payload=payload, asserted_task_tag=asserted_task_tag,
    )
    # The provider continuation id the stream actually minted (from
    # response.completed). None unless a real completed event carried one — so a
    # cut / errored / id-less stream arms NO provider-state lock (Fable review §2).
    minted_id: Optional[str] = None

    client = _openai_client(entry.bedrock_region)
    try:
        try:
            auth = await _openai_auth(entry.bedrock_region)
            sent = True
            # About to reach the provider transport; see the non-streaming path.
            hold.provider_call_starting()
            async with client.stream(
                "POST", "/responses", json=payload, headers=auth,
            ) as resp:
                if resp.status_code >= 400:
                    if resp.status_code in (401, 403):
                        _openai_transport.invalidate_token(entry.bedrock_region, auth)
                    # Read the body so the sanitizer has something to chew on.
                    body_text = (await resp.aread()).decode("utf-8", "replace")
                    sanitized = sanitize_exception_message(body_text[:500])
                    # Server-side audit: also log the upstream status +
                    # sanitized message so we can diagnose stream
                    # failures from the backend logs (the SSE error
                    # event reaches the client but their TUI usually
                    # only surfaces "stream disconnected").
                    logger.warning(
                        "bedrock_openai_stream_4xx_5xx",
                        status_code=resp.status_code,
                        region=entry.bedrock_region,
                        model_id=entry.bedrock_model_id,
                        message=sanitized,
                    )
                    # Claim before the frame goes out: a client closing on this
                    # very frame would otherwise run the `finally` and end the hold
                    # as a disconnect instead of as the refusal it is.
                    ending = hold.claim_unobserved(status_code=resp.status_code)
                    yield _sse_event(
                        "error",
                        {
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": f"Bedrock OpenAI error: {sanitized}",
                            },
                        },
                    )
                    if ending is not None:
                        await ending.awaited()
                    return

                buffer = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    buffer.extend(chunk)
                    for raw_event in _drain_events(buffer):
                        out_bytes, usage, ev_id = _handle_sse_event(raw_event)
                        # Read what the event carried BEFORE handing it to the
                        # caller. A client that closes on the `response.completed`
                        # frame would otherwise be settled against the zero this
                        # loop had not yet updated — the usage was in our hands and
                        # we would have charged nothing for it.
                        if usage is not None:
                            settled = usage
                            terminal_usage_observed = True
                        if ev_id is not None:
                            minted_id = ev_id
                        if out_bytes:
                            provider_responded = True
                        yield out_bytes

                # Flush any trailing bytes that were not terminated
                # by a blank line. the OpenAI-compatible endpoint (or any hop in
                # between) sometimes closes the chunked-transfer
                # body before the final `\\n\\n` is flushed —
                # that's the exact symptom of the codex
                # "stream closed before response.completed" report.
                # If the buffer still contains an SSE-shaped event
                # (an `event:` and/or `data:` line), append a
                # blank-line terminator so the client's SSE parser
                # actually fires the terminal event before tearing
                # down the connection. We only synthesize the
                # terminator when one is missing — well-formed
                # streams flow through unchanged.
                if buffer:
                    trailing = bytes(buffer)
                    out_bytes, usage, ev_id = _handle_sse_event(trailing)
                    if ev_id is not None:
                        minted_id = ev_id
                    if usage is not None:
                        settled = usage
                        terminal_usage_observed = True
                    if out_bytes:
                        provider_responded = True
                        if not (
                            out_bytes.endswith(b"\n\n")
                            or out_bytes.endswith(b"\r\n\r\n")
                        ) and (
                            b"event:" in out_bytes or b"data:" in out_bytes
                        ):
                            # Choose the line ending the upstream
                            # already used; default to `\n` if we
                            # cannot tell. This keeps the byte
                            # mix consistent with what the client
                            # has been parsing all along.
                            if b"\r\n" in out_bytes:
                                if out_bytes.endswith(b"\r\n"):
                                    out_bytes = out_bytes + b"\r\n"
                                else:
                                    out_bytes = out_bytes + b"\r\n\r\n"
                            else:
                                if out_bytes.endswith(b"\n"):
                                    out_bytes = out_bytes + b"\n"
                                else:
                                    out_bytes = out_bytes + b"\n\n"
                            logger.warning(
                                "bedrock_openai_stream_unterminated_final_event",
                                region=entry.bedrock_region,
                                model_id=entry.bedrock_model_id,
                                note=(
                                    "upstream closed before final "
                                    "blank-line terminator; "
                                    "synthesizing one to unblock "
                                    "the SSE client"
                                ),
                            )
                        yield out_bytes
                    buffer.clear()
        except httpx.HTTPError as e:
            # Claimed BEFORE the error frame goes out: a client closing on that
            # frame runs the `finally`, which would otherwise end the hold as a
            # disconnect instead of as the interruption this branch decided on.
            # `provider_responded` is the caller's own fact — the usage block is the
            # last event, so the counts cannot answer whether the provider answered.
            ending = hold.claim_stream_interrupted(
                settled,
                provider_responded=provider_responded, sent=sent, exc=e,
            )
            yield _sse_event(
                "error",
                {
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": (
                            f"Bedrock OpenAI error: "
                            f"{sanitize_exception_message(str(e))}"
                        ),
                    },
                },
            )
            if ending is not None:
                await ending.awaited()
            return

        if terminal_usage_observed:
            ending = hold.claim_settle(settled)
        else:
            # The stream ran to a clean close and we cannot say what it did: no terminal
            # event arrived, or its usage would not parse, or the frame contradicted
            # itself. The model ran, so this is not a zero charge -- it is an unobserved
            # outcome and the ceiling stays held. The same reading the discovery probe
            # gives the identical condition, so the two cannot disagree about the case
            # that matters most.
            logger.error(
                "responses_stream_closed_without_readable_usage",
                extra={"model_id": entry.bedrock_model_id},
            )
            ending = hold.claim_unobserved(state=_provider_outcome.SUBMITTED_UNSETTLED)
        if ending is not None:
            await ending.awaited()
        # SAAR post-settle (stream): persist routing state, storing the ACTUAL
        # response id the stream minted (from response.completed) — NOT a fixed
        # True. A stream that errored / was cut / minted no id stores minted_id=
        # None, so the next turn arms NO provider-state lock (Fable review §2: no
        # false lock). Replay headers can't be added post-hoc to an already-
        # flushed SSE response, so only the phase persist runs here.
        if sctx is not None:
            try:
                from .routing import saar as _saar

                _saar.saar_post_settle(
                    sctx=sctx,
                    committed_model=entry.bedrock_model_id,
                    response_had_tool_use=False,
                    request_had_tool_result=False,
                    minted_response_id=minted_id,
                )
            except Exception:  # noqa: BLE001 — best-effort, never breaks the stream.
                pass
    finally:
        # Defensive: if the generator was closed mid-stream (client drop,
        # cancellation), still end the hold so the reservation does not leak. An
        # ending that already ran makes this a no-op, and awaiting in a closing
        # async generator is unsafe, so the claimed write is detached.
        hold.close(
            settled,
            sent=sent, provider_responded=provider_responded,
        )


# ---------------------------------------------------------------------------
# SSE event-buffer helpers
# ---------------------------------------------------------------------------
# These exist so the proxy can preserve the upstream's exact SSE framing
# while still inspecting the (possibly multi-line) `data:` payload of
# selected events. They are intentionally lenient: any bytes that fail to
# decode as UTF-8 still flow back to the client unchanged — the parse path
# only triggers a rewrite for `event: error` events whose `data:` is valid
# JSON, and only triggers a usage read for `response.completed` events.


def _responses_settled_usage(usage_block: Any) -> _money.Usage:
    """The billable legs of a `/responses` usage block, for `claim_settle`.

    Raises `ResponsesUsageShapeError` for a block it cannot read. The caller must treat
    that as an unobserved outcome, never as a zero charge.
    """
    return _responses_settled_usage_from(_wire.usage_from_responses(usage_block))


#: The one mapping from the wire's `Usage` to the ledger's, shared with the discovery
#: probe (`mvp._responses_wire.ledger_usage`). It exists because the cache counts on this
#: endpoint are SUBSETS of `input_tokens` while `mvp.pricing.rate_usage` sums its four
#: legs independently, so passing the raw `input_tokens` beside a cache count billed the
#: cached portion twice -- 9,925 tokens at the full input rate on a measured 9,927-token
#: prompt whose whole prefix went to cache. Aliased rather than re-implemented: a probe
#: verdict is a claim about what THIS settle will bill.
_responses_settled_usage_from = _wire.ledger_usage


def _handle_sse_event(
    raw: bytes,
) -> tuple[bytes, Optional[_money.Usage], Optional[str]]:
    """Process one fully-buffered SSE event.

    Returns the bytes to forward to the client (usually `raw` itself —
    we are byte-transparent by default), the ledger-ready `Usage` of a metered
    terminal event (or `None`, which the caller must read as unobserved and never
    as a zero), and the minted `response_id` from that same event (or None). The id is
    captured ONLY from `response.completed` — never from an error/failed/
    partial event — so the provider-state lock is armed only when a real,
    referenceable continuation was actually produced (Fable review §2: no
    false lock on a stream that errored / was cut / minted no id).

    The only event whose bytes we rewrite is `event: error`: its
    `data:` payload is JSON-decoded, `error.message` is sanitized, and
    the rebuilt frame replaces the original. This preserves the
    sanitizer guarantee for ARNs / account IDs in upstream errors
    (see test_openai_responses_credit.py::test_sse_error_event_sanitized_before_yield).
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # Bedrock-the OpenAI-compatible endpoint's stream is documented as UTF-8; if a chunk
        # somehow violated that we still want to forward it verbatim
        # rather than drop the frame. The codex parser will handle the
        # decode error itself.
        return raw, None, None

    event_name, data_payload = _parse_sse_frame(text)

    # One detector, shared with the discovery probe: see
    # `_responses_wire.terminal_usage_from_frame`. It reads the event type from the
    # payload as well as from the `event:` line, because this upstream sends no
    # `event:` lines at all -- which is why this route read usage off no streamed
    # response ever. `usage` is `None` for a non-terminal frame, a frame that
    # contradicts itself, and a terminal whose counters will not parse; the settle
    # decision below must treat `None` as unobserved, never as zero.
    terminal = _wire.terminal_usage_from_frame(raw)
    usage: Optional[_money.Usage] = (
        _responses_settled_usage_from(terminal.usage)
        if terminal.usage is not None else None)
    minted_id: Optional[str] = terminal.response_id

    # The SAME effective type the usage branch above resolves, not the raw `event:`
    # line. This upstream sends no `event:` lines, so keying the sanitiser on one left
    # it dead for exactly the transport it was written for: a data-only
    # `{"type": "error", ...}` frame was forwarded verbatim, and the redaction
    # guarantee for ARNs and account ids held only for a frame shape this endpoint
    # does not produce. `error` and `response.failed` are both error-shaped terminals
    # a client must not receive unsanitised.
    # `is_error_shaped()` rather than a type comparison: a frame whose `event:` line and
    # payload `"type"` disagree resolves to NO type, and comparing against one would let
    # such a frame through unsanitised -- an error payload carrying an ARN or an account
    # id, forwarded to the client verbatim. The wire treats "I could not tell what this
    # is, and one source said error" as error-shaped, which is the safe reading for
    # redaction.
    if terminal.is_error_shaped():
        # A-03-sse: when the upstream error payload does not match the
        # expected JSON shape (`{"error": {"message": "..."}}`) the
        # sanitizer returns None, and previously we forwarded the raw
        # bytes as-is — defeating the redaction guarantee for ARNs /
        # account IDs. Fall back to a regex sweep over the entire data
        # payload (or the raw frame, if data was missing) so callers
        # never see an unsanitized error event.
        sanitized = (
            _sanitize_error_payload(data_payload)
            if data_payload is not None
            else None
        )
        if sanitized is not None:
            return f"event: error\ndata: {sanitized}\n\n".encode("utf-8"), usage, minted_id
        fallback = data_payload if data_payload is not None else text
        scrubbed = sanitize_exception_message(fallback)
        return (
            f"event: error\ndata: {json.dumps({'error': {'message': scrubbed}}, ensure_ascii=False)}\n\n"
        ).encode("utf-8"), usage, minted_id

    return raw, usage, minted_id


def _sanitize_error_payload(data_payload: str) -> Optional[str]:
    """Sanitize `error.message` inside an SSE error data payload.

    Returns the rebuilt JSON string on success, or `None` if there was
    nothing to sanitize and the caller should pass the original bytes
    through unchanged. A parse failure also returns `None` — the raw
    event is then forwarded verbatim and the regex sweep that
    `core.error_handler.sanitize_exception_message` performs at log
    time still applies on the server side.
    """
    try:
        obj = json.loads(data_payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    err = obj.get("error")
    if not isinstance(err, dict):
        return None
    msg = err.get("message")
    if not isinstance(msg, str):
        return None
    err["message"] = sanitize_exception_message(msg)
    obj["error"] = err
    return json.dumps(obj, ensure_ascii=False)


def _sse_event(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")
