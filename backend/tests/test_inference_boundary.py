"""The inference boundary (`mvp.inference_boundary`, STRATOCLAVE_INFERENCE_REGIONS).

With a boundary, a model entry is part of the deployment only if every region a
call through it can be served in lies inside the boundary and the gateway calls it
from inside. Without one, everything is as before, except that among variants of
one model sharing a name, the one whose destinations include this deployment's
region serves it.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from mvp import inference_boundary as ib
from mvp import models
from mvp.models import ModelEntry

JAPAN = "ap-northeast-1,ap-northeast-3"
JP_REACH = ("ap-northeast-1", "ap-northeast-3")
US_REACH = ("us-east-1", "us-east-2", "us-west-2")


def _entry(model_id, region, reach, *, scope="jp", aliases=None, wire="messages", family=None):
    return ModelEntry(
        provider="anthropic", bedrock_model_id=model_id, bedrock_region=region,
        aliases=tuple(aliases or (model_id,)), wire_protocol=wire, pricing_key="opus",
        profile_scope=scope, model_family=family or model_id.split(".")[-1],
        inference_regions=reach)


@pytest.fixture
def japan(monkeypatch):
    monkeypatch.setenv(ib.ENV, JAPAN)
    monkeypatch.setenv("BEDROCK_REGION", "ap-northeast-1")
    models.reset_composed_registry_for_test()
    yield
    models.reset_composed_registry_for_test()


# --- parsing -------------------------------------------------------------------

def test_unset_means_no_boundary():
    assert ib.parse(None) is None


@pytest.mark.parametrize("raw", ["", " ", "ap-northeast-1,", "ap-northeast-1,,us-east-1",
                                 "tokyo", "ap-northeast-1,ap-northeast-1", "AP-NORTHEAST-1"])
def test_a_set_but_unusable_value_is_an_error_never_no_boundary(raw):
    with pytest.raises(ib.BoundaryConfigError):
        ib.parse(raw)


def test_a_region_list_parses_with_spaces():
    assert ib.parse(" ap-northeast-1 , ap-northeast-3 ") == frozenset(JP_REACH)


# --- the rule ------------------------------------------------------------------

FIXTURE = [
    _entry("us.anthropic.m-a", "us-east-1", US_REACH, scope="us", aliases=["m-a"], family="m-a"),
    _entry("jp.anthropic.m-a", "ap-northeast-1", JP_REACH, aliases=["m-a"], family="m-a"),
    _entry("apac.anthropic.m-b", "ap-northeast-1", ("ap-northeast-1", "ap-southeast-2"), scope="apac"),
    _entry("global.anthropic.m-c", "ap-northeast-1", (ib.UNBOUNDED,), scope="global"),
    _entry("qwen.direct-tokyo", "ap-northeast-1", ("ap-northeast-1",), scope="no_profile"),
    _entry("qwen.direct-virginia", "us-east-1", ("us-east-1",), scope="no_profile"),
    _entry("jp.anthropic.never-recorded", "ap-northeast-1", None),
    _entry("jp.anthropic.recorded-from-osaka", "ap-northeast-3", JP_REACH),
]


def test_with_japan_only_entries_served_inside_japan_from_tokyo_remain():
    kept, excluded = ib.compose(FIXTURE, boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert [e.bedrock_model_id for e in kept] == ["jp.anthropic.m-a", "qwen.direct-tokyo"]
    reasons = {x.bedrock_model_id: x.reason for x in excluded}
    assert "outside the boundary" in reasons["us.anthropic.m-a"]
    assert "ap-southeast-2" in reasons["apac.anthropic.m-b"]
    assert "any region" in reasons["global.anthropic.m-c"]
    assert "outside the boundary" in reasons["qwen.direct-virginia"]
    assert "never recorded" in reasons["jp.anthropic.never-recorded"]
    assert "ap-northeast-3" in reasons["jp.anthropic.recorded-from-osaka"]


def test_without_a_boundary_only_same_name_variants_are_chosen_between():
    kept, excluded = ib.compose(FIXTURE, boundary=None, primary="us-east-1")
    ids = [e.bedrock_model_id for e in kept]
    # the jp. variant of m-a is hidden (it cannot be called from us-east-1), so the
    # us. one keeps the shared name with no conflict
    assert "us.anthropic.m-a" in ids and "jp.anthropic.m-a" not in ids
    # everything else is served exactly as before, including unknown reach and
    # direct ids whatever their region
    for model_id in ("global.anthropic.m-c", "qwen.direct-tokyo", "qwen.direct-virginia",
                     "jp.anthropic.never-recorded"):
        assert model_id in ids
    assert not any(x.reason.startswith(ib.ALIAS_CONFLICT) for x in excluded)


def test_without_a_boundary_a_tokyo_deployment_gets_the_japan_variant():
    kept, _ = ib.compose(FIXTURE, boundary=None, primary="ap-northeast-1")
    owners = {a: e.bedrock_model_id for e in kept for a in e.aliases}
    assert owners["m-a"] == "jp.anthropic.m-a"


def test_a_responses_entry_is_judged_by_where_it_is_called():
    """The OpenAI-compatible surface calls each entry in its own region, so it need
    not be the deployment's Converse region, only inside the boundary."""
    inside = _entry("jp.openai.x", "ap-northeast-3", JP_REACH, wire="responses")
    outside = _entry("jp.openai.y", "us-east-2", JP_REACH, wire="responses")
    kept, excluded = ib.compose([inside, outside], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept == (inside,)
    assert "us-east-2" in excluded[0].reason


# --- an activated row duplicating a now-bundled model (#389) --------------------

def test_an_activated_duplicate_of_a_bundled_model_is_not_a_conflict():
    """An operator who activated a model through the ops path, then upgraded to a
    release of this repo that also ships that SAME model statically with the same
    alias (the PR #386 shape), ends up with two `ModelEntry` objects for one model,
    both inside the boundary. That is identity, not a naming collision, and must
    settle deterministically rather than reach the `ALIAS_CONFLICT` path."""
    bundled = _entry("jp.anthropic.claude-opus-4-7", "ap-northeast-1", JP_REACH,
                     aliases=["claude-opus-4-7"], family="claude-opus-4-7")
    activated = _entry("jp.anthropic.claude-opus-4-7", "ap-northeast-1", JP_REACH,
                       aliases=["claude-opus-4-7"], family="claude-opus-4-7")
    kept, excluded = ib.compose([bundled, activated], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept[0] is bundled  # the FIRST declared copy wins, by identity not equality
    assert [x.kind for x in excluded] == [ib.VARIANT]
    assert not any(x.kind == ib.ALIAS_CONFLICT for x in excluded)


def test_a_general_bundled_entry_shadows_an_entitlement_required_activated_row():
    """The exact shape the Opus 5.6 default-model change (2026-12-24) relies on:
    a model onboarded through discovery/promotion/activation always has
    `access="entitlement_required"` in its stored row (`mvp/discovery/promotion.py`
    never writes it any other way), but a LATER release that also ships the same
    model statically, as `general`, must not leave the gated row able to win the
    dedup. `bundled` is declared first (as `_REGISTRY + activated` always orders
    them in `mvp.models._ComposedRegistry._refresh_locked`), so it is the one
    `compose()` keeps; the access level a caller actually gets is whichever entry
    survives, not whichever entry claims the id in the activated-rows table."""
    bundled = _entry("us.anthropic.claude-opus-5-6", "us-east-1", US_REACH, scope="us",
                     aliases=["claude-opus-5-6"], family="claude-opus-5-6")
    assert bundled.access == "general"  # ModelEntry's own default; not set explicitly above
    activated = dataclasses.replace(bundled, access="entitlement_required")
    kept, excluded = ib.compose([bundled, activated], boundary=None, primary="us-east-1")
    assert kept[0] is bundled
    assert kept[0].access == "general"
    assert [x.kind for x in excluded] == [ib.VARIANT]
    # Resolution by alias and by Bedrock id both land on the general copy -- the
    # two index maps `mvp.models._ComposedRegistry._refresh_locked` builds from
    # `kept` (`alias_map`, `bedrock_id_map`) are both derived from this same list.
    by_alias = {a: e for e in kept for a in e.aliases}
    by_id = {e.bedrock_model_id: e for e in kept}
    assert by_alias["claude-opus-5-6"].access == "general"
    assert by_id["us.anthropic.claude-opus-5-6"].access == "general"


def test_an_out_of_boundary_duplicate_never_evicts_the_in_boundary_copy():
    """The same model, same alias, declared twice -- but only one declaration can
    actually be served here. Identity must be resolved AFTER the boundary rule, so
    a copy outside the boundary (declared first) can never win the dedup and push
    out the copy that is actually reachable."""
    outside = _entry("vendor.model-x", "us-east-1", US_REACH, scope="us",
                     aliases=["model-x"], family="model-x")
    inside = _entry("vendor.model-x", "ap-northeast-1", JP_REACH,
                    aliases=["model-x"], family="model-x")
    kept, excluded = ib.compose([outside, inside], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept == (inside,)
    assert excluded[0].kind == ib.OUTSIDE
    assert excluded[0].bedrock_model_id == "vendor.model-x"


def test_the_same_id_under_disjoint_aliases_is_never_a_dedup_target():
    """Two rows that happen to share a `bedrock_model_id` but claim no alias in
    common are not an alias collision at all -- the existing rule ("an entry that
    shares no name is never left out") must still hold; identity dedup only fires
    where an alias is actually contested."""
    first = _entry("vendor.model-y", "ap-northeast-1", JP_REACH,
                   aliases=["model-y"], family="model-y")
    second = _entry("vendor.model-y", "ap-northeast-1", JP_REACH,
                    aliases=["model-y-custom"], family="model-y")
    kept, excluded = ib.compose([first, second], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept == (first, second)
    assert excluded == ()


def test_the_same_id_under_disjoint_aliases_is_unaffected_without_a_boundary():
    first = _entry("vendor.model-y", "ap-northeast-1", JP_REACH,
                   aliases=["model-y"], family="model-y")
    second = _entry("vendor.model-y", "ap-northeast-1", JP_REACH,
                    aliases=["model-y-custom"], family="model-y")
    kept, excluded = ib.compose([first, second], boundary=None, primary="ap-northeast-1")
    assert kept == (first, second)
    assert excluded == ()


def test_the_same_id_sharing_an_alias_without_a_boundary_still_ranks_by_primary():
    """Without a boundary, two declarations of the same model that DO share an
    alias are resolved by the pre-existing `preferred` rank (closest to `primary`),
    exactly as two genuinely different variants are -- this PR must not short-
    circuit that ranking just because the two declarations share a
    `bedrock_model_id`."""
    declared_first = _entry("vendor.model-z", "us-east-1", US_REACH, scope="us",
                            aliases=["model-z"], family="model-z")
    closer_to_primary = _entry("vendor.model-z", "ap-northeast-1", JP_REACH,
                               aliases=["model-z"], family="model-z")
    kept, excluded = ib.compose([declared_first, closer_to_primary], boundary=None,
                                primary="ap-northeast-1")
    assert kept == (closer_to_primary,)
    assert excluded[0].kind == ib.VARIANT


def test_a_duplicate_that_also_claims_a_different_models_alias_still_conflicts():
    """A row that is a benign duplicate of one entry under one alias must still
    raise `ALIAS_CONFLICT` if one of its OTHER aliases collides with a genuinely
    different model -- and the message must name that OTHER model, not itself."""
    original = _entry("vendor.model-a", "ap-northeast-1", JP_REACH,
                      aliases=["model-a"], family="model-a")
    other_model = _entry("vendor.model-b", "ap-northeast-1", JP_REACH,
                         aliases=["model-b"], family="model-b")
    duplicate_plus_clash = _entry("vendor.model-a", "ap-northeast-1", JP_REACH,
                                  aliases=["model-a", "model-b"], family="model-a")
    kept, excluded = ib.compose([original, other_model, duplicate_plus_clash],
                                boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept == (original, other_model)
    assert [x.kind for x in excluded] == [ib.ALIAS_CONFLICT]
    assert excluded[0].bedrock_model_id == "vendor.model-a"
    assert "model-b" in excluded[0].reason and "vendor.model-b" in excluded[0].reason


def test_an_activated_duplicate_of_a_bundled_model_does_not_crash_startup(japan, monkeypatch):
    """End to end, through the real composed registry: an already-activated model
    that this release also ships statically, identical `bedrock_model_id` and
    alias, inside the boundary, must not take down the whole deployment's startup
    the way a genuine two-models-one-name conflict does."""
    from mvp.discovery import activation

    duplicate = _entry("jp.anthropic.claude-opus-4-7", "ap-northeast-1", JP_REACH,
                       aliases=["claude-opus-4-7"], family="claude-opus-4-7")
    monkeypatch.setattr(activation, "list_activated_entries",
                        lambda: [SimpleNamespace(entry=duplicate)])
    models.reset_composed_registry_for_test()
    entries = models.registry_entries()
    exclusions = models.registry_exclusions()
    # Not just "no ALIAS_CONFLICT" (true if the monkeypatch silently stopped taking
    # effect) -- the duplicate must actually have been seen and excluded as VARIANT.
    duplicate_exclusions = [x for x in exclusions if x.bedrock_model_id == "jp.anthropic.claude-opus-4-7"]
    assert len(duplicate_exclusions) == 1 and duplicate_exclusions[0].kind == ib.VARIANT
    assert not any(x.kind == ib.ALIAS_CONFLICT for x in exclusions)
    ib.check_startup(entries=entries, exclusions=exclusions,
                     default_model="jp.anthropic.claude-opus-4-7")
    assert models.resolve_model("claude-opus-4-7").bedrock_model_id == "jp.anthropic.claude-opus-4-7"


def test_an_activated_duplicate_never_overrides_the_static_entrys_confirmed_ceiling(
    japan, monkeypatch,
):
    """#397 item 2's missing positive test: when a statically-shipped entry and an
    `ACTIVE` row share one `bedrock_model_id` (and alias), `compose()`'s existing
    precedence -- the static entry wins, the row is excluded as a non-fatal
    `VARIANT` (#389) -- was read from the code, not exercised end to end, by any
    test before this one. `defaults/models.json`'s own `jp.anthropic.claude-opus-
    4-7` carries a live-probed, CONFIRMED `max_output_tokens=128000` (#395); the
    `duplicate` ACTIVE row built here, like a model onboarded purely through
    discovery/promotion/activation, carries the UNCONFIRMED default (`_entry`'s own
    helper sets no `max_output_tokens`, i.e. `None`) -- so if precedence ever
    silently flipped to favour the ACTIVE row (byte-identical `bedrock_model_id`
    and alias, so a naive "last one wins" composition would not even notice), a
    caller's `max_tokens` would be checked against the UNCONFIRMED flat ceiling
    instead of the real one: #395's exact symptom, reappearing by a different
    route than #397 item 2's first bullet (onboarding a model that was NEVER also
    added statically) already covers. Checked through BOTH lookup forms --
    `resolve_model`'s alias map and its Bedrock-id map -- since #397's own text
    calls out "by both alias and Bedrock-ID lookup" as what the missing test must
    cover; `canonical_model_id` and the routing-chain matcher above both resolve
    through the alias map, and a client or an admin write path can equally well
    spell the same model by its raw Bedrock id."""
    from mvp.discovery import activation

    duplicate = _entry("jp.anthropic.claude-opus-4-7", "ap-northeast-1", JP_REACH,
                       aliases=["claude-opus-4-7"], family="claude-opus-4-7")
    assert duplicate.max_output_tokens is None  # the ACTIVE-row side of the collision
    monkeypatch.setattr(activation, "list_activated_entries",
                        lambda: [SimpleNamespace(entry=duplicate)])
    models.reset_composed_registry_for_test()

    by_alias = models.resolve_model("claude-opus-4-7")
    by_bedrock_id = models.resolve_model("jp.anthropic.claude-opus-4-7")
    assert by_alias.max_output_tokens == 128000
    assert by_bedrock_id.max_output_tokens == 128000
    # Both lookups must also have landed on the SAME object -- the static entry,
    # not two different entries that merely happen to agree on this one field.
    assert by_alias is by_bedrock_id


def test_a_self_hosted_entry_is_not_bedrock_inference_and_is_untouched():
    vllm = ModelEntry(provider="qwen", bedrock_model_id="local-model", bedrock_region="self-hosted",
                      aliases=("local-model",), wire_protocol="messages", pricing_key="opus",
                      served_by="vllm", endpoint_key="k", profile_scope="no_profile",
                      model_family="local-model")
    kept, _ = ib.compose([vllm], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert kept == (vllm,)


# --- the registry, end to end ----------------------------------------------------

def test_the_bundled_registry_under_a_japan_boundary_serves_only_japan(japan):
    entries = models.registry_entries()
    assert entries and all(e.bedrock_model_id.startswith("jp.") for e in entries)
    assert models.resolve_model("claude-opus-4-7").bedrock_model_id == "jp.anthropic.claude-opus-4-7"
    assert models.resolve_model("claude-sonnet-5-5").bedrock_model_id == "jp.anthropic.claude-sonnet-5-5"
    with pytest.raises(ValueError):
        models.resolve_model("claude-opus-5")  # US-only model: not available here
    with pytest.raises(ValueError):
        models.resolve_model("us.anthropic.claude-opus-4-7")


@pytest.mark.parametrize("region", ["us-east-1", "us-east-2", "us-west-2"])
def test_without_a_boundary_a_us_deployment_serves_exactly_the_bundled_us_list(monkeypatch, region):
    """The golden check: what a US deployment serves is unchanged by the Japan
    entries, which are declared after the US ones and hidden from it."""
    monkeypatch.delenv(ib.ENV, raising=False)
    monkeypatch.setenv("BEDROCK_REGION", region)
    models.reset_composed_registry_for_test()
    served = [e.bedrock_model_id for e in models.registry_entries()]
    bundled_non_jp = [e.bedrock_model_id for e in models._REGISTRY if not e.bedrock_model_id.startswith("jp.")]
    assert served == bundled_non_jp
    models.reset_composed_registry_for_test()


def test_every_japan_entry_is_declared_after_its_us_variant():
    order = {e.bedrock_model_id: i for i, e in enumerate(models._REGISTRY)}
    for e in models._REGISTRY:
        if e.bedrock_model_id.startswith("jp."):
            twin = "us." + e.bedrock_model_id[len("jp."):]
            if twin in order:
                assert order[twin] < order[e.bedrock_model_id]


def test_an_unreadable_activation_store_still_leaves_only_the_boundary(japan, monkeypatch):
    from mvp.discovery import activation

    def unreachable():
        raise activation.ActivationStoreUnavailable("down")

    monkeypatch.setattr(activation, "list_activated_entries", unreachable)
    models.reset_composed_registry_for_test()
    assert all(e.bedrock_model_id.startswith("jp.") for e in models.registry_entries())
    with pytest.raises(ValueError):
        models.resolve_model("us.anthropic.claude-opus-4-7")


def test_the_view_before_the_first_refresh_follows_the_same_rule():
    """The initial maps are built from the bundled entries as compose leaves them,
    so even before a refresh the shared names go to the US variants here."""
    assert models._STATIC_ALIAS_MAP["claude-opus-4-7"].bedrock_model_id == "us.anthropic.claude-opus-4-7"
    assert not any(e.bedrock_model_id.startswith("jp.") for e in models._STATIC_VIEW)


def test_under_a_boundary_the_listing_and_legacy_resolver_agree(japan):
    assert models.resolve_bedrock_model("claude-opus-4-7") == "jp.anthropic.claude-opus-4-7"


def test_an_activated_entry_outside_the_boundary_is_not_served(japan, monkeypatch):
    from mvp.discovery import activation

    outside = _entry("us.anthropic.activated", "us-east-1", US_REACH, scope="us")
    inside = _entry("jp.anthropic.activated", "ap-northeast-1", JP_REACH)
    monkeypatch.setattr(activation, "list_activated_entries",
                        lambda: [SimpleNamespace(entry=outside), SimpleNamespace(entry=inside)])
    models.reset_composed_registry_for_test()
    ids = {e.bedrock_model_id for e in models.registry_entries()}
    assert "jp.anthropic.activated" in ids and "us.anthropic.activated" not in ids


# --- the call path -----------------------------------------------------------------

def test_no_failover_region_under_a_boundary(japan, monkeypatch):
    from mvp.routing import chains

    monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "ap-northeast-3,us-west-2")
    assert chains.failover_regions() == []
    chains.reset_catalog()
    targets = chains.resolve_chain("claude-opus-4-7").targets
    assert [(t.model_id, t.region) for t in targets] == [("jp.anthropic.claude-opus-4-7", "ap-northeast-1")]
    chains.reset_catalog()


def test_no_module_builds_a_bedrock_runtime_client_but_the_one_factory():
    """Every bedrock-runtime client comes from `_bedrock_clients`, where the region
    is checked, so no code path can reach a region the boundary does not allow."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    for path in root.rglob("*.py"):
        if "tests" in path.parts or ".venv" in path.parts or "site-packages" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        builder = {id(n) for f in ast.walk(tree)
                   if isinstance(f, ast.FunctionDef) and f.name == "_build_client"
                   and path.name == "_bedrock_clients.py" for n in ast.walk(f)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and id(node) not in builder and any(
                    isinstance(a, ast.Constant) and a.value == "bedrock-runtime"
                    for a in [*node.args, *(k.value for k in node.keywords)]):
                offenders.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    assert offenders == []


def test_no_bedrock_client_is_built_for_a_region_outside_the_boundary(japan):
    from mvp import _bedrock_clients, _openai_transport

    _bedrock_clients.reset_client_cache()
    with pytest.raises(ib.RegionOutsideBoundary):
        _bedrock_clients.bedrock_runtime_client("us-east-1")
    with pytest.raises(ib.RegionOutsideBoundary):
        _openai_transport.sync_client("us-east-2")
    with pytest.raises(ib.RegionOutsideBoundary):
        _openai_transport.async_client("us-east-2")
    assert _bedrock_clients.bedrock_runtime_client("ap-northeast-1") is not None
    _bedrock_clients.reset_client_cache()


# --- startup -------------------------------------------------------------------------

def _startup(default_model):
    ib.check_startup(entries=models.registry_entries(), exclusions=models.registry_exclusions(),
                     default_model=default_model)


def test_startup_accepts_a_coherent_japan_deployment(japan):
    _startup("jp.anthropic.claude-opus-4-7")


def test_startup_refuses_a_default_model_outside_the_boundary(japan):
    with pytest.raises(ib.BoundaryConfigError, match="DEFAULT_BEDROCK_MODEL"):
        _startup("us.anthropic.claude-opus-4-7")


def test_startup_refuses_a_bedrock_region_outside_the_boundary(japan, monkeypatch):
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    models.reset_composed_registry_for_test()
    with pytest.raises(ib.BoundaryConfigError, match="BEDROCK_REGION, else AWS_REGION"):
        _startup("jp.anthropic.claude-opus-4-7")


def test_startup_refuses_when_nothing_can_be_served(monkeypatch):
    monkeypatch.setenv(ib.ENV, "eu-west-3")
    monkeypatch.setenv("BEDROCK_REGION", "eu-west-3")
    models.reset_composed_registry_for_test()
    with pytest.raises(ib.BoundaryConfigError, match="no model"):
        _startup("jp.anthropic.claude-opus-4-7")
    models.reset_composed_registry_for_test()


def test_startup_refuses_two_models_sharing_a_name_inside_the_boundary(monkeypatch):
    monkeypatch.setenv(ib.ENV, JAPAN)
    monkeypatch.setenv("BEDROCK_REGION", "ap-northeast-1")
    a = _entry("jp.anthropic.x", "ap-northeast-1", JP_REACH, aliases=["same"], family="x")
    b = _entry("qwen.y", "ap-northeast-1", ("ap-northeast-1",), scope="no_profile", aliases=["same"], family="y")
    kept, excluded = ib.compose([a, b], boundary=frozenset(JP_REACH), primary="ap-northeast-1")
    assert [x.kind for x in excluded] == [ib.ALIAS_CONFLICT]
    with pytest.raises(ib.BoundaryConfigError, match="share a name"):
        ib.check_startup(entries=kept, exclusions=excluded, default_model="jp.anthropic.x")


def test_startup_does_nothing_without_a_boundary(monkeypatch):
    monkeypatch.delenv(ib.ENV, raising=False)
    ib.check_startup(entries=(), exclusions=(), default_model="anything")


def test_startup_is_called_from_the_real_lifespan_before_the_seed(monkeypatch):
    import asyncio

    import main
    import mvp.price_sources as price_sources

    monkeypatch.setenv(ib.ENV, JAPAN)
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    models.reset_composed_registry_for_test()
    monkeypatch.setattr(price_sources, "validate_configuration", lambda: "bundled")
    reached = []
    monkeypatch.setattr("bootstrap.seed_all", lambda: reached.append(True))

    async def once():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(ib.BoundaryConfigError, match="BEDROCK_REGION"):
        asyncio.run(once())
    assert not reached
    models.reset_composed_registry_for_test()


# --- the bundled data ------------------------------------------------------------------

# Bundled entries whose profile Bedrock no longer knows (retired models), so their
# destinations cannot be recorded; with a boundary they are left out.
_UNRECORDABLE = {
    "us.anthropic.claude-opus-4-20250514-v1:0", "us.anthropic.claude-3-7-sonnet-20250219-v1:0",
    "us.anthropic.claude-3-5-haiku-20241022-v1:0", "us.anthropic.claude-3-opus-20240229-v1:0",
}


def test_every_bundled_bedrock_entry_records_its_destinations():
    missing = {e.bedrock_model_id for e in models._REGISTRY
               if e.served_by == "bedrock" and e.inference_regions is None}
    assert missing == _UNRECORDABLE


def test_a_direct_id_records_exactly_the_region_it_is_called_in():
    for e in models._REGISTRY:
        if e.profile_scope == models.NO_PROFILE_SCOPE and e.inference_regions is not None:
            assert e.inference_regions == (e.bedrock_region,), e.bedrock_model_id


def _registry_with(tmp_path, extra):
    import json

    doc = json.load(open(models.registry_path(), encoding="utf-8"))
    doc["models"].append(extra)
    path = tmp_path / "models.json"
    path.write_text(json.dumps(doc))
    return str(path)


def _jp_twin(**changes):
    import json

    doc = json.load(open(models.registry_path(), encoding="utf-8"))
    us = next(m for m in doc["models"] if m["bedrock_model_id"] == "us.anthropic.claude-opus-5")
    twin = dict(us, bedrock_model_id="jp.anthropic.claude-opus-5", profile_scope="jp",
                jurisdiction="jp", bedrock_region="ap-northeast-1", inference_regions=list(JP_REACH))
    twin.update(changes)
    return twin


def test_a_true_variant_may_share_the_name(tmp_path):
    models.load_registry(_registry_with(tmp_path, _jp_twin()))


@pytest.mark.parametrize("change", [
    {"model_family": "other-model"},
    {"pricing_key": "sonnet"},
    {"profile_scope": "us", "jurisdiction": "us", "bedrock_model_id": "us.anthropic.claude-opus-5b"},
    {"aliases": ["claude-opus-5", "extra-name"]},
    {"bedrock_region": "us-east-1"},
])
def test_only_a_true_variant_may_share_a_name(tmp_path, change):
    with pytest.raises(ValueError, match="is claimed by"):
        models.load_registry(_registry_with(tmp_path, _jp_twin(**change)))


def test_an_alias_may_never_equal_another_entrys_bedrock_id(tmp_path):
    with pytest.raises(ValueError, match="is claimed by"):
        models.load_registry(_registry_with(tmp_path, _jp_twin(aliases=["us.anthropic.claude-opus-5"])))
