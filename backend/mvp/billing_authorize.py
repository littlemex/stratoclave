"""External authorize / capture / void API (P0 — Layer 5 external billing).

Lets a tenant reserve ("authorize") a dollar amount from its pool for a
non-LLM action, then later "capture" (settle) or "void" (release) it from a
SEPARATE HTTP call. The design principle (Fable authcap) is that the MONEY
LOGIC IS NOT FORKED: capture reuses the exact `_settle_pool_side` and void the
exact `release_pool` the inline request path uses; only the ReservationContext's
CONSTRUCTION differs (rehydrated from the ledger rather than held in memory).
So Phase-2's terminal mutual-exclusion and Layer-5's frozen rating carry over
unchanged, and the only new money-adjacent code is the reserve's IDEMP row
(idempotent authorize) and the rehydrate.

Endpoints (all under /api/mvp/billing):
  POST /authorize                         (billing:write, Idempotency-Key header)
  POST /authorizations/{id}/capture       (billing:write)
  POST /authorizations/{id}/void          (billing:write)
  GET  /authorizations/{id}               (billing:read)

authorization_id is an OPAQUE token `auth_<base64url(hold_id|period|hold_sk)>`
(no GSI, no reverse index). It is addressing, not authorization: the ledger PK
is ALWAYS built from the authenticated tenant_id, so a token from another tenant
can only ever address the caller's OWN partition, where the hold does not exist
→ 404. Tampering with a token yields a non-existent hold → the conditional txn
simply fails; no money invariant can break.

Idempotency / double-capture (Fable authcap C): authorize dedupes on the
required `Idempotency-Key` header via an IDEMP ledger row in the reserve txn.
Capture/void need NO new idempotency mechanism — they ride Phase-2's single
TERMINAL sk with `attribute_not_exists`, so at most one of settle/release/reclaim
lands per hold. A loser reads the terminal and maps it to a deterministic
response (see `_terminal_response`).

Expiry (Fable authcap D; C9.3): `expires_at_epoch` means one thing — past that
instant the authorization cannot be captured, whether or not a sweep has run.
Two paths reach the same 410: a hold the reaper already RECLAIM'd (deliberately
NOT late-settled — the external capture window is tenant-controlled and
unbounded, so late-billing could break the budget invariant; `_settle_pool_side`
raises `ExternalHoldReclaimed`), and a hold still live but past its published
expiry (`_expired`). Void stays available either way, because releasing is what
the reaper would have done anyway.
"""
from __future__ import annotations

import base64
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from core.rate_limit import BILLING_WRITE_RATE_LIMIT, limiter
from dynamo import CreditLedgerRepository
from dynamo.tenant_budgets import TenantBudgetsRepository

from . import _pipeline
from .authz import require_permission
from .deps import AuthenticatedUser, get_current_user


router = APIRouter(prefix="/api/mvp/billing", tags=["mvp-billing-authorize"])

# ttl clamp: an authorize must not sit open forever (unbounded reserved leak) nor
# expire before a normal action completes.
_TTL_MIN_SECONDS = 30
_TTL_MAX_SECONDS = 24 * 60 * 60  # 24h
_TTL_DEFAULT_SECONDS = 300

_TOKEN_PREFIX = "auth_"
_TOKEN_SEP = "|"

# Ceiling on any client-supplied micro-USD amount (C9.4). Not a business limit —
# a tenant's real limit is its pool, and the conditional reserve refuses anything
# above the headroom. This exists because an amount is a client-controlled integer
# that reaches a DynamoDB Number (38 significant digits) and a JSON body a browser
# parses as a double (exact to 2**53 ≈ 9e15). Without a bound, a large enough
# amount is an unhandled serialization error — a 500 the client can trigger at
# will — and a merely huge one round-trips through a JS client with silently
# changed digits. 1e15 micro-USD is $1,000,000,000 per authorization, which is
# above any real one and below both limits, the same reasoning (and the same
# number) as `dynamo.user_tenants.UNLIMITED_CREDIT` uses for the token cap.
MAX_AMOUNT_MICROUSD = 1_000_000_000_000_000  # 10**15 micro-USD = $1e9


# ---------------------------------------------------------------------------
# opaque authorization token codec (hold_id | period | hold_sk)
# ---------------------------------------------------------------------------


