"""A non-streaming /v1/messages whose upstream call fails at the transport answers 502, not a bare 500 (#510)."""
from __future__ import annotations

import pytest
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

from tests.test_anthropic_messages_usage_absence import MODEL, api_client  # noqa: F401 (fixture)


@pytest.mark.parametrize("error", [ConnectionClosedError, ReadTimeoutError, EndpointConnectionError])
def test_a_transport_failure_is_a_502_with_a_body(api_client, error):  # noqa: F811
    client, mock_bedrock = api_client
    mock_bedrock.return_value.converse.side_effect = error(endpoint_url="https://upstream.invalid/model/x/converse")

    resp = client.post("/v1/messages", json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}],
                                             "max_tokens": 50})

    assert resp.status_code == 502
    assert resp.json()["detail"]["type"] == "api_error"
    assert "upstream.invalid" not in resp.text      # the upstream address is not handed to the caller
