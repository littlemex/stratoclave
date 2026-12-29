"""The size bounds on the three inference routes.

/v1/messages has the Anthropic API's own message limit and no per-message
character cap, the OpenAI-shaped routes take the same counts and sizes (#421),
and all three share one body cap.
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

import main
from mvp.anthropic import AnthropicMessagesRequest
from mvp.chat_completions import ChatCompletionsRequest
from mvp.openai_responses import OpenAIResponsesRequest

ANTHROPIC_MESSAGE_LIMIT = 100_000


def _turns(n, size=1):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * size}
            for i in range(n)]


def _messages(turns):
    return AnthropicMessagesRequest(model="m", max_tokens=1, messages=turns)


@settings(max_examples=25, deadline=None, derandomize=True)
@given(n=st.one_of(st.integers(1, 3000), st.integers(499, 502)))
def test_messages_takes_any_count_up_to_the_limit(n):
    assert len(_messages(_turns(n)).messages) == n


@pytest.mark.parametrize("n, ok", [
    (ANTHROPIC_MESSAGE_LIMIT, True), (ANTHROPIC_MESSAGE_LIMIT + 1, False)])
def test_messages_count_boundary(n, ok):
    if ok:
        _messages(_turns(n))
    else:
        with pytest.raises(ValidationError):
            _messages(_turns(n))


@settings(max_examples=10, deadline=None, derandomize=True)
@given(size=st.integers(199_999, 3_000_000), count=st.integers(1, 3))
def test_messages_has_no_per_message_size_cap(size, count):
    _messages(_turns(count, size))


def test_every_inference_route_has_the_same_body_cap():
    assert main._INFERENCE_PATHS == {
        "/v1/messages", "/v1/chat/completions", "/openai/v1/responses"}
    assert main.MAX_INFERENCE_BODY_BYTES >= 10 * 1024 * 1024


def _chat(n, size=1):
    return ChatCompletionsRequest(model="m", messages=_turns(n, size))


def _responses(input_):
    return OpenAIResponsesRequest(model="m", input=input_)


@settings(max_examples=15, deadline=None, derandomize=True)
@given(n=st.one_of(st.integers(1, 3000), st.integers(499, 502)))
def test_the_openai_routes_take_the_counts_messages_takes(n):
    assert len(_chat(n).messages) == n
    assert len(_responses(_turns(n)).input) == n


@settings(max_examples=10, deadline=None, derandomize=True)
@given(size=st.integers(199_999, 3_000_000))
def test_the_openai_routes_take_the_sizes_messages_takes(size):
    _chat(1, size)
    _responses("x" * size)


def test_the_openai_routes_stop_at_the_same_count():
    turns = _turns(ANTHROPIC_MESSAGE_LIMIT + 1)
    with pytest.raises(ValidationError):
        ChatCompletionsRequest(model="m", messages=turns)
    with pytest.raises(ValidationError):
        _responses(turns)
