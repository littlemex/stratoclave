"""
Stratoclave Backend (MVP)

MVP scope: Bedrock proxy gateway (Anthropic Messages API compatible)
           + Cognito authentication + DynamoDB credit management

The complex legacy ACP / Session / STS auth stack is disabled for MVP;
only the minimal configuration under backend/mvp/ is started.
Existing routers will be re-enabled incrementally as Phase 2+ features are added.
"""
import asyncio
import json
import os

# Load .env for local development (production uses environment variables directly).
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# Set up logging first.
from core.forwarded_port import authenticating
from core.logging import setup_logging

environment = os.getenv("ENVIRONMENT", "production")
setup_logging(environment=environment)

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.requests import Request

from core.logging import get_logger
from middleware.correlation import CorrelationIDMiddleware
from mvp.request_errors import validation_error_handler

# MVP / Phase 2 routers
from mvp.error_envelope import http_error_handler
from mvp.anthropic import router as mvp_anthropic_router
from mvp.chat_completions import router as mvp_chat_completions_router
from mvp.openai_responses import router as mvp_openai_responses_router
from mvp.embeddings import router as mvp_embeddings_router
from mvp.me import router as mvp_me_router
from mvp.billing_read import router as mvp_billing_read_router
from mvp.billing_authorize import router as mvp_billing_authorize_router
from mvp.admin_users import router as mvp_admin_users_router
from mvp.admin_tenants import router as mvp_admin_tenants_router
from mvp.admin_pricing import router as mvp_admin_pricing_router
from mvp.admin_routing import router as mvp_admin_routing_router
from mvp.admin_usage import router as mvp_admin_usage_router
# C4: the entitlement store's own admin route (grant/revoke/list), separate
# from admin_routing.py's routing-config writer -- see
# mvp/admin_entitlements.py's module docstring for why the two must never
# touch each other's item.
from mvp.admin_entitlements import router as mvp_admin_entitlements_router
# The discovery operator queue (task blockers only) -- see
# mvp/admin_discovery.py's module docstring for why it shares its
# actionable/permanent classification with mvp.discovery.reconcile instead of
# repeating it.
from mvp.admin_discovery import router as mvp_admin_discovery_router
from mvp.team_lead import router as mvp_team_lead_router
# Money-ceiling raises: the request, the approval, and the grant that expires.
from mvp.grants import router as mvp_grants_router
from mvp.cognito_auth import router as mvp_cognito_auth_router
# Phase S: AWS SSO / STS login.
from mvp.sso_exchange import router as mvp_sso_exchange_router
from mvp.admin_trusted_accounts import router as mvp_admin_trusted_accounts_router
from mvp.admin_sso_invites import router as mvp_admin_sso_invites_router
# P0-8 follow-up: CLI → SPA handoff via single-use tickets
from mvp.ui_ticket import router as mvp_ui_ticket_router
# Phase C: Long-lived API keys (for gateway clients such as cowork).
from mvp.me_api_keys import router as mvp_me_api_keys_router
from mvp.admin_api_keys import router as mvp_admin_api_keys_router
# Per-tenant VSR config (opaque blob; loose coupling — validated via the VSR).
from mvp.admin_vsr_config import router as mvp_admin_vsr_config_router
# CLI bootstrap (unauthenticated: distributes CLI config from the CloudFront URL).
from mvp.well_known import router as mvp_well_known_router


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Startup environment variable checks
# ---------------------------------------------------------------------------

_REQUIRED_IN_PRODUCTION = [
    "COGNITO_USER_POOL_ID",
    "COGNITO_CLIENT_ID",
    "OIDC_ISSUER_URL",
    "OIDC_AUDIENCE",
    "DYNAMODB_USERS_TABLE",
    "DYNAMODB_USER_TENANTS_TABLE",
    "DYNAMODB_USAGE_LOGS_TABLE",
]