def encode_authorization_id(*, hold_id: str, period: str, hold_sk: str) -> str:
    """`auth_` + urlsafe-base64(hold_id|period|hold_sk), padding STRIPPED.
    Self-contained addressing so no GSI / reverse index is needed. Not a secret
    — the tenant is always taken from the auth context, so the token only
    addresses the caller's own partition. Padding is stripped so the whole token
    is in the URL-path-safe alphabet [A-Za-z0-9_-] (no `=` to percent-encode).

    Precondition (Fable authcap review-1 codec / review-3 H): the three fields
    must not contain the `|` separator, or decode would mis-split. hold_id is a
    uuid4 and period is YYYY-MM (neither can contain `|`), and hold_sk is
    HOLD#<period>#<expiry>#<hold_id> — none contain `|`. We assert it anyway so a
    future caller with a laxer id cannot silently corrupt addressing."""
    for field in (hold_id, period, hold_sk):
        if _TOKEN_SEP in field:
            raise ValueError(f"authorization token field must not contain {_TOKEN_SEP!r}")
    raw = _TOKEN_SEP.join((hold_id, period, hold_sk)).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return _TOKEN_PREFIX + b64


def decode_authorization_id(token: str) -> tuple[str, str, str]:
    """Decode → (hold_id, period, hold_sk). Raises 404 on any malformed token
    (never 400 — a bad token is indistinguishable from a non-existent
    authorization, and we do not want a decoding oracle).

    SECURITY — cross-field binding (Fable authcap review-3 High + codec gap #1):
    the three fields are decoded from ONE token but are used against DIFFERENT
    rows downstream — the C-1 gate reads the RESERVE event by hold_id, while
    rehydrate reads the HOLD row by hold_sk. If they were not bound, a MIXED
    token (hold_id of my legit external hold + hold_sk of a *different* hold)
    would build a context from mismatched rows and drift pool_reserved. We bind
    them here at the single entry point: hold_sk MUST be exactly
    `HOLD#<period>#<something>#<hold_id>`, so all three fields describe the same
    hold. A mismatch is a 404 (a forged/mixed token is not a real authorization).
    """
    if not token or not token.startswith(_TOKEN_PREFIX):
        raise HTTPException(status_code=404, detail="authorization not found")
    try:
        body = token[len(_TOKEN_PREFIX):]
        # Re-add the stripped base64 padding (len must be a multiple of 4).
        pad = (-len(body)) % 4
        raw = base64.urlsafe_b64decode((body + "=" * pad).encode("ascii"))
        hold_id, period, hold_sk = raw.decode("utf-8").split(_TOKEN_SEP, 2)
    except Exception:  # noqa: BLE001 — any decode failure is a 404, not a 400.
        raise HTTPException(status_code=404, detail="authorization not found")
    if not hold_id or not period or not hold_sk:
        raise HTTPException(status_code=404, detail="authorization not found")
    # Cross-field binding: hold_sk must be the sk for THIS (period, hold_id).
    if hold_sk != _expected_hold_sk_shape(period, hold_id, hold_sk):
        raise HTTPException(status_code=404, detail="authorization not found")
    return hold_id, period, hold_sk


def _expected_hold_sk_shape(period: str, hold_id: str, hold_sk: str) -> str:
    """Return `hold_sk` iff it is a well-formed sk binding (period, hold_id):
    `HOLD#<period>#<expiry>#<hold_id>` with a numeric expiry. Otherwise return a
    sentinel that cannot equal hold_sk, so the caller's equality check fails
    (→404). Binding both the prefix (period) and the suffix (hold_id) is what
    defeats the mixed-token attack; the middle segment is the reaper's expiry."""
    prefix = f"HOLD#{period}#"
    suffix = f"#{hold_id}"
    if hold_sk.startswith(prefix) and hold_sk.endswith(suffix):
        middle = hold_sk[len(prefix):len(hold_sk) - len(suffix)]
        if middle.isdigit():
            return hold_sk
    return "\x00invalid-hold-sk-binding"


def _expiry_epoch(period: str, hold_id: str, hold_sk: str) -> int:
    """The expiry instant this authorization was issued with, read back out of its
    own sk (`HOLD#<period>#<expiry>#<hold_id>`) — the same number `authorize`
    returned as `expires_at_epoch`, and the same one the reaper range-scans on.

    Safe to parse without re-validating: `decode_authorization_id` has already
    established that the middle segment is all digits, and every path into an
    external endpoint goes through it. A hold whose sk somehow carried no expiry
    would have 404'd there rather than arriving here."""
    middle = hold_sk[len(f"HOLD#{period}#"):len(hold_sk) - len(f"#{hold_id}")]
    return int(middle)


