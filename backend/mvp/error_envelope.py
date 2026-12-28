"""The Anthropic error fields on `/v1/messages` refusals.

`detail` is kept beside them: the CLI and existing callers read it.
"""
from __future__ import annotations

import json

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

_ANTHROPIC_PATHS = frozenset({"/v1/messages"})
_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    504: "timeout_error",
    529: "overloaded_error",
}


async def http_error_handler(request: Request, exc: HTTPException):
    if request.url.path.rstrip("/") not in _ANTHROPIC_PATHS:
        return await http_exception_handler(request, exc)
    detail = exc.detail
    named = detail if isinstance(detail, dict) else {}
    # From the status: `detail["type"]` holds internal names no SDK knows.
    kind = _TYPES.get(
        exc.status_code, "api_error" if exc.status_code >= 500 else "invalid_request_error"
    )
    message = named.get("message") or (
        detail if isinstance(detail, str) else json.dumps(detail, default=str)
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={"type": "error", "error": {"type": kind, "message": message}, "detail": detail},
        headers=exc.headers,
    )