if environment == "production":
    missing = [v for v in _REQUIRED_IN_PRODUCTION if not os.getenv(v)]
    if missing:
        raise EnvironmentError(
            f"Missing required environment variables in production: {', '.join(missing)}"
        )

    cors_origins = os.getenv("CORS_ORIGINS", "")
    if not cors_origins or "localhost" in cors_origins:
        raise EnvironmentError(
            "CORS_ORIGINS must be explicitly set (must not contain localhost) in production"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("application_starting", environment=environment)

    # P1-A (2026-04 review): admin bootstrap gate now expires.
    # `ALLOW_ADMIN_CREATION=true` on its own is no longer sufficient in
    # production — `ALLOW_ADMIN_CREATION_UNTIL=<epoch>` must also be
    # in the future. authz.admin_creation_allowed() is the single
    # source of truth; we just log loudly here on startup so an
    # accidentally-open gate is visible in CloudWatch from boot.
    from mvp.authz import (
        admin_creation_allowed,
        warn_if_admin_creation_enabled_in_production,
    )
    import logging as _std_logging
    _compat_logger = _std_logging.getLogger("stratoclave.startup")
    if admin_creation_allowed():
        warn_if_admin_creation_enabled_in_production(_compat_logger)
        # NOTE: structlog's BoundLogger.warning(event, **kw) binds the first
        # positional arg as `event`; passing `event=` again raises "multiple
        # values for argument 'event'" and crashes startup. Keep the message
        # positional and use a differently-named field for the marker.
        logger.warning(
            "admin_creation_gate_open_at_startup",
            gate="allow_admin_creation_warning",
            environment=environment,
        )

    # The default tenant's id is the one tenant id an operator chooses. It must
    # fit the correlation marker (C13.6): reconciliation needs `sc_tenant`, so
    # this stops startup rather than logging, unlike the seed below.
    from core.deployment import validate_api_endpoint, validate_api_endpoint_private
    from mvp.deps import validate_default_org_id
    from mvp.sso_scope_probe import validate_scope_probe_config
    from mvp.sso_sts import validate_audience_config

    validate_default_org_id()
    validate_api_endpoint()
    validate_api_endpoint_private()
    validate_audience_config()
    validate_scope_probe_config()

    # The inference boundary (STRATOCLAVE_INFERENCE_REGIONS): refuse a deployment
    # whose region, default model or model names contradict it, before traffic.
    # A no-op without a boundary.
    from mvp import inference_boundary as _boundary
    from mvp.models import DEFAULT_MODEL, registry_entries, registry_exclusions

    _boundary.check_startup(entries=registry_entries(), exclusions=registry_exclusions(),
                            default_model=DEFAULT_MODEL)
    _effective_boundary = _boundary.configured()
    logger.info("inference_boundary_effective",
                boundary=sorted(_effective_boundary) if _effective_boundary else "none",
                served=len(registry_entries()), excluded=len(registry_exclusions()))

    # OSS zero-touch seed: idempotently populate Permissions / Default Tenant.
    # A failure here does not prevent the backend from starting (service continuity first;
    # exceptions are suppressed inside seed_all).
    try:
        from bootstrap import seed_all
        seed_all()
    except Exception as exc:
        # seed_all itself is not expected to raise, but this outer guard catches
        # ImportError and similar issues at import time. Reaching here indicates a
        # misconfiguration, so we log at ERROR level.
        logger.error(
            "seed_bootstrap_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )

    # How many requests this task may hold at once. Applied before the server
    # accepts traffic, because both ceilings belong to the running loop and the
    # framework's defaults are low enough to cap a task well below what its CPU
    # can serve.
    from mvp._concurrency import configure_capacity as _configure_capacity

    _configure_capacity()

    # Make the live feed's name resolvable before the price source is validated.
    # Registration is not activation: the source only serves traffic when
    # STRATOCLAVE_PRICE_SOURCE names it, and the default install still reads the
    # bundled document with no AWS call on the pricing path. Doing it here rather than
    # on import keeps offline tools (and the tests) free of it.
    try:
        from mvp.pricing_feeds import register as _register_price_feeds

        _register_price_feeds(replace=True)
    except Exception as exc:  # noqa: BLE001 — an unregistered name fails below, loudly.
        logger.warning("price_feed_registration_failed", error=str(exc))

    # Fail the deployment on a misconfigured price source rather than letting live
    # traffic be charged at the bundled floor. The request path degrades on pricing
    # failures by design, so startup is the only place this can be a hard error.
    from mvp.price_sources import validate_configuration as _validate_price_source

    _active_price_source = _validate_price_source()
    logger.info("price_source_active", source=_active_price_source)

    # Refuse to serve traffic when this task's configured per-seat rate disagrees
    # with the rate the stored pool rows were computed at. Same posture, and the
    # same reason, as the price source above: the request path cannot detect a
    # ceiling computed at the wrong rate, because such a ceiling is a perfectly
    # plausible number. Startup is the only place this can be a hard error, and a
    # check that lives only in a repository module is a check production never
    # runs.
    from dynamo.tenant_budgets import assert_seat_rate_in_force

    _rate_in_force = assert_seat_rate_in_force()
    logger.info("seat_rate_in_force", rate_microusd=_rate_in_force)

    # External VSR (task #13): perform the version-pin handshake at startup so a
    # consult can be honored only after the running VSR's contract+build match
    # the pinned set. INERT unless EXTERNAL_VSR_ENABLED — handshake() checks the
    # flag first and no-ops (staying UNVERIFIED) when off. A failure here never
    # blocks boot: an unreachable/mismatched VSR leaves the state degraded
    # (UNVERIFIED/REFUSED) and the backend serves as today (Bedrock routing).
    # The state auto-heals on a later successful handshake; a periodic re-check
    # is a follow-up (a consult that sees a contract-header mismatch already
    # flips the state to REFUSED mid-flight).
    try:
        from mvp.vsr.client import external_vsr_enabled, handshake
        if external_vsr_enabled():
            state = handshake()
            logger.info("vsr_startup_handshake", state=state)
    except Exception as exc:  # noqa: BLE001 — VSR is advisory; never block boot.
        logger.warning("vsr_startup_handshake_failed", error=str(exc))

    yield

    # Close the pooled upstream clients. They live for the process, so this is the
    # only place their connections are released; dropping them without closing
    # would leak sockets for as long as the task lingers in draining.
    from mvp._openai_transport import aclose_all as _aclose_openai_clients

    await _aclose_openai_clients()

    logger.info("application_shutdown")


app = FastAPI(
    title="Stratoclave",
    description="Bedrock proxy gateway with tenant-level RBAC (Phase 2)",
    version="2.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Rate limiting on authentication endpoints (P0-3).
#
# The DynamoDB-backed limiter (core/rate_limit_ddb.py) raises
# HTTPException(429) directly from each route's decorator, so FastAPI's
# built-in exception handling emits the 429 — no middleware or app.state
# wiring is needed. Decorators live inside each router (cognito_auth,
# sso_exchange, ...). Per-IP counters are shared across all ECS tasks.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------

from starlette.middleware.base import BaseHTTPMiddleware


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'none'; "
            "style-src 'self'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "font-src 'self' data:; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
        return response


# C-H (2026-04 critical sweep) / Z-3 (third blind review): hard cap on
# request body size.
#
# The first cut shipped as a ``BaseHTTPMiddleware`` that inspected
# ``Content-Length`` only. Two problems surfaced in the third sweep:
#
#   1. ``Transfer-Encoding: chunked`` requests carry no
#      ``Content-Length`` header, so the middleware fell through and
#      let the whole body buffer into memory before Pydantic rejected
#      it. An attacker could OOM the ECS task by streaming
#      multi-GB chunked bodies, taking every concurrent /v1/messages
#      stream down with them.
#   2. ``BaseHTTPMiddleware`` itself reads the body into memory before
#      the inner handler runs, so even a correct Content-Length
#      handler can only refuse work that has already been received.
#
# Z-3 reimplements the cap as a native ASGI middleware: we wrap the
# ``receive`` callable and tally bytes as chunks arrive, aborting the
# moment the cumulative size exceeds ``MAX_BODY_BYTES``. This works
# for both ``Content-Length`` and chunked transfers, and no memory
# is allocated for bytes past the limit.
MAX_BODY_BYTES = int(os.getenv("REQUEST_MAX_BODY_BYTES", 2 * 1024 * 1024))

# The inference routes carry a whole conversation on every turn, so a long agent
# session outgrows the 2 MiB that is generous for the admin API (#416). 10 MiB is
# the request-payload limit of the API Gateway REST API in front of the default
# production topology, which cannot be raised. Deployments that already set
# REQUEST_MAX_BODY_BYTES keep it as the one cap unless they set this too.
MAX_INFERENCE_BODY_BYTES = int(
    os.getenv("REQUEST_MAX_INFERENCE_BODY_BYTES")
    or os.getenv("REQUEST_MAX_BODY_BYTES")
    or 10 * 1024 * 1024
)
# Each path's permission, as its route requires it.
_INFERENCE_PERMISSIONS = {
    "/v1/messages": "messages:send",
    "/v1/chat/completions": "messages:send",
    "/openai/v1/responses": "responses:send",
    "/v1/embeddings": "messages:send",
}
_INFERENCE_PATHS = frozenset(_INFERENCE_PERMISSIONS)


def _too_large_body(path: str, limit: int) -> bytes:
    """The 413 body. On inference routes it is the Anthropic / OpenAI `error`
    envelope and names the limit and the variable that sets it."""
    if path not in _INFERENCE_PATHS:
        return b'{"detail":"request body too large"}'
    message = (
        f"request body too large: the limit for this endpoint is "
        f"{limit} bytes (REQUEST_MAX_INFERENCE_BODY_BYTES)"
    )
    return json.dumps(
        {"type": "error", "error": {"type": "request_too_large", "message": message}}
    ).encode()


class _BodyRefused(Exception):
    """Raised into the app's body read, so that a partial body is never parsed."""


async def _credential_refusal(headers, path: str) -> tuple[int, bytes] | None:
    """`(status, body)` when the request's credential may not use `path`, else None.

    The route's own dependency authenticates only after FastAPI has read and
    parsed the whole body, so a made-up key would get the large cap and the
    memory that goes with it. This runs once a body outgrows the small cap.
    """
    from mvp import authz, deps

    permission = _INFERENCE_PERMISSIONS[path]

    def _check() -> None:
        user = deps._resolve_current_user(
            headers.get("authorization"), headers.get("x-api-key")
        )
        if not authz.user_has_permission(user, permission):
            raise HTTPException(status_code=403, detail=f"Missing permission: {permission}")

    try:
        await asyncio.to_thread(_check)
    except HTTPException as exc:
        # A client shows `authentication_error` as a bad credential.
        kind = {401: "authentication_error", 403: "permission_error"}.get(
            exc.status_code, "api_error"
        )
        error = {"type": kind, "message": str(exc.detail)}
        return exc.status_code, json.dumps({"type": "error", "error": error}).encode()
    except Exception:
        # Left to propagate, FastAPI would report it as an unparseable body (400).
        get_logger(__name__).exception("large_body_credential_check_failed")
        error = {"type": "api_error", "message": "the credential could not be checked"}
        return 503, json.dumps({"type": "error", "error": error}).encode()
    return None


class MaxBodySizeASGIMiddleware:
    """ASGI-layer body-size guard.

    Called before FastAPI / Starlette parse the request, so a rejected
    body never reaches Pydantic or the handler. Shape matches the
    standard three-argument ASGI contract: ``(app) -> (scope, receive,
    send) -> None``.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        if method not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "").rstrip("/")
        # Reads header bytes as the routes do: latin-1, first of a repeat.
        headers = Headers(scope=scope)
        # The body is read and parsed before authentication runs, and 10 MiB of
        # JSON can take a few hundred MB of memory. A request carrying no
        # credential at all will be refused anyway: it gets the small cap.
        large = path in _INFERENCE_PATHS and (
            "authorization" in headers or "x-api-key" in headers
        )
        limit = MAX_INFERENCE_BODY_BYTES if large else MAX_BODY_BYTES

        # Fast-path: reject an oversized Content-Length before we even
        # start reading the body.
        declared = headers.get("content-length")
        if declared is not None:
            try:
                declared_int = int(declared)
            except ValueError:
                declared_int = -1
            if declared_int > limit:
                await self._reject(send, path, limit)
                return

        # Slow-path: streaming tally. We wrap ``receive`` so the inner
        # app sees real messages, and we fail closed the first time
        # the running total would exceed the cap.
        received_total = 0
        refusal: tuple[int, bytes] | None = None
        verified = False

        async def capped_receive():
            nonlocal received_total, refusal, verified
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"") or b""
                received_total += len(body)
                if received_total > limit:
                    # Never hand over an end-of-body here: what arrived so far
                    # may parse, and the handler would run (and bill) a request
                    # the caller is told was refused.
                    refusal = (413, _too_large_body(path, limit))
                    raise _BodyRefused()
                if large and not verified and received_total > MAX_BODY_BYTES:
                    # The entry goes with the context into the checking thread.
                    with authenticating(Request(scope)):
                        refusal = await _credential_refusal(headers, path)
                    if refusal is not None:
                        raise _BodyRefused()
                    verified = True
            return message

        # FastAPI turns an exception from its body read into a response of its
        # own, so the breach is handled on the way out as well as by `except`.
        started = False

        async def send_unless_refused(message):
            nonlocal started
            if refusal is None:
                if message["type"] == "http.response.start":
                    started = True
                await send(message)
                return
            if not started:
                started = True
                await self._respond(send, *refusal)

        try:
            await self.app(scope, capped_receive, send_unless_refused)
        except Exception:
            if refusal is None:
                raise
            if not started:
                await self._respond(send, *refusal)

    @staticmethod
    async def _reject(send, path: str, limit: int):
        await MaxBodySizeASGIMiddleware._respond(
            send, 413, _too_large_body(path, limit)
        )

    @staticmethod
    async def _respond(send, status: int, body: bytes):
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            }
        )


app.add_exception_handler(RequestValidationError, validation_error_handler)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(MaxBodySizeASGIMiddleware)
app.add_middleware(CorrelationIDMiddleware)

# CORS (Starlette processes middleware in LIFO order, so adding CORS last means it runs first).
from core.constants import DEFAULT_CORS_ORIGINS


def _validate_cors_origins(raw: str) -> list[str]:
    """Parse and validate CORS_ORIGINS at startup.

    Rules (defense against config mistakes + P1-9):
      - Must contain at least one origin.
      - Wildcard `*` is forbidden: it is incompatible with
        `allow_credentials=True` per Fetch spec, and a wildcard here
        would let any site read authenticated responses.
      - Each origin must start with `http://` or `https://` so it parses
        as a real origin rather than a path.
      - Production additionally rejects `http://` (plaintext) unless the
        host is clearly local (localhost / 127.0.0.1), catching common
        copy-paste mistakes from dev configs.
    """
    parts = [o.strip() for o in raw.split(",") if o.strip()]
    if not parts:
        raise EnvironmentError(
            "CORS_ORIGINS must contain at least one origin. "
            "Example: https://example.cloudfront.net"
        )
    for origin in parts:
        if origin == "*":
            raise EnvironmentError(
                "CORS_ORIGINS must not contain the wildcard '*'. "
                "Wildcards are incompatible with allow_credentials=True."
            )
        if not (origin.startswith("https://") or origin.startswith("http://")):
            raise EnvironmentError(
                f"CORS_ORIGINS entry must start with http:// or https://: {origin!r}"
            )
        if environment == "production" and origin.startswith("http://"):
            host = origin.removeprefix("http://").split("/")[0].split(":")[0]
            if host not in ("localhost", "127.0.0.1"):
                raise EnvironmentError(
                    f"CORS_ORIGINS in production must use https:// (got {origin!r})"
                )
    return parts


cors_origins = _validate_cors_origins(
    os.getenv("CORS_ORIGINS", DEFAULT_CORS_ORIGINS)
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Correlation-ID",
        # X-Tenant-ID was removed in Phase 2 (v2.1): the backend now resolves
        # tenant_id from the JWT + Users.org_id, closing the Frontend/CLI header path.
        "anthropic-version",
        "anthropic-beta",
        "x-api-key",
    ],
    expose_headers=["X-Next-Cursor"],
)

# Re-export for unit tests.
__all__ = ["app", "_validate_cors_origins"]

# ---------------------------------------------------------------------------
# Router registration
# ---------------------------------------------------------------------------

# MVP / Phase 2 routers
app.add_exception_handler(StarletteHTTPException, http_error_handler)
app.include_router(mvp_anthropic_router)         # POST /v1/messages
app.include_router(mvp_chat_completions_router)  # POST /v1/chat/completions
app.include_router(mvp_openai_responses_router)  # POST /openai/v1/responses, GET /openai/v1/models
app.include_router(mvp_embeddings_router)        # POST /v1/embeddings
app.include_router(mvp_me_router)                # GET  /api/mvp/me + usage-summary / usage-history
app.include_router(mvp_billing_read_router)      # GET  /api/mvp/{me,admin}/billing/runs/{run_id} (L5-d)
app.include_router(mvp_billing_authorize_router)  # POST /api/mvp/billing/authorize + /authorizations/{id}/{capture,void}, GET (authcap)
app.include_router(mvp_admin_users_router)       # /api/mvp/admin/users[*]
app.include_router(mvp_admin_tenants_router)     # /api/mvp/admin/tenants[*]
app.include_router(mvp_admin_routing_router)     # /api/mvp/admin/tenants/{id}[/users/{uid}]/routing-config
app.include_router(mvp_admin_entitlements_router)  # /api/mvp/admin/tenants/{id}/entitlements[*]
app.include_router(mvp_admin_discovery_router)   # GET  /api/mvp/admin/discovery/queue
app.include_router(mvp_admin_usage_router)       # /api/mvp/admin/usage-logs
app.include_router(mvp_admin_pricing_router)     # /api/mvp/admin/pricing-config (read-only)
app.include_router(mvp_team_lead_router)         # /api/mvp/team-lead/tenants[*]
app.include_router(mvp_grants_router)            # /api/mvp/{me,admin,team-lead}/limit-{raises,grants}[*]
app.include_router(mvp_cognito_auth_router)      # /api/mvp/auth/login, /respond
# Phase S
app.include_router(mvp_sso_exchange_router)              # POST /api/mvp/auth/sso-exchange
app.include_router(mvp_admin_trusted_accounts_router)    # /api/mvp/admin/trusted-accounts[*]
app.include_router(mvp_admin_sso_invites_router)         # /api/mvp/admin/sso-invites[*]
# P0-8 follow-up: single-use CLI → SPA handoff tickets (replaces ?token=)
app.include_router(mvp_ui_ticket_router)                 # POST /api/mvp/auth/ui-ticket[/consume]
# Phase C
app.include_router(mvp_me_api_keys_router)               # /api/mvp/me/api-keys[*]
app.include_router(mvp_admin_api_keys_router)            # /api/mvp/admin/api-keys[*] + /api/mvp/admin/users/{id}/api-keys
app.include_router(mvp_admin_vsr_config_router)          # /api/mvp/admin/tenants/{id}/vsr-config[/validate] (opaque blob)
# CLI bootstrap
app.include_router(mvp_well_known_router)                # GET /.well-known/stratoclave-config

# Compatibility alias for the old frontend: maps /api/users/me/credit to /api/mvp/me.
# (The frontend still calls /api/users/me/credit.)
from fastapi import Depends
from mvp.deps import AuthenticatedUser, get_current_user
from mvp.authz import require_permission
from dynamo import UserTenantsRepository


_DEPRECATION_HEADERS = {
    "Deprecation": "true",
    "Sunset": "Frontend migrates to /api/mvp/me in Phase 2",
    "Link": '</api/mvp/me>; rel="successor-version"',
}


@app.get("/api/users/me/credit", tags=["compat"], deprecated=True)
def legacy_credit(user: AuthenticatedUser = Depends(get_current_user)):
    """Scheduled for removal when Phase 2 is complete. Frontend should migrate to /api/mvp/me."""
    from fastapi.responses import JSONResponse
    repo = UserTenantsRepository()
    repo.ensure(user_id=user.user_id, tenant_id=user.org_id)
    summary = repo.credit_summary(user.user_id, user.org_id)
    body = {**summary, "currency": "tokens"}
    return JSONResponse(content=body, headers=_DEPRECATION_HEADERS)


@app.get("/api/users/me", tags=["compat"], deprecated=True)
def legacy_me(user: AuthenticatedUser = Depends(get_current_user)):
    """Scheduled for removal when Phase 2 is complete. Frontend should migrate to /api/mvp/me."""
    from fastapi.responses import JSONResponse
    body = {
        "email": user.email,
        "sub": user.user_id,
        "org_id": user.org_id,
        "roles": user.roles,
    }
    return JSONResponse(content=body, headers=_DEPRECATION_HEADERS)


@app.get("/health", tags=["system"])
async def health_check():
    return {"status": "healthy", "git_sha": os.getenv("GIT_SHA", "unknown")}


@app.get("/debug/runtime", tags=["system"])
async def debug_runtime(
    _user=Depends(require_permission("tenants:read-all")),
):
    """Runtime diagnostics for live testing — thread counts, reader threads.

    Admin-only. Used to detect reader-thread leaks after disconnect tests.
    """
    import threading

    threads = threading.enumerate()
    reader_threads = [t for t in threads if t.name.startswith("sc-reader")]
    return {
        "active_count": threading.active_count(),
        "reader_threads": len(reader_threads),
        "thread_names": [t.name for t in threads][:50],
    }


@app.get("/", tags=["system"])
async def root():
    return {
        "name": "Stratoclave",
        "version": app.version,
        "description": "Bedrock proxy gateway with tenant-level RBAC",
        "docs": "/docs",
        "endpoints": {
            "anthropic_messages": "/v1/messages",
            "me": "/api/mvp/me",
            "admin_user_create": "/api/mvp/admin/users",
            "cli_login": "/api/mvp/auth/login",
        },
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
