"""Red tests pinning the root-cause bugs in _convert_content_blocks and
_build_bedrock_kwargs (mvp/anthropic.py).

Each test documents a specific translation contract that the current code
violates. All tests should FAIL until the bugs are fixed.

Bugs tested:
  1. Image blocks are silently dropped (BUG-IMG)
  2. tool_use blocks are JSON-stringified instead of translated to toolUse (BUG-TOOL-USE)
  3. tool_result blocks are JSON-stringified instead of translated to toolResult (BUG-TOOL-RESULT)
  4. _build_bedrock_kwargs never forwards tools/tool_choice as toolConfig (BUG-TOOL-CONFIG)
  5. thinking blocks are JSON-stringified instead of translated to reasoningContent (BUG-THINKING)
  6. cache_control on a content block does not append a cachePoint entry (BUG-CACHE)
  7. cache_control on a `system` text block does not append a cachePoint entry
     (BUG-CACHE-SYSTEM)
  8. cache_control on a tool definition does not append a cachePoint entry into
     `toolConfig.tools` (BUG-CACHE-TOOLS)
  9. a top-level `cache_control` field (Anthropic's "Automatic caching") is
     accepted by `extra="allow"` and never forwarded to Bedrock at all
     (BUG-CACHE-AUTOMATIC)
"""
from __future__ import annotations

import base64

import pytest

from mvp.anthropic import (
    AnthropicMessagesRequest,
    _build_bedrock_kwargs,
    _convert_content_blocks,
    _convert_system,
)


# ---------------------------------------------------------------------------
# BUG-IMG: image blocks are silently dropped
# ---------------------------------------------------------------------------

def test_image_block_is_translated_not_dropped():
    """An Anthropic base64 image block must produce a Bedrock image dict.

    Current code hits `continue` at the image branch and silently omits
    the block, so the output is shorter than expected.
    """
    raw_png = b"\x89PNG\r\n"
    b64_data = base64.b64encode(raw_png).decode("ascii")

    content = [
        {"type": "text", "text": "describe this image"},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": b64_data,
            },
        },
    ]

    result = _convert_content_blocks(content)

    # Must have exactly two entries: one text, one image
    assert len(result) == 2, (
        f"Expected 2 blocks (text + image), got {len(result)}: {result}"
    )

    text_blocks = [b for b in result if "text" in b]
    image_blocks = [b for b in result if "image" in b]

    assert len(text_blocks) == 1, f"Expected 1 text block, got: {text_blocks}"
    assert len(image_blocks) == 1, f"Expected 1 image block, got: {image_blocks}"

    img = image_blocks[0]["image"]
    assert img["format"] == "png", f"Expected format 'png', got: {img.get('format')}"
    assert img["source"]["bytes"] == raw_png, (
        "Decoded bytes must match original PNG bytes"
    )


# ---------------------------------------------------------------------------
# BUG-TOOL-USE: tool_use blocks are JSON-stringified instead of using toolUse
# ---------------------------------------------------------------------------

def test_tool_use_block_produces_tool_use_shape():
    """An Anthropic tool_use block must translate to Bedrock toolUse shape.

    Current code falls into the `else` branch and emits
    {"text": json.dumps(block)}, losing all structure.
    """
    content = [
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "get_weather",
            "input": {"city": "Tokyo"},
        }
    ]

    result = _convert_content_blocks(content)

    assert len(result) == 1, f"Expected 1 block, got {len(result)}: {result}"

    block = result[0]
    assert "toolUse" in block, (
        f"Expected 'toolUse' key in block, got keys: {list(block.keys())}"
    )
    assert "text" not in block, (
        "Block must NOT be text-stringified — got raw text instead of toolUse"
    )

    tool_use = block["toolUse"]
    assert tool_use["toolUseId"] == "toolu_1"
    assert tool_use["name"] == "get_weather"
    assert tool_use["input"] == {"city": "Tokyo"}


# ---------------------------------------------------------------------------
# BUG-TOOL-RESULT: tool_result blocks are JSON-stringified instead of toolResult
# ---------------------------------------------------------------------------

def test_tool_result_block_produces_tool_result_shape():
    """An Anthropic tool_result block must translate to Bedrock toolResult shape.

    Current code falls into the `else` branch and emits
    {"text": json.dumps(block)}.
    """
    content = [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [{"type": "text", "text": "sunny"}],
        }
    ]

    result = _convert_content_blocks(content)

    assert len(result) == 1, f"Expected 1 block, got {len(result)}: {result}"

    block = result[0]
    assert "toolResult" in block, (
        f"Expected 'toolResult' key in block, got keys: {list(block.keys())}"
    )
    assert "text" not in block, (
        "Block must NOT be text-stringified — got raw text instead of toolResult"
    )

    tool_result = block["toolResult"]
    assert tool_result["toolUseId"] == "toolu_1"
    assert tool_result["content"] == [{"text": "sunny"}]


