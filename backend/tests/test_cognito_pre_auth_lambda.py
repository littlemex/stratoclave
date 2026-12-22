"""#345 item 3 (Cognito hardening): PreAuthentication Lambda trigger.

Real event shape confirmed against AWS's own documentation and worked
example, 2026-12-22:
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

This trigger is the defense-in-depth backstop named in Issue #345 item 3
("reject a sign-in attempt that does not match the expected shape for a
service account"). The primary control is the machine app client itself
(a secret, and an `ExplicitAuthFlows` list that excludes every
publicly-callable flow -- see `iac/test/cognito-stack.test.ts` COG-07/08).
This Lambda is what stops a MISCONFIGURATION of that control (a human
account accidentally pointed at the machine client, or vice versa) from
silently working: it looks the signing-in user up by `sub` in the Users
table (the same table `dynamo/users.py` already stamps with
`auth_method: "cognito" | "sso"`) and refuses any client/account-kind
combination that does not match.

Fails CLOSED: a `sub` missing from the event, or a `sub` with no
matching DynamoDB row, is rejected -- never treated as "unknown, so
allow". Every legitimate user already has a DynamoDB row before their
first Cognito authentication (both `bootstrap/seed.py` and
`mvp/sso_exchange.py` write/update the row before ever calling
`admin_initiate_auth`), so this should never fire on real traffic.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import boto3
import pytest


_HANDLER_PATH = (
    Path(__file__).resolve().parent.parent
    / "lambdas"
    / "cognito_pre_auth"
    / "handler.py"
)


def _load_handler_module():
    """Loads `handler.py` the same way the Lambda runtime does: as a
    bare top-level module, not a dotted package import. The deployed
    zip (`lib/cognito-stack.ts`'s `lambda.Code.fromAsset`) has this file
    at its root with no `__init__.py` siblings, so the test must exercise
    the exact same single-file shape rather than a convenience package
    path that would not catch an import mistake only visible inside the
    real zip.
    """
    spec = importlib.util.spec_from_file_location(
        "cognito_pre_auth_handler_under_test", _HANDLER_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MACHINE_CLIENT_ID = "machine-client-id-abc123"
HUMAN_CLIENT_ID = "human-client-id-xyz789"
USERS_TABLE_NAME = "stratoclave-users"
MACHINE_CLIENT_ID_PARAM = "/stratoclave/cognito/machine-client-id"
HUMAN_CLIENT_ID_PARAM = "/stratoclave/cognito/client-id"


@pytest.fixture
def pre_auth_env(dynamodb_mock, monkeypatch):
    """Creates the Users table (same schema as
    `tests/test_bootstrap_seed.py`'s `seed_env` fixture) and the two SSM
    parameters the handler reads the client ids from.

    `dynamodb_mock` starts `moto.mock_aws()`, which intercepts every
    boto3 service, not only DynamoDB -- so the handler's own
    `boto3.client("ssm")` call lands on this same mock without any
    separate SSM fixture. The handler deliberately reads these ids by
    SSM parameter NAME rather than a plain env var holding the id value
    itself -- see `backend/lambdas/cognito_pre_auth/handler.py`'s
    `_get_ssm_parameter` docstring for why a CloudFormation `Ref` to
    either `UserPoolClient` would have made `iac/lib/cognito-stack.ts`
    fail to synth with a cyclic-dependency error (confirmed on real
    hardware, 2026-12-22).
    """
    dynamodb_mock.create_table(
        TableName=USERS_TABLE_NAME,
        KeySchema=[
            {"AttributeName": "user_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "user_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    monkeypatch.setenv("MACHINE_CLIENT_ID_PARAM", MACHINE_CLIENT_ID_PARAM)
    monkeypatch.setenv("HUMAN_CLIENT_ID_PARAM", HUMAN_CLIENT_ID_PARAM)
    monkeypatch.setenv("USERS_TABLE_NAME", USERS_TABLE_NAME)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    ssm = boto3.client("ssm", region_name="us-east-1")
    ssm.put_parameter(Name=MACHINE_CLIENT_ID_PARAM, Value=MACHINE_CLIENT_ID, Type="String")
    ssm.put_parameter(Name=HUMAN_CLIENT_ID_PARAM, Value=HUMAN_CLIENT_ID, Type="String")
    return boto3.resource("dynamodb", region_name="us-east-1").Table(USERS_TABLE_NAME)


def _put_user(table, *, sub: str, auth_method: str) -> None:
    table.put_item(
        Item={
            "user_id": sub,
            "sk": "PROFILE",
            "email": f"{sub}@example.com",
            "auth_method": auth_method,
        }
    )


def _event(*, client_id: str, sub: str | None) -> dict:
    user_attributes: dict = {"email": "whoever@example.com"}
    if sub is not None:
        user_attributes["sub"] = sub
    return {
        "callerContext": {"clientId": client_id},
        "request": {"userAttributes": user_attributes, "userNotFound": False},
        "response": {},
    }


def test_sso_service_account_through_the_machine_client_is_allowed(pre_auth_env):
    _put_user(pre_auth_env, sub="sso-user-1", auth_method="sso")
    handler = _load_handler_module()
    event = _event(client_id=MACHINE_CLIENT_ID, sub="sso-user-1")
    result = handler.lambda_handler(event, None)
    # AWS's own contract: a trigger that allows the sign-in returns the
    # same event object back to Cognito, unchanged.
    assert result == event


def test_human_account_through_the_human_client_is_allowed(pre_auth_env):
    _put_user(pre_auth_env, sub="human-user-1", auth_method="cognito")
    handler = _load_handler_module()
    event = _event(client_id=HUMAN_CLIENT_ID, sub="human-user-1")
    result = handler.lambda_handler(event, None)
    assert result == event


def test_sso_service_account_through_the_human_client_is_rejected(pre_auth_env):
    """The cross-wiring this trigger exists to catch: a service account
    somehow being reachable via the client whose public flows
    (ALLOW_USER_SRP_AUTH / ALLOW_USER_PASSWORD_AUTH) need no AWS
    credentials at all."""
    _put_user(pre_auth_env, sub="sso-user-2", auth_method="sso")
    handler = _load_handler_module()
    event = _event(client_id=HUMAN_CLIENT_ID, sub="sso-user-2")
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(event, None)
    # Generic by construction (Opus 5.6 review, 2026-12-22): every
    # rejection reason must produce the SAME caller-visible message, or
    # the message text itself becomes an account-existence/kind oracle.
    assert str(exc_info.value) == handler._GENERIC_REJECTION


def test_human_account_through_the_machine_client_is_rejected(pre_auth_env):
    """The reverse cross-wiring: a human's leaked password being replayed
    against the confidential machine client. (`SECRET_HASH` already
    makes this impossible from outside the backend; this is the
    Lambda-level backstop for the case where that secret is misused or
    the account itself was mis-provisioned.)"""
    _put_user(pre_auth_env, sub="human-user-2", auth_method="cognito")
    handler = _load_handler_module()
    event = _event(client_id=MACHINE_CLIENT_ID, sub="human-user-2")
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(event, None)
    # Generic by construction (Opus 5.6 review, 2026-12-22): every
    # rejection reason must produce the SAME caller-visible message, or
    # the message text itself becomes an account-existence/kind oracle.
    assert str(exc_info.value) == handler._GENERIC_REJECTION


def test_missing_sub_in_the_event_is_rejected_not_allowed(pre_auth_env):
    """Fail closed: an event this trigger cannot classify must never be
    treated as implicitly allowed."""
    handler = _load_handler_module()
    event = _event(client_id=HUMAN_CLIENT_ID, sub=None)
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(event, None)
    # Generic by construction (Opus 5.6 review, 2026-12-22): every
    # rejection reason must produce the SAME caller-visible message, or
    # the message text itself becomes an account-existence/kind oracle.
    assert str(exc_info.value) == handler._GENERIC_REJECTION


def test_sub_with_no_matching_dynamodb_row_is_rejected_not_allowed(pre_auth_env):
    """Fail closed: a `sub` that does not resolve to any Users-table row
    (should not happen for real traffic -- both account-creation paths
    write this row before the first Cognito authentication) must not be
    treated as implicitly allowed either."""
    handler = _load_handler_module()
    event = _event(client_id=HUMAN_CLIENT_ID, sub="no-such-user")
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(event, None)
    # Generic by construction (Opus 5.6 review, 2026-12-22): every
    # rejection reason must produce the SAME caller-visible message, or
    # the message text itself becomes an account-existence/kind oracle.
    assert str(exc_info.value) == handler._GENERIC_REJECTION


def test_a_user_with_no_auth_method_attribute_at_all_is_treated_as_human(pre_auth_env):
    """`dynamo/users.py::put_user` backfills a missing `auth_method` to
    `"cognito"` for every row it writes going forward, but a row written
    before that backfill existed could still lack the attribute. Treating
    an absent attribute as `"cognito"` (human), matching that repository's
    own backfill default, is the one reading consistent with how every
    other part of this codebase already treats a missing value -- NOT a
    wildcard that is allowed through either client."""
    pre_auth_env.put_item(
        Item={"user_id": "legacy-user-1", "sk": "PROFILE", "email": "legacy@example.com"}
    )
    handler = _load_handler_module()
    allowed_event = _event(client_id=HUMAN_CLIENT_ID, sub="legacy-user-1")
    assert handler.lambda_handler(allowed_event, None) == allowed_event

    rejected_event = _event(client_id=MACHINE_CLIENT_ID, sub="legacy-user-1")
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(rejected_event, None)
    assert str(exc_info.value) == handler._GENERIC_REJECTION


def test_a_sign_in_cognito_reports_as_user_not_found_is_passed_through_not_rejected(
    pre_auth_env,
):
    """Cognito invokes this trigger even for a username it cannot find,
    setting `userNotFound: true` so a timing/response difference can't
    leak existence either. There is no user row to classify in that
    case, so this trigger must return the event unchanged and let
    Cognito's own `preventUserExistenceErrors` produce its normal,
    generic failure -- rejecting here on top of that would itself be a
    second, distinguishable signal (flagged in review, 2026-12-22)."""
    handler = _load_handler_module()
    event = {
        "callerContext": {"clientId": HUMAN_CLIENT_ID},
        "request": {
            "userAttributes": {"email": "whoever@example.com"},
            "userNotFound": True,
        },
        "response": {},
    }
    assert handler.lambda_handler(event, None) == event


def test_an_unrecognized_auth_method_value_is_rejected_not_treated_as_human(pre_auth_env):
    """Only `"sso"` and `"cognito"` (or missing, which backfills to
    `"cognito"`) are known values. A typo'd or corrupted value must not
    silently fall into the permissive human branch (flagged in review,
    2026-12-22 -- the previous `if ... == "sso": ... else: ...` shape
    treated literally everything else as human)."""
    pre_auth_env.put_item(
        Item={
            "user_id": "weird-user-1",
            "sk": "PROFILE",
            "email": "weird@example.com",
            "auth_method": "SSO",  # wrong case -- not the exact string "sso"
        }
    )
    handler = _load_handler_module()
    event = _event(client_id=HUMAN_CLIENT_ID, sub="weird-user-1")
    with pytest.raises(handler.AdminAuthRejected) as exc_info:
        handler.lambda_handler(event, None)
    assert str(exc_info.value) == handler._GENERIC_REJECTION
