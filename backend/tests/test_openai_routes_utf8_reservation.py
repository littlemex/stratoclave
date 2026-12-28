"""The OpenAI-shaped routes size a reservation in UTF-8 bytes, as /v1/messages
does: a CJK character is about a token, not a third of one."""
from __future__ import annotations

import pytest

from mvp.chat_completions import ChatCompletionsRequest, _chat_input_chars
from mvp.openai_responses import (
    OpenAIResponsesRequest,
    _estimate_reservation_tokens,
)

_CJK = "鷺" * 30_000


@pytest.mark.parametrize(
    "fields",
    [
        {"input": _CJK},
        {"input": [{"role": "user", "content": [{"type": "input_text", "text": _CJK}]}]},
        {"input": "hi", "instructions": _CJK},
        {"input": "hi", "tools": [{"type": "function", "name": "f", "description": _CJK}]},
    ],
    ids=["string", "content", "instructions", "tools"],
)
def test_responses_reserves_about_a_token_a_cjk_character(fields):
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, **fields}
    )
    assert _estimate_reservation_tokens(body) >= 30_000


def _call(name="f", arguments="{}"):
    return {"id": "c", "type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.mark.parametrize(
    "fields",
    [
        {"messages": [{"role": "user", "content": _CJK}]},
        {"messages": [{"role": "system", "content": [{"type": "text", "text": _CJK}]}]},
        {"messages": [{"role": "assistant", "tool_calls": [_call(arguments=_CJK)]}]},
        {"messages": [{"role": "assistant", "tool_calls": [_call(name="n" * 90_000)]}]},
        {"messages": [], "tools": [{"type": "function", "function": {"name": "f", "description": _CJK}}]},
    ],
    ids=["content", "parts", "arguments", "tool-name", "tools"],
)
def test_chat_counts_utf8_bytes(fields):
    body = ChatCompletionsRequest.model_validate({"model": "m", **fields})
    assert _chat_input_chars(body) >= 90_000


def test_a_function_that_is_not_an_object_does_not_break_the_count():
    """The converter refuses it afterwards with a 400; the count must reach it."""
    body = ChatCompletionsRequest.model_validate(
        {"model": "m", "messages": [{"role": "assistant",
                                     "tool_calls": [{"id": "c", "function": "x"}]}]})
    assert _chat_input_chars(body) >= 0
