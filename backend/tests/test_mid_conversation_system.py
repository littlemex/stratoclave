"""#433: `role: "system"` entries in `messages` reach the model, with their
cache marks. Converse has only user and assistant turns, so their blocks travel
in the neighbouring user turn."""
from __future__ import annotations

import pytest

from mvp.anthropic import AnthropicMessagesRequest, _build_bedrock_kwargs

_MODEL = "global.anthropic.claude-haiku-4-5"
_MARK = {"type": "ephemeral"}
_POINT = {"cachePoint": {"type": "default"}}


def _sent(*messages):
    body = AnthropicMessagesRequest.model_validate(
        {"model": "m", "max_tokens": 8, "messages": list(messages)})
    return [(m["role"], m["content"]) for m in _build_bedrock_kwargs(body, _MODEL)["messages"]]


def _msg(role, text, mark=False):
    block = {"type": "text", "text": text}
    if mark:
        block["cache_control"] = _MARK
    return {"role": role, "content": [block]}


def test_after_a_user_turn_the_blocks_and_the_mark_join_it():
    assert _sent(_msg("user", "u"), _msg("system", "s", mark=True)) == [
        ("user", [{"text": "u"}, {"text": "s"}, _POINT])]


def test_the_prefix_does_not_move_when_the_conversation_goes_on():
    first = [_msg("user", "u"), _msg("system", "s", mark=True)]
    later = _sent(*first, _msg("assistant", "a"), _msg("user", "v"))
    assert later[: len(_sent(*first))] == _sent(*first)
    assert [role for role, _ in later] == ["user", "assistant", "user"]


def test_before_a_user_turn_it_follows_that_turns_tool_result():
    result = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}
    use = {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t", "name": "f", "input": {}}]}
    sent = _sent(_msg("user", "u"), use, _msg("system", "s"), result)
    assert [role for role, _ in sent] == ["user", "assistant", "user"]
    assert "toolResult" in sent[2][1][0]
    assert sent[2][1][1] == {"text": "s"}


def test_at_the_start_and_at_the_end():
    assert _sent({"role": "system", "content": "s"}, _msg("user", "u")) == [
        ("user", [{"text": "u"}, {"text": "s"}])]
    assert _sent(_msg("user", "u"), _msg("assistant", "a"), _msg("system", "s")) == [
        ("user", [{"text": "u"}]), ("assistant", [{"text": "a"}]), ("user", [{"text": "s"}])]


def test_an_empty_system_entry_adds_nothing():
    assert _sent(_msg("user", "u"), {"role": "system", "content": ""},
                 {"role": "system", "content": []}) == [("user", [{"text": "u"}])]


def test_the_reservation_counts_what_is_now_sent():
    from mvp.anthropic import _estimate_reservation_tokens

    def estimate(*messages):
        return _estimate_reservation_tokens(AnthropicMessagesRequest.model_validate(
            {"model": "m", "max_tokens": 100, "messages": list(messages)}))

    big = "x" * 90_000
    assert estimate(_msg("user", "u"), _msg("system", big)) >= 30_000


def test_after_a_plain_assistant_turn_the_prefix_stays_put():
    first = [_msg("user", "u"), _msg("assistant", "a"), _msg("system", "s", mark=True)]
    later = _sent(*first, _msg("assistant", "b"), _msg("user", "v"))
    assert later[: len(_sent(*first))] == _sent(*first)
    assert [role for role, _ in later] == ["user", "assistant", "user", "assistant", "user"]


def test_nothing_comes_between_a_tool_use_and_its_result():
    use = {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t", "name": "f", "input": {}}]}
    result = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}
    sent = _sent(_msg("user", "u"), use, _msg("system", "s"), result)
    assert [role for role, _ in sent] == ["user", "assistant", "user"]


@pytest.mark.parametrize("content", ["  \n", [{"type": "text", "text": "  ", "cache_control": _MARK}]])
def test_whitespace_only_system_text_is_not_sent(content):
    assert _sent(_msg("user", "u"), {"role": "system", "content": content}) == [
        ("user", [{"text": "u"}])]


def test_at_most_four_cache_marks_and_system_entries_give_way_first():
    marked = [{"type": "text", "text": "p", "cache_control": _MARK}]
    messages = [_msg("user", "u", mark=True)]
    for n in range(4):
        messages += [_msg("system", f"s{n}", mark=True)]
    body = AnthropicMessagesRequest.model_validate(
        {"model": "m", "max_tokens": 8, "system": marked, "messages": messages})
    kwargs = _build_bedrock_kwargs(body, _MODEL)
    assert kwargs["system"][-1] == _POINT
    # The caller's own two marks, and the two latest of the system entries'.
    assert kwargs["messages"][0]["content"] == [
        {"text": "u"}, _POINT, {"text": "s0"}, {"text": "s1"},
        {"text": "s2"}, _POINT, {"text": "s3"}, _POINT]
