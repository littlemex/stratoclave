"""Wire-agnostic normalized form for the Bedrock Converse control core.

The route adapters (`_wire/*.py`) translate their client-facing request/response
shapes to and from these types; the control core (`_converse_core.py`) and the
budget flow (`_budget_flow.py`) speak ONLY these. Keeping the normalized form a
faithful projection of the Bedrock Converse API means the core needs zero
per-wire branching.

Nothing here touches DynamoDB, boto3, or budget math — these are plain data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class NormalizedRequest:
    """A request reduced to Converse-shaped inputs plus what reservation needs.

    `messages`/`system`/`tool_config` are already in Converse content-block shape
    so the core can hand them to `converse`/`converse_stream` unchanged. The
    reservation math reads `max_output_tokens` and `input_text_chars` (the
    adapter counts the chars — including serialized tool schemas, tool results,
    and image byte-length — so tool traffic is not systematically under-reserved).
    """

    model_alias: str  # client-facing model name (for pricing + echo)
    bedrock_model_id: str  # resolved inference-profile id
    messages: list[dict[str, Any]]  # Converse content blocks (text/image/toolUse/toolResult)
    system: Optional[list[dict[str, Any]]]  # Converse system blocks
    inference_config: dict[str, Any]  # maxTokens/temperature/topP/stopSequences
    max_output_tokens: int  # for reservation math
    input_text_chars: int  # for reservation estimate (adapter-counted)
    stream: bool
    tool_config: Optional[dict[str, Any]] = None  # Converse toolConfig {tools, toolChoice}
    # Converse additionalModelRequestFields: thinking {type, budget_tokens},
    # top_k, anthropic_beta, etc. Without this the core would silently drop
    # thinking/top_k — the same silent-drop class as the tools bug being fixed.
    # NOTE: this dataclass is not on the live request path today (the two
    # Converse-shaped routes build `kwargs` dicts directly — `mvp.anthropic.
    # _build_bedrock_kwargs` / `mvp.chat_completions._build_chat_bedrock_kwargs`
    # — rather than constructing a `NormalizedRequest`); this field is a
    # forward-looking receptacle, not itself the fix. The actual wiring for
    # `additionalModelRequestFields` is `additional_model_request_fields()`
    # below, called directly from both `_build_*_kwargs` functions.
    additional_model_request_fields: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# additionalModelRequestFields passthrough — shared by both Converse-shaped
# routes (`mvp.anthropic._build_bedrock_kwargs` and `mvp.chat_completions.
# _build_chat_bedrock_kwargs`), declared once so `/v1/messages` and
# `/v1/chat/completions` cannot drift on what this channel carries.
# ---------------------------------------------------------------------------
# Bedrock Converse validates `additionalModelRequestFields` against the
# TARGET MODEL's own request schema, not this gateway's — a key the model
# does not recognise comes back as an upstream `ValidationException` the
# caller cannot act on. That is why this is an explicit ALLOWLIST rather than
# "every unrecognised top-level field forwarded verbatim": forwarding every
# extra would turn this gateway's own forward-compatible `extra="allow"` (a
# new Anthropic/OpenAI field must not 422 the request) into a 502 the moment
# a caller sent a field the model does not also recognise under this name —
# the gateway would be converting its own forward-compatibility into an
# upstream error the caller cannot act on, exactly what `extra="allow"`
# exists to avoid.
#
# Starting set: `thinking` is the one verified missing on real Bedrock
# traffic — a `thinking`-enabled request came back with a single `text`
# block, `stop_reason: end_turn`, and no error, because nothing in either
# route ever built `additionalModelRequestFields` at all. `top_k` and
# `anthropic_beta` are the two other native Anthropic-on-Converse controls
# with no field in `inferenceConfig`/`toolConfig` to travel on instead.
#
# `cache_control` (added alongside the `_convert_system`/`_build_bedrock_kwargs`
# per-block cachePoint fix in the same change) is the Messages API's top-level
# "Automatic caching" field (Anthropic docs, "Automatic caching": a single
# `cache_control` at the request's own top level, as opposed to one placed on
# an individual `system`/`tools`/`messages` block) — a caller that relies on
# it instead of per-block breakpoints got the same silent drop `thinking` did,
# because nothing read `body.cache_control` at all before this. Bedrock
# Converse's own equivalent is this exact same key inside
# `additionalModelRequestFields` (AWS docs, "Automatic caching" example:
# `additionalModelRequestFields={"cache_control": {"type": "ephemeral"}}`), so
# forwarding the value verbatim is enough — there is no sub-schema to sanitize
# the way `thinking`'s `_sanitize_thinking` narrows Anthropic's wider shape.
ADDITIONAL_MODEL_REQUEST_FIELD_KEYS: tuple[str, ...] = (
    "thinking", "top_k", "anthropic_beta", "cache_control",
)

#: `thinking` produces output the caller must be able to read back, so it is
#: forwarded only because both routes render reasoning: `/v1/chat/completions` as
#: `reasoning_content` / `reasoning_details`, and `/v1/messages` as the Messages
#: API's own `thinking` / `redacted_thinking` blocks. A wire added later that
#: cannot render reasoning must not forward it (C13.1): billing a caller for
#: thinking tokens it never receives is worse than declining the parameter.

#: Every top-level Anthropic Messages request field this gateway has an opinion about, and
#: WHAT it does with it. A total classification rather than a list to remember appending
#: to, because the defect this closes was a field documented as forwarded and never sent:
#: `thinking` was accepted by the request model, named in that model's own comment as
#: something "we forward to Bedrock", and dropped, because nothing built
#: `additionalModelRequestFields` at all.
#:
#: A list of forwarded fields would not have caught that -- `thinking` WAS on such a list,
#: in prose. What catches it is that `forwarded` is a claim a test can execute: build the
#: payload and look. `accepted_and_unused` is executable in the other direction, so a
#: change that starts forwarding one of those must move it here first rather than silently
#: widening what reaches the model.
#:
#: `read_by_name` is a field the builder consumes into a specific Converse key
#: (`inferenceConfig`, `toolConfig`, `messages`, `system`) rather than passing through.
#:
#: This does not and cannot enumerate every field Anthropic will ever ship -- `extra="allow"`
#: exists so a new one does not 422. It enumerates the ones this gateway claims to handle,
#: which is the set a claim can be false about.
FIELD_DISPOSITION: dict[str, str] = {
    # forwarded verbatim inside additionalModelRequestFields (both routes render
    # what `thinking` produces)
    "thinking": "forwarded",
    "top_k": "forwarded",
    "anthropic_beta": "forwarded",
    "cache_control": "forwarded",
    # consumed into a named Converse key
    "model": "read_by_name",
    "messages": "read_by_name",
    "system": "read_by_name",
    "max_tokens": "read_by_name",
    "temperature": "read_by_name",
    "top_p": "read_by_name",
    "stop_sequences": "read_by_name",
    "stream": "read_by_name",
    "tools": "read_by_name",
    "tool_choice": "read_by_name",
    # accepted so a new SDK field does not 422, and genuinely not acted on. Moving one out
    # of this group is a deliberate widening of what reaches the provider.
    "metadata": "accepted_and_unused",
    "service_tier": "accepted_and_unused",
}

FORWARDED_FIELDS: frozenset[str] = frozenset(
    k for k, v in FIELD_DISPOSITION.items() if v == "forwarded"
)
ACCEPTED_AND_UNUSED_FIELDS: frozenset[str] = frozenset(
    k for k, v in FIELD_DISPOSITION.items() if v == "accepted_and_unused"
)


# `thinking`'s own sub-fields this gateway forwards, because Bedrock validates
# `additionalModelRequestFields` against the TARGET MODEL's schema (see the
# module comment above `ADDITIONAL_MODEL_REQUEST_FIELD_KEYS`) and that schema
# is narrower than the Anthropic Messages API's own `thinking` object.
#
# `type` ("enabled" / "disabled" / "adaptive"), `budget_tokens`, and `display`
# ("summarized" / "omitted" / "updates" / "titles") are all real, currently-used
# Anthropic Messages API fields (https://platform.claude.com/docs/en/build-with-
# claude/thinking/reference/configuration, checked 2026-12-23) -- `display` is
# even the model's OWN DEFAULT on Claude Opus/Sonnet 5.6 ("omitted"), so a
# caller setting it to "summarized" to get readable reasoning text back is
# ordinary use, confirmed live: `{"type": "adaptive", "display": "summarized"}`
# reaches Bedrock and returns 200 against the real deployment.
#
# `block_binding` is NOT in this allowlist. It is an Anthropic-native-API-only
# sub-field (prompt-cache consistency across thinking blocks, gated behind the
# `thinking-binding-controls-2026-08-01` beta on Anthropic's own API) that
# Bedrock Converse rejects outright: opencode-ai@1.19.6 sends it unconditionally
# for Claude Opus 5.6, and forwarding it verbatim made Bedrock reject the WHOLE
# request with a generic `ValidationException: The provided request is not
# valid` -- confirmed on real Bedrock traffic, then isolated to this one
# sub-field by direct `curl` against `/v1/messages` (see
# `test_thinking_block_binding_stripped.py`).
#
# This is an ALLOWLIST of what Bedrock documents, not a denylist of
# `block_binding` by name, so the next Anthropic-only `thinking` sub-field a
# client SDK adds before this gateway has seen it is handled the same way --
# at the cost of a legitimate Anthropic field this allowlist has not caught up
# with being silently dropped instead of forwarded. `_sanitize_thinking` logs
# every key it drops (name only, never the value) so that gap is observable
# rather than a second version of this exact bug.
_THINKING_SUBFIELD_ALLOWLIST: frozenset[str] = frozenset({"type", "budget_tokens", "display"})


def _sanitize_thinking(value: Any) -> Any:
    """Drop `thinking` sub-fields Bedrock Converse's own schema does not define.

    Only acts on a `dict`; a non-dict `thinking` is a caller shape error this
    function has no opinion about and passes through unchanged, so it reaches
    the same place it always did (Bedrock itself rejects it) rather than a
    new code path this fix invented.
    """
    if not isinstance(value, dict):
        return value
    dropped = sorted(k for k in value if k not in _THINKING_SUBFIELD_ALLOWLIST)
    if dropped:
        # Key names only -- `value[key]` can be a caller-controlled nested
        # object (e.g. `block_binding`'s own dict) and must not reach logs.
        logger.warning("thinking_subfield_dropped", dropped_keys=dropped)
    return {k: v for k, v in value.items() if k in _THINKING_SUBFIELD_ALLOWLIST}


#: Review finding on the `cache_control` forwarding above: a per-block
#: cachePoint this gateway builds (`_convert_content_blocks`/`_convert_system`/
#: the tools loop in `_build_bedrock_kwargs`) always emits `{"type": "default"}`
#: with no `ttl` -- Bedrock's own default when `ttl` is absent is the 5-minute
#: cache, confirmed live (AWS docs, "Supported models ... Regions ... Explicit
#: caching limits": "If no `ttl` value is provided, the default 5-minute
#: caching behavior applies."). Forwarding a caller's top-level `cache_control`
#: VERBATIM would let a caller request `"ttl": "1h"` through this one channel
#: only, while every per-block checkpoint in the SAME request stays pinned to
#: 5m -- two real problems, not one: Anthropic's own pricing charges a 1-hour
#: cache WRITE at 2x the base input rate versus a 5-minute write's 1.25x, and
#: this gateway's cache-token billing was built and reviewed only against the
#: 5-minute case (every cachePoint this gateway has ever emitted before this
#: fix was a 5-minute one); and Bedrock requires any longer-TTL checkpoint to
#: be ordered BEFORE every shorter-TTL one in the same request, which a
#: caller's own system/tools 5-minute checkpoints followed by an automatic
#: 1-hour one would violate. Stripping `ttl` here keeps EVERY cachePoint this
#: gateway emits, however it reaches Converse, on the one TTL its billing was
#: built for -- a caller that wants `ttl: "1h"` needs a deliberate follow-up
#: that updates the per-block emitters AND the billing rate lookup together,
#: not a tier this one allowlist entry quietly opens on its own.
_CACHE_CONTROL_SUBFIELD_ALLOWLIST: frozenset[str] = frozenset({"type"})


def _sanitize_cache_control(value: Any) -> Any:
    """Drop `cache_control` sub-fields this gateway's billing does not yet
    price (today: `ttl`). Same shape as `_sanitize_thinking` above.

    Only acts on a `dict`; a non-dict `cache_control` is a caller shape error
    this function has no opinion about and passes through unchanged.
    """
    if not isinstance(value, dict):
        return value
    dropped = sorted(k for k in value if k not in _CACHE_CONTROL_SUBFIELD_ALLOWLIST)
    if dropped:
        logger.warning("cache_control_subfield_dropped", dropped_keys=dropped)
    return {k: v for k, v in value.items() if k in _CACHE_CONTROL_SUBFIELD_ALLOWLIST}


def rejected_thinking_type(
    thinking_types: Optional[tuple[str, ...]], thinking: Any,
) -> Optional[str]:
    """The caller's `thinking.type`, if the target model's registry entry
    declares it does NOT accept that value; `None` if the request should
    proceed unchanged (#387).

    `thinking_types=None` (`ModelEntry.thinking_types`'s "not yet confirmed"
    state) always returns `None` here — forwarding `thinking` unvalidated,
    the same behaviour every model had before this function existed. This is
    a conservative default: a model this registry has no capability data for
    gets the pre-#387 pass-through, never a NEW, possibly-wrong rejection of
    a request Bedrock would have accepted.

    A non-`dict` `thinking` (a caller shape error with no `type` to check) or
    a `dict` with no `type` key passes through too — Bedrock itself is the
    right place to reject those, as it always has been; this function's only
    job is the ONE failure mode #387 reported: a `type` value real, live
    Bedrock traffic confirmed this exact model rejects.
    """
    if thinking_types is None or not isinstance(thinking, dict):
        return None
    t = thinking.get("type")
    if t is None or t in thinking_types:
        return None
    return t


def additional_model_request_fields(body: Any) -> Optional[dict[str, Any]]:
    """The `additionalModelRequestFields` dict for a Converse `kwargs` build, or
    `None`.

    `body` is a pydantic request model with `extra="allow"`
    (`AnthropicMessagesRequest` / `ChatCompletionsRequest`), so an allowlisted
    key the caller sent is reachable by plain `getattr` regardless of whether
    the request model DECLARES the field (`AnthropicMessagesRequest.top_k`,
    validated `ge=1, le=500`) or it only arrives as an extra (`thinking`,
    `anthropic_beta`, and `top_k` on the OpenAI-shaped route, which declares
    none of the three): pydantic v2's `extra="allow"` sets extra fields as
    real attributes on the instance, not only in `model_extra`.

    `thinking` is additionally sanitized to the sub-fields Bedrock's own
    schema defines (`_sanitize_thinking`) -- this is the one field in the
    allowlist whose VALUE is itself a dict the caller's SDK controls, so
    forwarding it verbatim forwards whatever that SDK decided to add.

    Returns `None`, never `{}`, when no allowlisted key is present, so a
    request that sends none of them produces `kwargs` byte-identical to one
    built before this function existed.
    """
    out: dict[str, Any] = {}
    for key in ADDITIONAL_MODEL_REQUEST_FIELD_KEYS:
        value = getattr(body, key, None)
        if value is not None:
            if key == "thinking":
                value = _sanitize_thinking(value)
            elif key == "cache_control":
                value = _sanitize_cache_control(value)
            out[key] = value
    return out or None


# ---------------------------------------------------------------------------
# Bedrock ValidationException → a status and message the caller can act on.
# ---------------------------------------------------------------------------
# Plain data in, plain data out — no botocore import here (see the module
# docstring: "Nothing here touches DynamoDB, boto3, or budget math"). The
# caller (`mvp.anthropic` / `mvp.chat_completions` / `mvp._budget_flow`) is the
# one that catches the exception; this function only decides what status and
# message a given (code, message) pair earns.


def bedrock_error_code(e: BaseException) -> Optional[str]:
    """`e.response["Error"]["Code"]`, or `None` if `e` does not have that shape.

    NOT `except ClientError` + `e.response["Error"]["Code"]` everywhere a
    Bedrock call is caught, because the non-streaming routes catch bare
    `Exception` (a botocore `ReadTimeoutError`/`ConnectionClosedError` is not a
    `ClientError`, and has always needed to fall through to the existing
    `502`). Those DO carry a `.response` attribute -- `HTTPClientError.__init__`
    sets it, defaulting to `None` -- so `getattr(e, "response", {}).get(...)`
    is not safe: `getattr`'s default only applies when the attribute is
    MISSING, not when it is `None`, and `None.get(...)` raises `AttributeError`
    from inside an `except` block, which turns a clean 502 into an unhandled
    500 (and, on the streaming path, can skip the settlement that was about to
    run). This checks the shape at every step instead of assuming it.
    """
    response = getattr(e, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error")
    if not isinstance(error, dict):
        return None
    code = error.get("Code")
    # The caller immediately does `.lower()` on this -- a non-string `Code`
    # (an intermediary that serialized a numeric or null code, say) must not
    # turn into an AttributeError from inside the same except block this
    # function exists to make safe. Real Bedrock always sends a string; this
    # is the same defensive-at-every-step posture as the two `isinstance`
    # checks above, applied to the one piece of this shape not yet checked.
    return code if isinstance(code, str) else None


# The exact text Bedrock sends when it cannot name the offending field -- the
# ONLY case the forwarded-fields hint below is useful rather than misleading
# (point 6, round-1 review): a `ValidationException` about prompt length, a
# malformed tool schema, or an invalid model id names its OWN field already,
# and pointing at `thinking`/`anthropic_beta` on top of that message would be
# actively wrong, not merely unhelpful.
_GENERIC_VALIDATION_MESSAGE = "The provided request is not valid"

# The two `ValidationException` shapes #372 confirmed, against live Bedrock
# Converse (`aws bedrock-runtime converse`, us-east-1, 2026-12-23 -- the same
# style of evidence `thinking.block_binding` was pinned with: a direct call
# capturing the exact message, not a guess at its vocabulary), are caused
# ENTIRELY by which `modelId` string this gateway's own routing/catalog
# chose to send. Neither can be caused by anything in the caller's request —
# callers never supply a raw Bedrock `modelId`, only an alias this gateway
# resolves through its own registry — so neither is the caller's fault to
# fix, unlike every other `ValidationException` shape below.
#
# "The provided model identifier is invalid." — fixed text, no model id
# interpolated into it: confirmed identical for three distinct bogus ids.
# Reachable only if this gateway's own registry holds a `modelId` Bedrock
# does not recognise at all.
_GATEWAY_INVALID_MODEL_ID_MESSAGE = "The provided model identifier is invalid."

# "Invocation of model ID <id> with on-demand throughput isn\u2019t
# supported. Retry your request with the ID or ARN of an inference profile
# that contains this model." — the model id is interpolated, so match the
# fixed trailing clause instead of the whole message (this also sidesteps
# matching on the apostrophe in "isn\u2019t", which Bedrock renders as a
# Unicode RIGHT SINGLE QUOTATION MARK, U+2019, not a literal `'`). Reachable
# only if this gateway's own registry sends a bare on-demand `modelId` for a
# model Bedrock serves through inference profiles ONLY (it does not support
# on-demand throughput at all) — confirmed identical across two distinct
# such inference-profile-only model ids.
_GATEWAY_NEEDS_INFERENCE_PROFILE_MARKER = (
    "Retry your request with the ID or ARN of an inference profile"
)

# What the CALLER sees for either gateway-caused shape above. Bedrock's own
# text is informative for an operator (its already-sanitized form is
# logged below -- see sanitize_exception_message() at the call site) but
# actively misleading for a caller: it literally says "retry ... with the ID
# or ARN of an inference profile," which the caller cannot act on (it does
# not control this gateway's internal model routing), and it would leak the
# internal Bedrock `modelId` string this gateway sent. A caller-facing 502
# should say only that this is not something their request can fix.
_GATEWAY_CONFIGURATION_ERROR_MESSAGE = (
    "This gateway sent Bedrock a request it rejected for a reason outside "
    "anything in your request. The failure has been logged for investigation."
)


def _is_gateway_caused_validation_failure(sanitized_message: str) -> bool:
    """True for a `ValidationException` message #372 confirmed is caused
    entirely by this gateway's own routing/catalog (see the two markers
    above), never by anything in the caller's request."""
    return (
        _GATEWAY_INVALID_MODEL_ID_MESSAGE in sanitized_message
        or _GATEWAY_NEEDS_INFERENCE_PROFILE_MARKER in sanitized_message
    )


