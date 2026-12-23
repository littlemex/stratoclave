"""#397 item 1 — the P0-11 cascade must steer towards a candidate that can
actually serve a request's `max_tokens`/`thinking.type`, not only check the
model the caller happened to name.

Two things are proven here, both against real `_pipeline.reserve_credit_for_
model` + moto (the same harness `test_quota_cascade.py` uses), not mocks of
the function under test:

  1. A chain whose FIRST candidate's own confirmed ceiling is too low for the
     request, and whose SECOND candidate's ceiling covers it, now lands on
     the SECOND one -- even though the first was never quota-exhausted and
     the caller never named the second. Before #397, the cascade had no
     opinion about `max_tokens` at all, so it would have landed on the first
     (cheaper-tiered, quota-available) candidate and left it to the route's
     own post-cascade check to 400 -- which is exactly the "rejects a request
     valid for the model it ends up on" bug #397 reports, one layer down.
  2. The same shape for `thinking.type`: a chain whose first candidate's
     confirmed `thinking_types` does not include the requested type, and
     whose second one does, lands on the second.
  3. When NO candidate in the chain can serve the value, the filter falls
     back to the capability-unfiltered list rather than refusing outright --
     proven by asserting the cascade still lands on (some) candidate instead
     of raising, so the existing, correctly-worded 403/400 split is
     unaffected by this change.
"""
from __future__ import annotations

from dataclasses import dataclass

import boto3
import pytest

from dynamo.tenant_budgets import TenantBudgetsRepository, current_period
from dynamo.user_tenants import UserTenantsRepository
from mvp import _pipeline
from mvp.routing.config import _cache as _cfg_cache

# Same two models `test_max_tokens_per_model_395.py` pins by confirmed
# ceiling: Sonnet 5 at 128000, Opus 4.1 at 32000 -- real, live-probed facts on
# the shipped registry (`defaults/models.json`), not test fixtures.
SONNET_5 = "us.anthropic.claude-sonnet-5"              # confirmed ceiling 128000
OPUS_4_1 = "us.anthropic.claude-opus-4-1-20250805-v1:0"  # confirmed ceiling 32000


@dataclass
class _User:
    user_id: str
    org_id: str
    email: str = "u@example.com"


TENANT = "cascade-capability-org-397"
USER = "user-cascade-capability-397"


@pytest.fixture
def env(dynamodb_mock):
    _cfg_cache.clear()
    UserTenantsRepository().ensure(
        user_id=USER, tenant_id=TENANT, role="user", total_credit=10**12,
    )
    TenantBudgetsRepository().set_manual_limit(
        tenant_id=TENANT, period=current_period(), manual_limit_microusd=10**11,
    )
    yield
    _cfg_cache.clear()


def _put_routing_config(**item):
    tbl = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "stratoclave-user-tenants")
    tbl.put_item(Item={"user_id": "CONFIG#ROUTING", "tenant_id": TENANT, **item})
    _cfg_cache.clear()


def _reserve(model, *, tokens=1000, max_output_tokens=500,
             required_max_output_tokens=None, required_thinking_type=None):
    return _pipeline.reserve_credit_for_model(
        _User(user_id=USER, org_id=TENANT),
        tokens,
        model_name=model,
        input_tokens_est=500,
        max_output_tokens=max_output_tokens,
        wire_protocol="messages",
        required_max_output_tokens=required_max_output_tokens,
        required_thinking_type=required_thinking_type,
    )


