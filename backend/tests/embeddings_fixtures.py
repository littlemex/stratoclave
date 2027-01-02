"""Shared support for the `/v1/embeddings` suites. Not collected by pytest.

The Bedrock client is a REAL botocore client whose HTTP send is answered locally
(`before-send`), so parameter validation and header serialisation are botocore's
own and nothing is mocked above the wire.
"""
from __future__ import annotations

import io
import json
import threading
from pathlib import Path

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ReadTimeoutError
from fastapi.testclient import TestClient

from tests.eligibility_fixtures import FakeUser, ensure_tenant_and_membership

TENANT = "emb-tenant"
USER = "emb-user"
MODEL = "titan-embed-text-v2"
BEDROCK_ID = "amazon.titan-embed-text-v2:0"
URL = "/v1/embeddings"


class _Raw(io.BytesIO):
    def stream(self, *args, **kwargs):
        yield self.read()


def ok(tokens=3, dims=1024, value=0.5):
    body = {"embedding": [value] * dims}
    if tokens is not None:
        body["inputTextTokenCount"] = tokens
    return (200, {}, json.dumps(body).encode())


def error(code, status, message="provider detail SECRET-PROVIDER-TEXT"):
    return (status, {"x-amzn-errortype": code}, json.dumps({"message": message}).encode())


THROTTLED = error("ThrottlingException", 429)
INVALID = error("ValidationException", 400)
SERVER_ERROR = error("InternalServerException", 500)
TIMEOUT = "timeout"


class Bedrock:
    """`answer(text, body) -> (status, headers, bytes) | TIMEOUT`."""

    def __init__(self):
        self.calls: list[dict] = []
        self.answer = lambda text, body: ok(tokens=len(text))
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def texts(self):
        return [c["body"]["inputText"] for c in self.calls]

    def send(self, request, **kwargs):
        body = json.loads(request.body)
        with self._lock:
            self.calls.append({"body": body, "url": request.url,
                               "headers": dict(request.headers)})
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            out = self.answer(body["inputText"], body)
        finally:
            with self._lock:
                self.active -= 1
        if out == TIMEOUT:
            raise ReadTimeoutError(endpoint_url=request.url)
        status, headers, payload = out
        return AWSResponse(request.url, status,
                           {"content-type": "application/json", **headers}, _Raw(payload))

    def client(self):
        client = boto3.session.Session().client(
            "bedrock-runtime", region_name="us-east-1",
            aws_access_key_id="testing", aws_secret_access_key="testing",
            config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))
        client.meta.events.register("before-send.bedrock-runtime.InvokeModel", self.send)
        return client


def build_env(monkeypatch, *, total_credit=10**12):
    import main
    import mvp.authz as authz
    import mvp.embeddings as emb
    from mvp.deps import get_current_user
    from mvp.pricing import reset_cache
    from mvp.routing.config import reset_for_test

    reset_cache()
    reset_for_test()
    ensure_tenant_and_membership(TENANT, USER, total_credit=total_credit)
    roles = json.loads((Path(__file__).parents[1] / "permissions.json").read_text())["roles"]
    monkeypatch.setattr(authz, "_get_permissions_for_role", lambda r: roles[r]["permissions"])

    bedrock = Bedrock()
    client = bedrock.client()
    monkeypatch.setattr(emb, "_client", lambda region: client)
    monkeypatch.setattr(emb, "_sleep", lambda s: None)

    state = {"user": FakeUser(user_id=USER, org_id=TENANT)}
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, lambda: state["user"])

    class Env:
        pass

    env = Env()
    env.bedrock = bedrock
    env.state = state
    env.client = TestClient(main.app, raise_server_exceptions=False)
    env.post = lambda input="hello", model=MODEL, headers=None, **kw: env.client.post(
        URL, headers=headers or {}, json={"model": model, "input": input, **kw})
    return env


@pytest.fixture
def env(dynamodb_mock, monkeypatch):
    yield build_env(monkeypatch)


def credit_used():
    from dynamo import UserTenantsRepository

    return int(UserTenantsRepository().get(USER, TENANT).get("credit_used", 0))


def usage_rows():
    from dynamo.client import get_dynamodb_resource

    return get_dynamodb_resource().Table("stratoclave-usage-logs").scan()["Items"]


def seed_pool(limit_microusd=10**9):
    from dynamo.tenant_budgets import TenantBudgetsRepository, current_period

    TenantBudgetsRepository().set_manual_limit(
        tenant_id=TENANT, period=current_period(), manual_limit_microusd=limit_microusd)


def pool():
    from dynamo.tenant_budgets import TenantBudgetsRepository, current_period

    row = TenantBudgetsRepository().get(TENANT, current_period(), consistent_read=True)
    return int(row["pool_reserved_microusd"]), int(row["pool_settled_microusd"])


def price(tokens):
    """What `tokens` input tokens cost at the shipped Titan row (ceil once)."""
    from mvp.pricing import baseline_rates

    rate = baseline_rates()["titan-embed-v2"].input_per_mtok_microusd
    return -(-tokens * rate // 1_000_000)
