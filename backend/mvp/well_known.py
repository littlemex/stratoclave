"""Unauthenticated bootstrap endpoint for the CLI.

In the OSS distribution an admin only has to share one URL — the
CloudFront origin. The CLI is invoked as
`stratoclave setup https://xxx.cloudfront.net` and reads
`GET /.well-known/stratoclave-config` to discover everything else.

Every field returned here is already exposed to the browser through the
Cognito Hosted UI. No secrets are included, so the endpoint is public.

Schema (`schema_version = "1"`):

    {
      "schema_version": "1",
      "api_endpoint":   "https://xxx.cloudfront.net",
      "cognito": {
        "user_pool_id": "us-east-1_XXXX",
        "client_id":    "...",
        "domain":       "https://xxx.auth.us-east-1.amazoncognito.com",
        "region":       "us-east-1"
      },
      "cli": {
        "default_model": "us.anthropic.claude-opus-5-6",
        "callback_port": 18080,
        "sso": {"scope_probe": true, "scope_probe_required": false, "scope_probe_region": "us-east-1"},
        "codex": {                              // only when STRATOCLAVE_CODEX_ENABLED=true
          "default_model":     "us.openai.gpt-5.6-sol",
          "openai_base_path":  "/openai/v1",
          "supported_regions": ["us-east-2", "us-west-2"]
        }
      }
    }
"""
from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from core.forwarded_port import is_privatelink_leg
from core.logging import get_logger

from .models import DEFAULT_MODEL_FALLBACK


logger = get_logger(__name__)

router = APIRouter(prefix="/.well-known", tags=["well-known"])


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# OAuth2 PKCE callback port — must match the value baked into the Rust CLI.
_DEFAULT_CALLBACK_PORT = 18080

# Default model surfaced to the CLI when DEFAULT_BEDROCK_MODEL is unset.
# Imported (not re-literalled) from models.py::DEFAULT_MODEL_FALLBACK, the
# same constant models.py::DEFAULT_MODEL itself falls back to -- so the CLI
# never advertises a model that a request without an explicit override would
# not actually resolve to; the two Python call sites cannot drift apart. Also
# kept in sync BY HAND with iac/lib/region-config.ts::DEFAULT_BEDROCK_MODEL_FALLBACK
# -- the fallback an `iac` deploy injects as DEFAULT_BEDROCK_MODEL when the
# operator sets none, so a bare `docker-compose` run that never goes through
# `iac` still advertises the same model a fresh `iac` deploy would.
_DEFAULT_CLI_MODEL_FALLBACK = DEFAULT_MODEL_FALLBACK

# Default Codex model surfaced to the CLI when DEFAULT_CODEX_MODEL is unset.
# Moved off `openai.gpt-5.4` when the OpenAI routes moved to the `bedrock-runtime`
# endpoint: 5.4 is not offered there under any inference profile, so advertising it
# would hand the CLI a default that resolves to nothing. The prefix is part of the
# id here for the same reason it is in the registry.
_DEFAULT_CODEX_MODEL_FALLBACK = "us.openai.gpt-5.6-sol"
_DEFAULT_OPENAI_BASE_PATH = "/openai/v1"
_DEFAULT_OPENAI_SUPPORTED_REGIONS = "us-east-2,us-west-2"

_DEFAULT_REGION_FALLBACK = "us-east-1"

# Cache-Control: never stored. The document tells a CLI where to send its
# credentials, so no shared cache (a CDN, a proxy) may answer one client with a
# copy another request produced. It is fetched once per `stratoclave setup`.
# Belt-and-braces rather than the only guard: `iac/lib/frontend-stack.ts`
# already routes `/.well-known/*` through CloudFront's managed "CachingDisabled"
# policy (id `4135ea2d-6df8-44a3-9df3-4b5a84be39ad`), whose min/default/max TTL
# are all 0 regardless of this header -- CloudFront does not cache this path's
# responses at all, success or 503, with or without this header.
_CACHE_CONTROL = "no-store"


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class CognitoInfo(BaseModel):
    user_pool_id: str
    client_id: str
    domain: str  # full URL, e.g. "https://xxx.auth.us-east-1.amazoncognito.com"
    region: str


class CodexHints(BaseModel):
    default_model: str
    openai_base_path: str
    supported_regions: list[str]


class SsoHints(BaseModel):
    """How the CLI signs in with AWS credentials (`mvp.sso_scope_probe`).
    `scope_probe` tells a CLI this gateway accepts the scope probe beside the signed
    `GetCallerIdentity`, so a new CLI never sends a field an older gateway refuses;
    `scope_probe_required` tells it that signing in without one will be refused."""
    scope_probe: bool
    scope_probe_required: bool
    #: The one region the probe is signed for and sent to.
    scope_probe_region: str


class CliHints(BaseModel):
    default_model: str
    callback_port: int
    codex: Optional[CodexHints] = None
    sso: Optional[SsoHints] = None


