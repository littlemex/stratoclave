"""Everything forwarded as input text counts toward the reservation."""
from __future__ import annotations

import pytest

from mvp.openai_responses import (
    OpenAIResponsesRequest,
    _estimate_reservation_tokens,
)

_BIG = "x" * 90_000


@pytest.mark.parametrize(
    "fields",
    [
        {"input": [{"type": "function_call_output", "call_id": "c", "output": _BIG}]},
        {"input": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": _BIG}]},
        {"input": [{"role": "assistant", "content": [{"type": "output_text", "text": _BIG}]}]},
        {"input": "hi", "instructions": _BIG},
        {"input": "hi", "tools": [{"type": "function", "name": "f", "description": _BIG}]},
        {"input": [{"type": "computer_call", "call_id": "c", "action": {"text_to_type": _BIG}}]},
    ],
    ids=["tool-output", "tool-arguments", "output_text", "instructions", "tools", "other-keys"],
)
def test_reservation_counts_forwarded_text(fields):
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, **fields}
    )
    assert _estimate_reservation_tokens(body) >= 90_000 // 3
