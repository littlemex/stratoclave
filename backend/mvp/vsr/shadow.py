"""Minimal LOCAL shadow VSR — the judgment-only router that makes the Savings
Certificate non-empty without a real external semantic router (docs/design/
vsr-savings-certificate.md; Fable "C + minimal shadow VSR" recommendation).

WHAT IT IS. A PURE, rule-based judge: given a request (the model the client asked
for + a few cheap features of the prompt), decide whether a CHEAPER model in the
same family would plausibly have sufficed, and if so emit a `shadow-advised`
suggestion. It NEVER steers execution — the client's pinned model is still what
runs and what is billed. The suggestion is recorded on the decision log so the
offline Savings Certificate can compute the POTENTIAL (not realized) saving of
having followed it.

WHY LOCAL + RULE-BASED. A real VSR (a hosted semantic classifier) is a separate,
heavier system. The wedge — "insert Stratoclave, get a savings report in week one"
— only needs a judge good enough to surface a defensible counterfactual, and
honesty about its provenance (rule id on every decision, potential kept separate
from realized, quality unmeasurable). A better judge is a drop-in replacement for
`propose()` later; the accounting boundary does not change.

TRUST BOUNDARY. This module has NO side effects and touches NO money: it returns a
suggestion or None. The caller logs it (observability) and NEVER changes routing on
it (fail-open preserved). That is the whole safety argument — a shadow judge cannot
overspend, mis-route, or corrupt the ledger because it does not act.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Optional

# Price-tier ordering, cheapest first. A shadow downgrade only ever moves DOWN this
# ladder within reach of the requested tier, so the judge can never "advise" a
# dearer model (that would be an escalation, which a cost-saving shadow never
# proposes — the certificate can still show a loss for a REAL VSR, but this local
# judge is downgrade-only by construction).
_TIER_ORDER = ("haiku", "sonnet", "opus")


def _env_true(name: str) -> bool:
    """Truthy env parse, tolerant of the common spellings so operators are not
    surprised by an asymmetric interpretation (Fable per-tenant review Low):
    true/1/yes/on all count."""
    return os.getenv(name, "").strip().lower() in ("true", "1", "yes", "on")


def _global_force_off() -> bool:
    """Operator kill-switch that sits ABOVE the per-tenant preference. Because a
    tenant's explicit True (every new tenant is provisioned ON) otherwise beats
    the env, an operator would have no single lever to stop the judge fleet-wide
    if feature extraction started throwing or adding latency (Fable per-tenant
    review High). STRATOCLAVE_SHADOW_VSR_FORCE_OFF=true forces the judge dark for
    EVERY tenant regardless of stored preference, read per request so it takes
    effect immediately without a redeploy or config rewrite."""
    return _env_true("STRATOCLAVE_SHADOW_VSR_FORCE_OFF")


def shadow_globally_forced_off() -> bool:
    """Public cheap (env-only, no I/O) check of the operator kill-switch, so a
    handler can skip the per-tenant config read entirely when the fleet is forced
    dark (Fable per-tenant review Low: avoid a cold-cache DynamoDB read on a dark
    deploy). Equivalent to the rank-0 branch of shadow_enabled()."""
    return _global_force_off()


def _global_shadow_default() -> bool:
    """The global fallback used when a tenant expresses no preference. Dark by
    default (STRATOCLAVE_SHADOW_VSR unset/false) so the judge ships inert. Read
    PER REQUEST (not memoised) so the env stays a live switch."""
    return _env_true("STRATOCLAVE_SHADOW_VSR")


def shadow_enabled(tenant_shadow: Optional[bool] = None) -> bool:
    """Resolve whether the shadow judge runs for THIS request.

    Resolution order (Fable per-tenant review):
      0. STRATOCLAVE_SHADOW_VSR_FORCE_OFF=true -> OFF, unconditionally. The
         operator kill-switch outranks every per-tenant preference so the whole
         fleet can be stopped with one env flip (no per-tenant config rewrite).
      1. tenant_shadow is True   -> ON  (this tenant opted in / provisioned ON)
      2. tenant_shadow is False  -> OFF (this tenant opted out)
      3. tenant_shadow is None   -> the global env default (dark unless set)

    The caller passes the tenant's resolved `shadow_vsr` value (read from the
    routing config it ALREADY loaded for the reserve — no extra DynamoDB read,
    and shadow.py stays free of storage dependencies).

    Dark-by-default note: for a tenant that never touched its config (None), and
    with no env set, this is False — an EXISTING tenant behaves exactly as before
    this change. NEW tenants are shipped with an explicit stored True (see
    tenant_lifecycle._provision_shadow_default); the force-off env is the lever that
    stops them without touching stored config."""
    if _global_force_off():
        return False
    if tenant_shadow is not None:
        return bool(tenant_shadow)
    return _global_shadow_default()


# Version of THIS local rule set. Rides every shadow decision record (Fable
# wiring review §c/§e) so (1) the savings certificate can attribute each
# potential saving to the exact judge that proposed it and reproduce the report,
# and (2) shadow-origin potential is distinguishable from real-VSR-origin
# advisory potential when a tenant has both. Bump when the rules change.
SHADOW_CONFIG_VERSION = "shadow-r1v1"

# The decision label a shadow suggestion logs. MUST be vsr.client's shadow label
# so savings/reconcile classify it into SHADOW_DECISIONS (enacted=False,
# potential-only) — never realized. Imported lazily in shadow_vsr_decision to
# avoid a module import cycle (client imports nothing from shadow, keep it so).


@dataclass(frozen=True)
class ShadowSuggestion:
    """A judgment-only suggestion. `model` is a client-facing model id destined for
    the SAME allowlist as any pin (though it is never enacted in shadow). `rule_id`
    records WHY, for audit — every shadow saving in the certificate is traceable to
    the rule that proposed it (Fable shadow-label review)."""

    model: str
    rule_id: str


# --- request features (cheap, no model call) --------------------------------

@dataclass(frozen=True)
class RequestFeatures:
    """The minimal, cheaply-computable features the rule judge reads. Deliberately
    tiny — a heavier classifier replaces `propose` wholesale, not this shape."""

    approx_input_tokens: int
    has_tools: bool
    has_images: bool


# Below this prompt size, and with no tools/images, a request is "simple enough"
# that the cheapest tier is a defensible counterfactual. Conservative on purpose:
# a shadow suggestion that is obviously wrong destroys the certificate's
# credibility faster than a missed saving does.
_SIMPLE_MAX_INPUT_TOKENS = int(os.getenv("STRATOCLAVE_SHADOW_SIMPLE_MAX_TOKENS", "1500"))


def _tier_of(pricing_key: str) -> Optional[int]:
    try:
        return _TIER_ORDER.index(pricing_key)
    except ValueError:
        return None


def propose(
    *,
    requested_model: str,
    features: RequestFeatures,
    resolve: Optional[Callable[[str], Optional[dict]]] = None,
    cheapest_model_for_tier: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[ShadowSuggestion]:
    """The pure rule judge. Returns a `ShadowSuggestion` for a plausible cheaper
    model, or None to advise nothing. Injectable resolvers keep it unit-testable
    with no registry/pricing import.

    RULES (v1, deliberately few and conservative):
      R1  a request with tools or images is NOT downgraded (tool-use / vision are
          the capabilities that most often need the stronger model) -> None.
      R2  a SIMPLE request (small prompt, no tools/images) currently pinned ABOVE
          the cheapest tier is advised down to the cheapest tier -> shadow-advised.
      R3  everything else (already cheapest, or large prompt) -> None.
    The rule id is stamped so each shadow saving is auditable to its reason."""
    if not requested_model:
        return None
    resolve = resolve or _default_resolver()
    cheapest_model_for_tier = cheapest_model_for_tier or _default_cheapest_for_tier

    # R1: capability-bearing requests are never downgraded.
    if features.has_tools or features.has_images:
        return None

    ent = resolve(str(requested_model))
    if ent is None:
        return None
    cur_tier = _tier_of(ent["pricing_key"])
    if cur_tier is None:
        return None  # unpriced / non-Claude family — out of this judge's scope.

    # R3a: already at the cheapest tier -> nothing to advise.
    if cur_tier == 0:
        return None
    # R3b: not a simple request -> keep the stronger model (no advice).
    if features.approx_input_tokens > _SIMPLE_MAX_INPUT_TOKENS:
        return None

    # R2: simple + above cheapest -> advise the cheapest tier's model.
    target_key = _TIER_ORDER[0]
    target_model = cheapest_model_for_tier(target_key)
    if not target_model:
        return None
    # Guard: never "advise" the same model (would be a no-op counterfactual).
    tgt = resolve(str(target_model))
    if tgt is None or tgt["bedrock_model_id"] == ent["bedrock_model_id"]:
        return None
    return ShadowSuggestion(model=target_model, rule_id="R2-simple-downgrade")


# --- default resolvers (registry-backed) ------------------------------------

def _default_resolver() -> Callable[[str], Optional[dict]]:
    from ..models import resolve_model

    def _r(model: str) -> Optional[dict]:
        try:
            e = resolve_model(str(model))
            return {"pricing_key": e.pricing_key, "bedrock_model_id": e.bedrock_model_id}
        except Exception:  # noqa: BLE001 — unknown model = out of scope, advise nothing
            return None
    return _r


def _default_cheapest_for_tier(pricing_key: str) -> Optional[str]:
    """A stable client-facing alias for the cheapest model in a price tier. Reads
    the registry; picks the first entry whose pricing_key matches, preferring a
    short alias for a clean certificate. Bedrock-served only (a shadow suggestion
    must be a model the tenant could actually have used)."""
    from ..models import registry_entries

    for e in registry_entries():
        if (e.pricing_key == pricing_key and e.kind == "chat"
                and getattr(e, "served_by", "bedrock") == "bedrock"):
            return e.aliases[0] if e.aliases else e.bedrock_model_id
    return None


# --- request-path wiring (Fable shadow-wiring review) ------------------------
#
# The single seam the route handlers call. It is the ONLY place the shadow judge
# touches a live request, and it is designed so a handler needs one line and
# carries NO error handling of its own:
#
#   * DARK BY DEFAULT: returns None instantly when shadow_enabled() is False, and
#     does so WITHOUT calling propose() — "dark" means the judge never runs, not
#     "runs and is discarded" (Fable §d).
#   * FAIL-OPEN: any exception (registry miss, pricing gap, bad features) is
#     swallowed and yields None — the judge can never break or slow a request
#     beyond the cheap pure-rule evaluation. It touches NO money and NO routing.
#   * SUPPRESSED WHEN A REAL VSR ALREADY SPOKE: the caller passes shadow ONLY when
#     the real external-VSR decision is None/non-actionable, so at most ONE vsr
#     block is ever attached to a request's decision record — no double-count of
#     the same request into `potential` (Fable §a).
#
# The returned dict mirrors vsr.client.decision_record's shape
# ({decision, suggested_model, mode, config_version}) so it flows through the
# EXACT same decision-log / reconcile / savings path as a real VSR advisory,
# classified into SHADOW_DECISIONS (enacted=False → potential only, never the
# realized headline).


def shadow_vsr_decision(*, requested_model: str,
                        features: "RequestFeatures",
                        tenant_shadow: Optional[bool] = None) -> Optional[dict]:
    """Return the shadow VSR decision dict to attach to the reserve-time decision
    record, or None to attach nothing. Dark by default, fail-open, side-effect and
    money free. See module note above. `mode` is the informational literal
    "shadow"; the AUTHORITATIVE classifier downstream is `decision`
    (DECISION_SHADOW_ADVISED ∈ SHADOW_DECISIONS), never `mode`.

    `tenant_shadow` is the calling tenant's resolved per-tenant preference
    (True/False/None) from the routing config the caller already loaded; None
    falls back to the global env default. See shadow_enabled()."""
    if not shadow_enabled(tenant_shadow):
        return None
    try:
        from .client import DECISION_SHADOW_ADVISED

        suggestion = propose(requested_model=requested_model, features=features)
        if suggestion is None:
            return None
        return {
            "decision": DECISION_SHADOW_ADVISED,
            "suggested_model": suggestion.model,
            "mode": "shadow",
            "config_version": SHADOW_CONFIG_VERSION,
            "rule_id": suggestion.rule_id,
        }
    except Exception:  # noqa: BLE001 — advisory + fail-open; never break a request.
        return None


def extract_features_openai(*, approx_input_tokens: int,
                            tools: object = None, messages: object = None,
                            ) -> RequestFeatures:
    """Cheap features from an OpenAI-family request (chat.completions / responses).
    NO prompt text is read — only a bool for tool presence, a bool for any image
    content part, and the caller's already-computed token estimate. Deliberately
    conservative: on any doubt it reports the capability PRESENT (has_tools/
    has_images True) so a capability-bearing request is never downgraded."""
    has_tools = bool(tools)
    has_images = False
    try:
        for m in (messages or []):
            content = getattr(m, "content", None)
            if content is None and isinstance(m, dict):
                content = m.get("content")
            if isinstance(content, list):
                for part in content:
                    ptype = (part.get("type") if isinstance(part, dict)
                             else getattr(part, "type", None))
                    if ptype in ("image_url", "input_image", "image"):
                        has_images = True
                        break
            if has_images:
                break
    except Exception:  # noqa: BLE001 — feature miss = report capability present.
        has_images = True
    return RequestFeatures(approx_input_tokens=max(int(approx_input_tokens), 0),
                           has_tools=has_tools, has_images=has_images)


def extract_features_anthropic(*, approx_input_tokens: int,
                               tools: object = None, messages: object = None,
                               ) -> RequestFeatures:
    """Cheap features from an Anthropic /v1/messages request. Same contract as
    extract_features_openai: bools only, no prompt text, conservative on doubt."""
    has_tools = bool(tools)
    has_images = False
    try:
        for m in (messages or []):
            content = getattr(m, "content", None)
            if content is None and isinstance(m, dict):
                content = m.get("content")
            if isinstance(content, list):
                for part in content:
                    ptype = (part.get("type") if isinstance(part, dict)
                             else getattr(part, "type", None))
                    if ptype == "image":
                        has_images = True
                        break
            if has_images:
                break
    except Exception:  # noqa: BLE001 — feature miss = report capability present.
        has_images = True
    return RequestFeatures(approx_input_tokens=max(int(approx_input_tokens), 0),
                           has_tools=has_tools, has_images=has_images)