class TestMaxOutputTokensSteersTheCascade:
    def test_cascade_skips_a_named_model_too_small_for_the_request(self, env):
        _put_routing_config(
            chain=[OPUS_4_1, SONNET_5], quotas={}, fallback_default="on",
        )
        ctx = _reserve(
            OPUS_4_1, max_output_tokens=100_000, required_max_output_tokens=100_000,
        )
        # 100000 > Opus 4.1's own 32000 ceiling, but Sonnet 5's 128000 covers
        # it -- the cascade must prefer Sonnet 5 even though it was never
        # named and Opus 4.1's quota was never exhausted.
        assert ctx.selected_model == SONNET_5

    def test_cascade_stays_on_the_named_model_when_it_already_fits(self, env):
        """Positive control: the filter must not reorder a chain that did not
        need it -- a request that fits the FIRST (named) candidate stays on
        it, proving the filter narrows only when narrowing is needed."""
        _put_routing_config(
            chain=[OPUS_4_1, SONNET_5], quotas={}, fallback_default="on",
        )
        ctx = _reserve(
            OPUS_4_1, max_output_tokens=32_000, required_max_output_tokens=32_000,
        )
        assert ctx.selected_model == OPUS_4_1

    def test_falls_back_to_the_unfiltered_chain_when_nothing_fits(self, env):
        """Neither candidate's confirmed ceiling covers a pathologically large
        request -- the filter must degrade to "no filter" (land on the first
        admissible candidate, same as pre-#397 behaviour) rather than raise,
        leaving the existing post-reservation #395 check to 400 it correctly
        with the real ceiling and model name."""
        _put_routing_config(
            chain=[OPUS_4_1, SONNET_5], quotas={}, fallback_default="on",
        )
        ctx = _reserve(
            OPUS_4_1, max_output_tokens=200_000, required_max_output_tokens=200_000,
        )
        assert ctx.selected_model in (OPUS_4_1, SONNET_5)

    def test_no_requirement_is_byte_identical_to_no_filter(self, env):
        """`required_max_output_tokens=None` (every caller with no opinion,
        or a protocol with no confirmed ceiling) must not change which
        candidate wins -- the cascade lands on the named, first-in-chain
        model exactly as it did before this field existed."""
        _put_routing_config(
            chain=[OPUS_4_1, SONNET_5], quotas={}, fallback_default="on",
        )
        ctx = _reserve(OPUS_4_1, max_output_tokens=500, required_max_output_tokens=None)
        assert ctx.selected_model == OPUS_4_1


class TestThinkingTypeSteersTheCascade:
    def test_cascade_skips_a_named_model_that_cannot_think_the_requested_type(
        self, env, monkeypatch,
    ):
        """#397 review (Finding 9): this test used to read `thinking_types`
        divergence live off the shipped registry and `pytest.skip()` itself
        if the registry ever stopped confirming it -- a passing CI run would
        then prove nothing, silently, the day that divergence disappeared
        (e.g. Opus 4.1 picking up a confirmed `thinking_types` of its own).
        Pinning two EXPLICIT, controlled `thinking_types` values onto the
        real entries instead removes that dependency: this test now proves
        the SAME thing regardless of what the registry confirms on any given
        day. Only `thinking_types` is overridden -- `wire_protocol`,
        `served_by`, and every other field the cascade's own `_servable`/
        eligibility checks read come from the REAL, live-registered entry
        (via `dataclasses.replace`), so both candidates remain genuinely
        servable; the controlled divergence is isolated to the one field
        this test is actually about.

        The replaced entries are computed ONCE, outside the patched
        function, and returned by IDENTITY (keyed on `id()` of the real
        entry `resolve_model` already caches) rather than rebuilt on every
        call. `mvp.eligibility._resolves_to` compares `resolve_model(...) is
        entry` -- a fresh `dataclasses.replace()` on every call would hand
        it a NEW object each time and fail that `is` check for every
        candidate, turning this test's own setup into a spurious
        `model_not_allowed` 403 (found live, in CI, while fixing this
        review finding)."""
        from dataclasses import replace as _replace

        from mvp import models as _models_module

        real_resolve_model = _models_module.resolve_model
        wanted = "adaptive"
        not_wanted = ("disabled",)
        real_opus_entry = real_resolve_model(OPUS_4_1)
        real_sonnet_entry = real_resolve_model(SONNET_5)
        _patched_by_identity = {
            id(real_opus_entry): _replace(real_opus_entry, thinking_types=not_wanted),
            id(real_sonnet_entry): _replace(real_sonnet_entry, thinking_types=(wanted,)),
        }

        def _resolve_with_controlled_thinking_types(model_id):
            entry = real_resolve_model(model_id)
            return _patched_by_identity.get(id(entry), entry)

        # `_pipeline._resolve_candidate_chain` re-imports `resolve_model` from
        # `mvp.models` on every call (`from .models import resolve_model as
        # _resolve_registry`), so patching the attribute on the module object
        # itself -- not a name already bound inside `_pipeline` -- is what
        # that fresh import picks up.
        monkeypatch.setattr(
            _models_module, "resolve_model", _resolve_with_controlled_thinking_types,
        )

        _put_routing_config(
            chain=[OPUS_4_1, SONNET_5], quotas={}, fallback_default="on",
        )
        ctx = _reserve(OPUS_4_1, required_thinking_type=wanted)
        assert ctx.selected_model == SONNET_5
