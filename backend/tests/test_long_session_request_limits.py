"""#416: a long agent session (hundreds of messages, a few MiB) must be
accepted, and whatever limit remains must answer in the Anthropic error shape
and name itself.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient


_USER = SimpleNamespace(user_id="u", org_id="t", auth_kind="cognito", key_scopes=None, roles=["user"], email="u@example.com")


def _history(n: int, text: str = "x") -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": text} for i in range(n)]


@pytest.fixture
def client(monkeypatch):
    """The real app, authenticated, with model resolution refusing: a request that
    passes validation stops there (400 `invalid_model`), before any table, credit
    or provider work."""
    from importlib import reload

    import main
    import mvp.anthropic

    # Other tests reload `main` with a tiny cap; start from the defaults.
    monkeypatch.delenv("REQUEST_MAX_BODY_BYTES", raising=False)
    monkeypatch.delenv("REQUEST_MAX_INFERENCE_BODY_BYTES", raising=False)
    app = reload(main).app
    from mvp.deps import get_current_user
    from mvp.anthropic import router

    def _refuse(_name):
        raise ValueError("stop here")

    monkeypatch.setattr(mvp.anthropic, "resolve_bedrock_model", _refuse)
    route = next(r for r in router.routes if r.path == "/v1/messages")
    user_dep = next(d for d in route.dependant.dependencies if d.name == "user")
    app.dependency_overrides[user_dep.call] = lambda: _USER
    app.dependency_overrides[get_current_user] = lambda: _USER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _post(client, messages):
    return client.post(
        "/v1/messages",
        json={"model": "no-such-model", "max_tokens": 16, "messages": messages},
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

    r = client.post(path, content=b"x" * (main.MAX_INFERENCE_BODY_BYTES + 1))
    assert r.status_code == 413
    error = r.json()["error"]
    assert error["type"] == "request_too_large"
    assert str(main.MAX_INFERENCE_BODY_BYTES) in error["message"]
    assert "REQUEST_MAX_INFERENCE_BODY_BYTES" in error["message"]


def test_chunked_breach_on_inference_path_names_the_limit(client):
    import main

    chunk = b"x" * (1024 * 1024)
    n = main.MAX_INFERENCE_BODY_BYTES // len(chunk) + 1
    r = client.post("/v1/messages", content=(chunk for _ in range(n)))
    assert r.status_code == 413
    assert str(main.MAX_INFERENCE_BODY_BYTES) in r.json()["error"]["message"]


def test_other_routes_keep_the_smaller_cap(client):
    import main

    assert main.MAX_BODY_BYTES == 2 * 1024 * 1024
    r = client.post("/api/mvp/auth/login", content=b"x" * (main.MAX_BODY_BYTES + 1))
    assert r.status_code == 413
