"""Fields passed as `extra=` to a stdlib logger reach the log line."""
from __future__ import annotations

import json
import logging

import pytest

from core.logging import setup_logging


@pytest.fixture
def root_handler():
    """A process with no root handler yet, as under uvicorn."""
    root = logging.getLogger()
    saved, level = root.handlers[:], root.level
    root.handlers[:] = []
    setup_logging("production")
    yield root.handlers[0]
    root.handlers[:] = saved
    root.setLevel(level)


def _line(handler, message, extra, **kwargs):
    record = logging.getLogger("mvp._money").makeRecord(
        "mvp._money", logging.INFO, __file__, 1, message, (), None, extra=extra)
    return handler.format(record)


def test_the_fields_are_in_the_line(root_handler):
    line = json.loads(_line(root_handler, "provider_attempt_failed", {
        "hold_id": "h1", "outcome_state": "submitted_unsettled",
        "reservation_returned": False}))
    assert line["event"] == "provider_attempt_failed"
    assert (line["hold_id"], line["outcome_state"], line["reservation_returned"]) == (
        "h1", "submitted_unsettled", False)
    assert line["level"] == "info" and line["logger"] == "mvp._money"


def test_a_line_without_fields_is_unchanged(root_handler):
    assert _line(root_handler, '{"event": "already rendered"}', None) == (
        '{"event": "already rendered"}')


@pytest.mark.parametrize("extra", [
    {"email": "person@example.com"},
    {"session_name": "person@example.com"},
    {"bound_principal": "arn:aws:sts::1:assumed-role/r/person@example.com"},
    {"error": "no user person@example.com"},
    {"value": {"nested": ["person@example.com"]}},
])
def test_no_address_reaches_the_line(root_handler, extra):
    assert "person@example.com" not in _line(root_handler, "e", extra)


def test_secrets_are_redacted_and_an_event_field_does_not_replace_the_message(root_handler):
    line = json.loads(_line(root_handler, "the_message", {"token": "abc", "event": "other"}))
    assert line["token"] == "***REDACTED***"
    assert (line["event"], line["field_event"]) == ("the_message", "other")


@pytest.mark.parametrize("before", ["\n", "\t", "→", "\\", '"'])
def test_the_line_stays_json_when_an_address_follows_an_escaped_character(
        root_handler, before):
    line = _line(root_handler, "e", {"error": f"x{before}person@example.com"})
    assert json.loads(line)["error"].startswith(f"x{before}pii:")


def test_long_input_does_not_stall_the_address_scrub(root_handler):
    import time

    started = time.monotonic()
    _line(root_handler, "e", {"error": "a." * 100_000 + "@"})
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("name", [
    "token", "api_key", "authorization", "Authorization", "aws_secret_access_key",
])
def test_secret_names_are_redacted_at_any_depth(root_handler, name):
    for extra in ({name: "s3cr3t"}, {"detail": {"headers": [{name: "s3cr3t"}]}}):
        assert "s3cr3t" not in _line(root_handler, "e", extra)


def test_odd_values_never_raise(root_handler):
    class _Unprintable:
        def __str__(self):
            raise RuntimeError("no")

    loop: list = []
    loop.append(loop)
    line = json.loads(_line(root_handler, "e", {
        "a": _Unprintable(), "b": loop, "c": {("t", 1): b"person@example.com"},
        "d": float("nan"), "e": {1, 2}}))
    assert line["event"] == "e"
    assert "person@example.com" not in json.dumps(line)


def test_an_address_in_a_key_or_a_traceback_is_hashed(root_handler):
    try:
        raise ValueError("person@example.com")
    except ValueError:
        import sys

        record = logging.getLogger("x").makeRecord(
            "x", logging.ERROR, __file__, 1, "e", (), sys.exc_info(),
            extra={"by": {"person@example.com": 1}})
    line = root_handler.format(record)
    json.loads(line)
    assert "person@example.com" not in line


@pytest.mark.parametrize("name", [
    "x-api-key", "x_api_key", "aws_session_token", "session_token",
    "client_secret", "cookie", "Set-Cookie", "bearer",
])
def test_more_secret_names_are_redacted(root_handler, name):
    for extra in ({name: "s3cr3t"}, {"headers": {name: "s3cr3t"}}):
        assert "s3cr3t" not in _line(root_handler, "e", extra)


def test_a_bearer_credential_in_free_text_is_redacted(root_handler):
    line = _line(root_handler, "e", {"error": "sent Authorization: Bearer abc.def-ghi_123456 twice"})
    assert "abc.def" not in line and "Bearer ***REDACTED***" in line