class StratoclaveConfig(BaseModel):
    schema_version: str
    api_endpoint: str
    cognito: CognitoInfo
    cli: CliHints


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _derive_api_endpoint(request: Request) -> str:
    """Infer the public origin used to reach this endpoint.

    Resolution order:
      1. `STRATOCLAVE_API_ENDPOINT` env (always wins when set) — EXCEPT that
         under `STRATOCLAVE_ENTRY=both`, where a second,
         `STRATOCLAVE_API_ENDPOINT_PRIVATE` env is also set, a request NOT
         positively identified as the CloudFront leg of the shared ALB
         (`core.forwarded_port.is_cloudfront_leg` — round-1 implementation
         review: this function makes no claim about what the ALB does with a
         client-supplied or duplicated `X-Forwarded-Port`; that premise is
         settled by a live spoof test, documented in docs/DEPLOYMENT.md's
         "Both" section, not asserted here) gets THAT value instead. The
         two are a closed, operator-configured pair; this is a SELECTOR
         between two fixed, trusted strings, never a way to build a URL out
         of header content — contrast with step 2 below, which does read a
         URL component out of a header, for the very different case where
         no operator-configured endpoint exists at all. The safe default
         when the leg is ambiguous (header absent, duplicated, or any value
         the classifier does not positively recognise) is the PRIVATE URL,
         not the public one: a CloudFront client wrongly handed the private
         URL simply cannot resolve or reach it from outside the VPC and
         fails its bootstrap loudly, which is the safer direction to be
         wrong in than a PrivateLink client being handed the public
         CloudFront URL.
      2. `X-Forwarded-Proto` + `X-Forwarded-Host` (CloudFront / ALB).
      3. `request.url.scheme` + host (local development).

    A localhost result triggers a fallback to the env var when set, so a
    direct ALB hit through localhost during dev still returns the public
    URL when one is configured.
    """
    # 1. Explicit env beats everything else. Read through `core.deployment` --
    # the single place that strips and empty-checks the value -- rather than
    # the bare env lookup, so a value nobody else in the backend would treat
    # as "set" cannot slip through here. `api_endpoint_private` is the second
    # of the two fixed, operator-configured strings `STRATOCLAVE_ENTRY=both`
    # sets (see this function's own docstring) -- selected between by
    # `is_privatelink_leg`, never by reading a URL out of a request header.
    from core.deployment import api_endpoint, api_endpoint_private, is_local_environment

    explicit = api_endpoint()
    if explicit:
        private_explicit = api_endpoint_private()
        if private_explicit and is_privatelink_leg(request):
            return private_explicit
        return explicit
    # The endpoint is taken from request headers only in an explicit local or
    # test environment: a caller could name any host in X-Forwarded-Host and
    # hand that URL to a CLI, which would then send its credentials there. A
    # deployment always sets STRATOCLAVE_API_ENDPOINT; anything else refuses.
    if not is_local_environment():
        raise HTTPException(
            status_code=503,
            detail="STRATOCLAVE_API_ENDPOINT is not set",
            headers={"Cache-Control": _CACHE_CONTROL},
        )

    # 2. Inspect X-Forwarded-* headers.
    headers = request.headers
    forwarded_host = headers.get("x-forwarded-host")
    forwarded_proto = headers.get("x-forwarded-proto")
    if forwarded_host:
        # Take the first hop (RFC 7239 convention).
        host = forwarded_host.split(",")[0].strip()
        proto = (forwarded_proto or "https").split(",")[0].strip()
        return f"{proto}://{host}".rstrip("/")

    # 3. Synthesize from request.url.
    scheme = request.url.scheme or "http"
    host = request.url.hostname or "localhost"
    port = request.url.port
    # Drop standard ports.
    if port and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _resolve_region() -> str:
    return (
        os.getenv("COGNITO_REGION")
        or os.getenv("AWS_REGION")
        or _DEFAULT_REGION_FALLBACK
    )


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        # 503: this endpoint depends on ECS-injected env vars; absence is
        # treated as a transient configuration gap (Service Unavailable).
        logger.warning(
            "well_known_config_unavailable",
            missing_env=name,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"Server is not fully configured: {name} is not set. "
                "Contact your administrator."
            ),
            headers={"Cache-Control": _CACHE_CONTROL},
        )
    return value


def _sso_hints() -> "SsoHints":
    from .sso_scope_probe import gateway_region, scope_probe_required

    return SsoHints(scope_probe=True, scope_probe_required=scope_probe_required(),
                    scope_probe_region=gateway_region())