def bedrock_client_error_status_and_message(
    *, error_code: Optional[str], sanitized_message: str, forwarded_fields: tuple[str, ...],
) -> tuple[int, str]:
    """Status code and caller-facing message for a Bedrock Converse error.

    `ValidationException` means Bedrock rejected the REQUEST, not that the
    upstream call itself failed — the caller can fix this by changing what it
    sent, which a `5xx` does not communicate. Compared case-insensitively:
    confirmed via `botocore.parsers` that a SYNCHRONOUS Converse failure (the
    one this bug produces -- Bedrock validates before any stream chunk is
    returned) always parses to the exact modeled shape name ("ValidationException"),
    but a genuinely MID-STREAM error goes through `EventStreamError`'s event-
    stream parser instead, which falls back to a raw `:error-code` header
    verbatim if the header does not match a known shape name -- a path with no
    guarantee of this casing.

    Bedrock's generic message (`"The provided request is not valid"`) does not
    name the offending field, so the best this gateway can do without guessing
    is name every field it forwarded verbatim inside `additionalModelRequestFields`
    — the one channel whose contents Bedrock validates against a schema this
    gateway never saw (`additional_model_request_fields`'s own module comment).
    `thinking.block_binding` was exactly this: a sub-field this gateway
    forwarded that Bedrock's schema did not define, surfaced as this same
    generic message until `_sanitize_thinking` started stripping it. The hint
    is withheld for any OTHER `ValidationException` message, which already
    names its own field (prompt length, a malformed tool schema, an invalid
    model id) and would be actively misleading if told to look at `thinking`
    instead.

    An invalid model id from this gateway's OWN catalog, or a model that
    needs an inference profile but was wired for on-demand use, is a gateway
    bug wearing the caller's status code — every other `ValidationException`
    shape is a genuine bad request, but these two are reachable only by this
    gateway sending Bedrock a `modelId` string its own registry got wrong, so
    they route to the same `502` every other upstream/transport failure
    does (see `_is_gateway_caused_validation_failure`), not `400`. Bedrock's
    own message for these two is logged, in its already-sanitized form, for
    an operator (it names the internal `modelId` this gateway sent and tells the reader to retry
    with an inference profile — actionable for whoever owns the catalog, not
    for the caller), while the caller gets a generic, non-leaking message
    instead (`_GATEWAY_CONFIGURATION_ERROR_MESSAGE`).

    Every other `ClientError` (throttling, access, timeout, ...) keeps the
    existing `502` — those are upstream/transport failures, not something the
    request's own content can fix.
    """
    if error_code is None or error_code.lower() != "validationexception":
        return 502, sanitized_message
    if _is_gateway_caused_validation_failure(sanitized_message):
        # Fetched fresh, not the module-level `logger` above: the exact
        # `cache_logger_on_first_use` trap #355 fixed in `_converse_core.py`
        # applies equally here, and this is new code that must not
        # reintroduce it.
        get_logger(__name__).error(
            "gateway_caused_validation_exception", bedrock_message=sanitized_message,
        )
        return 502, _GATEWAY_CONFIGURATION_ERROR_MESSAGE
    if forwarded_fields and _GENERIC_VALIDATION_MESSAGE in sanitized_message:
        hint = (
            f" (request rejected by the model; this gateway forwarded "
            f"{', '.join(forwarded_fields)} inside additionalModelRequestFields — "
            f"check these fields first, since Bedrock does not name which one failed)"
        )
    else:
        hint = ""
    # #417: Claude Code compacts and retries on "prompt is too long", the
    # Messages API's wording; Bedrock words the same refusal differently, and in
    # that wording it simply ended the turn.
    if "input is too long for requested model" in sanitized_message.lower():
        sanitized_message = f"prompt is too long: {sanitized_message}"
    return 400, f"{sanitized_message}{hint}"