# ---------------------------------------------------------------------------
# BUG-TOOL-CONFIG: _build_bedrock_kwargs does not forward tools/tool_choice
# ---------------------------------------------------------------------------

def test_build_bedrock_kwargs_forwards_tools_as_tool_config():
    """When the request body includes tools, kwargs must contain toolConfig.

    Current _build_bedrock_kwargs reads only the known fields and ignores
    `tools` / `tool_choice` entirely, so toolConfig is never set.
    """
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "What is the weather in Tokyo?"}],
            "max_tokens": 1024,
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get the current weather for a city",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"],
                    },
                }
            ],
            "tool_choice": {"type": "auto"},
        }
    )

    # Use a dummy model_id that won't trigger any real Bedrock calls
    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    assert "toolConfig" in kwargs, (
        f"Expected 'toolConfig' in kwargs but got keys: {list(kwargs.keys())}"
    )

    tool_config = kwargs["toolConfig"]
    assert "tools" in tool_config, (
        f"Expected 'tools' inside toolConfig, got: {tool_config}"
    )

    tools_list = tool_config["tools"]
    assert len(tools_list) == 1, f"Expected 1 tool, got {len(tools_list)}"

    tool_spec = tools_list[0].get("toolSpec", {})
    assert tool_spec.get("name") == "get_weather"


# ---------------------------------------------------------------------------
# BUG-THINKING: thinking blocks are JSON-stringified instead of reasoningContent
# ---------------------------------------------------------------------------

def test_thinking_block_produces_reasoning_content_shape():
    """An Anthropic thinking block must translate to Bedrock reasoningContent.

    Current code falls into the `else` branch and emits
    {"text": json.dumps(block)}, losing the structured reasoning.
    """
    content = [
        {
            "type": "thinking",
            "thinking": "Let me reason through this step by step...",
            "signature": "sig_abc123",
        }
    ]

    result = _convert_content_blocks(content)

    assert len(result) == 1, f"Expected 1 block, got {len(result)}: {result}"

    block = result[0]
    assert "reasoningContent" in block, (
        f"Expected 'reasoningContent' key in block, got keys: {list(block.keys())}"
    )
    assert "text" not in block, (
        "Block must NOT be text-stringified — got raw text instead of reasoningContent"
    )

    reasoning = block["reasoningContent"]
    assert "reasoningText" in reasoning, (
        f"Expected 'reasoningText' inside reasoningContent, got: {reasoning}"
    )
    reasoning_text = reasoning["reasoningText"]
    assert reasoning_text["text"] == "Let me reason through this step by step..."
    assert reasoning_text["signature"] == "sig_abc123"


# ---------------------------------------------------------------------------
# BUG-CACHE: cache_control on a content block does not append a cachePoint
# ---------------------------------------------------------------------------

def test_cache_control_appends_cache_point_block():
    """A text block with cache_control must be followed by a cachePoint entry.

    Current code completely ignores cache_control, so no cachePoint is
    appended and prompt caching is silently disabled.
    """
    content = [
        {
            "type": "text",
            "text": "You are a helpful assistant.",
            "cache_control": {"type": "ephemeral"},
        },
        {
            "type": "text",
            "text": "Now answer my question.",
        },
    ]

    result = _convert_content_blocks(content)

    # We expect at least 3 entries: text, cachePoint, text
    assert len(result) >= 3, (
        f"Expected at least 3 blocks (text + cachePoint + text), got {len(result)}: {result}"
    )

    # The cachePoint must appear right after the first text block (index 1)
    cache_point_blocks = [b for b in result if "cachePoint" in b]
    assert len(cache_point_blocks) >= 1, (
        f"Expected at least one cachePoint block, got none. Result: {result}"
    )

    # Verify position: cachePoint immediately follows the first text block
    first_text_idx = next(i for i, b in enumerate(result) if "text" in b)
    cache_point_idx = next(i for i, b in enumerate(result) if "cachePoint" in b)
    assert cache_point_idx == first_text_idx + 1, (
        f"cachePoint (idx {cache_point_idx}) must immediately follow the "
        f"first text block (idx {first_text_idx})"
    )

    # Verify the cachePoint shape
    cache_point = cache_point_blocks[0]["cachePoint"]
    assert cache_point.get("type") == "default", (
        f"Expected cachePoint type 'default', got: {cache_point}"
    )


