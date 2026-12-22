"""Phase S: Login endpoint via AWS SSO / STS.

POST /api/mvp/auth/sso-exchange

Input: presigned request that the CLI signed with sigv4 for `sts:GetCallerIdentity`
  {
    "method": "POST",
    "url": "https://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
    "headers": { "Authorization": "AWS4-HMAC-SHA256 ...", "X-Amz-Date": "...", ... }
  }

Steps:
  1. Backend validates the presigned URL, calls STS directly, and extracts Arn/UserId/Account.
  2. Classifies identity_type (sso_user/federated_role/iam_user/instance_profile).
  3. Runs a 4-stage gate check using TrustedAccounts allowlist + role patterns + provisioning policy.
  4. Resolves or creates the corresponding Cognito User Pool user (auth_method=sso).
  5. Issues an access_token via "mint random password → admin_initiate_auth → discard password".

Returns:
  { access_token, id_token, refresh_token, expires_in, token_type, email, user_id,
    roles, org_id, identity_type, new_user }
"""
from __future__ import annotations

import logging
import os
import secrets
import string
from typing import Optional

import boto3
from botocore.exceptions import ClientError
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from core.cognito_secret_hash import compute_secret_hash
from core.rate_limit import (
    SSO_EXCHANGE_RATE_LIMIT,
    check_identity_rate_limit,
    limiter,
    sign_in_address,
)

from dynamo import (
    SsoPreRegistrationsRepository,
    TenantsRepository,
    UsersRepository,
    UserTenantsRepository,
)

from .authz import log_audit_event
from .sso_gate import validate_sso_identity
from .sso_sts import SignedStsRequest, verify_and_call_sts


router = APIRouter(prefix="/api/mvp/auth", tags=["mvp-sso"])
_log = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Request / Response models
# ------------------------------------------------------------------
class SignedStsRequestModel(BaseModel):
    """One SigV4-signed STS request, as the CLI signed it."""

    model_config = ConfigDict(extra="forbid")
    method: str = Field(pattern="^(POST|post)$")
    url: str = Field(min_length=1, max_length=2048)
    headers: dict[str, str]
    # The STS body is a fixed string, but it is included in the sigv4 signature and
    # must be forwarded exactly as received from the CLI.
    body: str = Field(default="", max_length=2048)


class SsoExchangeRequest(SignedStsRequestModel):
    """The signed `GetCallerIdentity` sent by the CLI, and with temporary credentials
    the scope probe signed with the same credential (`mvp.sso_scope_probe`)."""

    scope_probe: Optional[SignedStsRequestModel] = None


class SsoExchangeResponse(BaseModel):
    status: str = "authenticated"
    access_token: str
    id_token: Optional[str] = None
    refresh_token: Optional[str] = None
    expires_in: Optional[int] = None
    token_type: Optional[str] = None
    email: str
    user_id: str
    roles: list[str]
    org_id: str
    identity_type: str
    new_user: bool = False


# ------------------------------------------------------------------
# Cognito helpers
# ------------------------------------------------------------------
def _cognito_client():
    region = os.getenv("COGNITO_REGION") or os.getenv("AWS_REGION", "us-east-1")
    return boto3.client("cognito-idp", region_name=region)


def _require_env(name: str) -> str:
    val = os.getenv(name)
    if not val:
        raise HTTPException(status_code=500, detail=f"{name} is not configured")
    return val


def _generate_temp_password() -> str:
    alphabet_lower = string.ascii_lowercase
    alphabet_upper = string.ascii_uppercase
    digits = string.digits
    symbols = "!@#$%^&*()-_=+[]{}"
    required = [
        secrets.choice(alphabet_lower),
        secrets.choice(alphabet_upper),
        secrets.choice(digits),
        secrets.choice(symbols),
    ]
    remain_pool = alphabet_lower + alphabet_upper + digits + symbols
    remain = [secrets.choice(remain_pool) for _ in range(20)]
    chars = required + remain
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _cognito_get_user_sub(pool_id: str, username: str) -> Optional[str]:
    cognito = _cognito_client()
    try:
        resp = cognito.admin_get_user(UserPoolId=pool_id, Username=username)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return None
        raise
    for attr in resp.get("UserAttributes", []):
        if attr.get("Name") == "sub":
            return attr.get("Value")
    return None


