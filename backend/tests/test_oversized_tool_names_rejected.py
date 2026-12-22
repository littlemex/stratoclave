"""An invalid Bedrock Converse tool name is refused with a named 400, not a bare `api_error`.

Reproduction (reported against a live deployment, 2026-12-22): an opencode session
whose local `~/.config/opencode` MCP config declared a tool named
`enterprise-smartsheet-mcp_smartsheet___ListUserSites-ToBeDeprecated` (67 characters —
a real name an MCP client can produce by joining a server alias and a tool name, not a
crafted edge case) made Bedrock's Converse API answer `ValidationException: tool name
must be <= 64 characters`, and that string reached the user as-is, as a generic
`api_error`, naming neither which tool nor which limit.

Anthropic's own Messages API accepts up to 128 characters in the same character set
(`^[a-zA-Z0-9_-]{1,128}$`) — this route's 64-character ceiling is strictly narrower,
because it is Bedrock Converse's limit, not Anthropic's. A tool name between 65 and 128
characters is therefore valid Anthropic API input this Bedrock-backed route cannot
actually carry, and the user needs to be told THAT, not just told "something broke".

Bedrock Converse also restricts `toolSpec.name` to `[a-zA-Z0-9_-]+` — a SHORT name
containing a `.`, `/`, a space, or a non-ASCII character passes the length check but
would still trigger a raw, unlabeled Bedrock `ValidationException`; `_reject_invalid_tool_names`
catches both failure modes, and also checks `tool_use` blocks already present in
`messages` (conversation history), not just the current `tools` declaration array — a
resumed conversation can carry forward a name from an earlier turn for a tool that has
since been renamed or removed from the current `tools` list.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from mvp.anthropic import (
    AnthropicMessage,
    AnthropicMessagesRequest,
    _BEDROCK_TOOL_NAME_MAX_LEN,
    _build_bedrock_kwargs,
    _reject_invalid_tool_names,
)

REAL_WORLD_NAME = "enterprise-smartsheet-mcp_smartsheet___ListUserSites-ToBeDeprecated"


def test_oversized_mcp_tool_name_is_refused_by_name_with_the_limit():
    # The exact name from the real-machine reproduction.
    assert len(REAL_WORLD_NAME) == 67
    assert len(REAL_WORLD_NAME) > _BEDROCK_TOOL_NAME_MAX_LEN
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names(
            [{"name": REAL_WORLD_NAME, "description": "d", "input_schema": {"type": "object"}}]
        )
    assert exc.value.status_code == 400
    detail = exc.value.detail
    assert detail["type"] == "tool_name_too_long"
    assert detail["tools"] == [REAL_WORLD_NAME]
    assert detail["max_length"] == _BEDROCK_TOOL_NAME_MAX_LEN
    # The message has to name the actual tool and say this is Bedrock's limit,
    # not Anthropic's, or the user has no way to tell "shorten this" from
    # "the gateway is broken".
    assert REAL_WORLD_NAME in detail["message"]
    assert "128" in detail["message"]


def test_name_exactly_at_the_boundary_is_not_rejected():
    name = "x" * _BEDROCK_TOOL_NAME_MAX_LEN
    _reject_invalid_tool_names([{"name": name, "input_schema": {"type": "object"}}])


def test_name_one_over_the_boundary_is_rejected():
    name = "x" * (_BEDROCK_TOOL_NAME_MAX_LEN + 1)
    with pytest.raises(HTTPException):
        _reject_invalid_tool_names([{"name": name, "input_schema": {"type": "object"}}])


def test_multiple_oversized_tools_are_all_named():
    a = "a" * (_BEDROCK_TOOL_NAME_MAX_LEN + 1)
    b = "b" * (_BEDROCK_TOOL_NAME_MAX_LEN + 5)
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names(
            [
                {"name": a, "input_schema": {}},
                {"name": "short", "input_schema": {}},
                {"name": b, "input_schema": {}},
            ]
        )
    assert set(exc.value.detail["tools"]) == {a, b}


def test_normal_length_tools_pass_through_untouched():
    tools = [
        {"name": "Read", "description": "read a file", "input_schema": {"type": "object"}},
        {"name": "Bash", "description": "run a command", "input_schema": {"type": "object"}},
    ]
    _reject_invalid_tool_names(tools)


def test_malformed_entries_are_not_rejected():
    """Only a string `name` that is too long or has an invalid character is ever
    flagged — a missing or non-string `name` is some OTHER validation's problem,
    not this one's."""
    _reject_invalid_tool_names([{"description": "no name field"}, {"name": 12345}, "not-a-dict", None])


