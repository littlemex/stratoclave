"""Cognito PreAuthentication Lambda trigger (#345 item 3: Cognito hardening).

Deployed by `iac/lib/cognito-stack.ts` as a standalone zip asset (this
directory, as-is -- no package wrapper, no third-party dependencies
beyond boto3, which every Lambda Python runtime already bundles). Kept
deliberately small and dependency-free: PreAuthentication is invoked
SYNCHRONOUSLY and blocks every sign-in on its own response, so pulling
in this repository's full backend dependency tree here would add its
import time to every single login.

WHAT THIS CHECKS, AND WHY IT EXISTS AT ALL

CORRECTION (2026-12-22, Opus 5.6 review): an earlier version of this
docstring called the app-client split itself (`MachineClient`'s secret
and its `ADMIN_USER_PASSWORD_AUTH`-only `authFlows`) the "primary
control" and called THIS trigger a mere backstop. That is wrong for the
threat #345 item 3 actually names. A Cognito password belongs to the
USER, not to whichever app client happened to set it, and the CALLER
chooses `ClientId` at `InitiateAuth` time -- the human client (no
secret, publicly callable, no AWS credential required) will happily
authenticate a service account's leaked password too, if that account's
Cognito user and password exist in the same pool, which they do. The
client split closes a DIFFERENT gap (it stops a leaked service-account
password from completing `ADMIN_USER_PASSWORD_AUTH` against the MACHINE
client without separately-held AWS IAM credentials) but does nothing to
stop that same leaked password being replayed against the HUMAN
client's `ALLOW_USER_PASSWORD_AUTH`. THIS trigger -- the (auth_method,
client) match below -- is what actually closes that path, which makes
it load-bearing, not a backstop: disabling it during an incident
reopens exactly the gap #345 item 3 asks to close. Treat an alarm on
this Lambda's error rate accordingly (see `iac/lib/cognito-stack.ts`).

This trigger looks the signing-in user up by `sub` in
the Users table -- the same table `backend/dynamo/users.py` already
stamps with `auth_method: "cognito" | "sso"` on every write -- and
refuses any (account kind, client) pairing that does not match:

    auth_method == "sso"      -> must sign in through MACHINE_CLIENT_ID
    auth_method != "sso"      -> must sign in through HUMAN_CLIENT_ID

FAILS CLOSED. A `sub` missing from the event, or a `sub` with no
matching DynamoDB row, is rejected -- never treated as "unknown, so
allow". Every legitimate user already has a DynamoDB row before their
first Cognito authentication: both `backend/bootstrap/seed.py` (the
human bootstrap admin) and `backend/mvp/sso_exchange.py` (every
service/"Vouch-by-STS" account) write or update that row before ever
calling `admin_initiate_auth`, so this should never fire on real
traffic.

Event shape (confirmed against AWS's own documentation and worked
example, 2026-12-22):
https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-authentication.html

    {
      "callerContext": {"clientId": "..."},
      "request": {
        "userAttributes": {"sub": "...", "email": "...", ...},
        "validationData": {...},
        "userNotFound": bool,
      },
      "response": {},
    }

Per that same page: "Amazon Cognito doesn't process any added
information that your function returns in the response. Your function
can return an error to reject the sign-in attempt, or use API
operations to query and modify your resources" -- which is exactly
what this function does: an `AdminAuthRejected` exception rejects the
sign-in, and the DynamoDB `GetItem` call is the "query your resources"
the same sentence names. A SUCCESSFUL check returns the event object
back to Cognito unchanged, matching AWS's own canonical example on that
page.
"""
from __future__ import annotations

import os
import time
from typing import Any

import boto3

_SSM_PARAM_CACHE: dict[str, tuple[str, float]] = {}
_SSM_PARAM_CACHE_TTL_SECONDS = 300


