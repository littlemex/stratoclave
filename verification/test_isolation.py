"""The models run on moto whatever endpoint the environment names."""
from __future__ import annotations


def test_no_configured_endpoint_reaches_the_client(dynamodb_mock):
    from dynamo.client import get_dynamodb_resource

    endpoint = get_dynamodb_resource().meta.client.meta.endpoint_url
    assert endpoint.endswith(".amazonaws.com"), endpoint
