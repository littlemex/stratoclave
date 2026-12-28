"""A field of the wrong JSON type is the caller's mistake: the converters raise
`ValueError`, which the routes answer as 400, not an attribute or type error."""
from __future__ import annotations

import pytest


from mvp.anthropic import AnthropicMessagesRequest, _build_bedrock_kwargs
from mvp.chat_completions import ChatCompletionsRequest, _build_chat_bedrock_kwargs

_MODEL = "global.anthropic.claude-haiku-4-5"


@pytest.mark.parametrize(
    "source",
    ["x", None, {"type": "base64", "data": 5}, {"type": "base64", "media_type": 5, "data": ""}],
    ids=["string", "null", "data", "media_type"],
)
@pytest.mark.parametrize("nested", [False, True], ids=["message", "tool_result"])
def test_a_malformed_image_source(source, nested):
    block = {"type": "image", "source": source}
    if nested:
        block = {"type": "tool_result", "tool_use_id": "t", "content": [block]}
    body = AnthropicMessagesRequest.model_validate(
        {"model": "m", "messages": [{"role": "user", "content": [block]}]}
    )
    with pytest.raises(ValueError, match="image"):
        _build_bedrock_kwargs(body, _MODEL)


@pytest.mark.parametrize(
    "fields",
    [
        {"messages": [{"role": "assistant", "tool_calls": [{"id": "c", "function": "x"}]}]},
        {"messages": [{"role": "user", "content": "a"}],
         "tools": [{"type": "function", "function": "x"}]},
        {"messages": [{"role": "user", "content": "a"}],
         "tools": [{"type": "function", "function": {"name": "f"}}],
         "tool_choice": {"type": "function", "function": "x"}},
    ],
    ids=["tool_call", "tool", "tool_choice"],
)
def test_a_chat_function_that_is_not_an_object(fields):
    body = ChatCompletionsRequest.model_validate({"model": "m", **fields})
    with pytest.raises(ValueError, match="function"):
        _build_chat_bedrock_kwargs(body, _MODEL)


@pytest.fixture
def client(dynamodb_mock, monkeypatch):
    import mvp.authz as authz
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mvp.anthropic import router as anthropic_router
    from mvp.chat_completions import router as chat_router
    from mvp.deps import AuthenticatedUser, get_current_user

    monkeypatch.setattr(authz, "_get_permissions_for_role",
                        lambda role: ["messages:send"])
    app = FastAPI()
    app.include_router(anthropic_router)
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id="u", email="u@example.com", org_id="default-org", roles=["user"],
        auth_kind="jwt",
    )
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "path, fields",
    [
        ("/v1/messages", {"messages": [{"role": "user",
                                        "content": [{"type": "image", "source": "x"}]}]}),
        ("/v1/chat/completions",
         {"messages": [{"role": "assistant", "tool_calls": [{"id": "c", "function": "x"}]}]}),
    ],
    ids=["messages", "chat"],
)
def test_the_routes_answer_400(client, path, fields):
    resp = client.post(path, json={"model": "claude-haiku-4-5", "max_tokens": 16, **fields})
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize(
    "fields",
    [
        {"messages": [{"role": "assistant", "tool_calls": [{"id": "c", "function": "x"}]}]},
        {"messages": [{"role": "user", "content": "a"}],
         "tools": [{"type": "function", "function": "x"}]},
        {"messages": [{"role": "user", "content": "a"}],
         "tool_choice": {"type": "function", "function": "x"}},
    ],
    ids=["tool_call", "tool", "tool_choice"],
)
def test_a_model_that_is_sent_the_request_whole_refuses_it_too(
    client, dynamodb_mock, monkeypatch, fields
):
    """With a bound to compute, the payload is surveyed before it is sent."""
    import mvp.chat_completions as chat

    from dynamo import UsersRepository
    from mvp.models import ModelEntry
    from tests.eligibility_fixtures import ensure_tenant_and_membership, install_registry

    dynamodb_mock.create_table(
        TableName="stratoclave-users", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"}
                              for n in ("user_id", "sk")])
    UsersRepository().put_user(
        user_id="u", email="u@example.com", auth_provider="cognito",
        auth_provider_user_id="u", org_id="default-org", roles=["user"])
    ensure_tenant_and_membership("default-org", "u")
    monkeypatch.setenv("STRATOCLAVE_CODEX_ENABLED", "true")
    install_registry(monkeypatch, (ModelEntry(
        provider="openai", bedrock_model_id="us.openai.widget-r",
        bedrock_region="us-east-1", aliases=("widget-r",), wire_protocol="responses",
        pricing_key="default", model_family="widget-r", profile_scope="us",
        access="general", jurisdiction_bounded=True, jurisdiction="us"),))
    monkeypatch.setattr(chat, "dollar_pool_bound_should_compute", lambda tenant: True)
    resp = client.post("/v1/chat/completions",
                       json={"model": "widget-r", "max_tokens": 16, **fields})
    assert resp.status_code == 400, resp.text
    assert "`function` must be an object" in resp.text
