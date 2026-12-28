"""#417: a turn whose tool results add up past 200,000 characters is an ordinary
agent turn. The bound on it is the request body cap and the model's context
window, not a per-message character count in this gateway.
"""
from __future__ import annotations

import pytest

from mvp.anthropic import (
    AnthropicMessagesRequest,
    _build_bedrock_kwargs,
    _estimate_reservation_tokens,
)


def _request(content, **extra) -> AnthropicMessagesRequest:
    return AnthropicMessagesRequest.model_validate(
        {
            "model": "claude",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": content}],
            **extra,
        }
    )


def _tool_results(n: int, size: int) -> list[dict]:
    return [
        {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "r" * size}
        for i in range(n)
    ]


def test_parallel_tool_results_over_200k_reach_the_provider_payload_whole():
    body = _request(_tool_results(4, 70_000))
    kwargs = _build_bedrock_kwargs(body, model_id="m")
    sent = [
        c["text"]
        for block in kwargs["messages"][0]["content"]
        for c in block["toolResult"]["content"]
    ]
    assert sum(map(len, sent)) == 280_000


def test_large_string_content_and_system_are_accepted():
    body = _request("a" * 500_000, system="s" * 300_000)
    assert len(body.messages[0].content) == 500_000


def test_reservation_counts_tool_result_text():
    """A `tool_result` keeps its text one level down. Left uncounted, the turns
    this change admits would reserve next to nothing for their input."""
    as_string = _request(_tool_results(2, 90_000))
    as_blocks = _request(
        [
            {
                "type": "tool_result",
                "tool_use_id": "t",
                "content": [{"type": "text", "text": "r" * 180_000}],
            }
        ]
    )
    for body in (as_string, as_blocks):
        assert _estimate_reservation_tokens(body) >= 100 + 180_000 // 3


def test_reservation_counts_tool_use_input_and_thinking():
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude",
            "max_tokens": 100,
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "t" * 30_000, "signature": "s"},
                        {
                            "type": "tool_use",
                            "id": "t",
                            "name": "Write",
                            "input": {"path": "f", "content": "c" * 60_000},
                        },
                    ],
                }
            ],
        }
    )
    assert _estimate_reservation_tokens(body) >= 100 + 90_000 // 3


def test_reservation_does_not_count_image_bytes_as_text():
    body = _request(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "A" * 900_000},
            }
        ]
    )
    assert _estimate_reservation_tokens(body) < 10_000


def test_deeply_nested_tool_results_do_not_overflow_the_counter():
    """The converter forwards one level of `tool_result`; deeper ones are dropped."""
    nested: dict = {"type": "text", "text": "x" * 30_000}
    for _ in range(5_000):
        nested = {"type": "tool_result", "tool_use_id": "t", "content": [nested]}
    assert _estimate_reservation_tokens(_request([nested])) == 1024


def test_context_window_refusal_reads_as_prompt_too_long():
    """With no character cap in front, the provider's own refusal is what an
    oversized turn gets. Clients key their compact-and-retry on this wording."""
    from mvp._converse_types import bedrock_client_error_status_and_message

    status, message = bedrock_client_error_status_and_message(
        error_code="ValidationException",
        sanitized_message="An error occurred (ValidationException): Input is too long for requested model.",
        forwarded_fields=(),
    )
    assert status == 400
    assert message.startswith("prompt is too long")


@pytest.mark.parametrize(
    "content, system",
    [
        ([{"type": "document", "source": {"type": "text", "data": "d" * 90_000}}], None),
        ([{"type": "search_result", "content": [{"type": "text", "text": "s" * 90_000}]}], None),
        ([{"type": "tool_result", "tool_use_id": "t", "content": ["r" * 90_000]}], None),
        ("x", ["y" * 90_000]),
    ],
    ids=["document", "search_result", "string-in-tool_result", "string-in-system"],
)
def test_reservation_counts_everything_sent_as_text(content, system):
    body = _request(content, **({"system": system} if system else {}))
    assert _estimate_reservation_tokens(body) >= 100 + 90_000 // 3


def test_reservation_counts_an_unlisted_block_as_it_is_sent():
    """It is sent as `json.dumps(block)`, which escapes non-ASCII characters."""
    block = {"type": "document", "source": {"type": "text", "data": "あ" * 30_000}}
    body = _request([block])
    sent = _build_bedrock_kwargs(body, model_id="m")["messages"][0]["content"][0]["text"]
    assert _estimate_reservation_tokens(body) >= 100 + len(sent) // 3


@pytest.mark.parametrize(
    "block",
    [
        {"data": "x" * 90_000},
        {"type": None, "data": "x" * 90_000},
        {"text": "hi", "data": "x" * 90_000},
    ],
    ids=["no-type", "null-type", "no-type-with-text"],
)
def test_reservation_counts_a_block_without_a_type_as_it_is_sent(block):
    assert _estimate_reservation_tokens(_request([block])) >= 100 + 90_000 // 3


@pytest.mark.parametrize(
    "content, extra",
    [
        ("hi", {"system": [{"type": "document", "data": "d" * 90_000}]}),
        (
            [{"type": "tool_result", "tool_use_id": "t",
              "content": [{"type": "document", "data": "d" * 90_000}]}],
            {},
        ),
    ],
    ids=["system", "tool_result"],
)
def test_reservation_ignores_blocks_that_are_not_forwarded(content, extra):
    assert _estimate_reservation_tokens(_request(content, **extra)) == 1024


@pytest.mark.parametrize(
    "block",
    [
        {"type": "image", "source": {"type": "url", "url": "http://x"}},
        {"type": "redacted_thinking", "data": "!!"},
        {"type": "text", "text": "x" * 90_000},
    ],
    ids=["url-image", "bad-redacted", "text"],
)
def test_reservation_skips_messages_that_are_not_forwarded(block):
    body = AnthropicMessagesRequest(
        model="claude",
        max_tokens=100,
        messages=[{"role": "system", "content": [block]}, {"role": "user", "content": "hi"}],
    )
    assert _estimate_reservation_tokens(body) == 1024
