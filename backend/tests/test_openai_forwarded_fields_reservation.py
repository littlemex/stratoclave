"""The OpenAI-compatible endpoint is sent the whole request, so model input
outside `input` and `messages` is reserved too."""
from __future__ import annotations

import pytest

from mvp.chat_completions import ChatCompletionsRequest, _chat_input_chars
from mvp.openai_responses import (
    OpenAIResponsesRequest,
    _estimate_reservation_tokens,
)

_BIG = "x" * 90_000
_SCHEMA = {"type": "object", "properties": {_BIG: {"type": "string"}}}


@pytest.mark.parametrize(
    "fields",
    [
        {"text": {"format": {"type": "json_schema", "name": "s", "schema": _SCHEMA}}},
        {"prompt": {"id": "p", "variables": {"doc": _BIG}}},
    ],
    ids=["text-format", "prompt-variables"],
)
def test_responses_fields_outside_input(fields):
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, "input": "hi", **fields}
    )
    assert _estimate_reservation_tokens(body) >= 30_000


@pytest.mark.parametrize(
    "fields",
    [
        {"response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": _SCHEMA}}},
        {"functions": [{"name": "f", "description": _BIG}]},
        {"prediction": {"type": "content", "content": _BIG}},
        {"messages": [{"role": "assistant", "refusal": _BIG}]},
        {"messages": [{"role": "assistant", "content": [{"type": "refusal", "refusal": _BIG}]}]},
        {"messages": [{"role": "assistant", "function_call": {"name": "f", "arguments": _BIG}}]},
    ],
    ids=["response_format", "functions", "prediction", "refusal", "refusal-part", "function_call"],
)
def test_chat_fields_reserved_when_the_whole_request_is_sent(fields):
    body = ChatCompletionsRequest.model_validate({"model": "m", "messages": [], **fields})
    assert _chat_input_chars(body, whole_request=True) >= 90_000
    # The Converse transport sends none of them.
    assert _chat_input_chars(body, whole_request=False) < 1_000


@pytest.mark.parametrize(
    "message",
    [
        {"role": "assistant", "tool_calls": [
            {"id": "c", "type": "custom", "custom": {"name": "f", "input": _BIG}}]},
        {"role": "user", "content": "a", "name": _BIG},
        {"role": "assistant", "reasoning_content": _BIG},
        {"role": "user", "content": [{"type": "file", "file": {"file_data": _BIG}}]},
    ],
    ids=["custom-tool-call", "name", "reasoning_content", "file-part"],
)
def test_other_message_fields_that_are_forwarded(message):
    body = ChatCompletionsRequest.model_validate({"model": "m", "messages": [message]})
    assert _chat_input_chars(body, whole_request=True) >= 90_000
    assert _chat_input_chars(body, whole_request=False) < 1_000
