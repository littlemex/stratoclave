"""The settings-file side of automatic retained-hold resolution.

No AWS and no DynamoDB here — `mvp.retained_hold_resolution` only reads and
validates a small JSON document and answers "is this hold old enough", the
same pure-arithmetic split `docs/design/charge-loss.md` draws between facts
(states) and policy (the liability table) in `provider_outcome.py`.
"""
from __future__ import annotations

import json

import pytest

from mvp import retained_hold_resolution as rhr


def _write(tmp_path, doc):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return str(path)


def test_the_bundled_default_is_manual_and_round_trips():
    settings = rhr.load_settings(rhr.settings_path())
    assert settings == rhr.DEFAULT_SETTINGS
    assert settings.policy == rhr.POLICY_MANUAL


def test_active_settings_reads_the_env_override(tmp_path, monkeypatch):
    path = _write(tmp_path, {"schema_version": 1, "policy": "charge_held"})
    monkeypatch.setenv("STRATOCLAVE_RETAINED_HOLD_RESOLUTION_PATH", path)
    assert rhr.active_settings().policy == rhr.POLICY_CHARGE_HELD


def test_missing_file_raises_rather_than_silently_defaulting(tmp_path):
    missing = str(tmp_path / "does-not-exist.json")
    with pytest.raises(rhr.RetainedHoldResolutionConfigError):
        rhr.load_settings(missing)


@pytest.mark.parametrize("policy", sorted(rhr.POLICIES))
def test_every_documented_policy_value_is_accepted(tmp_path, policy):
    path = _write(tmp_path, {"schema_version": 1, "policy": policy})
    assert rhr.load_settings(path).policy == policy


def test_an_unknown_policy_is_rejected(tmp_path):
    path = _write(tmp_path, {"schema_version": 1, "policy": "give_it_back_always"})
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="policy"):
        rhr.load_settings(path)


def test_an_unknown_top_level_field_is_rejected_not_ignored(tmp_path):
    """A typo'd key is otherwise a silently dropped setting -- the same reasoning
    `models.py` and `pricing.py` already apply to their own bundled documents."""
    path = _write(tmp_path, {"schema_version": 1, "policy": "manual", "polic": "manual"})
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="unknown top-level"):
        rhr.load_settings(path)


def test_an_unsupported_schema_version_is_rejected(tmp_path):
    path = _write(tmp_path, {"schema_version": 2, "policy": "manual"})
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="schema_version"):
        rhr.load_settings(path)


@pytest.mark.parametrize("bad", [-1, "120", 1.5, True])
def test_min_age_seconds_must_be_a_non_negative_int(tmp_path, bad):
    path = _write(tmp_path, {"schema_version": 1, "policy": "manual", "min_age_seconds": bad})
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="min_age_seconds"):
        rhr.load_settings(path)


def test_reconcile_fallback_rejects_manual_and_reconcile_itself(tmp_path):
    """A fallback that does nothing, or that recurses into the thing that just
    failed, is not a fallback -- both are refused by the schema, not merely
    discouraged."""
    for bad in ("manual", "reconcile"):
        path = _write(
            tmp_path,
            {"schema_version": 1, "policy": "reconcile", "reconcile_fallback": bad},
        )
        with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="reconcile_fallback"):
            rhr.load_settings(path)


def test_release_write_off_rejects_unknown_fields(tmp_path):
    path = _write(
        tmp_path,
        {"schema_version": 1, "policy": "release",
         "release_write_off": {"per_tenant_daily_microusd": 100, "typo_field": 1}},
    )
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="release_write_off"):
        rhr.load_settings(path)


@pytest.mark.parametrize("bad", [-1, "100", 1.5])
def test_release_write_off_values_must_be_non_negative_ints(tmp_path, bad):
    path = _write(
        tmp_path,
        {"schema_version": 1, "policy": "release",
         "release_write_off": {"per_tenant_daily_microusd": bad}},
    )
    with pytest.raises(rhr.RetainedHoldResolutionConfigError, match="release_write_off"):
        rhr.load_settings(path)


def test_write_off_budget_active_requires_both_axes_funded():
    """charge-loss.md section 5 states the cap as an AND ('per tenant AND
    account-wide'); leaving either axis at its 0 default must refuse every
    automatic release, not half-enforce the cap."""
    neither = rhr.DEFAULT_SETTINGS
    assert not rhr.write_off_budget_active(neither)

    tenant_only = rhr.ResolutionSettings(
        policy=rhr.POLICY_RELEASE, min_age_seconds=0, reconcile_fallback=rhr.POLICY_CHARGE_HELD,
        release_write_off=rhr.WriteOffBudget(per_tenant_daily_microusd=100, account_daily_microusd=0),
    )
    assert not rhr.write_off_budget_active(tenant_only)

    both = rhr.ResolutionSettings(
        policy=rhr.POLICY_RELEASE, min_age_seconds=0, reconcile_fallback=rhr.POLICY_CHARGE_HELD,
        release_write_off=rhr.WriteOffBudget(per_tenant_daily_microusd=100, account_daily_microusd=500),
    )
    assert rhr.write_off_budget_active(both)


def test_hold_age_prefers_retained_at_over_expires_at():
    hold = {"retained_at": "2030-04-01T00:00:00+00:00", "expires_at": 0}
    # A real ISO timestamp far from `now` dominates; the point is only that
    # `retained_at` is read at all when present.
    import datetime

    retained_epoch = int(
        datetime.datetime(2030, 4, 1, tzinfo=datetime.timezone.utc).timestamp()
    )
    assert rhr.hold_age_seconds(hold, now_epoch=retained_epoch + 300) == 300


def test_hold_age_falls_back_to_expires_at_when_retained_at_is_absent():
    now = 1_900_000_100
    hold = {"expires_at": now - 90}
    assert rhr.hold_age_seconds(hold, now_epoch=now) == 90


def test_hold_age_is_none_when_neither_field_is_usable():
    assert rhr.hold_age_seconds({}, now_epoch=1_900_000_100) is None
    assert rhr.hold_age_seconds({"expires_at": 0}, now_epoch=1_900_000_100) is None


def test_is_due_is_false_for_an_undatable_hold_even_with_zero_min_age():
    settings = rhr.ResolutionSettings(
        policy=rhr.POLICY_CHARGE_HELD, min_age_seconds=0,
        reconcile_fallback=rhr.POLICY_CHARGE_HELD,
        release_write_off=rhr.WriteOffBudget(0, 0),
    )
    assert rhr.is_due({}, settings, now_epoch=1_900_000_100) is False


def test_is_due_respects_min_age_seconds():
    now = 1_900_000_100
    settings = rhr.ResolutionSettings(
        policy=rhr.POLICY_CHARGE_HELD, min_age_seconds=120,
        reconcile_fallback=rhr.POLICY_CHARGE_HELD,
        release_write_off=rhr.WriteOffBudget(0, 0),
    )
    young = {"expires_at": now - 60}
    old = {"expires_at": now - 121}
    assert rhr.is_due(young, settings, now_epoch=now) is False
    assert rhr.is_due(old, settings, now_epoch=now) is True