def _codex_enabled() -> bool:
    """Mirrors `mvp/openai_responses.py::_codex_enabled` (kept local rather
    than imported to avoid pulling the money-pipeline import graph into this
    unauthenticated bootstrap route). `STRATOCLAVE_CODEX_ENABLED` is the
    current name; the bare `CODEX_ENABLED` is a deprecated alias honoured
    only when the new name is unset, with no separate deprecation warning
    here — the route handler's own check already logs it once per process.
    Default TRUE (matches the route handler and `iac/lib/region-config.ts`):
    codex does not itself gate money or safety, every request through it
    still runs the same reservation/settlement pipeline as the Anthropic
    route, so defaulting it off only hid the route behind an undiscoverable
    env var. `value if value is not None else "true"`, not `value or
    "true"`: an explicit empty string must still mean disabled."""
    value = os.getenv("STRATOCLAVE_CODEX_ENABLED")
    if value is None:
        value = os.getenv("CODEX_ENABLED")
    return (value if value is not None else "true").lower() == "true"


def _resolve_codex_hints() -> Optional[CodexHints]:
    """Return Codex CLI hints when codex is enabled, otherwise None.

    The route handler in `mvp/openai_responses.py` re-checks the flag on
    every request so this discovery omission is purely cosmetic — old
    CLIs that never see `cli.codex` simply never offer the codex
    subcommand bootstrap.
    """
    if not _codex_enabled():
        return None
    raw_regions = os.getenv(
        "OPENAI_BEDROCK_REGIONS", _DEFAULT_OPENAI_SUPPORTED_REGIONS
    )
    regions = [r.strip() for r in raw_regions.split(",") if r.strip()]
    return CodexHints(
        default_model=os.getenv("DEFAULT_CODEX_MODEL", _DEFAULT_CODEX_MODEL_FALLBACK),
        openai_base_path=os.getenv("OPENAI_BASE_PATH", _DEFAULT_OPENAI_BASE_PATH),
        supported_regions=regions,
    )


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@router.get(
    "/stratoclave-config",
    response_model=StratoclaveConfig,
    summary="Return CLI bootstrap configuration (unauthenticated)",
    description=(
        "Bootstrap endpoint hit by the Stratoclave CLI on first run. The "
        "response is composed only of values already exposed by the "
        "Cognito Hosted UI; no secrets are included."
    ),
)
def get_stratoclave_config(request: Request, response: Response) -> StratoclaveConfig:
    # 1. Infer api_endpoint from the request.
    api_endpoint = _derive_api_endpoint(request)

    # localhost fallback: when the inference returns localhost, allow env
    # to override (covers dev hits through 127.0.0.1).
    if "localhost" in api_endpoint or "127.0.0.1" in api_endpoint:
        from core.deployment import api_endpoint as _configured_api_endpoint

        override = _configured_api_endpoint()
        if override:
            api_endpoint = override

    # 2. Cognito info (required env).
    user_pool_id = _require_env("COGNITO_USER_POOL_ID")
    client_id = _require_env("COGNITO_CLIENT_ID")
    cognito_domain = _require_env("COGNITO_DOMAIN")
    # COGNITO_DOMAIN is expected to be a full URL. If only a hostname was
    # supplied (e.g. "xxx.auth.us-east-1.amazoncognito.com"), upgrade it.
    if not cognito_domain.startswith(("http://", "https://")):
        cognito_domain = f"https://{cognito_domain}"
    cognito_domain = cognito_domain.rstrip("/")

    region = _resolve_region()

    # 3. CLI hints.
    default_model = os.getenv("DEFAULT_BEDROCK_MODEL") or _DEFAULT_CLI_MODEL_FALLBACK
    codex_hints = _resolve_codex_hints()

    config = StratoclaveConfig(
        schema_version="1",
        api_endpoint=api_endpoint,
        cognito=CognitoInfo(
            user_pool_id=user_pool_id,
            client_id=client_id,
            domain=cognito_domain,
            region=region,
        ),
        cli=CliHints(
            default_model=default_model,
            callback_port=_DEFAULT_CALLBACK_PORT,
            codex=codex_hints,
            sso=_sso_hints(),
        ),
    )

    # Defensive: regression guard against accidentally exposing a secret.
    _assert_no_secret(config)

    response.headers["Cache-Control"] = _CACHE_CONTROL

    logger.info(
        "well_known_config_served",
        api_endpoint=api_endpoint,
        has_cognito_domain=bool(cognito_domain),
        region=region,
        codex_enabled=codex_hints is not None,
    )

    return config


# ---------------------------------------------------------------------------
# Safety guard
# ---------------------------------------------------------------------------


_SECRET_SUBSTRINGS = ("secret", "password", "private_key", "aws_secret_access_key")


def _assert_no_secret(config: StratoclaveConfig) -> None:
    """Verify the response has no secret-looking fields.

    Redundant given the schema, but kept as a regression net for future
    field additions. Violations raise `RuntimeError` so they surface in
    server logs (a 500 would mask the real cause).
    """
    dumped = config.model_dump()

    def _walk(obj: object, path: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_lower = str(k).lower()
                for marker in _SECRET_SUBSTRINGS:
                    if marker in key_lower:
                        raise RuntimeError(
                            f"well_known config contains a secret-like field: {path}.{k}"
                        )
                _walk(v, f"{path}.{k}")

    _walk(dumped)