def _cognito_create_sso_user(
    pool_id: str, email: str, tenant_id: str
) -> str:
    """Create a Cognito user for SSO login and set a permanent password automatically."""
    cognito = _cognito_client()
    try:
        resp = cognito.admin_create_user(
            UserPoolId=pool_id,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "custom:org_id", "Value": tenant_id},
            ],
            DesiredDeliveryMediums=[],
            MessageAction="SUPPRESS",
        )
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code == "UsernameExistsException":
            # Concurrent creation race: fetch the existing sub and continue.
            sub = _cognito_get_user_sub(pool_id, email)
            if not sub:
                raise HTTPException(
                    status_code=502,
                    detail="Cognito user exists but sub not retrievable",
                )
            return sub
        raise HTTPException(
            status_code=502, detail=f"Cognito admin_create_user failed: {code}"
        )

    sub: Optional[str] = None
    for attr in resp.get("User", {}).get("Attributes", []):
        if attr.get("Name") == "sub":
            sub = attr.get("Value")
            break
    if not sub:
        raise HTTPException(status_code=502, detail="Cognito response missing sub")
    return sub


def _cognito_set_permanent_password(pool_id: str, email: str, password: str) -> None:
    cognito = _cognito_client()
    try:
        cognito.admin_set_user_password(
            UserPoolId=pool_id,
            Username=email,
            Password=password,
            Permanent=True,
        )
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        raise HTTPException(
            status_code=502,
            detail=f"Cognito admin_set_user_password failed: {code}",
        )


def _cognito_admin_password_auth(
    pool_id: str, client_id: str, client_secret: str, email: str, password: str
) -> dict:
    """#345 item 3: `client_id` here is ALWAYS the confidential machine
    client (`COGNITO_MACHINE_CLIENT_ID`), never the human one -- that
    client has a secret, so every `AdminInitiateAuth` call against it
    must carry `SECRET_HASH` in `AuthParameters` or Cognito refuses the
    call outright (confirmed against AWS's own documentation; see
    `core/cognito_secret_hash.py`)."""
    cognito = _cognito_client()
    secret_hash = compute_secret_hash(email, client_id, client_secret)
    try:
        resp = cognito.admin_initiate_auth(
            UserPoolId=pool_id,
            ClientId=client_id,
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={
                "USERNAME": email,
                "PASSWORD": password,
                "SECRET_HASH": secret_hash,
            },
        )
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        raise HTTPException(
            status_code=502, detail=f"Cognito admin_initiate_auth failed: {code}"
        )
    return resp.get("AuthenticationResult") or {}


# ------------------------------------------------------------------
# Endpoint
# ------------------------------------------------------------------
def _charge_identity(request: Request, sts_identity) -> None:
    check_identity_rate_limit(
        "auth_sso_exchange_identity",
        "sts",
        f"{sts_identity.account_id}:{sts_identity.principal_id or sts_identity.arn}",
        sign_in_address(request),
        SSO_EXCHANGE_RATE_LIMIT,
    )