class AdminAuthRejected(Exception):
    """Raised to reject a sign-in attempt. Cognito's own contract for
    this trigger (see module docstring) is that any raised exception
    rejects the sign-in -- the exception's message becomes the error
    Cognito returns to the caller, so it must not leak the DynamoDB
    item contents or any other internal detail."""


_GENERIC_REJECTION = "Sign-in rejected."
# `preventUserExistenceErrors: true` on both app clients means Cognito
# already hides "does this account exist" from the caller for a bad
# password; a reviewer (Opus 5.6, 2026-12-22) correctly pointed out that
# per-reason messages here would reopen exactly that -- callers could
# distinguish "no sub", "no DynamoDB row" and "wrong client for this
# account kind" by message text alone, which is an enumeration oracle
# this trigger must not become. Every `AdminAuthRejected` raised below
# therefore carries the SAME generic text; the specific reason is only
# ever logged server-side (`print`, which Lambda sends to CloudWatch),
# never returned to the caller.


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    client_id = event.get("callerContext", {}).get("clientId")
    request = event.get("request", {}) or {}
    user_attributes = request.get("userAttributes", {}) or {}
    sub = user_attributes.get("sub")

    # Cognito sets `userNotFound: true` and still invokes this trigger
    # for a sign-in attempt against a username that does not exist, so
    # that timing does not leak existence either. There is no user to
    # classify, so there is nothing for this trigger to check -- it must
    # return the event, not reject, and let Cognito's own
    # `preventUserExistenceErrors` produce its normal generic failure
    # (a reviewer, 2026-12-22, correctly flagged the earlier version's
    # `AdminAuthRejected` here as fail-OPEN-shaped in intent but actually
    # just a redundant, distinguishable rejection on top of Cognito's own
    # -- removing it, not hardening it, is the fix).
    if request.get("userNotFound"):
        return event

    if not sub:
        print("cognito_pre_auth_rejected reason=no_sub")
        raise AdminAuthRejected(_GENERIC_REJECTION)

    item = _get_user_by_sub(sub)
    if item is None:
        print(f"cognito_pre_auth_rejected reason=no_user_row sub={sub}")
        raise AdminAuthRejected(_GENERIC_REJECTION)

    # `dynamo/users.py::put_user` backfills a missing `auth_method` to
    # `"cognito"` for every row it writes going forward; a row written
    # before that backfill existed could still lack the attribute
    # entirely, so an absent value is read the same way that repository
    # itself already treats it -- as `"cognito"` (human). Anything else
    # (a typo, a corrupted value, a future third auth_method this
    # trigger does not yet know about) is rejected explicitly rather
    # than silently falling into the human branch -- a reviewer
    # (2026-12-22) correctly flagged the previous `else` as an implicit
    # allowlist-of-one-value-plus-everything-else.
    auth_method = item.get("auth_method") or "cognito"
    if auth_method not in ("sso", "cognito"):
        print(f"cognito_pre_auth_rejected reason=unknown_auth_method value={auth_method!r}")
        raise AdminAuthRejected(_GENERIC_REJECTION)

    # Only the ONE parameter relevant to this account's own kind is
    # fetched -- not both unconditionally. Besides halving the SSM call
    # volume (see `_get_ssm_parameter`'s caching note), this also means a
    # transient problem fetching the MACHINE parameter can never block a
    # HUMAN sign-in and vice versa; a reviewer (2026-12-22) pointed out
    # that fetching both unconditionally made a human-login outage
    # possible from a machine-client-only misconfiguration, which is
    # exactly the kind of blast-radius widening a defense-in-depth
    # backstop must not introduce.
    if auth_method == "sso":
        expected_client_id = _get_ssm_parameter(os.environ["MACHINE_CLIENT_ID_PARAM"])
    else:
        expected_client_id = _get_ssm_parameter(os.environ["HUMAN_CLIENT_ID_PARAM"])

    if client_id != expected_client_id:
        print(
            "cognito_pre_auth_rejected reason=client_mismatch "
            f"auth_method={auth_method} sub={sub}"
        )
        raise AdminAuthRejected(_GENERIC_REJECTION)

    return event