def _expired(period: str, hold_id: str, hold_sk: str) -> bool:
    """C9.3 — expiry means ONE thing: past this instant the authorization cannot be
    captured. It used to mean only "the reaper MAY now reclaim", which left a
    window where the status read said the hold was live, the client's own
    `expires_at_epoch` had passed, and a capture still charged the pool. Which of
    those a client saw depended on whether a sweep had run — the answer to "can I
    still capture this?" was decided by traffic.

    The check is a read of the clock rather than a condition inside the settle
    transaction, and that is sufficient rather than a compromise: expiry is
    monotone in time, so an observation that the instant has passed can never be
    invalidated by a concurrent write. What the non-atomic check gives up is only
    the boundary case — a capture admitted microseconds before the instant whose
    transaction commits just after it — and that case is INSIDE the guarantee, not
    outside it: the money moved for an authorization that was live when the gateway
    began the move. (An expiry condition on the hold-delete item was the other
    option and was rejected: `_settle_pool_side` disambiguates transaction
    cancellations by item position, which is sound only while each item's condition
    is single-clause. Buying atomicity we do not need by making that reasoning
    unsound is the trade that produces the next defect.)

    Void is deliberately NOT gated: it only returns headroom, which is exactly what
    the reaper would do, so refusing it would strand budget to no one's benefit.

    The instant comes out of the client's own token, so it is only trustworthy
    where the caller has already been made to prove the token addresses a real
    hold: both call sites read the HOLD row at exactly this sk first and only
    consult the clock when that read returned a row, so the expiry compared here
    is the one the gateway wrote. A token carrying a forged later expiry does not
    buy a capture — it addresses a hold that does not exist."""
    return _now_epoch() >= _expiry_epoch(period, hold_id, hold_sk)


def _now_epoch() -> int:
    """Wall clock as whole seconds. A named seam so a test can move the clock past
    an authorization's expiry without touching the clock moto and botocore read."""
    return int(time.time())


# ---------------------------------------------------------------------------
# request / response models
# ---------------------------------------------------------------------------


class AuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_microusd: int = Field(
        ..., gt=0, le=MAX_AMOUNT_MICROUSD,
        description="dollar amount to hold, micro-USD",
    )
    ttl_seconds: Optional[int] = Field(default=None, ge=1)
    description: Optional[str] = Field(default=None, max_length=500)
    workflow_run_id: Optional[str] = Field(default=None, max_length=200)


class AuthorizeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization_id: str
    amount_microusd: int
    expires_at_epoch: int
    status: str  # "authorized"
    # True when a duplicate Idempotency-Key replayed the ORIGINAL authorization
    # (no new hold created). Surfaced in the body rather than via a 201/200 split
    # so a single-status endpoint stays simple for the CLI/clients.
    replayed: bool = False


class CaptureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actual_amount_microusd: int = Field(
        ..., ge=0, le=MAX_AMOUNT_MICROUSD,
        description="amount to capture, micro-USD",
    )


class CaptureResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization_id: str
    captured_microusd: int
    terminal: str  # "SETTLE"


class VoidResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization_id: str
    terminal: str  # "RELEASE"


class AuthorizationStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization_id: str
    tenant_id: str
    amount_microusd: int
    status: str  # authorized | captured | voided | expired
    terminal: Optional[str] = None
    captured_microusd: Optional[int] = None


def _clamp_ttl(ttl_seconds: Optional[int]) -> int:
    if ttl_seconds is None:
        return _TTL_DEFAULT_SECONDS
    return max(_TTL_MIN_SECONDS, min(int(ttl_seconds), _TTL_MAX_SECONDS))


