"""#416: a long agent session (hundreds of messages, a few MiB) must be
accepted, and whatever limit remains must answer in the Anthropic error shape
and name itself.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient


_USER = SimpleNamespace(user_id="u", org_id="t", auth_kind="cognito", key_scopes=None, roles=["user"], email="u@example.com")


_KEY = {"x-api-key": "sk-test"}


def _history(n: int, text: str = "x") -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": text} for i in range(n)]


@pytest.fixture
def client(monkeypatch):
    """The real app, authenticated, with model resolution refusing: a request that
    passes validation stops there (400 `invalid_model`), before any table, credit
    or provider work."""
    import main
    import mvp.anthropic

    # Other tests reload `main` with a tiny cap; start from the defaults.
    monkeypatch.delenv("REQUEST_MAX_BODY_BYTES", raising=False)
    monkeypatch.delenv("REQUEST_MAX_INFERENCE_BODY_BYTES", raising=False)
    # No `reload(main)`: it re-runs logging setup under other tests' loggers.
    monkeypatch.setattr(main, "MAX_BODY_BYTES", 2 * 1024 * 1024)
    monkeypatch.setattr(main, "MAX_INFERENCE_BODY_BYTES", 10 * 1024 * 1024)
    app = main.app
    from mvp.deps import get_current_user
    from mvp.anthropic import router

    def _refuse(_name):
        raise ValueError("stop here")

    monkeypatch.setattr(mvp.anthropic, "resolve_bedrock_model", _refuse)
    route = next(r for r in router.routes if r.path == "/v1/messages")
    user_dep = next(d for d in route.dependant.dependencies if d.name == "user")
    app.dependency_overrides[user_dep.call] = lambda: _USER
    app.dependency_overrides[get_current_user] = lambda: _USER
    import mvp.deps

    monkeypatch.setattr(mvp.deps, "_resolve_current_user", lambda *_: _USER)
    import mvp.authz

    monkeypatch.setattr(mvp.authz, "user_has_permission", lambda *_: True)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _post(client, messages):
    return client.post(
        "/v1/messages",
        json={"model": "no-such-model", "max_tokens": 16, "messages": messages},
        headers=_KEY,
    )


@pytest.mark.parametrize("count", [501, 5_000])
def test_long_history_passes_validation(client, count):
    r = _post(client, _history(count))
    assert r.status_code == 400, r.text[:500]
    assert r.json()["detail"]["type"] == "invalid_model"


def test_message_count_limit_is_the_anthropic_one():
    from mvp.anthropic import _MAX_MESSAGES

    assert _MAX_MESSAGES == 100_000


def test_over_message_count_limit_names_the_limit(client):
    r = _post(client, _history(100_001))
    assert r.status_code == 400, r.text[:500]
    body = r.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "invalid_request_error"
    assert "messages" in body["error"]["message"]
    assert "100000" in body["error"]["message"]
    # the rejected input is not echoed back
    assert len(r.content) < 2_000


def test_multi_mebibyte_history_is_not_rejected_by_body_cap(client):
    r = _post(client, _history(1_000, "y" * 5_000))  # ~5 MiB
    assert r.status_code == 400, r.text[:500]
    assert r.json()["detail"]["type"] == "invalid_model"


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/openai/v1/responses"])
def test_inference_body_cap_names_the_limit(client, path):
    import main

    r = client.post(
        path, content=b"x" * (main.MAX_INFERENCE_BODY_BYTES + 1), headers=_KEY
    )
    assert r.status_code == 413
    error = r.json()["error"]
    assert error["type"] == "request_too_large"
    assert str(main.MAX_INFERENCE_BODY_BYTES) in error["message"]
    assert "REQUEST_MAX_INFERENCE_BODY_BYTES" in error["message"]


def test_chunked_breach_on_inference_path_names_the_limit(client):
    import main

    chunk = b"x" * (1024 * 1024)
    n = main.MAX_INFERENCE_BODY_BYTES // len(chunk) + 1
    r = client.post("/v1/messages", content=(chunk for _ in range(n)), headers=_KEY)
    assert r.status_code == 413
    assert str(main.MAX_INFERENCE_BODY_BYTES) in r.json()["error"]["message"]


def test_other_routes_keep_the_smaller_cap(client):
    import main

    assert main.MAX_BODY_BYTES == 2 * 1024 * 1024
    r = client.post("/api/mvp/auth/login", content=b"x" * (main.MAX_BODY_BYTES + 1))
    assert r.status_code == 413


def test_a_request_with_no_credential_keeps_the_small_cap(client):
    import main

    r = client.post("/v1/messages", content=b"x" * (main.MAX_BODY_BYTES + 1))
    assert r.status_code == 413
    assert str(main.MAX_BODY_BYTES) in r.json()["error"]["message"]


def test_an_over_cap_chunked_body_never_reaches_the_handler(client, monkeypatch):
    """The first chunks alone are a complete request; the padding breaches."""
    import main
    import mvp.anthropic

    reached = []
    monkeypatch.setattr(
        mvp.anthropic, "resolve_bedrock_model", lambda name: reached.append(name)
    )
    request = b'{"model":"m","max_tokens":1,"messages":[{"role":"user","content":"x"}]}'
    pad = b" " * (1024 * 1024)
    n = main.MAX_INFERENCE_BODY_BYTES // len(pad) + 1

    def chunks():
        yield request
        for _ in range(n):
            yield pad

    r = client.post("/v1/messages", content=chunks(), headers=_KEY)
    assert r.status_code == 413
    assert reached == []


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/openai/v1/responses"])
def test_openai_validation_errors_do_not_echo_the_input(client, path):
    from mvp.deps import get_current_user

    router_module = "mvp.chat_completions" if "chat" in path else "mvp.openai_responses"
    router = __import__(router_module, fromlist=["router"]).router
    route = next(r for r in router.routes if r.path == path)
    for dep in route.dependant.dependencies:
        if dep.name == "user":
            client.app.dependency_overrides[dep.call] = lambda: _USER
    client.app.dependency_overrides[get_current_user] = lambda: _USER

    r = client.post(path, json={"messages": "z" * 100_000, "input": []}, headers=_KEY)
    assert r.status_code == 400, r.text[:300]
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert len(r.content) < 2_000


def test_many_invalid_messages_report_one_error(client):
    r = _post(client, [{}] * 100_000)
    assert r.status_code == 400
    assert "messages.1." not in r.json()["error"]["message"]


@pytest.mark.parametrize("chunked", [False, True])
def test_a_bad_credential_cannot_use_the_large_cap(client, monkeypatch, chunked):
    import mvp.anthropic
    import mvp.deps
    from fastapi import HTTPException

    def _reject(*_):
        raise HTTPException(status_code=401, detail="invalid api key")

    reached = []
    monkeypatch.setattr(mvp.deps, "_resolve_current_user", _reject)
    monkeypatch.setattr(
        mvp.anthropic, "resolve_bedrock_model", lambda name: reached.append(name)
    )
    body = (
        b'{"model":"m","max_tokens":1,"messages":[{"role":"user","content":"'
        + b"x" * (3 * 1024 * 1024)
        + b'"}]}'
    )
    content = iter([body[:1024], body[1024:]]) if chunked else body
    r = client.post("/v1/messages", content=content, headers=_KEY)
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"
    assert reached == []


def test_a_failed_credential_lookup_is_retryable_not_a_bad_request(client, monkeypatch):
    """An outage during the lookup must not read as a malformed body (400)."""
    import mvp.deps

    def _down(*_):
        raise RuntimeError("table unreachable")

    monkeypatch.setattr(mvp.deps, "_resolve_current_user", _down)
    r = client.post("/v1/messages", content=b"x" * (3 * 1024 * 1024), headers=_KEY)
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "api_error"
    assert "table unreachable" not in r.text


_LARGE = b"x" * (3 * 1024 * 1024)


@pytest.mark.parametrize(
    "status, kind", [(500, "api_error"), (503, "api_error"), (403, "permission_error")]
)
def test_a_large_body_refusal_is_typed_by_its_status(client, monkeypatch, status, kind):
    import mvp.deps
    from fastapi import HTTPException

    def _refuse(*_):
        raise HTTPException(status_code=status, detail="no")

    monkeypatch.setattr(mvp.deps, "_resolve_current_user", _refuse)
    r = client.post("/v1/messages", content=_LARGE, headers=_KEY)
    assert (r.status_code, r.json()["error"]["type"]) == (status, kind)


@pytest.mark.parametrize(
    "path, permission",
    [
        ("/v1/messages", "messages:send"),
        ("/v1/chat/completions", "messages:send"),
        ("/openai/v1/responses", "responses:send"),
    ],
)
def test_the_large_cap_needs_the_route_permission(client, monkeypatch, path, permission):
    import mvp.authz

    asked: list = []
    monkeypatch.setattr(
        mvp.authz, "user_has_permission", lambda _user, p: asked.append(p) or False
    )
    r = client.post(path, content=_LARGE, headers=_KEY)
    assert r.status_code == 403
    assert r.json()["error"]["type"] == "permission_error"
    assert asked == [permission]


def test_the_credential_checked_is_the_one_the_route_reads(client, monkeypatch):
    """FastAPI takes the first of a repeated header."""
    import mvp.deps

    seen: list = []

    def _record(_authorization, x_api_key):
        seen.append(x_api_key)
        return _USER

    monkeypatch.setattr(mvp.deps, "_resolve_current_user", _record)
    client.post(
        "/v1/messages", content=_LARGE,
        headers=[("x-api-key", "first"), ("x-api-key", "second")],
    )
    assert seen and set(seen) == {"first"}


def test_a_non_ascii_header_byte_is_not_a_server_error():
    """Header bytes are latin-1; the test client cannot send a raw one."""
    import asyncio

    from main import MaxBodySizeASGIMiddleware

    reached = []

    async def app(scope, receive, send):
        reached.append(True)

    scope = {"type": "http", "method": "POST", "path": "/v1/messages",
             "headers": [(b"user-agent", b"\xff")]}
    asyncio.run(MaxBodySizeASGIMiddleware(app)(scope, None, None))
    assert reached == [True]
