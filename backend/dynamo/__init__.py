"""
DynamoDB repositories for MVP (Phase 2 / Phase S).

All table names are resolved from environment variables (also written to SSM
Parameter Store by the CDK stack).

Tables used in Phase 2:
- Users: core user records (1:1 with Cognito sub)
- UserTenants: user × tenant membership + credit balance (status: active/archived)
- UsageLogs: token consumption history
- Tenants: tenant metadata (name, owner, default_credit)
- Permissions: role → permissions (RBAC source of truth, seeded from permissions.json)

Tables used in Phase S (AWS SSO / STS login):
- TrustedAccounts: allowlist of trusted AWS account IDs + provisioning policy
- SsoPreRegistrations: pre-registered emails for invite_only provisioning
"""
from .client import get_dynamodb_resource
from .users import UsersRepository
from .usage_logs import UsageLogsRepository
from .tenants import (
    TenantsRepository,
    TenantNotFoundError,
    TenantLimitExceededError,
    ADMIN_OWNED,
)
from .permissions import PermissionsRepository
from .trusted_accounts import (
    TrustedAccountsRepository,
    TrustedAccountNotFoundError,
)
from .sso_pre_registrations import (
    SsoPreRegistrationsRepository,
    SsoInviteNotFoundError,
    build_iam_user_lookup_key,
)
from .user_tenants import CreditExhaustedError, UserTenantsRepository
from .api_keys import (
    ApiKeysRepository,
    ApiKeyLimitExceededError,
    ApiKeyNotFoundError,
    IdleTimeoutCheckUnavailable,
    AncestorChainCheckUnavailable,
    MAX_ACTIVE_DERIVED_KEYS_PER_USER,
    MAX_ACTIVE_KEYS_PER_USER,
    KEY_PREFIX as API_KEY_PREFIX,
    is_api_key,
    hash_key as hash_api_key,
    to_public_dict as api_key_to_public_dict,
    REUSE_LEEWAY_SECONDS,
    PENDING_WINDOW_MINUTES,
    lineage_max_lifetime_days,
    max_derivation_depth,
    MAX_DERIVATION_DEPTH_CEILING,
)
from .ui_tickets import (
    UiTicketsRepository,
    TicketNotFoundError,
)
from .tenant_budgets import (
    TenantBudgetsRepository,
    KIND_PREPAID,
    PREPAID_PERIOD,
    current_period,
)
from .credit_ledger import CreditLedgerRepository
from .quota_events import QuotaEventsRepository

__all__ = [
    "CreditLedgerRepository",
    "get_dynamodb_resource",
    "UsersRepository",
    "UserTenantsRepository",
    "CreditExhaustedError",
    "UsageLogsRepository",
    "TenantsRepository",
    "TenantNotFoundError",
    "TenantLimitExceededError",
    "ADMIN_OWNED",
    "PermissionsRepository",
    "TrustedAccountsRepository",
    "TrustedAccountNotFoundError",
    "SsoPreRegistrationsRepository",
    "SsoInviteNotFoundError",
    "build_iam_user_lookup_key",
    "ApiKeysRepository",
    "ApiKeyLimitExceededError",
    "ApiKeyNotFoundError",
    "IdleTimeoutCheckUnavailable",
    "AncestorChainCheckUnavailable",
    "MAX_ACTIVE_DERIVED_KEYS_PER_USER",
    "MAX_ACTIVE_KEYS_PER_USER",
    "API_KEY_PREFIX",
    "REUSE_LEEWAY_SECONDS",
    "PENDING_WINDOW_MINUTES",
    "lineage_max_lifetime_days",
    "max_derivation_depth",
    "MAX_DERIVATION_DEPTH_CEILING",
    "is_api_key",
    "hash_api_key",
    "api_key_to_public_dict",
    "UiTicketsRepository",
    "TicketNotFoundError",
    "TenantBudgetsRepository",
    "QuotaEventsRepository",
    "current_period",
    "KIND_PREPAID",
    "PREPAID_PERIOD",
]
