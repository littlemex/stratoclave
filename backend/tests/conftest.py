"""Shared pytest fixtures for the Stratoclave backend test suite.

Design goals (from Team A-1 spec):
  - Never hit real AWS. All boto3 clients are redirected to moto.
  - DynamoDB tables match the production schema defined in
    `backend/dynamo/client.py` so repository code exercises real logic.
  - Fixtures are `function`-scoped so every test gets an isolated tree.

Only the minimum surface needed by the initial test set lives here; more
tables and helpers will be added as later tests land.
"""
from __future__ import annotations

import os
from typing import Iterator

import boto3
import pytest

# Hypothesis profiles for the stateful billing tests. `ci` fixes the
# exploration so a CI run is deterministic (derandomize) and won't flake on a
# time-based deadline; `dev` (default) explores more per run. Select with
# HYPOTHESIS_PROFILE=ci. No-op if hypothesis isn't installed.
try:
    from hypothesis import HealthCheck, settings

    settings.register_profile(
        "ci",
        max_examples=200,
        stateful_step_count=50,
        deadline=None,
        derandomize=True,
        suppress_health_check=[HealthCheck.too_slow],
    )
    settings.register_profile("dev", max_examples=100, stateful_step_count=30, deadline=None)
    settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "dev"))
except Exception:  # pragma: no cover - hypothesis optional at import time
    pass

# AWS credentials must be dummies *before* any boto3 import surface that
# might read the environment happens. Keep this at module load time.
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
os.environ["AWS_SESSION_TOKEN"] = "testing"
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ["AWS_REGION"] = "us-east-1"
# Dummy credentials still send the request. Refuse it here instead, so that a
# machine with no route to AWS behaves as CI does rather than hanging.
from tests.no_real_aws import install as _refuse_real_aws  # noqa: E402

_refuse_real_aws()
# Disable the lifespan seed so tests control state explicitly.
os.environ.setdefault("STRATOCLAVE_DISABLE_SEED", "true")
# Main.py treats env=production as strict (raises on missing required
# Cognito vars at import time). Override to development here so tests
# can import main without supplying a full prod env every time.
os.environ.setdefault("ENVIRONMENT", "development")
# Supply CORS_ORIGINS so _validate_cors_origins at import time passes.
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
# Table name prefix must match what repository code reads from env.
os.environ.setdefault("STRATOCLAVE_PREFIX", "stratoclave")

# Wire DynamoDB table names the way `backend/dynamo/client.py` expects.
_TABLE_ENVS = {
    "DYNAMODB_USERS_TABLE": "stratoclave-users",
    "DYNAMODB_USER_TENANTS_TABLE": "stratoclave-user-tenants",
    "DYNAMODB_USAGE_LOGS_TABLE": "stratoclave-usage-logs",
    "DYNAMODB_TENANTS_TABLE": "stratoclave-tenants",
    "DYNAMODB_PERMISSIONS_TABLE": "stratoclave-permissions",
    "DYNAMODB_API_KEYS_TABLE": "stratoclave-api-keys",
    "DYNAMODB_TRUSTED_ACCOUNTS_TABLE": "stratoclave-trusted-accounts",
    "DYNAMODB_SSO_PRE_REGISTRATIONS_TABLE": "stratoclave-sso-pre-registrations",
    "DYNAMODB_TENANT_BUDGETS_TABLE": "stratoclave-tenant-budgets",
    "DYNAMODB_PRICING_CONFIG_TABLE": "stratoclave-pricing-config",
    "DYNAMODB_RATE_LIMITS_TABLE": "stratoclave-rate-limits",
    "DYNAMODB_MODEL_QUOTAS_TABLE": "stratoclave-model-quotas",
    "DYNAMODB_OBSERVABILITY_TABLE": "stratoclave-observability",
    "DYNAMODB_ROUTING_SIGNALS_TABLE": "stratoclave-routing-signals",
    "DYNAMODB_SAAR_MEMORY_TABLE": "stratoclave-saar-memory",
    "DYNAMODB_CREDIT_LEDGER_TABLE": "stratoclave-credit-ledger",
    "DYNAMODB_QUOTA_EVENTS_TABLE": "stratoclave-quota-events",
    # The promotion-candidate store. Three row kinds share this table, told apart
    # by sort key: a candidate row, one identifier-reservation row per public name
    # the candidate claims, and the probe verdict a candidate is activated
    # against. Wired up here rather than privately in one test file because
    # several need to seed rows into it -- the same reasoning the quota-events
    # table above already gives for itself.
    "DYNAMODB_PROMOTION_CANDIDATES_TABLE": "stratoclave-promotion-candidates",
}
for k, v in _TABLE_ENVS.items():
    os.environ.setdefault(k, v)