@router.post("/sso-exchange", response_model=SsoExchangeResponse)
@limiter.limit(SSO_EXCHANGE_RATE_LIMIT)
def sso_exchange(request: Request, body: SsoExchangeRequest) -> SsoExchangeResponse:
    """Two independent limits (`core/rate_limit.py`): the decorator above is
    this route's own per-address flood guard, at `SSO_EXCHANGE_RATE_LIMIT`
    (default 20/minute) -- the STS presigned verification itself is cheap but
    we forward it to the AWS STS API, so an unbounded rate would let an
    attacker waste our rate budget and run identity-enumeration against the
    allowlisted accounts.

    There is deliberately NO identity-keyed charge before STS has verified
    the request. An access key id parsed out of `body.headers`'
    `Authorization` string at this point is an attacker-controlled string,
    not proof of anything -- `Authorization` is the whole JSON body a caller
    POSTs, unsigned-by-us and unverified-by-anyone until `verify_and_call_sts`
    below actually calls STS. Charging a bucket keyed on it here would let
    anyone who merely knows (not holds) a victim's access key id -- which is
    not a secret, unlike the key itself -- spend that victim's quota by
    fabricating a SigV4-shaped header STS will reject; the real control
    against that is identical to any other forged signature: STS itself
    refuses it. Only once `verify_and_call_sts` has returned successfully
    (meaning STS verified the signature against real, held credentials) does
    this charge the IDENTITY THAT WAS ACTUALLY VERIFIED, below."""
    _ = request
    # Charged exactly once per verified attempt: by `verify_and_call_sts` as soon as
    # STS has verified the caller (before the scope probe, so a refused or parallel
    # attempt is charged too), or here if it returned without doing so.
    charged: list[bool] = []

    def charge(identity) -> None:
        if not charged:
            charged.append(True)
            _charge_identity(request, identity)

    # 1. Verify STS presigned request and extract identity.
    sts_identity = verify_and_call_sts(
        method=body.method,
        url=body.url,
        headers=dict(body.headers),
        body=body.body,
        scope_probe=None if body.scope_probe is None else SignedStsRequest(
            method=body.scope_probe.method,
            url=body.scope_probe.url,
            headers=dict(body.scope_probe.headers),
            body=body.scope_probe.body,
        ),
        on_verified=charge,
    )

    # Charge the bucket for the identity STS just verified -- the account id
    # plus the AWS-assigned, caller-cannot-choose prefix of the UserId
    # (`principal_id`; falls back to the full ARN for the rare identity type
    # that has none), not the RoleSessionName tail of the ARN, which whoever
    # called AssumeRole picks and could rotate per request to evade a
    # per-ARN bucket the same way an unverified access key id could.
    charge(sts_identity)

    # 2. Run the 4-gate validation.
    try:
        trusted = validate_sso_identity(sts_identity)
    except HTTPException as e:
        log_audit_event(
            event="sso_login_denied",
            actor_id=f"sso:{sts_identity.account_id}",
            target_id=None,
            details={
                "reason": e.detail,
                "arn": sts_identity.arn,
                "account_id": sts_identity.account_id,
                "identity_type": sts_identity.identity_type,
            },
        )
        raise

    # 3. Resolve or create the Cognito user.
    pool_id = _require_env("COGNITO_USER_POOL_ID")
    # #345 item 3: this path authenticates service/"Vouch-by-STS"
    # accounts, never a human -- it MUST use the confidential machine
    # client (`iac/lib/cognito-stack.ts`'s `MachineClient`), not the
    # human client `mvp/cognito_auth.py`'s interactive `/login` route
    # uses. `COGNITO_MACHINE_CLIENT_SECRET` is injected by ECS from
    # Secrets Manager at task start (`lib/ecs-stack.ts`'s `secrets:`
    # wiring), never fetched by this code at request time.
    client_id = _require_env("COGNITO_MACHINE_CLIENT_ID")
    client_secret = _require_env("COGNITO_MACHINE_CLIENT_SECRET")

    tenants_repo = TenantsRepository()
    tenant_id = trusted.target_tenant_id or os.getenv("DEFAULT_ORG_ID", "default-org")
    tenant_rec = tenants_repo.get(tenant_id)
    if not tenant_rec:
        raise HTTPException(
            status_code=422,
            detail=f"target tenant not found: {tenant_id}",
        )

    users_repo = UsersRepository()
    existing = users_repo.get_by_email(trusted.email)
    is_new_user = existing is None

    if is_new_user:
        # Check whether a Cognito user already exists under a non-SSO auth method (U2 conflict check).
        existing_sub = _cognito_get_user_sub(pool_id, trusted.email)
        if existing_sub:
            # User exists in Cognito but not in DynamoDB — likely an admin bootstrapped via another route.
            # Refuse to convert the existing Cognito user to SSO (fail safe).
            log_audit_event(
                event="sso_login_denied",
                actor_id=f"sso:{sts_identity.account_id}",
                target_id=existing_sub,
                details={
                    "reason": "email already registered in Cognito under a different auth_method",
                    "email": trusted.email,
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{trusted.email} already has a password-based Cognito account. "
                    "Ask an administrator to delete and re-invite."
                ),
            )

        sub = _cognito_create_sso_user(pool_id, trusted.email, tenant_id)
        users_repo.put_user(
            user_id=sub,
            email=trusted.email,
            auth_provider="cognito",
            auth_provider_user_id=sub,
            org_id=tenant_id,
            roles=[trusted.target_role],
            auth_method="sso",
            sso_account_id=sts_identity.account_id,
            sso_principal_arn=sts_identity.arn,
            sso_principal_id=sts_identity.principal_id,
        )
        # UserTenants bootstrap. SSO provisioning is an explicit sign-up
        # flow, so archived rows are allowed to be revived here — unlike
        # the passive `/api/mvp/me` path, where resurrection would be a
        # silent way to bypass tenant archive (P0-1).
        UserTenantsRepository().ensure(
            user_id=sub,
            tenant_id=tenant_id,
            role=trusted.target_role,
            total_credit=trusted.target_credit,
            allow_resurrection=True,
        )
        log_audit_event(
            event="sso_user_provisioned",
            actor_id=f"sso:{sts_identity.account_id}",
            target_id=sub,
            target_type="user",
            tenant_id=tenant_id,
            details={
                "email": trusted.email,
                "role": trusted.target_role,
                "identity_type": sts_identity.identity_type,
                "arn": sts_identity.arn,
            },
        )
        # Consume the invite.
        # A-10-invite: prior to this fix the consume step swallowed any
        # exception (DynamoDB throttling, race with another consumer,
        # etc.). The login flow then proceeded — but the invite was
        # still marked unconsumed, so the same invite could be replayed
        # to provision additional principals. We fail closed instead:
        # if we cannot prove the invite was consumed, abort the login
        # before issuing Cognito credentials.
        invites_repo = SsoPreRegistrationsRepository()
        try:
            invite = invites_repo.get(trusted.email)
            if invite and not invite.get("consumed_at"):
                invites_repo.mark_consumed(trusted.email)
        except Exception as e:
            _log.warning("sso_invite_consume_failed: %s", e)
            raise HTTPException(
                status_code=503,
                detail=(
                    "Could not finalise the SSO invitation; please retry. "
                    "If the problem persists contact your administrator."
                ),
            )
    else:
        sub = str(existing["user_id"])
        existing_method = str(existing.get("auth_method") or "cognito")
        if existing_method != "sso":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{trusted.email} exists with auth_method={existing_method}. "
                    "SSO login is not permitted for this user."
                ),
            )
        # Refuse to continue if the incoming STS principal is not the one bound when
        # the user was provisioned.
        #
        # This used to compare the ARN, which does not bind anything: an
        # assumed-role ARN is `…:assumed-role/<role>/<RoleSessionName>`, and the
        # session name is chosen by whoever calls AssumeRole. A second caller of the
        # same role who passed the same session name reproduced the ARN byte for
        # byte and passed this check — which is exactly the takeover the check was
        # written to stop. The binding is now on the AWS-assigned part of the STS
        # UserId (`AROA…` / `AIDA…`), which no caller can choose.
        #
        # Rows provisioned before that id was recorded carry only the ARN. They are
        # compared on the ARN, as before, and upgraded on this login — the residual
        # window is one successful login per pre-existing user, and it is narrower
        # than the old behaviour rather than wider.
        bound_principal = str(existing.get("sso_principal_id") or "")
        incoming_principal = str(sts_identity.principal_id or "")
        bound_arn = str(existing.get("sso_principal_arn") or "")
        if not principal_matches(existing, sts_identity):
            _log.warning(
                "sso_principal_mismatch",
                extra={
                    "email": trusted.email,
                    "bound_principal": bound_principal or "<legacy-arn-only>",
                    "incoming_principal": incoming_principal,
                    "bound_arn_tail": bound_arn[-30:],
                    "incoming_arn_tail": sts_identity.arn[-30:],
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Identity is not authorized for this account "
                    "(principal mismatch). Contact an administrator to "
                    "rebind the SSO principal."
                ),
            )

    # 4. Issue a random password → admin_initiate_auth → immediately overwrite to invalidate.
    # (P1-4): Overwriting with a second random value immediately after admin_initiate_auth
    # ensures that even if temp_pw leaks via logs or MITM, it is already invalid in Cognito.
    # A failure to overwrite is non-fatal (auth already succeeded); log a warning for audit.
    temp_pw = _generate_temp_password()
    _cognito_set_permanent_password(pool_id, trusted.email, temp_pw)
    auth_result = _cognito_admin_password_auth(
        pool_id, client_id, client_secret, trusted.email, temp_pw
    )
    # Drop temp_pw from scope to prevent accidental reuse.
    del temp_pw

    if not auth_result:
        raise HTTPException(status_code=502, detail="Cognito returned empty auth result")

    # Belt-and-braces: overwrite the just-used password with a fresh random
    # value so it cannot be replayed even if the previous value leaked.
    # The user never sees either password — they always go through this flow.
    try:
        _cognito_set_permanent_password(
            pool_id, trusted.email, _generate_temp_password()
        )
    except HTTPException as exc:
        # A set-password failure here is non-fatal: the original auth
        # already succeeded. Log loudly so operations can investigate.
        _log.warning(
            "sso_post_auth_password_rotate_failed",
            extra={"email": trusted.email, "status": exc.status_code},
        )

    users_repo.record_sso_login(
        user_id=sub,
        sso_account_id=sts_identity.account_id,
        sso_principal_arn=sts_identity.arn,
        sso_principal_id=sts_identity.principal_id,
    )

    log_audit_event(
        event="sso_login_success",
        actor_id=sub,
        actor_email=trusted.email,
        tenant_id=tenant_id,
        details={
            "account_id": sts_identity.account_id,
            "identity_type": sts_identity.identity_type,
            "arn": sts_identity.arn,
            "new_user": is_new_user,
        },
    )

    # Re-fetch user data (roles are set at provisioning time; for existing users, prefer the DB value).
    fresh = users_repo.get_by_user_id(sub) or {}
    roles = _extract_roles(fresh)
    org_id = str(fresh.get("org_id") or tenant_id)

    return SsoExchangeResponse(
        access_token=auth_result.get("AccessToken") or "",
        id_token=auth_result.get("IdToken"),
        refresh_token=auth_result.get("RefreshToken"),
        expires_in=auth_result.get("ExpiresIn"),
        token_type=auth_result.get("TokenType"),
        email=trusted.email,
        user_id=sub,
        roles=roles,
        org_id=org_id,
        identity_type=sts_identity.identity_type,
        new_user=is_new_user,
    )


def principal_matches(existing: dict, sts_identity) -> bool:
    """Whether an incoming STS identity is the principal this user was bound to.

    Pure, and separate from the exchange flow, because the flow needs Cognito and
    this predicate is the whole security property: it is what stops a second caller
    in a trusted account from logging in as an existing user.

    The comparison is on `sso_principal_id` — the AWS-assigned part of the STS
    UserId — precisely because the ARN is not a principal. An assumed-role ARN ends
    in the RoleSessionName, which the caller of AssumeRole picks, so comparing ARNs
    accepted anyone who could assume the same role and pass the same session name.

    A row that predates the recorded principal id falls back to the ARN comparison,
    which is what it had before; the login that passes it writes the id, so the
    fallback is used at most once per pre-existing user.
    """
    bound_principal = str(existing.get("sso_principal_id") or "")
    if bound_principal:
        return str(getattr(sts_identity, "principal_id", "") or "") == bound_principal
    bound_arn = str(existing.get("sso_principal_arn") or "")
    if not bound_arn:
        return True
    return bound_arn == sts_identity.arn


def _extract_roles(user: dict) -> list[str]:
    raw = user.get("roles") or []
    if isinstance(raw, str):
        return [raw]
    return [str(r) for r in raw]


