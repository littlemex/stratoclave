"""Regression: opencode-ai@1.19.6 sends `thinking.block_binding` unconditionally
for Claude Opus 5.6, and Bedrock Converse rejects the WHOLE request with a
generic `ValidationException: The provided request is not valid` the moment it
sees a `thinking` sub-field it does not define -- confirmed on real Bedrock
traffic (a transparent logging proxy placed between opencode and the real
stratoclave deployment captured the exact outgoing body; the single sub-field
was then isolated with a direct `curl` against `/v1/messages`: `{"type":
"adaptive"}` alone succeeds, the same dict plus `block_binding` fails
identically to the reported bug).

This was investigated as a reported CLI regression (`stratoclave opencode`,
#368) first. That hypothesis does not hold: the CLI's generated
`OPENCODE_CONFIG_CONTENT` is byte-identical between the pre-#368 and
post-#368 builds for every input tried, and both builds fail identically
against the live backend today. The defect is here -- this gateway forwards
`thinking` verbatim into `additionalModelRequestFields`, including sub-fields
that are Anthropic-Messages-API-only and that Bedrock Converse never defined,
rather than only the sub-fields Bedrock's own schema understands.
"""

from __future__ import annotations

from mvp._converse_types import additional_model_request_fields
from mvp.anthropic import AnthropicMessagesRequest, _build_bedrock_kwargs

_MODEL_ID = "us.anthropic.claude-opus-5-6"

# The exact shape opencode-ai@1.19.6 sends for Claude Opus 5.6, captured via a
# live logging reverse proxy against the real deployment.
_OPENCODE_THINKING = {
    "type": "adaptive",
    "block_binding": {"prefix_mismatch_behavior": "drop_block"},
}


def test_block_binding_is_stripped_from_thinking():
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking=_OPENCODE_THINKING,
    )
    amrf = additional_model_request_fields(body)
    assert amrf == {"thinking": {"type": "adaptive"}}, (
        "block_binding is an Anthropic-Messages-API-only sub-field Bedrock "
        "Converse never defined; forwarding it verbatim makes Bedrock reject "
        "the whole request with a generic ValidationException instead of "
        "just ignoring the one field it does not understand"
    )


def test_block_binding_is_stripped_through_the_real_request_builder():
    """The same, through the actual code path `/v1/messages` calls."""
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking=_OPENCODE_THINKING,
    )
    kwargs = _build_bedrock_kwargs(body, _MODEL_ID)
    assert kwargs["additionalModelRequestFields"] == {"thinking": {"type": "adaptive"}}
    assert "block_binding" not in str(kwargs["additionalModelRequestFields"])


def test_thinking_sub_fields_bedrock_defines_are_preserved():
    """The fix must not become a blanket rewrite of `thinking` -- only the
    sub-fields Bedrock Converse does not define are dropped. `type` and
    `budget_tokens` are Bedrock's own documented sub-fields and must still
    reach the provider unchanged."""
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking={"type": "enabled", "budget_tokens": 4096},
    )
    kwargs = _build_bedrock_kwargs(body, _MODEL_ID)
    assert kwargs["additionalModelRequestFields"] == {
        "thinking": {"type": "enabled", "budget_tokens": 4096}
    }


def test_a_non_dict_thinking_is_passed_through_unchanged():
    """Sanitizing is this gateway's business; validating the caller's shape is
    not -- a malformed `thinking` must reach the same code path it always did
    (Bedrock itself will reject it), not a new, different one this fix adds."""
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking="not-a-dict",
    )
    amrf = additional_model_request_fields(body)
    assert amrf == {"thinking": "not-a-dict"}
