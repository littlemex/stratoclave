"""Caller-controlled values must not cost unbounded CPU, be echoed back whole,
or be forwarded without being reserved."""
from __future__ import annotations

import time

import pytest
from fastapi import HTTPException

from core.error_handler import sanitize_exception_message
from mvp.anthropic import (
    AnthropicMessagesRequest,
    _build_bedrock_kwargs,
    _estimate_reservation_tokens,
    _reject_invalid_tool_names,
    _reject_server_side_tools,
)


def _request(content, **extra):
    return AnthropicMessagesRequest.model_validate(
        {"model": "m", "max_tokens": 100,
         "messages": [{"role": "user", "content": content}], **extra}
    )


def test_sanitizing_a_long_message_is_fast_and_bounded():
    started = time.monotonic()
    out = sanitize_exception_message("x " + "/a" * 500_000)
    assert time.monotonic() - started < 1.0
    assert len(out) <= 4_100


@pytest.mark.parametrize(
    "content, extra",
    [
        ([{"type": "text", "text": {"a": "b"}}], {}),
        ([{"type": "tool_result", "tool_use_id": "t",
           "content": [{"type": "text", "text": 5}]}], {}),
        ("hi", {"system": [{"type": "text", "text": ["a"]}]}),
    ],
    ids=["message", "tool_result", "system"],
)
def test_non_string_text_is_refused(content, extra):
    with pytest.raises(ValueError, match="text"):
        _build_bedrock_kwargs(_request(content, **extra), model_id="m")


def test_chat_non_string_text_is_refused():
    from mvp.chat_completions import ChatCompletionsRequest, _convert_chat_messages

    for role in ("user", "system"):
        body = ChatCompletionsRequest(
            model="m", messages=[{"role": role, "content": [{"type": "text", "text": {}}]}]
        )
        with pytest.raises(ValueError, match="text"):
            _convert_chat_messages(body.messages)


def test_cjk_text_reserves_about_a_token_a_character():
    assert _estimate_reservation_tokens(_request("鷺" * 30_000)) >= 30_000


def test_images_are_reserved():
    image = {"type": "image",
             "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}
    one = _estimate_reservation_tokens(_request([image] * 10))
    nested = _estimate_reservation_tokens(
        _request([{"type": "tool_result", "tool_use_id": "t", "content": [image] * 10}])
    )
    assert one >= 10_000 and nested >= 10_000


def test_refusals_do_not_echo_large_values():
    huge = "a" * 200_000
    with pytest.raises(ValueError) as image:
        _build_bedrock_kwargs(
            _request([{"type": "image", "source": {"type": huge}}]), model_id="m"
        )
    assert len(str(image.value)) < 1_000
    for check, tools in (
        (_reject_invalid_tool_names, [{"name": huge + str(i)} for i in range(50)]),
        (_reject_server_side_tools, [{"type": "web_search" + huge + str(i)} for i in range(50)]),
    ):
        with pytest.raises(HTTPException) as caught:
            check(tools)
        assert len(str(caught.value.detail)) < 5_000


def test_truncation_does_not_leave_part_of_a_secret():
    secret = "sk-" + "a1" * 30
    message = "y " * 1990 + "key: " + secret + " tail " * 100
    out = sanitize_exception_message(message)
    assert "a1a1" not in out and out.endswith("[truncated]")


def test_a_null_system_text_is_skipped_as_before():
    kwargs = _build_bedrock_kwargs(
        _request("hi", system=[{"type": "text", "text": None},
                               {"type": "text", "text": "be brief"}]),
        model_id="m",
    )
    assert kwargs["system"] == [{"text": "be brief"}]
