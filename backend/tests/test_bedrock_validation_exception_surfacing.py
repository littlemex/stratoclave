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

from mvp._converse_types import bedrock_client_error_status_and_message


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
