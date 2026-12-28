"""An unmocked AWS call from a test is refused without touching the network."""
from __future__ import annotations

import os
import socket

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from tests.no_real_aws import allow_live


@pytest.fixture(autouse=True)
def _default_endpoints(monkeypatch):
    """A developer's `AWS_ENDPOINT_URL*` would point these clients elsewhere."""
    for name in [n for n in os.environ if n.startswith("AWS_ENDPOINT_URL")]:
        monkeypatch.delenv(name)


def test_an_unmocked_call_is_refused_locally():
    client = boto3.client(
        "dynamodb",
        region_name="us-east-1",
        config=Config(connect_timeout=1, retries={"total_max_attempts": 1}),
    )
    with pytest.raises(ClientError) as raised:
        client.list_tables()
    assert raised.value.response["Error"]["Code"] == "UnrecognizedClientException"


def test_opting_in_lifts_the_refusal_for_that_key_only():
    """A live check must not open AWS to every later test in the process."""
    allow_live("AKIALIVECHECK")
    client = boto3.client(
        "dynamodb",
        region_name="us-east-1",
        config=Config(connect_timeout=1, retries={"total_max_attempts": 1}),
    )
    with pytest.raises(ClientError) as raised:
        client.list_tables()
    assert raised.value.response["Error"]["Code"] == "UnrecognizedClientException"


def _client(service, region="us-east-1"):
    return boto3.client(
        service,
        region_name=region,
        config=Config(connect_timeout=1, retries={"total_max_attempts": 1}),
    )


@pytest.mark.parametrize(
    "service, call, kwargs",
    [
        ("sts", "get_caller_identity", {}),       # query: XML
        ("ec2", "describe_regions", {}),          # ec2: XML
        ("s3", "list_buckets", {}),               # rest-xml
        ("lambda", "list_functions", {}),         # rest-json
        ("bedrock-runtime", "converse", {"modelId": "m", "messages": []}),
    ],
)
def test_every_protocol_sees_a_client_error(service, call, kwargs):
    with pytest.raises(ClientError) as raised:
        getattr(_client(service), call)(**kwargs)
    assert raised.value.response["Error"]["Code"] == "UnrecognizedClientException"


def test_the_china_partition_is_refused_too():
    with pytest.raises(ClientError) as raised:
        _client("dynamodb", "cn-north-1").list_tables()
    assert raised.value.response["Error"]["Code"] == "UnrecognizedClientException"


@pytest.mark.parametrize(
    "host",
    ["sts.amazonaws.com", "s3.cn-north-1.amazonaws.com.cn", "bedrock-mantle.us-east-1.api.aws"],
)
def test_other_clients_cannot_resolve_an_aws_host(host):
    with pytest.raises(socket.gaierror, match="refused in tests"):
        socket.getaddrinfo(host, 443)
