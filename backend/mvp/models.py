"""Model registry for the Bedrock proxy.

Maps client-facing model identifiers to Bedrock model IDs and metadata
required to route a request: which provider (anthropic / openai), which
Bedrock region, and which wire protocol the route handler should speak.

The legacy `_MAPPING` dict and `resolve_bedrock_model()` shim are preserved
for backward compatibility with `mvp.anthropic` and any external imports
during the migration window. New code should call `resolve_model()` and
read `ModelEntry` fields directly.

The set of allowed models is enumerated explicitly: any client-supplied
model ID outside this list is rejected with HTTP 400 by the route layer
before credit reservation. Unsupported models would otherwise reach
Bedrock with no token-accounting policy attached.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import threading
import time

from core.logging import get_logger

from .rates import no_duplicate_keys as _no_duplicate_keys
from .pricing_feeds.dimensions import (
    _GEO_PROFILE_PREFIXES as _RECOGNISED_GEO_ID_PREFIXES,
    _GLOBAL_PROFILE_PREFIX as _RECOGNISED_GLOBAL_ID_PREFIX,
)
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Literal, NoReturn, Optional

logger = get_logger(__name__)


# The literal this module and well_known.py fall back to absent a
# `DEFAULT_BEDROCK_MODEL` override. Named separately from `DEFAULT_MODEL`
# below so well_known.py imports THIS constant instead of repeating the
# literal -- the two Python call sites can no longer drift from each other by
# a forgotten edit. Still kept in sync by hand with
# iac/lib/region-config.ts::DEFAULT_BEDROCK_MODEL_FALLBACK and
# cli/src/mvp/config.rs::DEFAULT_MODEL_FALLBACK / cli/src/client.rs::DEFAULT_MODEL
# (TypeScript and Rust, so not importable from here); must be a `general`-access
# registry entry -- see `test_model_allowlist.py`'s check on `DEFAULT_MODEL` below.
DEFAULT_MODEL_FALLBACK = "us.anthropic.claude-opus-5-6"

# MVP default for the Anthropic Messages route. OpenAI route uses its own
# default sourced from `DEFAULT_CODEX_MODEL` env, resolved at the CLI/CDK layer.
# Same env var, same model, as well_known.py::_DEFAULT_CLI_MODEL_FALLBACK, so a
# deployment that never sets DEFAULT_BEDROCK_MODEL resolves requests against
# the same model the CLI was told to advertise.
DEFAULT_MODEL = os.getenv("DEFAULT_BEDROCK_MODEL", DEFAULT_MODEL_FALLBACK)


# #395: the flat `max_tokens`/`max_output_tokens` ceiling every model was
# validated against before `ModelEntry.max_output_tokens` existed. Kept as the
# FALLBACK for any entry whose real ceiling is not yet confirmed (see that
# field's docstring) — not a per-model fact, just the pre-#395 behaviour,
# preserved so an unconfirmed entry does not regress. Read only through
# `max_output_tokens_ceiling()` / `max_output_tokens_rejection()`; nothing
# should compare against this constant directly.
UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING = 65536


# The distinct `profile_scope` value for an entry with no inference profile at all
# (nvidia, qwen: IAM grants their exact foundation-model ARN, not a profile ARN).
# A DISTINCT sentinel rather than reusing "us" — labelling a profile-less entry "us"
# would quietly redefine `profile_scope` from "which inference profile" to
# "jurisdiction of execution", which is a different field wearing the same name.
NO_PROFILE_SCOPE = "no_profile"
# GovCloud's real ARN prefix is "us-gov." (confirmed against
# `pricing_feeds.dimensions.unknown_profile_prefix`: it recognises "us-gov." and
# refuses bare "gov."), but the registry's own scope vocabulary spells the value
# "gov" — there is no "us-gov" scope, and "us"/GovCloud are different geographies
# that happen to share two letters. This is the one name that does not fall out of
# stripping a recognised prefix's trailing dot, so it is named explicitly instead of
# guessed at.
_GOV_ID_PREFIX = "us-gov."
# The (profile_scope token -> id prefix) mapping, DERIVED from
# `pricing_feeds.dimensions`'s own recognised prefixes rather than retyping them: a
# second, hand-written vocabulary is exactly the drift this registry's fields exist
# to prevent (C2's rationale for `model_family`, applied to scope tokens). If
# `dimensions.py` starts recognising a new prefix, it becomes a valid `profile_scope`
# value here with no further edit; if it drops one, this dict silently shrinks with
# it — both properties a hand-copied tuple would not have.
_PROFILE_SCOPE_ID_PREFIXES: dict[str, str] = {
    ("gov" if prefix == _GOV_ID_PREFIX else prefix[:-1]): prefix
    for prefix in _RECOGNISED_GEO_ID_PREFIXES
}
_PROFILE_SCOPE_ID_PREFIXES["global"] = _RECOGNISED_GLOBAL_ID_PREFIX
# Every value `profile_scope` may declare: every geography `dimensions.py`
# recognises an inference-profile prefix for (today: jp, us, eu, apac, gov, au, ca),
# plus "global" (UNBOUNDED — routes to every supported region, `us` is three
# regions and never one), plus `NO_PROFILE_SCOPE` for the no-profile case above.
_PROFILE_SCOPES = frozenset(_PROFILE_SCOPE_ID_PREFIXES) | {NO_PROFILE_SCOPE}
# PR2's own read of the vocabulary above: a tenant/user `profile_scopes` axis
# (C9) accepts exactly the values a registry entry's `profile_scope` may
# declare, and it is exposed here rather than restated in `admin_routing.py`
# so the two can never enumerate a different set of "known" scopes.
PROFILE_SCOPES: frozenset[str] = _PROFILE_SCOPES
# Geographies a jurisdiction-bounded entry may declare in `jurisdiction`: every
# profile_scope value that IS a bounded geography. Excludes "global" (unbounded by
# definition — never a jurisdiction, which is the whole point of C14) and
# `NO_PROFILE_SCOPE` (not a geography at all). Derived from `_PROFILE_SCOPES` rather
# than listed a third time, so adding a geography to one cannot silently leave it
# out of the other.
_JURISDICTIONS = _PROFILE_SCOPES - {"global", NO_PROFILE_SCOPE}
_ACCESS_LEVELS = frozenset({"general", "entitlement_required"})
# The one `profile_scope` value that is NOT bounded to a geography: `global`
# routes to every supported region, where every other declared value (including
# `NO_PROFILE_SCOPE` — bound to a single declared region, still not "everywhere")
# is bounded to something narrower. Named here, once, so C14's mixing check and
# anything else that needs "is this scope unbounded" read the same literal.
GLOBAL_PROFILE_SCOPE = "global"


def check_scope_set_not_mixed_bounded_unbounded(scopes: Iterable[str]) -> None:
    """C9/C14 — refuse a `profile_scopes` set that names both the unbounded
    `global` scope and a bounded one.

    `global` routes to every supported region; every other `profile_scope`
    value is bounded (to a geography, or — `NO_PROFILE_SCOPE` — to one declared
    region). A set naming both reads like "Japan, or cheap" and MEANS "Japan, or
    anywhere on earth": the control fails open through its cheapest member.
    `{us}` alone and `{global}` alone are both fine; only the mix is refused.

    Raises `ValueError` naming every bounded member found alongside `global`;
    returns `None` on success. Called from `admin_routing.py`'s write-time
    validator for both the tenant and the user axis — the SAME function, so a
    tenant's set and a user's set can never be checked by two different ideas
    of "bounded".
    """
    scope_set = set(scopes)
    if GLOBAL_PROFILE_SCOPE not in scope_set:
        return
    bounded = sorted(scope_set - {GLOBAL_PROFILE_SCOPE})
    if bounded:
        raise ValueError(
            f"a scope set may not name both {GLOBAL_PROFILE_SCOPE!r} and a "
            f"bounded scope ({', '.join(bounded)}); "
            f"{{{', '.join(bounded)}, {GLOBAL_PROFILE_SCOPE}}} reads as a "
            f"geography restriction but MEANS 'that geography, or anywhere on "
            f"earth' — the control would fail open through its cheapest member"
        )


# `model_family` syntax: lowercase ascii letters/digits in segments joined by a single
# '.' or '-', matching the same alphabet the registry's own aliases already use
# (`claude-opus-5`, `gpt-5.6-sol`, `grok-4.6`). Rejected rather than folded into this
# shape on load — coercing a mixed-case or malformed value would let "the same family,
# spelled differently" through as two families, which is exactly the ambiguity C2/C10
# depend on `model_family` not having.
_MODEL_FAMILY_RE = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$")


@dataclass(frozen=True)
class EmbeddingSpec:
    """What an embedding model accepts, and how its input is bounded."""

    dimensions: tuple[int, ...]
    default_dimensions: int
    max_chars_per_input: int
    # Added to each input's byte length in the reservation bound, for the tokens
    # a model adds of its own.
    bound_overhead_tokens: int
    # None: the model takes no `input_type`. Otherwise one of these is required.
    input_types: Optional[tuple[str, ...]] = None
    # Self-hosted only (`served_by="vllm"`). `revision` is the pinned model
    # commit, `max_input_tokens` the input length the server refuses beyond, and
    # `tokens_per_second` the endpoint's measured throughput.
    revision: Optional[str] = None
    max_input_tokens: Optional[int] = None
    tokens_per_second: Optional[int] = None


@dataclass(frozen=True)
class ModelEntry:
    """A single allowed model entry.

    `aliases` is the set of client-facing identifiers (Anthropic SDK names,
    short codex-style names, raw Bedrock IDs) that map to this entry.
    `bedrock_region` is asymmetric on purpose. For `wire_protocol="responses"` it
    is authoritative: each model on the OpenAI-compatible endpoint is offered in specific regions
    (us-east-2 / us-west-2). For `"messages"` it is advisory — the Converse chain
    is built from the deployment's region policy (`routing.chains`), so a Converse
    model must be offered there or it should not be registered.
    `wire_protocol` selects the route handler: `messages` → `mvp.anthropic`,
    `responses` → `mvp.openai_responses`.
    """

    provider: Literal["anthropic", "openai", "xai", "google", "nvidia", "qwen", "amazon",
                      "intfloat"]
    bedrock_model_id: str
    bedrock_region: str
    aliases: tuple[str, ...]
    wire_protocol: Literal["messages", "responses", "embeddings"]
    # `pricing_key` names the row in the pricing table (and the built-in
    # default rate table in `mvp.pricing`) used to convert this model's token
    # counts into micro-USD for dollar-denominated budgets. Models that share
    # a price tier share a key (e.g. all Opus 4.x → "opus"). It is decoupled
    # from `bedrock_model_id` so that re-pricing a tier does not require
    # touching every registry entry.
    pricing_key: str = "default"
    # Hybrid serving (P0). "bedrock" (default) == today. "vllm" means this
    # model is served by a self-hosted, internal OpenAI-compatible vLLM
    # endpoint keyed by `endpoint_key` (resolved against an operator allowlist,
    # never a URL). A vLLM entry is only servable when HYBRID_SERVING_ENABLED
    # is on AND the key is in the allowlist; its pricing fields are an
    # operator-set micro-USD cost-recovery rate, and its cache rates MUST be 0
    # (vLLM reports no Bedrock cache-token split). Enforced at registry load.
    served_by: Literal["bedrock", "vllm", "semantic-router"] = "bedrock"
    endpoint_key: Optional[str] = None
    # The id the PRICE APIs know this model by, when it differs from the id the
    # gateway invokes. Both price sources key on the provider's own id — the
    # agreement API rejects an inference-profile-prefixed id outright, and the Price
    # List embeds the billed id in its usage types — and the billed spelling is not
    # always derivable: `qwen.qwen3-next-80b-a3b` is billed as `...-a3b-instruct`.
    # Declared rather than inferred, because the alternative is a prefix match that
    # cannot tell a variant of the same model from a different, dearer one (`xai.grok-4`
    # would swallow every `xai.grok-4.6` row). Absent means "strip the inference-profile
    # prefix and use that", which is right for every current entry but one.
    price_model_id: Optional[str] = None
    # SR integration (option B). A "semantic-router" entry is a VIRTUAL pool
    # entry: it names the SR pool (`sr_pool_ref`) rather than a concrete model,
    # and it is used ONLY as a candidate-chain / reservation entry point. It is
    # NEVER a charge-of-record model — at settle the real model that SR executed
    # is normalized from the router-replay evidence and charged at the ledger's
    # snapshot price. `virtual=True` marks entries that must never appear as the
    # billed model. No registry entry uses these yet (SR ships dark); they are
    # the seam types the SR adapter fills in a later substep.
    virtual: bool = False
    sr_pool_ref: Optional[str] = None
    # Which geography a request to this entry is pinned to at the inference-profile
    # layer — see `NO_PROFILE_SCOPE` above for the full contract. Declared, never
    # parsed from `bedrock_model_id`. Defaults to "us" only for direct construction
    # by callers that predate this field (every current test fixture); the JSON
    # loader treats it as required and never falls back to this default.
    profile_scope: str = "us"
    # The model identity a `profile_scope` varies WITHOUT varying: two entries
    # sharing a `model_family` are the same model reachable through different
    # scopes. See `_MODEL_FAMILY_RE` for its syntax. `None` here only for the same
    # backward-compatibility reason as `profile_scope`'s default — the loader
    # requires it.
    model_family: Optional[str] = None
    # "general" (every entry shipped before entitlement existed — grandfathered) or
    # "entitlement_required" (PR2 gates it on a tenant grant). PR1 validates this
    # value but does not read it on any request path.
    access: str = "general"
    # Whether `profile_scope` bounds this entry to a geography. Never defaulted to
    # True by the loader — assuming it is what makes `global` look like a
    # jurisdiction — but defaults to False here so a direct-construction caller
    # that never mentions it gets the unbounded reading rather than an invented one.
    jurisdiction_bounded: bool = False
    # The geography `profile_scope` bounds this entry to. Present iff
    # `jurisdiction_bounded` is True; PR2's policy reads this, PR1 only validates it.
    jurisdiction: Optional[str] = None
    # Every region a call through this entry, made from `bedrock_region`, can be
    # served in, as Bedrock reports it (`GetInferenceProfile`'s destination model
    # ARNs for a profile; just `bedrock_region` for a direct id). `("*",)` when a
    # destination is the region-less ARN of a `global.` profile. None when never
    # recorded: such an entry is served exactly as before with no inference
    # boundary and is left out with one (`mvp.inference_boundary`).
    inference_regions: Optional[tuple[str, ...]] = None
    # Which `thinking.type` values THIS model's own Converse/InvokeModel schema
    # accepts — confirmed live against real Bedrock traffic (#387): the 5.x
    # Opus/Sonnet generation accepts `adaptive` and rejects `enabled` with a
    # `ValidationException` (Sonnet 5.5 also accepts `between_tools`, per
    # the Thinking configuration docs — platform.claude.com/docs/en/build-
    # with-claude/thinking/reference/configuration); the 4.5-generation
    # models (Opus 4.5, Sonnet 4.5, Haiku 4.5) are the opposite — `enabled`
    # and `disabled` only, `adaptive` is rejected as "not supported on this
    # model". Bedrock validates `additionalModelRequestFields.thinking`
    # against the TARGET MODEL's own schema (see the module comment on
    # `ADDITIONAL_MODEL_REQUEST_FIELD_KEYS` in `_converse_types.py`), so this is
    # a per-model fact, not a per-deployment or per-request one. Only models
    # with a row in `defaults/models.json` carry this field at all — a model
    # served ONLY through the dynamic discovery/activation path, with no row
    # in this file, gets `thinking_types=None` (unvalidated pass-through)
    # regardless of whether it has been live-probed, until it is added here;
    # that gap is tracked separately and is not this field's job to close.
    # Opus 5.5, Opus 5.6 and Sonnet 5.6 were exactly this case until they
    # gained a row here and were live-probed in turn: all three accept only
    # `adaptive`, rejecting `enabled` AND `disabled` both — unlike Opus 5,
    # which accepts `adaptive` and `disabled`.
    # `None` means "not yet confirmed for this entry" — the route layer forwards
    # `thinking` unvalidated in that case, the same pass-through behaviour every
    # entry had before this field existed, rather than guessing a model's
    # capability and risking a FALSE rejection of a request Bedrock would have
    # accepted. Populating this is what lets a caller's wrong `thinking.type` be
    # rejected with a 400 before any SSE bytes go out, instead of the generic,
    # mid-stream `ValidationException` #387 reported.
    #
    # A `served_by="vllm"` entry loaded through the JSON registry never gets
    # `None` here, and never gets anything it declared itself either —
    # `_parse_entry` rejects the key outright and `_parse_thinking_types`
    # always computes `("disabled",)` for that `served_by`, because there is
    # no Bedrock-equivalent downstream validator for a self-hosted endpoint
    # to fall back on; see that function's own docstring. (A `ModelEntry`
    # built directly by a caller that predates this field, as every current
    # test fixture does, still gets the dataclass default below.)
    thinking_types: Optional[tuple[str, ...]] = None
    # The real ceiling THIS model's own Bedrock schema enforces on `max_tokens`
    # (Converse `inferenceConfig.maxTokens`) / `max_output_tokens` (the
    # OpenAI-compatible endpoint's Responses surface) — #395. Before this field existed every
    # model shared one flat Pydantic `le=65536` regardless of its own real
    # ceiling, which is both too low for several Claude 5.x-generation models
    # (Claude Code 2.1.348's own `max_tokens` default for `claude-sonnet-5` is
    # 128000 — higher than the flat cap — so every such call 422'd before any
    # model output) and an invented fact for any model whose real ceiling
    # nobody had actually checked.
    #
    # For a Converse (`wire_protocol="messages"`) model, Bedrock's own
    # `ValidationException` states the exact ceiling in its message ("The
    # maximum tokens you requested exceeds the model limit of N") — confirmed
    # live (`converse`, us-east-1, 2026-12-23) by requesting an absurdly high
    # `maxTokens` against every US-scoped family in this file and reading the
    # number back out of the rejection, then separately confirming the
    # boundary both ways (`N` accepted, `N+1` rejected) for EVERY directly-
    # probed entry, not a sample of them -- except three non-Anthropic ones
    # (`us.amazon.ergo-1.0`, `nvidia.nemotron-super-3-120b`,
    # `qwen.qwen3-next-80b-a3b`) where `N+1`'s rejection is still the
    # authoritative evidence for the number itself, but `N` did not cleanly
    # succeed on retry for a reason unrelated to the ceiling's correctness
    # (throttling, a backend error, or, for Qwen, a different Bedrock error
    # about shared context length rather than output size) -- see each such
    # entry's own `notes` for exactly what was observed. The `ap-northeast-1`
    # (`jp.*`) and `global.*` siblings of an already-probed US entry were NOT
    # independently probed in their own region/scope — their value is
    # inherited from the sibling that was (see each such entry's own `notes`
    # field for which one), on the assumption that one Anthropic model has one
    # real ceiling regardless of which Bedrock endpoint serves it; this is
    # recorded honestly rather than claimed as independently confirmed. Six
    # Claude 3.x / Opus-4 families could not be probed this way at all —
    # Bedrock now answers `ResourceNotFoundException` ("this model version has
    # reached the end of its life") for every one of them — so their ceiling
    # stays unconfirmed rather than guessed from a generation that is no
    # longer servable.
    #
    # For an OpenAI-compatible-Responses (`wire_protocol="responses"`) model, the
    # same probe found NO enforced ceiling: the endpoint accepted
    # `max_output_tokens: 50_000_000` with a normal `200` and a completed
    # response for every family that was not already throttled for an
    # unrelated reason (`gpt-6.3-astra` returned `429 rate_limit_exceeded` at
    # every value tried, including the pre-existing 65536 default — an
    # account/model throttle unrelated to request size, not a ceiling). There
    # is therefore no live-confirmable number to put here for any `responses`
    # entry today.
    #
    # `None` means "not yet confirmed" — the route layer falls back to
    # `UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING` (the same flat number every
    # model was validated against before this field existed), so an
    # unconfirmed entry's behaviour does not regress; it simply has not yet
    # gained a model-specific number. See `max_output_tokens_ceiling()`.
    #
    # A `served_by="vllm"` entry loaded through the JSON registry can never be
    # `None` here — `_parse_entry` requires it at load time. (A `ModelEntry`
    # built directly by a caller that predates this field still gets the
    # dataclass default below.) `UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING` is a
    # Bedrock fact (the flat cap every model shared before #395), not a
    # property of an arbitrary self-hosted server; silently inheriting it
    # would let the gateway admit a request the real endpoint was never
    # going to be able to serve. The value an operator sets here is an
    # OUTPUT-only ceiling, not `--max-model-len` (which bounds prompt plus
    # output together) — see `_parse_entry`'s own check for why conflating
    # the two is wrong.
    max_output_tokens: Optional[int] = None
    # Present exactly when `wire_protocol` is "embeddings".
    embedding: Optional[EmbeddingSpec] = None

    @property
    def kind(self) -> Literal["chat", "embedding"]:
        """Derived from `wire_protocol`, so the two cannot disagree."""
        return "embedding" if self.wire_protocol == "embeddings" else "chat"


# Source of truth: an external JSON document, not a Python literal. Operators add
# models by editing data and redeploying — no code change, no Python syntax to get
# wrong, and the file is reviewable as a table. The default lives next to this
# module; STRATOCLAVE_MODEL_REGISTRY_PATH points at a different one.
#
# The registry is still fully validated at import: a malformed or self-inconsistent
# document raises here rather than surfacing as a mysterious 400 (or, worse, a
# request routed to a model with no accounting policy) on the hot path.
_REGISTRY_FILENAME = "defaults/models.json"
_SUPPORTED_SCHEMA_VERSION = 1

if TYPE_CHECKING:
    from .inference_boundary import Exclusion

_PROVIDERS = frozenset({"anthropic", "openai", "xai", "google", "nvidia", "qwen", "amazon",
                        "intfloat"})
_WIRE_PROTOCOLS = frozenset({"messages", "responses", "embeddings"})
_SERVED_BY = frozenset({"bedrock", "vllm", "semantic-router"})
# `notes` is documentation carried in the data; it has no runtime effect.
_ENTRY_FIELDS = frozenset({
    "provider", "bedrock_model_id", "bedrock_region", "aliases", "wire_protocol",
    "pricing_key", "served_by", "endpoint_key", "virtual", "sr_pool_ref", "notes",
    "price_model_id", "profile_scope", "model_family", "access",
    "jurisdiction_bounded", "jurisdiction", "inference_regions", "thinking_types",
    "max_output_tokens", "embedding",
})
# Every `thinking.type` value Anthropic's Messages API defines today (checked
# against https://platform.claude.com/docs/en/build-with-claude/thinking/reference/configuration,
# 2026-12-23). A registry entry's `thinking_types` may only name values from
# this set — a typo here would silently manufacture a wrong capability claim
# (accepting a value Bedrock rejects, or rejecting one it accepts) rather than
# failing the load.
_THINKING_TYPE_VALUES = frozenset({"enabled", "adaptive", "disabled", "between_tools"})
# `pricing_key` is required rather than defaulted. Defaulting a typo to "default"
# charges the model at the `default` rate, and `default` is NOT an upper bound — the
# fable tier is priced above it — so a mistyped key can under-charge.
# `$comment` is the document's own prose; the rest is structure.
_DOC_FIELDS = frozenset({"schema_version", "models", "$comment"})
_REQUIRED_FIELDS = ("provider", "bedrock_model_id", "bedrock_region", "aliases",
                    "wire_protocol", "pricing_key", "profile_scope", "model_family",
                    "access", "jurisdiction_bounded")
_STRING_FIELDS = ("provider", "bedrock_model_id", "bedrock_region", "wire_protocol",
                  "pricing_key", "endpoint_key", "sr_pool_ref", "notes",
                  "price_model_id", "profile_scope", "model_family", "access",
                  "jurisdiction")
# Regions where the OpenAI-compatible surface serves these models. `bedrock_region` is AUTHORITATIVE
# for a responses entry — that is where the prompt goes — so a typo'd region must not
# reach the transport, which would fail with a confusing connection error at best.
#
# Deliberately a STATIC fact about the service, not a deployment setting. In
# particular it is NOT read from OPENAI_BEDROCK_REGIONS: that variable is a
# display-only hint, and `tests/test_openai_region_residency_contract.py` pins that
# it must never move a registry region, because the IaC residency analysis
# (`iac/lib/region-config.ts`) reads the registry and ignores the variable. Making
# the variable load-bearing here would silently invalidate that analysis. Residency
# policy is enforced there; this check only rejects a region the endpoint does not have.
# Per the model cards: the OpenAI and xAI families are offered in us-east-2/us-west-2,
# and Gemma 4 adds us-east-1 and eu-central-1. Union of the two, because this check
# only rejects a region the endpoint does not serve at all — which model is offered where is
# the entry author's business.
_OPENAI_ENDPOINT_REGIONS = frozenset({"us-east-1", "us-east-2", "us-west-2", "eu-central-1"})


def _refuse_an_embedding_default(registry: tuple[ModelEntry, ...]) -> None:
    defaults = {DEFAULT_MODEL, os.getenv("DEFAULT_CODEX_MODEL")}
    for entry in registry:
        if entry.kind == "embedding" and defaults & {entry.bedrock_model_id, *entry.aliases}:
            raise ValueError(
                f"{entry.bedrock_model_id!r} is an embedding model and cannot be "
                f"the default chat model")


def _refuse_a_borrowed_pricing_key(registry: tuple[ModelEntry, ...]) -> None:
    """A self-hosted embedding model is priced by a row of its own. A chat model's
    key, `vllm` or `default` would give it a price nobody set for it."""
    taken = {"vllm", "default"} | {e.pricing_key for e in registry if e.kind == "chat"}
    for entry in registry:
        if entry.kind == "embedding" and entry.served_by == "vllm" and entry.pricing_key in taken:
            raise ValueError(
                f"self-hosted embedding model {entry.bedrock_model_id!r} needs a "
                f"pricing_key of its own, not {entry.pricing_key!r}")


def _validate_registry(registry: tuple[ModelEntry, ...]) -> None:
    """Fail fast at import time on an incoherent registry. Currently enforces
    the hybrid-serving (vLLM) invariants so a mis-authored vLLM entry cannot
    ship: a vLLM entry MUST name an `endpoint_key` (the opaque allowlist token
    — never a URL) and MUST price its cache tokens at 0 (vLLM reports no
    Bedrock cache-token split, so any nonzero cache rate would be dead pricing
    that also biases SAAR's warm-prefix delta). Cache rates are validated
    lazily against the pricing module to avoid an import cycle at module load."""
    _refuse_an_embedding_default(registry)
    _refuse_a_borrowed_pricing_key(registry)
    for entry in registry:
        if getattr(entry, "served_by", "bedrock") != "vllm":
            continue
        if not entry.endpoint_key:
            raise ValueError(
                f"vLLM model entry '{entry.bedrock_model_id}' must set endpoint_key"
            )


def registry_path() -> str:
    """Path of the registry document actually in effect."""
    override = os.getenv("STRATOCLAVE_MODEL_REGISTRY_PATH")
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _REGISTRY_FILENAME)


def _fail(path: str, message: str) -> NoReturn:
    raise ValueError(f"model registry {path}: {message}")


def _parse_entry(path: str, index: int, raw: object) -> ModelEntry:
    where = f"models[{index}]"
    if not isinstance(raw, dict):
        _fail(path, f"{where} must be an object, got {type(raw).__name__}")
    unknown = sorted(set(raw) - _ENTRY_FIELDS)
    if unknown:
        # Loud rather than ignored: a typo'd key is otherwise a silently dropped
        # setting (e.g. "region" instead of "bedrock_region").
        _fail(path, f"{where} has unknown field(s) {unknown}; allowed: {sorted(_ENTRY_FIELDS)}")
    for field in _REQUIRED_FIELDS:
        if field not in raw:
            _fail(path, f"{where} is missing required field {field!r}")
        if raw[field] in (None, "", [], {}):
            _fail(path, f"{where} has an empty required field {field!r}")
    for field in _STRING_FIELDS:
        value = raw.get(field)
        # Truthiness is not a type check: `"bedrock_region": 123` would otherwise
        # pass here and fail much later inside boto3.
        if value is not None and not isinstance(value, str):
            _fail(path, f"{where}.{field} must be a string, got {type(value).__name__}")
    virtual = raw.get("virtual", False)
    # `bool(...)` would read the string "false" as True, and `virtual` is the flag
    # that keeps an entry from ever being a charge-of-record model.
    if not isinstance(virtual, bool):
        _fail(path, f"{where}.virtual must be a JSON boolean, got {virtual!r}")
    profile_scope = raw["profile_scope"]
    if profile_scope not in _PROFILE_SCOPES:
        _fail(path, f"{where}.profile_scope {profile_scope!r} not in {sorted(_PROFILE_SCOPES)}")
    model_family = raw["model_family"]
    if not _MODEL_FAMILY_RE.match(model_family):
        _fail(path, f"{where}.model_family {model_family!r} must match "
                    f"{_MODEL_FAMILY_RE.pattern!r} (lowercase letters/digits, "
                    f"'.'/'-' separated)")
    access = raw["access"]
    if access not in _ACCESS_LEVELS:
        _fail(path, f"{where}.access {access!r} not in {sorted(_ACCESS_LEVELS)}")
    jurisdiction_bounded = raw["jurisdiction_bounded"]
    # Same reasoning as `virtual` above: a truthy non-bool ("false" as a JSON
    # string) must not silently become True.
    if not isinstance(jurisdiction_bounded, bool):
        _fail(path, f"{where}.jurisdiction_bounded must be a JSON boolean, got "
                    f"{jurisdiction_bounded!r}")
    jurisdiction = raw.get("jurisdiction")
    if jurisdiction_bounded:
        if not jurisdiction:
            _fail(path, f"{where} is jurisdiction_bounded, so it must name its "
                        f"jurisdiction")
        if jurisdiction not in _JURISDICTIONS:
            _fail(path, f"{where}.jurisdiction {jurisdiction!r} not in {sorted(_JURISDICTIONS)}")
    elif jurisdiction is not None:
        # Not silently ignored: a jurisdiction alongside jurisdiction_bounded=false
        # is a contradiction, not a harmless extra fact, and the strict loader's
        # whole point is to catch exactly this shape of typo.
        _fail(path, f"{where} sets jurisdiction {jurisdiction!r} but "
                    f"jurisdiction_bounded is false")
    # Cross-check ONLY (see `_PROFILE_SCOPE_ID_PREFIXES`): the id prefix is never
    # the source of truth for profile_scope, but where bedrock_model_id STARTS WITH
    # a RECOGNISED inference-profile prefix, the scope that prefix names must agree
    # with what was declared. Matched through the MAPPING, not by comparing the id's
    # first dot-segment to the scope token directly — "gov"'s real ARN prefix is
    # "us-gov.", not "gov.", so segment-equality can never match a real GovCloud id
    # and would wrongly accept a fabricated "gov.___" one. This is the cheapest
    # defect detector available for e.g. a `global.`-prefixed id declared "us".
    id_prefix_token = next(
        (token for token, prefix in _PROFILE_SCOPE_ID_PREFIXES.items()
         if raw["bedrock_model_id"].startswith(prefix)),
        None,
    )
    if id_prefix_token is not None and id_prefix_token != profile_scope:
        _fail(path, f"{where}.profile_scope is {profile_scope!r} but "
                    f"bedrock_model_id {raw['bedrock_model_id']!r} starts with "
                    f"{_PROFILE_SCOPE_ID_PREFIXES[id_prefix_token]!r}, which names "
                    f"scope {id_prefix_token!r}; the prefix is not the source of "
                    f"truth but a recognised one must still agree with the "
                    f"declared scope")
    if raw["provider"] not in _PROVIDERS:
        _fail(path, f"{where}.provider {raw['provider']!r} not in {sorted(_PROVIDERS)}")
    if raw["wire_protocol"] not in _WIRE_PROTOCOLS:
        _fail(path, f"{where}.wire_protocol {raw['wire_protocol']!r} not in {sorted(_WIRE_PROTOCOLS)}")
    if raw["wire_protocol"] == "responses" and raw.get("served_by", "bedrock") == "bedrock":
        if raw["bedrock_region"] not in _OPENAI_ENDPOINT_REGIONS:
            _fail(path, f"{where}.bedrock_region {raw['bedrock_region']!r} is not a region where "
                        f"the OpenAI-compatible endpoint serves {sorted(_OPENAI_ENDPOINT_REGIONS)}; a responses entry's "
                        f"region is authoritative — that is where the prompt goes")
    served_by = raw.get("served_by", "bedrock")
    if served_by not in _SERVED_BY:
        _fail(path, f"{where}.served_by {served_by!r} not in {sorted(_SERVED_BY)}")
    aliases = raw["aliases"]
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
        _fail(path, f"{where}.aliases must be a non-empty list of non-empty strings")
    if len(set(aliases)) != len(aliases):
        _fail(path, f"{where}.aliases repeats an alias: {aliases}")
    # A virtual entry stands for a semantic-router pool rather than a model. Without
    # both of these it would look like an ordinary billable entry, and `virtual` is
    # the only thing keeping it from becoming a charge of record.
    if virtual:
        if served_by != "semantic-router":
            _fail(path, f"{where} is virtual, so served_by must be 'semantic-router', got {served_by!r}")
        if not raw.get("sr_pool_ref"):
            _fail(path, f"{where} is virtual, so it must name the pool it stands for in sr_pool_ref")
    elif raw.get("sr_pool_ref"):
        _fail(path, f"{where} sets sr_pool_ref but is not virtual")
    # An id whose first segment looks like an inference-profile prefix this build does not
    # know cannot be priced: the price APIs reject a prefixed id, and stripping an unknown
    # prefix on a guess mangles a bare id whose second dot is a version number
    # (`xai.grok-4.6`). Either outcome ends with the model on the bundled floor for as long
    # as nobody notices, so the entry has to say which id the price APIs know it by.
    if served_by == "bedrock" and not raw.get("price_model_id"):
        from .pricing_feeds.dimensions import unknown_profile_prefix

        unknown = unknown_profile_prefix(raw["bedrock_model_id"])
        if unknown:
            _fail(path, f"{where}.bedrock_model_id starts with {unknown!r}, which is not a "
                        f"known inference-profile prefix. Set price_model_id to the id the "
                        f"price APIs know this model by; guessing which segment to strip "
                        f"silently prices the model at the bundled floor")
    # Checked here as well as in `_validate_registry` so the message names the file
    # and the entry index; a self-hosted entry without an endpoint key would otherwise be
    # routed as if it were Bedrock.
    if served_by == "vllm" and not raw.get("endpoint_key"):
        _fail(path, f"{where} is served_by 'vllm', so it must name an endpoint_key "
                    f"(an operator allowlist token, never a URL)")
    # `max_output_tokens=None` means "not yet confirmed" for a BEDROCK entry, and
    # the route layer's fallback (`UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING`) is a
    # reasonable default there because it is the SAME flat number every Bedrock
    # model was already held to before #395 existed. There is no such shared
    # history for a self-hosted entry: 65536 is not a fact about any vLLM
    # server, and an operator who forgets to set it would silently inherit a
    # number with no relationship to the real ceiling of the box on the other
    # end of `endpoint_key` — a request the gateway admits as fine could then
    # still be rejected deep inside the self-hosted server, or (worse)
    # accepted and truncated with no 400 at all. A vLLM entry must say its
    # own OUTPUT ceiling rather than borrow Bedrock's; `--max-model-len` is
    # not that number (it bounds prompt plus output together), only an upper
    # bound ON it with no prompt headroom subtracted yet.
    if (served_by == "vllm" and raw["wire_protocol"] != "embeddings"
            and raw.get("max_output_tokens") is None):
        _fail(path, f"{where} is served_by 'vllm', so it must set max_output_tokens "
                    f"to a real ceiling on OUTPUT alone, comfortably below this "
                    f"endpoint's `--max-model-len` (which bounds prompt PLUS output, "
                    f"not output alone — setting this field equal to it admits a "
                    f"request that cannot fit once there is any prompt); there is no "
                    f"safe flat default for a self-hosted entry")
    return ModelEntry(
        provider=raw["provider"],
        bedrock_model_id=raw["bedrock_model_id"],
        bedrock_region=raw["bedrock_region"],
        aliases=tuple(aliases),
        wire_protocol=raw["wire_protocol"],
        pricing_key=raw["pricing_key"],
        price_model_id=raw.get("price_model_id"),
        served_by=served_by,
        endpoint_key=raw.get("endpoint_key"),
        virtual=virtual,
        sr_pool_ref=raw.get("sr_pool_ref"),
        profile_scope=profile_scope,
        model_family=model_family,
        access=access,
        jurisdiction_bounded=jurisdiction_bounded,
        jurisdiction=jurisdiction,
        inference_regions=_parse_inference_regions(path, where, raw, profile_scope=profile_scope,
                                                   bedrock_region=raw["bedrock_region"]),
        thinking_types=_parse_thinking_types(path, where, raw, served_by=served_by),
        max_output_tokens=_parse_max_output_tokens(path, where, raw),
        embedding=_parse_embedding(path, where, raw, served_by=served_by),
    )


def _parse_embedding(
    path: str, where: str, raw: dict, *, served_by: str,
) -> Optional[EmbeddingSpec]:
    spec = raw.get("embedding")
    if raw["wire_protocol"] != "embeddings":
        if spec is not None:
            _fail(path, f"{where}.embedding is only for wire_protocol \"embeddings\"")
        return None
    if served_by not in ("bedrock", "vllm"):
        _fail(path, f"{where}: an embedding model must be served_by \"bedrock\" or \"vllm\"")
    for field in ("thinking_types", "max_output_tokens"):
        if raw.get(field) is not None:
            _fail(path, f"{where}.{field} does not apply to an embedding model")
    required = {"dimensions", "default_dimensions", "max_chars_per_input",
                "bound_overhead_tokens"}
    # What a self-hosted model's endpoint check, bound and size limit need.
    self_hosted = ({"revision", "max_input_tokens", "tokens_per_second"}
                   if served_by == "vllm" else set())
    required |= self_hosted
    if not isinstance(spec, dict) or not (required <= set(spec) <= required | {"input_types"}):
        _fail(path, f"{where}.embedding must have {sorted(required)} and optionally input_types")

    def positive(value) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 0

    dims = spec["dimensions"]
    if not (isinstance(dims, list) and dims and all(positive(d) for d in dims)
            and spec["default_dimensions"] in dims
            and positive(spec["max_chars_per_input"])
            and positive(spec["bound_overhead_tokens"])):
        _fail(path, f"{where}.embedding has an invalid dimensions or limit")
    types = spec.get("input_types")
    if types is not None and not (
            isinstance(types, list) and types and all(isinstance(t, str) for t in types)):
        _fail(path, f"{where}.embedding.input_types must be a non-empty list of strings")
    if self_hosted:
        revision = spec["revision"]
        if not (isinstance(revision, str) and len(revision) == 40
                and set(revision) <= set("0123456789abcdef")
                and positive(spec["max_input_tokens"])
                and positive(spec["tokens_per_second"])
                and len(dims) == 1):
            _fail(path, f"{where}.embedding needs a 40-character commit sha as revision, "
                        f"positive max_input_tokens and tokens_per_second, and one dimension")
    return EmbeddingSpec(
        dimensions=tuple(dims), default_dimensions=spec["default_dimensions"],
        max_chars_per_input=spec["max_chars_per_input"],
        bound_overhead_tokens=spec["bound_overhead_tokens"],
        input_types=tuple(types) if types else None,
        **{name: spec[name] for name in self_hosted},
    )


def _parse_max_output_tokens(path: str, where: str, raw: dict) -> Optional[int]:
    """`max_output_tokens` is optional (absent means "not yet confirmed", see
    `ModelEntry.max_output_tokens`) but, when present, a positive integer —
    the exact ceiling Bedrock's own schema enforces for this model, not an
    operator-chosen target."""
    value = raw.get("max_output_tokens")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        _fail(path, f"{where}.max_output_tokens must be a positive integer, got {value!r}")
    return value


def max_output_tokens_ceiling(entry: ModelEntry) -> int:
    """The `max_tokens` (`messages`) / `max_output_tokens` (`responses`) ceiling
    to enforce for `entry`: its own confirmed real ceiling when one is on
    record, else the legacy flat ceiling (`UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING`)
    every model was validated against before #395. A request over this number
    gets the same rejection Bedrock's own schema would give it — see the route
    layer (`mvp.anthropic`, `mvp.chat_completions`, `mvp.openai_responses`) for
    where that rejection happens and why each checks it where it does.
    """
    return (
        entry.max_output_tokens
        if entry.max_output_tokens is not None
        else UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING
    )


def max_output_tokens_rejection(
    entry: Optional[ModelEntry], requested: int, model_id: str, *, param: str = "max_tokens",
) -> tuple[int, str]:
    """The `(ceiling, message)` pair every route's #395 check raises with,
    computed once so the three routes' rejections stay in the same words.
    `param` is the field name to echo in the message -- every route spells
    this request field `max_tokens` except `/openai/v1/responses`, which
    spells it `max_output_tokens`.

    `entry=None` covers BOTH "this model is not in the registry at all" (a
    defensive case the route layer's own comments explain cannot happen for
    an id the registry itself just resolved or selected) and is treated the
    same as a registered-but-`max_output_tokens=None` entry: fail CLOSED to
    `UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING`, the same number every model was
    already being held to before #395, rather than silently falling through
    to the much larger Pydantic pathological-input guard (1,000,000) that
    bound's comment explicitly says is not a per-model cap.

    The message itself never claims a confirmed number IS the model's own
    maximum achievable output -- for `qwen.qwen3-next-80b-a3b` specifically,
    262144 is a real, Bedrock-confirmed ceiling on `max_tokens` (Bedrock's
    `ValidationException` names it at 262145), but it is the model's shared
    input+output context window, not an independently usable output
    allowance (see that entry's `notes`), so a claim like "is the maximum
    this model can produce" would be false for it even though 262144 is a
    genuine, enforced limit. The message instead says "exceeds the model
    limit of N", matching the wording Bedrock's own `ValidationException`
    uses, which is true for every entry regardless of why N is the limit.

    For an unconfirmed model, claiming the fallback number "is the maximum
    this model can produce" would be false for a different reason -- the
    live probe this fix's PR records found Bedrock's `responses` transport
    enforces no ceiling at all up to 50,000,000 for every `responses`-protocol
    entry it could reach (all but `gpt-6.3-astra`, which was throttled at
    every value tried and so was never actually confirmed either way). The
    six end-of-life Claude entries (see `ModelEntry.max_output_tokens`) are
    unconfirmed for a third, unrelated reason: they are `messages`-protocol
    models Bedrock now refuses outright (`ResourceNotFoundException`), never
    part of the `responses` probe at all. All three groups get the same
    fallback number and the same honest message: the gateway's own enforced
    limit, not a fact about the model.
    """
    ceiling = max_output_tokens_ceiling(entry) if entry is not None else UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING
    confirmed = entry.max_output_tokens if entry is not None else None
    if confirmed is not None:
        message = (
            f"{param}: {requested} exceeds the model limit of {ceiling} for "
            f"{model_id}. Try again with a lower {param} value."
        )
    else:
        message = (
            f"{param}: {requested} > {ceiling}. {model_id}'s own real "
            "output limit has not been confirmed against Bedrock yet, so "
            f"this gateway enforces {ceiling} until it is. Try again with a "
            f"lower {param} value."
        )
    return ceiling, message


def _parse_thinking_types(
    path: str, where: str, raw: dict, *, served_by: str,
) -> Optional[tuple[str, ...]]:
    """`thinking_types` is optional for a BEDROCK entry (absent means "not yet
    confirmed", see `ModelEntry.thinking_types`) but, when present, a
    non-empty list of distinct values from `_THINKING_TYPE_VALUES`.

    The "not yet confirmed" pass-through (`rejected_thinking_type` forwards
    `thinking` unvalidated when this is `None`) is safe for a BEDROCK entry
    because Bedrock's own schema still validates `thinking.type` downstream —
    an unconfirmed entry risks nothing worse than the pre-#387 mid-stream
    `ValidationException`. A `served_by="vllm"` entry has no such downstream
    validator: `serving/vllm.py`'s `_converse_to_openai` does not forward
    `thinking` to the self-hosted endpoint AT ALL, in any configuration, so
    "pass through unvalidated" would actually mean "accept the request,
    silently drop the capability the caller asked for and paid a reservation
    for, and never say so." This has two consequences, both enforced here
    rather than left to a registry author's judgement:

    - A vLLM entry's `thinking_types` is always computed, never read from the
      document — `_parse_entry` rejects the key outright on a `served_by=
      "vllm"` entry, because declaring `["enabled"]` (a value the loader's own
      vocabulary accepts) would load fine and then silently misbehave exactly
      the way this function exists to prevent; there is no honest value an
      operator could write here today.
    - The computed value is `("disabled",)`, not `()`. `disabled` is not a
      capability the adapter forwards either, but it needs no forwarding to be
      true: an adapter that never thinks already satisfies "please don't
      think" by construction, so rejecting an explicit, caller-sent
      `thinking.type="disabled"` against it would be a false negative, not a
      safety measure. Every OTHER type (`enabled`, `adaptive`,
      `between_tools`) still 400s before dispatch — the capability they ask
      for genuinely does not exist on this transport."""
    value = raw.get("thinking_types")
    if served_by == "vllm":
        if value is not None:
            _fail(path, f"{where} is served_by 'vllm', so it must not declare "
                        f"thinking_types — this adapter does not forward `thinking` "
                        f"to the self-hosted endpoint in any configuration, so the "
                        f"registry always computes this field for a vLLM entry as "
                        f"('disabled',), the only value it can truthfully claim to "
                        f"honor")
        return ("disabled",)
    if value is None:
        return None
    if (not isinstance(value, list) or not value
            or not all(isinstance(t, str) for t in value) or len(set(value)) != len(value)):
        _fail(path, f"{where}.thinking_types must be a non-empty list of distinct strings")
    bad = sorted(t for t in value if t not in _THINKING_TYPE_VALUES)
    if bad:
        _fail(path, f"{where}.thinking_types has value(s) {bad} not in "
                    f"{sorted(_THINKING_TYPE_VALUES)}")
    return tuple(sorted(value))


def _is_variant(a: ModelEntry, b: ModelEntry) -> bool:
    """Whether `a` and `b` are the same model reachable through different profile
    scopes (see the alias check in `load_registry`)."""
    return (a.provider == b.provider and a.model_family == b.model_family
            and a.wire_protocol == b.wire_protocol and a.pricing_key == b.pricing_key
            and set(a.aliases) == set(b.aliases) and a.profile_scope != b.profile_scope
            and a.bedrock_region != b.bedrock_region)


def _parse_inference_regions(path: str, where: str, raw: dict, *, profile_scope: str,
                             bedrock_region: str) -> Optional[tuple[str, ...]]:
    """`inference_regions` is optional in the document (a registry written before it
    existed still loads, see `ModelEntry.inference_regions`) but, when present, a
    non-empty list of region ids or exactly `["*"]`. A direct id can only be served
    where it is called, so its list must be exactly its `bedrock_region`."""
    from .inference_boundary import UNBOUNDED, region_is_valid

    value = raw.get("inference_regions")
    if value is None:
        return None
    if (not isinstance(value, list) or not value
            or not all(isinstance(r, str) for r in value) or len(set(value)) != len(value)):
        _fail(path, f"{where}.inference_regions must be a non-empty list of distinct strings")
    if UNBOUNDED in value:
        if value != [UNBOUNDED]:
            _fail(path, f"{where}.inference_regions: {UNBOUNDED!r} stands alone")
        return (UNBOUNDED,)
    bad = [r for r in value if not region_is_valid(r)]
    if bad:
        _fail(path, f"{where}.inference_regions has values that are not region ids: {bad}")
    if profile_scope == NO_PROFILE_SCOPE and value != [bedrock_region]:
        _fail(path, f"{where} is a direct model id, so inference_regions must be exactly "
                    f"[{bedrock_region!r}], the region it is called in")
    return tuple(sorted(value))


def load_registry(path: Optional[str] = None) -> tuple[ModelEntry, ...]:
    """Read, validate and freeze the registry document at `path`.

    Raises `ValueError` on anything self-inconsistent. Separate from module import
    so a test (or an operator's pre-deploy check) can validate a candidate file
    without swapping the process-wide registry.
    """
    path = path or registry_path()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh, object_pairs_hook=_no_duplicate_keys)
    except FileNotFoundError:
        _fail(path, "file not found")
    except OSError as exc:
        _fail(path, f"cannot read: {exc}")
    except json.JSONDecodeError as exc:
        _fail(path, f"invalid JSON: {exc}")
    if not isinstance(doc, dict):
        _fail(path, "top level must be an object")
    unknown_top = sorted(set(doc) - _DOC_FIELDS)
    if unknown_top:
        _fail(path, f"unknown top-level field(s) {unknown_top}; allowed: {sorted(_DOC_FIELDS)}")
    version = doc.get("schema_version")
    if version != _SUPPORTED_SCHEMA_VERSION:
        # Refuse an unknown schema instead of guessing which fields still mean
        # what they used to.
        _fail(path, f"unsupported schema_version {version!r}; this build reads {_SUPPORTED_SCHEMA_VERSION}")
    models = doc.get("models")
    if not isinstance(models, list) or not models:
        _fail(path, "\"models\" must be a non-empty array")

    entries = tuple(_parse_entry(path, i, raw) for i, raw in enumerate(models))

    # Uniqueness across the WHOLE namespace a client can address: aliases and
    # Bedrock ids are both resolvable, so a collision between them is as
    # ambiguous as a duplicate alias.
    seen: dict[str, int] = {}
    variants: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        # Tracked by entry INDEX, not by model id: two entries sharing one
        # bedrock_model_id (with different pricing keys, say) used to pass because
        # the id matched itself, leaving `_BEDROCK_ID_MAP` last-writer-wins and the
        # charged rate dependent on document order.
        #
        # One exception, for aliases only: the variants of one model reachable
        # through different profile scopes (same `model_family`, e.g. the `us.` and
        # `jp.` profiles of claude-opus-4-7) may share an alias, so a client keeps
        # using one name wherever the deployment runs. Which variant serves it is
        # decided per deployment by `mvp.inference_boundary.compose`, which leaves
        # exactly one per alias. Bedrock ids stay unique.
        #
        # "Variant" is strict: the same model (provider, family, wire protocol,
        # price and the whole alias list) through a different profile scope and
        # call region, compared against every entry already holding the name.
        # Anything looser would let one name bill at two rates depending on where
        # the gateway runs, or orphan a loser's other aliases.
        for name in (*entry.aliases, entry.bedrock_model_id):
            previous = seen.get(name)
            if previous is not None and previous != index:
                holders = variants.get(name, [previous])
                if name in entry.aliases and all(
                        name != entries[h].bedrock_model_id and _is_variant(entries[h], entry)
                        for h in holders):
                    variants.setdefault(name, [previous]).append(index)
                    continue
                _fail(path, f"name {name!r} is claimed by models[{previous}] "
                            f"({entries[previous].bedrock_model_id!r}) and models[{index}] "
                            f"({entry.bedrock_model_id!r})")
            seen[name] = index

    # A (model_family, profile_scope) pair identifies at most one entry. Without
    # this, two rows could claim to be the SAME model at the SAME scope — which
    # `pricing_key` wins is then document-order, and an entitlement grant keyed
    # `(tenant_id, model_family, profile_scope)` (PR2) would be ambiguous about
    # which entry it grants access to.
    seen_family_scope: dict[tuple[str, str], int] = {}
    for index, entry in enumerate(entries):
        fam_scope = (entry.model_family, entry.profile_scope)
        previous = seen_family_scope.get(fam_scope)
        if previous is not None:
            _fail(path, f"model_family {entry.model_family!r} at profile_scope "
                        f"{entry.profile_scope!r} is claimed by both models[{previous}] "
                        f"and models[{index}]")
        seen_family_scope[fam_scope] = index

    # Every pricing_key must name a real rate row in the BUNDLED document. A key that
    # only a live source supplies is deliberately not enough: the floor is the layer
    # guaranteed to load, so a model whose key exists nowhere else would be charged at
    # `default` the moment the feed is unavailable. Add the row to the bundled
    # document (a conservative rate is fine — the source raises it).
    from .price_sources import load_rate_document

    try:
        known_keys = set(load_rate_document())
    except Exception as exc:  # noqa: BLE001 — surface as a registry error, with cause.
        _fail(path, f"cannot validate pricing keys: {exc}")
    for index, entry in enumerate(entries):
        if entry.pricing_key not in known_keys:
            _fail(path, f"models[{index}] pricing_key {entry.pricing_key!r} has no rate row; "
                        f"known keys: {sorted(known_keys)}")
    _validate_registry(entries)
    return entries


# Loaded and validated once at import. A bad document fails the process start
# rather than the first request that happens to touch it.
_REGISTRY: tuple[ModelEntry, ...] = load_registry()


# Every index below that depends ONLY on the bundled document — never on an
# activated entry — computed once, at import, exactly as before. Kept as
# their own names (rather than folding straight into the cache class below)
# so the cache's `_refresh_locked` always has a known-good, activation-free
# starting point to layer onto, the same role `_DEFAULT_RATES` plays for
# `mvp.pricing._RateCache._baseline`.
#
# Built from the bundled entries as this deployment's inference boundary leaves
# them (`mvp.inference_boundary.compose`), never from the raw document: variants
# of one model share an alias, and a plain dict over the raw list would hand
# the name to whichever variant is declared last. A boundary value that does not
# parse leaves nothing here; startup refuses it, and every read refreshes first.
def _static_view() -> tuple[ModelEntry, ...]:
    from . import inference_boundary as _boundary

    try:
        boundary = _boundary.configured()
    except _boundary.BoundaryConfigError:
        return ()
    return _boundary.compose(_REGISTRY, boundary=boundary, primary=_boundary.primary_region())[0]


_STATIC_VIEW: tuple[ModelEntry, ...] = _static_view()
_STATIC_ALIAS_MAP: dict[str, ModelEntry] = {
    alias: entry for entry in _STATIC_VIEW for alias in entry.aliases
}
# Bedrock IDs are themselves valid client-facing identifiers (clients that
# already speak Bedrock-native names). Allow them to round-trip through
# resolve_model() but only for entries that exist in the registry.
_STATIC_BEDROCK_ID_MAP: dict[str, ModelEntry] = {
    entry.bedrock_model_id: entry for entry in _STATIC_VIEW
}
_STATIC_MAPPING: dict[str, str] = {
    alias: entry.bedrock_model_id
    for entry in _STATIC_VIEW
    if entry.provider == "anthropic"
    for alias in entry.aliases
}
_STATIC_ALLOWED_BEDROCK_MODELS: frozenset[str] = frozenset(
    list(_STATIC_MAPPING.values()) + [DEFAULT_MODEL]
)
_STATIC_MESSAGES_ROUTE_ALIASES: frozenset[str] = frozenset(
    a for a, e in _STATIC_ALIAS_MAP.items()
    if (_STATIC_MAPPING.get(a) is not None) or (e.bedrock_model_id in _STATIC_ALLOWED_BEDROCK_MODELS)
)

# How long a promotion that just got activated may take to become routable
# in THIS process, and in every other replica — never instant, never longer
# than this plus however long one refresh takes. Matches the interval
# `mvp.pricing`'s own store-backed cache already uses for exactly this shape
# (a small, DynamoDB-backed table the hot path reads).
_COMPOSED_REGISTRY_TTL_SECONDS = 60.0


class _ComposedRegistry:
    """Process-local cache of the composed registry: the bundled document
    (`_REGISTRY`, fixed for the life of the process) folded with every
    activated promotion candidate, refreshed on a TTL rather than
    invalidated on write — the same shape `mvp.pricing._RateCache` already
    uses for a store-backed table the hot path reads.

    TTL, not invalidate-on-write, because an invalidation fan-out's
    reliability across replicas is one of the measurements this change still
    owes (see `mvp.discovery.activation`'s own module docstring on what is
    still unmeasured). A mechanism whose correctness depends on an
    unmeasured fan-out looks correct and is not; a bounded staleness window
    needs no measurement to be sound. Window: `_COMPOSED_REGISTRY_TTL_SECONDS`
    (60s, matching `mvp.pricing`'s own interval) — an activation becomes
    routable, in the SAME process that accepted it and in every other
    replica, within at most that many seconds plus one refresh.

    Every derived index — the alias map, the Bedrock-id map, and the legacy
    Anthropic-only shims (`_MAPPING`/`_ALLOWED_BEDROCK_MODELS`/
    `_MESSAGES_ROUTE_ALIASES`) — is rebuilt TOGETHER on each refresh, from
    the SAME activated set, and swapped in one shot (each is its own
    attribute, but nothing reads a partially-updated one: `_refresh_locked`
    computes all of them before assigning any). A reader never sees an
    activated entry indexed by alias without also seeing it in
    `entries()`, or vice versa.

    On a refresh that cannot read the activated-entry store
    (`mvp.discovery.activation.ActivationStoreUnavailable`), the LAST GOOD
    composed set is kept — never emptied by a later failure — logged loudly,
    and `_loaded_at` is deliberately NOT advanced, so the very next access
    retries rather than waiting out a full window on a table that may
    already have recovered. This mirrors `_RateCache._refresh_locked`'s own
    fail-static posture for a transient read failure, for the same reason:
    the harm a TTL cache exists to bound is staleness, not correctness, and
    reverting to "no activations" on every transient blip would make a
    healthy process serve a WORSE answer than the stale one it already had.

    Only the very FIRST refresh in a process has no last-good set to fall
    back to; `__init__` seeds that starting state as the static,
    activation-free maps above, which is exactly the fail-OPEN "serve
    code-resident entries only" decision `mvp.discovery.activation`'s
    module docstring makes and explains — this class does not re-decide it,
    it inherits it as its own initial state.
    """

    def __init__(self) -> None:
        self._entries: tuple[ModelEntry, ...] = _STATIC_VIEW
        self._alias_map: dict[str, ModelEntry] = _STATIC_ALIAS_MAP
        self._bedrock_id_map: dict[str, ModelEntry] = _STATIC_BEDROCK_ID_MAP
        self._mapping: dict[str, str] = _STATIC_MAPPING
        self._allowed_bedrock_models: frozenset[str] = _STATIC_ALLOWED_BEDROCK_MODELS
        self._messages_route_aliases: frozenset[str] = _STATIC_MESSAGES_ROUTE_ALIASES
        self._activated: tuple[ModelEntry, ...] = ()
        self._exclusions: tuple = ()
        self._loaded_at: float = 0.0
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        """Force the next read to rebuild. Used by a writer in this process."""
        with self._lock:
            self._loaded_at = 0.0

    def reset(self) -> None:
        """Forget the last known-good activated set as well, so the next read
        starts from the code-resident entries alone. For tests only: in a
        process the fail-static set is the point, but between tests it carries
        one test's activated model into the next whenever that one cannot reach
        the store."""
        with self._lock:
            self._activated = ()
            self._loaded_at = 0.0

    def _refresh_locked(self, *, consistent: bool = False) -> None:
        # Imported inside the method, not at module top level: this module
        # (`mvp.models`) is imported very early by nearly everything, and
        # `mvp.discovery.activation` imports `ModelEntry` FROM this module,
        # so a top-level import here would be circular the moment this class
        # is defined partway through this module's own initialisation. Every
        # other lazily-avoided cycle in this file (`price_sources`,
        # `pricing_feeds.dimensions.unknown_profile_prefix`) uses the same
        # construction.
        from .discovery.activation import ActivationStoreUnavailable, list_activated_entries

        try:
            # Only the forced-refresh path asks for `consistent=True` explicitly;
            # the routine TTL refresh keeps calling `list_activated_entries()`
            # exactly as before it gained the parameter, so a caller (a test,
            # most likely) that replaces the zero-argument function keeps working.
            activated = tuple(a.entry for a in (
                list_activated_entries(consistent=True) if consistent
                else list_activated_entries()
            ))
        except ActivationStoreUnavailable as exc:
            # Fail static on the ACTIVATED half only. An unreadable store is not
            # evidence that a previously activated model went away, so the last
            # known-good activated set stays in force -- but the code-resident
            # half is in this process's own memory and was never in doubt, so it
            # is still recomposed. Returning early here would have made an
            # unreachable store also freeze the bundled entries, which is how a
            # store outage turned into "the registry is whatever it was last
            # time" rather than "the registry minus what we could not read".
            activated = self._activated
            logger.error(
                "composed_registry_activated_half_unreadable",
                note=(
                    "keeping the last known-good activated set (fail-static); the "
                    "code-resident entries are recomposed either way, so a newly "
                    "activated model -- and only that -- waits for the next "
                    "successful refresh"
                ),
                error=str(exc),
            )
        # Derive every map from `_REGISTRY` in this refresh rather than from the
        # static copies taken at import. The two disagree the moment anything
        # replaces `_REGISTRY` -- which a test does routinely and an operator
        # never does -- and a refresh that read the entries from one source and
        # the maps from another would resolve a name to an entry the composed
        # set does not contain. One source per refresh.
        # The inference boundary (`mvp.inference_boundary`) decides which entries
        # are part of this deployment at all, the bundled ones and the activated
        # ones alike, so nothing downstream ever sees an entry it may not serve.
        # Activated entries come second, as they always have.
        from . import inference_boundary as _boundary

        kept, exclusions = _boundary.compose(
            _REGISTRY + activated, boundary=_boundary.configured(),
            primary=_boundary.primary_region())
        # Bedrock ids are unique across both halves (the loader and promotion's
        # identifier check guarantee it), so they say which half an entry is from.
        static_ids = {e.bedrock_model_id for e in _REGISTRY}
        base = tuple(e for e in kept if e.bedrock_model_id in static_ids)
        activated = tuple(e for e in kept if e.bedrock_model_id not in static_ids)
        if exclusions and exclusions != self._exclusions:
            logger.info("composed_registry_exclusions",
                        excluded=[f"{x.bedrock_model_id}: {x.reason}" for x in exclusions])
        alias_map = {alias: e for e in base for alias in e.aliases}
        alias_map.update({alias: e for e in activated for alias in e.aliases})
        bedrock_id_map = {e.bedrock_model_id: e for e in base}
        bedrock_id_map.update({e.bedrock_model_id: e for e in activated})
        mapping = {
            alias: e.bedrock_model_id
            for e in base if e.provider == "anthropic"
            for alias in e.aliases
        }
        mapping.update({
            alias: e.bedrock_model_id
            for e in activated if e.provider == "anthropic"
            for alias in e.aliases
        })
        allowed_bedrock_models = frozenset(list(mapping.values()) + [DEFAULT_MODEL])
        messages_route_aliases = frozenset(
            a for a, e in alias_map.items()
            if (mapping.get(a) is not None) or (e.bedrock_model_id in allowed_bedrock_models)
        )
        self._activated = activated
        self._exclusions = exclusions
        self._entries = base + activated
        self._alias_map = alias_map
        self._bedrock_id_map = bedrock_id_map
        self._mapping = mapping
        self._allowed_bedrock_models = allowed_bedrock_models
        self._messages_route_aliases = messages_route_aliases
        self._loaded_at = time.time()

    def _ensure_fresh(self) -> None:
        # Double-checked under the lock: only one thread refreshes; the rest
        # either wait briefly and see the fresh maps, or skip if a refresh
        # was just completed. A refresh failure keeps the previous maps
        # (fail-static) rather than raising through to a reader.
        if time.time() - self._loaded_at >= _COMPOSED_REGISTRY_TTL_SECONDS:
            with self._lock:
                if time.time() - self._loaded_at >= _COMPOSED_REGISTRY_TTL_SECONDS:
                    self._refresh_locked()

    def entries(self, *, force_refresh: bool = False) -> tuple[ModelEntry, ...]:
        # `force_refresh` bypasses the TTL rather than shortening it: the TTL
        # exists so the hot routing/pricing paths pay for a DynamoDB scan at
        # most once per window, and a caller that needs this process's view
        # to be current RIGHT NOW (not merely "no older than 60s") asks for
        # that explicitly rather than everyone paying for it. The refresh it
        # triggers also reads with `ConsistentRead` (`consistent=True`) —
        # "fresh" means a write that may have landed on another process a
        # moment ago must be visible, and DynamoDB's own eventually-consistent
        # replicas are exactly the gap a caller asking for this is trying to
        # close, not one more place the same staleness can hide in.
        if force_refresh:
            with self._lock:
                self._refresh_locked(consistent=True)
        else:
            self._ensure_fresh()
        return self._entries

    def exclusions(self) -> tuple:
        self._ensure_fresh()
        return self._exclusions

    def alias_map(self) -> dict[str, ModelEntry]:
        self._ensure_fresh()
        return self._alias_map

    def bedrock_id_map(self) -> dict[str, ModelEntry]:
        self._ensure_fresh()
        return self._bedrock_id_map

    def mapping(self) -> dict[str, str]:
        self._ensure_fresh()
        return self._mapping

    def allowed_bedrock_models(self) -> frozenset[str]:
        self._ensure_fresh()
        return self._allowed_bedrock_models

    def messages_route_aliases(self) -> frozenset[str]:
        self._ensure_fresh()
        return self._messages_route_aliases


_composed_registry = _ComposedRegistry()


def registry_exclusions() -> "tuple[Exclusion, ...]":
    """The entries the inference boundary leaves out of this deployment, with the
    reason for each (`mvp.inference_boundary.Exclusion`)."""
    return _composed_registry.exclusions()


def reset_composed_registry_for_test() -> None:
    """See `_ComposedRegistry.reset`."""
    _composed_registry.reset()


def invalidate_composed_registry() -> None:
    """Drop this process's composed-registry cache so the next read rebuilds it.

    The TTL bounds how long ANOTHER replica keeps serving without a newly
    activated entry. It should not bound the process that performed the
    activation: a caller who just activated a model and immediately asks the
    registry about it would otherwise be told it does not exist, for up to a
    full window, by the very process that wrote it. So the writer invalidates
    locally and the TTL carries the fleet -- the two answer different halves of
    one question, and neither is a substitute for the other.
    """
    _composed_registry.invalidate()


def assert_vllm_cache_rates_zero() -> None:
    """Assert every vLLM entry's pricing key has zero cache read/write rates.

    Checked against the EFFECTIVE table (floor + active source + admin overrides),
    not the bundled floor: a price source or an override could reintroduce a nonzero
    cache rate that the floor does not have, and the invariant is about what actually
    gets charged. Called lazily (first hybrid use / tests) rather than at import to
    avoid a models<->pricing import cycle."""
    from .pricing import _cache

    for entry in _REGISTRY:
        # An embedding model has no cache leg in use, and may have no rate row at
        # all: neither may break a chat chain.
        if getattr(entry, "served_by", "bedrock") != "vllm" or entry.kind == "embedding":
            continue
        rate = _cache.get(entry.pricing_key)
        if rate.cache_read_per_mtok_microusd != 0 or rate.cache_write_per_mtok_microusd != 0:
            raise ValueError(
                f"vLLM entry '{entry.bedrock_model_id}' (pricing_key="
                f"'{entry.pricing_key}') must have zero cache rates"
            )




# A suggestion is only useful if acting on it succeeds. Containment matching a
# very short alias would fire on almost any input ("sol" inside anything), so
# containment is gated on this length; shorter aliases are still reachable
# through the lexical pass below.
_MIN_CONTAINED_ALIAS = 8
# The echoed name is bounded: it is attacker-supplied, it is scanned against
# every candidate, and it ends up in a response body.
_MAX_ECHOED_NAME = 120


def _did_you_mean(name: Optional[str], *, limit: int = 3,
                  only: Optional[frozenset[str]] = None) -> str:
    """A ``did you mean`` fragment built from the live alias map.

    Derived from the registry rather than hand-listed, so it cannot drift when
    models are added or renamed. Returns "" when nothing is close enough, so the
    caller can concatenate it unconditionally.

    Only aliases are ever suggested — never raw Bedrock ids. The sentence that
    follows a suggestion points at ``GET /v1/models``, and that endpoint lists
    aliases, so suggesting anything else would contradict it.

    ``only`` restricts the candidate set to names the calling route can actually
    serve. Without it the Anthropic Messages route would suggest an OpenAI model
    and then, in the next sentence, refuse it — a suggestion that cannot be
    followed is worse than none.
    """
    if not name:
        return ""
    name = name[:_MAX_ECHOED_NAME]
    lowered = name.casefold()
    alias_map = _composed_registry.alias_map()
    candidates = sorted(alias_map if only is None else (a for a in alias_map if a in only))
    # Containment first, and deliberately so. A caller who sent something close
    # to a full Bedrock id ("us.anthropic.claude-haiku-4-5") wants the short
    # alias it contains ("claude-haiku-4-5"); pure lexical distance would answer
    # with a different model of a similar name ("claude-opus-5"), which is a
    # worse answer than no answer. Longest first: the most specific contained
    # alias is the one meant. Case-folded, because a wrong case is the cheapest
    # mistake to make and the lexical pass scores it far below its cutoff.
    contained = sorted(
        (a for a in candidates
         if len(a) >= _MIN_CONTAINED_ALIAS and a.casefold() in lowered),
        key=len, reverse=True,
    )
    close = contained[:limit]
    if not close:
        close = difflib.get_close_matches(lowered, candidates, n=limit, cutoff=0.6)
    if not close:
        return ""
    return " Did you mean " + " or ".join(f"'{c}'" for c in close) + "?"


def resolve_model(name: Optional[str]) -> ModelEntry:
    """Resolve a client-facing model name to a `ModelEntry`.

    Falls back to `DEFAULT_MODEL` when `name` is empty/None. Raises
    `ValueError` for any name not in the allowlist; the route layer maps
    that to HTTP 400.
    """
    if not name:
        name = DEFAULT_MODEL
    entry = _composed_registry.alias_map().get(name) or _composed_registry.bedrock_id_map().get(name)
    if entry is None:
        raise ValueError(
            f"model '{name[:_MAX_ECHOED_NAME]}' is not in the allowlist."
            f"{_did_you_mean(name)} "
            "The full list of accepted model names is served by GET /v1/models."
        )
    return entry


def canonical_model_id(name: str) -> str:
    """The one spelling of a model that every layer keys on: its registry primary
    alias (the Bedrock id when an entry declares no alias).

    A model reaches this system under several names — a short alias, a dated
    alias, an inference-profile-prefixed Bedrock id — and each of them names the
    SAME entry, hence the same price and the same quota. Anything that identifies
    a model by the string the caller happened to send therefore holds as many
    identities as there are spellings, and a control keyed that way is bypassed by
    respelling its subject. That is why the routing config is stored canonicalised
    on write and why the per-model quota counter is keyed here.

    An unresolvable name maps to ITSELF rather than raising: callers use this to
    compare and to key, so a name outside the registry must simply fail to match
    anything instead of turning a lookup into an error. An EMPTY name is likewise
    returned unchanged — `resolve_model` reads it as "give me the default model",
    which is the right answer when serving a request and the wrong one when
    identifying which model a counter or a config entry is about.
    """
    if not name:
        return name
    try:
        entry = resolve_model(name)
    except ValueError:
        return name
    return entry.aliases[0] if entry.aliases else entry.bedrock_model_id


def registry_entries(*, fresh: bool = False) -> tuple[ModelEntry, ...]:
    """Read-only view of the model registry: the code-resident allowlist
    composed with every activated promotion candidate, refreshed on a TTL
    (see `_ComposedRegistry`). Used by the shadow VSR to find the cheapest
    model in a price tier, by pricing, by the OpenAI listing surface, and by
    routing-chain construction; a plain accessor so callers never import the
    private `_REGISTRY` directly.

    `fresh=True` forces a synchronous refresh against the activated-entry
    store before returning, bypassing the up-to-60s TTL window. For a caller
    validating against a model that may have been activated moments ago, on
    ANOTHER process — `invalidate_composed_registry()` only resets the
    process that ran the activation (see its own call site's comment in
    `mvp.discovery.activation.activate_candidate`), so every other worker's
    cache has no reason to have refreshed yet. `mvp.admin_entitlements
    .validate_grant_target` is exactly that caller: an admin who just
    activated a model and immediately grants it must not get a refusal that
    depends on which of several worker processes answered the request. The
    refresh also reads with `ConsistentRead` so a replica DynamoDB has not
    caught up to yet cannot reintroduce the same staleness by another name.
    Every other caller should leave this `False` — the TTL's whole purpose is
    to keep the routing and pricing hot paths from paying for a DynamoDB scan
    (a strongly consistent one would cost double) on every request, and
    `fresh=True` pays that cost on every call."""
    return _composed_registry.entries(force_refresh=fresh)


# ---------------------------------------------------------------------------
# Backward-compatibility shims
# ---------------------------------------------------------------------------
# `mvp.anthropic` imports `resolve_bedrock_model` at module top-level (it does
# NOT import `_MAPPING` directly -- only `resolve_bedrock_model`, below, reads
# it, through `_composed_registry`). Kept working unchanged so that the
# model-registry refactor lands as a pure additive change. New code should
# not import `_MAPPING`; call `registry_entries()` and filter by
# `provider == "anthropic"` instead (`_REGISTRY` itself has exactly one
# importer, this module).


def resolve_bedrock_model(anthropic_model: Optional[str]) -> str:
    """Legacy resolver: returns the Bedrock model ID for an Anthropic name.

    Restricted to the Anthropic subset of the registry to preserve the
    previous "Claude-only" guarantee for callers (e.g. `mvp.anthropic`).
    OpenAI models route through `mvp.openai_responses` and resolve through
    `resolve_model()` directly.
    """
    if not anthropic_model:
        return DEFAULT_MODEL

    mapped = _composed_registry.mapping().get(anthropic_model)
    if mapped is not None:
        return mapped

    if anthropic_model in _composed_registry.allowed_bedrock_models():
        return anthropic_model

    # Distinguish "known model, wrong route" from "unknown model". The old
    # message said "Only Claude family models are supported" for BOTH, which
    # reads as a contradiction when the rejected name IS a Claude model whose
    # only problem is that it is not a registered alias (found in live
    # verification, 2026-08-27).
    known = (
        _composed_registry.alias_map().get(anthropic_model)
        or _composed_registry.bedrock_id_map().get(anthropic_model)
    )
    shown = anthropic_model[:_MAX_ECHOED_NAME]
    if known is not None and known.kind == "embedding":
        raise ValueError(
            f"model '{shown}' is an embedding model; use /v1/embeddings")
    if known is not None:
        raise ValueError(
            f"model '{shown}' is not served by the Anthropic Messages "
            f"route. Use /v1/chat/completions or /openai/v1/responses for "
            f"provider '{known.provider}' models."
        )
    raise ValueError(
        f"model '{shown}' is not a recognised model name."
        f"{_did_you_mean(anthropic_model, only=_composed_registry.messages_route_aliases())} "
        "The Anthropic Messages route accepts Claude family names; the full list "
        "of accepted names is served by GET /v1/models."
    )
