"""Which policy ends a RETAINED pool hold automatically, and whether one is due.

`docs/design/charge-loss.md` section 7 names the precondition for ever ending a
retention without an operator: per-tenant/account exposure accounting (shipped,
`retention_exposure.py`) and, for the one branch that can give budget back, a
capped write-off budget. This module is the settings-file side of that: the same
bundled-JSON-plus-override-path mechanism `mvp.pricing` (`STRATOCLAVE_PRICING_PATH`)
and `mvp.models` (`STRATOCLAVE_MODEL_REGISTRY_PATH`) already use, so adding this
knob does not invent a second way to configure the gateway.

The orchestration that actually ends a hold — reading the provider's invocation
log, moving money, writing the audit event — lives in `mvp._pipeline`, the same
place `provider_outcome`'s facts are turned into a retention in the first place
(`_retain_instead_of_returning`). This module only answers two questions: what is
the active policy, and is a given hold old enough to act on.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, NoReturn, Optional

from .rates import no_duplicate_keys as _no_duplicate_keys

from core.logging import get_logger

logger = get_logger(__name__)

POLICY_MANUAL = "manual"
POLICY_RECONCILE = "reconcile"
POLICY_CHARGE_HELD = "charge_held"
POLICY_RELEASE = "release"

#: Every value "policy" may take.
POLICIES = frozenset({POLICY_MANUAL, POLICY_RECONCILE, POLICY_CHARGE_HELD, POLICY_RELEASE})

#: Every value "reconcile_fallback" may take. Deliberately excludes "manual" (a
#: fallback that does nothing is not a fallback -- the hold is simply retried next
#: sweep without one) and "reconcile" itself (the thing that just found no
#: evidence cannot be its own fallback).
RECONCILE_FALLBACKS = frozenset({POLICY_CHARGE_HELD, POLICY_RELEASE})

_FILENAME = "defaults/retained_hold_resolution.json"
_SUPPORTED_SCHEMA_VERSION = 1
_PATH_ENV = "STRATOCLAVE_RETAINED_HOLD_RESOLUTION_PATH"
_DOC_FIELDS = frozenset(
    {"schema_version", "policy", "min_age_seconds", "reconcile_fallback",
     "release_write_off", "$comment"}
)
_WRITE_OFF_FIELDS = frozenset({"per_tenant_daily_microusd", "account_daily_microusd"})


@dataclass(frozen=True)
class WriteOffBudget:
    per_tenant_daily_microusd: int
    account_daily_microusd: int


@dataclass(frozen=True)
class ResolutionSettings:
    policy: str
    min_age_seconds: int
    reconcile_fallback: str
    release_write_off: WriteOffBudget


#: What ships: no automatic resolution at all, byte-for-byte today's behaviour.
#: Used both as the bundled file's content and as the safe fallback when a
#: settings file cannot be read or fails validation -- a misconfigured knob must
#: disable the automation it configures, never crash the sweep that happens to
#: be carrying it (the same "never let the reaper fail the request" rule
#: `_pipeline._sweep_expired_holds` already follows).
DEFAULT_SETTINGS = ResolutionSettings(
    policy=POLICY_MANUAL,
    min_age_seconds=120,
    reconcile_fallback=POLICY_CHARGE_HELD,
    release_write_off=WriteOffBudget(per_tenant_daily_microusd=0, account_daily_microusd=0),
)


class RetainedHoldResolutionConfigError(ValueError):
    """The retained-hold resolution settings file is malformed or self-inconsistent.

    Raised by `load_settings`; callers on the sweep path must catch this (it is
    never allowed to propagate out of a reaper pass) and fall back to
    `DEFAULT_SETTINGS`, logging loudly -- the same "configuration error on a
    money path is loud, not silently absorbed" rule `price_sources.py` states,
    except here the loud failure disables automation instead of charging a
    floor, because there is no floor for "which hold did we end automatically".
    """


def settings_path() -> str:
    """Path of the settings document actually in effect."""
    override = os.getenv(_PATH_ENV)
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _FILENAME)


def _fail(path: str, message: str) -> NoReturn:
    raise RetainedHoldResolutionConfigError(
        f"retained-hold resolution settings {path}: {message}"
    )


def _parse_write_off(path: str, raw: object) -> WriteOffBudget:
    if raw is None:
        return WriteOffBudget(per_tenant_daily_microusd=0, account_daily_microusd=0)
    if not isinstance(raw, dict):
        _fail(path, "\"release_write_off\" must be an object")
    unknown = sorted(set(raw) - _WRITE_OFF_FIELDS)
    if unknown:
        _fail(path, f"\"release_write_off\" has unknown field(s) {unknown}; "
                    f"allowed: {sorted(_WRITE_OFF_FIELDS)}")
    out = {}
    for field in _WRITE_OFF_FIELDS:
        value = raw.get(field, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            _fail(path, f"\"release_write_off.{field}\" must be a non-negative integer")
        out[field] = value
    return WriteOffBudget(**out)


def load_settings(path: Optional[str] = None) -> ResolutionSettings:
    """Read and validate the resolution-policy document into a `ResolutionSettings`.

    Raises `RetainedHoldResolutionConfigError` on anything malformed, including
    an unknown top-level or nested field (a typo is otherwise a silently dropped
    setting -- the same reasoning `models.py` and `pricing.py` already apply to
    their own documents) and a `reconcile_fallback` outside `RECONCILE_FALLBACKS`.
    Never returns a half-valid document.
    """
    path = path or settings_path()

    def fail(message: str) -> NoReturn:
        _fail(path, message)

    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh, object_pairs_hook=_no_duplicate_keys)
    except FileNotFoundError:
        fail("file not found")
    except OSError as exc:
        fail(f"cannot read: {exc}")
    except json.JSONDecodeError as exc:
        fail(f"invalid JSON: {exc}")
    if not isinstance(doc, dict):
        fail("top level must be an object")
    if doc.get("schema_version") != _SUPPORTED_SCHEMA_VERSION:
        fail(
            f"unsupported schema_version {doc.get('schema_version')!r}; "
            f"this build reads {_SUPPORTED_SCHEMA_VERSION}"
        )
    unknown_top = sorted(set(doc) - _DOC_FIELDS)
    if unknown_top:
        fail(f"unknown top-level field(s) {unknown_top}; allowed: {sorted(_DOC_FIELDS)}")

    policy = doc.get("policy", POLICY_MANUAL)
    if policy not in POLICIES:
        fail(f"\"policy\" must be one of {sorted(POLICIES)}, got {policy!r}")

    min_age_seconds = doc.get("min_age_seconds", DEFAULT_SETTINGS.min_age_seconds)
    _bad_age = (
        not isinstance(min_age_seconds, int)
        or isinstance(min_age_seconds, bool)
        or min_age_seconds < 0
    )
    if _bad_age:
        fail("\"min_age_seconds\" must be a non-negative integer")

    reconcile_fallback = doc.get("reconcile_fallback", DEFAULT_SETTINGS.reconcile_fallback)
    if reconcile_fallback not in RECONCILE_FALLBACKS:
        fail(f"\"reconcile_fallback\" must be one of {sorted(RECONCILE_FALLBACKS)}, "
             f"got {reconcile_fallback!r}")

    release_write_off = _parse_write_off(path, doc.get("release_write_off"))

    return ResolutionSettings(
        policy=policy,
        min_age_seconds=min_age_seconds,
        reconcile_fallback=reconcile_fallback,
        release_write_off=release_write_off,
    )


def active_settings() -> ResolutionSettings:
    """`load_settings()` at the path currently in effect.

    Deliberately uncached: this is read once per sweep call, never on the
    request's hot path (the sweep itself is already bounded and best-effort),
    so a small JSON file read buys an operator the ability to edit the bundled
    default or redeploy with a new `STRATOCLAVE_RETAINED_HOLD_RESOLUTION_PATH`
    without restarting every task to pick it up — the same trade `pricing.py`'s
    cache makes in the other direction for a document that IS read every
    request.
    """
    return load_settings()


def write_off_budget_active(settings: ResolutionSettings) -> bool:
    """Whether `settings` funds a release at all.

    `docs/design/charge-loss.md` section 5 states the knob as an AND — "never
    writing off more than X per tenant AND Y account-wide per day" — both bounds
    bind every release, not either one. Both default to 0, so turning on
    `policy="release"` (or a `reconcile_fallback` of `"release"`) without
    raising BOTH leaves at least one axis at its disabled value and every
    release is refused — the hold stays RETAINED, which is the safe direction
    to fail in, not an error."""
    return (
        settings.release_write_off.per_tenant_daily_microusd > 0
        and settings.release_write_off.account_daily_microusd > 0
    )


def hold_age_seconds(hold: dict[str, Any], *, now_epoch: int) -> Optional[int]:
    """How long `hold` has been RETAINED, in seconds, or `None` if that cannot be told.

    Mirrors `retention_exposure._retained_at_epoch`'s reading of `retained_at`
    (ISO-8601) with `expires_at` as the documented fallback — deliberately the
    same two fields and the same ordering, so "how old is this retention" means
    the same thing to the alarm and to the thing that might end it. A hold with
    neither is left alone rather than treated as infinitely old or brand new."""
    raw = hold.get("retained_at")
    if raw:
        try:
            from datetime import datetime, timezone

            text = str(raw).replace("Z", "+00:00")
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            at = int(parsed.timestamp())
            return max(now_epoch - at, 0)
        except (TypeError, ValueError):
            pass
    try:
        at = int(hold.get("expires_at"))
    except (TypeError, ValueError):
        return None
    if at <= 0:
        return None
    return max(now_epoch - at, 0)


def is_due(hold: dict[str, Any], settings: ResolutionSettings, *, now_epoch: int) -> bool:
    """Whether `hold` has been RETAINED for at least `settings.min_age_seconds`.

    A hold whose age cannot be determined is treated as NOT due: acting on a
    retention we cannot date is a guess, and the design this builds on
    (`charge-loss.md`) never guesses on a money path."""
    age = hold_age_seconds(hold, now_epoch=now_epoch)
    if age is None:
        return False
    return age >= settings.min_age_seconds