def test_short_name_with_an_invalid_character_is_rejected():
    # Under the 64-char cap, but Bedrock Converse's `toolSpec.name` pattern is
    # `[a-zA-Z0-9_-]+` — a `.` is not in that set, so this would still 400 at
    # Bedrock as a raw, unlabeled ValidationException without this check.
    name = "weather.get_forecast"
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names([{"name": name, "input_schema": {}}])
    assert exc.value.detail["type"] == "invalid_tool_name"
    assert exc.value.detail["tools"] == [name]


def test_short_name_with_a_space_is_rejected():
    name = "list user sites"
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names([{"name": name, "input_schema": {}}])
    assert exc.value.detail["type"] == "invalid_tool_name"


def test_a_trailing_newline_is_rejected():
    # Python's `re` `$` anchor matches just before a trailing newline, not
    # only true end-of-string — `.match()` with a `^...$` pattern would let
    # "short\n" through as if it had no trailing character at all.
    # `_reject_invalid_tool_names` must use `.fullmatch()` (round-2 review
    # minor finding) to actually reject it.
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names([{"name": "short\n", "input_schema": {}}])
    assert exc.value.detail["type"] == "invalid_tool_name"


def test_a_valid_name_with_underscores_and_hyphens_passes():
    _reject_invalid_tool_names([{"name": "enterprise-smartsheet-mcp_ListSites", "input_schema": {}}])


def test_a_stale_tool_use_name_in_conversation_history_is_caught():
    """A resumed conversation can carry a `tool_use` block from an earlier turn
    for a tool that has since been renamed or removed from the CURRENT `tools`
    list. The current request declares no oversized tool at all — the only
    oversized name is buried in message history — and must still be caught."""
    messages = [
        {"role": "user", "content": "do the thing"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": REAL_WORLD_NAME,
                    "input": {},
                }
            ],
        },
    ]
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names([{"name": "short", "input_schema": {}}], messages)
    assert exc.value.detail["tools"] == [REAL_WORLD_NAME]


def test_history_only_violation_advises_a_new_session_not_a_rename():
    # Renaming a tool in the client does nothing for a name already baked
    # into a PAST `tool_use` block — the message must say so, not repeat
    # generic "shorten/rename and retry" advice that only applies to a
    # name still in the current `tools` declaration.
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": REAL_WORLD_NAME, "input": {}}],
        }
    ]
    with pytest.raises(HTTPException) as exc:
        _reject_invalid_tool_names([{"name": "short", "input_schema": {}}], messages)
    assert "new session" in exc.value.detail["message"]
    assert "earlier conversation history" in exc.value.detail["message"]


def test_no_tools_declared_but_history_still_checked():
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": REAL_WORLD_NAME, "input": {}}],
        }
    ]
    with pytest.raises(HTTPException):
        _reject_invalid_tool_names([], messages)


def test_build_bedrock_kwargs_rejects_before_ever_building_tool_config():
    """Go through the real request-building path, not just the bare function —
    proves deleting the call site inside `_build_bedrock_kwargs` would fail a
    test, which calling `_reject_invalid_tool_names` directly never would."""
    body = AnthropicMessagesRequest(
        model="us.anthropic.claude-opus-5-6",
        messages=[AnthropicMessage(role="user", content="hi")],
        max_tokens=16,
        tools=[{"name": REAL_WORLD_NAME, "description": "d", "input_schema": {"type": "object"}}],
    )
    with pytest.raises(HTTPException) as exc:
        _build_bedrock_kwargs(body, "us.anthropic.claude-opus-5-6")
    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "tool_name_too_long"


def test_build_bedrock_kwargs_rejects_a_stale_history_name_even_with_no_current_tools():
    body = AnthropicMessagesRequest(
        model="us.anthropic.claude-opus-5-6",
        messages=[
            AnthropicMessage(role="user", content="do the thing"),
            AnthropicMessage(
                role="assistant",
                content=[{"type": "tool_use", "id": "t1", "name": REAL_WORLD_NAME, "input": {}}],
            ),
        ],
        max_tokens=16,
    )
    with pytest.raises(HTTPException):
        _build_bedrock_kwargs(body, "us.anthropic.claude-opus-5-6")