@dataclass
class NormalizedResult:
    """A non-streaming Converse result the adapter renders back to its wire JSON."""

    content_blocks: list[dict[str, Any]]  # Converse output content (text + toolUse + reasoningContent)
    stop_reason: str  # Bedrock stop reason (adapter maps to its wire vocabulary)
    input_tokens: int
    output_tokens: int
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None


# ---------------------------------------------------------------------------
# StreamEvent tagged union.
# ---------------------------------------------------------------------------
# The core yields these; each adapter renders each event to its own wire SSE.
# The union MUST cover every Bedrock converse_stream event shape or a silent
# drop is recreated. Anthropic SSE is block-oriented (message_start /
# content_block_start / content_block_delta / content_block_stop /
# message_delta / message_stop); OpenAI Chat SSE is chunk-oriented
# (chat.completion.chunk with choices[].delta, tool_calls streamed as
# function.arguments fragments, terminated by data: [DONE]). Both derive from
# the same StreamEvent sequence.


@dataclass(frozen=True)
class StreamEvent:
    """Base for the tagged union. Instances are one of the subclasses below."""


@dataclass(frozen=True)
class MessageStart(StreamEvent):
    """The response has begun; no content yet."""


@dataclass(frozen=True)
class ContentBlockStart(StreamEvent):
    """A content block at `index` began. Emitted for EVERY block including text.

    Bedrock sends `contentBlockStart` only for toolUse; for text it sends a bare
    `contentBlockDelta` at a new index. The core synthesizes this on the first
    delta of a not-yet-started index so adapters never infer block boundaries.
    """

    index: int
    block_type: str  # "text" | "tool_use" | "reasoning"


