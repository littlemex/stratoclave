"""User's own profile, credit balance, tenant name, and usage history (Phase 2)."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from boto3.dynamodb.conditions import Key as boto3_key
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from dynamo import TenantsRepository, UsageLogsRepository, UsersRepository, UserTenantsRepository

from ._pipeline import eligibility_listing_context
from .admin_tenants import UsageByTagResponse, usage_by_tag_response
from .authz import effective_permissions, is_tenant_owner, log_audit_event, require_permission
from .deps import AuthenticatedUser, get_current_user, is_user_deleted
from .eligibility import refusal_for, user_config_for
from .models import registry_entries
from .pricing import effective_rates


router = APIRouter(prefix="/api/mvp", tags=["mvp-me"])


# i18n: supported UI locales. Kept small and explicit — a wildcard
# would let clients set arbitrary attacker-controlled strings in their
# DynamoDB row, which then flows back into /me and the SPA ships it
# into every DOM translator lookup. String whitelist here + Literal on
# the Pydantic layer is defence in depth.
SUPPORTED_LOCALES: tuple[str, ...] = ("en", "ja")
DEFAULT_LOCALE = "ja"
Locale = Literal["en", "ja"]


class TenantSummary(BaseModel):
    tenant_id: str
    name: Optional[str] = None
    # null only when no tenant record exists.
    status: Optional[Literal["active", "archived"]] = None


class MeResponse(BaseModel):
    user_id: str
    email: str
    org_id: str
    roles: list[str]
    total_credit: int
    credit_used: int
    remaining_credit: int
    currency: str = "tokens"
    tenant: Optional[TenantSummary] = None
    # i18n: SPA uses this as the authoritative source on bootstrap,
    # overriding any cached value in sessionStorage / navigator.language.
    locale: Locale = DEFAULT_LOCALE


class UpdateMeRequest(BaseModel):
    """Self-service update of mutable profile fields. Today the only
    mutable field is `locale`; more can be added later without
    breaking the API contract.
    """

    model_config = ConfigDict(extra="forbid")
    locale: Locale = Field(..., description="UI locale")


class UpdateMeResponse(BaseModel):
    locale: Locale


def _resolve_locale(raw: Optional[str]) -> Locale:
    """Clamp a stored locale to the supported set, defaulting to JA.

    Legacy rows (pre-i18n) won't have a `locale` field at all; new rows
    always land with a default. Any value we cannot understand (wrong
    case, stray "fr", operator typo) falls back to the default so the
    SPA never receives an unsupported code.
    """
    if isinstance(raw, str) and raw in SUPPORTED_LOCALES:
        return raw  # type: ignore[return-value]
    return DEFAULT_LOCALE


@router.get("/me", response_model=MeResponse)
def me(user: AuthenticatedUser = Depends(get_current_user)) -> MeResponse:
    users_repo = UsersRepository()
    # deps.py should have already backfilled; re-fetch defensively.
    row = users_repo.get_by_user_id(user.user_id)
    if row is None:
        row = users_repo.put_user(
            user_id=user.user_id,
            email=user.email,
            auth_provider="cognito",
            auth_provider_user_id=user.user_id,
            org_id=user.org_id,
            roles=user.roles,
        )

    user_tenants_repo = UserTenantsRepository()
    user_tenants_repo.ensure(user_id=user.user_id, tenant_id=user.org_id)
    summary = user_tenants_repo.credit_summary(user.user_id, user.org_id)

    tenant = None
    tenant_rec = TenantsRepository().get_including_archived(user.org_id)
    if tenant_rec:
        # An archived tenant keeps answering without its name, which is how
        # callers told the two apart before `status`.
        archived = tenant_rec.get("status") == "archived"
        tenant = TenantSummary(
            tenant_id=tenant_rec["tenant_id"],
            name=None if archived else tenant_rec.get("name"),
            status="archived" if archived else "active",
        )
    else:
        tenant = TenantSummary(tenant_id=user.org_id)

    return MeResponse(
        user_id=user.user_id,
        email=user.email,
        org_id=user.org_id,
        roles=user.roles,
        total_credit=summary["total_credit"],
        credit_used=summary["credit_used"],
        remaining_credit=summary["remaining_credit"],
        tenant=tenant,
        locale=_resolve_locale(row.get("locale") if row else None),
    )


class MePermissionsResponse(BaseModel):
    """The caller's OWN effective capabilities — the answer to 'what can I do?'.

    `auth_kind` distinguishes the two subject types: for an API key the
    permissions are the key's scopes intersected with the owner's roles (so a
    key never shows more than it can actually use), for a JWT they are the
    role-derived set. `key_scopes` is populated only for API-key auth so a
    client can see the raw grant vs the effective intersection. `key_expires_at`
    (ISO 8601, or `null` for a key with no expiry) is populated the same way:
    only for API-key auth, straight from the record the gateway already
    validated this request against. This is the ONLY place a key's own expiry
    is readable with the key itself — `GET /me/api-keys` (which lists every key
    the owner holds, including this one) needs `apikeys:read-self`, a scope a
    key minted for sending messages does not carry, and granting it just to
    read one expiry would also let the key list the owner's other keys.
    """

    model_config = ConfigDict(extra="forbid")
    user_id: str
    auth_kind: str
    roles: list[str]
    key_scopes: Optional[list[str]] = None
    key_expires_at: Optional[str] = None
    permissions: list[str]


@router.get("/me/permissions", response_model=MePermissionsResponse)
def me_permissions(
    user: AuthenticatedUser = Depends(get_current_user),
) -> MePermissionsResponse:
    """Return the caller's own effective capabilities.

    Self-only (no target parameter), so no enumeration surface. The permission
    list is computed by `effective_permissions` — the SAME evaluation the
    request path enforces — so it can never claim a capability the caller would
    actually be denied. When called with an API key, it reflects the key's
    scopes ∩ owner roles (not the owner's full role set), which is the correct
    'what can THIS credential do' answer.
    """
    return MePermissionsResponse(
        user_id=user.user_id,
        auth_kind=user.auth_kind,
        roles=list(user.roles),
        key_scopes=(list(user.key_scopes) if user.auth_kind == "api_key" else None),
        key_expires_at=(user.key_expires_at if user.auth_kind == "api_key" else None),
        permissions=effective_permissions(user),
    )


class TenantMembershipResponse(BaseModel):
    user_id: str
    active: bool
    lead: bool
    tenant_id: str


@router.get("/me/tenant-members/{user_id}", response_model=TenantMembershipResponse)
def tenant_membership(
    user_id: str = Path(min_length=1, max_length=128),
    user: AuthenticatedUser = Depends(require_permission("members:read-own-tenant")),
) -> TenantMembershipResponse:
    """Whether `user_id` is an active member of the CALLER'S tenant (littlemex/devbox#738): what a program that renews
    a member's keys has to ask. The tenant is the caller's own, never a parameter. No e-mail
    is given, and `active` is the same `false` for somebody of another tenant, a removed member and an id that never was.

    `lead` (devbox#640): whether `user_id` leads this tenant now, by `is_tenant_owner`'s rule (the tenant names them AND
    they still hold `team_lead`), for a program that has to know whether a person may still answer an approval. A lead
    need not be a member, so the two are told apart."""
    member = UserTenantsRepository().get(user_id=user_id, tenant_id=user.org_id, consistent_read=True)
    tenant = TenantsRepository().get(user.org_id, consistent_read=True)
    record = UsersRepository().get_by_user_id(user_id)
    # A deletion writes the user's tombstone first and archives the membership last: if it stops between, the row says
    # active for somebody who is gone.
    gone = is_user_deleted(record)
    # The one statement of who owns a tenant, asked about `user_id` instead of the caller.
    lead = not gone and is_tenant_owner(tenant, SimpleNamespace(user_id=user_id, roles=(record or {}).get("roles") or []))
    # Which tenant was answered about: the key's own. A program that holds a key of the wrong tenant would otherwise
    # read "nobody is a member" as the truth about its own (devbox#738).
    return TenantMembershipResponse(user_id=user_id, active=member is not None and not gone, lead=lead,
                                    tenant_id=user.org_id)


@router.patch("/me", response_model=UpdateMeResponse)
def update_me(
    body: UpdateMeRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> UpdateMeResponse:
    """Self-service profile update. Currently scope-limited to
    changing the UI locale. The target user is implicit — there is no
    path parameter — so this endpoint cannot be turned into a BOLA
    primitive by rewriting a URL.
    """
    repo = UsersRepository()
    attrs = repo.update_locale(user.user_id, body.locale)
    if attrs is None:
        # User row vanished between auth and PATCH. Recreate (rare;
        # e.g. admin deleted the user in parallel).
        repo.put_user(
            user_id=user.user_id,
            email=user.email,
            auth_provider="cognito",
            auth_provider_user_id=user.user_id,
            org_id=user.org_id,
            roles=user.roles,
            locale=body.locale,
        )

    log_audit_event(
        event="user_locale_updated",
        actor_id=user.user_id,
        actor_email=user.email,
        target_id=user.user_id,
        target_type="user",
        details={"locale": body.locale},
    )
    return UpdateMeResponse(locale=body.locale)


# ------------------------------------------------------------------
# Own effective pricing: the rate (per-MTok, in micro-USD) THIS caller is
# actually billed at, for every model its tenant/user may invoke right now.
# ------------------------------------------------------------------
class MyRateEntry(BaseModel):
    """One pricing-key row, scoped to the aliases THIS caller may invoke.

    Reuses the exact same merged (built-in defaults <- DynamoDB overrides)
    rate table `mvp.pricing` charges from -- `effective_rates()`, the same
    seam `admin_pricing.get_pricing_config` reads -- so there is no second
    price computed for this view; a rate shown here is the rate a request
    through this key is settled at right now. `models` is narrowed through
    `mvp.eligibility.refusal_for` (C8), the same per-caller filter `GET
    /v1/models` and `GET /openai/v1/models` already apply to their own
    listings, so a pricing key with no eligible model for this caller is
    simply absent rather than present-and-unusable.
    """

    model_config = ConfigDict(extra="forbid")
    pricing_key: str
    models: list[str]  # client-facing aliases this caller may invoke, priced at this key
    input_per_mtok_microusd: int
    output_per_mtok_microusd: int
    cache_read_per_mtok_microusd: int
    cache_write_per_mtok_microusd: int


class MyRatesResponse(BaseModel):
    """The caller's own effective billing rates (read-only).

    `version` is the active DynamoDB pricing-override version, or `None` when
    every rate below is still a built-in default -- the same meaning
    `admin_pricing.PricingConfigResponse.version` carries. `as_of` is when
    THIS response was computed: rates refresh on a TTL
    (`mvp.pricing._CACHE_TTL_SECONDS`) and are meant to be re-derived as
    `current rate x token count` on every call, never cached by the client at
    observation time -- a caller that wants a reproducible dollar figure for a
    past request should multiply the token counts from `/me/usage-history`
    by the rate that row's own `cost_microusd` already prices it at, not
    assume a rate read here earlier still holds.
    """

    model_config = ConfigDict(extra="forbid")
    version: Optional[str]
    as_of: str
    rates: list[MyRateEntry]


@router.get("/me/rates", response_model=MyRatesResponse)
def my_rates(
    user: AuthenticatedUser = Depends(require_permission("usage:read-self")),
    kind: Literal["chat", "embedding"] = "chat",
) -> MyRatesResponse:
    """The caller's current per-model billing rates, scoped to what THIS
    caller's tenant/user may actually invoke right now.

    Gated on `usage:read-self`, not a new scope: pricing is the multiplier
    behind every cost figure `/me/usage-summary` and `/me/usage-history`
    already show this same caller, so the permission that already unlocks
    those views is the right fit here too -- mirroring
    `admin_pricing.get_pricing_config`'s own `usage:read-all` argument on the
    admin side. A dedicated `pricing:read-self` is deferred to arrive as a
    matched pair with a future `pricing:write`, same as the admin view
    defers one for its own `pricing:write`.

    A new endpoint rather than an extra field on `GET /v1/models` /
    `GET /openai/v1/models`: those two are each one PROVIDER's wire-format
    model listing (Anthropic's and OpenAI's shapes respectively), gated on
    `messages:send` / `responses:send`, and a model this caller may invoke on
    either wire protocol can share one `pricing_key` -- forking the same rate
    row across two provider-specific response shapes (or picking one of them
    to own it) would be worse than one provider-agnostic view under the same
    scope the caller already uses for its own cost history.
    """
    tenant_cfg, user_cfg, ent_grants = eligibility_listing_context(user)
    models_by_key: dict[str, list[str]] = {}
    for entry in registry_entries():
        # An entry the caller cannot use is ABSENT, same convention `GET
        # /v1/models` / `GET /openai/v1/models` already use for their own
        # listings -- never present-and-marked-unusable.
        if entry.kind != kind or refusal_for(
                entry, tenant_cfg=tenant_cfg,
                user_cfg=user_config_for(entry, user_cfg), grants=ent_grants,
                key_models=getattr(user, "key_models", None)) is not None:
            continue
        models_by_key.setdefault(entry.pricing_key, []).extend(entry.aliases)

    version, rates, _override_keys = effective_rates()
    return MyRatesResponse(
        version=version,
        as_of=datetime.now(timezone.utc).isoformat(),
        rates=[
            MyRateEntry(
                pricing_key=key,
                models=aliases,
                # Every registered pricing_key names a real rate row
                # (enforced at registry load/validation time, and the
                # invariant `test_registry_pricing_keys_all_priced` holds for
                # the FULL registry -- a strict superset of this caller's
                # eligible subset), so `rates[key]` is never missing here.
                input_per_mtok_microusd=rates[key].input_per_mtok_microusd,
                output_per_mtok_microusd=rates[key].output_per_mtok_microusd,
                cache_read_per_mtok_microusd=rates[key].cache_read_per_mtok_microusd,
                cache_write_per_mtok_microusd=rates[key].cache_write_per_mtok_microusd,
            )
            for key, aliases in sorted(models_by_key.items())
            # An unpriced embedding model has no row, and is refused at use.
            if key in rates
        ],
    )


# ------------------------------------------------------------------
# Phase D: own usage history and aggregation
# ------------------------------------------------------------------
class UsageSummaryResponse(BaseModel):
    tenant_id: str
    total_credit: int
    credit_used: int
    remaining_credit: int
    by_model: dict[str, int] = {}
    by_tenant: dict[str, int] = {}
    sample_size: int
    since_days: int
    # P0-11: number of sampled requests served by a fallback model (requested
    # model canonically differs from the effective model). Legacy rows without
    # a recorded requested model are not counted (unknown, not a fallback).
    fallback_count: int = 0


class UsageHistoryEntry(BaseModel):
    tenant_id: str
    tenant_name: Optional[str] = None
    model_id: str  # the EFFECTIVE model the request was served by
    input_tokens: int
    output_tokens: int
    total_tokens: int
    recorded_at: str
    # P0-11 fallback visibility. `requested_model_id` is the client-requested
    # model (canonicalized); `fallback_occurred` is derived from the two ids at
    # read. Both None on legacy rows written before this field existed —
    # None means "unknown", NOT "no fallback" (and never True).
    requested_model_id: Optional[str] = None
    fallback_occurred: Optional[bool] = None
    #: F3 (contract R38): WHY, not just THAT. Read straight off the row --
    #: never derived, unlike `fallback_occurred` -- because the cause is a
    #: fact about the router's decision at reserve time and there is no
    #: second source to derive it from. `None` on every row written before
    #: this field existed, and on a row where no fallback occurred.
    fallback_reason: Optional[str] = None
    #: The settled charge for this row, in micro-USD (1 USD = 1_000_000
    #: micro-USD; `mvp.pricing.rate_usage`'s `RatingRecord.total_cost_microusd`,
    #: persisted via `UsageLogsRepository.record`'s `cost_microusd`). `None`
    #: means NOT PRICED -- no dollar pool was in play for this request, or the
    #: row predates `cost_microusd` being written -- and is a different fact
    #: from a priced request that happened to round to `0`, which reads back
    #: as `0`. Same "absent is a different fact from zero" convention the
    #: cache-token fields on this row already use.
    cost_microusd: Optional[int] = None
    #: This row's own correlation id (`== request_id == span_id`), echoed to
    #: the caller at response time as the `x-sc-span-id` header (see
    #: `mvp.observability.context`). `None` on a row written before
    #: `UsageLogsRepository.record` persisted this attribute.
    request_id: Optional[str] = None


class UsageHistoryResponse(BaseModel):
    history: list[UsageHistoryEntry]
    next_cursor: Optional[str] = None


def _derive_fallback(requested: Optional[str], effective: str) -> Optional[bool]:
    """P0-11 fallback visibility, derived at read from the two model ids.

    Returns None when `requested` is absent (a legacy row written before the
    field existed) — "unknown", never False and never True.

    Both ids are stored in the SAME spelling space at write (their bedrock ids),
    so this is a plain string comparison with NO read-time canonicalization.
    That is deliberate (Fable #65 rev1 BUG 1): canonicalizing at read made the
    result depend on the live registry, so a model leaving the registry flipped
    historical non-fallback rows to a spurious True. Comparing the stored
    bedrock ids directly is stable forever — the stored bytes never change.
    """
    if not requested:
        return None
    return requested != effective


def _encode_cursor(last_key: Optional[dict]) -> Optional[str]:
    if not last_key:
        return None
    return base64.urlsafe_b64encode(json.dumps(last_key).encode()).decode()


def _decode_cursor(cursor: Optional[str]) -> Optional[dict]:
    if not cursor:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid cursor")


@router.get("/me/usage-summary", response_model=UsageSummaryResponse)
def usage_summary(
    since_days: int = Query(30, ge=1, le=365),
    user: AuthenticatedUser = Depends(require_permission("usage:read-self")),
) -> UsageSummaryResponse:
    """Aggregate the caller's own token usage by model and tenant.

    Scope is limited to the currently active tenant (user.org_id).
    Consumption recorded against previously archived tenants is excluded from by_tenant;
    it is accessible as a time series via /me/usage-history. This ensures the displayed
    "total consumed" and "remaining credit" match in scope (credit is tied to
    credit_used on the active tenant).
    """
    user_tenants_repo = UserTenantsRepository()
    active = user_tenants_repo.get(user.user_id, user.org_id) or {}
    total = int(active.get("total_credit", 0))
    used = int(active.get("credit_used", 0))
    remaining = max(total - used, 0)

    since_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
    logs_repo = UsageLogsRepository()
    resp = logs_repo._table.query(
        IndexName="user-id-index",
        KeyConditionExpression=boto3_key("user_id").eq(user.user_id)
        & boto3_key("timestamp_log_id").gte(since_iso),
        Limit=1000,
    )
    items = resp.get("Items", [])

    # P2-1a: `by_tenant` previously leaked archived tenant ids the caller
    # no longer belongs to (and their names, via /me/usage-history).
    # Restrict all aggregations to the active tenant so the response mirrors
    # what `credit_used` actually represents.
    by_model: dict[str, int] = {}
    by_tenant: dict[str, int] = {}
    active_sample = 0
    fallback_count = 0
    for it in items:
        tid = str(it.get("tenant_id") or "unknown")
        if tid != user.org_id:
            # Skip consumption recorded against a tenant the caller has
            # since been archived out of. Still counted in the global
            # Admin usage view (`/admin/usage/show`), just hidden from
            # the user's own summary.
            continue
        tokens = int(it.get("total_tokens", 0))
        by_tenant[tid] = by_tenant.get(tid, 0) + tokens
        # `by_model` keys on the EFFECTIVE model only — it is what actually
        # consumed capacity and generated cost (quota/pricing keyed on it).
        # Requested is display metadata, not an aggregation dimension.
        model = str(it.get("model_id") or "unknown")
        by_model[model] = by_model.get(model, 0) + tokens
        if _derive_fallback(it.get("requested_model_id"), model) is True:
            fallback_count += 1
        active_sample += 1

    return UsageSummaryResponse(
        tenant_id=user.org_id,
        total_credit=total,
        credit_used=used,
        remaining_credit=remaining,
        by_model=by_model,
        by_tenant=by_tenant,
        sample_size=active_sample,
        since_days=since_days,
        fallback_count=fallback_count,
    )


@router.get("/me/usage-history", response_model=UsageHistoryResponse)
def usage_history(
    since_days: int = Query(30, ge=1, le=365),
    limit: int = Query(50, ge=1, le=100),
    cursor: Optional[str] = None,
    user: AuthenticatedUser = Depends(require_permission("usage:read-self")),
) -> UsageHistoryResponse:
    """Return the caller's usage history in chronological order, including a resolved tenant_name."""
    since_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
    logs_repo = UsageLogsRepository()
    kwargs = {
        "IndexName": "user-id-index",
        "KeyConditionExpression": boto3_key("user_id").eq(user.user_id)
        & boto3_key("timestamp_log_id").gte(since_iso),
        "Limit": limit,
        "ScanIndexForward": False,  # newest first
    }
    decoded = _decode_cursor(cursor)
    if decoded:
        kwargs["ExclusiveStartKey"] = decoded
    resp = logs_repo._table.query(**kwargs)

    tenants_repo = TenantsRepository()
    tenant_cache: dict[str, Optional[str]] = {}

    def _tenant_name(tid: str) -> Optional[str]:
        if tid in tenant_cache:
            return tenant_cache[tid]
        t = tenants_repo.get_including_archived(tid)
        name = t.get("name") if t else None
        tenant_cache[tid] = name
        return name

    history = [
        UsageHistoryEntry(
            tenant_id=str(it.get("tenant_id") or ""),
            tenant_name=_tenant_name(str(it.get("tenant_id") or "")),
            model_id=str(it.get("model_id") or ""),
            input_tokens=int(it.get("input_tokens", 0)),
            output_tokens=int(it.get("output_tokens", 0)),
            total_tokens=int(it.get("total_tokens", 0)),
            recorded_at=str(it.get("recorded_at") or ""),
            requested_model_id=(
                str(it["requested_model_id"]) if it.get("requested_model_id") else None
            ),
            fallback_occurred=_derive_fallback(
                it.get("requested_model_id"), str(it.get("model_id") or "")
            ),
            fallback_reason=(
                str(it["fallback_reason"]) if it.get("fallback_reason") else None
            ),
            # `is not None`, not a truthy check: a priced request that rounded
            # to 0 micro-USD must read back as 0, never as "not priced".
            cost_microusd=(
                int(it["cost_microusd"]) if it.get("cost_microusd") is not None else None
            ),
            request_id=(str(it["request_id"]) if it.get("request_id") else None),
        )
        for it in resp.get("Items", [])
    ]
    return UsageHistoryResponse(
        history=history,
        next_cursor=_encode_cursor(resp.get("LastEvaluatedKey")),
    )


@router.get("/me/usage/by-tag", response_model=UsageByTagResponse)
def my_usage_by_tag(
    period: str = Query(
        ..., pattern=r"^\d{4}-\d{2}$", description="Billing period 'YYYY-MM' (UTC)."
    ),
    user: AuthenticatedUser = Depends(require_permission("usage:read-self")),
) -> UsageByTagResponse:
    """The caller's own usage grouped by the caller-asserted task tag.

    Through the same shared `usage_by_tag_response` the admin and team-lead
    routes use, restricted to `user.org_id` / `user.user_id` -- the caller can
    only ever see their own rows, never chosen by the caller (unlike the
    admin/team-lead routes, which accept an explicit `user_id`). `period` is
    validated by the same `pattern` every period-scoped route in this API
    uses, so a malformed value is a 422, not a hand-rolled 400.
    """
    return usage_by_tag_response(
        tenant_id=user.org_id, period=period, user_id=user.user_id,
    )
