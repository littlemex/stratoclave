"""#397 item 2: an activated model learns its ceiling from a live probe, and the
one-time backfill fills only what a row is missing."""
from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("moto")

from mvp import models  # noqa: E402
from mvp.discovery import activation, probe  # noqa: E402


@pytest.fixture
def rows(dynamodb_mock, monkeypatch):
    """Seeds activated rows; `probed` lists what the stubbed probe was asked."""
    try:
        dynamodb_mock.create_table(
            TableName=activation.promotion_candidates_table_name(),
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                       {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                  {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST")
    except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
        pass
    base = next(e for e in models.registry_entries()
                if e.wire_protocol == "messages" and e.served_by == "bedrock")

    def seed(name, **fields):
        fields.setdefault("max_output_tokens", None)
        fields.setdefault("thinking_types", None)
        entry = replace(base, bedrock_model_id=f"vendor.{name}", aliases=(name,), **fields)
        activation.put_activated_entry(activation.ActivatedEntry(
            profile_id=name, invocation="converse", entry=entry,
            activated_at="2026-12-29T00:00:00+00:00", activated_by="admin"))

    probed = []
    answer = {"value": probe.CapabilityProbe(64_000, ("enabled",))}

    def fake(*, bedrock_model_id, region):
        probed.append(bedrock_model_id)
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    monkeypatch.setattr(probe, "probe_capabilities", fake)
    seed.probed, seed.answer = probed, answer
    return seed


def _stored():
    return {a.profile_id: (a.entry.max_output_tokens, a.entry.thinking_types)
            for a in activation.list_activated_entries(consistent=True)}


def test_a_dry_run_probes_and_writes_nothing(rows):
    rows("a")
    assert [r.outcome for r in activation.backfill_active_entry_capabilities()] == [
        activation.BackfillResult.NOT_PROBED_DRY_RUN]
    assert rows.probed == [] and _stored() == {"a": (None, None)}


def test_only_missing_facts_are_filled(rows):
    rows("empty")
    rows("half", max_output_tokens=1000)
    rows("full", max_output_tokens=2000, thinking_types=("adaptive",))
    outcomes = {r.profile_id: r.outcome
                for r in activation.backfill_active_entry_capabilities(apply=True)}
    assert outcomes["empty"] == outcomes["half"] == activation.BackfillResult.BACKFILLED
    assert outcomes["full"] == activation.BackfillResult.SKIPPED_ALREADY_CONFIRMED
    assert sorted(rows.probed) == ["vendor.empty", "vendor.half"]
    assert _stored() == {"empty": (64_000, ("enabled",)), "half": (1000, ("enabled",)),
                         "full": (2000, ("adaptive",))}


@pytest.mark.parametrize("value", [
    probe.CapabilityProbe(None, None), RuntimeError("bedrock is away")])
def test_a_probe_that_learns_nothing_changes_nothing(rows, value):
    rows("a")
    rows.answer["value"] = value
    assert [r.outcome for r in activation.backfill_active_entry_capabilities(apply=True)] == [
        activation.BackfillResult.NO_NEW_FACTS]
    assert _stored() == {"a": (None, None)}


def test_a_write_that_lost_a_race_does_not_overwrite(rows):
    rows("a", max_output_tokens=5000)
    assert activation._conditionally_backfill_capability_fields(
        "a", max_output_tokens=64_000, thinking_types=None) is False
    assert _stored()["a"][0] == 5000