def _get_user_by_sub(sub: str) -> dict[str, Any] | None:
    table_name = os.environ["USERS_TABLE_NAME"]
    region = os.environ.get("AWS_REGION", "us-east-1")
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)
    # `ConsistentRead=True`: a brand-new SSO user's row is written by
    # `mvp/sso_exchange.py` and then authenticated within the same
    # request, and `auth_method` can also be changed by an admin shortly
    # before a sign-in. An eventually-consistent read risks rejecting a
    # legitimate, just-written row (a reviewer, 2026-12-22, correctly
    # flagged this as the actual mechanism behind this module's own "this
    # should never fire on real traffic" claim -- that claim is only
    # true if the read is consistent).
    resp = table.get_item(Key={"user_id": sub, "sk": "PROFILE"}, ConsistentRead=True)
    return resp.get("Item")


def _get_ssm_parameter(name: str) -> str:
    """Fetch a Cognito app client id by SSM Parameter Store NAME, never by
    a CloudFormation `Ref`/`Fn::GetAtt` to the actual `UserPoolClient`
    resource.

    This is not a style preference: a direct Ref would create a real
    cycle in the synthesized CloudFormation template. This Lambda is
    wired as the user pool's `PreAuthentication` trigger
    (`iac/lib/cognito-stack.ts`), which makes the `AWS::Cognito::UserPool`
    resource depend on this Lambda's ARN (`LambdaConfig.PreAuthentication`).
    If this function's environment instead held the client ids as direct
    Refs to `MachineClient`/`Client`, this Lambda would depend on those
    `UserPoolClient` resources, which themselves depend on the User Pool
    -- closing the loop (UserPool -> Lambda -> Client -> UserPool) and
    making `cdk synth` fail outright (confirmed on real hardware,
    2026-12-22: `aws-cdk-lib/assertions` refused to build a `Template`
    from the stack at all, "cyclic dependency" error from
    `checkTemplateForCyclicDependencies`).

    The parameter NAME (e.g. `/stratoclave/cognito/machine-client-id`) is
    a plain string built from `prefix` alone at synth time -- no Ref to
    any resource -- so it carries no such dependency; only the IAM policy
    granting this Lambda `ssm:GetParameter` on that exact, name-derived
    ARN is needed, and that too is built from `prefix`/account/region
    pseudo-parameters, never a Ref to the `StringParameter` construct
    itself.

    Cached in `_SSM_PARAM_CACHE` for `_SSM_PARAM_CACHE_TTL_SECONDS` per
    warm execution environment. An earlier version of this function
    deliberately did NOT cache, reasoning that a rotated client id
    staying wrong for the life of a warm environment was a worse failure
    than one extra `ssm:GetParameter` call per sign-in -- a reviewer
    (Opus 5.6, 2026-12-22) correctly pointed out the opposite failure
    mode that reasoning missed: EVERY sign-in, including unauthenticated
    attempts with a wrong password, reaches this call, and SSM's default
    `GetParameter` throughput (40 TPS standard, shared per account and
    region) is low enough that ordinary login traffic -- not even an
    attack -- could exhaust it and then fail every sign-in closed. A short
    TTL keeps a rotated id's staleness window bounded in minutes, not for
    the life of a execution environment that can run for hours, while
    cutting steady-state SSM call volume by roughly this TTL's duration.
    """
    cached = _SSM_PARAM_CACHE.get(name)
    now = time.monotonic()
    if cached is not None and (now - cached[1]) < _SSM_PARAM_CACHE_TTL_SECONDS:
        return cached[0]
    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    resp = ssm.get_parameter(Name=name)
    value = resp["Parameter"]["Value"]
    _SSM_PARAM_CACHE[name] = (value, now)
    return value