# ---------------------------------------------------------------------------
# BUG-CACHE-SYSTEM: cache_control on a `system` block does not append a
# cachePoint entry
# ---------------------------------------------------------------------------

def test_system_cache_control_appends_cache_point_block():
    """A `system` text block with cache_control must be followed by a
    cachePoint entry, exactly like `_convert_content_blocks` already does for
    `messages`.

    This is the dominant real-world case: Claude Code's system prompt is the
    largest, most stable block in a request, so it is where the primary
    cache breakpoint normally sits. The previous `_convert_system` merged
    every block into one string and never looked at `cache_control` at all,
    so no cachePoint was ever appended and the system prompt was never
    cached — confirmed against real Bedrock traffic through this route:
    `cache_creation_input_tokens` stayed 0 on both an initial and a repeat
    call with an otherwise-identical, well-above-the-minimum-token system
    block.
    """
    system = [
        {
            "type": "text",
            "text": "You are a helpful assistant.",
            "cache_control": {"type": "ephemeral"},
        },
    ]

    result = _convert_system(system)

    # Exact equality, not `>= 1`: this also catches a regression that emits
    # a DUPLICATE cachePoint (Bedrock allows at most 4 across tools+system+
    # messages combined, so an accidental extra one eats a caller's own
    # budget) or drops the original text while adding the cachePoint.
    assert result == [
        {"text": "You are a helpful assistant."},
        {"cachePoint": {"type": "default"}},
    ], result


def test_system_without_cache_control_has_no_cache_point():
    """A plain system prompt (no cache_control anywhere) must not grow a
    cachePoint entry it never asked for."""
    system = [{"type": "text", "text": "You are a helpful assistant."}]

    result = _convert_system(system)

    assert result == [{"text": "You are a helpful assistant."}]


def test_system_cache_control_on_a_non_last_block_of_several():
    """Multiple system blocks, with cache_control on an EARLIER one (not the
    last): the cachePoint must sit right after the block it marks, and the
    later, unmarked block must survive untouched after it — Claude Code can
    place a breakpoint after a stable prefix (e.g. a large project-instructions
    file it reads at the start of every session) while leaving a
    smaller, more volatile block after it uncached.
    """
    system = [
        {"type": "text", "text": "stable prefix", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "volatile suffix"},
    ]

    result = _convert_system(system)

    assert result == [
        {"text": "stable prefix"},
        {"cachePoint": {"type": "default"}},
        {"text": "volatile suffix"},
    ], result


def test_system_cache_control_on_an_empty_text_block_is_dropped():
    """An empty text block carrying cache_control must not emit an orphan
    cachePoint with nothing in front of it to mark (Bedrock has no prefix to
    cache there, and would reject a bare cachePoint as the first `system`
    entry)."""
    system = [{"type": "text", "text": "", "cache_control": {"type": "ephemeral"}}]

    result = _convert_system(system)

    assert result is None, result


# ---------------------------------------------------------------------------
# BUG-CACHE-TOOLS: cache_control on a tool definition does not append a
# cachePoint entry into toolConfig.tools
# ---------------------------------------------------------------------------

def test_tool_cache_control_appends_cache_point_in_tool_config():
    """A tool definition with cache_control must get a sibling cachePoint
    entry inside `toolConfig.tools`, the Converse API shape for a
    tools-section cache checkpoint.

    The previous `_build_bedrock_kwargs` built `toolConfig.tools` with a
    plain list comprehension that read only `name`/`description`/
    `input_schema` off each tool and never looked at `cache_control` at
    all — confirmed against real Bedrock traffic through this route the
    same way as BUG-CACHE-SYSTEM: a tool definition's `cache_control` never
    wrote a cache entry.
    """
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "What is the weather in Tokyo?"}],
            "max_tokens": 1024,
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get the current weather for a city",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"],
                    },
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    tools_list = kwargs["toolConfig"]["tools"]
    # Exact equality, not `>= 1`: also catches a duplicate cachePoint or a
    # toolSpec that lost its own fields.
    assert tools_list == [
        {
            "toolSpec": {
                "name": "get_weather",
                "description": "Get the current weather for a city",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"],
                    }
                },
            }
        },
        {"cachePoint": {"type": "default"}},
    ], tools_list


