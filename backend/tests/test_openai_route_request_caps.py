"""The OpenAI-shaped routes carried the same 500-item / 200,000-character caps as
`/v1/messages` (#416, #417), and refused long agent sessions the same way.
"""
from __future__ import annotations

import pytest

from mvp.chat_completions import ChatCompletionsRequest
from mvp.openai_responses import OpenAIResponsesRequest, _estimate_reservation_tokens


def _responses(input_) -> OpenAIResponsesRequest:
    return OpenAIResponsesRequest.model_validate(
        {"model": "m", "input": input_, "max_output_tokens": 16}
    )


def test_responses_accepts_a_long_history_with_large_text():
    items = [
        {"role": "user", "content": [{"type": "input_text", "text": "x" * 1_000}]}
        for _ in range(2_000)
    ]
    assert len(_responses(items).input) == 2_000
    _responses("y" * 500_000)


def test_responses_reservation_counts_tool_traffic_and_history():
    items = [
        {"type": "function_call", "call_id": "c", "name": "f", "arguments": "a" * 90_000},
        {"type": "function_call_output", "call_id": "c", "output": "o" * 90_000},
        {"role": "assistant", "content": [{"type": "output_text", "text": "t" * 90_000}]},
    ]
    assert _estimate_reservation_tokens(_responses(items)) >= 270_000 // 3


def test_chat_completions_accepts_a_long_history():
    body = ChatCompletionsRequest.model_validate(
        {"model": "m", "messages": [{"role": "user", "content": "x"}] * 2_000}
    )
    assert len(body.messages) == 2_000


def test_responses_reservation_counts_custom_tool_input_refusals_and_instructions():
    for item in (
        {"type": "custom_tool_call", "call_id": "c", "name": "p", "input": "i" * 90_000},
        {"role": "assistant", "content": [{"type": "refusal", "refusal": "r" * 90_000}]},
    ):
        assert _estimate_reservation_tokens(_responses([item])) >= 30_000
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "input": "x", "instructions": "s" * 90_000, "max_output_tokens": 16}
    )
    assert _estimate_reservation_tokens(body) >= 30_000


def test_deeply_nested_input_does_not_overflow_the_counter():
    nested: dict = {"text": "x" * 30_000}
    for _ in range(5_000):
        nested = {"content": nested}
    assert _estimate_reservation_tokens(_responses([nested])) >= 10_000


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "tool", "tool_call_id": "t", "content": [{"data": "x" * 90_000}]}],
        [{"role": "assistant", "content": None, "tool_calls": [
            {"id": "t", "type": "function",
             "function": {"name": "f", "arguments": {"data": "x" * 90_000}}}]}],
    ],
    ids=["tool-content-as-json", "object-arguments"],
)
def test_chat_reservation_counts_what_is_forwarded_as_json(messages):
    from mvp.chat_completions import ChatCompletionsRequest, _chat_input_chars

    body = ChatCompletionsRequest(model="m", messages=messages)
    assert _chat_input_chars(body) >= 90_000
