"""A reader slower than the model loses nothing: not text, not usage, not the end."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from mvp.routing.infrarouter import _peek_first_event


def _events(n):
    for i in range(n):
        yield {"i": i}
    yield {"metadata": "usage"}


@pytest.mark.parametrize("count", [1, 64, 65, 1000])
def test_every_event_reaches_a_slow_consumer_in_order(count):
    async def run():
        first, rest = await _peek_first_event(_events(count))
        await asyncio.sleep(0.2)  # the producer runs far ahead
        return [first] + [e async for e in rest]

    got = asyncio.run(asyncio.wait_for(run(), 10))
    assert got == list(_events(count))


def test_an_error_after_a_full_queue_still_arrives():
    def stream():
        yield from ({"i": i} for i in range(200))
        raise ValueError("boom")

    async def run():
        _, rest = await _peek_first_event(stream())
        await asyncio.sleep(0.2)
        async for _ in rest:
            pass

    with pytest.raises(ValueError, match="boom"):
        asyncio.run(asyncio.wait_for(run(), 10))


def test_the_reader_stops_when_the_consumer_goes_away():
    """A full queue must not leave a thread waiting on a consumer that left."""
    def stream():
        while True:
            yield {"i": 0}

    async def run():
        _, rest = await _peek_first_event(stream())
        await rest.__anext__()
        await asyncio.sleep(0.1)
        await rest.aclose()

    before = {t for t in threading.enumerate() if t.name == "sc-reader"}
    asyncio.run(asyncio.wait_for(run(), 10))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(
            t.is_alive() for t in threading.enumerate()
            if t.name == "sc-reader" and t not in before):
        time.sleep(0.05)
    assert not [t for t in threading.enumerate()
                if t.name == "sc-reader" and t not in before and t.is_alive()]


def test_the_reader_stops_when_the_rest_is_never_read():
    import gc

    def stream():
        while True:
            yield {"i": 0}

    async def run():
        first, rest = await _peek_first_event(stream())
        await asyncio.sleep(0.1)
        del rest
        gc.collect()

    before = {t for t in threading.enumerate() if t.name == "sc-reader"}
    asyncio.run(asyncio.wait_for(run(), 10))
    time.sleep(0.5)
    assert not [t for t in threading.enumerate()
                if t.name == "sc-reader" and t not in before and t.is_alive()]