def test_only_the_marked_tool_among_several_gets_a_cache_point():
    """Two tools, cache_control only on the first: the cachePoint must sit
    right after the FIRST tool's own toolSpec, and the second, unmarked
    tool must follow with no cachePoint of its own — the standard Claude
    Code shape is "cache_control on the LAST tool" to cover the whole tools
    section, but this proves an entry's own cachePoint tracks that entry,
    not "always at the end of the list"."""
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1024,
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get the current weather for a city",
                    "input_schema": {"type": "object", "properties": {}},
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "name": "get_time",
                    "description": "Get the current time for a city",
                    "input_schema": {"type": "object", "properties": {}},
                },
            ],
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    tools_list = kwargs["toolConfig"]["tools"]
    assert tools_list == [
        {"toolSpec": {"name": "get_weather", "description": "Get the current weather for a city",
                       "inputSchema": {"json": {"type": "object", "properties": {}}}}},
        {"cachePoint": {"type": "default"}},
        {"toolSpec": {"name": "get_time", "description": "Get the current time for a city",
                       "inputSchema": {"json": {"type": "object", "properties": {}}}}},
    ], tools_list


def test_tool_without_cache_control_has_no_cache_point():
    """A tool with no cache_control must not grow a cachePoint entry it
    never asked for."""
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "What is the weather in Tokyo?"}],
            "max_tokens": 1024,
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get the current weather for a city",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "city": {"type": "string", "description": "City name"}
                        },
                        "required": ["city"],
                    },
                }
            ],
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    tools_list = kwargs["toolConfig"]["tools"]
    assert len(tools_list) == 1
    assert "toolSpec" in tools_list[0]


# ---------------------------------------------------------------------------
# BUG-CACHE-AUTOMATIC: a TOP-LEVEL `cache_control` field (Anthropic's
# "Automatic caching" convenience, as opposed to a per-block cache
# checkpoint) was accepted by `extra="allow"` and never forwarded anywhere.
# ---------------------------------------------------------------------------

def test_top_level_cache_control_is_forwarded_as_additional_model_request_field():
    """A caller using Anthropic's "Automatic caching" shape — one
    `cache_control` field at the request's own top level, Claude places the
    checkpoint on the last cacheable block itself — must reach Bedrock as
    `additionalModelRequestFields["cache_control"]`, the Converse API's own
    equivalent for this exact feature. `AnthropicMessagesRequest` does not
    declare this field, so before this fix it was accepted as an inert
    `extra="allow"` attribute and silently dropped, the same class of bug
    `thinking` already had before `additional_model_request_fields()` was
    introduced.
    """
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "First question"}],
            "max_tokens": 1024,
            "system": "Long, unchanging system prompt...",
            "cache_control": {"type": "ephemeral"},
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    assert kwargs.get("additionalModelRequestFields") == {
        "cache_control": {"type": "ephemeral"}
    }, kwargs.get("additionalModelRequestFields")


def test_no_top_level_cache_control_means_no_additional_model_request_fields():
    """A request with none of the additionalModelRequestFields-forwarded
    keys (`thinking`/`top_k`/`anthropic_beta`/`cache_control`) must not grow
    the key at all — this is the byte-identical-kwargs guarantee
    `additional_model_request_fields()`'s own docstring states."""
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1024,
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    assert "additionalModelRequestFields" not in kwargs


def test_top_level_cache_control_ttl_is_stripped():
    """A caller-supplied `ttl` on the top-level `cache_control` must be
    dropped before it reaches Bedrock, not forwarded verbatim.

    Every per-block cachePoint this gateway emits (`_convert_content_blocks`/
    `_convert_system`/the tools loop) is hardcoded to `{"type": "default"}`
    with no `ttl`, which Bedrock treats as its 5-minute default. Forwarding
    a caller's `ttl: "1h"` through this one top-level channel only would (1)
    bill a 1-hour cache write at this gateway's 5-minute rate, since the
    billing path was built and reviewed only against 5-minute writes, and
    (2) risk a Bedrock rejection, since a longer-TTL checkpoint must be
    ordered before every shorter-TTL one in the same request — a caller's
    own 5-minute system/tools checkpoints would then precede this one
    1-hour automatic checkpoint, the wrong order. Stripping `ttl` here keeps
    every cachePoint this gateway ever emits on the one TTL its billing
    actually prices.
    """
    body = AnthropicMessagesRequest.model_validate(
        {
            "model": "claude-opus-4-5",
            "messages": [{"role": "user", "content": "First question"}],
            "max_tokens": 1024,
            "system": "Long, unchanging system prompt...",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    )

    kwargs = _build_bedrock_kwargs(body, "us.anthropic.claude-opus-4-7-20250514-v1:0")

    assert kwargs.get("additionalModelRequestFields") == {
        "cache_control": {"type": "ephemeral"}
    }, kwargs.get("additionalModelRequestFields")
