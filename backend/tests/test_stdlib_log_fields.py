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
