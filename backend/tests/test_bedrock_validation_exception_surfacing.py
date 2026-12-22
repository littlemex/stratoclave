"""A Bedrock `ValidationException` is the caller's request being rejected, not
an upstream/transport failure -- it earns a `400` the caller can act on, not
the generic `502` every other `ClientError` (throttling, access, timeout, ...)
still gets. Bedrock's own message never names the offending field
("The provided request is not valid"), so the best this gateway can add is
which fields it forwarded verbatim inside `additionalModelRequestFields` --
the one channel Bedrock validates against a schema this gateway never saw.

This is the second half of the `thinking.block_binding` regression: stripping
the unsupported sub-field (`test_thinking_block_binding_stripped.py`) is the
fix that makes the request succeed; this is what the caller sees on any
OTHER field this gateway has not learned about yet.
"""

from __future__ import annotations

from mvp._converse_types import bedrock_client_error_status_and_message, bedrock_error_code


def test_validation_exception_becomes_a_400():
    status, _ = bedrock_client_error_status_and_message(
        error_code="ValidationException",
        sanitized_message="The provided request is not valid",
        forwarded_fields=(),
    )
    assert status == 400


def test_validation_exception_names_the_forwarded_fields():
    _, message = bedrock_client_error_status_and_message(
        error_code="ValidationException",
        sanitized_message="The provided request is not valid",
        forwarded_fields=("anthropic_beta", "thinking"),
    )
    assert "thinking" in message
    assert "anthropic_beta" in message
    assert "The provided request is not valid" in message


def test_validation_exception_with_no_forwarded_fields_does_not_claim_any():
    _, message = bedrock_client_error_status_and_message(
        error_code="ValidationException",
        sanitized_message="The provided request is not valid",
        forwarded_fields=(),
    )
    assert "additionalModelRequestFields" not in message


def test_validation_exception_is_matched_case_insensitively():
    """A genuinely mid-stream failure (as opposed to the synchronous,
    invoke-time failure this bug actually produces) goes through
    `EventStreamError`'s event-stream parser, which can fall back to a raw
    `:error-code` header verbatim -- no guaranteed casing. Cheap insurance:
    this must not silently fall through to 502 just because the header came
    back lower- or mixed-case."""
    for code in ("validationexception", "ValidationEXCEPTION", "VALIDATIONEXCEPTION"):
        status, _ = bedrock_client_error_status_and_message(
            error_code=code,
            sanitized_message="The provided request is not valid",
            forwarded_fields=(),
        )
        assert status == 400, code


def test_the_hint_is_withheld_for_a_non_generic_validation_message():
    """Round-1 review (point 6): Bedrock's generic message (no offending field
    named) is the ONLY case the forwarded-fields hint helps. A
    `ValidationException` that already names its own problem -- prompt too
    long, a malformed tool schema, an invalid model id -- must not also be
    told to go look at `thinking`/`anthropic_beta`, which is actively
    misleading rather than merely unhelpful."""
    status, message = bedrock_client_error_status_and_message(
        error_code="ValidationException",
        sanitized_message="Malformed input request: the input is too long",
        forwarded_fields=("thinking", "anthropic_beta"),
    )
    assert status == 400
    assert message == "Malformed input request: the input is too long"
    assert "thinking" not in message
    assert "anthropic_beta" not in message
    assert "additionalModelRequestFields" not in message


def test_bedrock_error_code_reads_the_standard_client_error_shape():
    class FakeClientError(Exception):
        def __init__(self):
            super().__init__("boom")
            self.response = {"Error": {"Code": "ValidationException", "Message": "boom"}}

    assert bedrock_error_code(FakeClientError()) == "ValidationException"


def test_bedrock_error_code_does_not_crash_on_a_response_of_none():
    """Round-1 review (blocker): `botocore.exceptions.HTTPClientError.__init__`
    (the base of `ReadTimeoutError`/`ConnectionClosedError`/
    `ResponseStreamingError`) sets `self.response = response`, DEFAULTING TO
    `None` -- the attribute exists, it just holds `None`. The old
    `getattr(e, "response", {}).get("Error", {}).get("Code")` is not safe for
    these: `getattr`'s default only applies when the attribute is MISSING,
    not when it is present-but-`None`, so it evaluates to `None.get(...)`,
    raising `AttributeError` from inside an `except` block and turning a
    clean 502 into an unhandled 500. `bedrock_error_code` must return `None`
    instead of raising."""

    class FakeHTTPClientError(Exception):
        def __init__(self):
            super().__init__("timed out")
            self.response = None  # exactly what botocore's base class sets

    assert bedrock_error_code(FakeHTTPClientError()) is None


def test_bedrock_error_code_handles_a_plain_exception_with_no_response_at_all():
    assert bedrock_error_code(ValueError("no .response attribute here")) is None


def test_bedrock_error_code_handles_a_response_that_is_not_a_dict():
    class Weird(Exception):
        def __init__(self):
            super().__init__("x")
            self.response = "not-a-dict"

    assert bedrock_error_code(Weird()) is None


def test_bedrock_error_code_handles_an_error_value_that_is_not_a_dict():
    class Weird(Exception):
        def __init__(self):
            super().__init__("x")
            self.response = {"Error": "not-a-dict-either"}

    assert bedrock_error_code(Weird()) is None


def test_the_real_botocore_read_timeout_error_does_not_crash():
    """The exact exception class the review named, imported for real rather
    than faked, so a future botocore release that changes this shape fails
    this test instead of silently reintroducing the crash."""
    from botocore.exceptions import ReadTimeoutError

    e = ReadTimeoutError(endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com")
    assert hasattr(e, "response")
    assert e.response is None
    assert bedrock_error_code(e) is None


def test_bedrock_error_code_handles_a_code_that_is_not_a_string():
    """Round-2 review: the caller does `error_code.lower()` on this
    function's return value, so a non-string `Code` (an intermediary that
    serialized a numeric or null code) must not crash from inside the same
    except block this function exists to make safe -- the same failure shape
    as the `.response is None` case, one level deeper."""

    class Weird(Exception):
        def __init__(self):
            super().__init__("x")
            self.response = {"Error": {"Code": 42}}

    assert bedrock_error_code(Weird()) is None


def test_every_other_client_error_keeps_502_unchanged():
    """Throttling, access-denied, timeout, ... are upstream/transport failures
    the request's own content cannot fix -- the existing 502 stands."""
    for code in ("ThrottlingException", "AccessDeniedException", None, "ModelErrorException"):
        status, message = bedrock_client_error_status_and_message(
            error_code=code,
            sanitized_message="some upstream message",
            forwarded_fields=("thinking",),
        )
        assert status == 502, code
        assert message == "some upstream message", (
            "a non-ValidationException must not gain the forwarded-fields hint; "
            "that hint only makes sense when the REQUEST's content was rejected"
        )
