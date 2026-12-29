"""The queue between the provider-reading thread and the event loop.

For any timing of a fast or slow producer against a slow or fast consumer, any
length, and an error at any point: every event arrives once, in order, and the
stream ends (with the last event, or with the producer's error). A consumer that
leaves early stops the reader.
"""
from __future__ import annotations

import asyncio
import threading
import time

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mvp.routing.infrarouter import _STREAM_BUFFER_EVENTS, _peek_first_event

PAUSES = st.lists(st.sampled_from([0, 0, 0, 0.001, 0.005]), min_size=1, max_size=8)
SIZES = st.integers(1, 4 * _STREAM_BUFFER_EVENTS)


def _producer(n, pauses, fail_at):
    for i in range(n):
        if i == fail_at:
            raise ValueError("provider failed")
        time.sleep(pauses[i % len(pauses)])
        yield {"i": i}
    yield {"messageStop": {}}


def _readers():
    return [t for t in threading.enumerate() if t.name == "sc-reader" and t.is_alive()]


def _wait_for_readers_to_end():
    deadline = time.monotonic() + 5
    while _readers() and time.monotonic() < deadline:
        time.sleep(0.01)
    return not _readers()


@settings(max_examples=60, deadline=None, derandomize=True,
          suppress_health_check=[HealthCheck.too_slow])
@given(n=SIZES, produce=PAUSES, consume=PAUSES,
       fail_at=st.one_of(st.none(), st.integers(1, 3 * _STREAM_BUFFER_EVENTS)))
def test_nothing_is_dropped_reordered_or_left_open(n, produce, consume, fail_at):
    got, error = [], []

    async def run():
        first, rest = await _peek_first_event(_producer(n, produce, fail_at))
        got.append(first)
        try:
            async for event in rest:
                await asyncio.sleep(consume[len(got) % len(consume)])
                got.append(event)
        except ValueError as e:
            error.append(e)

    asyncio.run(asyncio.wait_for(run(), 30))
    expected = [{"i": i} for i in range(n)]
    if fail_at is not None and fail_at < n:
        assert got == expected[:fail_at] and error
    else:
        assert got == expected + [{"messageStop": {}}] and not error
    assert _wait_for_readers_to_end()


@settings(max_examples=30, deadline=None, derandomize=True)
@given(take=st.integers(0, 2 * _STREAM_BUFFER_EVENTS), close=st.booleans())
def test_a_consumer_that_leaves_stops_the_reader(take, close):
    def endless():
        while True:
            yield {"i": 0}

    async def run():
        _, rest = await _peek_first_event(endless())
        for _ in range(take):
            await rest.__anext__()
        if close:
            await rest.aclose()

    asyncio.run(asyncio.wait_for(run(), 30))
    assert _wait_for_readers_to_end()