def _request_fingerprint(body: "AuthorizeRequest") -> str:
    """A stable hash of the money-bearing request fields, stored on the IDEMP row.
    On a duplicate Idempotency-Key the reserve compares the incoming fingerprint
    to the stored one and 422s a mismatch (Fable authcap review-1 H-1) — so a key
    reused for a DIFFERENT request never silently replays the wrong hold. ttl is
    EXCLUDED (it does not change what is charged, only the expiry, and clients may
    legitimately retry with a fresher ttl); amount / description / run_id are the
    identity of the authorization."""
    import hashlib
    import json as _json

    payload = _json.dumps(
        {
            # capture_mode is pinned so a future units-mode request cannot replay
            # onto an amount-mode authorization that happens to share amount/desc
            # (Fable authcap review-4 L-A). Today it is always "amount".
            "capture_mode": "amount",
            "amount_microusd": int(body.amount_microusd),
            "description": body.description or "",
            "workflow_run_id": body.workflow_run_id or "",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# POST /authorize
# ---------------------------------------------------------------------------


@router.post("/authorize", response_model=AuthorizeResponse)
@limiter.limit(BILLING_WRITE_RATE_LIMIT)
def authorize(
    request: Request,
    body: AuthorizeRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=200),
    user: AuthenticatedUser = Depends(get_current_user),
    _perm: AuthenticatedUser = Depends(require_permission("billing:write")),
) -> AuthorizeResponse:
    """Reserve `amount_microusd` from the caller's tenant pool. `Idempotency-Key`
    is REQUIRED — a retry with the same key REPLAYS the original authorization
    (no second hold; `replayed=true` in the body), while the same key with a
    DIFFERENT body is 422 `idempotency_key_reuse`. Always 200 (the replay flag is
    in the body, not a 201/200 split). amount-mode only for now (a pricing_key/
    units mode is a documented future extension).

    The authorization_id is a pure function of the hold identity the reserve
    mints, so it is stored in the IDEMP row at write time and a duplicate-key
    replay reconstructs the SAME token deterministically.

    Rate-limited per signed-in caller (`BILLING_WRITE_RATE_LIMIT`, default 60/minute):
    these pool-only endpoints do not call Bedrock, so an un-capped authorize/void
    loop could saturate the shared TenantBudgets-row CAS and starve inline
    inference in the same tenant."""
    _ = request  # the rate limiter reads it from the signature
    ttl = _clamp_ttl(body.ttl_seconds)
    fingerprint = _request_fingerprint(body)
    try:
        result = _pipeline.reserve_external_authorization(
            tenant_id=user.org_id,
            amount_microusd=body.amount_microusd,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            # The id is a pure function of the hold identity (all minted inside
            # the reserve), so it is stored in the IDEMP row at write time and a
            # duplicate-key replay recomputes the SAME id — no placeholder rewrite.
            authorization_id_factory=lambda hold_id, period, hold_sk: (
                encode_authorization_id(hold_id=hold_id, period=period, hold_sk=hold_sk)
            ),
            ttl_seconds=ttl,
            description=body.description,
            workflow_run_id=body.workflow_run_id,
        )
    except _pipeline.ExternalAuthorizeNoPool:
        # A tenant with no pool cannot authorize; 404 so pool existence is not an
        # oracle to an external caller (matches the run-billing read surface).
        raise HTTPException(status_code=404, detail="no pool budget for tenant/period")
    except _pipeline.IdempotencyKeyReuse:
        # Same key, DIFFERENT request body (or a key collision) — never a silent
        # wrong-authorization replay (Fable authcap review-1 H-1).
        raise HTTPException(
            status_code=422,
            detail={"type": "idempotency_key_reuse",
                    "message": "Idempotency-Key already used for a different request"},
        )
    return AuthorizeResponse(
        authorization_id=result.authorization_id,
        amount_microusd=result.amount_microusd,
        expires_at_epoch=result.expires_at_epoch,
        status="authorized",
        replayed=result.replayed,
    )


# ---------------------------------------------------------------------------
# POST /authorizations/{id}/capture
# ---------------------------------------------------------------------------


@router.post("/authorizations/{authorization_id}/capture", response_model=CaptureResponse)
@limiter.limit(BILLING_WRITE_RATE_LIMIT)
def capture(
    request: Request,
    authorization_id: str,
    body: CaptureRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    _perm: AuthenticatedUser = Depends(require_permission("billing:write")),
) -> CaptureResponse:
    """Settle an open authorization for `actual_amount_microusd` (≤ authorized).

    Rehydrates the ReservationContext from the ledger and calls the UNMODIFIED
    `_settle_pool_side` — so this is byte-identically the inline settle. Idempotency
    and all races are Phase-2's terminal mutual-exclusion: a second capture, a
    capture-vs-void, or a capture-vs-reaper all resolve by reading the terminal.

    Rate-limited per signed-in caller (`BILLING_WRITE_RATE_LIMIT`) — see `authorize`."""
    _ = request  # the rate limiter reads it from the signature
    hold_id, period, hold_sk = decode_authorization_id(authorization_id)
    tenant_id = user.org_id
    # SECURITY (C-1): confirm this token names an EXTERNAL authorization before
    # ANY terminal read or state change — an inline LLM hold's (forgeable) token
    # must 404 on every path, never be captured or have its state mapped.
    _require_external(tenant_id, period, hold_id, hold_sk)
    try:
        ctx = _pipeline.rehydrate_reservation_context(
            tenant_id=tenant_id, period=period, hold_id=hold_id, hold_sk=hold_sk
        )
    except _pipeline.ExternalHoldInconsistent:
        # H-A: the hold's two durable amounts disagree — refuse to settle an
        # inconsistent hold (an alarm is logged in the pipeline). 409, not 500,
        # so a client sees a definitive "this authorization is unsettleable".
        raise HTTPException(
            status_code=409,
            detail={"type": "authorization_inconsistent",
                    "message": "Authorization amounts are inconsistent; contact support."},
        )
    if ctx is None:
        # Hold gone → already captured/voided/reclaimed. Read the terminal to map
        # a deterministic response (200 replay / 409 / 410).
        return _capture_terminal_response(
            tenant_id, period, hold_id, hold_sk, authorization_id,
            body.actual_amount_microusd,
        )

    if _expired(period, hold_id, hold_sk):
        # C9.3: the hold is still live (the reaper has not swept yet), but the
        # instant this authorization published as its expiry has passed, so the
        # answer is the same one a swept hold gives. Checked AFTER the terminal
        # branch above so a replay of a capture that already landed still returns
        # its recorded outcome instead of turning into a 410 later.
        raise HTTPException(status_code=410, detail="authorization expired")

    actual = int(body.actual_amount_microusd)
    if actual > ctx.pool_reserved_microusd:
        # captured ≤ authorized (Fable authcap E). Over-capture would spend beyond
        # the hold and break pool accounting → 422.
        raise HTTPException(
            status_code=422,
            detail={
                "type": "capture_exceeds_authorization",
                "authorized_microusd": ctx.pool_reserved_microusd,
                "requested_microusd": actual,
            },
        )

    try:
        _settle_external(ctx, actual)
    except _pipeline.ExternalHoldReclaimed:
        # The reaper reclaimed this hold before we captured (D-2): 410, NOT
        # late-settled. The counters are untouched.
        raise HTTPException(status_code=410, detail="authorization expired")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        # H-B (Fable authcap review-4): ANY settle failure — a ClientError from a
        # terminal clash (concurrent void), OR a non-ClientError like a
        # ReadTimeout on a settle that may ALREADY have committed — falls back to
        # reading the terminal. If the settle actually landed, the terminal is a
        # SETTLE and the client gets a truthful 200 replay / 409; if it truly
        # failed and the hold is still live, _no_terminal_error returns 503
        # (retryable). This closes the "bare 500 after a committed settle" hole:
        # the client never sees an opaque 500 that hides a real charge.
        return _capture_terminal_response(
            tenant_id, period, hold_id, hold_sk, authorization_id, actual
        )
    return CaptureResponse(
        authorization_id=authorization_id,
        captured_microusd=actual,
        terminal="SETTLE",
    )


def _settle_external(ctx, actual_microusd: int) -> None:
    """Call the UNMODIFIED `_settle_pool_side` for an external capture.

    Builds the same `ledger_facts` the inline settle builds. amount-mode is the
    only mode today: the captured figure is a client-declared fixed amount, NOT
    derived from any rate — so we stamp the DISTINCT `EXTERNAL_AMOUNT_SENTINEL`
    (never a real version) and pass `rating=None`, exactly the honesty rule the
    inline path follows for a snapshot-less charge (Fable authcap review-1 M-4).
    A future units-mode would freeze a rating and pass its real version through
    this same facts dict; there is deliberately NO version-stamping branch here
    until that rating exists (so we cannot label an amount with a version it was
    not derived from)."""
    from .pricing import EXTERNAL_AMOUNT_SENTINEL

    # Defense-in-depth for captured ≤ authorized (Fable authcap review-4 money
    # Gap 2): the endpoint already 422s an over-capture, but that guard is a
    # single Python `if` at one call site. Re-assert the bound HERE, at the money
    # entry point every external capture funnels through, so a future second
    # caller or a refactor that bypasses the endpoint can never push pool_settled
    # past what was authorized. This is a hard invariant, not a user error, so it
    # raises (mapped to 409 by the endpoint) rather than silently clamping.
    actual = int(actual_microusd)
    if actual > int(ctx.pool_reserved_microusd):
        raise _pipeline.ExternalHoldInconsistent(ctx.hold_id or "")

    facts = {
        "model_id": None,
        "pricing_version": EXTERNAL_AMOUNT_SENTINEL,
        "pricing_key": ctx.pricing_key,
        "rating": None,
        "settle_reason": "external_capture",
        "run_id": ctx.workflow_run_id,
        "source": "external",
    }
    _pipeline._settle_pool_side(
        _ExternalUser(ctx.tenant_id), ctx, actual, ledger_facts=facts
    )


class _ExternalUser:
    """Minimal shim for `_settle_pool_side`, which reads ONLY `user.org_id`
    (verified: it never touches user_id/email — UsageLogs is written by the inline
    `settle_reservation_and_log`, which the external capture deliberately does NOT
    call). An external capture is a tenant-level action with no acting end-user,
    so org_id is the tenant. user_id/email are placeholders that never reach a
    money write or a user-keyed side effect (Fable review-1 Low)."""

    def __init__(self, tenant_id: str):
        self.org_id = tenant_id
        self.user_id = ""
        self.email = ""


# ---------------------------------------------------------------------------
# POST /authorizations/{id}/void
# ---------------------------------------------------------------------------


@router.post("/authorizations/{authorization_id}/void", response_model=VoidResponse)
@limiter.limit(BILLING_WRITE_RATE_LIMIT)
def void(
    request: Request,
    authorization_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    _perm: AuthenticatedUser = Depends(require_permission("billing:write")),
) -> VoidResponse:
    """Release an open authorization without charge (RELEASE terminal). Reuses the
    UNMODIFIED `ReservationContext.release_pool`.

    Rate-limited per signed-in caller (`BILLING_WRITE_RATE_LIMIT`) — see `authorize`."""
    _ = request  # the rate limiter reads it from the signature
    hold_id, period, hold_sk = decode_authorization_id(authorization_id)
    tenant_id = user.org_id
    _require_external(tenant_id, period, hold_id, hold_sk)  # C-1: external-only
    try:
        ctx = _pipeline.rehydrate_reservation_context(
            tenant_id=tenant_id, period=period, hold_id=hold_id, hold_sk=hold_sk
        )
    except _pipeline.ExternalHoldInconsistent:
        # H-A: releasing an inconsistent hold by HOLD.amount would drift the
        # ledger's +reserved just as a capture would — refuse (409), don't move it.
        raise HTTPException(
            status_code=409,
            detail={"type": "authorization_inconsistent",
                    "message": "Authorization amounts are inconsistent; contact support."},
        )
    if ctx is None:
        return _void_terminal_response(tenant_id, period, hold_id, hold_sk, authorization_id)
    # release_pool is idempotent + best-effort; it flips the terminal to RELEASE
    # (or no-ops if the reaper reclaimed). Then read the terminal for the honest
    # response — a reclaimed void is 410 (already expired, nothing to release).
    ctx.release_pool()
    return _void_terminal_response(tenant_id, period, hold_id, hold_sk, authorization_id)


# ---------------------------------------------------------------------------
# GET /authorizations/{id}
# ---------------------------------------------------------------------------


@router.get("/authorizations/{authorization_id}", response_model=AuthorizationStatus)
def get_authorization(
    authorization_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    _perm: AuthenticatedUser = Depends(require_permission("billing:read")),
) -> AuthorizationStatus:
    """Status of one authorization: authorized (hold open) / captured / voided /
    expired. tenant_id is pinned from the auth context."""
    hold_id, period, hold_sk = decode_authorization_id(authorization_id)
    tenant_id = user.org_id
    budgets = TenantBudgetsRepository()
    ledger = CreditLedgerRepository()

    # SECURITY (C-1): HOLD-first external check (docs/design/pending-protocol.md).
    # The PENDING protocol writes no synchronous RESERVE event, so the gate reads
    # the HOLD's own `source` when present, falling back to the RESERVE event only
    # for a legacy transaction-mode hold. An inline/forged token 404s on both.
    _require_external(tenant_id, period, hold_id, hold_sk)

    hold = budgets.get_hold(tenant_id=tenant_id, sk=hold_sk)
    # Amount source of truth: the HOLD row (PENDING protocol) if present, else the
    # RESERVE event (legacy). Terminal branches below read the terminal's amount.
    reserve_evt = ledger.get_reserve(tenant_id=tenant_id, period=period, hold_id=hold_id)
    if hold is not None:
        amount = int(hold.get("amount_microusd", 0))
        # A live hold past its published expiry reports `expired`, with no
        # terminal: the reaper has not reclaimed it yet, so no ending has been
        # recorded, but a capture will now be refused (C9.3). Reporting
        # `authorized` here was the other half of expiry meaning two things — a
        # client would read "authorized" and get a 410, or read it and capture,
        # depending only on whether a sweep had run in between.
        return AuthorizationStatus(
            authorization_id=authorization_id, tenant_id=tenant_id,
            amount_microusd=amount,
            status="expired" if _expired(period, hold_id, hold_sk) else "authorized",
        )
    terminal = ledger.get_terminal(tenant_id=tenant_id, period=period, hold_id=hold_id)
    amount = _authorized_amount(reserve_evt, terminal)
    et = (terminal or {}).get("event_type")
    if et == "SETTLE":
        return AuthorizationStatus(
            authorization_id=authorization_id, tenant_id=tenant_id,
            amount_microusd=amount, status="captured", terminal="SETTLE",
            captured_microusd=int(terminal.get("settled_delta_microusd", 0)),
        )
    if et == "RELEASE":
        return AuthorizationStatus(
            authorization_id=authorization_id, tenant_id=tenant_id,
            amount_microusd=amount, status="voided", terminal="RELEASE",
        )
    if et == "RECLAIM":
        return AuthorizationStatus(
            authorization_id=authorization_id, tenant_id=tenant_id,
            amount_microusd=amount, status="expired", terminal="RECLAIM",
        )
    # Hold gone AND no terminal: a legacy/edge state — report expired (the hold no
    # longer holds budget), which is the safe external-facing answer.
    return AuthorizationStatus(
        authorization_id=authorization_id, tenant_id=tenant_id,
        amount_microusd=amount, status="expired",
    )


# ---------------------------------------------------------------------------
# deterministic terminal → response mapping (Fable authcap C table)
# ---------------------------------------------------------------------------


def _authorized_amount(reserve_evt: Optional[dict], terminal: Optional[dict]) -> int:
    """How much this authorization was for, from whichever record still exists.

    The RESERVE event is the natural answer and it is not always there: under the
    PENDING protocol it is an asynchronous projection, so a status read that lands
    between the terminal and the projection had no reserve event and reported the
    amount as ZERO — a captured authorization describing itself as being for
    nothing. The terminal records the reservation it returned, so it can answer the
    same question.

    `reserved_delta_microusd` on a terminal is signed and negative (the reservation
    coming off the counter), except on the reaper-race SETTLE that records
    settled-only with a zero delta; `reserved_microusd` is the admission-checked
    amount when the hard ceiling priced it. Both are tried before giving up, and
    giving up returns zero only when no record carries the figure at all."""
    if reserve_evt:
        return int(reserve_evt.get("reserved_delta_microusd", 0))
    if terminal:
        delta = int(terminal.get("reserved_delta_microusd", 0))
        if delta:
            return abs(delta)
        checked = terminal.get("reserved_microusd")
        if checked is not None:
            return int(checked)
    return 0


def _require_external(tenant_id: str, period: str, hold_id: str,
                      hold_sk: Optional[str] = None) -> None:
    """Raise 404 unless this hold was minted by the external authorize API
    (source=external). The single C-1 gate for capture/void — it must run BEFORE
    any terminal read so an inline hold's (forgeable) token can neither be acted
    on nor have its state observed.

    HOLD-FIRST (docs/design/pending-protocol.md): the PENDING protocol does NOT
    write a synchronous RESERVE ledger event (that is the whole point — the event
    becomes an async projection), so the gate reads the HOLD row's own `source`
    when present. It falls back to the RESERVE event only for a legacy
    transaction-mode hold whose HOLD row carries no `source` (pre-enrichment).
    Both reads are ConsistentRead so a capture immediately after authorize sees
    its own write. A missing/non-external source on BOTH → 404, exactly as for a
    bogus token (fail-closed)."""
    if hold_sk is not None:
        hold = TenantBudgetsRepository().get_hold(tenant_id=tenant_id, sk=hold_sk)
        if hold is not None and "source" in hold:
            if hold.get("source") != "external":
                raise HTTPException(status_code=404, detail="authorization not found")
            return
    ledger = CreditLedgerRepository()
    # Legacy fallback: no HOLD-carried source → the RESERVE event is the authority.
    reserve_evt = ledger.get_reserve(
        tenant_id=tenant_id, period=period, hold_id=hold_id
    )
    if reserve_evt is not None:
        if reserve_evt.get("source") != "external":
            raise HTTPException(status_code=404, detail="authorization not found")
        return
    # The hold is gone and no RESERVE event is readable. That is not "no such
    # authorization": the terminal transaction deletes the hold, and under the
    # PENDING protocol the RESERVE event is an asynchronous projection, so a client
    # capturing and then re-reading its own authorization landed in a window where
    # the only surviving record of it was its ending — and that ending was not
    # consulted. It is now. An ending cannot exist for a reservation that never
    # began, so a terminal marked external is the same authority as a RESERVE event
    # marked external (C9.1).
    terminal = ledger.get_terminal(
        tenant_id=tenant_id, period=period, hold_id=hold_id)
    if terminal is not None and _terminal_source(terminal) == "external":
        return
    raise HTTPException(status_code=404, detail="authorization not found")


def _terminal_source(terminal: dict) -> Optional[str]:
    """Which surface owned the reservation this terminal ended.

    Recorded on the terminal itself for endings written after that field existed.
    A reaper RECLAIM has always copied the hold's own attributes into
    `reaped_hold` before deleting the row, so that is read as the equivalent fact
    rather than duplicated — the reclaim path was already carrying it."""
    direct = terminal.get("source")
    if direct:
        return str(direct)
    raw = terminal.get("reaped_hold")
    if raw:
        import json as _json

        try:
            return str(_json.loads(raw).get("source") or "") or None
        except Exception:  # noqa: BLE001 — a corrupt blob is not an authority.
            return None
    return None


def _no_terminal_error(tenant_id: str, period: str, hold_sk: str) -> HTTPException:
    """Decide the response when a hold has NO terminal (Fable authcap review-1
    M-1/M-2). Two distinct causes:
      * the hold row is STILL PRESENT → a preceding settle/release silently
        failed (throttle) — the money is still frozen, so return 503 (retryable),
        NOT a misleading 404 that would make the client abandon a live hold;
      * the hold row is GONE with no terminal → the reaper writes hold-delete +
        RECLAIM in ONE txn, so this state should be unreachable. Log it as an
        invariant violation and return 404 (nothing left to act on)."""
    hold = TenantBudgetsRepository().get_hold(tenant_id=tenant_id, sk=hold_sk)
    if hold is not None:
        return HTTPException(
            status_code=503,
            detail={"type": "authorization_action_unavailable",
                    "message": "Temporarily unavailable; retry shortly."},
        )
    logging.getLogger(__name__).error(
        "external_hold_gone_no_terminal", extra={"tenant_id": tenant_id, "period": period}
    )
    return HTTPException(status_code=404, detail="authorization not found")


def _capture_terminal_response(
    tenant_id: str, period: str, hold_id: str, hold_sk: str,
    authorization_id: str, actual: int,
) -> CaptureResponse:
    """Map an already-terminal hold to a capture response (Fable authcap C):
      SETTLE, same actual  → 200 replay
      SETTLE, diff actual  → 409 already_captured (first-writer amount wins)
      RELEASE              → 409 already_voided
      RECLAIM              → 410 expired
      none                 → 503 if hold still live, else 404 (M-1/M-2)."""
    ledger = CreditLedgerRepository()
    terminal = ledger.get_terminal(tenant_id=tenant_id, period=period, hold_id=hold_id)
    et = (terminal or {}).get("event_type")
    if et == "SETTLE":
        settled = int(terminal.get("settled_delta_microusd", 0))
        if settled == int(actual):
            return CaptureResponse(
                authorization_id=authorization_id,
                captured_microusd=settled, terminal="SETTLE",
            )
        raise HTTPException(
            status_code=409,
            detail={"type": "already_captured", "captured_microusd": settled},
        )
    if et == "RELEASE":
        raise HTTPException(status_code=409, detail={"type": "already_voided"})
    if et == "RECLAIM":
        raise HTTPException(status_code=410, detail="authorization expired")
    raise _no_terminal_error(tenant_id, period, hold_sk)


def _void_terminal_response(
    tenant_id: str, period: str, hold_id: str, hold_sk: str, authorization_id: str
) -> VoidResponse:
    """Map a terminal hold to a void response:
      RELEASE → 200 replay      SETTLE → 409 already_captured
      RECLAIM → 410 expired     none   → 503 if hold live, else 404 (M-1)."""
    ledger = CreditLedgerRepository()
    terminal = ledger.get_terminal(tenant_id=tenant_id, period=period, hold_id=hold_id)
    et = (terminal or {}).get("event_type")
    if et == "RELEASE":
        return VoidResponse(authorization_id=authorization_id, terminal="RELEASE")
    if et == "SETTLE":
        raise HTTPException(status_code=409, detail={"type": "already_captured"})
    if et == "RECLAIM":
        raise HTTPException(status_code=410, detail="authorization expired")
    raise _no_terminal_error(tenant_id, period, hold_sk)