# A test that rebinds a module-level function of the application by assignment,
# instead of through `monkeypatch`, leaves every later test in the same worker
# running against the replacement. The guard in `tests/_module_patch_guard.py`
# fails the test that does it; see that module for what it watches.
from tests import _module_patch_guard as _guard  # noqa: E402

_application_functions_are_restored = _guard._application_functions_are_restored
monkeypatch = _guard.monkeypatch


@pytest.fixture(autouse=True)
def _aws_safety_net(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee AWS_PROFILE is not set during tests so the mock endpoints
    stay in effect even if the host has a real profile configured.

    Also reset the rate limiter's cached low-level client between tests: it is
    lazily built on first use and cached in a module global, so a client built
    outside a moto mock (or in a prior test's mock) must not leak into the next
    test. Each test rebuilds it inside its own context.
    """
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    import core.rate_limit_ddb as _rl
    _rl._rl_client = None
    # Fresh in-process fallback counter per test (degraded-mode limiter state
    # must not leak across tests).
    _rl._local_fallback = _rl._LocalWindows()
    # SAAR's hot-read client is a lazily-built module global with the same
    # leak-across-moto-mocks hazard; reset it per test.
    try:
        from mvp.routing import saar as _saar
        _saar.reset_read_client()
    except Exception:  # noqa: BLE001 — routing import optional in minimal envs
        pass
    # Pricing caches are process-global (the 60s effective-rate cache AND the
    # immutable per-version snapshot cache). Moto tables reset per test but these
    # do not, so a version set in one test would leak into the next (a settle
    # would freeze a stale version). Reset both before every test.
    try:
        from mvp import pricing as _pricing
        _pricing.reset_cache()
        _pricing.reset_version_cache()
    except Exception:  # noqa: BLE001 — pricing import optional in some minimal test envs
        pass
    # The composed registry -- the bundled entries plus any activated promotion
    # candidate -- is cached process-globally on a TTL for the same reason the
    # pricing rates above are. A test that monkeypatches `mvp.models._REGISTRY`
    # is invisible to it until the window expires, so a warmed cache from an
    # earlier test makes the patch silently ineffective and the model under test
    # resolve to whatever the previous one installed. Reset with the same
    # per-test discipline.
    try:
        # `reset`, not `invalidate`: invalidate keeps the last known-good
        # activated set (fail-static), which carried one test's activated model
        # into the next test whenever that test could not reach the store.
        from mvp.models import reset_composed_registry_for_test as _reset_registry
        _reset_registry()
    except Exception:  # noqa: BLE001 — absent before the composed registry exists
        pass
    # Hybrid-serving (vLLM) caches the parsed endpoint allowlist + pooled httpx
    # clients as module globals; reset so a test varying
    # STRATOCLAVE_VLLM_ENDPOINTS/flag does not leak into the next.
    try:
        from mvp.serving import vllm as _vllm
        _vllm.reset_for_test()
    except Exception:  # noqa: BLE001 — serving import optional in minimal envs
        pass
    # The catalog memoizes vLLM/bedrock targets; a test toggling the flag needs
    # a rebuild.
    try:
        from mvp.routing import chains as _chains
        _chains.reset_catalog()
    except Exception:  # noqa: BLE001
        pass
    # The the OpenAI-compatible endpoint transport now pools its clients and caches a bearer per region as
    # module globals, with expiry measured in monotonic seconds. Without a reset a
    # token minted by one test is served to the next — and whether that happens
    # depends on the machine's uptime, which is the worst kind of flake.
    try:
        from mvp import _openai_transport as _openai
        _openai.reset_transport_cache_for_tests()
    except Exception:  # noqa: BLE001 — transport import optional in minimal envs
        pass
    # Bedrock clients are pooled per region for the same reason.
    try:
        from mvp import _bedrock_clients as _bedrock
        _bedrock.reset_client_cache()
    except Exception:  # noqa: BLE001
        pass
    # Tenant routing configs are cached per process on a TTL, and so is the
    # last-known-good copy. Tests reuse tenant ids over fresh moto tables, so a
    # config one test wrote reached the next: an intermittent 403
    # `model_not_allowed` in tests that never configured an allowlist.
    try:
        from mvp.routing import config as _routing_config
        _routing_config.reset_for_test()
    except Exception:  # noqa: BLE001 — routing import optional in minimal envs
        pass
    # External VSR client caches a process-local pin state + httpx client.
    try:
        from mvp.vsr import client as _vsr
        _vsr.reset_for_test()
    except Exception:  # noqa: BLE001
        pass
    # Per-tenant VSR config store caches an S3 client + validate httpx client.
    try:
        from mvp.vsr import config_store as _vsr_cfg
        _vsr_cfg.reset_for_test()
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture
def dynamodb_mock() -> Iterator[boto3.resource]:
    """Start a moto mock_aws context and yield the DynamoDB resource with
    all Stratoclave tables created.

    The table schemas mirror production sufficiently for repository-level
    tests. GSIs are included where the repos query against them.
    """
    from dynamo.client import get_dynamodb_resource

    moto = pytest.importorskip("moto")
    with moto.mock_aws():
        get_dynamodb_resource.cache_clear()
        # The rate limiter holds its own (short-timeout) DynamoDB client;
        # reset it so it is rebuilt inside this moto mock.
        import core.rate_limit_ddb as _rl
        _rl._rl_client = None
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")

        # UserTenants: PK user_id, SK tenant_id. `tenant-id-index` mirrors
        # iac/lib/dynamodb-stack.ts (PK tenant_id, SK user_id) -- production
        # code (admin_tenants.list_tenant_users, team_lead's equivalent, and
        # F1's seat-count reconciler) queries it for a tenant's live
        # membership; it was missing from this mock table entirely (nothing
        # under moto exercised that query path before F1).
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_USER_TENANTS_TABLE"],
            KeySchema=[
                {"AttributeName": "user_id", "KeyType": "HASH"},
                {"AttributeName": "tenant_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "user_id", "AttributeType": "S"},
                {"AttributeName": "tenant_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "tenant-id-index",
                    "KeySchema": [
                        {"AttributeName": "tenant_id", "KeyType": "HASH"},
                        {"AttributeName": "user_id", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Tenants: PK tenant_id, with a GSI keyed on team_lead_user_id for
        # list_by_owner.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_TENANTS_TABLE"],
            KeySchema=[{"AttributeName": "tenant_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "tenant_id", "AttributeType": "S"},
                {"AttributeName": "team_lead_user_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "team-lead-index",
                    "KeySchema": [
                        {"AttributeName": "team_lead_user_id", "KeyType": "HASH"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # UsageLogs: PK tenant_id, SK timestamp_log_id
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_USAGE_LOGS_TABLE"],
            KeySchema=[
                {"AttributeName": "tenant_id", "KeyType": "HASH"},
                {"AttributeName": "timestamp_log_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "tenant_id", "AttributeType": "S"},
                {"AttributeName": "timestamp_log_id", "AttributeType": "S"},
                {"AttributeName": "user_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "user-id-index",
                    "KeySchema": [
                        {"AttributeName": "user_id", "KeyType": "HASH"},
                        {"AttributeName": "timestamp_log_id", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # TenantBudgets: PK tenant_id, SK sk ("BUDGET#<period>")
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_TENANT_BUDGETS_TABLE"],
            KeySchema=[
                {"AttributeName": "tenant_id", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "tenant_id", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # CreditLedger: PK pk ("TENANT#<id>#P#<period>"), SK sk ("EV#..."),
        # GSI run-index (gsi1pk/gsi1sk) for per-run money-move audit.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_CREDIT_LEDGER_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "run-index",
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                },
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # QuotaEvents: PK pk, SK sk, holding three row kinds in one collection —
        # a user's daily raise slot, a raise request, and the grant an approval
        # produces. Two indexes, and the SPARSENESS of each is load-bearing rather
        # than an optimisation:
        #   tenant-status-index (tenant_id, status#created_at) — an approver's
        #     queue. Slot rows deliberately do not write the bare `tenant_id`, so
        #     they are absent from it by construction.
        #   grant-expiry-index (grant_status, expires_at) — the sweeper's work
        #     list. `grant_status` is written only while a grant is ACTIVE and
        #     REMOVEd in the same transaction as every terminal transition, so a
        #     revoked grant leaves the index rather than being filtered out of it.
        # In the SHARED fixture and not a private one: a grant row is a thing
        # cross-part tests have to be able to seed, and a fixture inside one test
        # file would pass that file and leave every other one unable to.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_QUOTA_EVENTS_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "tenant_id", "AttributeType": "S"},
                {"AttributeName": "status_created_at", "AttributeType": "S"},
                {"AttributeName": "grant_status", "AttributeType": "S"},
                {"AttributeName": "expires_at", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "tenant-status-index",
                    "KeySchema": [
                        {"AttributeName": "tenant_id", "KeyType": "HASH"},
                        {"AttributeName": "status_created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                },
                {
                    "IndexName": "grant-expiry-index",
                    "KeySchema": [
                        {"AttributeName": "grant_status", "KeyType": "HASH"},
                        {"AttributeName": "expires_at", "KeyType": "RANGE"},
                    ],
                    # The projection the sweeper needs to revoke without a second
                    # read: the amount to subtract and the row to subtract it from.
                    "Projection": {
                        "ProjectionType": "INCLUDE",
                        "NonKeyAttributes": [
                            "grant_id", "tenant_id", "approved_amount_microusd",
                            "target_pk", "target_sk", "period",
                        ],
                    },
                },
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # PricingConfig: PK pk ("CONFIG#pricing"), SK sk
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_PRICING_CONFIG_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # RateLimits: PK pk ("RL#<scope>#<ip>#<window>"), TTL expires_at
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_RATE_LIMITS_TABLE"],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # ModelQuotas: PK pk ("TENANT#..." / "TENANT#...#USER#..."), SK sk
        # ("MQ#<model>#<period>"), TTL expires_at. One `used` counter per row.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_MODEL_QUOTAS_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Observability (P0-13/14): span records + workflow_run rollups. PK pk
        # ("TENANT#<t>#RUN#<run>"), SK sk ("SPAN#..." | "ROLLUP"), TTL expires_at,
        # GSI1 (sparse, rollups only) on gsi1pk/gsi1sk.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_OBSERVABILITY_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # RoutingSignals (P0-16): write-only append log. PK pk
        # ("TENANT#<t>#CAT#<c>#D#<yyyymmdd>#S#<shard>"), SK sk ("TS#<ms>#<span>"),
        # TTL expires_at. No GSI.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_ROUTING_SIGNALS_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # SAAR memory: PK pk ("SAARMEM#<tenant>"), SK sk ("SESSION#<...>"),
        # TTL ttl. One small item per (tenant, session). No GSI.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_SAAR_MEMORY_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # PromotionCandidates: PK pk, SK sk, no GSI. Candidate rows are
        # `pk="CANDIDATE#<profile_id>"`, reservations `pk="IDENTIFIER#<name>"`,
        # verdicts `pk="VERDICT#<profile_id>"`. A reservation is written in the
        # same transaction as its candidate, so two concurrent promotions of one
        # alias cannot both succeed. No secondary index: the table is small (one
        # row per model ever promoted) and is read in full, not queried by
        # attribute. A separate table from user-tenants deliberately -- these rows
        # decide which models are servable and must not share a lifecycle with
        # tenant data.
        dynamodb.create_table(
            TableName=_TABLE_ENVS["DYNAMODB_PROMOTION_CANDIDATES_TABLE"],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        yield dynamodb


@pytest.fixture
def seed_active_tenant(dynamodb_mock) -> dict:
    """Seed a single active UserTenants row with a known budget and yield
    the identifiers used by the tests.
    """
    user_id = "user-11111111-1111-1111-1111-111111111111"
    tenant_id = "default-org"

    from dynamo.user_tenants import UserTenantsRepository

    repo = UserTenantsRepository()
    repo.ensure(user_id=user_id, tenant_id=tenant_id, role="user", total_credit=10_000)
    return {"user_id": user_id, "tenant_id": tenant_id, "total_credit": 10_000}


@pytest.fixture
def seed_tenant_with_pool(dynamodb_mock) -> dict:
    """Seed an active UserTenants row plus a TenantBudgets pool for the current
    period, and yield the identifiers and limits used by the pool tests.

    The per-user token balance is generous (1e9) so pool tests exercise the
    dollar pool ceiling rather than the per-user token cap unless a test
    deliberately sets a tighter personal balance.
    """
    from dynamo.tenant_budgets import TenantBudgetsRepository, current_period
    from dynamo.user_tenants import UserTenantsRepository

    user_id = "user-22222222-2222-2222-2222-222222222222"
    tenant_id = "acme-eng"
    period = current_period()
    pool_limit_microusd = 5_000_000  # $5.00

    UserTenantsRepository().ensure(
        user_id=user_id, tenant_id=tenant_id, role="user", total_credit=1_000_000_000
    )
    # An operator's own figure, which is what this fixture always seeded: the
    # ceiling is $5.00 because a test said so, not because of a seat count. Same
    # effective ceiling as before, through the setter that now writes a figure.
    TenantBudgetsRepository().set_manual_limit(
        tenant_id=tenant_id, period=period, manual_limit_microusd=pool_limit_microusd
    )
    return {
        "user_id": user_id,
        "tenant_id": tenant_id,
        "period": period,
        "pool_limit_microusd": pool_limit_microusd,
    }