@dataclass(frozen=True)
class ContentTextDelta(StreamEvent):
    index: int
    text: str


@dataclass(frozen=True)
class ContentToolUseStart(StreamEvent):
    """A toolUse block began (from Bedrock contentBlockStart.start.toolUse)."""

    index: int
    tool_use_id: str
    name: str


@dataclass(frozen=True)
class ContentToolUseDelta(StreamEvent):
    """A fragment of a toolUse block's JSON input (Bedrock delta.toolUse.input)."""

    index: int
    partial_json: str


@dataclass(frozen=True)
class ContentReasoningDelta(StreamEvent):
    """A fragment of a reasoning block (Bedrock delta.reasoningContent).

    `kind` selects which field: "text" (visible thinking), "signature" (the
    opaque signature that MUST round-trip for multi-turn thinking+tools), or
    "redacted" (redactedContent bytes, base64). Dropping any of these breaks
    thinking — the same silent-drop class as the tools bug.
    """

    index: int
    kind: str  # "text" | "signature" | "redacted"
    value: str


@dataclass(frozen=True)
class ContentBlockStop(StreamEvent):
    index: int


@dataclass(frozen=True)
class MessageStop(StreamEvent):
    """The turn ended. `stop_sequence` is the matched string when applicable;
    Converse does not return it, so it is always None here (noted, not dropped).
    """

    stop_reason: str
    stop_sequence: Optional[str] = None