@pytest.mark.parametrize("address", ["jöhn@example.com", "person@exämple.com", "用户@例え.jp"])
def test_a_non_ascii_address_is_hashed_whole(root_handler, address):
    value = json.loads(_line(root_handler, "e", {"error": f"<{address}>"}))["error"]
    assert value.startswith("<pii:") and value.endswith(">") and len(value) == 14


def test_an_address_as_a_field_name_is_hashed(root_handler):
    assert "person@example.com" not in _line(
        root_handler, "e", {"person@example.com": 1})


def test_a_line_that_cannot_be_rendered_still_says_which_event(root_handler, monkeypatch):
    import core.logging as module

    def _boom(*_a):
        raise RuntimeError("no")

    monkeypatch.setattr(module, "mask_sensitive_data", _boom)
    line = json.loads(_line(root_handler, "money_moved person@example.com", {"a": 1}))
    assert line["event"].startswith("money_moved pii:")
    assert line["error"] == "log_fields_unrenderable"


@pytest.mark.parametrize("text, secret", [
    ("header x-api-key: sk-abcdef123456 refused", "sk-abcdef123456"),
    ("GET /a?api_key=abcdef1234567890&b=1", "abcdef1234567890"),
    ('{"x-api-key": "abcdef1234567890"}', "abcdef1234567890"),
    ("Authorization=Bearer%20abc.def123456789", "abc.def123456789"),
    ("Bearer " + "a1" * 4000, "a1a1a1a1"),
    ("postgres://user:hunter2pass@db.example.com/x", "hunter2pass"),
])
def test_secrets_written_inside_text_are_redacted(root_handler, text, secret):
    assert secret not in _line(root_handler, "e", {"error": text})


@pytest.mark.parametrize("text", [
    "use bearer authentication.", "a Bearer token-based scheme",
])
def test_prose_about_bearer_auth_is_kept(root_handler, text):
    assert json.loads(_line(root_handler, "e", {"error": text}))["error"] == text


def test_the_host_of_a_url_with_credentials_is_kept(root_handler):
    line = _line(root_handler, "e", {"error": "https://u:pw@db.example.com/x"})
    assert "db.example.com" in line and ":pw@" not in line


@pytest.mark.parametrize("extra", [
    {"error": "env ANTHROPIC_API_KEY=abcdef1234567890 set"},
    {"error": "?apikey=abcdef1234567890"},
    {"error": '{\\"x-api-key\\": \\"abcdef1234567890\\"}'},
    {"error": "AWS_SECRET_ACCESS_KEY=abcdef1234567890"},
    {"headers": [("x-api-key", "abcdef1234567890")]},
    {"headers": [(b"authorization", b"abcdef1234567890")]},
    {"headers": {b"x-api-key": b"abcdef1234567890"}},
    {"raw": b"Authorization: Bearer abcdef1234567890"},
])
def test_more_shapes_a_secret_arrives_in(root_handler, extra):
    assert "abcdef1234567890" not in _line(root_handler, "e", extra)


def test_a_short_token_of_letters_is_still_a_credential(root_handler):
    assert "AbCdEfGhIjKl" not in _line(
        root_handler, "e", {"error": "sent Bearer AbCdEfGhIj-Kl"}).replace("-", "")


@pytest.mark.parametrize("text", [
    "Authorization: Basic dXNlcjpodW50ZXIyLXBhc3M=",
    "sent basic dXNlcjpodW50ZXIyLXBhc3M= to it",
    "login?password=hunter2-pass&x=1",
    '{"password": "hunter2-pass"}',
    "PASSWORD=hunter2-pass",
    "aws_session_token=hunter2-pass-abcdef",
    "client_secret: hunter2-pass-abcdef",
    "{b'api_key': b'hunter2-pass-abcdef'}",
    'api_key=b"hunter2-pass-abcdef"',
])
def test_the_remaining_shapes_in_free_text(root_handler, text):
    line = _line(root_handler, "e", {"error": text})
    assert "hunter2" not in line and "dXNlcjpodW50ZXIy" not in line


@pytest.mark.parametrize("text", [
    "basic validation failed", "use Basic authentication here",
    "Invalid password: must contain a digit", "the password was rejected",
])
def test_prose_about_credentials_is_kept(root_handler, text):
    assert json.loads(_line(root_handler, "e", {"error": text}))["error"] == text
