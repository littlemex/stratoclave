"""#469 review: a client that leaves while the router is waiting out a throttle
has had nothing sent on its behalf that could be billed."""
# ruff: noqa: F811 — `env` is an imported fixture, named again as a parameter.
from __future__ import annotations

import asyncio
import json

import pytest

import mvp.routing.infrarouter as router
from mvp.routing import key_budget as kb
from mvp.routing.types import Target
from tests.test_api_key_derive_models import _auth, env  # noqa: F401
from tests.test_key_budget_provider_paths import _capped, _converse_error, _install


async def _leave_when(app, headers, body, gone: asyncio.Event):
    """One request whose client disconnects once `gone` is set."""
    sent = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if sent:
            return sent.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(_message):
        return None

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/v1/messages", "raw_path": b"/v1/messages", "query_string": b"",
        "root_path": "", "client": ("127.0.0.1", 1), "server": ("test", 80),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        + [(b"content-type", b"application/json"),
           (b"content-length", str(len(body)).encode())],
    }
    await app(scope, receive, send)


@pytest.mark.parametrize("steps, charged", [
    (["throttled"], "nothing"),
    (["server_error", "throttled"], "all"),  # the 500 may have been billed
])
def test_what_leaving_during_the_wait_costs(env, monkeypatch, steps, charged):
    monkeypatch.setenv("STRATOCLAVE_UNOBSERVED_HOLDS", "1")
    item, plain = _capped()
    _install(env, monkeypatch, True, "ok")
    remaining = list(steps)

    def attempt(**_kwargs):
        step = remaining.pop(0)
        raise _converse_error(
            "ThrottlingException" if step == "throttled" else "InternalServerException",
            429 if step == "throttled" else 500)

    env.upstream.converse_stream.side_effect = attempt
    real_chain = router.resolve_chain

    def one_target(*a, **kw):
        chain = real_chain(*a, **kw)
        first = chain.targets[0]
        fields = {**first.__dict__, "region": "us-east-2"}
        only = type(chain.targets)([Target(**fields)])
        return type(chain)(**{**chain.__dict__, "targets": only})

    monkeypatch.setattr(router, "resolve_chain", one_target)
    monkeypatch.setattr(router, "_cooldowns", {})
    reserved = []
    real = kb.build_reserve_txn_items
    monkeypatch.setattr(kb, "build_reserve_txn_items", lambda **kw: (
        reserved.append(kw["amount"]), real(**kw))[1])

    async def scenario():
        gone = asyncio.Event()
        real_sleep = asyncio.sleep
        first_backoff = router._BASE_DELAY_S

        async def sleep(seconds, *a, **k):
            # The wait that follows the last scripted throttle never ends.
            if not remaining and seconds >= first_backoff / 2:
                gone.set()
                await asyncio.Event().wait()
            await real_sleep(0)

        monkeypatch.setattr(router.asyncio, "sleep", sleep)
        await asyncio.wait_for(_leave_when(
            env.client.app, _auth(plain),
            json.dumps({"model": "widget-a", "stream": True, "max_tokens": 4000,
                        "messages": [{"role": "user", "content": "hi"}]}).encode(),
            gone), 20)
        for _ in range(100):
            await real_sleep(0.02)  # the detached ending writes
        assert gone.is_set(), "the router never waited"

    asyncio.run(scenario())
    used = int(kb.table().get_item(
        Key=kb.key(item["budget_id"]), ConsistentRead=True)["Item"]["used"])
    assert used == (0 if charged == "nothing" else reserved[0])