@dataclass(frozen=True)
class Usage(StreamEvent):
    """Token accounting (Bedrock `metadata.usage`). Emitted before MessageStop
    in what the adapter sees, so adapters can render usage on the stop frame.
    """

    input: int
    output: int
    # `None` = the provider did not report this leg (distinct from a reported zero;
    # see `_converse_core.cache_tokens_from_usage`).
    cache_read: Optional[int] = None
    cache_write: Optional[int] = None


@dataclass(frozen=True)
class Error(StreamEvent):
    """A sanitized error the adapter renders as its wire-shaped error frame."""

    message: str


@dataclass
class UsageAccumulator:
    """Mutable running total the core fills while streaming; settle reads it.

    Tracks the last-seen stop reason and the token counts so a disconnect at any
    point settles against whatever usage was observed (zero is fine).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    # Start as "not reported": a stream that never carries a prompt-cache count must
    # not settle as though the provider had reported zero.
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    stop_reason: Optional[str] = None
    # P0-14: True once a terminal Usage event has landed. Bedrock emits usage
    # exactly once (metadata, ahead of MessageStop), so any Usage marks the
    # totals final; usage_is_partial = not saw_final_usage on disconnect.
    saw_final_usage: bool = False

    def absorb(self, event: StreamEvent) -> None:
        if isinstance(event, Usage):
            # Bedrock reports the running totals, not increments; take the latest.
            self.input_tokens = event.input or self.input_tokens
            self.output_tokens = event.output or self.output_tokens
            # `or` would treat a reported 0 as "keep the previous value"; an
            # explicit report — including zero — is what the provider said.
            if event.cache_read is not None:
                self.cache_read_tokens = event.cache_read
            if event.cache_write is not None:
                self.cache_write_tokens = event.cache_write
            self.saw_final_usage = True
        elif isinstance(event, MessageStop):
            self.stop_reason = event.stop_reason
