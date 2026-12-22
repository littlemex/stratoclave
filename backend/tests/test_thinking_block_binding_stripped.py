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


def test_display_is_preserved_not_stripped():
    """Round-1 review (blocker): the first allowlist was `{type, budget_tokens}`
    only, and would have silently dropped `display` -- a real, currently-used
    Anthropic Messages API field (https://platform.claude.com/docs/en/build-
    with-claude/thinking/reference/configuration), confirmed live: `{"type":
    "adaptive", "display": "summarized"}` reaches Bedrock and returns 200
    against the real deployment today. A caller relying on it would have kept
    getting a 200 after this fix and silently lost its reasoning text."""
    body = AnthropicMessagesRequest(
        model="claude-3-5-sonnet",
        max_tokens=2048,
        messages=[{"role": "user", "content": "hi"}],
        thinking={"type": "adaptive", "display": "summarized"},
    )
    kwargs = _build_bedrock_kwargs(body, _MODEL_ID)
    assert kwargs["additionalModelRequestFields"] == {
        "thinking": {"type": "adaptive", "display": "summarized"}
    }


def test_dropping_a_thinking_subfield_logs_only_the_key_name(caplog):
    """`value[key]` (e.g. `block_binding`'s own nested dict) is caller-
    controlled and must never reach logs -- only the dropped key NAME is
    observable.

    Mirrors `test_sso_sts_audience.py`'s `production_log_lines` fixture: a
    module-level `structlog` logger (`mvp._converse_types.logger`, created at
    import time) caches whatever processor chain was active at its FIRST
    call (`cache_logger_on_first_use=True`), which may predate this test and
    may not route to stdlib `logging` at all (structlog's own unconfigured
    default does not, so `caplog` -- a stdlib `logging` handler -- would see
    nothing). `setup_logging()` plus a fresh `get_logger()` swapped in via
    `monkeypatch` resolves against THIS test's config instead, the same way
    `main.py` calling `setup_logging` before any `mvp.*` import makes this a
    non-issue in the real app.
    """
    import logging

    import structlog

    from core.logging import get_logger, setup_logging
    from mvp import _converse_types

    saved_config = structlog.get_config()
    setup_logging(environment="development")
    original_logger = _converse_types.logger
    _converse_types.logger = get_logger("mvp._converse_types")
    try:
        with caplog.at_level(logging.WARNING):
            result = _converse_types._sanitize_thinking(
                {
                    "type": "adaptive",
                    "block_binding": {
                        "prefix_mismatch_behavior": "drop_block",
                        "secret": "nope",
                    },
                }
            )
    finally:
        _converse_types.logger = original_logger
        structlog.configure(**saved_config)

    assert result == {"type": "adaptive"}
    logged_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "block_binding" in logged_text
    assert "drop_block" not in logged_text
    assert "secret" not in logged_text
    assert "nope" not in logged_text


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
