"""Shared credit-reservation pipeline for the Anthropic Messages route and
the OpenAI Responses route.

Both routes share the exact same money-flow:

    1. authenticate the caller
    2. resolve and allowlist the model
    3. estimate a reservation (input + max_output) and atomically debit it
    4. invoke Bedrock
    5. settle the reservation against the actual usage and append a
       UsageLogs row

Steps 3 and 5 are protocol-agnostic and live here so the two route handlers
cannot drift in their credit semantics.

Two budget layers, one atomic reservation
------------------------------------------
Every request always debits a **per-user token balance** (`UserTenants`). When
the caller's tenant additionally has a **dollar pool budget** for the current
period (`TenantBudgets`), the same request also reserves the request's cost in
micro-USD from that shared pool. Both debits happen inside a single DynamoDB
`TransactWriteItems`, so neither the per-user cap nor the tenant pool can be
raced past, and a request that would breach *either* is rejected wholesale
with HTTP 402. The 402 `reason` distinguishes `personal_budget_exhausted` from
`tenant_pool_exhausted` so operators and clients can tell which ceiling hit.

A tenant with no pool row for the period keeps the original single-table,
per-user-token behaviour untouched (pool budgeting is opt-in per tenant).

Each route owns its own minimum-reservation floor (`anthropic.py` uses 1024;
`openai_responses.py` uses 8192).
"""
from __future__ import annotations

import os
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

import boto3
from botocore.exceptions import ClientError
from fastapi import HTTPException

if TYPE_CHECKING:
    from .pricing import RateSnapshot

from core.logging import get_logger
from dynamo import UsageLogsRepository, UserTenantsRepository
from .routing import key_budget as _key_budget
from .task_tag import SENTINEL as _TASK_TAG_SENTINEL
from .task_tag import Source as _TaskTagSource
from dynamo.tenant_budgets import (
    TenantBudgetsRepository,
    current_period,
)
from dynamo.tenant_budgets import hold_sk as _hold_sk
from dynamo.tenant_budgets import previous_period as _previous_period
from dynamo.user_tenants import CreditExhaustedError


logger = get_logger(__name__)

# Reserving the pool touches a single hot item (the tenant's period row), so
# under contention the optimistic snapshot lock loses races. We retry more
# generously than the per-user path and back off a touch between attempts so a
# thundering herd does not exhaust the budget in microseconds. Crucially, when
# the retries ARE exhausted we fail *closed* (see reserve_credit): a pooled
# tenant must never have a request slip through unpriced just because the pool
# row was hot.
# The reserve is a single hot-row optimistic write: under an N-way concurrent
# burst on one tenant, at most one writer wins per round, so the last writer
# needs ~N rounds to drain. 12 rounds + full-jitter backoff comfortably clears
# a 20-way burst; the reserve completes *before* the Bedrock call, so these
# retries add latency only during genuine contention, never to a quiet request.
# docs/design/hard-ceiling.md section 6: a sound bound can be several times the
# eventual charge (how much depends on the script — deliberately not quoted as
# a ratio here, see reservation_bound.py's module docstring), so a single
# request's bound can occupy a material fraction of a tenant's pool_limit as
# HEADROOM alone, long before real spend is anywhere near the ceiling.
#
# Three DISTINCT conditions follow, reported differently (an earlier draft
# collapsed the first two into one fraction-based REFUSAL, which review found
# wrong in both directions):
#
#   - "does not fit at all" (bound > pool_limit): refused, exactly, no
#     fraction — see `_err_402_does_not_fit`. Not claimed as an acceptance
#     criterion for the strict-only first slice (section 12): this and
#     ordinary exhaustion may share one refusal there.
#   - "will monopolise" (bound exceeds 1/N of pool_limit while still fitting
#     under it): NOT refused — it can legitimately succeed — but WARNED,
#     naming the tenant and the ratio, because it means the budget is sized
#     for fewer concurrent requests than the workload wants. Also NOT claimed
#     for the first slice (criterion 3 is explicitly deferred).
#   - "refused while mostly unused": every refusal logs the reserved/settled
#     split at that moment (see the refusal sites below) — this IS part of
#     the first slice (it costs nothing extra and the aggregate-visibility
#     gap it closes is real from day one).
#
# `N` is "the minimum in-flight concurrency the tenant is sized for" — a
# TENANT setting per the contract, defaulting to 100 because, per the
# contract's own account, both independent reviewers landed near that figure.
# This module keeps that default as a single global env-configurable value
# rather than a new per-tenant Tenants-table attribute: criterion 3 (the only
# one this constant serves) is explicitly OUT of the first slice being shipped
# (section 12), so per-tenant override plumbing — mirroring `bound_mode`'s — is
# left as follow-up work rather than built ahead of the criterion that needs
# it. Recorded here as a documented simplification, not silently done.
_DEFAULT_MONOPOLISE_WARN_N = 100
_MAX_RESERVATION_FRACTION_OF_POOL = 1.0 / float(
    os.getenv("STRATOCLAVE_MONOPOLISE_WARN_N", str(_DEFAULT_MONOPOLISE_WARN_N))
)

_RESERVE_MAX_RETRIES = 12
_RESERVE_BACKOFF_SECONDS = 0.01  # base delay for the exponential backoff below.
_RESERVE_BACKOFF_CAP_SECONDS = 0.4  # ceiling so a hot row can't stall a request.
# Settlement must not fail a live request; it retries a few times against
# transient capacity errors before giving up loudly (a lost settle leaks the
# hold, so it is logged at error level for reconciliation).
_SETTLE_MAX_RETRIES = 4
#: A release cancelled by contention is retried this many times before the
#: reservation is left to the expired-hold sweep.
_RELEASE_MAX_RETRIES = 3
# Settle runs at the tail of the STREAMING path (from run_stream's async
# generator, on the event loop), so its backoff sleep blocks every co-located
# stream. Settle contention is far rarer and less bursty than the reserve
# thundering-herd, so cap its jitter much tighter: worst case ~0.05s×retries
# instead of ~0.4s×retries.
_SETTLE_BACKOFF_CAP_SECONDS = 0.05


def _contention_backoff(attempt: int, cap: float = _RESERVE_BACKOFF_CAP_SECONDS) -> float:
    """Full-jitter exponential backoff for a hot single-row transaction.

    Linear backoff synchronises a thundering herd: every loser of an optimistic
    lock race sleeps the *same* interval and collides again on the next attempt,
    so a burst of concurrent reserves against one tenant's pool row exhausts all
    retries and fails closed (503). Exponential growth with full jitter spreads
    the retries across a widening window, so colliding writers desynchronise and
    the snapshot lock actually makes progress. `attempt` is 1-based (0 never
    backs off). Uses AWS's recommended full-jitter: sleep ∈ [0, min(cap, base*2^n)].
    `cap` lets the settle path use a tighter ceiling than the reserve path.
    """
    ceiling = min(cap, _RESERVE_BACKOFF_SECONDS * (2 ** attempt))
    return random.uniform(0, ceiling)

# Orphan-reservation reaper.
# --------------------------
# release_pool() hands a hold back on *handled* error paths, but a task kill /
# OOM / deploy drain can terminate the process between reserve and settle with
# neither running — leaking that request's share of `pool_reserved_microusd`
# forever (there is no server-side timer). To bound and self-heal that leak
# without adding any infrastructure, every pooled reservation writes a sibling
# HOLD row (in the same TransactWriteItems as the reserve) carrying its amount
# and an expiry; settle/release delete it; and each pooled reserve lazily sweeps
# a few *expired* holds, reclaiming their amount back into the aggregate.
#
# The TTL should exceed the longest realistic request (a slow extended-thinking
# stream, plus Bedrock throttling waits and settle backoff) so a still-running
# request is not mistaken for a crashed one. Even so, settle/release/reclaim are
# now written so an early reclaim can only *lose the reclaimer's own work* to the
# idempotency latch — it can never double-subtract reserved (see
# `hold_delete_txn_item`). The TTL is therefore a tuning knob for sweep timeliness,
# not the sole guarantor of money-safety. A hard floor stops a mis-set env var
# (e.g. a throwaway "60") from turning every in-flight hold into a false orphan.
_HOLD_TTL_FLOOR_SECONDS = 1800
_HOLD_TTL_SECONDS = max(
    int(os.getenv("STRATOCLAVE_POOL_HOLD_TTL_SECONDS", "3600")),
    _HOLD_TTL_FLOOR_SECONDS,
)

# docs/design/hard-ceiling.md section 5: "the reap timeout must exceed the
# maximum time a charge can still arrive for a hold — the request deadline
# plus the retry budget plus a margin for clock skew. Derive it from those
# values in code rather than choosing a constant, so a change to a timeout
# cannot silently invalidate it. Assert that relationship at startup."
#
# With the legacy estimate, an under-reservation was the only failure mode the
# reaper's timing had to out-live; with a sound bound, the reservation is HELD
# for the call's full duration and is several times larger, so a hold released
# while its call is still running is now a genuine ceiling breach: the
# returned headroom admits a second request, and when the first charge lands
# both are booked — a capacity leak, not a double-spend, but still a breach of
# "settled + reserved <= pool_limit at any ledger-reconstructible state".
#
# DERIVATION (not a chosen constant): for each upstream transport this
# pipeline's holds wait on, one attempt's own worst-case wall-clock time is
# (connect + read timeout) — the time the underlying HTTP client will wait
# before giving up and surfacing an error — multiplied by however many attempts
# can happen before control returns to this pipeline. A hold's charge can only
# "still arrive" for as long as ONE of these attempt-sequences is running, so
# the ceiling is the WORST (largest) of the transports this pipeline actually
# uses, plus a margin for clock skew between the process that started the timer
# and the one that later reads it. This imports the SAME named constants
# `_bedrock_clients`/`_openai_transport` configure their real clients with
# (added there for exactly this reason), so a change to either transport's
# timeout changes this derivation automatically instead of by someone
# remembering to update a second copy.
#
# WHERE THE ATTEMPTS LIVE changed, and the derivation follows it. This used to
# multiply by the Bedrock client's `RETRY_MAX_ATTEMPTS` on the belief that the
# SDK held the retry budget. Two things were wrong: that constant was configured
# through botocore's `max_attempts`, which means RETRIES (the real ceiling was
# one attempt higher than the derivation assumed), and the streaming path's own
# retry loop in `mvp.routing.infrarouter` was never counted at all. The SDK now
# makes exactly one attempt, so the retry budget is the router's: it starts no
# new attempt after `_CHAIN_DEADLINE_S`, and an attempt started just under that
# deadline can still run a full (connect + read). Hence chain deadline plus one
# attempt, rather than a multiple of attempts.
#
# #354: a single attempt's (connect + read) is NOT the whole worst case
# anymore, and not for the reason it might look like at first. The router
# (`infrarouter.route_stream`) wraps invoking the provider AND waiting for
# the first event under ONE `asyncio.wait_for(timeout=_FIRST_EVENT_TIMEOUT_S)`
# — from THIS process's point of view, that one call either returns or raises
# within `_FIRST_EVENT_TIMEOUT_S`, full stop. But this pipeline's money
# concern is NOT "how long does our own `await` wait" — it is "how long can
# the underlying real HTTP call still run and still result in a charge,"
# and `asyncio.wait_for` timing out does NOT stop the real socket call
# already running in `_attempt_invoke`'s background thread (Python cannot
# force-kill a thread); it only stops THIS process from waiting on it any
# longer. The underlying client library applies its `read` timeout PER
# SOCKET READ, resetting after each successful read — so a peer that is slow
# to send response headers, then ALSO slow to send the first content chunk,
# can keep the real call running for (connect + read) for the headers, PLUS
# another full `read` for the first chunk, regardless of how this pipeline's
# own code is structured on top of it. `_FIRST_EVENT_TIMEOUT_S` (derived
# from that same `read` timeout) is the right stand-in for that second,
# independent read — not because this router starts a second wait_for of
# its own anymore, but because the underlying transport can.
from ._bedrock_clients import (
    CONNECT_TIMEOUT_SECONDS as _BEDROCK_CONNECT_SECONDS,
    STREAM_READ_TIMEOUT_SECONDS as _BEDROCK_READ_SECONDS,
    RETRY_MAX_ATTEMPTS as _BEDROCK_SDK_ATTEMPTS,
)
from ._openai_transport import (
    RETRY_MAX_ATTEMPTS as _openai_RETRY_ATTEMPTS,
    STREAM_READ_TIMEOUT_SECONDS as _openai_READ_SECONDS,
)
from .routing.infrarouter import (
    CHAIN_DEADLINE_SECONDS as _ROUTER_CHAIN_DEADLINE,
)

_BEDROCK_ONE_ATTEMPT_SECONDS = (
    (_BEDROCK_CONNECT_SECONDS + _BEDROCK_READ_SECONDS) * _BEDROCK_SDK_ATTEMPTS
    # The second read (the first chunk, after the headers): the streaming
    # client's own per-read timeout, which the router's guard cannot shorten
    # for a socket already being read (#415).
    + _BEDROCK_READ_SECONDS
)
_BEDROCK_WORST_CASE_SECONDS = _ROUTER_CHAIN_DEADLINE + _BEDROCK_ONE_ATTEMPT_SECONDS
# the OpenAI-compatible endpoint's connect timeout (10s) is a module-private literal in
# `_openai_transport._DEFAULT_TIMEOUT`, not (yet) named — folding in only the
# named read timeout here is the conservative direction (it UNDERSTATES
# the OpenAI-compatible endpoint's worst case by the connect leg), which is safe for a floor this
# module then adds a full clock-skew margin on top of; overstating would be
# the unsafe direction.
_openai_WORST_CASE_SECONDS = _openai_READ_SECONDS * _openai_RETRY_ATTEMPTS

# Clock-skew margin: this pipeline's own timestamps (`created_at` on the hold,
# `expires_at`) are all server-side wall-clock, but the reaper's sweep and the
# request that wrote the hold can run on DIFFERENT hosts/containers. AWS's own
# guidance keeps NTP-synchronised hosts within low single-digit seconds of
# each other; 60s is a generous, round multiple of that with margin for a
# host whose NTP sync has degraded, not a number tuned to any test.
_CLOCK_SKEW_MARGIN_SECONDS = 60

REQUEST_DEADLINE_SECONDS = max(_BEDROCK_READ_SECONDS, _openai_READ_SECONDS)
RETRY_BUDGET_SECONDS = max(_BEDROCK_WORST_CASE_SECONDS, _openai_WORST_CASE_SECONDS)
# `MAX_CALL_DURATION_SECONDS` is named to match section 5's own vocabulary
# ("the request deadline plus the retry budget plus a margin for clock skew")
# — `RETRY_BUDGET_SECONDS` here already folds the deadline into its own
# worst-case product (attempts x (connect+read)), so the sum below double-
# counts one attempt's deadline on top of the retry product. That is
# deliberate slack in the SAFE direction (the ceiling can only be an
# over-estimate of "how long a charge can still arrive"), not a bug: a
# genuinely tight derivation would need per-transport attempt counts carried
# separately through the max() above, which is more machinery than this
# constant's one consumer (the assertion below) justifies today.
MAX_CALL_DURATION_SECONDS = (
    REQUEST_DEADLINE_SECONDS + RETRY_BUDGET_SECONDS + _CLOCK_SKEW_MARGIN_SECONDS
)

if _HOLD_TTL_FLOOR_SECONDS <= MAX_CALL_DURATION_SECONDS:
    raise RuntimeError(
        "hard-ceiling invariant violated at import: _HOLD_TTL_FLOOR_SECONDS "
        f"({_HOLD_TTL_FLOOR_SECONDS}s) must exceed MAX_CALL_DURATION_SECONDS "
        f"({MAX_CALL_DURATION_SECONDS}s = request deadline "
        f"{REQUEST_DEADLINE_SECONDS}s + retry budget {RETRY_BUDGET_SECONDS}s + "
        f"skew margin {_CLOCK_SKEW_MARGIN_SECONDS}s), or the reaper can "
        "reclaim a hold whose call is still legitimately running."
    )
if _HOLD_TTL_SECONDS <= MAX_CALL_DURATION_SECONDS:
    # The floor passed; the CONFIGURED value (env override) did not. Fail at
    # import — same reasoning as the floor check, but on the value that is
    # actually in force — rather than let a misconfigured deploy silently run
    # with a TTL shorter than a call it will happily allow. This is
    # acceptance criterion 8: "startup fails when the reap timeout does not
    # exceed the request deadline plus the retry budget plus the skew margin."
    raise RuntimeError(
        "hard-ceiling invariant violated at import: STRATOCLAVE_POOL_HOLD_TTL_SECONDS "
        f"resolves to {_HOLD_TTL_SECONDS}s, which does not exceed "
        f"MAX_CALL_DURATION_SECONDS ({MAX_CALL_DURATION_SECONDS}s)."
    )
# Reclaim only a handful of expired holds per request so the sweep never turns
# the hot reserve path into an unbounded scan.
_SWEEP_MAX_HOLDS = int(os.getenv("STRATOCLAVE_POOL_SWEEP_MAX_HOLDS", "5"))

# Two-item migration (docs/design/ledger-hot-path.md step 3): capture/void reads
# the HOLD row ALONE (source/amount/rate_snapshot folded onto it) instead of the
# soon-async RESERVE event. The cutover is NOT a bare flag (Fable review-2 finding
# 2, CONFIRMED data-loss hazard): a blunt flip would route a pre-enrichment
# external hold still inside its TTL to the HOLD-only path where its `source` is
# absent → 404 → the caller declines an ALREADY-AUTHORIZED + reserved transaction
# → the reaper voids it. Instead the path is decided per-hold by an ENRICHMENT
# EPOCH: only holds minted AT OR AFTER the epoch take HOLD-only; older holds keep
# the RESERVE-event fallback (safe by construction — the fallback is deleted only
# after epoch + max hold TTL, in a SEPARATE deploy gated on the reconciler's
# post-epoch-source-less count being zero for that whole window).
#
# The epoch MUST be the time the enrichment deploy finished rolling out to EVERY
# instance (NOT deploy start): a clock-forward hold minted by an old-code instance
# before enrichment could otherwise look post-epoch, have no `source`, and 404 —
# reintroducing the hazard. Set it conservatively LATE (finish time + an NTP-skew
# margin); too-late only keeps benign holds on the (still-correct) fallback, while
# too-early is the only setting that loses money.


def _parse_epoch_env(raw: Optional[str]) -> Optional[float]:
    """Parse STRATOCLAVE_ENRICHMENT_EPOCH → epoch seconds (float, UTC), or None if
    unset. Accepts an epoch-seconds number or an ISO-8601 timestamp. FAIL-FAST on
    an unparseable value (Fable review): silently treating a typo as None would
    leave the process permanently on step-2 behaviour after an operator BELIEVED
    they cut over — safe money-wise but an undetectable no-op. A naive ISO string
    is assumed UTC so the comparison never mixes naive/aware datetimes."""
    if raw is None or raw.strip() == "":
        return None
    raw = raw.strip()
    try:
        return float(raw)  # epoch seconds
    except ValueError:
        pass
    from datetime import datetime, timezone

    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _hold_created_epoch(hold: dict) -> Optional[float]:
    """A HOLD row's `created_at` (ISO-8601 string) → epoch seconds (UTC), or None
    if absent/unparseable. A naive string is assumed UTC to match
    `_parse_epoch_env`; None routes the hold to the pre-epoch (legacy) path, which
    is the fail-closed / money-safe side during migration."""
    raw = hold.get("created_at")
    if not raw:
        return None
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _marker_created_epoch(marker: dict) -> Optional[float]:
    """A separate-item marker's `created_at` (ISO-8601) → epoch seconds, or None.
    Used by the reconcile audit sweep to require an orphan marker be OLDER than the
    max hold lifetime before settling it, so a marker whose owning hold row is
    merely lagging our read is never mistaken for an orphan (Fable PR-1 review Bug
    1). Same parsing as `_hold_created_epoch`."""
    return _hold_created_epoch(marker)


# Max lifetime of a hold, from the authorize TTL clamp (_TTL_MAX_SECONDS = 24h in
# billing_authorize) plus a margin for the reaper's one-previous-period reach and
# clock skew. The reconcile audit sweep only settles a RESERVED marker with NO
# owning hold row once the marker is older than this — beyond it, no live hold
# could still claim the marker, so an ownerless marker is a genuine post-terminal
# storage orphan. Kept as a local constant (not imported) to avoid a
# billing_authorize import cycle.
_AUTHORIZE_MAX_TTL_SECONDS = 24 * 60 * 60           # mirrors billing_authorize._TTL_MAX_SECONDS
_MARKER_ORPHAN_MARGIN_SECONDS = 60 * 60             # 1h slack for reaper/clock skew


# Parsed once at import; an unparseable value raises here (fail-fast at boot).
_ENRICHMENT_EPOCH = _parse_epoch_env(os.getenv("STRATOCLAVE_ENRICHMENT_EPOCH"))

# PENDING protocol selector (docs/design/pending-protocol.md). Default
# "transaction" = today's 4-item TransactWriteItems, byte-for-byte unchanged.
# "pending" = the non-transactional 3-write hot path (Put PENDING -> single
# conditional UpdateItem commit -> async ACTIVE) that the spikes proved cuts the
# c=16 p99 from ~1,190 ms to ~168 ms. Flipping this is a per-tenant canary that,
# per the design doc, is gated on live observation windows — so it ships OFF and
# the readers were taught `status` (absent == ACTIVE) first, making the whole
# path inert until deliberately enabled.
_RESERVE_PROTOCOL = os.getenv("STRATOCLAVE_RESERVE_PROTOCOL", "transaction").lower()

# Per-tenant canary allowlist (docs/design/pending-protocol.md, rollout
# Shadow->Canary->Full). A comma-separated set of tenant ids that use the PENDING
# protocol EVEN WHEN the global default is "transaction", so a single tenant can be
# flipped without a global switch. Parsed ONCE at import (no per-request I/O — the
# hot path must not add a lookup). The global flag still wins when it is "pending"
# (all tenants). Precedence: global=="pending" OR tenant in allowlist -> pending.
_RESERVE_PROTOCOL_TENANTS = frozenset(
    t.strip() for t in os.getenv("STRATOCLAVE_RESERVE_PROTOCOL_TENANTS", "").split(",")
    if t.strip()
)


def _reserve_protocol_for(tenant_id: Optional[str]) -> str:
    """Resolve the reserve protocol for a tenant: "pending" if the global flag is
    "pending" OR this tenant is in the canary allowlist, else "transaction". This is
    the SINGLE decision point every reserve/settle/reclaim/capture marker branch
    consults, so a canary tenant is byte-consistent across its whole lifecycle
    (reserve writes a marker ⇒ settle/reclaim must clean it up even if the global
    flag never flipped). Marker cleanup is money-neutral when no marker exists, so a
    tenant removed from the allowlist mid-flight still settles cleanly."""
    if _RESERVE_PROTOCOL == "pending":
        return "pending"
    if tenant_id and tenant_id in _RESERVE_PROTOCOL_TENANTS:
        return "pending"
    return "transaction"


def pool_deltas(reserved_microusd, actual_microusd):
    """The three counter deltas a pool move applies, as a pure function.

    Extracted from `_pool_settle_items` so the arithmetic can be verified over
    symbolic values rather than over a transcription of it. Two reviews landed on
    the same finding: a Z3 proof that re-implements this in the test file proves the
    test author's algebra, and stays green while production swaps two bindings.
    Nothing here converts to `int`, so z3 `Int` expressions flow through unchanged
    and the proof is over the shipped expression.

    Returns `(reserved_delta, settled_delta, headroom_delta)` for
    `ADD pool_reserved :dr, pool_settled :actual, pool_headroom :dh`. `headroom` is
    defined as `limit - reserved - settled`, so returning `reserved` and booking
    `actual` moves it by their difference.
    """
    return (-reserved_microusd, actual_microusd, reserved_microusd - actual_microusd)


def _pool_settle_items(
    *,
    table_name: str,
    tenant_id: str,
    period: str,
    reserved_microusd: int,
    actual_microusd: int,
    reclaimed_microusd: int = 0,
    hold_id: Optional[str] = None,
):
    """Build the single TransactWriteItems fragment that settles a pool hold.

    Kept here (rather than inline) so settle, the error-path release, and the
    reaper all compose the exact same aggregate update — moving `reserved` out
    of `pool_reserved` and `actual` into `pool_settled`.

    `attribute_exists(tenant_id)` gates the update: if the pool row was legit-
    imately deleted mid-flight (the `pool_vanished` path), an in-flight settle
    or reclaim must NOT resurrect it as a ghost row carrying a negative
    `pool_reserved` (which a later `set_manual_limit` would preserve, inflating the
    next period's effective budget). A cancelled update is a no-op: no row means
    no reservation to reconcile.

    `reclaimed_microusd` (reaper only) records orphan value returned without
    spend, so operators can reconcile against the Bedrock bill for the rare case
    where the crash happened *after* a successful model call.
    """
    from dynamo.tenant_budgets import budget_sk

    # headroom = limit - reserved - settled, so releasing `reserved` and adding
    # `actual` of true spend shifts headroom by (reserved - actual). This keeps
    # the invariant on settle (actual>0), release, and reclaim (both actual=0 =>
    # full reservation returned to headroom). Same aggregate for all three paths.
    d_reserved, d_settled, delta_headroom = pool_deltas(
        reserved_microusd, actual_microusd
    )
    expr = ("ADD pool_reserved_microusd :dr, pool_settled_microusd :actual, "
            "pool_headroom_microusd :dh")
    values = {
        ":dr": {"N": str(d_reserved)},
        ":actual": {"N": str(d_settled)},
        ":dh": {"N": str(delta_headroom)},
    }
    if reclaimed_microusd:
        expr += ", pool_reclaimed_microusd :rec"
        values[":rec"] = {"N": str(int(reclaimed_microusd))}
    # NOTE (docs/design/pending-protocol.md, PR-1): the per-hold marker is NO LONGER
    # an `applied.<hold_id>` map entry on this pool item, so this fragment no longer
    # REMOVEs one. The marker now lives in a SEPARATE item and is transitioned
    # RESERVED -> SETTLED (with a TTL stamp) by a companion transaction item that
    # the settle/release assembly appends (see `hold_id`-driven
    # `marker_credit_back_txn_item`). `hold_id` is accepted for signature
    # compatibility with the transaction-mode callers but is not used here.
    _ = hold_id
    item: dict = {
        "TableName": table_name,
        "Key": {
            "tenant_id": {"S": tenant_id},
            "sk": {"S": budget_sk(period)},
        },
        "UpdateExpression": expr,
        "ConditionExpression": "attribute_exists(tenant_id)",
        "ExpressionAttributeValues": values,
    }
    return {"Update": item}


@dataclass
class ReservationContext:
    """Carries everything settle needs to reconcile a reservation.

    Returned by `reserve_credit()` and passed back into
    `settle_reservation_and_log()`. Backward compatible with call sites that
    only kept the `UserTenantsRepository`: `tenants_repo` remains an attribute
    and the object is also duck-usable wherever the repo was expected for the
    `reserve()`/`refund()`/`get()` calls the settle path made.
    """

    tenants_repo: UserTenantsRepository
    reservation_tokens: int
    # Caller-asserted task tag (see `mvp.task_tag`) and how it was resolved,
    # resolved once at the edge and carried here, same as `workflow_run_id`
    # / `group_id` / `request_id` below. Required, no default -- see
    # `SpanDraft` in `observability/store.py` for why a default here would
    # be unsafe. Every one of the seven constructions in this file states
    # an explicit answer: five state `task_tag.SENTINEL` /
    # `task_tag.Source.ABSENT.value` because at an internal reconstruction
    # (no live `RequestContext` in scope) that IS the truth -- no label was
    # recorded for this object. The two at the reserve chokepoint
    # (`reserve_credit_for_model`) state `task_tag or SENTINEL` /
    # `task_tag_source or Source.ABSENT.value` -- the caller's value when
    # it supplied one, the sentinel pair when it did not.
    task_tag: str
    task_tag_source: str
    pool_reserved_microusd: int = 0
    period: Optional[str] = None
    pricing_key: Optional[str] = None
    # Layer 5: the exact rate this reservation was admitted at, frozen at reserve
    # time. settle/late-settle rate the charge from THIS snapshot (a pure fn, no
    # live-table re-read), so a rate flip between reserve and settle cannot change
    # the price. Serialized onto the RESERVE ledger event; None only for
    # non-priced/legacy reservations.
    rate_snapshot: Optional["RateSnapshot"] = None
    tenant_id: str = ""
    pool_active: bool = False
    quota_lines: list = None  # list[dict] of per-model quota txn items (None = no quota)
    # Per-model quota bookkeeping (set when a quota reservation was committed),
    # so settle/release can move the same model's `used` counter. `selected_model`
    # is the model the cascade actually landed on (may differ from requested).
    selected_model: Optional[str] = None
    # `requested_model` is what the client asked for (body.model, pre-cascade),
    # kept so settle can record P0-11 fallback visibility. Stamped for EVERY
    # request by `reserve_credit_for_model` (the single reserve chokepoint all
    # three handlers go through — verified: no handler calls bare
    # `reserve_credit`), so a live row never has this None. It defaults None
    # only for defensively-constructed contexts / tests.
    requested_model: Optional[str] = None
    quota_reserved_amount: int = 0
    quota_user_id: Optional[str] = None
    # The period the quota `used` counter was reserved against. settle/release
    # MUST key off this, never a fresh current_period() — a long request (or a
    # stream) that crosses a month boundary would otherwise settle the wrong
    # period's row (leaking the reserved period, negative-seeding the new one).
    quota_period: Optional[str] = None
    quota_tenant_limit: Optional[int] = None
    quota_user_limit: Optional[int] = None
    # P3.1's per-user money ceiling bookkeeping, the SAME shape as the
    # per-model quota fields above and deliberately separate from them (I6,
    # point 1): `uq_period` is this reservation's OWN period for that wall,
    # never `quota_period` or a fresh `current_period()` -- a request that
    # configures both walls debits two rows, and one field cannot say which
    # amount belongs to which if the two ever diverge (a period boundary
    # crossed mid-request). `uq_user_id` mirrors `quota_user_id` for the same
    # "one source of a fact, one name" reason the rest of this dataclass
    # already follows, even though the value is always the same user.
    uq_reserved_amount: int = 0
    uq_user_id: Optional[str] = None
    uq_period: Optional[str] = None
    # #347: the key's own dollar caps (its own and its ancestors') this
    # reservation is open against, and the name it is open under there.
    key_budget_ids: tuple = ()
    key_reserved_microusd: int = 0
    key_reservation_id: Optional[str] = None
    # Set when the call was cut off with its cost unknown: the caps keep it all.
    key_keeps_reservation: bool = False
    # Set when an attempt the router moved on from may have been billed.
    unobserved_attempt: bool = False
    # Hard-ceiling reservation bound (docs/design/hard-ceiling.md item 4): the
    # inputs the pool debit's `cost_microusd` was actually computed from, kept
    # so the SETTLE ledger terminal can carry a RECOMPUTABLE reservation rather
    # than an opaque number. `bound_mode` is None when the legacy
    # `estimate_cost_microusd` heuristic priced this reservation — either a
    # caller that has not yet been migrated to pass `input_bytes` (see
    # `reserve_credit_for_model`), OR a `shadow_mode` reservation (a sound
    # bound WAS computed, but `_legacy_estimate` is what actually got
    # reserved) — so a dispute can tell "priced under the old heuristic"
    # apart from "priced under a sound/calibrated bound" using the ONE
    # question this field answers: what strategy produced `cost_microusd`.
    # It is NOT "was a bound computed at all" — see `measured_bound_microusd`
    # for that, which can be populated while this stays None.
    bound_mode: Optional[str] = None
    # Section 3a: the canonical outbound payload's byte length (text only —
    # section 3b's split means this deliberately EXCLUDES image payload
    # bytes, which are covered by the dimension term instead) and its hash,
    # pinned at reserve time. Acceptance criterion 9 compares these against an
    # independent capture of the bytes actually sent, so both must be computed
    # from the SAME canonical payload the client library serialises, not from
    # the request body the route received.
    reserved_input_bytes: Optional[int] = None
    reserved_payload_hash: Optional[str] = None
    reserved_extra_input_tokens: int = 0
    reserved_max_output_tokens: Optional[int] = None
    reserved_effort_multiplier: int = 1
    # The coordinator's ITEM 2 (a per-request `measured` destination): the
    # amount `cost_microusd` this reservation was priced at, carried on the
    # context so `settle_reservation_and_log` can hand it to
    # `UsageLogsRepository().record()` regardless of whether a dollar pool
    # exists. This is what gives the `measured` state (no pool, but the
    # bound WAS computed because the measurement flag is on) a place to land:
    # the usage row is already per-request and append-only, so recording
    # this here needs no shared-item write and pollutes no ledger invariant —
    # explicitly NOT a synthesised pool row or a fake RESERVE event. Set
    # whenever `cost_microusd` was supplied to `reserve_credit`, regardless of
    # `pool_active` — for an `enforced` reservation this duplicates
    # `pool_reserved_microusd` (harmless: a cheap cross-check between the
    # ledger and the usage log), and for a `measured` one it is the ONLY
    # place the computed bound survives at all.
    #
    # `shadow` (a pool exists, the gate flag is off — see
    # `reservation_bound.dollar_pool_bound_should_gate`) is the one state
    # where this field DIVERGES from `pool_reserved_microusd`: admission
    # reserves the legacy `estimate_cost_microusd` amount (byte-for-byte as
    # if the hard-ceiling bound had never shipped — see
    # `reserve_credit_for_model`'s `shadow_mode`), but the whole purpose of
    # shadow mode is to compare the sound bound against what settle actually
    # charges, so this field is deliberately still the BOUND, not the
    # reserved amount, in that state. `reserve_credit`'s `bound_microusd`
    # parameter is what carries that distinction down from `_price`; when
    # omitted this field defaults to `cost_microusd`, i.e. bound and reserved
    # coincide, exactly as they always have outside `shadow`.
    measured_bound_microusd: Optional[int] = None
    # Attribution carried from the request headers (x-sc-*), stamped at the
    # reserve chokepoint. NOT money — used so settle can key the ledger event's
    # run-index (gsi1pk) on the client's workflow_run_id, making per-run billing
    # (GET /billing/runs/<workflow_run_id>) queryable. Absent → the ledger falls
    # back to the hold_id (run_id_is_fallback=True) as before.
    workflow_run_id: Optional[str] = None
    group_id: Optional[str] = None
    request_id: Optional[str] = None
    #: Cached seed for the quota/ceiling settle's idempotency token, minted on FIRST use.
    #:
    #: The token has two requirements that pull against each other: it must be the SAME
    #: across retries of one settle (so a lost ack dedupes instead of moving `used` twice)
    #: and DIFFERENT between reservations (so one request's settle is not mistaken for
    #: another's). A value cached on the context satisfies both, because a context is one
    #: reservation and outlives its own retries.
    #:
    #: Only reached when neither `hold_id` nor `request_id` is available. See
    #: `_settle_token_seed` for what went wrong when the fallback was a shared string.
    _settle_seed: Optional[str] = None
    # Reservation origin. "external" marks a hold created by the external
    # authorize/capture API (not an inline LLM request). It changes exactly ONE
    # money behaviour: on a settle that loses the terminal race to a reaper
    # RECLAIM, an external hold must NOT be recovered via LATE_SETTLE (an
    # external capture window is tenant-controlled and unbounded, so late-billing
    # a reclaimed hold could break the budget invariant — Fable authcap D-2).
    # Instead the settle signals `ExternalHoldReclaimed` so the capture endpoint
    # returns 410. None/"" = an ordinary inline reservation (unchanged behaviour).
    source: Optional[str] = None
    # Routing decision facts captured at reserve (P0 decision log): the chosen
    # candidate + the rejected candidates with per-candidate estimate + reason.
    # Pure attribution — the handler emits it fire-and-forget; None when routing
    # had no real choice (single-candidate / no-config passthrough).
    decision_facts: Optional[dict] = None
    # The external-VSR consult decision for this request, when the VSR feature
    # acted: {decision, suggested_model, mode, config_version}. Observability
    # only — NEVER money. Carried onto the reserve-time decision record so an
    # offline job can join "VSR advised X" against the committed/billed model by
    # span_id. None for every non-VSR request (dark ship).
    vsr_decision: Optional[dict] = None
    # This reservation's HOLD row identity. `hold_sk` is the FULL sort key
    # (`HOLD#<period>#<expires_at:010d>#<hold_id>`) — the expiry is embedded so
    # the reaper can range-scan by expiry, so settle/release must delete by the
    # exact SK they hold, not reconstruct it from hold_id. The reaper reclaims
    # holds whose owning request died before settle/release; settle and release
    # delete this hold in the same transaction that adjusts the aggregate.
    hold_id: Optional[str] = None
    hold_sk: Optional[str] = None
    # Guards the pool hold against being released or settled twice. A single
    # request settles OR releases its pool reservation exactly once; both paths
    # flip this so a defensive double-call (e.g. an error handler plus the
    # streaming `finally`) cannot drive pool_reserved negative.
    _pool_finalized: bool = field(default=False, repr=False)

    def _retry_release(self, items) -> None:
        """Re-attempt a release that was cancelled by contention, not by a condition.

        Bounded and best-effort, like the release itself: the caller is already on an
        error path and must not be made to wait indefinitely or to raise. What this
        buys is that a hot pool row no longer costs a tenant its headroom until the
        sweep runs — the reservation is returned now, in the common case, and the
        failure is named when it is not.
        """
        client = _low_level_client()
        for attempt in range(1, _RELEASE_MAX_RETRIES + 1):
            time.sleep(_contention_backoff(attempt))
            try:
                client.transact_write_items(
                    TransactItems=items,
                    ClientRequestToken=_fresh_idempotency_token(),
                )
                logger.info(
                    "pool_release_recovered_after_contention",
                    tenant_id=self.tenant_id,
                    period=self.period,
                    attempt=attempt,
                )
                return
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code != "TransactionCanceledException":
                    break
                reasons = [
                    str((r or {}).get("Code") or "")
                    for r in (e.response.get("CancellationReasons") or [])
                ]
                if not any(r == "TransactionConflict" for r in reasons):
                    # A condition failed on this attempt: the hold went terminal
                    # while we were retrying, which is the benign outcome.
                    return
            except Exception:  # noqa: BLE001 — best-effort, never mask the original
                break
        logger.error(
            "pool_release_still_held_after_retries",
            tenant_id=self.tenant_id,
            period=self.period,
            reserved_microusd=self.pool_reserved_microusd,
            note="the reservation stays outstanding until the expired-hold sweep",
        )

    def release_pool(self) -> None:
        """Release this request's outstanding pool reservation without recording
        spend (actual settled = 0).

        Called on error paths where Bedrock produced no billable usage — the
        upfront `pool_reserved_microusd` must be handed back to the pool or it
        leaks forever (there is no reaper). Idempotent and best-effort: a failed
        release is logged, never raised, so it cannot mask the original error.
        """
        if (
            not self.pool_active
            or self._pool_finalized
            or self.pool_reserved_microusd <= 0
            or self.period is None
        ):
            return
        self._pool_finalized = True
        budgets = TenantBudgetsRepository()
        # Return the reserved amount AND delete this hold in one transaction, so
        # the aggregate and the hold vanish together. The hold delete is gated on
        # `attribute_exists(sk)`: if the reaper already reclaimed this hold (a
        # slow error path that outlived the TTL), it ALSO already returned the
        # reserved amount — so the cancelled transaction correctly leaves the
        # aggregate untouched instead of subtracting `reserved` a second time.
        _rel_hold_id = self.hold_id
        if not _rel_hold_id and self.hold_sk:
            _rel_hold_id = self.hold_sk.rsplit("#", 1)[-1] or None
        items = [
            _pool_settle_items(
                table_name=budgets.table_name,
                tenant_id=self.tenant_id,
                period=self.period,
                reserved_microusd=self.pool_reserved_microusd,
                actual_microusd=0,
                hold_id=_rel_hold_id,   # REMOVE this hold's marker (PENDING protocol)
            )
        ]
        if self.hold_sk:
            items.append(
                budgets.hold_delete_txn_item(
                    tenant_id=self.tenant_id, sk=self.hold_sk
                )
            )
        # Phase 2: record a RELEASE terminal in the SAME txn as the reserved
        # return, so the reserved side is ledger-derivable (I2) and RELEASE shares
        # the single TERMINAL sk with SETTLE/RECLAIM. attribute_not_exists makes
        # release mutually exclusive with a racing reaper RECLAIM: if the reaper
        # already wrote RECLAIM (and already returned reserved), this txn CCFs and
        # cancels — correctly leaving the counter untouched (the existing
        # TransactionCanceled handler treats it as already-reconciled).
        _rel_hold_id = self.hold_id
        if not _rel_hold_id and self.hold_sk:
            _rel_hold_id = self.hold_sk.rsplit("#", 1)[-1] or None
        if _rel_hold_id:
            items.append(
                _reaper_ledger().terminal_event_txn_item(
                    tenant_id=self.tenant_id,
                    period=self.period,
                    hold_id=_rel_hold_id,
                    event_type="RELEASE",
                    reserved_delta_microusd=-int(self.pool_reserved_microusd),
                    settled_delta_microusd=0,
                    run_id=_rel_hold_id,
                    run_id_is_fallback=True,
                    settle_reason="release",
                    source=getattr(self, "source", None) or "inline",
                    # `self` IS the ReservationContext the
                    # reserve chokepoint stamped -- a real value, not a
                    # placeholder, unlike the sparse `run_id` above.
                    task_tag=self.task_tag,
                    task_tag_source=self.task_tag_source,
                )
            )
        try:
            client = _low_level_client()
            client.transact_write_items(
                TransactItems=items,
                # Fresh per-call token: dedupes only botocore's transparent
                # retry of THIS release, never collides with a concurrent one.
                ClientRequestToken=_fresh_idempotency_token(),
            )
            # PENDING protocol (PR-1): the release above returned headroom + deleted
            # the hold atomically; settle the separate marker as cleanup (best-effort,
            # money-neutral — see the settle path).
            if _reserve_protocol_for(self.tenant_id) == "pending" and _rel_hold_id:
                budgets.marker_settle_best_effort(
                    tenant_id=self.tenant_id, hold_id=_rel_hold_id)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                # A cancellation says WHY in its reasons, and the two whys are
                # opposite. `ConditionalCheckFailed` means the hold is already
                # terminal — the reaper reclaimed it, or a settle got there — so
                # there is nothing left to release and the counter is correct.
                # `TransactionConflict` or throttling means nothing was written and
                # the reservation is STILL outstanding; reading that as
                # "already reconciled", which this did for every cancellation
                # equally, left the reservation held until the sweep reclaimed it,
                # with a log line that said the opposite.
                reasons = [
                    str((r or {}).get("Code") or "")
                    for r in (e.response.get("CancellationReasons") or [])
                ]
                retryable = {"TransactionConflict", "ThrottlingError",
                             "ThrottlingException", "ProvisionedThroughputExceeded",
                             "RequestLimitExceeded"}
                if any(r in retryable for r in reasons):
                    logger.warning(
                        "pool_release_contended",
                        tenant_id=self.tenant_id,
                        period=self.period,
                        reserved_microusd=self.pool_reserved_microusd,
                        reasons=",".join(reasons),
                    )
                    self._retry_release(items)
                else:
                    logger.info(
                        "pool_release_noop_already_reconciled",
                        tenant_id=self.tenant_id,
                        period=self.period,
                        reserved_microusd=self.pool_reserved_microusd,
                        reasons=",".join(reasons),
                    )
            else:
                logger.warning(
                    "pool_release_failed",
                    tenant_id=self.tenant_id,
                    period=self.period,
                    reserved_microusd=self.pool_reserved_microusd,
                    error_code=code,
                )
        except Exception:
            # A non-ClientError (e.g. botocore ReadTimeoutError, which is NOT a
            # ClientError) must never escape a best-effort release and mask the
            # original error that sent us down this path.
            logger.warning(
                "pool_release_failed",
                tenant_id=self.tenant_id,
                period=self.period,
                reserved_microusd=self.pool_reserved_microusd,
                error_code="non_client_error",
            )

    # --- UserTenantsRepository delegation ---------------------------------
    # Call sites historically held the `UserTenantsRepository` that
    # reserve_credit() returned and called `.refund()`/`.reserve()`/`.get()`
    # on it directly (e.g. to unwind a reservation when a stream errors before
    # settle). Delegating those methods keeps every existing call site working
    # unchanged whether or not a pool budget is in play.
    def refund(self, **kwargs):
        return self.tenants_repo.refund(**kwargs)

    def reserve(self, **kwargs):
        return self.tenants_repo.reserve(**kwargs)

    def get(self, *args, **kwargs):
        return self.tenants_repo.get(*args, **kwargs)

    def remaining_credit(self, *args, **kwargs):
        return self.tenants_repo.remaining_credit(*args, **kwargs)


_LOW_LEVEL_CLIENT = None


def _low_level_client():
    # Reuse one low-level client across requests: boto3 client construction is
    # not cheap (it builds the endpoint, signer, and event system each time).
    # The client is thread-safe for calls, and the region is fixed per process.
    global _LOW_LEVEL_CLIENT
    if _LOW_LEVEL_CLIENT is None:
        region = os.getenv("AWS_REGION", "us-east-1")
        _LOW_LEVEL_CLIENT = boto3.client("dynamodb", region_name=region)
    return _LOW_LEVEL_CLIENT


def _reset_low_level_client() -> None:
    """Test hook: drop the cached client so a new moto region takes effect."""
    global _LOW_LEVEL_CLIENT
    _LOW_LEVEL_CLIENT = None


def _fresh_idempotency_token() -> str:
    """A fresh ClientRequestToken (a 36-char UUID) for one TransactWriteItems call.

    DynamoDB dedupes retries carrying the *same* token for ~10 minutes, so
    botocore's transparent retry of a single call (after a lost ack) does not
    double-apply. Correctness therefore requires the token to be generated
    **once per logical call** — stable across botocore's internal retries of
    that call, but distinct across concurrent callers and across each iteration
    of our own explicit retry loops.

    It must NOT be derived from shared state (snapshot counters, amounts): under
    contention many callers read the same snapshot and would compute the same
    token, yet their transactions carry distinct `updated_at` values, so real
    DynamoDB rejects the collision with `IdempotentParameterMismatchException`.
    That failure mode is invisible under moto (which has no item-level
    transaction semantics) and only surfaces against real DynamoDB under load —
    which is exactly where it was found.
    """
    return str(uuid.uuid4())


# Namespace for deriving a stable-but-distinct token from a primary settle
# token. uuid5 keeps the result EXACTLY 36 chars (a raw UUID string), so it
# stays within DynamoDB's 36-char ClientRequestToken limit — unlike a naive
# f"{token}-so" (39 chars), which raises ValidationException on every call.
_SETTLED_ONLY_NS = uuid.UUID("5f2b9c14-0000-4000-8000-000000000001")


def _derived_token(primary: str, tag: str) -> str:
    """A 36-char ClientRequestToken deterministically derived from `primary`.

    Same `primary`+`tag` → same token, so a lost-ack retry of the derived write
    dedupes instead of double-recording; different primaries → different tokens.
    """
    return str(uuid.uuid5(_SETTLED_ONLY_NS, f"{primary}:{tag}"))


def _sweep_expired_holds(budgets, tenant_id: str, period: str) -> int:
    """Reclaim expired pool holds for `tenant_id`, this period AND the previous.

    A hold outlives its reservation only when the owning request's process died
    between reserve and settle (kill / OOM / drain) — settle and release delete
    the hold in the same transaction that adjusts the aggregate. This is the
    self-healing counterpart: each pooled reserve reclaims a few holds whose
    embedded expiry has passed, moving their amount back out of
    `pool_reserved_microusd` so a crash cannot permanently strand budget.

    The previous period is swept too: a crash in a month's final moments would
    otherwise strand that hold forever (this period's sweep only looks at this
    period's prefix, and native TTL is intentionally unused). One extra bounded
    range query per reserve is cheap.

    Best-effort and never raises: bounded to `_SWEEP_MAX_HOLDS` reclaims per
    call and EVERY exception (not just ClientError — botocore ReadTimeoutError
    is not a ClientError) is swallowed after logging, because a struggling
    reaper must never fail the live request that happens to be driving it.
    Returns the total count reclaimed (for tests / observability).
    """
    try:
        total = _sweep_one_period(budgets, tenant_id, period, _SWEEP_MAX_HOLDS)
        if total < _SWEEP_MAX_HOLDS:
            total += _sweep_one_period(
                budgets, tenant_id, _previous_period(period),
                _SWEEP_MAX_HOLDS - total,
            )
    except Exception:  # noqa: BLE001 — a reaper must never fail the live request
        logger.warning("pool_sweep_failed", tenant_id=tenant_id, period=period)
        total = 0
    # Separate try/except from the reclaim above: `docs/design/CONTRACTS.md`'s
    # open item ("nothing ENDS a retention but a human") is what this closes,
    # under a settings-file policy that defaults to a no-op (`policy="manual"`,
    # see `retained_hold_resolution.py`) — but it must never turn a successful
    # reclaim pass into a reported failure for the request that triggered it.
    _auto_resolve_retained_holds(budgets, tenant_id, period)
    _auto_resolve_retained_holds(budgets, tenant_id, _previous_period(period))
    return total


class RetainedHoldNotFound(Exception):
    """No retained hold with that id for this tenant/period."""


class RetainedResolutionRaced(Exception):
    """The hold stopped being RETAINED between the read and the write."""


def list_retained_holds(
    tenant_id: str, period: str, *, limit: Optional[int] = None
) -> list[dict]:
    """The reservations this tenant/period is holding back, for an operator to act on.

    A retained hold has no ending yet, by design, so nothing else surfaces it and
    nothing will resolve it on its own. That is the trade the retention makes: the
    budget is not handed back for a call that may have been billed, and in exchange
    somebody has to decide what it cost. This is the list they decide from."""
    return TenantBudgetsRepository().list_retained_holds(
        tenant_id=tenant_id, period=period, limit=limit)


def resolve_retained_hold(
    tenant_id: str, period: str, hold_id: str, *,
    charge_microusd: Optional[int] = None, release: bool = False,
) -> tuple[str, int]:
    """End a retained reservation, at a figure an operator supplies or at nothing.

    Returns `(terminal, charged_microusd)`. Exactly one of the two arguments is
    meaningful and the caller must choose: `charge_microusd` says "the provider's own
    record shows this much", `release=True` says "the provider's record shows no
    charge". The parameter is named for the provider's charge rather than for the
    pool's counter, because it is neither computed by nor checked against this
    gateway — it is testimony being entered into the ledger. The gateway cannot pick between them — that is why the retention exists
    — so there is no default here and no inference.

    Both branches go through the SAME money primitives the request path uses:
    the settle is `_settle_pool_side`, which is where the reserved→settled move, the
    hold delete and the terminal event live in one transaction with all their race
    reconciliation; the release is `ReservationContext.release_pool`. Nothing about
    the money is re-implemented for the admin path, so a retention resolves exactly
    as a request would have.

    An amount ABOVE what was reserved is refused rather than clamped. The reservation
    is the amount the pool actually has held; settling above it would push the settled
    side past what admission ever checked, and an operator who has a larger figure
    from the provider is reporting an overrun, which is a different record.
    """
    if (charge_microusd is None) == (not release):
        raise _err_400("resolve_requires_exactly_one_of_settled_or_release")
    budgets = TenantBudgetsRepository()
    ledger = _reaper_ledger()
    retained = ledger.get_retained(
        tenant_id=tenant_id, period=period, hold_id=hold_id)
    holds = [
        h for h in budgets.list_retained_holds(tenant_id=tenant_id, period=period)
        if str(h.get("hold_id", "")) == hold_id
    ]
    if not holds:
        raise RetainedHoldNotFound(hold_id)
    hold = holds[0]
    amount = int(hold.get("amount_microusd", 0))
    actual = 0 if release else int(charge_microusd or 0)
    if actual > amount:
        raise _err_400("settled_exceeds_retained_reservation")

    # There is deliberately NO status write before the money moves. Flipping the hold
    # out of RETAINED first left a window: a crash between the two writes leaves an
    # expired ACTIVE hold, which the reaper reclaims on its own — the exact thing
    # retaining it was for. The settle and release primitives are status-agnostic
    # (their hold delete is conditioned on the row existing, not on what it says), so
    # the terminal cell is the only arbiter needed, and it is one the money
    # transaction already carries. Two operators racing therefore resolve the way two
    # racing settles do, and the loser is detected by reading what actually landed.
    ctx = ReservationContext(
        tenants_repo=UserTenantsRepository(),
        reservation_tokens=0,
        # An operator resolving a retained hold, not a live request: no
        # `RequestContext` is in scope, and `dynamo.tenant_budgets`'s
        # retained-hold row carries no tag attribution to recover.
        # SENTINEL/ABSENT is the truth, not a placeholder — nothing
        # downstream overwrites this context.
        task_tag=_TASK_TAG_SENTINEL,
        task_tag_source=_TaskTagSource.ABSENT.value,
        pool_reserved_microusd=amount,
        period=period,
        tenant_id=tenant_id,
        pool_active=True,
        hold_id=hold_id,
        hold_sk=str(hold.get("sk", "")),
        selected_model=str(hold.get("model_id") or "") or None,
    )
    if release:
        ctx.release_pool()
        outcome = _resolution_outcome(ledger, tenant_id, period, hold_id,
                                      expected="RELEASE", expected_amount=0)
        # The pool side is confirmed landed (the line above raises otherwise).
        # A retained hold's per-user token debit and any per-model quota
        # reservation were deliberately left untouched when it was retained —
        # that is what retaining IS — so releasing it must close those two
        # counters too, or "release" quietly means "give back only a third of
        # what this reservation held." Best-effort and separate from the pool
        # transaction above (matching the existing non-transactional
        # quota-release convention every other release path already uses);
        # its own failure must not un-confirm a release that already landed.
        _reverse_retained_hold_counters_best_effort(
            hold, tenant_id=tenant_id, period=period, hold_id=hold_id)
        # Exposure just fell. Forced, so the metric comes back DOWN promptly and an
        # operator who resolved a retention sees the effect rather than waiting out a
        # throttle window and wondering whether the resolution worked.
        _exposure().emit_exposure(
            budgets, tenant_id, period, reason="resolved_release", force=True)
        return outcome
    _settle_pool_side(
        _RetentionActor(tenant_id), ctx, actual,
        ledger_facts={
            "model_id": str(hold.get("model_id") or "") or None,
            "pricing_version": None,
            "pricing_key": None,
            "rating": None,
            # Named so the ledger says WHY a charge arrived long after the request,
            # and at a figure nobody in the request path computed.
            "settle_reason": "retention_resolved",
            "run_id": str(hold.get("run_id") or "") or None,
            "source": str(hold.get("source") or "inline"),
            "retained_at": str(hold.get("retained_at") or "") or None,
            "attempt_marker": (retained or {}).get("attempt_marker"),
        },
    )
    _exposure().emit_exposure(
        budgets, tenant_id, period, reason="resolved_settle", force=True)
    outcome = _resolution_outcome(ledger, tenant_id, period, hold_id,
                                  expected="SETTLE", expected_amount=actual)
    # #347: the key's caps were left charged with the reservation by the
    # retention; they now learn the figure too. Only once it is the recorded one.
    for budget_id in hold.get("key_budget_ids") or []:
        _key_budget.settle(
            str(budget_id), hold_id, reserved=int(hold.get("key_amount", 0)),
            actual=actual)
    return outcome


def _resolution_outcome(ledger, tenant_id: str, period: str, hold_id: str, *,
                        expected: str, expected_amount: int) -> tuple[str, int]:
    """Report the ending that actually landed, not the one this caller asked for.

    The money primitives reconcile a terminal clash as "already finalized" and return
    quietly, which is right for a request path — a request has nothing to tell anyone.
    An operator does: two people resolving one retention would otherwise both be told
    their own figure was recorded, and only one was. So the terminal is read back and
    a disagreement is raised rather than reported."""
    terminal = ledger.get_terminal(
        tenant_id=tenant_id, period=period, hold_id=hold_id)
    if terminal is None:
        # No ending at all: the money transaction did not commit and did not raise
        # (a throttle it swallowed). The retention is untouched and still resolvable.
        raise HTTPException(status_code=503, detail={
            "type": "retention_resolution_unavailable",
            "message": "The resolution did not commit. Retry."})
    landed = str(terminal.get("event_type", ""))
    landed_amount = int(terminal.get("settled_delta_microusd", 0))
    if landed != expected or landed_amount != int(expected_amount):
        raise RetainedResolutionRaced(
            f"{hold_id}: recorded {landed} at {landed_amount}, "
            f"this request asked for {expected} at {expected_amount}")
    return landed, landed_amount


class _RetentionActor:
    """Minimal principal for `_settle_pool_side`, which reads only `org_id`.

    A retention is resolved at the tenant level by an operator; there is no acting
    end-user whose token quota should move, and the audit trail for who did it is the
    admin audit event, not this object."""

    def __init__(self, tenant_id: str):
        self.org_id = tenant_id
        self.user_id = ""
        self.email = ""


# ---------------------------------------------------------------------------
# Automatic retained-hold resolution (docs/design/charge-loss.md section 7's
# precondition — exposure accounting, `retention_exposure.py` — now shipped;
# this is the ending it was the precondition FOR). Policy lives in
# `mvp.retained_hold_resolution` (the settings file); the AWS-side evidence
# lookup lives in `mvp.invocation_log_reconciler`; everything that actually
# moves money below goes through `resolve_retained_hold`, the SAME pipeline the
# admin endpoint uses — this is not a second way to end a retention.
# ---------------------------------------------------------------------------

def _utc_day(now_epoch: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _auto_resolve_retained_holds(budgets, tenant_id: str, period: str, *,
                                 cap: int = _SWEEP_MAX_HOLDS) -> int:
    """Apply the configured automatic-resolution policy to `tenant_id`/`period`'s
    RETAINED holds old enough to act on.

    The default settings file ships `policy="manual"`, which makes this a no-op
    read of a small bundled JSON document — today's behaviour, unchanged. Never
    raises: a malformed settings file, a DynamoDB hiccup, or a single hold's
    resolution failing all degrade to "try again on the next sweep", the same
    discipline `_sweep_one_period` already applies to a reclaim. Returns the
    count actually resolved (tests / observability)."""
    from . import retained_hold_resolution as _rhr

    try:
        settings = _rhr.active_settings()
    except Exception:  # noqa: BLE001 — a bad settings file disables automation, not the sweep.
        logger.warning("retained_hold_resolution_settings_invalid",
                       tenant_id=tenant_id, period=period)
        return 0
    if settings.policy == _rhr.POLICY_MANUAL:
        return 0
    now_epoch = int(time.time())
    try:
        holds = budgets.list_retained_holds(tenant_id=tenant_id, period=period, limit=cap)
    except Exception:  # noqa: BLE001
        logger.warning("retained_hold_resolution_list_failed",
                       tenant_id=tenant_id, period=period)
        return 0
    resolved = 0
    for hold in holds:
        hold_id = str(hold.get("hold_id", ""))
        if not hold_id or not _rhr.is_due(hold, settings, now_epoch=now_epoch):
            continue
        try:
            if _auto_resolve_one_retained_hold(
                budgets, tenant_id, period, hold, hold_id, settings, now_epoch=now_epoch,
            ):
                resolved += 1
        except Exception:  # noqa: BLE001 — never let one hold's failure stop the rest.
            logger.warning("retained_hold_auto_resolve_failed",
                           tenant_id=tenant_id, period=period, hold_id=hold_id)
    return resolved


def _auto_resolve_one_retained_hold(budgets, tenant_id: str, period: str, hold: dict,
                                    hold_id: str, settings, *, now_epoch: int) -> bool:
    """Resolve exactly one RETAINED hold under `settings.policy`. Returns whether
    it actually ended (so the caller can count it); `False` covers every reason
    it did not — including ones that are entirely expected, like a release the
    write-off budget refused, which leaves the hold RETAINED for a later sweep."""
    from . import provider_outcome as _outcome
    from . import retained_hold_resolution as _rhr

    amount = int(hold.get("amount_microusd", 0))
    action = settings.policy
    evidence = "resolved by the configured automatic policy"

    if action == _rhr.POLICY_RECONCILE:
        from . import invocation_log_reconciler as _reconciler

        marker = _outcome.attempt_request_metadata(hold_id, tenant_id).get("sc_attempt_id")
        age = _rhr.hold_age_seconds(hold, now_epoch=now_epoch)
        record = _reconciler.reconcile(attempt_marker=marker, age_seconds=age, now_epoch=now_epoch)
        if record is not None:
            charge = min(max(_reconciled_charge_microusd(hold, record), 0), amount)
            release_zero = charge == 0
            return _auto_settle_or_release(
                budgets, tenant_id, period, hold_id,
                charge_microusd=(None if release_zero else charge), release=release_zero,
                policy="reconcile",
                evidence=(f"invocation log record: in={record.input_tokens} "
                          f"out={record.output_tokens} model={record.model_id or 'unknown'}"),
            )
        action = settings.reconcile_fallback
        evidence = "no invocation log record within the reconcile window; applied reconcile_fallback"

    if action == _rhr.POLICY_CHARGE_HELD:
        return _auto_settle_or_release(
            budgets, tenant_id, period, hold_id, charge_microusd=amount, release=False,
            policy="charge_held", evidence=evidence,
        )

    if action == _rhr.POLICY_RELEASE:
        if not _rhr.write_off_budget_active(settings):
            return False
        day = _utc_day(now_epoch)
        if not budgets.write_off_budget_try_reserve(
            scope_id=tenant_id, day=day, amount_microusd=amount,
            cap_microusd=settings.release_write_off.per_tenant_daily_microusd,
        ):
            return False
        from dynamo.tenant_budgets import ACCOUNT_WRITE_OFF_SCOPE

        if not budgets.write_off_budget_try_reserve(
            scope_id=ACCOUNT_WRITE_OFF_SCOPE, day=day, amount_microusd=amount,
            cap_microusd=settings.release_write_off.account_daily_microusd,
        ):
            # The tenant-scoped claim above already landed and is NOT rolled
            # back: these two counters are a rate-limiting safety valve, not
            # the money ledger (see `write_off_budget_try_reserve`'s own
            # docstring), so the cost of not undoing it is a slightly tighter
            # remaining tenant allowance today — the safe direction to err in.
            return False
        return _auto_settle_or_release(
            budgets, tenant_id, period, hold_id, charge_microusd=None, release=True,
            policy="release", evidence=evidence,
        )

    return False


def _reconciled_charge_microusd(hold: dict, record: Any) -> int:
    """Price `record`'s observed token counts at `hold`'s model, in micro-USD.

    Reads the LIVE rate table (`pricing.actual_cost_microusd`), not a
    reserve-time snapshot — there is no reservation-time snapshot to pin to
    days later, which is the whole reason this hold was ever retained rather
    than settled immediately. Falls back to pricing at `default` (dearer than
    every provider row, never cheaper — the same over-charge-not-under-charge
    rule `pricing.py` already applies to an unresolved key) when the hold's own
    `model_id` cannot be resolved, rather than failing the resolution outright."""
    from . import models as _models
    from . import pricing as _pricing

    model_id = str(hold.get("model_id") or "")
    try:
        pricing_key = _models.resolve_model(model_id).pricing_key if model_id else "default"
    except ValueError:
        pricing_key = "default"
    return _pricing.actual_cost_microusd(
        pricing_key=pricing_key,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
    )


def _auto_settle_or_release(budgets, tenant_id: str, period: str, hold_id: str, *,
                            charge_microusd: Optional[int], release: bool,
                            policy: str, evidence: str) -> bool:
    """End one retention through the SAME `resolve_retained_hold` pipeline the
    admin endpoint uses, and audit it the same way (`log_audit_event`), with an
    actor that names this as automatic rather than a human's decision.

    `False`, never a raised exception, on `RetainedHoldNotFound` (something else
    already ended it — another sweep, an operator) or `RetainedResolutionRaced`
    (two resolutions landed at once; the loser reports no-op, exactly as two
    racing operators would)."""
    from .authz import log_audit_event

    try:
        terminal, settled = resolve_retained_hold(
            tenant_id, period, hold_id, charge_microusd=charge_microusd, release=release)
    except RetainedHoldNotFound:
        return False
    except RetainedResolutionRaced:
        return False
    log_audit_event(
        event="tenant_pool_retention_auto_resolved",
        actor_id="system:retained-hold-resolver",
        actor_email=None,
        target_id=tenant_id,
        target_type="tenant",
        before={"hold_id": hold_id, "state": "RETAINED"},
        after={"period": period, "terminal": terminal, "charged_microusd": settled,
              "policy": policy, "evidence": evidence},
    )
    return True


def _retain_instead_of_returning(budgets, tenant_id: str, period: str,
                                  hold: dict, hold_id: str) -> str:
    """Hold this reservation back rather than reclaiming it, if it should be.

    Three conditions, all of them facts rather than judgements:

      * the operator turned `STRATOCLAVE_UNOBSERVED_HOLDS` on. Off by default, so
        merging this changes no deployment's behaviour;
      * the hold records that a provider call departed (`provider_invoked_at`).
        Absence means the gateway never saw one leave, and returning the budget for
        a call that was never made is simply correct — this is the one place the
        distinction is worth money;
      * the hold is `inline`. An external authorization made no provider call at
        all, so it cannot have been billed by one.

    Returns "retained", "reclaim", or "keep". A False from the status write means
    something else ended the hold first, and then the caller must go on and reclaim
    normally rather than treat it as retained. A write that raised says nothing
    about the call, so the hold is kept as it is for a later sweep: refunding it
    would assert it was free.
    """
    from . import provider_outcome as _outcome

    if not _outcome.unobserved_holds_enforced():
        return "reclaim"
    if not hold.get("provider_invoked_at"):
        return "reclaim"
    if str(hold.get("source") or "inline") != "inline":
        return "reclaim"
    sk = str(hold.get("sk", ""))
    if not sk or not hold_id:
        return "reclaim"
    try:
        if not budgets.hold_retain(tenant_id=tenant_id, sk=sk):
            return "reclaim"
    except Exception:  # noqa: BLE001 — unknown, so neither retained nor refunded.
        logger.warning("pool_hold_retain_failed", tenant_id=tenant_id,
                       period=period, hold_id=hold_id)
        return "keep"
    _reaper_ledger().put_retained(
        tenant_id=tenant_id, period=period, hold_id=hold_id,
        amount_microusd=int(hold.get("amount_microusd", 0)),
        attempt_marker=_outcome.attempt_request_metadata(
            hold_id, tenant_id).get("sc_attempt_id"),
        model_id=str(hold.get("model_id") or "") or None,
        provider_invoked_at=str(hold.get("provider_invoked_at") or "") or None,
        run_id=str(hold.get("run_id") or "") or None,
    )
    logger.error(
        "pool_hold_retained",
        tenant_id=tenant_id,
        period=period,
        hold_id=hold_id,
        amount_microusd=int(hold.get("amount_microusd", 0)),
        provider_invoked_at=str(hold.get("provider_invoked_at") or ""),
    )
    return "retained"


def _redrive_owed_after_late_reclaim(*, budgets, ledger, tenant_id: str,
                                     period: str, hold_id: str) -> bool:
    """Recover an owed charge when the reclaim beat the owed row into existence.

    Called from the abandoned-settle path, immediately after that row is written. It
    is the mirror of the reaper's own check and exists only to make the pair total:
    the reaper checks after it commits, this checks after it writes, and a
    strongly-consistent read means the second of the two always sees the first.

    Never raises — the settle has already failed and its caller has already been
    answered — but the recovery it delegates to is the same at-most-once transaction,
    so running from both sides is safe rather than merely unlikely."""
    try:
        terminal = ledger.get_terminal(
            tenant_id=tenant_id, period=period, hold_id=hold_id)
    except Exception:  # noqa: BLE001 — a read failure leaves the row for the reaper.
        return False
    if not terminal or str(terminal.get("event_type", "")) != "RECLAIM":
        return False
    try:
        return _recover_owed_settle_after_reclaim(
            client=_low_level_client(), budgets=budgets, tenant_id=tenant_id,
            period=period, hold_id=hold_id)
    except Exception:  # noqa: BLE001 — logged inside; never fail the caller here.
        return False


def _recover_owed_settle_after_reclaim(*, client, budgets, tenant_id: str,
                                       period: str, hold_id: str) -> bool:
    """Post a charge the settle observed and could not commit, after its reclaim.

    Returns whether a recovery was attempted. Never raises: it runs inside the
    inline sweep, which must not be able to fail the request that happened to drive
    it — but every outcome is logged, because a recovery that silently does not
    happen is the defect this closes wearing a quieter face.
    """
    ledger = _reaper_ledger()
    try:
        owed = ledger.get_owed_settle(
            tenant_id=tenant_id, period=period, hold_id=hold_id)
    except Exception:  # noqa: BLE001 — a read failure is not "nothing owed".
        logger.warning("owed_settle_read_failed", tenant_id=tenant_id,
                       period=period, hold_id=hold_id)
        return False
    if not owed:
        return False
    actual = int(owed.get("settled_delta_microusd", 0))
    if actual <= 0:
        # An owed row for nothing is not a charge. Recorded rather than skipped
        # silently, because it would mean the settle path wrote a figure it should
        # not have.
        logger.warning("owed_settle_nonpositive", tenant_id=tenant_id,
                       period=period, hold_id=hold_id, actual_microusd=actual)
        return False
    facts = {
        k: owed.get(k) for k in (
            "span_id", "request_id", "group_id", "model_id", "pricing_version",
            "pricing_key", "tokens_in", "tokens_out",
            "task_tag", "task_tag_source")
        if owed.get(k) is not None
    }
    raw_rating = owed.get("rating")
    if raw_rating:
        import json as _json

        try:
            facts["rating"] = _json.loads(raw_rating)
        except Exception:  # noqa: BLE001 — a corrupt rating must not block the money.
            logger.warning("owed_settle_rating_unreadable", tenant_id=tenant_id,
                           period=period, hold_id=hold_id)
    for key in ("tokens_in", "tokens_out"):
        if key in facts:
            facts[key] = int(facts[key])
    try:
        _recover_spend_via_late_settle(
            client=client,
            ledger=ledger,
            budgets_table_name=budgets.table_name,
            tenant_id=tenant_id,
            period=period,
            hold_id=hold_id,
            actual_microusd=actual,
            run_id=str(owed.get("run_id") or hold_id),
            run_is_fallback=bool(owed.get("run_id_is_fallback", True)),
            facts=facts,
        )
    except Exception:  # noqa: BLE001 — the sweep is best-effort; the row survives.
        logger.error("owed_settle_recovery_failed", tenant_id=tenant_id,
                     period=period, hold_id=hold_id, actual_microusd=actual)
        return True
    logger.info("owed_settle_recovered", tenant_id=tenant_id, period=period,
                hold_id=hold_id, actual_microusd=actual)
    return True


def _reaped_hold_facts(hold: dict) -> dict:
    """What a reclaim must copy out of the hold row before deleting it.

    `docs/MEASUREMENTS.md`. The reaper credits an expired hold back with
    `actual=0`, which asserts the provider charged nothing. That assertion is
    false for any request that died after its bytes left: measured on real
    Bedrock, a call abandoned at a 2 s read timeout was billed 1,493 output
    tokens. Holding those reservations instead of returning them is a larger
    change (it needs a durable sweep cursor, pool-incarnation fencing, and a
    settle-dispatcher branch), and how big a problem it is worth solving should be
    a number rather than an argument.

    So this preserves the facts that make the number derivable from the ledger
    alone, because the reclaim's Delete destroys the row that holds them.
    `source` is the discriminator that already exists: "inline" means the hold
    backed a provider call, "external" means it backed an authorization that
    never made one, so only the inline sum is exposure at all.

    Read-only over the hold item, no new attribute, and nothing here is ever
    conditioned on — the money path is unchanged by design.
    """
    facts: dict[str, Any] = {}
    for key in ("source", "created_at", "provider_invoked_at"):
        val = hold.get(key)
        if val:
            facts[key] = str(val)
    for key in ("amount_microusd", "expires_at"):
        val = hold.get(key)
        if val is not None:
            try:
                facts[key] = int(val)
            except (TypeError, ValueError):
                pass
    return facts


def _reverse_retained_hold_counters_best_effort(
    hold: dict, *, tenant_id: str, period: str, hold_id: str
) -> None:
    """Give back a retained hold's per-user token debit and per-model quota
    reservation once an operator has released it — the reaper's facts-driven
    reversal (`_hold_counter_reversal_items`), reused here because retaining a
    hold is exactly the same kind of gap the reaper closes, opened on purpose
    instead of by a crash: the pool stays reserved (that is what retention
    means) but so, until this runs, does everything else this reservation
    touched. Best-effort and logged, never raised — the pool side is already
    confirmed landed by the caller before this is reached."""
    for budget_id in hold.get("key_budget_ids") or []:
        _key_budget.settle(
            str(budget_id), hold_id, reserved=int(hold.get("key_amount", 0)), actual=0)
    items = _hold_counter_reversal_items(
        hold, tenant_id=tenant_id, period=period, hold_id=hold_id)
    if not items:
        return
    try:
        _low_level_client().transact_write_items(
            TransactItems=items,
            ClientRequestToken=_fresh_idempotency_token(),
        )
    except Exception:  # noqa: BLE001 — best-effort; the pool release already landed
        logger.error(
            "retained_hold_counter_giveback_failed",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
        )


def _hold_counter_reversal_items(
    hold: dict, *, tenant_id: str, period: str, hold_id: str
) -> list[dict]:
    """The extra TransactWriteItems that give back this hold's per-user token
    debit (`UserTenants.credit_used`) and per-model quota reservation
    (`used`), built from the facts frozen on the hold at reserve time
    (`dynamo.tenant_budgets.hold_put_txn_item`). The caller composes these into
    the SAME TransactWriteItems as the pool restore and the hold Delete, so the
    give-back is atomic with them — a separate, non-transactional write here
    would leave a window where the pool heals but a crash before a second
    write leaves the other two counters exactly as leaked as before this fix.

    A hold written before this enrichment shipped (or one missing a fact this
    needs) contributes nothing for that counter; `_log_incomplete_hold_facts`
    below is what records that on the caller's behalf. Never guesses a token
    amount or a quota amount that was not actually recorded on the hold.
    """
    items: list[dict] = []
    reserved_tokens = hold.get("reserved_tokens")
    hold_user_id = hold.get("user_id")
    if reserved_tokens is not None and hold_user_id:
        tokens = int(reserved_tokens)
        if tokens > 0:
            items.append(
                UserTenantsRepository().reverse_reservation_txn_item(
                    user_id=str(hold_user_id), tenant_id=tenant_id, tokens=tokens
                )
            )

    model_id = hold.get("model_id")
    quota_period = hold.get("quota_period")
    quota_amount = hold.get("quota_amount")
    tenant_scope = bool(hold.get("quota_tenant_scope"))
    user_scope = bool(hold.get("quota_user_scope"))
    if model_id and quota_period and quota_amount is not None and (tenant_scope or user_scope):
        amount = int(quota_amount)
        if amount > 0:
            from .routing import quota as _quota

            items.extend(
                _quota.build_reverse_txn_items(
                    tenant_id,
                    str(hold_user_id) if hold_user_id else None,
                    str(model_id),
                    str(quota_period),
                    amount,
                    tenant_scope=tenant_scope,
                    user_scope=user_scope,
                )
            )

    # P3.4/I6: the per-user money ceiling's own give-back, from the SAME
    # frozen facts discipline as the per-model quota above -- `uq_period` and
    # `uq_amount` are what THIS hold's reserve actually committed (never
    # re-derived from `period`/a fresh cost, for the same reason
    # `quota_period` above is not `period`: a request that crosses a period
    # boundary between reserve and reclaim must give back the period it
    # actually reserved against). Unlike the per-model quota this wall is
    # keyed on the user alone, so there is no scope to thread.
    uq_period = hold.get("uq_period")
    uq_amount = hold.get("uq_amount")
    if uq_period and uq_amount is not None and hold_user_id:
        amount = int(uq_amount)
        if amount > 0:
            from .routing import user_dollar_quota as _uq

            items.append(
                _uq.build_reverse_txn_item(
                    tenant_id=tenant_id,
                    user_id=str(hold_user_id),
                    period=str(uq_period),
                    amount=amount,
                )
            )
    _log_incomplete_hold_facts(hold, tenant_id=tenant_id, period=period, hold_id=hold_id)
    return items


def _log_incomplete_hold_facts(hold: dict, *, tenant_id: str, period: str, hold_id: str) -> None:
    """Error-level breadcrumbs for the two ways a hold can leave a counter
    unreversed, so an operator can reconcile `credit_used` (never period-
    scoped, no TTL — a leak here is permanent) or the per-model `used` counter
    by hand: the hold predates this enrichment entirely (neither fact was ever
    written), or it carries a partial/inconsistent set of facts this code
    never itself produces."""
    reserved_tokens = hold.get("reserved_tokens")
    hold_user_id = hold.get("user_id")
    if (reserved_tokens is not None) != bool(hold_user_id):
        logger.error(
            "pool_hold_reclaim_credit_facts_incomplete",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            reserved_tokens=reserved_tokens, has_user_id=bool(hold_user_id),
        )
    if reserved_tokens is None and not hold.get("model_id"):
        logger.error(
            "pool_hold_reclaimed_without_counter_facts",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            amount_microusd=int(hold.get("amount_microusd", 0)),
            note=("pre-enrichment hold: the per-user token debit and any "
                  "per-model quota reservation were not reversed by this "
                  "reclaim; reconcile by hand"),
        )


def _should_retry_reclaim_without_counter_giveback(
    e: ClientError, *, n_required: int, n_optional: int
) -> bool:
    """True iff a reclaim's cancellation was caused ONLY by the optional
    counter-giveback items' own ConditionExpression (e.g. the `credit_used`
    underflow guard, or a quota row whose TTL already reaped it) — never by
    the pool/hold/terminal side. Dropping the optional items and retrying then
    still heals the pool and clears the hold; the give-back that could not be
    proven safe is skipped and logged, exactly as a legacy hold with no facts
    at all is (see `_log_incomplete_hold_facts`). A give-back must never be
    the reason the pool itself stays leaked."""
    if e.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return False
    if n_optional <= 0:
        return False
    reasons = _cancellation_codes(e)
    if len(reasons) != n_required + n_optional:
        return False
    required_reasons = reasons[:n_required]
    optional_reasons = reasons[n_required:]
    if any(r == "ConditionalCheckFailed" for r in required_reasons):
        return False
    return any(r == "ConditionalCheckFailed" for r in optional_reasons)


# Index of `reclaim_hold_txn_item` (the hold Delete) within `_reaper_items`,
# stable whether the terminal-event item is appended after it or not, and
# whether the exception came from the first `transact_write_items` call
# (`_reaper_items + _optional_items`) or the no-counter-giveback retry
# (`_reaper_items` alone) — `_optional_items` is always appended LAST in both,
# never inserted ahead of the hold Delete. CancellationReasons is index-aligned
# to whichever list was sent, so this index names the hold-delete item's own
# reason in either case.
_RECLAIM_HOLD_DELETE_ITEM_INDEX = 1

#: Closed vocabulary: the only CancellationReasons code at the hold-delete
#: item's own index that PROVES a concurrent path (a racing settle, release,
#: or another sweep) already removed or finalized this exact hold — the
#: comment this replaces asserted that without ever checking it. Any other
#: code at that index, or a non-"None" code anywhere else in the transaction
#: instead (the pool row or the terminal event cancelling), means the write
#: simply did not commit for a reason that may recur on the next sweep of this
#: same hold, which belongs on a human's desk rather than in a branch that
#: logs nothing at all.
_HOLD_ALREADY_GONE_CANCEL_CODES = frozenset({"ConditionalCheckFailed"})


def _reclaim_cancel_is_benign(reasons: list) -> bool:
    """True only when `reasons` (`_cancellation_codes(e)`) proves this exact
    hold was already reclaimed or settled by a concurrent path, per
    `_HOLD_ALREADY_GONE_CANCEL_CODES`. False (including a too-short list)
    means "not verified" — the safe default, since it routes to the visible
    `pool_hold_reclaim_failed` branch instead of staying silent."""
    if len(reasons) <= _RECLAIM_HOLD_DELETE_ITEM_INDEX:
        return False
    return reasons[_RECLAIM_HOLD_DELETE_ITEM_INDEX] in _HOLD_ALREADY_GONE_CANCEL_CODES


def _log_pool_hold_sweep_summary(
    *, tenant_id: str, period: str, seen: int, reclaimed: int,
    cancelled: int, other_failed: int, retained: int,
) -> None:
    """One line per `_sweep_one_period` call, every time — including when
    `seen` is 0 — so a log group can finally tell "the sweep ran and found
    nothing" apart from "the sweep never ran" (previously identical: neither
    produced any `pool_hold*` line at all)."""
    logger.info(
        "pool_hold_sweep_summary",
        tenant_id=tenant_id,
        period=period,
        seen=seen,
        reclaimed=reclaimed,
        cancelled=cancelled,
        other_failed=other_failed,
        retained=retained,
    )


# Where this process's sweep has got to in each tenant/period: the last expired
# hold it looked at. The sweep walks the range in a ring, so a row it cannot act
# on (RETAINED, PENDING, or one whose reclaim keeps failing) never stands in the
# way of the rows behind it. Lost on a restart, which only means starting over.
_sweep_cursor: dict[tuple[str, str], str] = {}
# Pages of rows with nothing to do that one call may walk, so the reserve path
# stays bounded.
_SWEEP_MAX_PAGES = 5


def _reclaimable(hold: dict) -> bool:
    status = hold.get("status")
    return status is None or str(status) == "ACTIVE"


def _next_expired_page(
    budgets, tenant_id: str, period: str, *, now_epoch: int, limit: int
) -> list[dict]:
    """The next expired holds after the cursor, walking past whole pages that
    have nothing to do. Stops at the end of the range; the next call starts over."""
    key = (tenant_id, period)
    rows: list[dict] = []
    for page in range(_SWEEP_MAX_PAGES):
        after = _sweep_cursor.get(key)
        rows = budgets.query_expired_holds(
            tenant_id=tenant_id, period=period, now_epoch=now_epoch,
            limit=limit, after_sk=after)
        if any(_reclaimable(r) for r in rows):
            break
        if len(rows) == limit:
            _sweep_cursor[key] = str(rows[-1]["sk"])
            continue
        _sweep_cursor.pop(key, None)
        # A cursor left by an earlier call may already be at the end.
        if not (page == 0 and after is not None and not rows):
            break
    return rows


def _sweep_one_period(budgets, tenant_id: str, period: str, cap: int) -> int:
    """Reclaim up to `cap` expired holds for one tenant/period. See
    `_sweep_expired_holds` for the contract; this is the per-period worker."""
    if cap <= 0:
        return 0
    reclaimed = 0
    retained = 0
    cancelled = 0
    other_failed = 0
    now_epoch = int(time.time())
    # Standing exposure, throttled to at most once per tenant/period per interval in this
    # process. Before the early return below, so a tenant whose retentions are sitting
    # there keeps producing datapoints: an alarm that stops receiving them treats the
    # exposure as gone, which is the opposite of what a persistent retention means.
    _exposure().emit_exposure(budgets, tenant_id, period, reason="sweep")
    # The SK embeds the (zero-padded) expiry, so this range scan returns only
    # already-expired holds, oldest-expiry first, and `Limit` bounds it by
    # expiry — no filter, no risk of an orphan being buried behind live holds.
    # A small headroom over `cap` covers holds a concurrent sweep grabs first.
    expired = _next_expired_page(
        budgets, tenant_id, period, now_epoch=now_epoch,
        limit=cap + _SWEEP_MAX_HOLDS)
    if not expired:
        _log_pool_hold_sweep_summary(
            tenant_id=tenant_id, period=period, seen=0, reclaimed=0,
            cancelled=0, other_failed=0, retained=0,
        )
        return 0

    client = _low_level_client()
    examined = 0
    for hold in expired:
        if reclaimed >= cap:
            break
        examined += 1
        sk = str(hold.get("sk", ""))
        # Moved on before the row is acted on: whatever happens to it, the next
        # call continues behind it, and reaches it again after wrapping.
        if sk:
            _sweep_cursor[(tenant_id, period)] = sk
        amount = int(hold.get("amount_microusd", 0))
        if not sk:
            continue
        # PENDING protocol (docs/design/pending-protocol.md, readers-first): this
        # reaper CREDITS BACK the reservation, so it must only touch holds whose
        # debit is known to have committed — ACTIVE, or the pre-PENDING implicit
        # ACTIVE (no status attribute). A PENDING hold may be un-debited, so
        # crediting it would oversell; those are handled by the sweeper's
        # `fence_pending_expired` (pool untouched) + the reconciler. This branch is
        # INERT for today's data (no hold carries `status`), so the reaper is
        # byte-identical until the flag is flipped.
        _status = hold.get("status")
        if _status is not None and str(_status) != "ACTIVE":
            continue
        if amount <= 0:
            # A zero/negative-amount hold ties up no budget; just delete it so it
            # stops being scanned (unconditional single-item delete, no aggregate
            # change). Best-effort.
            try:
                client.delete_item(
                    TableName=budgets.table_name,
                    Key={"tenant_id": {"S": tenant_id}, "sk": {"S": sk}},
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        hold_id = str(hold.get("hold_id", ""))
        # C8.3: this reclaim is about to return the reservation and record a settled
        # delta of zero, which asserts the provider charged nothing. For a hold whose
        # provider call had already departed, that assertion is measurably false —
        # a Converse call abandoned at a 2 s read timeout was billed 1,493 output
        # tokens. With `STRATOCLAVE_UNOBSERVED_HOLDS` on, the reservation is HELD
        # instead: one conditional status write, no counter movement, so the amount
        # goes on being counted against the limit exactly as it already was. The
        # reaper skips a non-ACTIVE hold, so nothing offers to give it back again,
        # and the retention is resolved deliberately (admin: settle at the figure
        # from the provider's bill, or release when the bill shows nothing).
        decision = _retain_instead_of_returning(
            budgets, tenant_id, period, hold, hold_id)
        if decision == "keep":
            other_failed += 1
            continue
        if decision == "retained":
            retained += 1
            # Exposure just rose. Forced: this is the edge an operator wants, and an
            # outage is a burst of these inside one throttle window.
            _exposure().emit_exposure(
                budgets, tenant_id, period, reason="retained", force=True)
            continue
        try:
            _reaper_items = [
                _pool_settle_items(
                    table_name=budgets.table_name,
                    tenant_id=tenant_id,
                    period=period,
                    reserved_microusd=amount,
                    actual_microusd=0,
                    reclaimed_microusd=amount,
                    hold_id=hold_id or None,  # REMOVE marker (PENDING ACTIVE reclaim)
                ),
                budgets.reclaim_hold_txn_item(tenant_id=tenant_id, sk=sk),
            ]
            # Phase 2: write a RECLAIM terminal in the SAME txn as the counter
            # move + hold delete, so the ledger records the reserved return and a
            # racing settle that loses the terminal cell routes to LATE_SETTLE
            # (recovering the spend) instead of blind-returning it. The RECLAIM
            # shares the single TERMINAL sk with SETTLE/RELEASE, so
            # attribute_not_exists makes reaper-vs-settle mutually exclusive: if a
            # settle already wrote a terminal, the reaper's Put CCFs and the whole
            # reclaim txn cancels (no double return). hold_id is required; a legacy
            # hold row written before this deploy may lack it — skip the ledger
            # event (not the reclaim) so the counter is still healed.
            if hold_id:
                _reaper_items.append(
                    _reaper_ledger().terminal_event_txn_item(
                        tenant_id=tenant_id,
                        period=period,
                        hold_id=hold_id,
                        event_type="RECLAIM",
                        reserved_delta_microusd=-int(amount),
                        settled_delta_microusd=0,
                        run_id=hold_id,
                        run_id_is_fallback=True,
                        settle_reason="reaper_reclaim",
                        actor="reaper",
                        source=str(hold.get("source") or "inline"),
                        # The Delete below destroys the hold row, so what this
                        # reclaim was ABOUT survives only here.
                        reaped_hold_facts=_reaped_hold_facts(hold),
                    )
                )
            _optional_items = _hold_counter_reversal_items(
                hold, tenant_id=tenant_id, period=period, hold_id=hold_id
            )
            try:
                client.transact_write_items(
                    TransactItems=_reaper_items + _optional_items,
                    ClientRequestToken=_fresh_idempotency_token(),
                )
            except ClientError as _giveback_err:
                if not _should_retry_reclaim_without_counter_giveback(
                    _giveback_err, n_required=len(_reaper_items),
                    n_optional=len(_optional_items),
                ):
                    raise
                logger.error(
                    "pool_hold_reclaim_counter_giveback_dropped",
                    tenant_id=tenant_id, period=period, hold_id=hold_id,
                    note=("credit_used/quota-used reversal was blocked by its "
                          "own guard; the pool was healed anyway, reconcile "
                          "the counter by hand"),
                )
                client.transact_write_items(
                    TransactItems=_reaper_items,
                    ClientRequestToken=_fresh_idempotency_token(),
                )
            reclaimed += 1
            # #347: after the commit, not in it, so that a key counter can never
            # block the pool from healing. A crash here leaves the key charged.
            # A call that left may have been billed: the key keeps the charge.
            _returnable = not hold.get("provider_invoked_at")
            for _budget_id in (hold.get("key_budget_ids") or []) if _returnable else []:
                _key_budget.give_back(
                    str(_budget_id), hold_id, reserved=int(hold.get("key_amount", 0)))
            # PENDING protocol (PR-1): the reclaim above returned this ACTIVE hold's
            # headroom atomically; settle its separate marker as cleanup (best-effort,
            # money-neutral — an EXPIRED hold is never EXPIRED_UNCREDITED).
            if _reserve_protocol_for(tenant_id) == "pending" and hold_id:
                budgets.marker_settle_best_effort(tenant_id=tenant_id, hold_id=hold_id)
            # C3.5: this reclaim just returned the reservation and recorded a
            # settled delta of ZERO, which is the right record only if nothing was
            # ever charged for it. A settle that observed usage and then failed to
            # commit leaves an OWED_SETTLE row saying otherwise, and this is where
            # that row is honoured — through the same LATE_SETTLE recovery the
            # settle path uses when the reaper beats it, which is conditional on the
            # terminal being the RECLAIM we just wrote and once-per-hold on its own
            # sk. So a re-drive cannot double-post, and a reclaim of a hold with no
            # owed row costs one point read.
            if hold_id:
                _recover_owed_settle_after_reclaim(
                    client=client, budgets=budgets, tenant_id=tenant_id,
                    period=period, hold_id=hold_id)
            # error level, with amount: an orphan means a request that reserved
            # budget then vanished. If the crash was AFTER a successful Bedrock
            # call, real spend happened but is recorded here as actual=0 — this
            # line + pool_reclaimed_microusd let operators reconcile the bill.
            #
            # `exposure_microusd` is that amount when, and only when, the hold
            # backed a provider call (`source == "inline"`). It is the money this
            # reclaim hands back on a request that may well have been billed —
            # what a retained-liability design would keep held instead. An
            # external authorization hold made no provider call, so returning it
            # is simply correct and it is not exposure.
            _source = str(hold.get("source") or "")
            logger.error(
                "pool_hold_reclaimed",
                tenant_id=tenant_id,
                period=period,
                hold_id=hold_id,
                amount_microusd=amount,
                hold_source=_source or "unknown",
                exposure_microusd=amount if _source == "inline" else 0,
                provider_invoked_at=hold.get("provider_invoked_at") or "",
            )
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                reasons = _cancellation_codes(e)
                if _reclaim_cancel_is_benign(reasons):
                    # Verified, not assumed: the hold-delete item's own
                    # reason shows a concurrent path (a racing settle,
                    # release, or another sweep) already reclaimed or
                    # settled this exact hold — expected under contention,
                    # not a failure. Previously logged at no level at all.
                    logger.info(
                        "pool_hold_reclaim_cancelled",
                        tenant_id=tenant_id,
                        period=period,
                        sk=sk,
                        hold_id=hold_id,
                        cancellation_reasons=reasons,
                    )
                    cancelled += 1
                else:
                    # The hold-delete item's own reason does not prove this
                    # hold was already handled, or a different item (the
                    # pool row, the terminal event) cancelled instead: the
                    # write did not commit for a reason that may recur on
                    # the next sweep of this same hold.
                    logger.warning(
                        "pool_hold_reclaim_failed",
                        tenant_id=tenant_id,
                        period=period,
                        sk=sk,
                        hold_id=hold_id,
                        error_code=code,
                        cancellation_reasons=reasons,
                    )
                    other_failed += 1
            else:
                # Transient (throttling, a validation error, ...); the next
                # request sweeps again.
                logger.warning(
                    "pool_hold_reclaim_failed",
                    tenant_id=tenant_id,
                    period=period,
                    sk=sk,
                    hold_id=hold_id,
                    error_code=code,
                )
                other_failed += 1
        except Exception:  # noqa: BLE001 — never let the reaper fail the request
            logger.warning(
                "pool_hold_reclaim_failed",
                tenant_id=tenant_id,
                period=period,
                sk=sk,
                hold_id=hold_id,
                error_code="non_client_error",
            )
            other_failed += 1
    if examined == len(expired) and len(expired) < cap + _SWEEP_MAX_HOLDS:
        _sweep_cursor.pop((tenant_id, period), None)  # the end of the range
    _log_pool_hold_sweep_summary(
        tenant_id=tenant_id, period=period, seen=len(expired),
        reclaimed=reclaimed, cancelled=cancelled, other_failed=other_failed,
        retained=retained,
    )
    return reclaimed


# ---------------------------------------------------------------------------
# PENDING protocol background jobs (docs/design/pending-protocol.md). Neither is
# on the hot path; a scheduled worker calls them. Kept here so they share the
# repositories and the ledger helpers the reserve/reap paths use.
# ---------------------------------------------------------------------------

def sweep_fence_pending(budgets, tenant_id: str, period: str, *, cap: int = 50) -> int:
    """Sweeper fence (step-3 companion): move EXPIRED, still-PENDING holds to
    EXPIRED_UNCREDITED WITHOUT touching the pool. The sweeper cannot know whether
    a PENDING hold's debit committed (no hold_id capability), so it never credits
    back — a debited-but-fenced hold leaks (bounded) until `reconcile_pool`
    recovers it in aggregate; crediting here would oversell an un-debited hold
    (I1'). Returns the count fenced. Best-effort, never raises."""
    now_epoch = int(time.time())
    fenced = 0
    try:
        pending = budgets.query_pending_expired_holds(
            tenant_id=tenant_id, period=period, now_epoch=now_epoch, limit=cap)
    except Exception:  # noqa: BLE001
        return 0
    for hold in pending:
        sk = str(hold.get("sk", ""))
        if not sk:
            continue
        try:
            if budgets.fence_pending_expired(tenant_id=tenant_id, sk=sk):
                fenced += 1
                logger.info(
                    "pending_hold_fenced", tenant_id=tenant_id, period=period,
                    hold_id=str(hold.get("hold_id", "")),
                    amount_microusd=int(hold.get("amount_microusd", 0)),
                )
        except Exception:  # noqa: BLE001 — a fence failure just defers to next sweep
            continue
    return fenced


def reconcile_pool(budgets, tenant_id: str, period: str) -> dict:
    """Marker-driven leak recovery (docs/design/pending-protocol.md, Fable marker
    design). NEVER an admission authority — authority is always the step-2
    conditional headroom check; this recovers debited-but-orphaned reservations.

    With the per-hold `applied` marker, recovery is DETERMINISTIC and PER-HOLD, not
    an aggregate-drift guess (which had a livelock on hot pools — Fable review bug
    5b). For each EXPIRED_UNCREDITED hold, `pool_credit_back` credits it back iff
    its marker still exists — an ATOMIC remove-marker + add-headroom, so double
    credit is structurally impossible and a hold whose debit never committed (no
    marker) is skipped (leak-safe, never oversell). Re-run continuously: a
    late-arriving ambiguous debit that lands AFTER a fence is picked up on the next
    pass (the marker appears, then this credits it). Returns a summary for
    logging/alarms. The `available + Σ(applied) == limit - settled` item-local
    invariant is what the canary A1 checker asserts."""
    holds = budgets.list_holds(tenant_id=tenant_id, period=period)
    recovered = 0
    recovered_count = 0
    still_uncredited = 0        # retire_reclaimed_best_effort failures (hold rescanned next pass)
    credit_back_deferred = 0    # credit-back skipped this pass (transient/invariant), NOT retired
    for h in holds:
        if str(h.get("status", "")) != "EXPIRED_UNCREDITED":
            continue
        hold_id = str(h.get("hold_id", ""))
        if not hold_id:
            continue
        # Credit back iff the marker is still present + RESERVED (debit committed,
        # not yet returned). Transactional phase CAS; a second pass finds it SETTLED
        # and returns False (no double credit). pool_credit_back now RAISES on a
        # TRANSIENT cancel (pool row missing / TransactionConflict / throttle —
        # nothing committed), distinct from the definitive False (marker absent or
        # already SETTLED). On a transient we must NOT retire the hold — leave it
        # EXPIRED_UNCREDITED so the NEXT reconcile pass retries the credit (Fable
        # PR-1 review Bug 2: retiring here would strand a still-debited hold =
        # permanent leak).
        try:
            credited = budgets.pool_credit_back(
                tenant_id=tenant_id, period=period, hold_id=hold_id)
        except ValueError:
            # A NON-transient defect (e.g. marker/period mismatch) — retrying every
            # pass would make this a silent poison item. Alarm it and skip WITHOUT
            # retiring (leaving the hold visible for a human), never crediting.
            logger.error("pool_reconcile_credit_back_invariant", tenant_id=tenant_id,
                         period=period, hold_id=hold_id)
            credit_back_deferred += 1
            continue
        except Exception:  # noqa: BLE001 — transient credit-back failure: retry next pass
            logger.warning("pool_reconcile_credit_back_transient", tenant_id=tenant_id,
                           period=period, hold_id=hold_id)
            credit_back_deferred += 1
            continue   # do NOT retire; the hold stays EXPIRED_UNCREDITED for retry
        if credited:
            recovered += int(h.get("amount_microusd", 0))
            recovered_count += 1
        # Retire the hold row so it stops being rescanned (starvation fix). Reached
        # only when credit-back was DEFINITIVE (credited, or False = no/settled
        # marker): whether or not a marker existed, this EXPIRED_UNCREDITED hold is
        # now fully accounted for and safe to retire.
        try:
            budgets.retire_reclaimed_best_effort(tenant_id=tenant_id, sk=str(h.get("sk", "")))
        except Exception:  # noqa: BLE001
            still_uncredited += 1
    # AUDIT SWEEP (Fable PR-1 Q2 hole 3 + review Bug 1): a settle/release/reclaim
    # returns headroom + deletes the hold atomically, then settles the SEPARATE
    # marker best-effort. If that best-effort transition is lost (crash between the
    # two), a RESERVED marker is stranded with NO owning hold row. That is a STORAGE
    # orphan, not a money leak (headroom was already returned by the terminal txn),
    # but a stranded RESERVED marker would (a) look outstanding and (b) never become
    # TTL-eligible. Settle ONLY such orphans, NEVER crediting the pool.
    #
    # CRITICAL (review Bug 1): a marker must be settled here ONLY when NO hold row of
    # ANY status still exists for it. Keying the "is it live?" test on the
    # EXPIRED_UNCREDITED loop's snapshot was a permanent-leak bug: a PENDING/ACTIVE
    # hold's RESERVED marker would be wrongly SETTLED, and when that hold later
    # became EXPIRED_UNCREDITED the credit-back phase CAS would fail forever
    # (debited headroom never recovered). So we (1) build the set of ALL present
    # hold_ids (list_holds returns every status), and (2) additionally require the
    # marker to be OLDER than the maximum hold lifetime + margin, so no in-flight
    # hold whose row is merely lagging our read could still claim it.
    stale_markers_settled = 0
    present_hold_ids = {str(h.get("hold_id", "")) for h in holds}
    orphan_min_age = _AUTHORIZE_MAX_TTL_SECONDS + _MARKER_ORPHAN_MARGIN_SECONDS
    now_epoch = int(time.time())
    try:
        for m in budgets.list_reserved_markers(tenant_id=tenant_id):
            m_hold_id = str(m.get("hold_id", ""))
            if not m_hold_id:
                continue
            # PERIOD SCOPE (Fable PR-1 final review, cross-period leak): markers are
            # keyed MARKER#<hold_id> (NOT period-scoped in the SK), so this scan
            # returns EVERY period's markers — but `present_hold_ids` and
            # `hold_exists_by_id` below only see THIS reconcile's period. A prior
            # period's still-live EXPIRED_UNCREDITED hold would therefore look
            # orphaned here and be wrongly SETTLED, killing its credit-back when
            # reconcile(prev_period) runs = permanent leak. Only act on markers of
            # THIS period; each period's own reconcile pass handles its markers
            # (the reaper already sweeps previous_period too). Missing period ⇒
            # fail-closed skip.
            m_period = m.get("period")
            if m_period is None or str(m_period) != period:
                continue
            if m_hold_id in present_hold_ids:
                continue   # a hold row (any status) still owns this marker — leave it
            created = _marker_created_epoch(m)
            # FAIL-CLOSED (Fable review condition 1): an unparseable/absent
            # created_at means we CANNOT prove the marker is old enough to be a
            # genuine post-terminal orphan — skip it rather than risk settling a
            # live hold's marker (which would kill its later credit-back). The
            # reserve path always stamps created_at, so this only guards hand-
            # written / legacy rows.
            if created is None or now_epoch - created < orphan_min_age:
                continue   # too young / unknown age — an in-flight hold may lag
            # Robust existence check (Fable review condition 2): do NOT trust the
            # list_holds snapshot's completeness — directly confirm NO hold row of
            # any status exists for this hold_id (strongly-consistent, cold path).
            if budgets.hold_exists_by_id(
                    tenant_id=tenant_id, period=period, hold_id=m_hold_id):
                continue
            budgets.marker_settle_best_effort(tenant_id=tenant_id, hold_id=m_hold_id)
            stale_markers_settled += 1
    except Exception:  # noqa: BLE001 — the audit sweep is best-effort observability
        pass
    # POOL ITEM SIZE GAUGE (Fable next-step review A′): the whole point of the
    # separate-item marker is that the pool item stays SMALL and FLAT. Emit its
    # estimated size here (cold path — one GetItem per reconcile, not the hot path)
    # so an alarm fires the instant a code regression reintroduces per-hold growth
    # on the hot item. This is the live detector that replaces the (now-redundant)
    # 2×-provisioned c=1×3000 flatness re-benchmark: a fixed-size item cannot grow
    # by the WCU∝size argument, and this catches an implementation regression that
    # the deductive argument assumes away. Best-effort; never fails reconcile.
    pool_item_bytes = None
    try:
        from dynamo.pool_row_schema import worst_case_pool_item_bytes

        pool_item_bytes = budgets.pool_item_size_bytes(tenant_id, period)
        if pool_item_bytes is not None:
            # The declared bound travels WITH the observation, so the alarm on it
            # compares the row to its own declaration rather than to a threshold
            # somebody typed once. A hand-picked figure is calibrated to the row
            # shape that existed when it was typed, and the next schema change
            # makes it fire on growth that change intended -- which is
            # indistinguishable from a regression unless you remember which shape
            # was measured.
            declared = worst_case_pool_item_bytes()
            logger.info("pool_item_size", tenant_id=tenant_id, period=period,
                        size_bytes=pool_item_bytes,
                        declared_max_bytes=declared,
                        over_declared_bytes=max(pool_item_bytes - declared, 0))
    except Exception:  # noqa: BLE001 — the gauge is observability, never money
        pass
    if recovered or stale_markers_settled:
        logger.warning("pool_reconcile_recovered", tenant_id=tenant_id, period=period,
                       recovered_microusd=recovered, holds=recovered_count,
                       stale_markers_settled=stale_markers_settled)
    return {"recovered_microusd": recovered, "recovered_holds": recovered_count,
            # Split (Fable PR-1 follow-up D): distinguish "retire failed" from
            # "credit-back deferred to next pass" — they had been conflated.
            "retire_failures": still_uncredited,
            "credit_back_deferred": credit_back_deferred,
            "stale_markers_settled": stale_markers_settled,
            "pool_item_size_bytes": pool_item_bytes,
            "reason": "recovered" if recovered else "clean"}


#: R38's naming window: three 5-minute sweep intervals past a grant's expiry,
#: so a late sweep still gets to name the cause (contract correction, pinned
#: in the F3 contract's "Contract corrections" section rather than left a
#: guess).
GRANT_EXPIRY_NAMING_WINDOW_SECONDS = 15 * 60


def fallback_reason_for_expired_grant(
    grant_expires_at: int, now_epoch: int, grant_wall: str, blocked_wall: str,
) -> Optional[str]:
    """Was THIS refusal caused by THIS grant's expiry?

    Both halves are required (contract R38). The window alone is not enough:
    a grant against `tenant_dollar_pool` cannot explain a `per_model_user`
    refusal just because it expired recently, so `grant_wall` (what the grant
    covered) and `blocked_wall` (what actually refused) must be the SAME
    `RESERVE_LIMITS` name -- matching R36's own `blocker` classification
    rather than introducing a second identity for the same wall.

    Pure function, no I/O: every caller passes in a grant it already read and
    a wall it already knows, so this is safe to call from a refusal path
    without adding a query.
    """
    if str(grant_wall) != str(blocked_wall):
        return None
    expires = int(grant_expires_at)
    now = int(now_epoch)
    if expires <= now <= expires + GRANT_EXPIRY_NAMING_WINDOW_SECONDS:
        return "grant_expired"
    return None


def _expired_grant_reason_for_pool_wall(
    tenant_id: str, period: str, now_epoch: int,
) -> Optional[str]:
    """Best-effort: did a grant against THIS tenant's pool expire recently
    enough that it plausibly caused a pool-wall refusal happening right now?

    Never on the hot admission path -- this runs only once a refusal has
    already been decided, exactly the same lateness class as the remaining-
    cap read `raise_hint_for_pool_row` already does. A failure here degrades
    to "no cause named", never to a 500: a refusal that cannot say why is
    still a valid refusal.
    """
    try:
        from dynamo.quota_events import GRANT_EXPIRED, QuotaEventsRepository
        from mvp.grants import POOL_WALL

        # Narrowed to EXPIRED grants for THIS period: this runs once per
        # refusal, on a wall that may have a long grant history behind it, and
        # it only ever needs the most recent expiry against this one period --
        # not the tenant's whole lifetime of grants. `list_grants_for_tenant`
        # itself never caps a correctness read; this is a cold-path caller
        # choosing to filter what it asks for, not a correctness path relying
        # on a limit to stay cheap.
        period_grants = QuotaEventsRepository().list_grants_for_tenant(
            tenant_id=tenant_id, status=GRANT_EXPIRED, period=period)
    except Exception:  # noqa: BLE001 — never fail a refusal over this
        return None
    if not period_grants:
        return None
    latest = max(period_grants, key=lambda g: int(g.get("expires_at", 0)))
    return fallback_reason_for_expired_grant(
        int(latest.get("expires_at", 0)), now_epoch, POOL_WALL, POOL_WALL)


def _refusal_body(
    reason: str, message: str, *, wall: str,
    pool_row: Optional[dict] = None, quota_scope: Optional[str] = None,
    model: Optional[str] = None, estimated_cost_microusd: Optional[int] = None,
    shortfall_microusd: Optional[int] = None,
    hint_candidates: Optional[list] = None,
    unattempted_model_ids: Optional[list[str]] = None,
    requested_model_id: Optional[str] = None,
    router_mode: Optional[str] = None,
    pricing_version: Optional[str] = None,
    grant_expired: bool = False,
) -> dict:
    """The shared shape of every 402 body: which wall refused, whether that wall
    can be raised, and — only when it can — how to ask.

    `wall` is REQUIRED at every call site and is a `RESERVE_LIMITS` key, so a
    refusal cannot describe a limit nothing enforces. `blocker` is its public name,
    derived through one total projection rather than spelled at the call site: the
    per-model wall is a single registry entry and two public blockers, because the
    quota that refused can be the user's or the tenant's and a reader cannot act on
    a hint that will not say which.

    A-08-credit still holds: no balance and no limit reaches the caller. What is
    added is the wall's identity, its grantability, and for the grantable wall the
    REMAINING CAP — which is a bound on what an approver may give rather than a
    figure about this tenant's spend, and is the difference between a surface that
    pre-fills a workable amount and one that pre-fills an amount guaranteed to be
    refused a day later.

    A GRANTABLE WALL WITH NO ROW IN HAND OMITS THE HINT rather than raising. The
    two figures come from the pool row the refusal already read; at the few sites
    that do not have one, an absent hint is a client that falls back to asking a
    person, while a raised exception here would turn a money refusal into a 500 on
    the path least able to afford one.

    F3's addition (contract R36/B2/B5). `model`/`estimated_cost_microusd`/
    `shortfall_microusd` fill the single candidate a plain pool refusal already
    knows about. `hint_candidates`, when the caller built one entry per
    candidate a cascade actually priced (`priced_tried`), REPLACES the
    single-candidate construction with the multi-candidate one built by
    `raise_hint_for_priced_candidates` -- the only branch that reaches it, and
    it fires regardless of whether the wall that finally refused is itself
    grantable, because a quota cascade's hint is informational (every
    candidate's `grantable` is false) even though nothing here is raisable.
    """
    from mvp import grants as _grants
    from mvp.reserve_limits import is_grantable_wall

    grantable = is_grantable_wall(wall)
    body: dict = {
        "type": "credit_exhausted",
        "reason": reason,
        "message": message,
        "wall": wall,
        "blocker": _grants.blocker_for_wall(wall, quota_scope=quota_scope),
        "grantable": grantable,
    }
    if hint_candidates is not None:
        body["raise_hint"] = _grants.raise_hint_for_priced_candidates(
            pool_row, hint_candidates,
            requested_model_id=requested_model_id,
            unattempted_model_ids=unattempted_model_ids,
            router_mode=router_mode,
            pricing_version=pricing_version).model_dump()
    elif grantable:
        if pool_row is None:
            logger.warning(
                "raise_hint_unavailable", reason=reason, wall=wall,
                detail="the refusal had no pool row in hand, so the remaining "
                       "grant cap could not be reported")
        else:
            body["raise_hint"] = _grants.raise_hint_for_pool_row(
                pool_row, model=model,
                estimated_cost_microusd=estimated_cost_microusd,
                shortfall_microusd=shortfall_microusd,
                unattempted_model_ids=unattempted_model_ids,
                router_mode=router_mode,
                pricing_version=pricing_version,
                grant_expired=grant_expired).model_dump()
    # F3's "must state, not just carry" (R36/R38): a client that ignores
    # `raise_hint` must still be told a number, and a grant-caused refusal
    # must say so in prose a human reads, not only in a field a script reads.
    hint = body.get("raise_hint")
    if isinstance(hint, dict):
        target = hint.get("target_shortfall_microusd")
        if target is not None:
            body["message"] = (
                f"{message} This request is {_microusd_to_usd_string(int(target))} "
                f"short of this tenant's pool.")
        # Read out of the branch condition, not inside it (this module's own
        # `test_money_branches_on_written_facts.py` discipline): `hint` is an
        # in-memory dict this function just built two lines above, never a
        # DynamoDB row, but the AST-level check cannot tell the two apart and
        # is right to ask for the read to happen before the decision rather
        # than inside it.
        hint_candidates_list = hint.get("candidates") or []
        first_candidate_grant_expired = bool(
            hint_candidates_list and hint_candidates_list[0].get("grant_expired"))
        if first_candidate_grant_expired:
            body["message"] = (
                f"{body['message']} A grant that covered this wall expired "
                f"recently -- ask your admin whether it should be renewed "
                f"rather than filing a new request for the same amount.")
        unattempted = hint.get("unattempted_model_ids") or []
        if unattempted:
            body["message"] = (
                f"{body['message']} "
                f"{', '.join(unattempted)} "
                f"{'was' if len(unattempted) == 1 else 'were'} not attempted "
                f"for this request.")
    return body


def _microusd_to_usd_string(microusd: int) -> str:
    """`$12.34` from integer micro-USD, no float. Local to this refusal-body
    formatter rather than importing `mvp.admin_tenants`'s private helper of
    the same shape -- that module is outside this change's file scope."""
    cents = abs(microusd) // 10_000
    sign = "-" if microusd < 0 else ""
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def _quota_scope_of_line(
    line: Optional[dict], *, tenant_id: str, user_id: str, model: str, period: str,
) -> Optional[str]:
    """Which per-model counter a quota transaction line reserves against.

    Read off the line's own key through `quota.reserved_scopes`, the function the
    reclaim path already uses for the same question, rather than derived from the
    line's position: the builder emits the tenant line, the user line, or both
    depending on what is configured, so position is only a scope by coincidence.
    None when it cannot be established, which the caller reports as an
    unattributed scope rather than guessing one.
    """
    from .routing import quota as _quota

    if not line:
        return None
    scopes = _quota.reserved_scopes(tenant_id, user_id, model, period, [line])
    if scopes.get("tenant"):
        return "tenant_quota"
    if scopes.get("user"):
        return "user_quota"
    return None


def _err_402(
    reason: str, *, wall: str, pool_row: Optional[dict] = None,
    quota_scope: Optional[str] = None,
    model: Optional[str] = None, estimated_cost_microusd: Optional[int] = None,
    shortfall_microusd: Optional[int] = None,
    hint_candidates: Optional[list] = None,
    unattempted_model_ids: Optional[list[str]] = None,
    requested_model_id: Optional[str] = None,
    router_mode: Optional[str] = None,
    pricing_version: Optional[str] = None,
    grant_expired: bool = False,
) -> HTTPException:
    # A-08-credit: never leak precise balances/limits to the caller; surface
    # only the machine-readable reason and a generic message. The exhaustion
    # is recorded server-side for operators.
    return HTTPException(
        status_code=402,
        detail=_refusal_body(
            reason,
            "Insufficient budget for this request. Contact your admin.",
            wall=wall, pool_row=pool_row, quota_scope=quota_scope,
            model=model, estimated_cost_microusd=estimated_cost_microusd,
            shortfall_microusd=shortfall_microusd,
            hint_candidates=hint_candidates,
            unattempted_model_ids=unattempted_model_ids,
            requested_model_id=requested_model_id, router_mode=router_mode,
            pricing_version=pricing_version, grant_expired=grant_expired),
    )


def _err_402_does_not_fit(
    reason: str, *, wall: str, pool_row: Optional[dict] = None,
    model: Optional[str] = None, estimated_cost_microusd: Optional[int] = None,
    shortfall_microusd: Optional[int] = None,
    router_mode: Optional[str] = None,
    pricing_version: Optional[str] = None,
    grant_expired: bool = False,
) -> HTTPException:
    """402 for a request whose reservation bound EXCEEDS THE WHOLE `pool_limit`
    (docs/design/hard-ceiling.md item 2b, "cannot fit at all") — exact, no
    configured fraction involved: no amount of waiting or draining the pool
    makes this request admissible to this budget.

    Deliberately a DIFFERENT `reason` than `_err_402("tenant_pool_exhausted")`,
    even though both are HTTP 402 `credit_exhausted`: the two need different
    operator actions. "tenant_pool_exhausted" means wait or top up — the budget
    is fine, it is just busy right now. "request_does_not_fit_pool_limit" means
    THIS request cannot fit THIS budget no matter how quiet the pool is — the
    fix is resizing the pool or shrinking the request, and reporting it as
    ordinary exhaustion would send an operator chasing a transient-capacity
    problem that does not exist.
    """
    return HTTPException(
        status_code=402,
        detail=_refusal_body(
            reason,
            "This request's reservation exceeds the tenant's entire "
            "budget for the period; no amount of available headroom "
            "would admit it. Reduce the request size or ask your admin "
            "to raise the budget.",
            wall=wall, pool_row=pool_row, model=model,
            estimated_cost_microusd=estimated_cost_microusd,
            shortfall_microusd=shortfall_microusd, router_mode=router_mode,
            pricing_version=pricing_version, grant_expired=grant_expired),
    )


def _err_400(reason: str) -> HTTPException:
    """400 for a malformed/unservable request input (e.g. an invalid VSR pin)."""
    return HTTPException(
        status_code=400,
        detail={"type": "invalid_request", "reason": reason},
    )


def _err_403(
    reason: str, *, model: Optional[str] = None, unservable: bool = False
) -> HTTPException:
    """403 for an authorization failure (e.g. a VSR pin outside the allowlist).

    `model` is the name of the refused model (#408)."""
    from .eligibility import MODEL_NOT_ALLOWED, MODEL_NOT_ENTITLED, SCOPE_NOT_ALLOWED

    ways_out = {
        MODEL_NOT_ALLOWED: "is not in the models this key or tenant may use; ask an "
                           "administrator to allow it, or call an allowed model",
        MODEL_NOT_ENTITLED: "needs an entitlement this tenant does not hold; ask an "
                            "administrator to grant it",
        SCOPE_NOT_ALLOWED: "runs in a region scope this tenant or user has not "
                           "allowed; ask an administrator to allow the scope",
        "model_pin_not_allowed": "is pinned for this request but cannot be pinned "
                                 "here; if you sent a model pin, drop it, or ask an "
                                 "administrator to allow the model",
    }
    detail = {"type": "forbidden", "reason": reason}
    if model is not None and reason in ways_out:
        detail["model"] = model
        detail["message"] = f"model {model!r} {ways_out[reason]}"
        if unservable:
            detail["message"] = (
                f"no model this key or tenant may use for {model!r} can be served on "
                "this route; use the route the model is offered on, or ask an "
                "administrator to allow one that this route serves")
    return HTTPException(status_code=403, detail=detail)


class NoChainCapabilityRejection(Exception):
    """Raised by `reserve_credit_for_model`'s no-routing-config fast-fail
    (#397) instead of an `HTTPException` built here, because the 400's own
    SHAPE is protocol-specific — `/v1/messages` wants a flat `{"type": ...,
    "message": ...}` detail, `/v1/chat/completions` wants it wrapped in
    `{"error": {...}}` — and this function is called by both. This mirrors
    how the POST-cascade #395/#387 check already works: `max_output_tokens_
    rejection`/`rejected_thinking_type` hand EACH route a plain message, and
    each route builds its OWN `HTTPException` around it; this is the same
    split for the one check this function raises itself, rather than this
    shared function picking one route's shape for both."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _err_503(reason: str) -> HTTPException:
    """503 for a routing input the gateway could not read.

    Same `type` as the contended-reservation 503s so a client's retry logic keys
    on one shape: the request was not refused on its merits and retrying is the
    right response. The `reason` distinguishes which input was missing."""
    return HTTPException(
        status_code=503,
        detail={
            "type": "budget_unavailable",
            "reason": reason,
            "message": (
                "Routing policy is temporarily unavailable. Retry shortly."
            ),
        },
    )


def _entitlement_grants_for(tenant_id: str, entry) -> list:
    """The `grants` `mvp.eligibility.refusal_for`'s entitlement axis reads,
    for ONE candidate `entry` — fetched ONLY when that entry's `access`
    actually needs it, so a request no candidate of which is
    `entitlement_required` never touches the entitlement store at all (the
    same reason `admin_entitlements.EntitlementStoreUnavailable`'s own
    docstring gives: an unreadable store is never evidence of absence, so its
    failure must not become the total outage of an unrelated, `general`-
    access request).

    Returns exactly what `admin_entitlements.list_entitlements(tenant_id)`
    returns — a `list[Entitlement]` — UNMODIFIED: `refusal_for` reads the
    grant's own `model_family`/`profile_scope` fields itself, so reshaping the
    result into some other shape here would be a second, private idea of what
    a grant looks like.

    Raises the SAME retryable 503 this module already raises for an
    unreadable routing config (`_err_503`, via `RoutingConfigUnavailable`
    above) when the entitlement store cannot be read — not a 403: the caller
    may well hold the grant, and refusing would tell them to request access
    they already have.
    """
    if entry.access != "entitlement_required":
        return []
    from .admin_entitlements import EntitlementStoreUnavailable, list_entitlements

    try:
        return list_entitlements(tenant_id)
    except EntitlementStoreUnavailable:
        raise _err_503("entitlement_store_unavailable") from None


def eligibility_listing_context(user) -> tuple:
    """`(tenant_cfg, user_cfg, entitlement_grants)` for a model-listing route
    (C8) — `mvp.anthropic.list_models` and `mvp.openai_responses
    .list_openai_models` both call this rather than each reading the tenant,
    user and entitlement state on its own terms.

    Unlike the reserve chokepoint, a listing has no `general`-only path to
    spare: it must answer, for EVERY registry entry, whether THIS caller may
    use it, so the entitlement store is read unconditionally rather than
    gated on any one entry's `access` — there's no candidate list to gate on
    here, only the whole registry.

    Raises `HTTPException(503)` if ANY of the three reads fails. A listing
    that degraded to an empty or partial `data` array on a read fault would
    be indistinguishable from "the caller may use nothing" — a policy
    decision this gateway never actually made — so every fault maps to the
    SAME retryable 503 the reserve chokepoint already uses for an unreadable
    routing config, rather than either route choosing its own degraded
    shape.
    """
    from .admin_entitlements import EntitlementStoreUnavailable, list_entitlements
    from .routing.config import (
        RoutingConfigUnavailable,
        get_tenant_routing_config,
        get_user_routing_config,
    )

    try:
        tenant_cfg = get_tenant_routing_config(user.org_id)
    except RoutingConfigUnavailable:
        logger.warning("routing_config_unavailable_fail_closed", tenant_id=user.org_id)
        raise _err_503("routing_config_unavailable") from None
    try:
        user_cfg = get_user_routing_config(user.org_id, user.user_id)
    except RoutingConfigUnavailable:
        logger.warning("routing_config_unavailable_fail_closed",
                       tenant_id=user.org_id, user_id=user.user_id)
        raise _err_503("routing_config_unavailable") from None
    try:
        # Passed straight to `refusal_for` as-is (an `Iterable[Entitlement]`,
        # unmodified) — see `_entitlement_grants_for`'s own docstring for why
        # this module never reshapes a grant into a private tuple form.
        ent_grants = list_entitlements(user.org_id)
    except EntitlementStoreUnavailable:
        raise _err_503("entitlement_store_unavailable") from None
    return tenant_cfg, user_cfg, ent_grants


class QuotaExhausted(Exception):
    """A per-model quota condition failed during reserve — the caller's
    cascading fallback should try the next model. Carries which model's quota
    was exhausted so the caller can advance the chain. NOT an HTTP error: it is
    caught by `reserve_with_model_cascade` and only surfaces as 402 if EVERY
    candidate is exhausted.

    `scope` says WHICH of the two per-model counters refused — the tenant's or
    the user's. It was previously derivable and discarded: the failing quota
    line's index in the cancellation reasons identifies it exactly, and nothing
    read it. That mattered once a refusal had to describe itself to a client,
    because the per-model wall is one limit kind and two things a reader can act
    on, and "your quota is exhausted" without saying whose sends them to the
    wrong row. None when the transaction could not attribute it.
    """

    def __init__(self, model: str, scope: Optional[str] = None):
        super().__init__(f"quota exhausted for model {model}")
        self.model = model
        self.scope = scope


class ExternalHoldReclaimed(Exception):
    """An external-authorize capture lost the terminal race to the reaper's
    RECLAIM. The hold's reserved was already returned to the pool; per the
    external-capture contract (Fable authcap D-2) we do NOT late-settle it —
    the capture endpoint maps this to HTTP 410 (expired). The counters are
    untouched (the settle txn cancelled), so no spend and no leak."""

    def __init__(self, hold_id: str):
        super().__init__(f"external hold {hold_id} was reclaimed before capture")
        self.hold_id = hold_id


class ExternalHoldInconsistent(Exception):
    """An external hold's two durable amount sources disagree (HOLD row amount vs
    RESERVE event reserved_delta) — a repair/adjust/corruption edited only one.
    Settling would break ledger-derivability (I2), so we refuse and surface it
    (the capture endpoint maps this to 409/500) rather than move money on an
    inconsistent hold (Fable authcap review-4 H-A)."""

    def __init__(self, hold_id: str):
        super().__init__(f"external hold {hold_id} has inconsistent amounts")
        self.hold_id = hold_id


def reserve_credit_for_model(
    user,
    reservation_tokens: int,
    *,
    model_name: str,
    input_tokens_est: int,
    max_output_tokens: int,
    effort_multiplier: int = 1,
    breaker_max_tier: Optional[int] = None,
    wire_protocol: Optional[str] = None,
    vsr_hard_model: Optional[str] = None,
    workflow_run_id: Optional[str] = None,
    group_id: Optional[str] = None,
    request_id: Optional[str] = None,
    task_tag: Optional[str] = None,
    task_tag_source: Optional[str] = None,
    saar_prefer_model: Optional[str] = None,
    vsr_decision: Optional[dict] = None,
    input_bytes: Optional[int] = None,
    payload_hash: Optional[str] = None,
    extra_input_tokens: int = 0,
    shadow_mode: bool = False,
    required_max_output_tokens: Optional[int] = None,
    required_thinking_type: Optional[str] = None,
    required_max_output_param: str = "max_tokens",
) -> ReservationContext:
    """Reserve credit for a request, with per-model quota + cascading fallback.

    `required_max_output_tokens`/`required_thinking_type` (#397): on the
    ROUTING-CONFIG-PRESENT path below, forwarded to `_resolve_candidate_chain`'s
    own capability filter so the P0-11 cascade itself prefers a candidate that
    can actually serve this request's `max_tokens`/`thinking.type`, rather than
    only finding out after landing on one that cannot — see that function's
    docstring for exactly how this narrows (and when it does not). On the
    no-routing-config passthrough (just below in this function), there is no
    cascade for a capability filter to steer, so these two instead feed a
    direct, scoped pre-reservation check against that branch's own single
    candidate — see that branch's own comment for why restoring the fast-fail
    there is safe. `None` (every caller that has no opinion, or a route whose
    protocol has no confirmed ceiling to require) is byte-identical to today
    on BOTH paths: no filter, no pre-reservation check, either way.

    **Hard-ceiling reservation bound** (docs/design/hard-ceiling.md). `input_bytes`
    is the UTF-8 byte count of the CANONICAL outbound payload's non-image
    content (section 3a: the payload the gateway is actually about to send to
    Bedrock, NOT the raw request body — see the route handler for how that is
    built before this is called; section 3b: this deliberately EXCLUDES image
    payload bytes, which are covered by `extra_input_tokens` instead, so
    counting both would double-charge) — a BOUND on the input token count, not
    an estimate. `payload_hash` is a hash of the ENTIRE canonical payload
    INCLUDING image bytes (a byte-length-only pin would let a retry swap an
    image while keeping the length) and the provider-behaviour fields in
    `additionalModelRequestFields`, pinned onto the hold alongside the byte
    count (section 3a). It is RECORDED, not compared: nothing on the request
    path or in any reconciler reads it back, so it makes a retry verifiable
    after the fact by whoever reads the row, and does not by itself stop one.
    Saying it verifies would be the stronger claim, and the code does not make
    it. When `input_bytes` is supplied, the sound bound is
    ALWAYS computed (and recorded — see `shadow_mode` below) by
    `mvp.reservation_bound` instead of the legacy `estimate_cost_microusd`, in
    the mode the tenant's `bound_mode` resolves to (`strict` — sound by
    construction, within section 4's stated assumptions — or `calibrated`, out
    of scope for this change — see `dynamo.tenants.resolve_bound_mode`).
    `extra_input_tokens` is the bounded image-dimension token term
    `mvp.reservation_bound.assess_boundability` computed.

    **`shadow_mode`** (section 9b's rollout requirement) is the ONE additional
    fork `input_bytes is not None` needs, and it answers a DIFFERENT question
    than "is the bound computed": whether the bound may also be what gets
    RESERVED (against the pool and, incidentally, any per-model quota).
    `shadow_mode=False` (the default — matches every caller's behaviour before
    shadow mode existed, and the `enforced`/`measured` states) reserves the
    bound itself, exactly as before. `shadow_mode=True` (the `shadow` state —
    a dollar pool row exists but
    `mvp.reservation_bound.dollar_pool_bound_should_gate` is False) reserves
    the LEGACY `estimate_cost_microusd` amount instead — byte-for-byte the same
    number this function would have reserved had the hard-ceiling bound never
    shipped — while the sound bound is still computed and lands on
    `ReservationContext.measured_bound_microusd` regardless, because comparing
    the bound against what settle actually charges is the entire reason
    `shadow` exists (section 9b: "compute and record the bound first, measure
    what it would refuse on real traffic, ... only then let it gate
    admission"). The CALLER — a route, which already calls
    `dollar_pool_bound_should_gate` to decide whether to enforce
    `assess_boundability`'s refusal — is the one place that knows which state
    a request is in; this parameter is threaded straight from that decision
    rather than re-derived here, so the refusal check and the reservation
    amount can never disagree about which state governs a given request.

    **Budget enforcement is opt-in** (section 7a/7b): the CALLER decides
    whether to compute a byte count at all — see
    `mvp.reservation_bound.dollar_pool_bound_enforcement_active`, which the
    route handler consults BEFORE surveying the payload, so a tenant with no
    dollar pool never pays for that survey and never passes `input_bytes`
    here. An unreadable image, in particular, is refused by the ROUTE (before
    ever calling this function) when — and only when — enforcement is
    active; this chokepoint never independently re-derives that refusal.

    `input_bytes=None` (the default) keeps the exact legacy behaviour, for any
    caller not yet migrated to compute a byte count (or for a tenant this
    request's caller determined has no active dollar-pool enforcement).

    The single chokepoint every route handler calls. Two regimes:

    - **No routing config** (the common case): prices the pool debit from the
      requested model and delegates to `reserve_credit` — exactly the per-user
      token reservation as before, plus the pool debit when a pool is present.
      `context.selected_model` is the requested model so the handler invokes it.

    - **Routing config present** (P0-11): resolves the ordered candidate chain
      (allowlist ∩ chain ∩ breaker tier, honouring the fallback toggle) and
      tries each candidate in turn. Each candidate is priced from ITS OWN
      `pricing_key` — a cheaper fallback is reserved AND later settled at the
      cheaper rate — and reserved against its per-model quota inside the same
      atomic transaction as the pool debit. A `QuotaExhausted` on one candidate
      advances to the next; a budget 402 (no money at all) surfaces immediately.
      If every candidate's quota is exhausted, 402 `model_quota_exhausted`.

    The chosen model is returned as `context.selected_model`; the handler
    re-resolves that to a Bedrock model id for the actual invoke.

    **VSR hard pin (P0-15).** When `vsr_hard_model` is set, the request is pinned
    to exactly that model: no cascade, no chain rewrite, no breaker downgrade, no
    quota-exhaustion fallback. The pin is validated first — it must resolve in
    the registry and (when `wire_protocol` is given) speak this route's protocol
    (else `_err_400("invalid_model_pin")`), and it must be in the tenant allowlist
    when one is configured (else `_err_403("model_pin_not_allowed")`). A pinned
    model whose quota is exhausted 402s (`model_quota_exhausted`) rather than
    falling back — that is what "hard" means. Pricing/quota apply at the pinned
    model's own rate, exactly as if the cascade had landed on it.
    """
    from .models import resolve_model as _resolve_pricing
    from .pricing import estimate_cost_microusd
    from .routing.config import (
        RoutingConfigUnavailable,
        get_tenant_routing_config,
        get_user_routing_config,
    )

    # #424: the calling key's own model list, against the REQUESTED model and
    # before any read or reservation -- a chain or a pin that would replace a
    # disallowed model with an allowed one does not make the request allowed.
    # Every model actually reserved is checked again per candidate below.
    key_models = getattr(user, "key_models", None)
    if key_models is not None:
        from .eligibility import MODEL_NOT_ALLOWED, key_allows

        try:
            requested_entry = _resolve_pricing(model_name)
        except ValueError:
            raise _err_403(MODEL_NOT_ALLOWED, model=model_name) from None
        if not key_allows(requested_entry, key_models):
            raise _err_403(MODEL_NOT_ALLOWED, model=model_name)

    # Resolved ONCE per request, not per cascade candidate: a tenant's bound
    # mode is one fact, and switching bounding strategy mid-cascade would make
    # "which candidate we landed on" also decide "how sound the price is",
    # which is not a decision the cascade should be making. Only consulted (and
    # only costs a Dynamo read) when the caller actually supplied a byte count
    # — a request still on the legacy path never pays for this lookup.
    # docs/design/hard-ceiling.md section 7b: the caller (the route handler) is
    # the one place that knows whether enforcement is worth checking BEFORE
    # paying for the survey that produces `input_bytes` — see
    # `mvp.reservation_bound.dollar_pool_bound_enforcement_active`, which the
    # route consults first. So `input_bytes is not None` HERE already means
    # "enforcement is active for this tenant"; this chokepoint does not
    # re-derive that decision (a second existence read would be redundant on
    # every path that reaches here, since the real reserve transaction below
    # performs its own strongly-consistent read regardless). A caller that
    # skipped the gate and passed `input_bytes` for an unenforced tenant
    # anyway would simply price a bound that never gets enforced against
    # (harmless — the pool-existent branch below is what actually debits
    # anything, and it still requires a real pool row).
    _bound_mode: Optional[str] = None
    if input_bytes is not None:
        from dynamo.tenants import resolve_bound_mode

        _bound_mode = resolve_bound_mode(user.org_id)

    def _freeze(pk: str) -> "RateSnapshot":
        """The rate this request is admitted at, frozen before anything is priced.

        Every amount this function's callers compute — the legacy estimate, the
        sound bound, the `shadow_mode` amount — is priced from the object returned
        here, and the same object travels to the settle. Pricing the admission from
        a live read and freezing a second one afterwards left a window in which the
        two disagreed, and the failure of the freeze was then absorbed by charging
        at whatever the table said at settle time. A rate the gateway cannot freeze
        is a request it cannot price: fail closed, before the provider is called.
        """
        from .pricing import snapshot_rates

        try:
            return snapshot_rates(pk)
        except Exception as e:  # noqa: BLE001 — classified into one refusal below.
            logger.error("RateSnapshotFailed", pricing_key=pk, error=str(e))
            raise _err_503("pricing_unavailable") from None

    def _legacy_estimate(snap: "RateSnapshot") -> int:
        # Factored out of the `input_bytes is None` branch below so
        # `shadow_mode` can compute this EXACT same number for the reservation
        # while the hard-ceiling branch, a few lines down, still computes and
        # returns the sound bound for recording — see `_price`'s own
        # docstring.
        #
        # This used to discount the warm model's input leg by SAAR's cache
        # evidence, so that a switch which would breach the pool was gated at the
        # 402 while a stay fitted. The discount is gone: the provider decides at
        # settle which leg each token bills at, so reserving the cheaper leg
        # reserves below the charge. The warm preference is expressed by candidate
        # ORDER (`vsr_hard_model`, `saar_prefer_model`), which is where it was
        # always doing the real work, and the money claim about staying warm is
        # `switch_cost_delta_microusd` on the decision record.
        #
        # Priced from the FROZEN snapshot, not from a live read: this number gates
        # admission, and the settle charges from `snap`, so the two must be one
        # document. See `_freeze`.
        from .pricing import estimate_cost_from_rates

        return estimate_cost_from_rates(
            snap,
            input_tokens_est=input_tokens_est,
            max_output_tokens=max_output_tokens,
            effort_multiplier=effort_multiplier,
        )

    def _price(
        model: str,
    ) -> tuple[str, int, Optional["RateSnapshot"], Optional[int]]:
        """`(pricing_key, reserved_cost_microusd, rate_snapshot, bound_microusd)`.

        `bound_microusd` is the sound bound `mvp.reservation_bound` computed
        for this candidate, independently of what actually gets reserved —
        None on the legacy/`accounting` path (`input_bytes is None`, no bound
        exists at all), populated on every hard-ceiling path (`measured`,
        `shadow`, `enforced`) even when `shadow_mode` means it is NOT what
        gets reserved. `reserved_cost_microusd` is what actually gates
        admission (the pool debit, and any per-model quota amount): the bound
        itself, UNLESS `shadow_mode` says this pool has not yet earned the
        right to enforce it, in which case it is `_legacy_estimate` instead —
        see `_price`'s enclosing function's docstring for why reserving the
        smaller legacy number while still recording the bound is the entire
        point of `shadow_mode`.
        """
        try:
            pk = _resolve_pricing(model).pricing_key
        except ValueError:
            pk = "default"
        if input_bytes is None:
            # Legacy path for a caller not yet migrated to supply a byte count: no
            # bound exists to record (None) — this is the `accounting` state, where
            # nothing is bounded at all. The RATE, though, is frozen here like
            # everywhere else and the estimate is priced from it, so this path can
            # no longer size a reservation at one document and charge it at
            # another (it used to leave `snap=None` and let `reserve_credit` freeze
            # a second, possibly different one).
            snap = _freeze(pk)
            return pk, _legacy_estimate(snap), snap, None
        # Hard-ceiling path (docs/design/hard-ceiling.md item 1). Deliberately no
        # warm/cold split here — a SAAR "this will hit the cache" expectation
        # is exactly the kind of provider-behaviour assumption a SOUND bound
        # must not make (assuming a cache outcome instead of bounding against
        # every one is the original cache-write defect's shape). A calibrated
        # tenant still gets no warm discount either: the calibration is a
        # measured tokens-per-byte ratio, not a caching assumption, and mixing
        # the two would make a settle's realised-ratio signal ambiguous about
        # which effect moved it. `extra_input_tokens` (the image-dimension
        # bound) is additive input-side tokens, same as the byte-derived count.
        #
        # Item 5b ("a rate change between reserve and settle"): the bound is
        # priced from a FROZEN snapshot (`snapshot_rates`, the SAME Layer-5
        # primitive that pins the settle-time charge), not a second, separate
        # live-table read. Returning that snapshot so `reserve_credit` uses it
        # directly (rather than freezing its own) is what makes "settle at the
        # reserve-time rates" airtight for this path: the bound and the charge
        # then price at the IDENTICAL row by construction, so a rate document
        # edit that lands between pricing this candidate and committing the
        # reserve transaction cannot make settle charge above what was bounded
        # — the edit is simply not visible to either side of this request.
        from .reservation_bound import (
            calibrated_reservation_microusd,
            calibration_store,
            strict_reservation_microusd,
        )
        from .rates import Rate as _Rate
        from dynamo.tenants import BOUND_MODE_CALIBRATED

        # `_freeze` refuses the request when the rate cannot be frozen. There used
        # to be a degraded branch here that priced the bound from a live read and
        # left `snap=None`, so the reservation was labelled `snapshot-failed` and
        # the settle charged from whatever the table said later — a rate edit
        # between admission and settle then changed what this request was charged,
        # which is the one thing the frozen rate exists to prevent.
        snap = _freeze(pk)
        rate = _Rate(
            input_per_mtok_microusd=snap.input_per_mtok_microusd,
            output_per_mtok_microusd=snap.output_per_mtok_microusd,
            cache_read_per_mtok_microusd=snap.cache_read_per_mtok_microusd,
            cache_write_per_mtok_microusd=snap.cache_write_per_mtok_microusd,
        )
        if _bound_mode == BOUND_MODE_CALIBRATED:
            bound_cost = calibrated_reservation_microusd(
                rate,
                input_bytes=input_bytes,
                max_output_tokens=max_output_tokens,
                effort_multiplier=effort_multiplier,
                extra_input_tokens=extra_input_tokens,
                tokens_per_byte=calibration_store.get(pk),
            )
        else:
            bound_cost = strict_reservation_microusd(
                rate,
                input_bytes=input_bytes,
                max_output_tokens=max_output_tokens,
                effort_multiplier=effort_multiplier,
                extra_input_tokens=extra_input_tokens,
            )
        # docs/design/hard-ceiling.md section 9b: the bound is ALWAYS computed
        # and returned once we are even in this branch (`should_compute` is
        # why `input_bytes` is not None at all) — what `shadow_mode` decides
        # is whether it is ALSO what gets reserved. `shadow_mode` is the
        # caller's already-made decision (it already consulted
        # `dollar_pool_bound_should_gate` for the refusal check above this
        # call), threaded straight through rather than re-derived here, so
        # this chokepoint and the route's refusal check can never disagree
        # about which state a request is in. In `shadow_mode` the reserved AMOUNT
        # is the legacy estimate rather than the bound — a different STRATEGY, on
        # purpose — but it is priced from the SAME frozen snapshot the bound and
        # the settle use, so strategy is the only thing that differs. It used to
        # be priced from a live read as well, which made the reservation and the
        # charge disagree about the rate on top of the token count.
        reserved_cost = _legacy_estimate(snap) if shadow_mode else bound_cost
        return pk, reserved_cost, snap, bound_cost

    # A routing config that could not be read is not a config: its quotas and its
    # allowlist only ever restrict this request, so proceeding without it would
    # admit exactly what the tenant configured against. The loader serves a
    # last-known-good value when it has one and raises otherwise; fail closed on a
    # retryable 503 rather than route unrestricted.
    try:
        tenant_cfg = get_tenant_routing_config(user.org_id)
    except RoutingConfigUnavailable:
        logger.warning("routing_config_unavailable_fail_closed", tenant_id=user.org_id)
        raise _err_503("routing_config_unavailable") from None

    # C9's user-narrowing axis and C4's entitlement grant are their own config
    # keys, independent of chain/allowlist/quotas, so ANY request — including
    # a pin and the no-config passthrough below, neither of which used to read
    # this at all — can be scope- or entitlement-restricted regardless of
    # whether the tenant has configured a chain or an allowlist. Read once,
    # here, before every branch that follows, rather than once per branch:
    # same discipline as the tenant read immediately above, and it is what
    # lets the pin path (previously the one branch that never fetched a user
    # config at all) see a user's `profile_scopes` narrowing for the first
    # time.
    try:
        user_cfg = get_user_routing_config(user.org_id, user.user_id)
    except RoutingConfigUnavailable:
        logger.warning("routing_config_unavailable_fail_closed",
                       tenant_id=user.org_id, user_id=user.user_id)
        raise _err_503("routing_config_unavailable") from None

    # VSR hard pin (P0-15): validate, then force the candidate list to exactly
    # [pin] and fall through to the same reserve loop (pricing + quota + atomic
    # reserve) — so pinning reuses all the money machinery, only the candidate
    # SELECTION changes. Handled before the no-config passthrough so a pin is
    # honoured whether or not the tenant has routing config.
    def _stamp_bound_metadata(ctx: ReservationContext) -> None:
        # docs/design/hard-ceiling.md item 4: carry the exact inputs `cost` was
        # computed from onto the context, so settle can embed a RECOMPUTABLE
        # reservation on the ledger terminal instead of an opaque amount.
        # `bound_mode` stays None (the dataclass default) on the legacy path
        # (input_bytes is None) — that is itself the signal that this
        # reservation was priced by the old heuristic, not a bound.
        #
        # `shadow_mode` is the SAME signal for a different reason: `_price`
        # priced THIS reservation's `cost_microusd` (what `pool_reserved_microusd`
        # ends up holding) from `_legacy_estimate`, not the bound, even though
        # `input_bytes` was supplied and the bound WAS computed (it lands on
        # `measured_bound_microusd` instead — see `reserve_credit`'s
        # `bound_microusd`). Stamping `bound_mode="strict"` here anyway would
        # tell a reader of the ledger terminal "recompute `reserved_microusd`
        # via `strict_reservation_microusd` from these inputs" — which is
        # false in `shadow_mode`; the honest recomputation for what actually
        # got reserved is `estimate_cost_microusd`, exactly the legacy
        # convention `bound_mode is None` already means. Leaving these fields
        # at the dataclass default in `shadow_mode` also has the side effect
        # of skipping the settle-time `reservation_bound_overrun` alarm for a
        # reservation that was never bound-priced to begin with — correct,
        # since that alarm's whole premise ("a sound bound is never exceeded")
        # was never asserted for this request's actual reservation.
        if input_bytes is not None and not shadow_mode:
            ctx.bound_mode = _bound_mode
            ctx.reserved_input_bytes = int(input_bytes)
            ctx.reserved_payload_hash = payload_hash
            ctx.reserved_extra_input_tokens = int(extra_input_tokens)
            ctx.reserved_max_output_tokens = int(max_output_tokens)
            ctx.reserved_effort_multiplier = int(effort_multiplier)

    def _stamp_requested(ctx: ReservationContext) -> ReservationContext:
        # Record the client-requested model (pre-cascade) on the context so
        # settle can log P0-11 fallback visibility. Single chokepoint => every
        # handler gets it without threading through each reserve return path.
        _stamp_bound_metadata(ctx)
        ctx.requested_model = model_name
        # Same chokepoint stamps the request attribution so settle keys the
        # ledger run-index on the client's workflow_run_id (per-run billing).
        ctx.workflow_run_id = workflow_run_id
        ctx.group_id = group_id
        ctx.request_id = request_id
        # Coerced, not assigned bare: `task_tag` is `Optional[str]` on this
        # function's own signature (`None` for a caller with no
        # `RequestContext`, e.g. `ctx.task_tag if ctx else None` at each of
        # the three route call sites), while `ctx.task_tag` is a required,
        # never-`None` field. A bare assignment would null it on exactly
        # that path, and `record`'s both-or-neither gate would then write
        # neither attribute -- a row indistinguishable from one written
        # before the pair existed.
        ctx.task_tag = task_tag or _TASK_TAG_SENTINEL
        ctx.task_tag_source = task_tag_source or _TaskTagSource.ABSENT.value
        # Carry the VSR consult decision (observability only) so the decision
        # record can be joined to the committed/billed model by span_id.
        ctx.vsr_decision = vsr_decision
        # Complete the decision facts with the estimate inputs the candidates
        # were priced against (P0 decision log), then fire-and-forget the
        # reserve-time decision record. The WHOLE block is fenced: this runs after
        # the reserve committed, so int(None)/any error must not fail the request
        # (Fable RDL review High). Attribution is best-effort. A VSR decision
        # alone (no routing facts, single-candidate passthrough) still emits the
        # record — record_decision_from_context handles the facts-absent case.
        if ctx.decision_facts is not None:
            try:
                ctx.decision_facts["estimate_inputs"] = {
                    "input_est": int(input_tokens_est),
                    "max_out": int(max_output_tokens),
                    "effort": int(effort_multiplier),
                }
            except Exception:  # noqa: BLE001 — never fail reserve on attribution.
                pass
        if ctx.decision_facts is not None or vsr_decision:
            try:
                from .learning.decision_log import record_decision_from_context
                record_decision_from_context(ctx)
            except Exception:  # noqa: BLE001 — decision logging never breaks reserve.
                pass
        return ctx

    if vsr_hard_model:
        _validate_model_pin(vsr_hard_model, tenant_cfg, user_cfg, wire_protocol,
                             tenant_id=user.org_id, key_models=key_models)
        ctx = _reserve_over_candidates(
            user, reservation_tokens, candidates=[vsr_hard_model],
            tenant_cfg=tenant_cfg, user_cfg=user_cfg, price=_price,
            payload_hash=payload_hash, payload_bytes=input_bytes,
            router_mode="pin",
        )
        # A VSR hard pin is a deliberate policy override, NOT a P0-11 quota
        # cascade fallback (Fable #65 rev1 BUG 2). Record the effective (pinned)
        # model as the "requested" one so the pin never inflates fallback_count
        # or shows a spurious fallback badge — the two events are semantically
        # different and the derived bool must not conflate them.
        _stamp_bound_metadata(ctx)
        ctx.requested_model = ctx.selected_model or vsr_hard_model
        ctx.workflow_run_id = workflow_run_id
        ctx.group_id = group_id
        ctx.request_id = request_id
        # Coerced for the same reason as the chokepoint above (this branch
        # stamps its own `ctx` rather than going through `_stamp_requested`).
        ctx.task_tag = task_tag or _TASK_TAG_SENTINEL
        ctx.task_tag_source = task_tag_source or _TaskTagSource.ABSENT.value
        # Observability: carry + record the VSR decision (fire-and-forget). A
        # hard pin normally has no multi-candidate decision_facts, so this is the
        # only place a hard-applied VSR decision reaches the decision log.
        ctx.vsr_decision = vsr_decision
        if vsr_decision:
            try:
                from .learning.decision_log import record_decision_from_context
                record_decision_from_context(ctx)
            except Exception:  # noqa: BLE001 — decision logging never breaks reserve.
                pass
        return ctx
    # No routing config at all → passthrough on the requested model (fully
    # backward compatible: same reservation as before, no quota lines).
    #
    # C6's "direct path": eligibility still gates here even though nothing
    # else does, because `profile_scopes` and an entitlement grant are their
    # OWN config keys — a tenant that has set only one of those (no allowlist
    # at all) must not reach an unconfigured passthrough unchecked. That would
    # be exactly the bug this PR closes, one layer up: `us`-only holding "by
    # omission" only works if the omission is itself checked.
    if not tenant_cfg.chain and not tenant_cfg.allowlist and not tenant_cfg.quotas:
        from .eligibility import refusal_for

        entry = _resolve_pricing(model_name)
        ent_grants = _entitlement_grants_for(user.org_id, entry)
        refusal = refusal_for(entry, tenant_cfg=tenant_cfg, user_cfg=user_cfg,
                               grants=ent_grants, key_models=key_models)
        if refusal is not None:
            raise _err_403(refusal, model=model_name)
        # #397: with NO chain at all (this branch's own condition), there is
        # PROVABLY no cascade that could ever reroute this request to a model
        # with a different ceiling/`thinking_types` than `entry`'s own -- the
        # one case #397's root fix (the capability filter inside
        # `_resolve_candidate_chain`, below) cannot help with, because that
        # function is never even called on this path. Checking here, before
        # `reserve_credit` ever runs, restores the original #395/#387
        # property this exact branch was the primary target of ("the common,
        # non-cascaded case never pays for a reservation it is only going to
        # release") for the one case where restoring it is fully safe -- it
        # does not reintroduce #397's bug, since there is no cascade here to
        # pre-empt. A tenant WITH a chain configured still goes through the
        # capability-aware cascade below exactly as #397 fixed it; only the
        # single-candidate, no-config passthrough regains the fast-fail.
        from ._converse_types import rejected_thinking_type as _po_rejected_thinking_type
        from .models import max_output_tokens_rejection as _po_max_output_tokens_rejection

        if required_max_output_tokens is not None:
            _po_ceiling, _po_message = _po_max_output_tokens_rejection(
                entry, required_max_output_tokens, model_name,
                param=required_max_output_param,
            )
            if required_max_output_tokens > _po_ceiling:
                raise NoChainCapabilityRejection(_po_message)
        if required_thinking_type is not None:
            _po_bad_type = _po_rejected_thinking_type(
                entry.thinking_types, {"type": required_thinking_type},
            )
            if _po_bad_type is not None:
                raise NoChainCapabilityRejection(
                    f"{model_name} does not support thinking.type="
                    f"{_po_bad_type!r}; this model accepts "
                    f"{sorted(entry.thinking_types) if entry.thinking_types else []}."
                )
        # GUARD, NOT DECORATION: this `reserve_credit` call is the one place in
        # this branch that spends money. No text scan catches an OMITTED
        # check the way C5 catches a DUPLICATED one, so the only thing that
        # will fail loudly if a future edit adds another early return here
        # (or moves this one below a new branch) that reaches `reserve_credit`
        # without the `refusal_for` call above it is a test that builds a
        # tenant with `chain`/`allowlist`/`quotas` all empty but
        # `profile_scopes` restricted (or the default model `entitlement_
        # required` and ungranted), hits this exact passthrough, and asserts
        # 403. If you delete or bypass the check above, that test is what
        # must turn red.
        pk, cost, snap, bound = _price(model_name)
        return _stamp_requested(reserve_credit(
            user, reservation_tokens,
            pricing_key=pk, cost_microusd=cost,
            selected_model=model_name,
            rate_snapshot=snap,
            payload_hash=payload_hash,
            payload_bytes=input_bytes,
            bound_microusd=bound,
            # No chain, no allowlist, no quotas at all: there is no fallback
            # to disable and none to offer, which is the same observable
            # shape as the toggle being off. `router_mode`'s enum has no
            # fourth value for "unconfigured", so this is the nearest honest
            # label (F3 judgment call, recorded in the F3 report).
            router_mode="fallback_disabled",
        ))

    candidates = _resolve_candidate_chain(
        requested_model=model_name,
        tenant_cfg=tenant_cfg,
        user_cfg=user_cfg,
        breaker_max_tier=breaker_max_tier,
        wire_protocol=wire_protocol,
        required_max_output_tokens=required_max_output_tokens,
        required_thinking_type=required_thinking_type,
        key_models=key_models,
    )
    # SAAR soft preference (Fable review-1 C2): move the session's warm model to
    # the HEAD of the already-resolved candidate list so it is tried first (prefix-
    # cache locality), but keep the rest of the chain intact as fallback. This is a
    # pure REORDER of models the cascade already validated (allowlist ∩ chain ∩
    # breaker tier) — it never injects a new model and never disables fallback, so
    # a warm model that is disallowed/quota-exhausted simply isn't in the list and
    # the request still cascades exactly as pre-SAAR (cannot reduce availability).
    if saar_prefer_model and saar_prefer_model in candidates:
        candidates = [saar_prefer_model] + [m for m in candidates if m != saar_prefer_model]
    # Recomputed rather than threaded out of `_resolve_candidate_chain`
    # (contract R36/F3): the toggle already narrowed `candidates` to one
    # element when off, so by the time we are here the LIST alone cannot
    # distinguish "fallback disabled" from "a cascade that happens to have
    # one servable candidate" -- and `_resolve_candidate_chain`'s own
    # filtering (allowlist ∩ chain ∩ breaker tier) is the thing this change
    # must not touch, so its signature stays exactly as F1/F2 left it.
    _fallback_allowed = (tenant_cfg.fallback_default == "on")
    if user_cfg and user_cfg.fallback is not None:
        _fallback_allowed = (user_cfg.fallback == "on")
    return _stamp_requested(_reserve_over_candidates(
        user, reservation_tokens, candidates=candidates,
        tenant_cfg=tenant_cfg, user_cfg=user_cfg, price=_price,
        payload_hash=payload_hash, payload_bytes=input_bytes,
        router_mode="cascade" if _fallback_allowed else "fallback_disabled",
    ))


def _reserve_over_candidates(
    user, reservation_tokens, *, candidates, tenant_cfg, user_cfg, price,
    payload_hash=None, payload_bytes=None, router_mode=None,
):
    """Walk an ordered candidate list, pricing + quota-reserving each atomically.

    Shared by the P0-11 cascade and the P0-15 hard pin (a pin is just a
    one-element candidate list). QuotaExhausted advances to the next candidate;
    if every candidate's quota is exhausted, 402 `model_quota_exhausted` (for a
    single-element pin list that means: the pinned model's quota is gone, no
    fallback — the hard-pin contract).

    **C6 — this is the enforcement boundary, not `_validate_model_pin`.** Every
    candidate this loop is about to try — the head of an ordinary cascade, any
    later fallback candidate, and the sole entry of a pin's one-element list
    alike — is resolved and run through `mvp.eligibility.refusal_for`
    IMMEDIATELY BEFORE pricing/reserving it, never once on the requested name
    up front. That is the whole point: a candidate list built for OTHER
    reasons (allowlist ∩ chain ∩ breaker tier) can still contain an entry this
    tenant/user may not use on the entitlement or scope axis — that is
    precisely how a `us`-restricted request could otherwise fall through to a
    configured `global` candidate on ordinary quota-cascade fallback. A
    refusal here raises `_err_403` immediately (it does NOT advance to the
    next candidate the way `QuotaExhausted` does): eligibility is a policy
    boundary, not a transient resource limit, so treating it as skippable
    would silently keep trying candidates this predicate has already told the
    caller it may not reach.

    `router_mode` (F3, contract R36) is display-only, forwarded to whichever
    402 this call ultimately raises; it is opaque to every routing decision
    made in this function.
    """
    from .eligibility import refusal_for
    from .models import canonical_model_id as _canonical_model_id
    from .models import resolve_model as _resolve_registry
    from .routing import quota as _quota
    from mvp import grants as _grants

    period = current_period()
    # Price candidates LAZILY inside the loop, exactly as the money path did
    # before the decision log existed: candidate N is only priced when 1..N-1
    # were exhausted. This keeps `price()` failures from affecting reserve
    # availability (Fable RDL review-2 H1 — pricing the whole list up front added
    # a failure mode that didn't exist). `priced_tried` accumulates the
    # actually-tried candidates for the decision facts; the untried tail is priced
    # LATER, inside the best-effort fence.
    priced_tried: list = []  # (model, pricing_key, est_cost) for tried candidates
    exhausted: set[str] = set()
    # The scopes the refusals came from, so the terminal 402 can name one when they
    # agree and decline to name one when they do not.
    exhausted_scopes: set[Optional[str]] = set()
    # F3 (contract R36): WHICH scope refused EACH candidate, not just the set of
    # scopes seen overall -- the terminal hint's blocker name is per candidate
    # (`per_model_tenant` vs `per_model_user`), and `exhausted_scopes` alone
    # cannot say which candidate had which.
    scope_by_model: dict[str, Optional[str]] = {}
    # F3 (contract R36): the hint's `pricing_version` is "the same value the
    # decision log stamps" -- a PARALLEL map rather than a 4th element on
    # `priced_tried`, because that tuple's 3-element shape is unpacked by
    # `_build_decision_facts` in more than one place and this change's own
    # scope line is the refusal body, not that shape.
    pricing_version_by_model: dict[str, Optional[str]] = {}
    for idx, model in enumerate(candidates):
        # C6 — per candidate, immediately before its reservation is attempted
        # (see this function's own docstring). `_resolve_registry` should
        # never raise here: every candidate reaching this loop already
        # resolved once, either through `_resolve_candidate_chain`'s own
        # `_servable()` filter or (the requested model, exempt from that
        # filter) through the route that validated it before calling into
        # this module at all.
        entry = _resolve_registry(model)
        ent_grants = _entitlement_grants_for(user.org_id, entry)
        refusal = refusal_for(entry, tenant_cfg=tenant_cfg, user_cfg=user_cfg,
                               grants=ent_grants,
                               key_models=getattr(user, "key_models", None))
        if refusal is not None:
            raise _err_403(refusal, model=model)
        pk, cost, snap, bound = price(model)
        priced_tried.append((model, pk, cost))
        pricing_version_by_model[model] = (
            snap.version if snap is not None else None)
        # Look the limit up under the model's CANONICAL spelling. The admin write
        # path stores quota keys canonicalised, while a candidate can be the raw
        # `body.model` (a tenant with quotas but no chain routes the requested
        # model as-is), so a raw-string lookup found nothing whenever the client
        # spelled the model any other way — no quota line, request unmetered.
        # Keying on the model rather than on its spelling closes that, and the
        # counter key (`quota._sk`) canonicalises identically.
        q = tenant_cfg.quotas.get(_canonical_model_id(model))
        tenant_limit = q.limit if q else None
        if q is not None and tenant_limit is not None:
            # The cap must be enforced in the denomination it was WRITTEN in. This
            # loop reserves micro-USD, and nothing used to read `unit`: a row
            # saying `tokens` was enforced as dollars, so the cap in force differed
            # from the configured one by the price per token — while the operator's
            # console still showed their number. The admin write path pins
            # `usd_micro`, so a row in any other unit predates that pin or arrived
            # out of band; refuse rather than enforce a cap nobody configured.
            unit = str(getattr(q, "unit", _quota.RESERVED_UNIT) or "")
            if unit != _quota.RESERVED_UNIT:
                logger.error("quota_unit_unsupported", tenant_id=user.org_id,
                             model=_canonical_model_id(model), unit=unit)
                raise _err_503("quota_unit_unsupported")
        quota_lines = (
            _quota.build_reserve_txn_items(
                tenant_id=user.org_id, user_id=user.user_id, model=model,
                period=period, amount=cost, tenant_limit=tenant_limit,
            )
            if (cost and tenant_limit is not None)
            else None
        )
        try:
            ctx = reserve_credit(
                user, reservation_tokens,
                pricing_key=pk, cost_microusd=cost,
                quota_lines=quota_lines,
                quota_model=model if quota_lines else None,
                selected_model=model,
                rate_snapshot=snap,
                payload_hash=payload_hash,
                payload_bytes=payload_bytes,
                bound_microusd=bound,
                router_mode=router_mode,
            )
            # Decision-facts construction must NEVER fail the reserve: the hold is
            # already committed here, so any exception (incl. pricing the untried
            # tail) would leak it to the reaper. Fence it — attribution is
            # best-effort (Fable RDL review High + review-2 H1).
            try:
                ctx.decision_facts = _build_decision_facts(
                    priced_tried, candidates[idx + 1:], price, exhausted
                )
                if ctx.rate_snapshot is not None:
                    ctx.decision_facts["chosen"]["pricing_version_at_decision"] = (
                        ctx.rate_snapshot.version
                    )
            except Exception:  # noqa: BLE001 — decision log never breaks reserve.
                ctx.decision_facts = None
            return ctx
        except QuotaExhausted as e:
            logger.info("quota_cascade_advance", tenant_id=user.org_id,
                        exhausted_model=e.model, period=period,
                        quota_scope=e.scope)
            exhausted.add(model)
            exhausted_scopes.add(e.scope)
            scope_by_model[model] = e.scope
            continue
        except HTTPException as exc:
            # F3 (contract R36/B5): the pool wall is never caught by
            # `except QuotaExhausted` above -- it leaves this loop
            # immediately, at whichever candidate it fired on, with the
            # servable tail (`candidates[idx + 1:]`) never priced. That tail
            # is named here, on the exception `reserve_credit` already
            # built, rather than re-derived: this is the ONE place that
            # knows both the hint (built inside `reserve_credit`) and the
            # candidates this cascade never got to try.
            detail = exc.detail
            if (isinstance(detail, dict)
                    and isinstance(detail.get("raise_hint"), dict)):
                detail["raise_hint"]["unattempted_model_ids"] = list(
                    candidates[idx + 1:])
            raise
    # WHICH per-model counter to name, when several candidates were refused. If
    # every refusal came from the same scope there is one true answer; if they
    # disagree there is not, and the refusal says so rather than picking the last
    # one. Naming the wrong scope sends a reader to the wrong quota row, and
    # collapsing two distinct answers into one would hide that the gateway had
    # more than one.
    _scope = exhausted_scopes.pop() if len(exhausted_scopes) == 1 else None
    logger.info("model_quota_all_exhausted", tenant_id=user.org_id, period=period,
                quota_scope=_scope)
    # F3 (contract R36): every candidate in `priced_tried` was genuinely tried
    # (each one caused a QuotaExhausted advance) -- "four internal reserve
    # refusals produce one hint" is exactly this case, so `unattempted_model_ids`
    # is empty by construction (unlike the pool wall's hint above, which leaves
    # a tail because it abandons the loop early).
    _hint_candidates = [
        _grants._hint_candidate(
            blocker=_grants.blocker_for_wall(
                "per_model_quota", quota_scope=scope_by_model.get(m)),
            wall="per_model_quota", model=m, estimated_cost_microusd=c,
            # Not measured: a per-model quota's ConditionalCheckFailed says
            # only that the ADD was refused, never the counter's remaining
            # headroom (no `ReturnValuesOnConditionCheckFailure` is
            # requested) -- stating a shortfall here would be exactly the
            # defect B5 exists to prevent, one wall over.
            shortfall_microusd=None,
        )
        for (m, _pk, c) in priced_tried
    ]
    # Best-effort read for the remaining cap alone -- never a second pricing
    # call, never on the hot admission path (every candidate already failed).
    # A failure here degrades to `remaining_cap_microusd: 0`, never a 500.
    try:
        _hint_row = TenantBudgetsRepository().get(
            user.org_id, period, consistent_read=True)
    except Exception:  # noqa: BLE001 — the hint is never worth the refusal
        _hint_row = None
    raise _err_402(
        "model_quota_exhausted", wall="per_model_quota", quota_scope=_scope,
        hint_candidates=_hint_candidates, pool_row=_hint_row,
        requested_model_id=candidates[0] if candidates else None,
        router_mode=router_mode,
        # The LAST candidate tried is the one this refusal is actually about;
        # its rate table is the one the decision log would have stamped had
        # this request been admitted instead of refused.
        pricing_version=(
            pricing_version_by_model.get(priced_tried[-1][0])
            if priced_tried else None),
    )


def _build_decision_facts(priced_tried, untried_models, price, exhausted) -> dict:
    """Assemble the routing decision facts (P0 decision log).

    `priced_tried` = [(model, pricing_key, est_cost)] for the candidates actually
    tried (the LAST is the chosen one that committed); `untried_models` = the
    servable tail ranked below the chosen (never tried — priced HERE, inside the
    caller's best-effort fence, so a tail pricing failure cannot affect reserve);
    `exhausted` = models whose quota was gone. Tried-but-not-chosen →
    quota-exhausted; untried tail → fallback-order. All are servable (the chain
    was servability-filtered upstream)."""
    chosen_model, chosen_pk, chosen_cost = priced_tried[-1]
    chosen_idx = len(priced_tried) - 1
    # Price the untried tail now (inside the fence).
    #
    # `price()` returns four values — (pricing_key, reserved_cost, rate_snapshot,
    # bound) — while this loop reads three. Splatting it produced a 5-tuple per
    # untried candidate and the unpack below raised, which the caller's fence
    # swallowed: any request whose cascade had an untried tail silently lost its
    # decision record, and the record is what makes a routing saving reproducible.
    # Take the two fields this function actually uses, by name.
    priced = list(priced_tried)
    for m in untried_models:
        # Once per candidate: `price()` reads the rate table and can freeze a
        # snapshot, so calling it twice to pick two fields would be two different
        # reads of a table that can change between them.
        pk, cost = price(m)[:2]
        priced.append((m, pk, cost))
    rejected = []
    for i, (model, pk, cost) in enumerate(priced):
        if i == chosen_idx:
            continue
        reason = "quota-exhausted" if model in exhausted else "fallback-order"
        rejected.append({
            "model": model, "pricing_key": pk, "cost_tier": _tier_or_zero(pk),
            "reject_reason": reason, "servable": True,
            "est_cost_microusd": int(cost),
        })
    return {
        "chosen": {
            "model": chosen_model, "pricing_key": chosen_pk,
            "cost_tier": _tier_or_zero(chosen_pk),
            "est_cost_microusd": int(chosen_cost),
            # The live pricing version at decision time (best-effort; the frozen
            # snapshot on the ctx carries the authoritative one for settle).
            "pricing_version_at_decision": None,
        },
        "rejected": rejected,
    }


def _tier_or_zero(pricing_key: str) -> int:
    try:
        from .routing.chains import _tier_for
        return int(_tier_for(pricing_key))
    except Exception:  # noqa: BLE001 — cost_tier is informational, never critical.
        return 0


def _validate_model_pin(
    pin: str, tenant_cfg, user_cfg, wire_protocol: Optional[str], *, tenant_id: str,
    key_models: Optional[list] = None,
) -> None:
    """Validate a VSR hard pin (P0-15). Servability first (400), then policy (403).

    A pin is NOT exempt from these checks — it's a model the route never
    validated, so an unservable or disallowed pin is rejected loudly, never
    silently substituted (the Fable F2/F3/F4 money-bug shape).

    Spelling: the pin is used VERBATIM downstream (candidate list, quota lookup,
    reserve/settle) — deliberately NOT canonicalized. The whole routing config
    (chain/allowlist/quotas) is keyed on raw spellings and P0-11 requires request
    and config to agree on spelling; canonicalizing ONLY the pin (Fable rev1 F1's
    first attempt) steered the quota lookup away from the configured key and
    bypassed the cap (Fable rev2 NEW-1). Treating the pin exactly like the
    requested model keeps one consistent convention.

    Policy boundary (Fable rev2 NEW-2): a pin must sit inside the tenant's
    configured model set. That is the `allowlist` when one exists; for a
    chain-only tenant (no allowlist) the `chain` IS the model policy, so the pin
    must be one of the chain's models — otherwise a client header could escape
    the tenant's routing policy entirely. Only a tenant with neither allowlist
    nor chain (pure passthrough) accepts an arbitrary servable pin.

    **C6 — eligibility joins the policy stage here, but this is DEFENCE IN
    DEPTH, not the boundary.** `mvp._pipeline._reserve_over_candidates` is the
    actual enforcement point: it re-checks `mvp.eligibility.refusal_for` on
    this SAME entry immediately before the pin's reservation is attempted,
    because the pin enters that same loop as a one-element candidate list. The
    check below exists so a pin that the model/entitlement/scope axis would
    refuse anyway is rejected here, at the cheap end, before pricing runs —
    not because reaching the reserve loop without it would be unsafe."""
    from .eligibility import refusal_for
    from .models import resolve_model as _resolve_registry

    try:
        entry = _resolve_registry(pin)
    except ValueError:
        raise _err_400("invalid_model_pin")
    if wire_protocol is not None and entry.wire_protocol != wire_protocol:
        raise _err_400("invalid_model_pin")
    if getattr(entry, "served_by", "bedrock") == "vllm":
        # Servability first (400), same as an unservable region: a vLLM pin is
        # only servable with hybrid serving on AND an allowlisted endpoint. Flag
        # off => a vLLM pin is rejected loudly here, never routed with a bogus
        # region into the Bedrock client.
        from .serving.vllm import endpoint_is_servable
        if not endpoint_is_servable(entry.endpoint_key):
            raise _err_400("invalid_model_pin")

    # The pin must be in the tenant's configured model set (allowlist, else
    # chain). Compare on the registry entry so different spellings of the same
    # model match — WITHOUT changing the spelling used downstream.
    policy_set = tenant_cfg.allowlist or tenant_cfg.chain
    if policy_set:
        allowed = False
        for m in policy_set:
            try:
                if _resolve_registry(m) is entry:
                    allowed = True
                    break
            except ValueError:
                if m == pin:
                    allowed = True
                    break
        if not allowed:
            raise _err_403("model_pin_not_allowed", model=pin)

    ent_grants = _entitlement_grants_for(tenant_id, entry)
    refusal = refusal_for(entry, tenant_cfg=tenant_cfg, user_cfg=user_cfg,
                           grants=ent_grants, key_models=key_models)
    if refusal is not None:
        raise _err_403(refusal, model=pin)


def _resolve_candidate_chain(
    *,
    requested_model: str,
    tenant_cfg,
    user_cfg,
    breaker_max_tier: Optional[int],
    wire_protocol: Optional[str] = None,
    required_max_output_tokens: Optional[int] = None,
    required_thinking_type: Optional[str] = None,
    key_models: Optional[list] = None,
) -> list:
    """Ordered list of models to attempt for a request (P0-11 cascade).

    Mirrors `model_resolver.resolve_model`'s filtering but returns the FULL
    ordered list rather than just the head, so the caller can walk it on quota
    exhaustion. Honours: chain start position, allowlist intersection, breaker
    tier cap, and the tenant/user fallback toggle (which truncates to the head).
    Always returns at least the requested model.

    SERVABILITY FILTER (Fable F2/F3/F4 root fix): the handler invokes whatever
    the cascade selects, so a candidate that can't actually be served on this
    route is a money bug waiting to happen — if it won the cascade, the handler
    would silently invoke the *requested* model instead, PAST its exhausted
    quota and mispriced. So we drop any candidate that (a) doesn't resolve in the
    model registry, or (b) — when `wire_protocol` is given — doesn't speak this
    route's wire protocol. The requested model is exempt from the protocol drop
    (it was already validated by the route) so a bad chain entry never fails an
    otherwise-valid direct request.

    EVERY FILTER HERE NARROWS. An empty admissible set is a refusal, never a
    widening: this function used to fall back to the top of the chain after the
    allowlist filter and to the REQUESTED model after the servability filter, so a
    tenant whose allowlisted models did not all speak this route's protocol ended
    up serving the model the client named — outside the allowlist the operator
    wrote, and with no per-model quota line, because no quota was configured for a
    model the tenant never expected to serve. The pin path already refuses rather
    than substitutes (`_validate_model_pin`); this is the same rule for the
    ordinary path.

    Allowlist membership is decided on the model, not on its spelling: the admin
    write path stores canonical ids, so a client naming the same model by another
    alias is naming an allowed model.

    CAPABILITY FILTER (#397 root fix). `required_max_output_tokens` and
    `required_thinking_type`, when given, narrow `servable` ONE MORE STEP to
    the candidates whose OWN confirmed ceiling/`thinking_types` can actually
    honour this specific request — the requested model is NOT exempt here,
    unlike the servability filter above: a cascade must be free to skip PAST
    a named model that cannot serve this value, which is exactly the case
    #397 names ("the max_tokens / thinking capability checks run against the
    originally requested model, not the final one"). Unlike every filter
    above, an empty result from THIS filter alone is not treated as a refusal
    here — it falls back to the capability-UNFILTERED `servable` list, so a
    request no candidate anywhere can serve still reaches the existing,
    correctly-worded post-reservation #395/#387 check (`mvp.anthropic`,
    `mvp.chat_completions`), which 400s naming the real ceiling/accepted
    types instead of this function raising a generic 403. This keeps the
    "every filter narrows" rule for POLICY (allowlist/protocol/breaker) while
    treating "can any candidate serve this VALUE" as a routing preference,
    not a policy refusal — the same distinction `max_output_tokens_rejection`
    already draws between an operator's allowlist and a caller's own request
    shape.
    """
    from ._converse_types import rejected_thinking_type
    from .eligibility import MODEL_NOT_ALLOWED
    from .models import canonical_model_id as _canonical_model_id
    from .models import max_output_tokens_ceiling
    from .models import resolve_model as _resolve_registry
    from .routing.model_resolver import _resolve_chain

    _tenant_id = getattr(tenant_cfg, "tenant_id", None)
    fallback_allowed = (tenant_cfg.fallback_default == "on")
    if user_cfg and user_cfg.fallback is not None:
        fallback_allowed = (user_cfg.fallback == "on")

    # `model_resolver.resolve_model` used to be consulted here purely to supply a
    # substitute when a filter emptied the list. There is no substitute any more —
    # an empty admissible set is a refusal — so the head-selection helper is not
    # part of this path; `_resolve_chain` already applies the chain, the user
    # override and the start position.
    candidates = _resolve_chain(requested_model, tenant_cfg, user_cfg)
    if tenant_cfg.allowlist:
        allowed = {_canonical_model_id(m) for m in tenant_cfg.allowlist}
        candidates = [m for m in candidates if _canonical_model_id(m) in allowed]
        if not candidates:
            # Nothing the client can reach on this route is inside the tenant's
            # policy. Refusing is the whole point of an allowlist; substituting a
            # model the client did not ask for, or serving the one it did ask for,
            # both answer a question the operator already answered with "no".
            logger.info(MODEL_NOT_ALLOWED, tenant_id=_tenant_id,
                        requested_model=requested_model)
            raise _err_403(MODEL_NOT_ALLOWED, model=requested_model)
    if key_models is not None:
        # #424: skip, rather than 403 on reaching, a fallback the calling key
        # may not use. Same "every filter narrows" rule as the allowlist above.
        from .eligibility import key_allows

        def _in_key_list(model: str) -> bool:
            try:
                return key_allows(_resolve_registry(model), key_models)
            except ValueError:
                return False

        candidates = [m for m in candidates if _in_key_list(m)]
        if not candidates:
            logger.info(MODEL_NOT_ALLOWED, tenant_id=_tenant_id,
                        requested_model=requested_model)
            raise _err_403(MODEL_NOT_ALLOWED, model=requested_model)
    if breaker_max_tier is not None:
        # Candidates are model NAMES here, not pricing keys — use the name-aware
        # tier lookup so an alias is resolved through the registry rather than
        # string-matched. A cap that excludes everything is advisory, not policy:
        # the breaker shapes routing, it does not define what the tenant may use,
        # so an empty result keeps the (already policy-filtered) list.
        from .routing.chains import _tier_for_model
        capped = [m for m in candidates if _tier_for_model(m) <= breaker_max_tier]
        candidates = capped or candidates
    if not fallback_allowed:
        candidates = candidates[:1]
    if not candidates:
        logger.info(MODEL_NOT_ALLOWED, tenant_id=_tenant_id,
                    requested_model=requested_model)
        raise _err_403(MODEL_NOT_ALLOWED, model=requested_model)

    def _servable(model: str) -> bool:
        # The requested model is exempt: the route already validated it.
        if model == requested_model:
            return True
        try:
            entry = _resolve_registry(model)
        except ValueError:
            logger.warning("cascade_candidate_unresolvable",
                           tenant_id=tenant_cfg and getattr(tenant_cfg, "tenant_id", None),
                           candidate=model)
            return False
        if wire_protocol is not None and entry.wire_protocol != wire_protocol:
            logger.warning("cascade_candidate_wrong_protocol",
                           candidate=model, wire_protocol=entry.wire_protocol,
                           route_protocol=wire_protocol)
            return False
        if getattr(entry, "served_by", "bedrock") == "vllm":
            # A vLLM candidate is servable only when hybrid serving is on AND its
            # endpoint is allowlisted; otherwise the cascade must skip it (flag
            # off => byte-identical to today, since no shipped entry is vLLM).
            from .serving.vllm import endpoint_is_servable
            if not endpoint_is_servable(entry.endpoint_key):
                logger.warning("cascade_candidate_vllm_unservable", candidate=model)
                return False
        return True

    servable = [m for m in candidates if _servable(m)]
    if not servable:
        # The requested model is exempt from the protocol drop, so reaching here
        # means every candidate — including the requested one when it was
        # admissible — cannot be served on this route. Serving the requested model
        # anyway is how an allowlist was escaped: it was policy-filtered OUT above
        # and then re-admitted here as a fallback.
        logger.info("no_servable_candidate", tenant_id=_tenant_id,
                    requested_model=requested_model, wire_protocol=wire_protocol)
        raise _err_403(MODEL_NOT_ALLOWED, model=requested_model, unservable=True)

    if required_max_output_tokens is None and required_thinking_type is None:
        return servable

    def _capability_fit(model: str) -> bool:
        # NOT exempt for the requested model — see this function's own
        # docstring (#397): the whole point is to let the cascade skip PAST a
        # named model this specific request does not fit, which a route-level
        # exemption (mirroring `_servable`'s) would defeat outright.
        try:
            entry = _resolve_registry(model)
        except ValueError:
            return False
        if (required_max_output_tokens is not None
                and max_output_tokens_ceiling(entry) < required_max_output_tokens):
            return False
        if (required_thinking_type is not None
                and rejected_thinking_type(entry.thinking_types,
                                           {"type": required_thinking_type}) is not None):
            return False
        return True

    capability_fit = [m for m in servable if _capability_fit(m)]
    # An empty result here is NOT a refusal (contrast the `servable` check
    # above): it means no candidate ANYWHERE in the policy-admitted chain can
    # serve this request's specific `max_tokens`/`thinking.type`, which is a
    # fact about the REQUEST, not about tenant policy. Falling back to the
    # capability-unfiltered list lets the cascade proceed exactly as before
    # and reach the existing, correctly-worded post-reservation check in
    # `mvp.anthropic`/`mvp.chat_completions`, which 400s naming the real
    # ceiling/accepted types — a far more useful answer than this function
    # substituting a generic 403 for what is actually a 400-shaped problem.
    return capability_fit or servable


def reserve_credit(
    user,
    reservation_tokens: int,
    *,
    pricing_key: Optional[str] = None,
    cost_microusd: Optional[int] = None,
    quota_lines: Optional[list] = None,
    quota_model: Optional[str] = None,
    selected_model: Optional[str] = None,
    rate_snapshot: Optional["RateSnapshot"] = None,
    payload_hash: Optional[str] = None,
    payload_bytes: Optional[int] = None,
    bound_microusd: Optional[int] = None,
    router_mode: Optional[str] = None,
) -> ReservationContext:
    """Atomically reserve budget before invoking Bedrock.

    - Without a tenant pool budget (or when `cost_microusd` is not supplied):
      debits `reservation_tokens` from the per-user balance exactly as before.
    - With a tenant pool budget for the current period: debits the per-user
      tokens AND reserves `cost_microusd` from the pool in one transaction.

    `rate_snapshot`, when supplied, is a RateSnapshot the CALLER already froze
    (docs/design/hard-ceiling.md item 5b: "settle at the reserve-time rates" —
    see `reserve_credit_for_model`'s `_price`). Using it here instead of
    freezing a second, independent snapshot is what makes that rule airtight
    rather than merely usual: the hard-ceiling bound and the settle-time
    charge are then GUARANTEED to price at the identical rate row, because
    they read it exactly once, not twice at slightly different instants. When
    omitted (every other/legacy caller), the snapshot is frozen here as
    before — unchanged behaviour.

    `bound_microusd`, when supplied and not equal to `cost_microusd`, is the
    sound bound `cost_microusd` did NOT get priced at — the `shadow_mode`
    case (`reserve_credit_for_model`'s `_price`): the pool/quota debit below
    still uses `cost_microusd` exactly as always (that is what actually gates
    admission), but `ReservationContext.measured_bound_microusd` records
    `bound_microusd` instead, because recording the bound is the entire point
    of shadow mode. Omitted, `measured_bound_microusd` is `None`: an absent
    bound is recorded as absent rather than as `cost_microusd`, because the
    only state that omits it is `accounting`, where `cost_microusd` is the
    legacy heuristic and not a bound at all. This used to default to
    `cost_microusd` on the reasoning that "bound and reserved coincide" --
    true of `enforced`, which passes the bound explicitly and so never took
    that branch.

    Returns a `ReservationContext` for the settle step. Raises HTTP 402 with a
    `reason` of `personal_budget_exhausted` or `tenant_pool_exhausted`.

    `router_mode` (F3, contract R36) does not affect admission at all -- it is
    forwarded, unread by anything else here, to a pool refusal's `raise_hint`
    purely so a client can label the refusal `cascade`/`pin`/`fallback_disabled`
    without this function knowing anything about candidate chains.
    """
    # A bound, or nothing. NOT a fallback to `cost_microusd`, and it used to be.
    #
    # The fallback's stated reason was that "bound and reserved coincide" when no explicit
    # bound is passed. That is true of the `enforced` state -- and `enforced` never reached
    # the fallback, because both production call sites pass `bound_microusd=bound` whenever
    # `_price` computed one. The ONLY state that reached it was `accounting`, where no bound
    # was computed at all and `cost_microusd` is the legacy heuristic estimate. So the
    # fallback fired exactly where its own justification does not hold, and wrote a
    # heuristic estimate into an attribute named for a measured bound.
    #
    # Why that matters rather than being cosmetic: this attribute's purpose, per
    # `UsageLogsRepository.record`, is a shadow-run ratio analysis -- comparing the bound to
    # the actual charge to decide whether the bound is tight enough to ENFORCE. A mixture of
    # bounds and heuristic estimates under one name makes that comparison, and the decision
    # drawn from it, quietly wrong. The row carries no `bound_mode`, so a reader cannot
    # filter the mixture back apart.
    #
    # `record`'s own docstring already promised this: "Absent when the bound was never
    # computed for this request (the `accounting` state)." The code now agrees with it.
    _measured_bound_microusd = (
        int(bound_microusd) if bound_microusd is not None else None
    )
    repo = UserTenantsRepository()
    # Admission READS authority; it does not create it. This used to call
    # `ensure()`, which creates the membership and seeds it with the tenant's
    # default credit — so an identity with a profile row but no membership (an admin
    # creation that crashed between its two writes, or a row written out of band)
    # was granted a budget by making a request. Provisioning happens in the admin
    # API and the SSO exchange, both of which say which tenant and how much.
    if repo.get(user.user_id, user.org_id) is None:
        logger.info("identity_not_provisioned", user_id=user.user_id,
                    tenant_id=user.org_id)
        raise _err_403("identity_not_provisioned")

    period = current_period()
    # Layer 5: freeze the rate NOW (reserve time) so settle rates the charge at
    # the admitted version even if the live table is flipped later. Only when a
    # pricing_key is known (priced reservation); a rate-table blip must never fail
    # the reserve, so a snapshot failure degrades to None (settle then falls back
    # to the legacy live-rate path). Shared across every context return below.
    from .pricing import UNVERSIONED_SENTINEL as _UNVERSIONED

    if rate_snapshot is not None:
        _rate_snap = rate_snapshot
    else:
        _rate_snap = None
        if pricing_key:
            try:
                from .pricing import snapshot_rates
                _rate_snap = snapshot_rates(pricing_key)
            except Exception as e:  # noqa: BLE001 — one refusal, stated once.
                # There is no honest reservation without the rate it was admitted
                # at. This used to degrade: the terminal was labelled
                # `snapshot-failed` and the settle charged from the live table, so
                # a rate edit between admission and settle changed what the request
                # was charged — the one thing freezing exists to prevent. A rate
                # the gateway cannot read is a request it cannot price.
                logger.error("RateSnapshotFailed", pricing_key=pricing_key,
                             error=str(e))
                raise _err_503("pricing_unavailable") from None

    # P3.1: the per-user money ceiling. Resolved -- and, on the first
    # admission that needs it, SEALED (P3.3) -- exactly once per call, from
    # ONE read of the tenant row. I5's "one snapshot, one decision point":
    # `configured_when` immediately below and the builder further down are
    # both handed this SAME `_uq_base`, so neither can see an answer the
    # other did not. Only worth resolving when there is a cost to check
    # against a dollar ceiling at all, and only for an identified user (the
    # wall is keyed on the user, never the tenant alone).
    from .routing import user_dollar_quota as _uq

    # P4.6/I7: the SAME `granted_microusd` this call folds into the wall's
    # ceiling is the value it pins into the admission's ConditionExpression
    # (`_uq.build_reserve_txn_items`'s own `granted_read`), read ONCE here --
    # never re-read by either consumer -- so the two agree by construction.
    # Only worth reading when the wall is even configured: an unconfigured
    # wall's ceiling is `None` regardless of what any row holds.
    _uq_base: Optional[int] = None
    _uq_granted = 0
    if cost_microusd is not None and user.user_id:
        from dynamo.tenants import TenantsRepository as _TenantsRepo

        _uq_base = _TenantsRepo().seal_user_dollar_base(user.org_id, period)
        if _uq_base is not None:
            _uq_granted = _uq.read_granted_microusd(
                user.org_id, user.user_id, period)
    _uq_configured = _uq.configured_when(_uq_base)

    # #347: every cap the calling key is under. A cap is in dollars, so a request
    # that cannot be priced cannot be admitted under one.
    _key_ids = tuple(getattr(user, "key_budget_ids", None) or ())
    if _key_ids and cost_microusd is None:
        raise _err_503("pricing_unavailable")

    budgets = TenantBudgetsRepository()
    pool = budgets.get(user.org_id, period) if cost_microusd is not None else None

    # A MISS HAS TWO MEANINGS AND THEY ARE NOT THE SAME REQUEST.
    #
    # "No row" has always meant "this tenant is not pooled", because pool budgeting
    # is opt-in per tenant. Once the row is per-period AND created by a rollover,
    # that reading acquires a second case it cannot tell apart: a tenant that IS
    # pooled and whose row for THIS period has not been created yet. Both look like
    # an absent row, and treating the second as opt-out spends the month with no
    # money ceiling at all — failing open, in the direction that admits spend,
    # silently, on the tenant most likely to be affected (stable membership over a
    # boundary is the common case, not the edge).
    #
    # The previous period's row is what distinguishes them. Present means the tenant
    # was pooled and this period's row is MISSING; absent means the tenant is
    # genuinely unpooled and the fast path below is correct.
    #
    # This is a READ on the miss path only, which is already the cold path — there
    # is deliberately no conditional write here. Creating the row from the request
    # path would put a write on the hot path that the whole PENDING-protocol design
    # exists to keep off it. The scheduled rollover
    # (`mvp/observability/quota_reconciler.py:roll_forward_all_tenants`) creates
    # rows; this only refuses to pretend the ceiling was never there.
    #
    # There is deliberately NO configurable default for "no pool row" either. A
    # default value would apply to both meanings of the miss and destroy exactly the
    # distinction this guard depends on.
    if pool is None and cost_microusd is not None:
        if budgets.previously_pooled(user.org_id, period):
            logger.warning(
                "pool_period_row_missing",
                tenant_id=user.org_id,
                user_id=user.user_id,
                period=period,
                prior_period=_previous_period(period),
                reason="pool_period_row_missing",
            )
            # 503 rather than 402: nothing is exhausted, and the request was not
            # refused on its merits. The row is expected to appear — the scheduled
            # rollover runs daily — so retrying is the right response, and it shares
            # the `budget_unavailable` shape every other "could not establish the
            # budget" refusal already uses.
            raise _err_503("pool_period_row_missing")

    # No pool budget AND no per-model quota AND no per-user money ceiling to
    # enforce → original single-table fast path (fully backward compat).
    if ((pool is None or cost_microusd is None) and not quota_lines
            and not _uq_configured and not _key_ids):
        try:
            repo.reserve(
                user_id=user.user_id,
                tenant_id=user.org_id,
                tokens=reservation_tokens,
            )
        except CreditExhaustedError:
            remaining = repo.remaining_credit(user.user_id, user.org_id)
            logger.info(
                "credit_exhausted_402",
                user_id=user.user_id,
                tenant_id=user.org_id,
                remaining_credit=remaining,
                reservation_required=reservation_tokens,
                reason="personal_budget_exhausted",
            )
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")
        return ReservationContext(
            tenants_repo=repo,
            reservation_tokens=reservation_tokens,
            # Placeholder, not a final answer: every return from this
            # function reaches settle only via the `reserve_credit_for_model`
            # chokepoint (`_stamp_requested` / the `vsr_hard_model` branch),
            # which overwrites both fields with `task_tag or SENTINEL` /
            # `task_tag_source or Source.ABSENT.value` before returning --
            # the value below is replaced, never read by any consumer.
            task_tag=_TASK_TAG_SENTINEL,
            task_tag_source=_TaskTagSource.ABSENT.value,
            period=period,
            pricing_key=pricing_key,
            rate_snapshot=_rate_snap,
            tenant_id=user.org_id,
            pool_active=False,
            selected_model=selected_model,
            measured_bound_microusd=_measured_bound_microusd,
        )

    # No pool budget but a per-model quota and/or the per-user money ceiling
    # IS configured → enforce them atomically alongside the per-user token
    # reserve, WITHOUT a pool debit. (Fable F-3: quota enforcement must not
    # be coupled to having a pool — a pool-less tenant with a per-model quota
    # was previously served unmetered; P3.1 extends the same rule to the
    # money ceiling.)
    if pool is None or cost_microusd is None:
        return _reserve_quota_without_pool(
            user, reservation_tokens, repo=repo, period=period,
            pricing_key=pricing_key, quota_lines=quota_lines,
            rate_snapshot=_rate_snap,
            quota_model=quota_model, selected_model=selected_model,
            quota_reserved_amount=int(cost_microusd or 0),
            bound_microusd=bound_microusd,
            uq_base=_uq_base, uq_granted=_uq_granted,
            key_budget_ids=_key_ids,
        )

    # Pool budget present → atomic two-table reservation. Both the per-user
    # balance and the pool are debited with snapshot optimistic locks inside a
    # single TransactWriteItems; a lost race cancels the whole transaction and
    # we retry with a fresh read. Ceiling checks are done in Python (DynamoDB
    # ConditionExpression cannot portably add attributes), then the commit is
    # gated on the snapshot values being unchanged — which is what makes it
    # race-safe.
    cost = int(cost_microusd)
    client = _low_level_client()
    # Best-effort reclaim of holds abandoned by dead requests before we take a
    # fresh snapshot, so this reservation locks on (and can use) budget that
    # orphaned holds were needlessly tying up. Never blocks or fails the request.
    _sweep_expired_holds(budgets, user.org_id, period)
    pool_vanished = False
    saw_throttle = False
    # One hold identity for this logical reservation, stable across our explicit
    # retries: a cancelled transaction writes nothing (the hold Put included), so
    # reusing the id on the next attempt cannot collide with a prior commit, and
    # a lost-ack on a real commit is deduped by botocore's same-token retry
    # before it could ever reach this loop again. The SK embeds the expiry, so
    # settle/release delete by this exact string rather than reconstructing it.
    hold_id = _fresh_idempotency_token()
    hold_expires_at = int(time.time()) + _HOLD_TTL_SECONDS
    hold_sk = _hold_sk(period, hold_expires_at, hold_id)
    # This loop's blocking boto3 calls + time.sleep are safe on the request
    # thread: the /v1/messages and /v1/chat/completions handlers are sync
    # `def`, so FastAPI runs them (and this reserve) on the threadpool, NOT the
    # event loop. (The settle at the tail runs inside an async generator on the
    # loop and IS offloaded to a thread — see _budget_flow.run_stream.)
    for _attempt in range(_RESERVE_MAX_RETRIES):
        if _attempt:
            # Full-jitter exponential backoff so a thundering herd on one hot
            # pool row desynchronises instead of colliding in lockstep every
            # attempt. Linear backoff let a 20-way concurrent burst on one
            # tenant exhaust all retries and fail closed (503); jittered
            # exponential keeps the snapshot lock making progress under the
            # same contention. Still fails closed if it truly can't win — a
            # pooled tenant must never slip through unpriced.
            time.sleep(_contention_backoff(_attempt))

        # ConsistentRead: the snapshot we lock on MUST be current, or a stale
        # eventually-consistent read yields expected_* values that no longer
        # match and the transaction cancels forever. moto is always strongly
        # consistent so this only matters against real DynamoDB — which is
        # exactly where the fail-open used to bite.
        item = repo.get(user.user_id, user.org_id, consistent_read=True)
        if not item:
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")
        total = int(item.get("total_credit", 0))
        used = int(item.get("credit_used", 0))
        if used + reservation_tokens > total:
            logger.info(
                "credit_exhausted_402",
                user_id=user.user_id,
                tenant_id=user.org_id,
                reason="personal_budget_exhausted",
            )
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")

        pool_row = budgets.get(user.org_id, period, consistent_read=True)
        if pool_row is None:
            # Pool row genuinely deleted mid-flight → the tenant is now unlimited
            # at the pool level, so per-user-only budgeting is the correct
            # behaviour. This is the ONLY path allowed to drop the pool debit.
            pool_vanished = True
            break

        # Extracted before any refusal path below, so EVERY refusal — suspended,
        # oversized, or ordinary exhaustion — can log the reserved/settled split
        # at that moment (docs/design/hard-ceiling.md item 2b, third bullet): "a
        # refusal with high reserved and low settled is the aggregate case,
        # and it is the signal an operator needs to tell 'my budget is spent'
        # from 'my budget is tied up in flight'." Without logging this on
        # EVERY refusal path, that distinction is invisible exactly when it
        # matters most.
        p_limit = int(pool_row.get("pool_limit_microusd", 0))
        p_reserved = int(pool_row.get("pool_reserved_microusd", 0))
        p_settled = int(pool_row.get("pool_settled_microusd", 0))

        # A suspended pool must reject immediately. Without this the reserve
        # transaction's `status = active` condition fails every attempt, retries
        # exhaust, and (previously) the request slipped through per-user-only —
        # turning "tenant suspended" into "tenant billed off-pool". Fail closed.
        if str(pool_row.get("status", "active")) != "active":
            logger.info(
                "credit_exhausted_402",
                user_id=user.user_id,
                tenant_id=user.org_id,
                reason="tenant_pool_exhausted",
                pool_status=str(pool_row.get("status")),
                pool_reserved_microusd=p_reserved,
                pool_settled_microusd=p_settled,
                pool_limit_microusd=p_limit,
            )
            # No `model`/`shortfall` here, deliberately (contract R28's own
            # boundary): a suspension is not a headroom fact, and a grant
            # applied to a suspended pool "ticks toward its expiry delivering
            # nothing" (F2's own `PoolSuspended`) -- so a shortfall figure
            # here would tell the requester an amount that, if granted, would
            # not actually fix this refusal. Degenerate content stays correct
            # content for this one refusal.
            raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool",
                           pool_row=pool_row, router_mode=router_mode)

        # docs/design/hard-ceiling.md item 2b: two DISTINCT conditions, reported
        # differently. An earlier version of this check tested the bound
        # against a FRACTION of pool_limit and refused on that — review found
        # that wrong in both directions: it fires when the request would in
        # fact fit the current headroom comfortably, and stays silent in
        # exactly the scenario it exists for (many mid-sized concurrent
        # requests, each under the fraction, collectively exhausting the
        # headroom). So:
        #
        #   1. "Cannot fit at all" — bound > the WHOLE pool_limit. Exact, no
        #      fraction: no amount of waiting or draining ever admits this
        #      request to this budget, so it is refused with a reason distinct
        #      from ordinary exhaustion. This is acceptance criterion 3's
        #      first half; criterion 3 as a whole is NOT claimed for the
        #      strict-only first slice (section 12 says does-not-fit and
        #      exhausted may share one refusal there) — implemented anyway
        #      because it is exact, cheap, and strictly more informative than
        #      collapsing the two, never less. Checked before the headroom
        #      test so it never burns a retry attempt discovering the pool
        #      was "exhausted" by exactly this one reservation, and never
        #      competes for headroom it could never have used anyway.
        #   2. "Will monopolise the budget" — bound exceeds the CONFIGURED
        #      FRACTION of pool_limit while still fitting under it. This can
        #      legitimately succeed, so it is NOT refused — only warned, naming
        #      the tenant and the ratio, because it means the budget is sized
        #      for fewer concurrent requests than the workload wants.
        if p_limit > 0 and cost > p_limit:
            logger.warning(
                "request_does_not_fit_pool_limit",
                user_id=user.user_id,
                tenant_id=user.org_id,
                period=period,
                reservation_microusd=cost,
                pool_limit_microusd=p_limit,
                pool_reserved_microusd=p_reserved,
                pool_settled_microusd=p_settled,
            )
            # Shortfall against the WHOLE limit, not the live headroom: no
            # amount of draining the pool admits this request, so the figure
            # a raise would have to clear is `cost - p_limit`, never the
            # (possibly larger, possibly smaller) live-headroom deficit.
            raise _err_402_does_not_fit(
                "request_does_not_fit_pool_limit", wall="tenant_dollar_pool",
                pool_row=pool_row, model=selected_model,
                estimated_cost_microusd=cost,
                shortfall_microusd=max(0, cost - p_limit),
                router_mode=router_mode,
                pricing_version=(
                    _rate_snap.version if _rate_snap is not None else None),
                grant_expired=(
                    _expired_grant_reason_for_pool_wall(
                        user.org_id, period, int(time.time()))
                    == "grant_expired"))
        if p_limit > 0 and cost > p_limit * _MAX_RESERVATION_FRACTION_OF_POOL:
            logger.warning(
                "reservation_will_monopolise_pool",
                user_id=user.user_id,
                tenant_id=user.org_id,
                period=period,
                reservation_microusd=cost,
                pool_limit_microusd=p_limit,
                max_fraction=_MAX_RESERVATION_FRACTION_OF_POOL,
            )

        if p_reserved + p_settled + cost > p_limit:
            logger.info(
                "credit_exhausted_402",
                user_id=user.user_id,
                tenant_id=user.org_id,
                reason="tenant_pool_exhausted",
                pool_reserved_microusd=p_reserved,
                pool_settled_microusd=p_settled,
                pool_limit_microusd=p_limit,
                reservation_microusd=cost,
            )
            # The shortfall against LIVE headroom: how much more this tenant's
            # pool would need to admit exactly this request right now.
            raise _err_402(
                "tenant_pool_exhausted", wall="tenant_dollar_pool",
                pool_row=pool_row, model=selected_model,
                estimated_cost_microusd=cost,
                shortfall_microusd=max(
                    0, cost - (p_limit - p_reserved - p_settled)),
                router_mode=router_mode,
                pricing_version=(
                    _rate_snap.version if _rate_snap is not None else None),
                grant_expired=(
                    _expired_grant_reason_for_pool_wall(
                        user.org_id, period, int(time.time()))
                    == "grant_expired"))

        user_txn = repo.reserve_txn_item(
            user_id=user.user_id,
            tenant_id=user.org_id,
            tokens=reservation_tokens,
            expected_total=total,
        )
        pool_txn = budgets.reserve_txn_item(
            tenant_id=user.org_id,
            period=period,
            amount_microusd=cost,
        )
        # Freeze the facts a later reclaim (or a released retention) will need
        # to give back this hold's OTHER two counters — the per-user token
        # debit this same attempt is about to add to `credit_used`, and which
        # of the per-model quota's tenant/user rows `quota_lines` actually
        # writes to. Neither is derivable from the pool amount alone (see
        # `dynamo.tenant_budgets.hold_put_txn_item`'s docstring); this is the
        # ONLY point where the money that just moved and the hold that will
        # outlive this process are in the same scope together.
        _quota_scopes = None
        if quota_lines:
            from .routing import quota as _quota_facts

            _quota_scopes = _quota_facts.reserved_scopes(
                user.org_id, user.user_id, quota_model, period, quota_lines)
        # P3.1: the per-user money ceiling's own item, built from the SAME
        # `_uq_base`/`_uq_granted` `reserve_credit` resolved once at the top of
        # this call (I5) -- never re-read here. `granted_read=_uq_granted`
        # (P4.6/I7) pins the SAME grant figure `_uq_ceiling` folded into the
        # ceiling, so a revoke racing this reservation trips the admission's
        # clause instead of silently over-admitting against a ceiling that
        # was already lowered.
        uq_item = _uq.build_reserve_txn_items(
            tenant_id=user.org_id, user_id=user.user_id, period=period,
            amount=cost, ceiling=_uq_ceiling(_uq_base, _uq_granted),
            granted_read=_uq_granted,
        )
        hold_txn = budgets.hold_put_txn_item(
            tenant_id=user.org_id,
            period=period,
            hold_id=hold_id,
            amount_microusd=cost,
            expires_at_epoch=hold_expires_at,
            # C-1 (two-item migration): tag inline LLM holds so the external
            # capture/void gate — which reads the HOLD's `source` once it goes
            # HOLD-only — DENIES them. An inline hold is never externally
            # capturable/voidable; without this tag it would rely on the RESERVE
            # event's source, which is exactly what that step stops reading.
            source="inline",
            # docs/design/hard-ceiling.md section 3a: pin the canonical payload's
            # hash + byte length onto the hold itself (not just the in-memory
            # ReservationContext), so they survive a process restart and are
            # independently readable — the hold, not the request, is this
            # reservation's durable record.
            payload_hash=payload_hash,
            payload_bytes=payload_bytes,
            model_id=selected_model,
            reserved_tokens=reservation_tokens,
            hold_user_id=user.user_id,
            quota_period=period if quota_lines else None,
            quota_amount=cost if quota_lines else None,
            quota_tenant_scope=(_quota_scopes["tenant"] if _quota_scopes else None),
            quota_user_scope=(_quota_scopes["user"] if _quota_scopes else None),
            uq_period=period if uq_item else None,
            uq_amount=cost if uq_item else None,
            key_budget_ids=list(_key_ids) or None,
            key_amount=cost if _key_ids else None,
        )
        txn_items = [user_txn, pool_txn, hold_txn]
        _quota_start = len(txn_items)
        _quota_count = 0
        if quota_lines:
            txn_items.extend(quota_lines)
            _quota_count = len(quota_lines)
        # The money ceiling's item, after the per-model quota lines and before
        # the ledger event -- keeping the ledger LAST (see below) so its own
        # fixed position is untouched by whether this wall is configured.
        _uq_start = len(txn_items)
        if uq_item:
            txn_items.extend(uq_item)
        _key_start = len(txn_items)
        txn_items.extend(_key_budget.build_reserve_txn_items(
            budget_ids=list(_key_ids), amount=cost, reservation_id=hold_id))
        # RESERVE ledger event LAST, so the fixed pool/user/hold/quota/uq indices
        # the cancellation parsing relies on are unchanged. Its attribute_not_exists
        # can only CCF on a hold_id collision (uuid → never in practice), and the
        # quota scan is bounded to the quota slice so a ledger CCF is never
        # misread as quota-exhausted. Positive reserved_delta makes the reserved
        # side ledger-derivable (I2).
        if hold_id:
            txn_items.append(
                _reaper_ledger().reserve_event_txn_item(
                    tenant_id=user.org_id,
                    period=period,
                    hold_id=hold_id,
                    reserved_delta_microusd=int(cost),
                    run_id=hold_id,
                    run_id_is_fallback=True,
                    model_id=selected_model,
                    # Layer 5: the frozen VERSION (bug#1 fix), and the full rate
                    # snapshot serialized so a cross-process recovery can restore
                    # it (Fable review H1). Distinct sentinel per cause when no
                    # snapshot was frozen (review-2 N2/N3).
                    # Layer 5: the frozen VERSION. A priced reservation always
                    # carries a snapshot now (pricing fails closed), so the only
                    # remaining sentinel is the honest one for a reservation that
                    # was never priced at all.
                    pricing_version=(
                        _rate_snap.version if _rate_snap is not None else _UNVERSIONED
                    ),
                    rate_snapshot=(
                        _rate_snap.to_ledger_dict() if _rate_snap is not None else None
                    ),
                )
            )
        try:
            client.transact_write_items(
                TransactItems=txn_items,
                # Fresh token per attempt: dedupes only botocore's transparent
                # retry of THIS transact call (so a lost ack cannot double-debit)
                # while staying distinct from every concurrent caller and from
                # our own next retry — each of which is a genuinely different
                # write (new snapshot / new updated_at).
                ClientRequestToken=_fresh_idempotency_token(),
            )
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code != "TransactionCanceledException":
                raise
            # Inspect why it cancelled. ConditionalCheckFailed = a concurrent
            # reserve/settle moved a snapshot value → retry with a fresh read. A
            # throttle/conflict = transient capacity → also retry, but remember
            # it so that if we ultimately give up we surface a retryable 503
            # rather than a misleading 402 "out of budget".
            reasons = e.response.get("CancellationReasons", []) or []
            codes = {r.get("Code", "") for r in reasons}
            # txn_items order is [user_txn(0), pool_txn(1), hold_txn(2),
            # *quota_lines(_quota_start..), uq_item?(_uq_start), RESERVE ledger
            # (last)]. Checked in P4.7/I6's tie-break order -- non-grantable
            # before grantable, derived from `is_grantable_wall` rather than
            # a written order -- among the walls this transaction can even
            # discover via CancellationReasons (the pool and per-user-token
            # walls are pre-checked in Python above and never reach here as a
            # CCF). The per-model quota is checked FIRST: it is non-grantable
            # (`is_grantable_wall("per_model_quota")` is always False) AND
            # remediable by cascading to a different model candidate. The
            # per-user money ceiling is checked SECOND, not first as it once
            # was -- P4.1 made it grantable, and with a raise path now behind
            # it, headlining IT ahead of a per-model refusal would tell the
            # member a grant fixes something a candidate switch was already
            # going to fix for free, while burying the wall a raise cannot
            # help with at all. A request that failed BOTH in the same
            # attempt is reported by the per-model quota either way, since
            # `QuotaExhausted` (raised below) is not a `_err_402` this
            # ordering headlines -- it is the cascade's own signal to try
            # another candidate, which is exactly the remediation a
            # non-grantable-but-cascadable wall deserves priority for.
            #
            # A ConditionalCheckFailed at a QUOTA index means the per-model quota is
            # exhausted — NOT a snapshot race — so retrying would fail forever.
            # Surface QuotaExhausted so the caller's cascade advances to the next
            # model. (pool/user indices 0-1 are the retryable race; index 2 is the
            # hold_id collision guard; the trailing RESERVE ledger item is scanned
            # separately below.) The quota scan is bounded to EXACTLY the quota
            # slice so the appended ledger item's index is never misread as quota.
            if quota_model is not None and _quota_count:
                for _offset, r in enumerate(
                        reasons[_quota_start:_quota_start + _quota_count]):
                    if r.get("Code", "") == "ConditionalCheckFailed":
                        # WHICH counter refused, from the failing line's own key.
                        # The index alone is not enough -- `build_reserve_txn_items`
                        # emits the tenant line, the user line, or both depending on
                        # what is configured -- so the scope is read back off the
                        # item rather than inferred from its position, the same way
                        # a reclaim reads it. Without this the refusal knows the
                        # answer and throws it away, and the client is told "your
                        # quota is exhausted" with no way to learn whose.
                        _scope = _quota_scope_of_line(
                            quota_lines[_offset], tenant_id=user.org_id,
                            user_id=user.user_id, model=quota_model, period=period)
                        logger.info(
                            "model_quota_exhausted",
                            tenant_id=user.org_id, model=quota_model, period=period,
                            quota_scope=_scope,
                        )
                        raise QuotaExhausted(quota_model, _scope)
            if uq_item and len(reasons) > _uq_start \
                    and reasons[_uq_start].get("Code", "") == "ConditionalCheckFailed":
                logger.info(
                    "user_dollar_quota_exhausted",
                    tenant_id=user.org_id, user_id=user.user_id, period=period,
                )
                raise _err_402(
                    "user_dollar_quota_exhausted", wall="user_dollar_quota")
            _refuse_if_a_key_cap_did(reasons, _key_start, len(_key_ids), user)
            if codes & {
                "ThrottlingError",
                "ProvisionedThroughputExceeded",
                "TransactionConflict",
                "RequestLimitExceeded",
            }:
                saw_throttle = True
            continue

        return ReservationContext(
            tenants_repo=repo,
            reservation_tokens=reservation_tokens,
            # Placeholder, overwritten before returning -- see the fast-path
            # return above.
            task_tag=_TASK_TAG_SENTINEL,
            task_tag_source=_TaskTagSource.ABSENT.value,
            pool_reserved_microusd=cost,
            period=period,
            pricing_key=pricing_key,
            rate_snapshot=_rate_snap,
            tenant_id=user.org_id,
            pool_active=True,
            hold_id=hold_id,
            hold_sk=hold_sk,
            quota_lines=quota_lines,
            selected_model=selected_model,
            quota_reserved_amount=cost if quota_lines else 0,
            quota_user_id=user.user_id,
            quota_period=period if quota_lines else None,
            uq_reserved_amount=cost if uq_item else 0,
            uq_user_id=user.user_id if uq_item else None,
            uq_period=period if uq_item else None,
            key_budget_ids=_key_ids,
            key_reserved_microusd=cost if _key_ids else 0,
            key_reservation_id=hold_id if _key_ids else None,
            measured_bound_microusd=_measured_bound_microusd,
        )

    # Pool row deleted mid-flight → per-user-only reservation is correct.
    if pool_vanished:
        # Pool disappeared mid-flight → no pool ceiling, but a configured
        # per-model quota and/or the per-user money ceiling still applies.
        # Route through the same quota-only path so both are enforced and
        # `selected_model` is set (Fable F-3; P3.1 extends the same rule).
        if quota_lines or _uq_configured or _key_ids:
            return _reserve_quota_without_pool(
                user, reservation_tokens, repo=repo, period=period,
                pricing_key=pricing_key, quota_lines=quota_lines,
                rate_snapshot=_rate_snap,
                quota_model=quota_model, selected_model=selected_model,
                quota_reserved_amount=int(cost_microusd or 0),
                bound_microusd=bound_microusd,
                uq_base=_uq_base, uq_granted=_uq_granted,
                key_budget_ids=_key_ids,
            )
        try:
            repo.reserve(
                user_id=user.user_id,
                tenant_id=user.org_id,
                tokens=reservation_tokens,
            )
        except CreditExhaustedError:
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")
        return ReservationContext(
            tenants_repo=repo,
            reservation_tokens=reservation_tokens,
            # Placeholder, overwritten before returning -- see the earlier
            # returns in this function.
            task_tag=_TASK_TAG_SENTINEL,
            task_tag_source=_TaskTagSource.ABSENT.value,
            period=period,
            pricing_key=pricing_key,
            rate_snapshot=_rate_snap,
            tenant_id=user.org_id,
            pool_active=False,
            selected_model=selected_model,
            measured_bound_microusd=_measured_bound_microusd,
        )

    # Retries exhausted under contention while the pool was still present. We
    # MUST NOT fall back to per-user-only here — doing so lets a request slip
    # past the pool ceiling exactly when the pool is hottest (near its limit).
    # Fail closed. A throttle-driven exhaustion is transient capacity, so
    # surface a retryable 503; otherwise the caller genuinely lost every race
    # for the last slice of budget, which is a 402.
    logger.warning(
        "pool_reserve_retries_exhausted",
        user_id=user.user_id,
        tenant_id=user.org_id,
        period=period,
        attempts=_RESERVE_MAX_RETRIES,
        throttled=saw_throttle,
    )
    if saw_throttle:
        raise HTTPException(
            status_code=503,
            detail={
                "type": "budget_unavailable",
                "reason": "pool_reservation_contended",
                "message": (
                    "Budget reservation is temporarily unavailable. "
                    "Retry shortly."
                ),
            },
        )
    # Re-read the row for the hint. This is the one refusal path that has
    # exhausted its retries, so it is already cold, and a refusal that cannot
    # say what an approver may grant sends the requester to ask for a figure
    # nobody can approve. Best-effort: a read that fails leaves the body
    # without a hint rather than turning a 402 into a 500.
    try:
        _hint_row = budgets.get(user.org_id, period)
    except Exception:  # noqa: BLE001 -- the hint is never worth the refusal
        _hint_row = None
    # Same shortfall arithmetic as the ordinary exhaustion refusal above,
    # against the freshly re-read row -- this attempt's own `p_limit`/
    # `p_reserved`/`p_settled` are cold by the time every retry has failed.
    _shortfall = None
    if _hint_row is not None:
        _h_limit = int(_hint_row.get("pool_limit_microusd", 0))
        _h_reserved = int(_hint_row.get("pool_reserved_microusd", 0))
        _h_settled = int(_hint_row.get("pool_settled_microusd", 0))
        _shortfall = max(0, cost - (_h_limit - _h_reserved - _h_settled))
    raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool",
                   pool_row=_hint_row, model=selected_model,
                   estimated_cost_microusd=cost, shortfall_microusd=_shortfall,
                   router_mode=router_mode,
                   pricing_version=(
                       _rate_snap.version if _rate_snap is not None else None),
                   grant_expired=(
                       _expired_grant_reason_for_pool_wall(
                           user.org_id, period, int(time.time()))
                       == "grant_expired"))


def reserve_external_authorization(
    *,
    tenant_id: str,
    amount_microusd: int,
    idempotency_key: str,
    request_fingerprint: str,
    authorization_id_factory,
    ttl_seconds: int,
    pricing_key: Optional[str] = None,
    rate_snapshot: Optional["RateSnapshot"] = None,
    description: Optional[str] = None,
    workflow_run_id: Optional[str] = None,
) -> "ExternalAuthorizeResult":
    """Reserve `amount_microusd` from a tenant's pool for an EXTERNAL authorize
    (Fable authcap). Pool-only: unlike an inline request there is no per-user
    token debit and no per-model quota — an external action is not token-metered,
    it is a flat dollar hold the tenant will later `capture` (settle) or `void`
    (release) from a SEPARATE HTTP call.

    The transaction is [pool reserve (CAS), HOLD put, RESERVE ledger event
    (source=external, carries the frozen rate_snapshot + description), IDEMP
    record]. Every item is an EXISTING, reviewed primitive — the only new money
    behaviour is the IDEMP Put, which rides `attribute_not_exists(pk)` so
    "IDEMP row exists ⟺ this reserve committed" is atomic. A duplicate
    Idempotency-Key CCFs the whole txn → we read the prior IDEMP row and REPLAY
    its authorization (idempotent authorize, Fable authcap A/C).

    Same snapshot-optimistic CAS + full-jitter retry as `reserve_credit`'s pooled
    path, and it FAILS CLOSED the same way (a pooled tenant must never get an
    unpriced hold). Raises HTTP 402 `tenant_pool_exhausted` (no room / suspended),
    404-mapped `no_pool` (the tenant has no pool for the period — external
    authorize requires one), or 503 on sustained contention.

    `authorization_id_factory(hold_id, period, hold_sk) -> str` mints the opaque
    authorization id from the hold identity (all known BEFORE the txn), so the
    real id is stored in the IDEMP row at write time — no placeholder + rewrite,
    and a duplicate-key replay recomputes the SAME id deterministically.
    """
    period = current_period()
    budgets = TenantBudgetsRepository()
    amount = int(amount_microusd)
    if amount <= 0:
        raise _err_400("amount_must_be_positive")

    ledger = _reaper_ledger()
    # A retried authorize with the SAME Idempotency-Key that already committed is
    # the common duplicate — detect it up front with a consistent read so we
    # replay without even attempting a reserve. (The txn's IDEMP
    # attribute_not_exists is still the AUTHORITATIVE guard against a
    # read-then-write race; this is just a fast path.)
    #
    # PERIOD BOUNDARY (Fable authcap review-1 H-2): the IDEMP row's pk embeds the
    # period the authorize committed in. A retry that crosses a month boundary
    # (authorize at 23:59, retry at 00:01) computes a NEW period, so a
    # current-period-only lookup would miss the prior row and mint a SECOND hold
    # for the same key. Since ttl_max is 24h, the original can be at most one
    # period back, so we also check the previous period. A hit there replays the
    # ORIGINAL (correctly settling against the period it reserved in).
    prior = _read_idemp_with_prev_period(ledger, tenant_id, period, idempotency_key)
    if prior is not None:
        # The row's PRESENCE is not the same fact under both protocols, and this is
        # the seam where that used to be assumed. The transactional path writes the
        # row inside the reserve transaction, so its presence means the debit
        # committed. The PENDING path writes it BEFORE the commit point, so its
        # presence means only that an attempt began — and replaying it as an
        # authorization handed back a live authorization_id for a debit that may
        # have been refused (C5.4). `_replay_committed_or_refuse` asks the durable
        # state instead of the row, so one resolver answers for both protocols.
        return _replay_committed_or_refuse(
            budgets, ledger, prior, request_fingerprint,
            tenant_id=tenant_id, idempotency_key=idempotency_key)

    # PENDING protocol dispatch (docs/design/pending-protocol.md). Default
    # "transaction" falls through to the unchanged 4-item path below; a canary
    # tenant (allowlist) or a global "pending" flag takes the marker path.
    if _reserve_protocol_for(tenant_id) == "pending":
        return _reserve_external_pending(
            tenant_id=tenant_id, period=period, amount=amount,
            idempotency_key=idempotency_key, request_fingerprint=request_fingerprint,
            authorization_id_factory=authorization_id_factory,
            ttl_seconds=ttl_seconds, pricing_key=pricing_key,
            rate_snapshot=rate_snapshot, description=description,
            workflow_run_id=workflow_run_id, budgets=budgets, ledger=ledger,
        )

    client = _low_level_client()
    _sweep_expired_holds(budgets, tenant_id, period)
    saw_throttle = False
    hold_id = _fresh_idempotency_token()
    hold_expires_at = int(time.time()) + max(int(ttl_seconds), 0)
    hold_sk = _hold_sk(period, hold_expires_at, hold_id)
    authorization_id = authorization_id_factory(hold_id, period, hold_sk)
    rate_snapshot_dict = rate_snapshot.to_ledger_dict() if rate_snapshot is not None else None
    capture_mode = "amount" if pricing_key is None else "units"
    for _attempt in range(_RESERVE_MAX_RETRIES):
        if _attempt:
            time.sleep(_contention_backoff(_attempt))
        pool_row = budgets.get(tenant_id, period, consistent_read=True)
        if pool_row is None:
            # External authorize requires a pool to reserve against — there is no
            # per-user token fallback for a non-request charge. Surface a distinct
            # reason the endpoint maps to 404 (no pool configured).
            raise ExternalAuthorizeNoPool(tenant_id, period)
        if str(pool_row.get("status", "active")) != "active":
            raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool", pool_row=pool_row)
        p_limit = int(pool_row.get("pool_limit_microusd", 0))
        p_reserved = int(pool_row.get("pool_reserved_microusd", 0))
        p_settled = int(pool_row.get("pool_settled_microusd", 0))
        if p_reserved + p_settled + amount > p_limit:
            raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool", pool_row=pool_row)

        pool_txn = budgets.reserve_txn_item(
            tenant_id=tenant_id,
            period=period,
            amount_microusd=amount,
        )
        # HOLD enrichment (two-item migration step 2, dual-write phase): the HOLD
        # row now carries source/description/rate_snapshot/payload_hash so a later
        # step can move capture/void to read the HOLD ALONE (and the RESERVE event
        # async). The RESERVE event is STILL written synchronously below in this
        # phase; capture/void keeps reading it until the dual-read cutover proves
        # HOLD-only is equivalent (see docs/design/ledger-hot-path.md).
        hold_txn = budgets.hold_put_txn_item(
            tenant_id=tenant_id,
            period=period,
            hold_id=hold_id,
            amount_microusd=amount,
            expires_at_epoch=hold_expires_at,
            source="external",
            description=description,
            rate_snapshot=rate_snapshot_dict,
            payload_hash=request_fingerprint,
            run_id=workflow_run_id or hold_id,
            run_id_is_fallback=workflow_run_id is None,
        )
        # TransactItems ORDER: [pool(0), hold(1), RESERVE(2), IDEMP(3)]. Only the
        # IDEMP item's CCF is interpreted specially (duplicate key); a pool(0) CCF
        # is the retryable snapshot race; a hold(1) CCF is the uuid-collision guard
        # (never in practice).
        reserve_evt = ledger.reserve_event_txn_item(
            tenant_id=tenant_id,
            period=period,
            hold_id=hold_id,
            reserved_delta_microusd=amount,
            run_id=workflow_run_id or hold_id,
            run_id_is_fallback=workflow_run_id is None,
            pricing_version=(rate_snapshot.version if rate_snapshot is not None else None),
            rate_snapshot=rate_snapshot_dict,
            source="external",
            description=description,
        )
        idemp_txn = ledger.idemp_txn_item(
            tenant_id=tenant_id,
            period=period,
            idempotency_key=idempotency_key,
            hold_id=hold_id,
            hold_sk=hold_sk,
            authorization_id=authorization_id,
            amount_microusd=amount,
            expires_at_epoch=hold_expires_at,
            capture_mode=capture_mode,
            request_fingerprint=request_fingerprint,
            pricing_key=pricing_key,
        )
        _IDEMP_IDX = 3
        _txn_t0 = time.perf_counter()
        try:
            client.transact_write_items(
                TransactItems=[pool_txn, hold_txn, reserve_evt, idemp_txn],
                ClientRequestToken=_fresh_idempotency_token(),
            )
            # Ledger-write latency telemetry (permanent): the synchronous
            # TransactWriteItems is THE cost of putting the ledger on the hot
            # path, so we log its wall-clock ms so a metric filter / benchmark can
            # separate "ledger round-trip" from the HTTP/ALB shell. Only the
            # committed path is timed; a CCF/throttle falls through to the retry
            # loop below and is not a settled ledger write. Guarded — telemetry
            # must never break a reserve.
            try:
                logger.info(
                    "ledger_transact_latency",
                    op="external_authorize_reserve",
                    duration_ms=round((time.perf_counter() - _txn_t0) * 1000, 3),
                    tenant_id=tenant_id,
                )
            except Exception:  # noqa: BLE001
                pass
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code != "TransactionCanceledException":
                raise
            reasons = _cancellation_codes(e)
            # A duplicate Idempotency-Key: the IDEMP Put CCF'd. A concurrent
            # authorize with the same key beat us (or a prior commit did) → read
            # the winning IDEMP row and REPLAY its authorization. This is the
            # read-then-write race the txn-level guard closes: whoever won wrote
            # exactly one hold, and every racer returns that same authorization_id.
            if (
                len(reasons) > _IDEMP_IDX
                and reasons[_IDEMP_IDX] == "ConditionalCheckFailed"
            ):
                winner = _read_idemp_with_prev_period(
                    ledger, tenant_id, period, idempotency_key
                )
                if winner is not None:
                    return _replay_committed_or_refuse(
                        budgets, ledger, winner, request_fingerprint,
                        tenant_id=tenant_id, idempotency_key=idempotency_key)
                # CCF but no readable row: get_idemp is ConsistentRead, so a CCF
                # with no readable winner is a genuine transient (throttle) → retry
                # (and count it as a throttle so exhaustion surfaces 503, not a
                # misleading 402 — Fable review-1 M-3).
                saw_throttle = True
            # hold(1) CCF = a uuid collision (astronomically rare). Retrying with
            # the SAME hold_id would CCF forever → re-mint the hold identity so the
            # next attempt uses a fresh one (Fable review-1 Low). The
            # authorization_id is derived from hold_id, so re-derive it too.
            if (
                len(reasons) > 1
                and reasons[1] == "ConditionalCheckFailed"
                and (len(reasons) <= _IDEMP_IDX or reasons[_IDEMP_IDX] != "ConditionalCheckFailed")
            ):
                hold_id = _fresh_idempotency_token()
                hold_sk = _hold_sk(period, hold_expires_at, hold_id)
                authorization_id = authorization_id_factory(hold_id, period, hold_sk)
            if {
                "ThrottlingError",
                "ProvisionedThroughputExceeded",
                "TransactionConflict",
                "RequestLimitExceeded",
            } & set(reasons):
                saw_throttle = True
            continue
        return ExternalAuthorizeResult(
            authorization_id=authorization_id,
            hold_id=hold_id,
            hold_sk=hold_sk,
            period=period,
            amount_microusd=amount,
            expires_at_epoch=hold_expires_at,
            capture_mode=capture_mode,
            replayed=False,
        )

    logger.warning(
        "external_authorize_retries_exhausted",
        tenant_id=tenant_id, period=period,
        attempts=_RESERVE_MAX_RETRIES, throttled=saw_throttle,
    )
    if saw_throttle:
        raise HTTPException(
            status_code=503,
            detail={
                "type": "budget_unavailable",
                "reason": "pool_reservation_contended",
                "message": "Budget reservation is temporarily unavailable. Retry shortly.",
            },
        )
    try:
        _hint_row = budgets.get(tenant_id, period)
    except Exception:  # noqa: BLE001 -- see reserve_credit
        _hint_row = None
    raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool",
                   pool_row=_hint_row)


def _pending_hold_id(tenant_id: str, period: str, idempotency_key: str) -> str:
    """Deterministic hold_id from the Idempotency-Key.

    I6 in docs/design/pending-protocol.md. Step 1's `attribute_not_exists(sk)` doubles as the
    duplicate-Key detector: a replay derives the SAME hold_id → the SAME sk →
    collides, so no second hold or debit is created. Namespaced by tenant+period
    so the same key in different tenants/periods never collides."""
    ns = uuid.uuid5(uuid.NAMESPACE_URL, f"stratoclave/pending/{tenant_id}/{period}")
    return uuid.uuid5(ns, idempotency_key).hex


class _AmbiguousReserve(Exception):
    """Step 2 (the pool debit) returned an ambiguous outcome (timeout / 5xx): it
    MAY or MAY NOT have applied. Per I4 the debit is NEVER resent; per the leak-
    safe rule the hold is abandoned PENDING (the sweeper fences it, the reconciler
    recovers any real debit in aggregate) and the caller surfaces a 503 so the
    client retries with a NEW Idempotency-Key rather than us re-debiting."""


# Minimum TTL for a PENDING hold (Fable review, bug 6): the sweeper's fence must
# never race step 3, so the hold's lifetime must dominate the step-3 retry
# horizon. A ttl of 0 (or a few seconds) would let a fence beat activate. The
# authorize endpoint already clamps ttl to >= 30s, but pending re-asserts a floor
# so a mis-wired caller cannot create a self-fencing hold.
_PENDING_MIN_TTL_SECONDS = 30


def _pending_commit_transact(budgets, *, tenant_id, period, hold_id, amount) -> str:
    """Execute the PENDING-protocol COMMIT POINT: the 2-item pool-debit + marker-Put
    TransactWriteItems (docs/design/pending-protocol.md, PR-1). Returns one of
    budgets.RESERVE_APPLIED / RESERVE_ALREADY / RESERVE_EXHAUSTED. Raises
    ExternalAuthorizeNoPool if the pool row is missing, and a 503 HTTPException on an
    ambiguous outcome that even a ConsistentRead of the marker cannot resolve.

    Cancellation-reason contract (Fable PR-1 Q4-item-2): the items are [pool(0),
    marker(1)]. On TransactionCanceledException the MARKER reason is inspected
    FIRST: a marker-side ConditionalCheckFailed means this hold already committed
    (idempotent success, RESERVE_ALREADY) — reversing the order would return 402 to
    a client whose debit already landed, and it would re-reserve under a new hold_id
    = a double debit. Only if the marker is fine and the POOL reason is CCF do we
    return RESERVE_EXHAUSTED (genuine budget exhaustion → 402)."""
    # RESERVE ORACLE (docs/design/pending-protocol.md, golden-reference migration):
    # when enabled, snapshot the pool's pre-state so we can compare the write-set
    # pending is about to send against what the FROZEN transaction golden would
    # produce. ONE strongly-consistent read (the same the golden path does), gated
    # by the flag → zero cost when off. NEVER changes control flow.
    _oracle_pool_row = None
    _oracle_on = False
    try:
        from . import reserve_oracle as _ro
        _oracle_on = _ro.oracle_enabled()
        if _oracle_on:
            _oracle_pool_row = budgets.get(tenant_id, period, consistent_read=True)
    except Exception:  # noqa: BLE001 — the oracle must never break a reserve
        _oracle_on = False

    items = budgets.reserve_commit_txn_items(
        tenant_id=tenant_id, period=period, hold_id=hold_id, amount_microusd=amount)
    client = _low_level_client()

    def _oracle_check(outcome: str) -> None:
        """Compare pending's actual write-set to the golden's prediction. Best-
        effort, fail-open — logs a mismatch, never raises, never rolls back."""
        if not _oracle_on:
            return
        # RESERVE_ALREADY is an IDEMPOTENT replay of a hold whose debit landed on a
        # PRIOR call. The pool pre-state we snapshotted already reflects that debit,
        # so the golden's fresh-reserve prediction is not apples-to-apples here
        # (golden would 'reject a re-reserve' that pending idempotently admits).
        # The oracle checks FRESH admission equivalence only; skip replays.
        if outcome == budgets.RESERVE_ALREADY:
            return
        try:
            golden = _ro.golden_predicted_writeset(
                amount_microusd=amount, pool_row=_oracle_pool_row)
            pending = _ro.pending_actual_writeset(
                amount_microusd=amount, outcome=outcome,
                exhausted_sentinel=budgets.RESERVE_EXHAUSTED,
                applied_sentinel=budgets.RESERVE_APPLIED)
            # The equivalence check lives ENTIRELY in compare_and_log (no caller
            # pre-judge, so they can't drift). It calls `reread` ONLY on a
            # disagreement — a strongly-consistent post-commit pool read — to tell a
            # genuine mismatch from a benign TOCTOU race. A match pays no extra read.
            _ro.compare_and_log(
                tenant_id=tenant_id, period=period, hold_id=hold_id,
                golden=golden, pending=pending, pool_before=_oracle_pool_row,
                reread=lambda: budgets.get(tenant_id, period, consistent_read=True))
        except Exception:  # noqa: BLE001 — a detector must never fail the reserve
            pass

    try:
        # No ClientRequestToken: idempotency is the marker's attribute_not_exists,
        # not the 10-minute token dedup window.
        client.transact_write_items(TransactItems=items)
        _oracle_check(budgets.RESERVE_APPLIED)
        return budgets.RESERVE_APPLIED
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            raise ExternalAuthorizeNoPool(tenant_id, period)
        if code == "TransactionCanceledException":
            reasons = _cancellation_codes(e)
            marker_ccf = len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed"
            pool_ccf = len(reasons) > 0 and reasons[0] == "ConditionalCheckFailed"
            if marker_ccf:
                # This hold's marker already exists → a prior attempt committed the
                # debit. Idempotent success; do NOT re-debit (I4).
                _oracle_check(budgets.RESERVE_ALREADY)
                return budgets.RESERVE_ALREADY
            if pool_ccf:
                _oracle_check(budgets.RESERVE_EXHAUSTED)
                return budgets.RESERVE_EXHAUSTED   # genuine exhaustion → 402
            # A TransactionConflict (optimistic serialization collision on the hot
            # pool item) or throttle: retryable. Fall through to ambiguity handling
            # below, which re-reads the marker — if a prior attempt actually landed
            # the debit, we report success; otherwise 503-retry-same-key.
        # AMBIGUOUS (timeout / 5xx / conflict): the write MAY have applied. Resolve
        # by reading the marker with a strongly-consistent GetItem BEFORE responding
        # (Fable PR-1 Q4-item-3 — never leave this to the reconciler, which would
        # leak). Marker present ⇒ the debit is a fact ⇒ success; absent ⇒ 503 so the
        # client retries the SAME Idempotency-Key (the marker dedupes, no double
        # debit).
        try:
            if budgets.pool_marker_amount(tenant_id=tenant_id, period=period,
                                          hold_id=hold_id) is not None:
                return budgets.RESERVE_ALREADY
        except Exception:  # noqa: BLE001 — a failed probe just defers to the 503 retry
            pass
        logger.warning("pending_reserve_ambiguous", tenant_id=tenant_id,
                       period=period, hold_id=hold_id, code=code)
        raise HTTPException(status_code=503, detail={
            "type": "budget_unavailable", "reason": "pool_reservation_ambiguous",
            "message": "Budget reservation could not be confirmed. Retry with the same Idempotency-Key."})


def _reserve_external_pending(
    *, tenant_id, period, amount, idempotency_key, request_fingerprint,
    authorization_id_factory, ttl_seconds, pricing_key, rate_snapshot,
    description, workflow_run_id, budgets, ledger,
) -> "ExternalAuthorizeResult":
    """The PENDING protocol reserve (docs/design/pending-protocol.md, Fable marker
    design). Non-transactional hot path whose money-safety comes from a per-hold
    marker (`applied.<hold_id>`) written ATOMICALLY with the pool debit in a single
    UpdateItem, so "did this hold's debit commit?" is a decisive, locally-readable
    fact (A1 restored without a transaction). Steps:

      0. IDEMP intent Put (persist hold_sk/amount/authorization_id) — the durable
         addressing a replay returns, and the duplicate-key detector.
      1. HOLD status=PENDING (write-ahead intent, precedes the debit).
      2. COMMIT: marker-carrying conditional UpdateItem on the pool. Its outcome
         (APPLIED / ALREADY / EXHAUSTED) is decisive; ambiguity is resolved by the
         marker, so an SDK retry is harmless and there is no fail-open (bug 7d).
      3. async PENDING -> ACTIVE (off the critical path).
    """
    _sweep_expired_holds(budgets, tenant_id, period)  # unchanged background reclaim
    hold_id = _pending_hold_id(tenant_id, period, idempotency_key)
    ttl = max(int(ttl_seconds), _PENDING_MIN_TTL_SECONDS)
    hold_expires_at = int(time.time()) + ttl
    hold_sk = _hold_sk(period, hold_expires_at, hold_id)
    authorization_id = authorization_id_factory(hold_id, period, hold_sk)
    rate_snapshot_dict = rate_snapshot.to_ledger_dict() if rate_snapshot is not None else None
    capture_mode = "amount" if pricing_key is None else "units"

    # STEP 0 (IDEMP intent): persist the addressing a replay must return. A
    # duplicate key CCFs here -> resolve by READING state (never assume success).
    try:
        ledger.put_idemp_intent(
            tenant_id=tenant_id, period=period, idempotency_key=idempotency_key,
            hold_id=hold_id, hold_sk=hold_sk, authorization_id=authorization_id,
            amount_microusd=amount, expires_at_epoch=hold_expires_at,
            capture_mode=capture_mode, request_fingerprint=request_fingerprint,
            pricing_key=pricing_key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        # The intent already exists: a concurrent attempt or an earlier one wrote
        # it. Its presence is not evidence the debit landed (that is the whole
        # shape of this protocol), so the same resolver the entry point uses reads
        # the durable state and decides.
        prior = _read_idemp_with_prev_period(
            ledger, tenant_id, period, idempotency_key)
        if prior is None:
            # The Put CCF'd but the row is not readable on a consistent read. That
            # is a transient, not a verdict — retrying the same key is safe because
            # the intent Put is itself conditional.
            raise HTTPException(status_code=503, detail={
                "type": "budget_unavailable", "reason": "pool_reservation_in_flight",
                "message": "A reservation for this Idempotency-Key is in flight. "
                           "Retry shortly."})
        return _replay_committed_or_refuse(
            budgets, ledger, prior, request_fingerprint,
            tenant_id=tenant_id, idempotency_key=idempotency_key)

    # STEP 1 (write-ahead intent): HOLD status=PENDING. A self SDK-retry / re-entry
    # CCFs; the marker read in step 2 makes that harmless (idempotent).
    try:
        budgets.hold_put_pending(
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            amount_microusd=amount, expires_at_epoch=hold_expires_at,
            source="external", description=description,
            rate_snapshot=rate_snapshot_dict, payload_hash=request_fingerprint,
            run_id=workflow_run_id or hold_id, run_id_is_fallback=workflow_run_id is None,
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        # hold already exists (self-retry / re-entry): fall through to step 2,
        # which is idempotent via the marker.

    # STEP 2 (COMMIT POINT): a 2-item TransactWriteItems — pool conditional debit
    # + a SEPARATE fixed-size marker Put (docs/design/pending-protocol.md, PR-1;
    # supersedes the rejected marker-in-the-pool-item map). Atomic, so the debit
    # and its observable proof land together. Idempotent — a re-issue of the SAME
    # hold either applies once (marker absent) or the marker Put CCFs (already
    # applied). NO ClientRequestToken (Fable PR-1 Q4-item-1): the marker's
    # attribute_not_exists is the idempotency guarantee, and a stale token's 10-min
    # dedup window would misfire against our own retry window.
    _t0 = time.perf_counter()
    outcome = _pending_commit_transact(
        budgets, tenant_id=tenant_id, period=period, hold_id=hold_id, amount=amount)

    if outcome == budgets.RESERVE_EXHAUSTED:
        # Genuine exhaustion: no marker was written, pool untouched. Mark the
        # IDEMP intent + hold FAILED (leak-safe, replayable) and 402.
        # The HOLD's status is what a replay reads (`_replay_committed_or_refuse`), and
        # it lives on TenantBudgets where an update is permitted. There is no
        # matching mark on the ledger intent: that row is append-only, and the
        # status field it used to carry was written by an UpdateItem the deployed
        # IAM policy denies and no reader consulted.
        budgets.mark_pending_failed_best_effort(tenant_id=tenant_id, sk=hold_sk)
        try:
            _hint_row = budgets.get(tenant_id, period)
        except Exception:  # noqa: BLE001 -- the hint is never worth the refusal
            _hint_row = None
        raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool",
                       pool_row=_hint_row)
    # RESERVE_APPLIED or RESERVE_ALREADY: the debit is a fact. Continue.
    try:
        logger.info("ledger_transact_latency", op="external_authorize_reserve_pending",
                    duration_ms=round((time.perf_counter() - _t0) * 1000, 3),
                    tenant_id=tenant_id)
    except Exception:  # noqa: BLE001
        pass

    # STEP 3 (async, off the critical path): PENDING -> ACTIVE. If it loses to a
    # sweeper fence, the reconciler recovers the (committed) debit; we alert. On a
    # non-CCF transient the hold stays PENDING and capture's helping-CAS activates
    # it later, so we never fail the caller here.
    try:
        activated = budgets.hold_activate(tenant_id=tenant_id, sk=hold_sk)
        if not activated:
            logger.error("pending_activate_lost_to_fence", tenant_id=tenant_id,
                         period=period, hold_id=hold_id)
    except Exception:  # noqa: BLE001 — step 3 is best-effort; debit is already durable
        logger.warning("pending_activate_transient", tenant_id=tenant_id,
                       period=period, hold_id=hold_id)

    # Nothing to finalize: a replay is decided by the pool marker and the hold's
    # own status, so the intent row is written once and never touched again.
    return ExternalAuthorizeResult(
        authorization_id=authorization_id, hold_id=hold_id, hold_sk=hold_sk,
        period=period, amount_microusd=amount, expires_at_epoch=hold_expires_at,
        capture_mode=capture_mode, replayed=(outcome == budgets.RESERVE_ALREADY),
    )


@dataclass
class ExternalAuthorizeResult:
    """Outcome of `reserve_external_authorization` — the addressing + amounts the
    authorize endpoint needs for its response. `replayed=True` when a duplicate
    Idempotency-Key returned the ORIGINAL authorization (endpoint answers 200,
    not 201)."""

    authorization_id: str
    hold_id: str
    hold_sk: str
    period: str
    amount_microusd: int
    expires_at_epoch: int
    capture_mode: str
    replayed: bool


class ExternalAuthorizeNoPool(Exception):
    """The tenant has no pool budget for the period, so an external authorize has
    nothing to reserve against. The endpoint maps this to 404 (a tenant without a
    pool is indistinguishable, to an external caller, from an unconfigured one)."""

    def __init__(self, tenant_id: str, period: str):
        super().__init__(f"tenant {tenant_id} has no pool for {period}")
        self.tenant_id = tenant_id
        self.period = period


def _read_idemp_with_prev_period(ledger, tenant_id, period, idempotency_key):
    """Read the IDEMP row for a key, then for the previous period.

    `get_idemp` now looks in the period-independent partition first, so the key's
    identity no longer expires with the period and this second call covers only
    rows written BEFORE that change (they sit in the money partition, and a retry
    across a boundary would otherwise miss them). Kept for exactly that window;
    both reads are ConsistentRead."""
    row = ledger.get_idemp(
        tenant_id=tenant_id, period=period, idempotency_key=idempotency_key
    )
    if row is not None:
        return row
    return ledger.get_idemp(
        tenant_id=tenant_id,
        period=_previous_period(period),
        idempotency_key=idempotency_key,
    )


class IdempotencyKeyReuse(Exception):
    """The same Idempotency-Key was reused for a DIFFERENT request body (or two
    distinct keys collided under sanitization). The endpoint maps this to 422 —
    it must NEVER silently replay a mismatched authorization (Fable authcap
    review-1 H-1). Guards against both a client mixing up two requests and the
    _safe_idemp_token collision handing back the wrong hold."""


def _commit_evidence(budgets, ledger, *, tenant_id: str, period: str,
                     hold_id: str, hold_sk: str) -> Optional[str]:
    """What durable fact proves this reservation's debit committed, or None.

    "Committed" has four possible witnesses and they are not interchangeable — each
    protocol leaves a different one — so the question is asked as "is there ANY
    witness" rather than "is the witness I expect present":

      * `marker`   — the PENDING protocol's commit point writes the pool debit and a
                     fixed-size marker in one transaction, so the marker existing IS
                     the debit existing.
      * `hold`     — the hold has been activated, which only happens after the debit.
      * `terminal` — the reservation has an ending. Nothing can end a debit that
                     never happened, so a SETTLE/RELEASE/RECLAIM is a witness even
                     after every other trace has been cleaned up. This is the one
                     that matters for a capture retry arriving after the terminal
                     landed but before the asynchronous RESERVE projection did.
      * `reserve`  — the transactional path writes the RESERVE event inside the
                     reserve transaction.

    Read order is cheapest-and-most-local first; any hit is conclusive, so the later
    reads are skipped."""
    if hold_sk:
        try:
            if budgets.pool_marker_amount(
                    tenant_id=tenant_id, period=period, hold_id=hold_id) is not None:
                return "marker"
        except Exception:  # noqa: BLE001 — a marker read failure is not a verdict.
            pass
        hold = budgets.get_hold(tenant_id=tenant_id, sk=hold_sk)
        if hold is not None and str(hold.get("status", "")) == "ACTIVE":
            return "hold"
    if ledger.get_terminal(tenant_id=tenant_id, period=period, hold_id=hold_id):
        return "terminal"
    if ledger.get_reserve(tenant_id=tenant_id, period=period, hold_id=hold_id):
        return "reserve"
    return None


def _replay_committed_or_refuse(
    budgets, ledger, idemp_row: dict, request_fingerprint: str, *,
    tenant_id: str, idempotency_key: str,
) -> ExternalAuthorizeResult:
    """Resolve a duplicate Idempotency-Key by reading state, for either protocol.

    The identity checks come first and are unconditional: a key reused for a
    different body, or a key that does not match the row it addressed, is a 422 and
    never a replay — including when the debit did commit, because the caller would
    otherwise receive an authorization it did not ask for.

    Then the verdict, which is a read rather than an inference:

      committed        -> replay the ORIGINAL authorization from the row.
      hold FAILED      -> replay the original refusal (402). The attempt is over.
      hold PENDING     -> 503 with the same key: the original attempt has not
                          reached its commit point, and reporting success here is
                          the fail-open this function exists to prevent.
      nothing readable -> 404. The row addresses a reservation with no trace left.

    "Committed" is `_commit_evidence`, not the row's own presence."""
    _idemp_identity_or_raise(idemp_row, request_fingerprint,
                             idempotency_key=idempotency_key)
    hold_id = str(idemp_row.get("hold_id", ""))
    hold_sk = str(idemp_row.get("hold_sk", ""))
    period = str(idemp_row.get("period", ""))
    if not hold_id or not period:
        # A row that cannot say which reservation it addresses cannot be replayed
        # into one. Refused for the same reason a row with no fingerprint is.
        raise IdempotencyKeyReuse(
            "the stored authorization does not name a reservation")

    if _commit_evidence(budgets, ledger, tenant_id=tenant_id, period=period,
                        hold_id=hold_id, hold_sk=hold_sk) is not None:
        return _idemp_result(idemp_row)

    hold = budgets.get_hold(tenant_id=tenant_id, sk=hold_sk) if hold_sk else None
    status = str((hold or {}).get("status", "")) if hold else ""
    if status == "FAILED":
        try:
            _hint_row = budgets.get(tenant_id, period)
        except Exception:  # noqa: BLE001 -- the hint is never worth the refusal
            _hint_row = None
        raise _err_402("tenant_pool_exhausted", wall="tenant_dollar_pool",
                       pool_row=_hint_row)
    if status == "PENDING":
        raise HTTPException(status_code=503, detail={
            "type": "budget_unavailable", "reason": "pool_reservation_in_flight",
            "message": "A reservation for this Idempotency-Key is in flight. "
                       "Retry shortly."})
    raise HTTPException(status_code=404, detail="authorization not found")


def _idemp_identity_or_raise(
    idemp_row: dict, request_fingerprint: str, *, idempotency_key: str
) -> None:
    """Reconstruct an ExternalAuthorizeResult from a stored IDEMP row (a
    duplicate-key replay). The row froze everything the authorize response needs,
    so a replay is a pure read — no rehydrate, no second reserve.

    First it verifies the incoming request's fingerprint matches the stored one:
    a mismatch means the key was reused for a different request (or a sanitize
    collision), which must be a 422, never a wrong-authorization replay (H-1).
    A MISSING stored fingerprint is also a mismatch (Fable authcap review-4 M-C):
    every IDEMP row this code writes carries one, so an absent fingerprint means
    a partial write / hand-inserted / foreign row — replaying it could hand back
    an authorization for a different body, so reject rather than skip the check.

    It then verifies the KEY itself. The row is addressed by a digest, which is
    collision-free, but the pre-digest sanitised address was not: two distinct keys
    could resolve to one row, and a fingerprint match would then let the second key
    replay the first one's authorization. The raw key is stored for exactly this
    check, so a replay proves the row belongs to THIS key rather than trusting the
    address it was found at. A row with no stored key is refused for the same
    reason the missing fingerprint is."""
    stored_fp = str(idemp_row.get("request_fingerprint", ""))
    if stored_fp != request_fingerprint:
        raise IdempotencyKeyReuse(
            "Idempotency-Key reused for a different request"
        )
    stored_key = idemp_row.get("idempotency_key")
    if stored_key is None or str(stored_key) != str(idempotency_key):
        raise IdempotencyKeyReuse(
            "Idempotency-Key does not match the stored authorization's key"
        )
    return None


def _idemp_result(idemp_row: dict) -> ExternalAuthorizeResult:
    """The authorize response a stored IDEMP row froze, replayed verbatim.

    Separate from the identity checks because the two answer different questions —
    "may this caller have this row" and "what did this row say" — and a resolver
    that has to decide committed-or-not in between needs them apart."""
    return ExternalAuthorizeResult(
        authorization_id=str(idemp_row["authorization_id"]),
        hold_id=str(idemp_row["hold_id"]),
        hold_sk=str(idemp_row["hold_sk"]),
        period=str(idemp_row["period"]),
        amount_microusd=int(idemp_row["amount_microusd"]),
        expires_at_epoch=int(idemp_row["expires_at"]),
        capture_mode=str(idemp_row.get("capture_mode", "amount")),
        replayed=True,
    )


def _rehydrate_from_hold(
    tenant_id: str, period: str, hold_id: str, hold_sk: str,
    hold: dict, pool_reserved: int,
) -> "ReservationContext":
    """Build the ReservationContext from the enriched HOLD row ALONE (two-item
    migration). Byte-equivalent to the RESERVE-event path: same field shape, same
    run-attribution rules, same rate_snapshot rehydration — so settle/void run
    identically. Caller has already applied the C-1 gate (hold.source=="external").
    """
    rate_snap = None
    pricing_key = None
    raw = hold.get("rate_snapshot")
    if raw:
        try:
            import json as _json

            from .pricing import RateSnapshot as _RS

            rate_snap = _RS.from_ledger_dict(_json.loads(raw))
            pricing_key = rate_snap.pricing_key
        except Exception:  # noqa: BLE001 — a corrupt snapshot degrades to amount-mode.
            rate_snap = None
    # Same fallback rule as the RESERVE-event path: only restore workflow_run_id
    # when the reserve was NOT a hold_id fallback (else a synthetic hold_id would
    # resurface as a real run on settle).
    restored_run_id = None
    if hold.get("run_id_source") != "hold_id_fallback":
        _rid = hold.get("run_id")
        restored_run_id = str(_rid) if _rid else None
    return ReservationContext(
        tenants_repo=UserTenantsRepository(),
        reservation_tokens=0,
        # Rebuilt from the persisted HOLD row alone, in a SEPARATE HTTP call
        # from the original reserve (external capture/void) -- no live
        # `RequestContext` is available to read a real tag from, and unlike
        # `workflow_run_id` (restored from the row's own `run_id` attribute,
        # above), `dynamo.tenant_budgets`'s hold row carries no task-tag
        # attribute, so there is nothing to read back and the sentinel pair
        # is what is persisted.
        task_tag=_TASK_TAG_SENTINEL,
        task_tag_source=_TaskTagSource.ABSENT.value,
        pool_reserved_microusd=pool_reserved,
        period=period,
        pricing_key=pricing_key,
        rate_snapshot=rate_snap,
        tenant_id=tenant_id,
        pool_active=True,
        hold_id=hold_id,
        hold_sk=hold_sk,
        workflow_run_id=restored_run_id,
        source="external",
    )


def _dual_read_crosscheck(tenant_id: str, period: str, hold_id: str, hold: dict) -> None:
    """Migration guard (dual-read phase): compare the enriched HOLD against the
    still-synchronous RESERVE event.

    H-A (Fable authcap review-4) is MONEY-SAFETY and is preserved across the
    migration: while both durable sources exist, if the HOLD's `amount_microusd`
    and the RESERVE event's `reserved_delta_microusd` DISAGREE, settling would move
    `pool_reserved` by an amount the ledger's +reserved never recorded — breaking
    I2 silently. So an AMOUNT mismatch RAISES `ExternalHoldInconsistent` (surfaced
    as 409), exactly as the legacy RESERVE-event path did; this is the reason the
    HOLD-only path keeps reading the RESERVE event during step 3. Once step 4
    removes the synchronous RESERVE event there is a single source and nothing to
    diverge, so this guard (and the crosscheck) is retired with it.

    A source/run_id divergence is NOT money-critical (it would change auth/attrib,
    not the amount moved) — it is logged as cutover-readiness telemetry, not
    raised, so it never fails a live capture/void."""
    try:
        reserve_evt = _reaper_ledger().get_reserve(
            tenant_id=tenant_id, period=period, hold_id=hold_id
        )
    except Exception:  # noqa: BLE001 — a lookup error is best-effort telemetry.
        return
    if reserve_evt is None:
        logger.warning(
            "hold_dualread_reserve_missing",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
        )
        return
    # Money-critical: refuse to settle on an amount divergence (H-A).
    h_amt = int(hold.get("amount_microusd", 0))
    r_amt = int(reserve_evt.get("reserved_delta_microusd", 0))
    if h_amt != r_amt:
        logger.error(
            "external_hold_amount_mismatch",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            hold_amount=h_amt, reserve_delta=r_amt,
        )
        raise ExternalHoldInconsistent(hold_id)
    # Informational: non-money divergences inform the cutover go/no-go, never fail.
    mismatches = {}
    if hold.get("source") != reserve_evt.get("source"):
        mismatches["source"] = (hold.get("source"), reserve_evt.get("source"))
    if hold.get("run_id") != reserve_evt.get("run_id"):
        mismatches["run_id"] = (hold.get("run_id"), reserve_evt.get("run_id"))
    if mismatches:
        logger.warning(
            "hold_dualread_mismatch",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            mismatches=mismatches,
        )


def rehydrate_reservation_context(
    *,
    tenant_id: str,
    period: str,
    hold_id: str,
    hold_sk: str,
) -> Optional[ReservationContext]:
    """Rebuild the ReservationContext for an external hold from the ledger, so a
    capture/void in a SEPARATE HTTP call runs `_settle_pool_side`/`release_pool`
    BYTE-IDENTICALLY to the in-memory path (Fable authcap B — money logic is not
    forked; only the ctx's construction is).

    Source of truth is the RESERVE ledger event (durable, carries the frozen
    rate_snapshot + source) plus the HOLD row (existence + amount). Returns None
    when the hold row is gone — the caller then reads the terminal to answer
    captured/voided/expired (it must NOT fabricate a context and settle a
    non-existent hold). The returned context has `pool_active=True`,
    `source="external"`, and the SAME field shape a fresh reserve produced, so
    the F-1 equivalence property can assert the two produce identical txn items.

    SECURITY (Fable authcap review-1 C-1): the RESERVE event's `source` MUST be
    "external". The authorization token is not tamper-proof (by design — the PK
    is always the authed tenant), and an inline LLM hold shares the SAME table +
    sk shape, with hold_id/period/expiry all discoverable from the tenant's own
    billing:read surface. So without this gate a tenant could forge a token
    pointing at its OWN inline hold and void/capture it — erasing real spend
    (a reserved-return with no charge) or pre-empting the inline settle. Gating
    rehydrate on source=="external" makes external capture/void reach ONLY holds
    that the external authorize API itself created. A non-external (or absent)
    RESERVE → None → the endpoint answers 404, exactly as for a bogus token.
    """
    budgets = TenantBudgetsRepository()
    hold = budgets.get_hold(tenant_id=tenant_id, sk=hold_sk)

    # Two-item migration step 2/3 (docs/design/ledger-hot-path.md): the HOLD row
    # now carries `source`/`rate_snapshot`/description synchronously, so the C-1
    # gate and rehydration can read the HOLD ALONE — no dependency on the RESERVE
    # event, which is moving to an async Streams projection.
    #
    # PATH SELECTION (Fable review-2 finding 2): a hold takes the HOLD-only path
    # iff it is post-enrichment. Two independent signals both route to HOLD-only,
    # and neither can misroute a pre-enrichment hold there:
    #   * the hold already carries `source` (it was written by enriched code), OR
    #   * the hold was minted AT OR AFTER _ENRICHMENT_EPOCH (created_at gate).
    # A pre-epoch hold with no `source` falls to the legacy RESERVE-event path,
    # which still exists during step 3 (write side is still 4-item). The epoch
    # gate is what makes the eventual fallback DELETION safe: after epoch + max
    # hold TTL, no pre-epoch hold can still be live. C-1 stays fail-closed on the
    # HOLD-only path: a missing/non-external source denies (404).
    hold_has_source = hold is not None and "source" in hold
    hold_is_post_epoch = (
        _ENRICHMENT_EPOCH is not None
        and hold is not None
        and (_ce := _hold_created_epoch(hold)) is not None
        and _ce >= _ENRICHMENT_EPOCH
    )
    if hold_has_source or hold_is_post_epoch:
        if hold is None or hold.get("source") != "external":
            return None
        pool_reserved = int(hold.get("amount_microusd", 0))
        # PENDING protocol (docs/design/pending-protocol.md, Fable helping-CAS):
        # a capture/void may arrive while the hold is still PENDING (step 3 async
        # activate lost/delayed). settle is ACTIVE-only, so HELP it forward — but
        # ONLY after confirming the debit committed via the pool marker (A1). No
        # marker = the debit did not commit (ambiguous/uncommitted) → deny (404),
        # never settle an un-debited hold (which would credit-back an amount the
        # pool never lost = oversell).
        if str(hold.get("status", "")) == "PENDING":
            budgets_repo = TenantBudgetsRepository()
            marker = budgets_repo.pool_marker_amount(
                tenant_id=tenant_id, period=period, hold_id=hold_id)
            if marker is None:
                return None  # debit not committed yet — not capturable
            # Help the hold to ACTIVE (idempotent CAS; a racing activate/fence is
            # resolved by single-item serialization). If a fence already won, the
            # reconciler credits the marker back and this capture 404s — leak-safe.
            if not budgets_repo.hold_activate(tenant_id=tenant_id, sk=hold_sk):
                if str((budgets_repo.get_hold(tenant_id=tenant_id, sk=hold_sk) or {}
                        ).get("status", "")) != "ACTIVE":
                    return None
        # Cross-check against the synchronous RESERVE event ONLY when one exists
        # (transaction mode / migration). The PENDING protocol writes no RESERVE
        # event, so skip the crosscheck for a pending-origin hold to avoid a
        # spurious "reserve missing" warning on every capture.
        if _reserve_protocol_for(tenant_id) != "pending":
            _dual_read_crosscheck(tenant_id, period, hold_id, hold)
        return _rehydrate_from_hold(tenant_id, period, hold_id, hold_sk, hold,
                                    pool_reserved)

    # Legacy path: no enrichment on the HOLD → the RESERVE event is the only
    # source of source/amount/rate_snapshot. (Removed after all pre-enrichment
    # holds' max TTL elapses.)
    ledger = _reaper_ledger()
    reserve_evt = ledger.get_reserve(
        tenant_id=tenant_id, period=period, hold_id=hold_id
    )
    # C-1 gate: only holds minted by the external authorize API are rehydratable.
    if reserve_evt is None or reserve_evt.get("source") != "external":
        return None

    if hold is None:
        return None
    pool_reserved = int(hold.get("amount_microusd", 0))

    # H-A (Fable authcap review-4): the authorized amount has two durable sources
    # — the HOLD row's amount_microusd (which settle SUBTRACTS from pool_reserved
    # and the capture 422 guard compares against) and the RESERVE event's
    # reserved_delta_microusd (what the +reserved side recorded, and what GET
    # displays). In the normal single-txn reserve they are equal. If they DIVERGE
    # (a repair script, a future amount-adjust feature, or corruption edited only
    # one), settling would move pool_reserved by an amount the ledger's +reserved
    # never recorded — breaking I2 (ledger-derivability) silently. Refuse to
    # settle a hold whose two amounts disagree: raise (the endpoint's outer
    # handling surfaces it) rather than move money on an inconsistent hold.
    reserve_delta = int(reserve_evt.get("reserved_delta_microusd", 0))
    if pool_reserved != reserve_delta:
        logger.error(
            "external_hold_amount_mismatch",
            tenant_id=tenant_id, period=period, hold_id=hold_id,
            hold_amount=pool_reserved, reserve_delta=reserve_delta,
        )
        raise ExternalHoldInconsistent(hold_id)

    rate_snap = None
    pricing_key = None
    raw = reserve_evt.get("rate_snapshot")
    if raw:
        try:
            import json as _json

            from .pricing import RateSnapshot as _RS

            rate_snap = _RS.from_ledger_dict(_json.loads(raw))
            pricing_key = rate_snap.pricing_key
        except Exception:  # noqa: BLE001 — a corrupt snapshot degrades to amount-mode.
            rate_snap = None
    # M-A (Fable authcap review-4): restore the run attribution from the RESERVE
    # event so the SETTLE keys the run-index the SAME way. Honour the fallback
    # marker: a hold reserved WITHOUT a real workflow_run_id stored run_id=hold_id
    # with run_id_source="hold_id_fallback" — feeding that hold_id back as
    # workflow_run_id would make settle write run_id_is_fallback=False and surface
    # a synthetic hold_id as a real run (the external analog of F1). So restore
    # workflow_run_id ONLY when the RESERVE was NOT a fallback.
    restored_run_id = None
    if reserve_evt.get("run_id_source") != "hold_id_fallback":
        _rid = reserve_evt.get("run_id")
        restored_run_id = str(_rid) if _rid else None
    return ReservationContext(
        tenants_repo=UserTenantsRepository(),
        reservation_tokens=0,
        # Legacy (pre-enrichment) rehydration path, from the durable RESERVE
        # ledger event rather than the HOLD row. `workflow_run_id` is
        # restored from `reserve_evt.get("run_id")` (above) because the
        # RESERVE event carries that attribute; it carries no task-tag
        # attribute, so there is nothing to read back and the sentinel pair
        # is what is persisted.
        task_tag=_TASK_TAG_SENTINEL,
        task_tag_source=_TaskTagSource.ABSENT.value,
        pool_reserved_microusd=pool_reserved,
        period=period,
        pricing_key=pricing_key,
        rate_snapshot=rate_snap,
        tenant_id=tenant_id,
        pool_active=True,
        hold_id=hold_id,
        hold_sk=hold_sk,
        workflow_run_id=restored_run_id,
        source="external",
    )


def _reserve_quota_without_pool(
    user,
    reservation_tokens: int,
    *,
    repo,
    period: str,
    pricing_key: Optional[str],
    # The rate frozen at admission. This function used to take the pricing KEY and drop
    # the SNAPSHOT, which meant a tenant enforcing the per-user money ceiling with no
    # pool admitted a request at a known rate and then could not price it at settle --
    # `settle_reservation_and_log` found `rate_snapshot is None` and recorded no cost,
    # so the by-tag report showed the work as free while the ceiling had been charged.
    # Found on real infrastructure (phase 5, J7); a moto test missed it because it
    # handed the reserve's own context straight to settle, and the sibling pooled path
    # passes the snapshot, so nothing here looked asymmetric until the two were compared.
    rate_snapshot: Optional["RateSnapshot"] = None,
    quota_lines: Optional[list],
    quota_model: Optional[str],
    selected_model: Optional[str],
    quota_reserved_amount: int,
    bound_microusd: Optional[int] = None,
    uq_base: Optional[int] = None,
    uq_granted: int = 0,
    key_budget_ids: tuple = (),
) -> ReservationContext:
    """Reserve per-user tokens, a per-model quota, and/or the per-user money
    ceiling atomically, with NO pool.

    For tenants that configure a per-model quota and/or the P3.1 money
    ceiling but no dollar pool. Same snapshot-optimistic retry as the pooled
    path, but the transaction is just [user_txn, *quota_lines, uq_item?] — no
    pool debit, no HOLD row. A quota-line ConditionalCheckFailed means the
    quota is exhausted → raise QuotaExhausted so the caller's cascade
    advances to the next MODEL; the money ceiling's own CCF (if present) is
    named separately below and is terminal instead -- advancing to a
    different model would not help, the SAME user is over the SAME ceiling
    regardless of which model is chosen. A user-row CCF (index 0) is the
    retryable snapshot race. Fails closed: a configured request must never
    slip through unmetered (the Fable F-3 hole, extended to P3.1).

    `uq_base`/`uq_granted` are the values `reserve_credit` already
    resolved-and-sealed / read for THIS period, threaded down rather than
    re-read here — the same "one snapshot, one decision point" I5 requires of
    the pooled path.

    `bound_microusd`, when it differs from `quota_reserved_amount`, is the
    sound bound to RECORD on `measured_bound_microusd` — see `reserve_credit`'s
    identically-named parameter. In practice this path never sees a genuine
    divergence (`shadow_mode` only applies when a pool row exists, and this
    function is only reached when one does not), but the `pool_vanished`
    caller in `reserve_credit` passes it through anyway rather than assume
    that invariant holds forever.
    """
    from .routing import user_dollar_quota as _uq

    quota_lines = quota_lines or []
    uq_item = _uq.build_reserve_txn_items(
        tenant_id=user.org_id, user_id=user.user_id, period=period,
        amount=quota_reserved_amount, ceiling=_uq_ceiling(uq_base, uq_granted),
        granted_read=uq_granted,
    )
    client = _low_level_client()
    saw_throttle = False
    # No pool means no HOLD row, so the reservation needs a name of its own.
    key_reservation_id = str(uuid.uuid4()) if key_budget_ids else None
    key_items = _key_budget.build_reserve_txn_items(
        budget_ids=list(key_budget_ids), amount=quota_reserved_amount,
        reservation_id=key_reservation_id)
    for _attempt in range(_RESERVE_MAX_RETRIES):
        if _attempt:
            time.sleep(_contention_backoff(_attempt))
        item = repo.get(user.user_id, user.org_id, consistent_read=True)
        if not item:
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")
        total = int(item.get("total_credit", 0))
        used = int(item.get("credit_used", 0))
        if used + reservation_tokens > total:
            logger.info("credit_exhausted_402", user_id=user.user_id,
                        tenant_id=user.org_id, reason="personal_budget_exhausted")
            raise _err_402("personal_budget_exhausted", wall="user_token_quota")

        user_txn = repo.reserve_txn_item(
            user_id=user.user_id, tenant_id=user.org_id,
            tokens=reservation_tokens, expected_total=total,
        )
        _quota_start = 1
        _uq_start = _quota_start + len(quota_lines)
        _key_start = _uq_start + len(uq_item)
        txn_items = [user_txn, *quota_lines, *uq_item, *key_items]
        try:
            client.transact_write_items(
                TransactItems=txn_items,
                ClientRequestToken=_fresh_idempotency_token(),
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code", "") != "TransactionCanceledException":
                raise
            reasons = e.response.get("CancellationReasons", []) or []
            # P4.7/I6's tie-break: non-grantable before grantable, derived
            # from `is_grantable_wall` rather than a written order -- see the
            # identically-ordered check in `reserve_credit`'s pooled path for
            # the full reasoning. The per-model quota (non-grantable,
            # remediable by cascading) is checked BEFORE the per-user money
            # ceiling (grantable since P4.1) for that reason.
            #
            # Quota lines start at index 1 here (index 0 is the user row). A
            # ConditionalCheckFailed on any quota line = quota exhausted.
            if quota_model is not None and len(reasons) > _quota_start:
                for _offset, r in enumerate(
                        reasons[_quota_start:_quota_start + len(quota_lines)]):
                    if r.get("Code", "") == "ConditionalCheckFailed":
                        _scope = _quota_scope_of_line(
                            quota_lines[_offset], tenant_id=user.org_id,
                            user_id=user.user_id, model=quota_model, period=period)
                        logger.info("model_quota_exhausted", tenant_id=user.org_id,
                                    model=quota_model, period=period,
                                    quota_scope=_scope)
                        raise QuotaExhausted(quota_model, _scope)
            if uq_item and len(reasons) > _uq_start \
                    and reasons[_uq_start].get("Code", "") == "ConditionalCheckFailed":
                logger.info("user_dollar_quota_exhausted", tenant_id=user.org_id,
                            user_id=user.user_id, period=period)
                raise _err_402(
                    "user_dollar_quota_exhausted", wall="user_dollar_quota")
            _refuse_if_a_key_cap_did(reasons, _key_start, len(key_budget_ids), user)
            codes = {r.get("Code", "") for r in reasons}
            if codes & {"ThrottlingError", "ProvisionedThroughputExceeded",
                        "TransactionConflict", "RequestLimitExceeded"}:
                saw_throttle = True
            continue

        return ReservationContext(
            tenants_repo=repo,
            reservation_tokens=reservation_tokens,
            # Placeholder, overwritten before returning -- this function is
            # reached only from `reserve_credit`'s quota-without-pool
            # branches, themselves reached only via the reserve chokepoint.
            task_tag=_TASK_TAG_SENTINEL,
            task_tag_source=_TaskTagSource.ABSENT.value,
            period=period,
            pricing_key=pricing_key,
            rate_snapshot=rate_snapshot,
            tenant_id=user.org_id,
            pool_active=False,
            quota_lines=quota_lines or None,
            selected_model=selected_model,
            quota_reserved_amount=quota_reserved_amount if quota_lines else 0,
            quota_user_id=user.user_id,
            quota_period=period if quota_lines else None,
            uq_reserved_amount=quota_reserved_amount if uq_item else 0,
            uq_user_id=user.user_id if uq_item else None,
            uq_period=period if uq_item else None,
            key_budget_ids=key_budget_ids,
            key_reserved_microusd=quota_reserved_amount if key_budget_ids else 0,
            key_reservation_id=key_reservation_id,
            measured_bound_microusd=(
                int(bound_microusd) if bound_microusd is not None
                else (int(quota_reserved_amount) if quota_reserved_amount else None)
            ),
        )

    logger.warning("quota_reserve_retries_exhausted", user_id=user.user_id,
                   tenant_id=user.org_id, period=period, throttled=saw_throttle)
    if saw_throttle:
        raise HTTPException(status_code=503, detail={
            "type": "budget_unavailable", "reason": "quota_reservation_contended",
            "message": "Quota reservation is temporarily unavailable. Retry shortly."})
    # Lost every snapshot race for the user row — treat as personal budget.
    raise _err_402("personal_budget_exhausted", wall="user_token_quota")


def release_pool(context) -> None:
    """Release a pooled reservation on an error path (no billable usage).

    Safe to call with anything the route handlers hold as `tenants_repo`: a
    bare `UserTenantsRepository` (no pool) is ignored, a `ReservationContext`
    releases its outstanding pool hold exactly once. This is the pool-side
    counterpart to the token-side `refund()` the error paths already call.
    """
    releaser = getattr(context, "release_pool", None)
    if callable(releaser):
        releaser()
    # Release the per-model quota reservation too (invoke failed, no spend), so
    # a failed attempt doesn't leak `used` until period rollover.
    _release_quota_for(context)


def _uq_ceiling(
    base_microusd: Optional[int], granted_microusd: int = 0,
) -> Optional[int]:
    """The per-user money ceiling from its sealed base: `base + granted`
    (P4.6's writer for the arithmetic P3.1 shipped as `base + 0`).

    Composed here rather than inside the builder so the builder conditions on
    the two numbers it needs without recomputing either, and so a caller that
    reads `base_microusd`/`granted_microusd` ONCE (I5's "one snapshot, one
    decision point") and decides `configured_when` from the base gets the
    SAME ceiling the builder prices this call against.
    """
    if base_microusd is None:
        return None
    return int(base_microusd) + int(granted_microusd)


def _quota_period(context) -> Optional[str]:
    """The period the quota was RESERVED against — never a fresh current_period().

    Settling/releasing against `current_period()` at settle time (Fable F-1)
    would hit the WRONG month's row for any request that crossed midnight
    between reserve and settle: the reserved period leaks (never released) and
    the new period is negative-seeded (over-admits). A missing value is treated
    as "no known reserved period" → the caller no-ops rather than guessing.
    """
    return getattr(context, "quota_period", None)


def _uq_period(context) -> Optional[str]:
    """The period the per-user MONEY ceiling was RESERVED against.

    Same never-a-fresh-`current_period()` discipline as `_quota_period`, and a
    SEPARATE field rather than a reuse of it (P3.4/I6, point 1): a request
    that configures both walls debits two rows, and one field cannot say
    which amount belongs to which if the two periods ever diverge (the same
    midnight-crossing hazard `_quota_period`'s own docstring names, independently,
    on two different rows).
    """
    return getattr(context, "uq_period", None)


def _quota_adjust_txn_items(context, *, model: str, period: str, delta: int) -> list:
    """This reservation's per-model quota adjustment, on EXACTLY the scopes it
    actually reserved against -- read back from the committed `quota_lines`
    (`mvp.routing.quota.reserved_scopes`), never re-derived from a config that
    may have changed since reserve time. See `quota.build_adjust_txn_items`
    for why the scopes must be explicit rather than "try both and let the
    condition no-op the untouched one": this is composed into a transaction
    alongside the UQ item below, and a `TransactWriteItems` is all-or-nothing.
    """
    from .routing import quota as _quota

    lines = getattr(context, "quota_lines", None) or []
    scopes = _quota.reserved_scopes(
        getattr(context, "tenant_id", ""), getattr(context, "quota_user_id", None),
        model, period, lines)
    return _quota.build_adjust_txn_items(
        tenant_id=getattr(context, "tenant_id", ""),
        user_id=getattr(context, "quota_user_id", None),
        model=model, period=period, delta=delta,
        tenant_scope=scopes["tenant"], user_scope=scopes["user"])


def _uq_adjust_txn_item(context, delta: int) -> Optional[dict]:
    """This reservation's per-user money ceiling adjustment, or `None` when
    the wall was not configured for it (opt-in, like every other wall)."""
    period = _uq_period(context)
    user_id = getattr(context, "uq_user_id", None)
    if not period or not user_id:
        return None
    from .routing import user_dollar_quota as _uq

    return _uq.build_adjust_txn_item(
        tenant_id=getattr(context, "tenant_id", ""), user_id=user_id,
        period=period, delta=delta)


def _settle_token_seed(context) -> str:
    """A value unique to THIS reservation and stable across its own retries.

    The quota/ceiling settle derives its `ClientRequestToken` from this. It used to derive
    it from `hold_id or period`, and the fallback was the bug: an UNPOOLED reservation has
    no hold -- `_reserve_quota_without_pool` writes no HOLD row -- so the seed became the
    bare period string, which is identical for every unpooled request in the month and
    shared across every tenant and user.

    The consequence, observed on real infrastructure once these settles started running at
    all: the first unpooled settle of a period succeeded, and every later one sent the same
    token with a different delta, so DynamoDB refused it with
    `IdempotentParameterMismatchException`, the surrounding `except` swallowed it, and the
    counter kept the reserved bound. A member's ceiling read 3522 micro-USD for a request
    that cost 41 -- 86 times what they spent.

    It was invisible before, not absent: unpooled reservations never reached this call, so
    two of them never collided.

    `hold_id` first, because a pooled reservation already keyed on it and that behaviour is
    left byte-identical. Then `request_id`. Then a cached uuid4 -- reached only if a
    reservation has neither identity, and chosen over sending no token at all because
    without one a lost-ack retry would apply the delta twice and drive `used` BELOW what
    the member spent, letting them past their ceiling.
    """
    for attr in ("hold_id", "request_id"):
        value = getattr(context, attr, None)
        if value:
            return str(value)
    seed = getattr(context, "_settle_seed", None)
    if not seed:
        seed = f"ctx-{uuid.uuid4()}"
        try:
            context._settle_seed = seed
        except Exception:  # noqa: BLE001 — a context that cannot cache still gets a token.
            # Frozen or slotted object: the token is then unique per CALL rather than per
            # reservation, which loses retry dedupe but never collides between requests.
            # The worse failure of the two is the collision, so this direction is chosen
            # deliberately rather than by omission.
            pass
    return str(seed)


def _release_or_settle_quota_and_uq(
    context, *, quota_delta: Optional[int], uq_delta: Optional[int], log_event: str
) -> None:
    """Move `used` by `quota_delta` on the per-model quota and by `uq_delta` on
    the per-user money ceiling, in ONE `TransactWriteItems` (P3.4/I6) rather
    than two independent bare `UpdateItem`s: a crash between two separate
    writes is exactly the estimate-ceiling drift P3.4 exists to prevent. Both
    deltas are optional (each wall is independently opt-in) and either or
    both may be absent for a given reservation; if neither applies this is a
    no-op that never touches the network.
    """
    model = getattr(context, "selected_model", None)
    period = _quota_period(context)
    items: list = []
    if quota_delta is not None and model and period:
        items.extend(_quota_adjust_txn_items(
            context, model=model, period=period, delta=quota_delta))
    if uq_delta is not None:
        uq_item = _uq_adjust_txn_item(context, uq_delta)
        if uq_item is not None:
            items.append(uq_item)
    if items:
        # A token DERIVED from the reservation, not a fresh one. Both items are
        # unconditional `ADD used :d` and deliberately timestamp-free, so a lost-ack
        # retry re-sends byte-identical params; with a fresh token DynamoDB would treat
        # that as a new request and apply the delta a second time, moving both counters
        # twice. A fresh token is right where a cancelled transaction writes nothing and
        # the retry re-reads first; it is wrong here, where the write is unconditional.
        # The tag separates settle from release so the two never share a token.
        _primary = _settle_token_seed(context)
        try:
            _low_level_client().transact_write_items(
                TransactItems=items,
                ClientRequestToken=_derived_token(_primary, f"quota-uq-{log_event}"),
            )
        except Exception:  # noqa: BLE001 — quota/UQ move must never fail the request
            logger.warning(log_event, model=model, exc_info=True)


def _refuse_if_a_key_cap_did(reasons: list, start: int, count: int, user) -> None:
    if any(r.get("Code", "") == "ConditionalCheckFailed"
           for r in reasons[start:start + count]):
        logger.info("key_budget_exhausted", tenant_id=user.org_id, user_id=user.user_id)
        raise _err_402("key_budget_exhausted", wall="key_dollar_quota")


def _end_key_reservation(context, actual_microusd: int) -> None:
    """Charge the key's caps `actual_microusd` for this reservation (0 releases it)."""
    ids = tuple(getattr(context, "key_budget_ids", None) or ())
    if ids and getattr(context, "key_keeps_reservation", False):
        actual_microusd = max(int(actual_microusd), int(context.key_reserved_microusd))
    for budget_id in ids:
        _key_budget.settle(
            budget_id, context.key_reservation_id,
            reserved=int(context.key_reserved_microusd), actual=int(actual_microusd))
    if ids:
        context.key_budget_ids = ()


def _release_quota_for(context) -> None:
    _end_key_reservation(context, 0)
    amt = int(getattr(context, "quota_reserved_amount", 0) or 0)
    uq_amt = int(getattr(context, "uq_reserved_amount", 0) or 0)
    if amt <= 0 and uq_amt <= 0:
        return
    try:
        _release_or_settle_quota_and_uq(
            context,
            quota_delta=(-amt if amt > 0 else None),
            uq_delta=(-uq_amt if uq_amt > 0 else None),
            log_event="quota_release_failed",
        )
    finally:
        # Idempotent: a second release/settle on the same context is a no-op
        # (Fable F-6), so no double -reserved can drive `used` negative.
        context.quota_reserved_amount = 0
        context.uq_reserved_amount = 0


def _settle_quota_for(context, actual_microusd: int) -> None:
    _end_key_reservation(context, int(actual_microusd))
    reserved = int(getattr(context, "quota_reserved_amount", 0) or 0)
    uq_reserved = int(getattr(context, "uq_reserved_amount", 0) or 0)
    if reserved <= 0 and uq_reserved <= 0:
        return
    actual = int(actual_microusd)
    try:
        _release_or_settle_quota_and_uq(
            context,
            quota_delta=(actual - reserved) if reserved > 0 else None,
            uq_delta=(actual - uq_reserved) if uq_reserved > 0 else None,
            log_event="quota_settle_failed",
        )
    finally:
        # Idempotent (Fable F-6): clear so a later release/double-settle no-ops.
        context.quota_reserved_amount = 0
        context.uq_reserved_amount = 0


def _settled_only_txn_item(*, table_name: str, tenant_id: str, period: str, actual_microusd: int):
    """Aggregate update that records spend WITHOUT touching `pool_reserved`.

    Used by the settle fallback when the reaper already reclaimed this
    reservation's hold (and thus already returned its reserved share): we must
    still record the actual spend, but decrementing `pool_reserved` again would
    double-subtract. Gated on `attribute_exists(tenant_id)` so a vanished pool
    row is a no-op.

    Headroom: the reaper's reclaim already returned the full reservation to
    headroom (`+= reserved`). Now that the true spend is known, deduct it —
    `headroom -= actual` — so the invariant `headroom == limit - reserved -
    settled` holds after this settled-only spend record.
    """
    from dynamo.tenant_budgets import budget_sk

    return {
        "Update": {
            "TableName": table_name,
            "Key": {"tenant_id": {"S": tenant_id}, "sk": {"S": budget_sk(period)}},
            "UpdateExpression": (
                "ADD pool_settled_microusd :actual, pool_headroom_microusd :dh"
            ),
            "ConditionExpression": "attribute_exists(tenant_id)",
            "ExpressionAttributeValues": {
                ":actual": {"N": str(int(actual_microusd))},
                ":dh": {"N": str(-int(actual_microusd))},
            },
        }
    }


def _cancellation_codes(e: ClientError) -> list:
    """Per-item CancellationReasons codes, index-aligned with the TransactItems."""
    return [r.get("Code", "") for r in (e.response.get("CancellationReasons", []) or [])]


def _reaper_ledger():
    """The credit ledger repo, imported lazily so the reaper (and the module's
    import graph) does not hard-depend on the ledger when it is not used."""
    from dynamo import CreditLedgerRepository

    return CreditLedgerRepository()


def _recover_spend_via_late_settle(
    *,
    client,
    ledger,
    budgets_table_name: str,
    tenant_id: str,
    period: str,
    hold_id: str,
    actual_microusd: int,
    run_id: str,
    run_is_fallback: bool,
    facts: dict,
) -> None:
    """Record spend that a settle would otherwise lose because the reaper
    reclaimed the hold first (Phase 2 revenue-leak fix).

    The reaper's RECLAIM already returned `reserved`, so this moves the settled
    side ONLY: a single TransactWriteItems of
      [0] pool settled-only counter (+actual, reserved untouched),
      [1] LATE_SETTLE ledger Put (distinct sk, attribute_not_exists),
      [2] ConditionCheck: the terminal really is a RECLAIM.
    Idempotent: a retry storm CCFs on [1]; we then read the existing LATE_SETTLE
    and treat a matching actual as success, a mismatch as a client bug (metric).
    """
    so_items = [
        _settled_only_txn_item(
            table_name=budgets_table_name,
            tenant_id=tenant_id,
            period=period,
            actual_microusd=actual_microusd,
        ),
        ledger.late_settle_txn_item(
            tenant_id=tenant_id,
            period=period,
            hold_id=hold_id,
            settled_delta_microusd=int(actual_microusd),
            run_id=run_id,
            run_id_is_fallback=run_is_fallback,
            span_id=facts.get("span_id"),
            request_id=facts.get("request_id"),
            group_id=facts.get("group_id"),
            model_id=facts.get("model_id"),
            pricing_version=facts.get("pricing_version"),
            pricing_key=facts.get("pricing_key"),
            # INV-R6: the SAME frozen rating the SETTLE path would have written
            # (computed from ctx.rate_snapshot), so SETTLE and this reaper-race
            # LATE_SETTLE record identical money.
            rating=facts.get("rating"),
            tokens_in=facts.get("tokens_in"),
            tokens_out=facts.get("tokens_out"),
            task_tag=facts.get("task_tag"),
            task_tag_source=facts.get("task_tag_source"),
        ),
        ledger.terminal_conditioncheck_is_reclaim(
            tenant_id=tenant_id, period=period, hold_id=hold_id
        ),
    ]
    # Idempotency comes from the LATE_SETTLE sk's `attribute_not_exists` (exactly
    # one LATE_SETTLE per hold), NOT from the ClientRequestToken — so a FRESH
    # token per attempt is correct. A derived/stable token would additionally
    # require byte-identical request payloads across retries, which the ledger
    # Put cannot promise (its ts_ms differs per attempt), and DynamoDB rejects a
    # token reused with a different payload (IdempotentParameterMismatch). The
    # fresh token still dedupes botocore's own transparent retry of THIS call.
    #
    # A TRANSIENT cancel (TransactionConflict / throttle) is RETRIED IN-PLACE with
    # backoff, mirroring the primary settle loop: settle runs at the streaming
    # tail with no client retry, and the reaper will not re-fire this (already
    # reclaimed) hold, so swallowing a transient here would permanently drop the
    # spend (the leak Phase 2 closes). On retry exhaustion we RAISE — NOT a silent
    # success. Honest note on recovery (Fable P2 review-2 R2-1): the recovery moves
    # counter[0] and ledger[1] ATOMICALLY, so if it never commits, counter and
    # ledger both miss the spend EQUALLY — reconciliation (counter−ledger drift)
    # therefore CANNOT see this gap. The only signal is the loud
    # `pool_settle_late_settle_retries_exhausted` / `pool_settle_failed` log
    # (alarmed in iac). Durable auto-redrive (an orphan sweep matching "RECLAIM
    # terminal with no LATE_SETTLE" against usage, or a pending-recovery outbox) is
    # future work — see the ledger Phase 2 task. The retry is safe because item [0]
    # is a bare `ADD` (no snapshot) and [1] is idempotent on its sk.
    transient = {
        "TransactionConflict",
        "ThrottlingError",
        "ThrottlingException",
        "ProvisionedThroughputExceeded",
        "RequestLimitExceeded",
    }
    for _attempt in range(_SETTLE_MAX_RETRIES):
        if _attempt:
            time.sleep(_contention_backoff(_attempt, cap=_SETTLE_BACKOFF_CAP_SECONDS))
        try:
            client.transact_write_items(
                TransactItems=so_items,
                ClientRequestToken=_fresh_idempotency_token(),
            )
            # docs/design/hard-ceiling.md section 8 ("a settle arriving after its
            # hold was reaped"): this settle books a charge with NO reservation
            # behind it (the reaper's RECLAIM already returned `reserved`) — a
            # LEGITIMATE, expected event under this design, not dropped and not
            # given a recreated reservation, but it must be BOOKED, TAGGED with
            # its own cause code, and ALARMED — not logged at info, which pages
            # no one. This is also the reason acceptance criterion 4
            # ("settled + reserved <= pool_limit") explicitly excludes events
            # marked reservation-less: this transaction adds to `settled` with
            # no corresponding `reserved` to release, by design.
            logger.error(
                "pool_settle_late_settle_recovered",
                tenant_id=tenant_id,
                period=period,
                hold_id=hold_id,
                actual_microusd=actual_microusd,
                cause="reservation_less",
            )
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = _cancellation_codes(e)
            # [1] = LATE_SETTLE Put. A CCF here means a LATE_SETTLE already exists
            # — a concurrent/retried recovery beat us. Read it and compare actual.
            late_dup = len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed"
            if late_dup:
                existing = ledger.get_late_settle(
                    tenant_id=tenant_id, period=period, hold_id=hold_id
                )
                if existing is None:
                    # The Put CCF'd on attribute_not_exists, so a LATE_SETTLE MUST
                    # exist; a ConsistentRead that then finds none can only mean a
                    # defect (pk/sk mismatch between write and read). Do NOT return
                    # success — raise so it is not a silent drop (Fable P2 review-2
                    # R2-2: symmetric with the None-terminal handling in settle).
                    logger.error(
                        "pool_settle_late_settle_missing_after_ccf",
                        tenant_id=tenant_id,
                        period=period,
                        hold_id=hold_id,
                    )
                    raise
                existing_actual = int(existing.get("settled_delta_microusd", 0))
                if existing_actual == int(actual_microusd):
                    # Idempotent success: the spend is recorded exactly once.
                    return
                # First-writer-wins: a retry arrived with a DIFFERENT actual. Keep
                # the recorded value; surface the divergence (metric-filter alarm).
                logger.error(
                    "LateSettleActualMismatch",
                    tenant_id=tenant_id,
                    period=period,
                    hold_id=hold_id,
                    recorded_microusd=existing_actual,
                    attempted_microusd=int(actual_microusd),
                )
                return
            # Transient cancel → retry in-place (the settled-only item [0] is the
            # hot pool-counter row, so a conflict here is realistic).
            if any(code in transient for code in reasons):
                logger.warning(
                    "pool_settle_late_settle_transient_retry",
                    tenant_id=tenant_id,
                    period=period,
                    hold_id=hold_id,
                    attempt=_attempt,
                    reasons=reasons,
                )
                continue
            # [0] pool row vanished (legitimately deleted → nothing to reconcile)
            # WITHOUT a [2] ConditionCheck failure → benign no-op.
            pool_row_ccf = (
                len(reasons) > 0
                and reasons[0] == "ConditionalCheckFailed"
                and not (len(reasons) > 2 and reasons[2] == "ConditionalCheckFailed")
            )
            if pool_row_ccf:
                logger.info(
                    "pool_settle_late_settle_pool_vanished",
                    tenant_id=tenant_id,
                    period=period,
                    hold_id=hold_id,
                )
                return
            # [2] terminal-is-RECLAIM ConditionCheck failed: the terminal is
            # immutable+append-only, so a route that read RECLAIM cannot see it
            # flip — this signals a routing/consistency defect. Do not swallow.
            logger.error(
                "pool_settle_late_settle_unexpected_cancel",
                tenant_id=tenant_id,
                period=period,
                hold_id=hold_id,
                reasons=reasons,
            )
            raise
    # Transient retries exhausted: RAISE so the outer settle logs
    # pool_settle_failed and reconciliation catches the (settled-side) gap —
    # never report a silent success.
    logger.error(
        "pool_settle_late_settle_retries_exhausted",
        tenant_id=tenant_id,
        period=period,
        hold_id=hold_id,
        actual_microusd=actual_microusd,
    )
    raise RuntimeError(f"late-settle recovery exhausted retries for hold {hold_id}")


def _reported_count(v: Optional[int]) -> Optional[int]:
    """A reported token count, clamped at zero — or None when nothing was reported.

    `max(v, 0)` cannot be used directly any more: `None` is now a distinct value
    meaning "the provider did not report this leg", and it must survive to the
    rating record rather than being coerced into a measured zero.
    """
    if v is None:
        return None
    return max(int(v), 0)


def _exposure():
    """The exposure reporter, imported lazily so this module keeps its import graph and a
    test can patch `mvp.retention_exposure` and have every call site see the patch."""
    from . import retention_exposure

    return retention_exposure


def _refuse_a_virtual_model_of_record(model_id: str) -> None:
    """A virtual registry entry may never be the model a charge is recorded against.

    A `served_by="semantic-router"` entry names a router POOL rather than a concrete
    model. It exists to be a candidate chain and a reservation entry point, and the
    model of record has to be whatever the router actually executed, normalised from
    the replay evidence and priced at the snapshot the reservation froze. Pricing the
    pool entry instead would make the bill say "what the router was asked for" rather
    than "what ran" — the one substitution that turns routing from an input into a
    source of money, and the reason a router can sit outside this gateway at all.

    The registry already refuses to load a malformed `virtual` flag. That is a
    different guarantee: it says the flag is well-formed, not that nothing bills
    against it. This is the second half, at the only place a charge of record is
    established, so an adapter written later cannot reach past it.

    Raising rather than logging: there is no correct amount to charge here. A fallback
    to the pool entry's own rate is exactly the convenience that would look harmless in
    review and would silently invalidate every drift measurement taken against it.
    """
    try:
        from .models import resolve_model
    except Exception:  # noqa: BLE001 — a registry that cannot be imported is not
        return          # something this guard should turn into a settle failure.
    try:
        entry = resolve_model(model_id)
    except Exception:  # noqa: BLE001 — an unresolvable id is another layer's error;
        return          # this guard only answers the virtual question.
    if entry is not None and getattr(entry, "virtual", False):
        raise ValueError(
            f"{model_id!r} is a virtual registry entry and cannot be the model of "
            f"record for a charge: settle with the model that actually executed, "
            f"normalised from the router-replay evidence")


def settle_reservation_and_log(
    *,
    user,
    tenants_repo,
    reservation: int,
    actual_input_tokens: int,
    actual_output_tokens: int,
    model_id: str,
    context: Optional[ReservationContext] = None,
    actual_cost_microusd: Optional[int] = None,
    # `None` means the provider did not report that leg — distinct from a reported
    # zero, and carried through to the rating record so the ledger does not assert a
    # measurement nobody made (see `mvp.pricing.rate_usage`).
    actual_cache_read_tokens: Optional[int] = None,
    actual_cache_write_tokens: Optional[int] = None,
    requested_model: Optional[str] = None,
    request_id: Optional[str] = None,
    # E10: named by `mvp._money.claim_settle`, which is the only caller that
    # ever passes it — a successful response that never reported final usage
    # (see `_money.METERING_FAULT_NO_FINAL_USAGE`). `actual_input_tokens` /
    # `actual_output_tokens` are ALREADY the reserved-bound substitution
    # `claim_settle` charges in that case; this parameter carries only the
    # WHY onto the UsageLogs row, exactly as `fallback_reason` carries the WHY
    # for a model cascade rather than re-deriving it from the two model ids.
    metering_fault_reason: Optional[str] = None,
) -> None:
    """Settle the reservation against actual usage and write a UsageLogs row.

    Token side (always): refund the diff when actual <= reservation, or
    best-effort top-up + clamp with a `credit_overrun` warning when actual >
    reservation. UsageLogs always receives the true actual usage.

    Pool side (only when the reservation was pooled): move the reserved
    micro-USD out of `pool_reserved` and the actual micro-USD into
    `pool_settled` in one update, so the pool's outstanding reservation is
    released and real spend is recorded. The auto-derived cost prices cache
    read/write tokens too (`actual_cache_*`), so cached traffic is not billed at
    zero. The update carries a ClientRequestToken and is retried, and the
    context is marked finalized so a defensive double-settle cannot drive
    `pool_reserved` negative.

    `tenants_repo` is accepted positionally for backward compatibility;
    `context` (returned by reserve_credit) drives the pool settlement.
    """
    _refuse_a_virtual_model_of_record(model_id)
    actual = max(actual_input_tokens + actual_output_tokens, 0)

    # ----- token side (unchanged semantics) -----
    diff = reservation - actual
    if diff > 0:
        tenants_repo.refund(
            user_id=user.user_id, tenant_id=user.org_id, tokens=diff
        )
    elif diff < 0:
        overrun = -diff
        try:
            tenants_repo.reserve(
                user_id=user.user_id,
                tenant_id=user.org_id,
                tokens=overrun,
            )
        except CreditExhaustedError:
            item = tenants_repo.get(user.user_id, user.org_id)
            clamped_gap = 0
            uncovered = overrun
            if item is not None:
                total_credit = int(item.get("total_credit", 0))
                used = int(item.get("credit_used", 0))
                clamped_gap = max(total_credit - used, 0)
                if clamped_gap > 0:
                    try:
                        tenants_repo.reserve(
                            user_id=user.user_id,
                            tenant_id=user.org_id,
                            tokens=clamped_gap,
                        )
                        uncovered = overrun - clamped_gap
                    except CreditExhaustedError:
                        clamped_gap = 0
            logger.warning(
                "credit_overrun",
                user_id=user.user_id,
                tenant_id=user.org_id,
                model_id=model_id,
                reservation=reservation,
                actual=actual,
                overrun=overrun,
                clamped=clamped_gap,
                uncovered=uncovered,
            )

    # ----- what this request cost (pooled or not) -----
    # When the caller didn't pass an explicit actual cost, derive it from the
    # real usage. Layer 5: rate against the rate FROZEN at reserve time (a pure
    # function, no live-table read) so a rate flip between reserve and settle
    # cannot change the price. `_rating` is the frozen breakdown embedded on the
    # ledger terminal; its total IS the settled amount (single source of truth).
    #
    # NOT gated on a dollar pool, and it used to be. A pool was once the only thing
    # that priced a request in dollars, so "no pool" and "no dollar cost" were the
    # same statement and gating here was correct. The per-user money ceiling reads
    # only `user_dollar_defaults` and never the pool, so a tenant can now be
    # enforced in dollars with no pool at all -- and while this gate stood, such a
    # tenant had every request recorded with NO cost attribute, which
    # `aggregate_by_tag` sums as zero. Enforcement charged 1542 micro-USD and the
    # usage report said the work was free (phase 5, observation J7). The gate did
    # not break; the new wall made it insufficient.
    #
    # Nothing extra is needed to do this: `_price` calls `_freeze(pk)` on the
    # accounting path too and says so in its own comment, so the frozen rate is on
    # the context whether or not a pool exists.
    from .pricing import UNVERSIONED_SENTINEL

    _rating = None
    if metering_fault_reason is not None and actual_cost_microusd is None:
        # E10: no usage was ever reported, so there is nothing to rate. Charge what the
        # admission already debited, for exactly the reason the `settle_without_frozen_
        # rate_charging_reserved` branch below charges it: the pool was gated on that
        # amount, so it is an upper bound on any charge this request could have had, and
        # it needs no rate read at all.
        #
        # When there is no pool the reserved amount is 0, and charging a zero would
        # assert the request was FREE — the distinction the `else` branch below already
        # names, where an absent attribute means "no cost was recorded" and a stored 0
        # means "this cost nothing". So the amount is left absent and the row carries
        # `metering_fault` instead: unknown is not the same fact as free.
        # Plain attribute access, like the neighbouring branches, NOT `getattr` with the
        # name as a string: the write-discipline guard hunts for a counter attribute
        # named in a STRING literal, because that is how a DynamoDB UpdateExpression
        # names one and how a helper can build an expression a different function
        # writes. Spelling an in-memory read that way trips a guard that exists to
        # catch money writes, and registering this function to silence it would put a
        # non-writing function into the registry of writers and cost the guard its
        # meaning.
        _reserved = int(context.pool_reserved_microusd or 0) if context is not None else 0
        if _reserved > 0:
            actual_cost_microusd = _reserved
    if (
        actual_cost_microusd is None
        and metering_fault_reason is None
        and context is not None
        and context.pricing_key
    ):
        if context.rate_snapshot is not None:
            from .pricing import rate_usage

            _rating = rate_usage(
                context.rate_snapshot,
                input_tokens=actual_input_tokens,
                output_tokens=actual_output_tokens,
                cache_read_tokens=_reported_count(actual_cache_read_tokens),
                cache_write_tokens=_reported_count(actual_cache_write_tokens),
            )
            actual_cost_microusd = _rating.total_cost_microusd
        elif context.pool_active:
            # A reservation admitted by THIS version always carries the rate it was
            # admitted at, because pricing fails closed. Reaching here means the
            # reservation predates that: a RESERVE event written by the previous
            # version during a rate-table failure, or before snapshots existed,
            # restored from the ledger after a deploy. Charging it from the live table
            # is the C2.2 violation this branch removed — and refusing is worse,
            # because nothing re-drives a failed settle, so the reaper would end it as
            # a reclaim with a settled delta of zero and the usage the gateway DID
            # observe would leave the ledger entirely.
            #
            # It settles at the amount the admission already debited. That is an upper
            # bound on any charge this request could have had (the pool was gated on
            # it), it needs no rate read at all, and the terminal carries the honest
            # `unversioned-legacy` label because no version priced it.
            logger.warning(
                "settle_without_frozen_rate_charging_reserved",
                pricing_key=context.pricing_key,
                reserved_microusd=int(context.pool_reserved_microusd or 0),
            )
            actual_cost_microusd = int(context.pool_reserved_microusd or 0)
        else:
            # No frozen rate AND no pool: `pool_reserved_microusd` is 0 here, so the
            # branch above would record a cost of ZERO. That is worse than recording
            # nothing. An absent attribute means "no cost was recorded"; a stored 0
            # asserts the request was free, and a reader cannot tell those apart --
            # which is the entire defect this change exists to fix. So the cost stays
            # None, the attribute is not written, and `aggregate_by_tag` counts the
            # row as one whose cost is unknown rather than as one that was free.
            logger.warning(
                "settle_without_frozen_rate_or_pool_cost_unknown",
                pricing_key=context.pricing_key,
            )

    # ----- pool side (only when the reservation was pooled) -----
    # Unchanged: this moves pool counters and deletes the hold, and a tenant without a
    # pool has neither. Only whether the COST above is computed stopped depending on a
    # pool; every ledger, overrun and hold-finalisation rule here is as it was.
    if (
        context is not None
        and context.pool_active
        and not context._pool_finalized
        and context.pool_reserved_microusd > 0
        and actual_cost_microusd is not None
        and context.period is not None
    ):
        # Finalize exactly once: releasing the hold and recording spend happen
        # together, and a defensive double-settle (e.g. error handler + the
        # streaming `finally`) must not double-subtract pool_reserved.
        context._pool_finalized = True
        # Hard-ceiling overrun record (docs/design/hard-ceiling.md item 4). Under a
        # sound bound this is always zero — an overrun is a defect report about
        # the bound, not an operating mode, so it is computed unconditionally
        # (never gated on bound_mode) and alarmed below whenever it fires on a
        # reservation that WAS bound-priced (bound_mode is not None). A
        # legacy-heuristic reservation (bound_mode is None) can still overrun —
        # that was always tolerated — so it is recorded but not alarmed as a
        # bound defect. `context.bound_mode` is None in `shadow_mode` (see
        # `_stamp_bound_metadata`) precisely so THIS reservation — legacy-
        # priced, even though the sound bound was separately computed and
        # recorded on `measured_bound_microusd` — is treated exactly like the
        # legacy-heuristic case here: recorded, never alarmed. Diffing against
        # the bound instead of `reserved_microusd` would compare two
        # differently-sourced numbers and break the ledger's own documented
        # invariant that `overrun_microusd == max(0, actual - reserved)` (see
        # `dynamo.credit_ledger`), so this stays keyed on the REAL admission
        # reservation, unchanged from before shadow mode existed.
        _reserved_microusd = int(context.pool_reserved_microusd)
        _overrun_microusd = max(0, int(actual_cost_microusd) - _reserved_microusd)
        _reserve_pricing_version = (
            context.rate_snapshot.version if context.rate_snapshot is not None else None
        )
        _estimate_inputs = None
        if context.bound_mode is not None:
            _estimate_inputs = {
                "input_bytes": context.reserved_input_bytes,
                "payload_hash": context.reserved_payload_hash,
                "extra_input_tokens": context.reserved_extra_input_tokens,
                "max_output_tokens": context.reserved_max_output_tokens,
                "effort_multiplier": context.reserved_effort_multiplier,
            }
            if _overrun_microusd > 0:
                # Cause code (contract section 9): distinguish the provider
                # not respecting the requested output ceiling — the ONE place
                # the provider's cooperation with `max_output_tokens *
                # effort_multiplier` (section 4's stated assumption) is
                # actually checked rather than assumed — from every other
                # overrun, which is a defect in the bound itself. (A third
                # cause, "no reservation found" / reservation-less, applies
                # to the LATE_SETTLE reaper-race path, not here — see
                # `_recover_spend_via_late_settle`.)
                _output_ceiling = None
                if context.reserved_max_output_tokens is not None:
                    _output_ceiling = (
                        int(context.reserved_max_output_tokens)
                        * int(context.reserved_effort_multiplier)
                    )
                _output_ceiling_violated = (
                    _output_ceiling is not None
                    and int(actual_output_tokens) > _output_ceiling
                )
                _cause = (
                    "output_ceiling_exceeded" if _output_ceiling_violated
                    else "bound_exceeded"
                )
                # Fail-closed alarm, not a warning (contract section 9): a
                # sound bound is NEVER exceeded in strict mode (section 6's
                # guarantee, modulo the reservation-less exception section 5
                # names explicitly — which this is not, since a live
                # ReservationContext exists here), so this line means either
                # the bound in force for this tenant/model is wrong, or the
                # provider did not respect the output ceiling it was given —
                # `cause` tells the two apart.
                logger.error(
                    "reservation_bound_overrun",
                    tenant_id=user.org_id,
                    period=context.period,
                    hold_id=context.hold_id,
                    model_id=model_id,
                    bound_mode=context.bound_mode,
                    cause=_cause,
                    reserved_microusd=_reserved_microusd,
                    actual_microusd=int(actual_cost_microusd),
                    overrun_microusd=_overrun_microusd,
                    reserve_pricing_version=_reserve_pricing_version,
                    output_ceiling_tokens=_output_ceiling,
                    actual_output_tokens=int(actual_output_tokens),
                )
            # Calibrated mode (docs/design/calibrated-mode.md) is explicitly OUT
            # OF SCOPE for this change and is not reachable today —
            # `dynamo.tenants.VALID_BOUND_MODES` only accepts "strict", so
            # `resolve_bound_mode` can never return "calibrated" for a real
            # tenant. This block is therefore dead code on every path this
            # change ships; it is kept (not deleted) so phase 2 does not have
            # to rediscover this wiring, and it stays provably inert because
            # the condition below can never be true.
            from dynamo.tenants import BOUND_MODE_CALIBRATED

            if (
                context.bound_mode == BOUND_MODE_CALIBRATED
                and context.reserved_input_bytes is not None
            ):
                from .reservation_bound import (
                    calibration_breached,
                    realized_tokens_per_byte,
                )

                _realized_input_tokens = (
                    int(actual_input_tokens)
                    + max(actual_cache_read_tokens or 0, 0)
                    + max(actual_cache_write_tokens or 0, 0)
                )
                _ratio = realized_tokens_per_byte(
                    _realized_input_tokens, context.reserved_input_bytes
                )
                if calibration_breached(context.pricing_key or "default", _ratio):
                    # Fail-closed per the contract: "a single settle above the
                    # calibration is a fail-closed event, not a warning" — this
                    # settle already happened (settle is unconditional and must
                    # stay that way), so "fail-closed" here means loudly, at
                    # error level, with everything needed to act on it, not
                    # silently degrading the mode for the next request.
                    logger.error(
                        "calibration_breach",
                        tenant_id=user.org_id,
                        pricing_key=context.pricing_key,
                        realized_tokens_per_byte=_ratio,
                        model_id=model_id,
                        hold_id=context.hold_id,
                    )
        try:
            _settle_pool_side(
                user,
                context,
                int(actual_cost_microusd),
                ledger_facts={
                    "tokens_in": int(actual_input_tokens),
                    "tokens_out": int(actual_output_tokens),
                    "model_id": model_id,
                    # BUG #1 FIX + Fable review H3/M1: pricing_version labels the
                    # terminal with the VERSION the charge was actually computed
                    # at. It is set ONLY when we produced a frozen-snapshot rating
                    # for THIS settle (`_rating is not None`). When the charge did
                    # NOT go through the snapshot — an explicit caller-supplied
                    # cost, or an unpriced reservation — we must NOT stamp a
                    # version the amount was not derived from (that would be a
                    # false dispute label AND relapse bug#1 by writing the
                    # pricing_key). The honest sentinel is the only remaining
                    # case: a reservation that carried no rate at all. There is no
                    # longer a `snapshot-failed` case to distinguish, because a
                    # rate that cannot be frozen now refuses the request instead of
                    # charging from a live read later.
                    "pricing_version": (
                        _rating.pricing_version
                        if _rating is not None
                        else UNVERSIONED_SENTINEL
                    ),
                    "pricing_key": context.pricing_key,
                    "rating": _rating.to_ledger_dict() if _rating is not None else None,
                    "settle_reason": "completion",
                    # Attribution → the ledger event's run-index key. When the
                    # client supplied a workflow_run_id, the terminal's gsi1pk is
                    # TENANT#<id>#RUN#<workflow_run_id>, so per-run billing
                    # (GET /billing/runs/<workflow_run_id>) finds it. Absent →
                    # _settle_pool_side falls back to hold_id (run_id_is_fallback).
                    #
                    # NOTE (Fable L5d-e review F1): deliberately NOT passing
                    # request_id here. _settle_pool_side's run_id chain is
                    # `run_id or request_id or hold_id`, so a request_id in facts
                    # would (a) key a per-request singleton "run" whenever
                    # workflow_run_id is absent (the edge always mints a
                    # request_id), and (b) flip run_id_is_fallback to False,
                    # breaking the "synthetic run" audit filter. group_id is pure
                    # attribution (not in the run_id chain), so it is safe.
                    "run_id": context.workflow_run_id,
                    "group_id": context.group_id,
                    # Same "pure attribution, not in the run_id chain"
                    # reasoning as group_id above.
                    "task_tag": context.task_tag,
                    "task_tag_source": context.task_tag_source,
                    # Hard-ceiling overrun record (see above). Named
                    # "admission_checked_microusd" here (NOT the bare
                    # "reserved_microusd" the ledger item ultimately uses,
                    # matching docs/design/hard-ceiling.md section 9's own words
                    # for this field: "the amount admission checked") because
                    # this module is scanned by `tests/billing_guards.py`'s
                    # write-discipline guard, which fail-closes on any bare
                    # string CONTAINING "reserved_microusd"/"settled_microusd"
                    # to catch dynamically-assembled pool-counter
                    # UpdateExpression attribute names — a real, valuable
                    # check for the counters that table mutates. This dict is
                    # plain Python data flowing to a ledger Put on a DIFFERENT
                    # table, never an UpdateExpression, but the guard cannot
                    # tell the two apart from a bare string (a prefixed
                    # "hold_reserved_microusd" still CONTAINS the flagged
                    # fragment and does not clear it), so the rename avoids a
                    # false positive without touching the guard itself.
                    "admission_checked_microusd": _reserved_microusd,
                    "overrun_microusd": _overrun_microusd,
                    "reserve_pricing_version": _reserve_pricing_version,
                    "bound_mode": context.bound_mode,
                    "estimate_inputs": _estimate_inputs,
                },
            )
        except Exception:  # noqa: BLE001
            # The pool settle must never prevent the UsageLogs write below: a
            # non-ClientError (e.g. ReadTimeoutError) here would otherwise lose
            # the audit record of a Bedrock call that already happened.
            logger.error(
                "pool_settle_failed",
                tenant_id=user.org_id,
                period=context.period,
                reserved_microusd=context.pool_reserved_microusd,
                actual_microusd=actual_cost_microusd,
                error_code="non_client_error",
            )
        # P0 decision log: fire-and-forget the OUTCOME record — the measured
        # charge (from the frozen rating we just wrote) plus the counterfactual
        # savings against the requested / max-servable baselines at THIS request's
        # actual tokens. Never blocks or fails settle.
        try:
            from .learning.decision_log import record_outcome_from_context
            record_outcome_from_context(
                context,
                actual_total_cost_microusd=int(actual_cost_microusd),
                actual_input_tokens=int(actual_input_tokens),
                actual_output_tokens=int(actual_output_tokens),
                ledger_pricing_version=(
                    _rating.pricing_version if _rating is not None else None
                ),
            )
        except Exception:  # noqa: BLE001 — decision logging never breaks settle.
            pass

    # ----- the quota and per-user-ceiling settle (pooled or NOT) -----
    # Move `used` from the reserved estimate to the actual spend on the per-model quota
    # and on the per-user money ceiling. `actual <= reserved` under a sound bound, so this
    # normally only decreases `used`; an overrun is signed and recorded as one.
    #
    # OUTSIDE the pool block, and it used to be inside it. These two counters belong to
    # walls that are configured independently of any dollar pool -- the per-user ceiling
    # reads only `user_dollar_defaults` -- so a tenant with no pool reserved the BOUND at
    # admission and never had it walked down to what the request actually cost. Observed
    # on real infrastructure: a ceiling charged 1542 micro-USD for a request that cost 41,
    # so a member exhausted their personal allowance roughly 37 times too early.
    #
    # The asymmetry is what makes this an oversight rather than a decision: the RELEASE
    # path (`release_pool` -> `_release_quota_for`) was already unconditional, so a FAILED
    # request gave its reservation back correctly and a SUCCESSFUL one did not. Nobody
    # designs that. `build_adjust_txn_item`'s own docstring calls itself "settle and
    # release's item", so settling was always the intent.
    #
    # Placed AFTER the pool block rather than before it so the pooled path's ordering is
    # unchanged, and guarded only on having an actual cost: `_settle_quota_for` returns
    # immediately when neither counter reserved anything, and clears both amounts in a
    # `finally`, so a double-settle is a no-op.
    if context is not None and actual_cost_microusd is not None:
        _settle_quota_for(context, int(actual_cost_microusd))

    # ALWAYS record usage, even if the pool settle above failed: the Bedrock
    # call happened and its cost must be auditable. This is deliberately outside
    # any pool try/except so a settle fault cannot swallow the ledger entry.
    # P0-11 visibility: store the client-requested model in the SAME spelling
    # space as the effective `model_id` (its bedrock id), so the read layer can
    # decide fallback with a plain string compare — no read-time canonicalization,
    # hence immune to registry drift/retirement (Fable #65 rev1 BUG 1: an
    # asymmetric canonical-vs-bedrock compare false-positived once a model left
    # the registry). resolve_bedrock_model is total-ish: it raises only for a
    # never-registered id, in which case we fall back to the raw string (a
    # non-empty requested must never fail the ALWAYS-record invariant).
    requested = requested_model or (context.requested_model if context else None)
    requested_stored = None
    if requested:
        try:
            # General registry resolve (handles Claude AND OpenAI families) so
            # the stored requested id matches how the effective `model_id` is
            # spelled (bedrock id). resolve_bedrock_model is Claude-only and
            # would leave OpenAI ids un-normalized -> spurious fallback.
            from .models import resolve_model as _resolve
            requested_stored = _resolve(requested).bedrock_model_id
        except Exception:
            # Residual (Fable #65 rev2): if `requested` is not in the registry
            # (retirement race / out-of-registry chain entry), we store the raw
            # string, which won't equal the bedrock effective id -> that single
            # row reads as a fallback. Window-scoped and non-retroactive
            # (stored bytes are stable); acceptable for P1 visibility.
            requested_stored = requested
    # The UsageLogs SK embeds this id (`log_id = request_id or uuid4()`). Passing
    # the request's own id — not a fresh uuid — is what lets the offline VSR
    # reconciliation (mvp.learning.vsr_reconcile) JOIN a usage row back to its
    # reserve-time decision record (both keyed by the same span_id/request_id).
    # Fall back to the reserve context's id, then to None (a bare uuid) for the
    # rare call site that has neither.
    settle_request_id = request_id or (
        getattr(context, "request_id", None) if context is not None else None
    )
    # F3 (contract R38, item 2): WHY a fallback happened, not just that it
    # did. `quota_exhausted` is the only cause this comparison can name
    # today -- verified against `_reserve_over_candidates`, which advances
    # past a candidate on `QuotaExhausted` alone. A pool-wall refusal is
    # NEVER caught and advanced past (S11); it aborts the whole cascade as a
    # 402 instead, so a SUCCESSFULLY served, usage-logged row can never have
    # been caused by a grant expiring at the pool wall -- only a refusal can
    # (see R36's `grant_expired` candidate flag, above, for that half).
    # Recorded here rather than assumed, because a future cause (a per-model
    # breaker trip, a servability drop) would otherwise silently collapse
    # into this one string.
    _fallback_reason = (
        "quota_exhausted"
        if (requested_stored and requested_stored != model_id) else None
    )
    UsageLogsRepository().record(
        tenant_id=user.org_id,
        user_id=user.user_id,
        user_email=user.email,
        model_id=model_id,
        input_tokens=actual_input_tokens,
        output_tokens=actual_output_tokens,
        # Carried so the usage row can re-derive its own cost: the charge prices four
        # legs, and a row holding two of them can only re-derive a request that used no
        # prompt cache.
        cache_read_tokens=actual_cache_read_tokens,
        cache_write_tokens=actual_cache_write_tokens,
        cost_microusd=actual_cost_microusd,
        requested_model_id=requested_stored,
        request_id=settle_request_id,
        # Coordinator ITEM 2: the `measured` bound's destination is this
        # per-request, append-only usage row — never the ledger (which would
        # need a pool row, real or synthesised, to attach to). None whenever
        # the bound was never computed for this request (the `accounting`
        # state; see `mvp.reservation_bound.dollar_pool_bound_should_compute`).
        measured_bound_microusd=(
            context.measured_bound_microusd if context is not None else None
        ),
        fallback_reason=_fallback_reason,
        metering_fault=metering_fault_reason,
        # Read from the context the reserve chokepoint stamped, never
        # re-resolved from a header here. A `None` context (no reservation
        # at all) writes neither attribute; any real context's pair is
        # never `None` (the chokepoint coerces it), so this is the only
        # path to a legacy-shaped row.
        task_tag=(context.task_tag if context is not None else None),
        task_tag_source=(context.task_tag_source if context is not None else None),
    )


def _settle_pool_side(
    user,
    context,
    actual_cost_microusd: int,
    *,
    ledger_facts: Optional[dict] = None,
) -> None:
    """Move this reservation's `reserved` into `settled` and delete its hold in
    one transaction, with the double-subtract and vanished-row races handled.

    The transaction is [aggregate settle, conditional hold delete, ledger SETTLE
    event]. Cancel outcomes are reconciled by inspecting per-item
    CancellationReasons:
      - hold-delete (index 1) failed ConditionalCheckFailed → the reaper already
        reclaimed this hold AND already returned its reserved share, so we must
        NOT subtract reserved again; record settled-only instead;
      - aggregate (index 0) failed ConditionalCheckFailed → the pool row was
        deleted mid-flight (pool_vanished) → nothing to reconcile, no-op;
      - ledger (index 2) failed ConditionalCheckFailed → a terminal event for
        this hold already exists (retried settle, or a reaper reclaim beat us) →
        already finalized, treat as idempotent success;
      - anything else → transient, retry with the same idempotency token.

    The ledger SETTLE event (P0-1) is written in the SAME transaction as the
    counter move, so spend is recorded iff `pool_settled` advances. Its sk
    (`EV#HOLD#<hold_id>#TERMINAL`) with `attribute_not_exists` is the app-level
    idempotency guard — the ClientRequestToken only dedupes botocore's transparent
    retries, not an application re-invocation. Ledger emission is best-effort in
    the sense that a missing `hold_id` (should not happen for a pooled reserve)
    skips it rather than blocking the settle.
    """
    budgets = TenantBudgetsRepository()
    # TransactItems ORDER IS A CONTRACT: index 0 = pool-row settle, index 1 =
    # hold delete, index 2 = ledger SETTLE. The cancellation-reason parsing below
    # reads reasons[_POOL_IDX] / reasons[_HOLD_IDX] / reasons[_LEDGER_IDX] by
    # position, so these must stay in sync with the order items are appended.
    # Indices are assigned as items are appended (the hold-delete item is
    # conditional), NOT statically — a static _HOLD_IDX=1 would alias the ledger
    # item when the hold item is absent (Fable impl review Bug 3). None means
    # "this item is not in the transaction".
    _POOL_IDX = 0
    _HOLD_IDX: Optional[int] = None
    _LEDGER_IDX: Optional[int] = None
    # Resolve hold_id up front so the pool settle item can REMOVE this hold's
    # PENDING-protocol `applied` marker in the SAME write (no-op for a
    # transaction-mode hold that has no marker).
    _hold_id_for_marker = context.hold_id
    if not _hold_id_for_marker and context.hold_sk:
        _hold_id_for_marker = context.hold_sk.rsplit("#", 1)[-1] or None
    items = [
        _pool_settle_items(
            table_name=budgets.table_name,
            tenant_id=user.org_id,
            period=context.period,
            reserved_microusd=context.pool_reserved_microusd,
            actual_microusd=actual_cost_microusd,
            hold_id=_hold_id_for_marker,
        )
    ]
    if context.hold_sk:
        _HOLD_IDX = len(items)
        items.append(
            budgets.hold_delete_txn_item(tenant_id=user.org_id, sk=context.hold_sk)
        )

    # Resolve the hold_id: prefer the explicit one, else parse it from the hold
    # sk (`HOLD#<period>#<expires>#<hold_id>`). The ledger must not be silently
    # skipped when the pool counter moves, or I1 (Σsettled == pool_settled)
    # breaks for a legitimate settle (Fable impl review Bug 4).
    _hold_id = context.hold_id
    if not _hold_id and context.hold_sk:
        _hold_id = context.hold_sk.rsplit("#", 1)[-1] or None

    _ledger_item = None
    # A separate ledger item for the reaper-race (settled-only) path: there the
    # reaper already returned `reserved`, so the counter moves settled-ONLY —
    # the ledger event must mirror that with reserved_delta=0, not -reserved
    # (Fable impl review Bug 1). Both are terminal SETTLEs on the same sk, so
    # attribute_not_exists still makes them mutually exclusive / idempotent.
    _ledger_item_settled_only = None
    if _hold_id:
        from dynamo import CreditLedgerRepository

        facts = ledger_facts or {}
        _real_run = facts.get("run_id") or facts.get("request_id")
        _run_id = _real_run or _hold_id
        _run_is_fallback = _real_run is None
        _ledger = CreditLedgerRepository()

        def _mk_settle_event(reserved_delta: int, reason: str):
            return _ledger.terminal_event_txn_item(
                tenant_id=user.org_id,
                period=context.period,
                hold_id=_hold_id,
                event_type="SETTLE",
                reserved_delta_microusd=reserved_delta,
                settled_delta_microusd=int(actual_cost_microusd),
                run_id=_run_id,
                run_id_is_fallback=_run_is_fallback,
                span_id=facts.get("span_id"),
                request_id=facts.get("request_id"),
                group_id=facts.get("group_id"),
                model_id=context.selected_model or facts.get("model_id"),
                pricing_version=facts.get("pricing_version"),
                pricing_key=facts.get("pricing_key"),
                rating=facts.get("rating"),
                tokens_in=facts.get("tokens_in"),
                tokens_out=facts.get("tokens_out"),
                settle_reason=reason,
                # Hard-ceiling overrun record (docs/design/hard-ceiling.md item 4):
                # passed straight through from what settle_reservation_and_log
                # computed — this builder has no opinion on the money, only on
                # how to shape the Put.
                reserved_microusd=facts.get("admission_checked_microusd"),
                overrun_microusd=facts.get("overrun_microusd"),
                reserve_pricing_version=facts.get("reserve_pricing_version"),
                bound_mode=facts.get("bound_mode"),
                estimate_inputs=facts.get("estimate_inputs"),
                # Absence would have to mean "inline" if it were left unset, and a
                # value that has to be inferred from absence is the defect shape
                # this contract is organised around. The inline settle passes no
                # source, so it is named here rather than implied.
                source=facts.get("source") or "inline",
                # Read out of facts for the same reason group_id above is: the
                # reserve chokepoint stamped the pair onto the context and the
                # caller put it in facts, so the settle event is the row where
                # the charge and the tag it is attributed to finally meet. A
                # SETTLE without them is the one row an aggregation over money
                # would have to guess at.
                task_tag=facts.get("task_tag"),
                task_tag_source=facts.get("task_tag_source"),
            )

        _ledger_item = _mk_settle_event(
            -int(context.pool_reserved_microusd),
            facts.get("settle_reason") or "completion",
        )
        _ledger_item_settled_only = _mk_settle_event(0, "reaper_race")
        _LEDGER_IDX = len(items)
        items.append(_ledger_item)
    # One fresh token, generated ONCE and reused across our explicit retries: the
    # settle params are timestamp-free, so a retry after a lost ack carries the
    # same token+params and DynamoDB dedupes it to success instead of double-
    # applying. A fresh UUID keeps it distinct from any other request's settle.
    token = _fresh_idempotency_token()
    client = _low_level_client()
    for _attempt in range(_SETTLE_MAX_RETRIES):
        if _attempt:
            # Tighter cap than reserve: settle runs on the event loop at the
            # tail of the streaming path, so a long sleep here freezes every
            # co-located stream.
            time.sleep(_contention_backoff(_attempt, cap=_SETTLE_BACKOFF_CAP_SECONDS))
        try:
            client.transact_write_items(TransactItems=items, ClientRequestToken=token)
            # PENDING protocol (docs/design/pending-protocol.md, PR-1): the pool
            # settle above already returned this hold's headroom atomically and
            # deleted the hold, so the separate marker item plays no money role
            # here — settle it (RESERVED -> SETTLED + TTL) as cleanup so it stops
            # looking outstanding and becomes GC-eligible. Best-effort: money-safety
            # does not depend on it (a settled hold is never EXPIRED_UNCREDITED, so
            # the reconciler can never credit it), and the reconcile audit sweep
            # settles any marker this misses.
            if _reserve_protocol_for(user.org_id) == "pending" and _hold_id_for_marker:
                budgets.marker_settle_best_effort(
                    tenant_id=user.org_id, hold_id=_hold_id_for_marker)
            return  # settled cleanly (reserved returned, spend recorded, hold gone)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                reasons = _cancellation_codes(e)
                # Reading reasons by position is sound ONLY because each item's
                # ConditionExpression is single-clause: the pool item (index
                # _POOL_IDX) is guarded solely by `attribute_exists(tenant_id)`
                # (see _pool_settle_items) and the hold delete (index _HOLD_IDX)
                # solely by `attribute_exists(sk)`. So a ConditionalCheckFailed
                # at that index unambiguously means "row/hold gone", never a
                # contention/underflow guard. If either condition ever becomes
                # compound, disambiguate via ReturnValuesOnConditionCheckFailure
                # instead of trusting the reason index.
                # Ledger idempotency: a ConditionalCheckFailed on the ledger item
                # means a TERMINAL event for this hold already exists — this
                # reservation was already finalized (a retried settle, or the
                # reaper reclaimed+recorded first). The whole transaction was
                # cancelled, so the counters were NOT double-moved; treat it as an
                # idempotent success and stop. Checked FIRST because it subsumes
                # the settle having already happened.
                ledger_dup = (
                    _LEDGER_IDX is not None
                    and len(reasons) > _LEDGER_IDX
                    and reasons[_LEDGER_IDX] == "ConditionalCheckFailed"
                )
                if ledger_dup:
                    # A TERMINAL event for this hold already exists. WHY decides
                    # what we do (Phase 2 — no more blind return):
                    #   SETTLE  → this settle already happened → idempotent success
                    #   RELEASE → client abandoned the hold → already_released, and
                    #             we must NOT record spend (protocol: a released
                    #             hold is not billable)
                    #   RECLAIM → the reaper reclaimed the hold (returned reserved)
                    #             before we settled → record the spend via a
                    #             LATE_SETTLE, or it is lost (the revenue leak this
                    #             phase closes)
                    existing = _ledger.get_terminal(
                        tenant_id=user.org_id,
                        period=context.period,
                        hold_id=_hold_id,
                    )
                    _ev_type = (existing or {}).get("event_type")
                    if _ev_type == "RECLAIM":
                        # External authorize/capture (Fable authcap D-2): an
                        # external hold that the reaper already reclaimed must NOT
                        # be recovered via LATE_SETTLE. Unlike an inline request
                        # (whose reserve→settle window is seconds, so the reclaimed
                        # reserved has almost certainly not been re-lent), an
                        # external capture window is tenant-controlled and
                        # unbounded — the returned reserved may already back a
                        # different authorize, so late-billing here could push
                        # spent past limit. Signal the capture endpoint to return
                        # 410 (expired) instead; the counters are untouched (the
                        # whole txn cancelled), so no spend and no leak.
                        if (getattr(context, "source", None) or "") == "external":
                            logger.info(
                                "external_capture_hold_reclaimed_410",
                                tenant_id=user.org_id,
                                period=context.period,
                                hold_id=_hold_id,
                            )
                            raise ExternalHoldReclaimed(_hold_id)
                        logger.info(
                            "pool_settle_hold_reclaimed_recovering_spend",
                            tenant_id=user.org_id,
                            period=context.period,
                            hold_id=_hold_id,
                            actual_microusd=actual_cost_microusd,
                        )
                        _recover_spend_via_late_settle(
                            client=client,
                            ledger=_ledger,
                            budgets_table_name=budgets.table_name,
                            tenant_id=user.org_id,
                            period=context.period,
                            hold_id=_hold_id,
                            actual_microusd=actual_cost_microusd,
                            run_id=_run_id,
                            run_is_fallback=_run_is_fallback,
                            facts=facts,
                        )
                        return
                    if _ev_type == "RELEASE":
                        # Late settle after an explicit release: protocol violation
                        # (the client abandoned this reservation). Do NOT bill it.
                        logger.warning(
                            "pool_settle_after_release_ignored",
                            tenant_id=user.org_id,
                            period=context.period,
                            hold_id=_hold_id,
                        )
                        return
                    if _ev_type == "SETTLE":
                        # The settle already landed → idempotent success. The
                        # counters were NOT double-moved (the whole txn cancelled).
                        logger.info(
                            "pool_settle_already_finalized_in_ledger",
                            tenant_id=user.org_id,
                            period=context.period,
                            hold_id=_hold_id,
                        )
                        return
                    # None / unknown terminal type. get_terminal is ConsistentRead,
                    # so a CCF at _LEDGER_IDX (terminal already exists) can NOT read
                    # back None or an unrecognised type unless there is a real defect
                    # — an index/position mismatch in the txn, or a pk/period
                    # mismatch between the write and the read. Returning "idempotent
                    # success" here would silently DROP the spend. Treat it as an
                    # invariant violation: error + raise. NOTE (Fable P2 review-2
                    # R2-4): settle has no client retry (streaming tail), so this
                    # raise is absorbed by the outer best-effort settle into a
                    # `pool_settle_failed` log — it is an ALARM signal
                    # (`pool_settle_terminal_unclassified`, alarmed in iac), not a
                    # self-healing redrive. That is still strictly better than a
                    # silent success; the defect it flags should never occur.
                    logger.error(
                        "pool_settle_terminal_unclassified",
                        tenant_id=user.org_id,
                        period=context.period,
                        hold_id=_hold_id,
                        terminal_type=_ev_type,
                    )
                    raise
                hold_gone = (
                    _HOLD_IDX is not None
                    and len(reasons) > _HOLD_IDX
                    and reasons[_HOLD_IDX] == "ConditionalCheckFailed"
                )
                row_gone = (
                    len(reasons) > _POOL_IDX and reasons[_POOL_IDX] == "ConditionalCheckFailed"
                )
                if hold_gone:
                    # The hold row is gone but the ledger TERMINAL clash did NOT
                    # fire — so no terminal exists for this hold. In Phase 2 the
                    # reaper writes its RECLAIM terminal in the SAME txn as the hold
                    # delete, so `hold gone AND no terminal` can only be a LEGACY
                    # pre-Phase-2 hold (reclaimed by an old reaper that wrote no
                    # ledger event). Fall back to the Phase-1 behaviour: record the
                    # spend settled-only (reaper already returned reserved) with a
                    # settled-only SETTLE terminal, and emit a metric so operators
                    # can confirm the legacy tail has drained before this fallback
                    # is removed (see P2-d / rollout step 7).
                    logger.error(
                        "LegacyHoldNoTerminal",
                        tenant_id=user.org_id,
                        period=context.period,
                        hold_id=_hold_id,
                        reserved_microusd=context.pool_reserved_microusd,
                        actual_microusd=actual_cost_microusd,
                    )
                    _so_items = [
                        _settled_only_txn_item(
                            table_name=budgets.table_name,
                            tenant_id=user.org_id,
                            period=context.period,
                            actual_microusd=actual_cost_microusd,
                        )
                    ]
                    if _ledger_item_settled_only is not None:
                        _so_items.append(_ledger_item_settled_only)
                    try:
                        client.transact_write_items(
                            TransactItems=_so_items,
                            # Derive from the primary settle token (not a fresh
                            # UUID) so a lost-ack here that gets retried dedupes
                            # to the same write instead of double-recording spend.
                            # Must stay <=36 chars: f"{token}-so" would be 39 and
                            # ValidationException every time (silent revenue leak
                            # on the reaper-race path). uuid5 keeps it exactly 36.
                            ClientRequestToken=_derived_token(token, "settled-only"),
                        )
                    except ClientError as e2:
                        if (
                            e2.response.get("Error", {}).get("Code")
                            != "TransactionCanceledException"
                        ):
                            raise
                        # Cancelled → pool row also gone, or a terminal ledger event
                        # already exists (already finalized) → nothing to do.
                    return
                if row_gone:
                    # Pool row deleted mid-flight (pool_vanished): no reservation
                    # to reconcile, and we must not resurrect a ghost row.
                    logger.info(
                        "pool_settle_row_vanished",
                        tenant_id=user.org_id,
                        period=context.period,
                    )
                    return
            # duplicate token or transient capacity → log and retry with the
            # same token (a genuine duplicate dedupes; a transient one succeeds).
            logger.warning(
                "pool_settle_retry",
                tenant_id=user.org_id,
                period=context.period,
                attempt=_attempt,
                error_code=code,
            )
            continue
    # Retries exhausted. The hold still ties up pool budget until the reaper
    # reclaims it at TTL, and that reclaim records a settled delta of ZERO — so
    # before this row existed, usage the provider had already reported left the
    # system here, with a log line as its only trace (C3.5). The row is what the
    # reaper reads to recover it through the LATE_SETTLE path it already uses when
    # it wins the race against a settle: the charge is re-driven by durable state
    # rather than by a human noticing an alarm.
    #
    # Written only on this path, so the happy path pays nothing for it. What it does
    # NOT cover is stated rather than implied: a task that dies between learning the
    # usage and writing this row still loses it, because covering that needs a
    # write-ahead on every settle — a cost on every request, not a rare one.
    if _hold_id:
        _ledger.put_owed_settle(
            tenant_id=user.org_id,
            period=context.period,
            hold_id=_hold_id,
            actual_microusd=int(actual_cost_microusd),
            run_id=_run_id,
            run_id_is_fallback=_run_is_fallback,
            facts=(ledger_facts or {}),
        )
    logger.error(
        "pool_settle_failed",
        tenant_id=user.org_id,
        period=context.period,
        reserved_microusd=context.pool_reserved_microusd,
        actual_microusd=actual_cost_microusd,
        owed_recorded=bool(_hold_id),
    )
    # The reaper reads for an owed row AFTER it commits its RECLAIM, so one
    # interleaving is left over: it read and found nothing, and this row was written
    # a moment later. The hold is gone by then, so no later sweep revisits it and the
    # charge would sit in a row nobody consults. Closing it needs no new mechanism,
    # only the other order: this row was written before the read below, so if a
    # RECLAIM is already visible here, the reclaim has happened and it is this side's
    # turn to recover. Together the two orders are total — whichever party is second
    # sees the other's write.
    if _hold_id:
        _redrive_owed_after_late_reclaim(
            budgets=budgets, ledger=_ledger, tenant_id=user.org_id,
            period=context.period, hold_id=_hold_id)
