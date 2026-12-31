"""The sanitizer for errors returned to callers removes addresses (#512)."""
from __future__ import annotations

import pytest

from core.error_handler import sanitize_exception_message


@pytest.mark.parametrize("address", [
    "https://bedrock-runtime.us-west-2.amazonaws.com/model/us.anthropic.claude-haiku/converse",
    "https://bedrock-runtime.us-west-2.amazonaws.com/model/arn%3Aaws%3Abedrock%3Aus-west-2%3A123456789012%3Aprofile%2Fa/converse",
    "http://internal.example:8000/v1/chat/completions?key=x",
])
def test_an_address_is_not_handed_on(address):
    said = sanitize_exception_message(f'Connection was closed before a response from endpoint URL: "{address}".')
    assert said == 'Connection was closed before a response from endpoint URL: "[URL]".'
    assert "123456789012" not in said


@pytest.mark.parametrize("said, host", [
    ("HTTPSConnectionPool(host='gpu.internal.example', port=443): Max retries exceeded", "gpu.internal"),
    ("SSL validation failed for bedrock-runtime.us-west-2.amazonaws.com [SSL: CERTIFICATE_VERIFY_FAILED]", "amazonaws"),
])
def test_a_host_named_without_a_scheme_is_not_handed_on(said, host):
    assert host not in sanitize_exception_message(said)


def test_a_bracket_after_an_address_stays():
    assert sanitize_exception_message("[see https://example.com/docs]") == "[see [URL]]"


def test_the_rest_of_a_message_stays():
    said = "max_tokens: 999999 > 4096, which is the maximum (see the model's limits)"
    assert sanitize_exception_message(said) == said
