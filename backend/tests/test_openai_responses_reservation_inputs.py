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


_DATA = "data:image/png;base64," + "A" * 1_400_000


@pytest.mark.parametrize(
    "item",
    [
        {"type": "function_call_output", "call_id": "c",
         "output": [{"type": "input_image", "image_url": _DATA}]},
        {"type": "function_call_output", "call_id": "c",
         "output": [{"type": "input_file", "filename": "a.pdf", "file_data": _DATA}]},
        {"type": "computer_call_output", "call_id": "c",
         "output": {"type": "computer_screenshot", "image_url": _DATA}},
        {"type": "image_generation_call", "id": "i", "result": "A" * 1_400_000},
    ],
    ids=["input_image", "input_file", "screenshot", "generated-image"],
)
def test_binary_data_reserves_a_fixed_amount_not_its_length(item):
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, "input": [item] * 6}
    )
    # Six of them, about 1,600 tokens each.
    assert 9_000 <= _estimate_reservation_tokens(body) <= 12_000
