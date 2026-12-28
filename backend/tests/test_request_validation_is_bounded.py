"""A large body of bad items must be refused on the first one: building an error
for each costs far more memory than the body."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from mvp.anthropic import AnthropicMessagesRequest
from mvp.chat_completions import ChatCompletionsRequest

_MSG = [{"role": "user", "content": "hi"}]
_BAD = [0] * 50_000


@pytest.mark.parametrize(
    "model, fields",
    [
        (ChatCompletionsRequest, {"messages": _BAD}),
        (ChatCompletionsRequest, {"messages": _MSG, "stop": _BAD}),
        (ChatCompletionsRequest, {"messages": _MSG, "tools": _BAD}),
        (ChatCompletionsRequest, {"messages": [{"role": "a", "tool_calls": _BAD}]}),
        (AnthropicMessagesRequest, {"messages": _BAD}),
        (AnthropicMessagesRequest, {"messages": _MSG, "stop_sequences": _BAD}),
    ],
    ids=["chat-messages", "chat-stop", "chat-tools", "chat-tool_calls",
         "messages", "stop_sequences"],
)
def test_one_error_however_many_bad_items(model, fields):
    with pytest.raises(ValidationError) as caught:
        model.model_validate({"model": "m", "max_tokens": 1, **fields})
    assert len(caught.value.errors()) == 1
