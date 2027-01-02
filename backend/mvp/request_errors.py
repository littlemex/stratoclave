"""Errors raised before an inference route's handler runs, in the wire shape the
caller's SDK reads.

Schema validation on the inference routes used to fall through to FastAPI's
default: a 422 `{"detail": [...]}` that echoes the rejected input. The
Anthropic Messages API answers the same mistake with a 400
`invalid_request_error`, and clients classify errors by that shape (#416: a
refused long session was reported to its operator as an invalid API key).
"""
from __future__ import annotations

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

_ANTHROPIC_PATHS = frozenset({"/v1/messages"})
# The OpenAI SDKs read the same `error.type` / `error.message`, without the outer
# `type`. Their inference bodies are as large, so echoing them costs as much.
_OPENAI_PATHS = frozenset(
    {"/v1/chat/completions", "/openai/v1/responses", "/v1/embeddings"})

# Enough to act on, small enough that a body with thousands of bad items does not
# come back as a response of the same size.
_MAX_REPORTED_ERRORS = 5


def _describe(error: dict) -> str:
    loc = [str(p) for p in error.get("loc", ()) if p != "body"]
    where = ".".join(loc) or "body"
    # `input` is deliberately left out: it can be megabytes of prompt.
    return f"{where}: {error.get('msg', 'invalid value')}"


async def validation_error_handler(request: Request, exc: RequestValidationError):
    path = request.url.path.rstrip("/")
    if path not in _ANTHROPIC_PATHS | _OPENAI_PATHS:
        return await request_validation_exception_handler(request, exc)
    errors = exc.errors()
    message = "; ".join(_describe(e) for e in errors[:_MAX_REPORTED_ERRORS])
    if len(errors) > _MAX_REPORTED_ERRORS:
        message += f" (and {len(errors) - _MAX_REPORTED_ERRORS} more)"
    content: dict = {"error": {"type": "invalid_request_error", "message": message}}
    if path in _ANTHROPIC_PATHS:
        content = {"type": "error", **content}
    return JSONResponse(status_code=400, content=content)
