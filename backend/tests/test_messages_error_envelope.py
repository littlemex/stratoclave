"""An Anthropic SDK classifies an error by `type` / `error.type` / `error.message`.
Refusals on `/v1/messages` carried only FastAPI's `detail`."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.testclient import TestClient

from mvp.error_envelope import http_error_handler


def _client(status: int, detail, headers=None) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, http_error_handler)

    def _refuse():
        raise HTTPException(status_code=status, detail=detail, headers=headers)

    for path in ("/v1/messages", "/api/mvp/other"):
        app.post(path)(_refuse)
    return TestClient(app)


@pytest.mark.parametrize(
    "status, detail, kind, message",
    [
        (400, {"type": "invalid_model", "message": "no such model"},
         "invalid_request_error", "no such model"),
        (401, "Invalid API key", "authentication_error", "Invalid API key"),
        (402, {"type": "credit_exhausted", "message": "no credit"}, "billing_error", "no credit"),
        (403, {"type": "forbidden", "message": "no"}, "permission_error", "no"),
        (429, {"type": "api_error", "message": "throttled"}, "rate_limit_error", "throttled"),
        (429, {"reason": "slow down"}, "rate_limit_error", '{"reason": "slow down"}'),
        (502, "upstream", "api_error", "upstream"),
        (504, "slow", "timeout_error", "slow"),
        (529, "busy", "overloaded_error", "busy"),
    ],
)
def test_a_refusal_has_the_anthropic_fields_and_keeps_detail(status, detail, kind, message):
    r = _client(status, detail).post("/v1/messages")
    assert r.status_code == status
    assert r.json() == {
        "type": "error",
        "error": {"type": kind, "message": message},
        "detail": detail,
    }


def test_response_headers_survive():
    r = _client(429, "slow down", {"Retry-After": "7"}).post("/v1/messages")
    assert r.headers["retry-after"] == "7"


def test_the_routers_own_refusals_are_covered():
    r = _client(400, "x").get("/v1/messages")
    assert r.status_code == 405
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert r.headers["allow"] == "POST"


def test_other_routes_are_unchanged():
    r = _client(403, "no").post("/api/mvp/other")
    assert r.json() == {"detail": "no"}


def test_the_app_uses_it():
    from main import app

    assert app.exception_handlers[StarletteHTTPException] is http_error_handler
