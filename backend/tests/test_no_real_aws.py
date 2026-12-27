"""An unmocked AWS call from a test is refused without touching the network."""
from __future__ import annotations

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError


def test_an_unmocked_call_is_refused_locally():
    client = boto3.client(
        "dynamodb",
        region_name="us-east-1",
        config=Config(connect_timeout=1, retries={"total_max_attempts": 1}),
    )
    with pytest.raises(ClientError) as raised:
        client.list_tables()
    assert raised.value.response["Error"]["Code"] == "UnrecognizedClientException"
