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
        {"type": "computer_call_output", "call_id": "c",
         "output": {"type": "computer_screenshot", "image_url": _DATA}},
        {"type": "image_generation_call", "id": "i", "result": "A" * 1_400_000},
    ],
    ids=["input_image", "screenshot", "generated-image"],
)
def test_binary_data_reserves_a_fixed_amount_not_its_length(item):
    body = OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, "input": [item] * 6}
    )
    # Six of them, about 1,600 tokens each.
    assert 9_000 <= _estimate_reservation_tokens(body) <= 12_000


def _reserve(items):
    return _estimate_reservation_tokens(OpenAIResponsesRequest.model_validate(
        {"model": "m", "max_output_tokens": 100, "input": items}
    ))


def test_a_file_reserves_in_proportion_to_its_decoded_size():
    item = {"type": "function_call_output", "call_id": "c",
            "output": [{"type": "input_file", "filename": "a.txt", "file_data": _DATA}]}
    # 1.4 MB of base64 is about 1 MB of file.
    assert 300_000 <= _reserve([item]) <= 400_000


@pytest.mark.parametrize(
    "part",
    [
        {"type": "input_audio", "input_audio": {"data": "A" * 1_400_000, "format": "mp3"}},
        {"type": "input_audio", "data": "A" * 1_400_000, "format": "mp3"},
        {"type": "image", "url": _DATA},
        {"type": "image_url", "image_url": {"url": _DATA}},
    ],
    ids=["audio-nested", "audio-flat", "interpreter-image", "chat-image"],
)
def test_other_encoded_parts_are_not_counted_by_length(part):
    item = {"type": "function_call_output", "call_id": "c", "output": [part]}
    assert _reserve([item] * 6) <= 30_000


@pytest.mark.parametrize(
    "value",
    [
        {"type": "input_image", "image_url": "x"},
        {"role": "user", "content": {"type": "input_image", "image_url": "x"}},
        [{"role": "user", "content": [[{"type": "input_file", "file_data": "x"}]]}],
        [[{"type": "input_image", "image_url": "x"}]],
    ],
    ids=["dict-input", "dict-content", "nested-content", "nested-input"],
)
def test_the_image_and_file_refusal_holds_for_any_nesting(value):
    with pytest.raises(ValueError, match="not supported"):
        OpenAIResponsesRequest.model_validate({"model": "m", "input": value})
