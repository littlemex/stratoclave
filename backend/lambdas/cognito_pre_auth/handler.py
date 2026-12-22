"""Cognito PreAuthentication Lambda trigger (#345 item 3: Cognito hardening).

Deployed by `iac/lib/cognito-stack.ts` as a standalone zip asset (this
directory, as-is -- no package wrapper, no third-party dependencies
beyond boto3, which every Lambda Python runtime already bundles). Kept
deliberately small and dependency-free: PreAuthentication is invoked
SYNCHRONOUSLY and blocks every sign-in on its own response, so pulling
in this repository's full backend dependency tree here would add its
import time to every single login.

WHAT THIS CHECKS, AND WHY IT EXISTS AT ALL

The primary control closing the gap named in Issue #345 item 3 is the
app-client split itself (see `iac/lib/cognito-stack.ts`'s own comments
on `MachineClient`): the machine client carries a secret and allows
only the backend-IAM-gated `ADMIN_USER_PASSWORD_AUTH` flow, so a leaked
service-account password alone -- without the AWS IAM credentials to
call `cognito-idp:AdminInitiateAuth` -- cannot complete a sign-in
against it at all.

This trigger is the DEFENSE-IN-DEPTH BACKSTOP for a misconfiguration of
that split: a human account somehow pointed at the machine client, or a
service account somehow reachable through the human client's own
publicly-callable flows. It looks the signing-in user up by `sub` in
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
from typing import Any

import boto3


class AdminAuthRejected(Exception):
    """Raised to reject a sign-in attempt. Cognito's own contract for
    this trigger (see module docstring) is that any raised exception
    rejects the sign-in -- the exception's message becomes the error
    Cognito returns to the caller, so it must not leak the DynamoDB
    item contents or any other internal detail."""


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    client_id = event.get("callerContext", {}).get("clientId")
    user_attributes = event.get("request", {}).get("userAttributes", {}) or {}
    sub = user_attributes.get("sub")

    if not sub:
        raise AdminAuthRejected(
            "Cannot verify this sign-in's account kind: no sub in the request."
        )

    item = _get_user_by_sub(sub)
    if item is None:
        raise AdminAuthRejected(
            "Cannot verify this sign-in's account kind: no matching user record."
        )

    # `dynamo/users.py::put_user` backfills a missing `auth_method` to
    # `"cognito"` for every row it writes going forward; a row written
    # before that backfill existed could still lack the attribute
    # entirely, so an absent value is read the same way that repository
    # itself already treats it -- as `"cognito"` (human) -- rather than
    # as a third, unchecked category.
    auth_method = item.get("auth_method") or "cognito"
    machine_client_id = _get_ssm_parameter(os.environ["MACHINE_CLIENT_ID_PARAM"])
    human_client_id = _get_ssm_parameter(os.environ["HUMAN_CLIENT_ID_PARAM"])

    if auth_method == "sso":
        if client_id != machine_client_id:
            raise AdminAuthRejected(
                "Service-account sign-in attempted through the wrong app client."
            )
    else:
        if client_id != human_client_id:
            raise AdminAuthRejected(
                "Human-account sign-in attempted through the wrong app client."
            )

    return event


def _get_user_by_sub(sub: str) -> dict[str, Any] | None:
    table_name = os.environ["USERS_TABLE_NAME"]
    region = os.environ.get("AWS_REGION", "us-east-1")
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)
    resp = table.get_item(Key={"user_id": sub, "sk": "PROFILE"})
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
    itself. Deliberately not cached across invocations: this trigger runs
    once per sign-in, caching a rotated client id for the life of a warm
    execution environment is a stronger failure mode than one extra,
    cheap `ssm:GetParameter` call per login.
    """
    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    resp = ssm.get_parameter(Name=name)
    return resp["Parameter"]["Value"]
