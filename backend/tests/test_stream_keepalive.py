"""#415: a stream that is quiet because the model is still working must not be
left quiet, and one the infrastructure will cut must end with an error frame.
"""
from __future__ import annotations

import asyncio
import contextvars

import pytest

from mvp import _sse_keepalive as ka

START = b"event: message_start\ndata: {}\n\n"
DELTA = b"event: content_block_delta\ndata: {}\n\n"
STOP = b"event: message_stop\ndata: {}\n\n"


async def _source(*steps, closed: list | None = None):
    """Yield the bytes in `steps`; sleep for the floats between them."""
    try:
        for step in steps:
            if isinstance(step, bytes):
                yield step
            else:
                await asyncio.sleep(step)
    finally:
        if closed is not None:
            closed.append(True)


def _run(agen) -> list[bytes]:
    async def collect():
        return [frame async for frame in agen]

    return asyncio.run(collect())


def test_silence_is_filled_with_pings_and_frames_are_untouched():
    out = _run(ka.keep_alive(_source(START, 0.2, DELTA, STOP), ka.ANTHROPIC, ping_interval=0.05))
    assert [f for f in out if f != ka.ANTHROPIC.ping] == [START, DELTA, STOP]
    assert out.count(ka.ANTHROPIC.ping) >= 2
    assert out.index(DELTA) > out.index(ka.ANTHROPIC.ping)


def test_no_pings_while_frames_flow():
    out = _run(ka.keep_alive(_source(START, DELTA, STOP), ka.ANTHROPIC, ping_interval=10))
    assert out == [START, DELTA, STOP]


def test_nothing_is_added_after_the_terminal_frame():
    """The source still settles after `message_stop`; neither a ping nor the
    time limit may follow it."""
    out = _run(
        ka.keep_alive(
            _source(START, STOP, 0.2), ka.ANTHROPIC, ping_interval=0.02, max_seconds=0.05
        )
    )
    assert out == [START, STOP]


def test_time_limit_ends_the_stream_with_an_error_frame():
    closed: list = []
    out = _run(
        ka.keep_alive(
            _source(START, 30.0, STOP, closed=closed),
            ka.ANTHROPIC,
            ping_interval=0.02,
            max_seconds=0.1,
        )
    )
    assert out[0] == START
    assert out[-1].startswith(b"event: error\n")
    assert b"STREAM_MAX_SECONDS" in out[-1]
    assert STOP not in out
    assert closed == [True]


def test_time_limit_applies_to_a_source_that_never_pauses():
    async def busy():
        while True:
            yield DELTA
            await asyncio.sleep(0.001)

    out = _run(ka.keep_alive(busy(), ka.ANTHROPIC, ping_interval=10, max_seconds=0.05))
    assert out[-1].startswith(b"event: error\n")


def test_source_errors_propagate():
    async def boom():
        yield START
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _run(ka.keep_alive(boom(), ka.ANTHROPIC, ping_interval=1))


@pytest.mark.parametrize("how", ["close", "cancel"])
def test_consumer_going_away_runs_the_source_cleanup(how):
    """The source's `finally` is where the credit hold is ended."""
    closed: list = []

    async def scenario():
        stream = ka.keep_alive(
            _source(START, 30.0, STOP, closed=closed), ka.ANTHROPIC, ping_interval=0.02
        )
        assert await stream.__anext__() == START
        assert await stream.__anext__() == ka.ANTHROPIC.ping
        if how == "close":
            await stream.aclose()
        else:
            reader = asyncio.ensure_future(stream.__anext__())
            await asyncio.sleep(0.005)
            reader.cancel()
            await asyncio.wait({reader})
            await asyncio.sleep(0.01)
        assert closed == [True]

    asyncio.run(scenario())


def test_context_set_by_the_source_survives_between_frames():
    var: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="unset")
    seen = []

    async def source():
        var.set("set")
        yield START
        seen.append(var.get())
        yield STOP

    _run(ka.keep_alive(source(), ka.ANTHROPIC, ping_interval=1))
    assert seen == ["set"]


@pytest.mark.parametrize("wire", [ka.OPENAI_CHAT, ka.OPENAI_RESPONSES])
def test_openai_wires_ping_with_an_sse_comment(wire):
    assert wire.ping.startswith(b":") and wire.ping.endswith(b"\n\n")
    assert b"STREAM_MAX_SECONDS" in wire.limit_frame(870)


def test_messages_route_streams_through_keep_alive(monkeypatch):
    """Every streaming route hands its generator to the wrapper."""
    import inspect

    from mvp import anthropic, chat_completions, openai_responses

    for module, count in ((anthropic, 1), (chat_completions, 2), (openai_responses, 1)):
        source = inspect.getsource(module)
        assert source.count("StreamingResponse(\n") == count, module.__name__
        assert source.count("keep_alive(") == count, module.__name__


@pytest.mark.parametrize("raw", ["-1", "nan", "inf", "abc"])
def test_bad_durations_fail_at_startup(monkeypatch, raw):
    monkeypatch.setenv("STREAM_MAX_SECONDS", raw)
    with pytest.raises(ValueError):
        ka._seconds_env("STREAM_MAX_SECONDS", 0.0)


@pytest.mark.parametrize(
    "frame",
    [
        b'data: {"type":"response.completed","response":{}}\n\n',
        b'data: {"type": "response.failed"}\r\n\r\n',
        b"event: response.incomplete\r\ndata: {}\r\n\r\n",
        b'data: {"type":"error","message":"x"}\n\n',
    ],
)
def test_responses_terminal_frames_without_an_event_line(frame):
    out = _run(
        ka.keep_alive(
            _source(frame, 0.2), ka.OPENAI_RESPONSES, ping_interval=0.02, max_seconds=0.05
        )
    )
    assert out == [frame]


def test_generated_text_does_not_read_as_a_terminal_frame():
    frame = b'data: {"type":"response.output_text.delta","delta":"{\\"type\\":\\"error\\"}"}\n\n'
    assert not ka.OPENAI_RESPONSES.terminal.search(frame)


@pytest.mark.parametrize("configured", [0.0, 100_000.0])
def test_no_stream_may_outlive_the_credit_hold(configured):
    """The reaper reclaims a hold at its TTL, charged or not, so a stream has to
    end before that however `STREAM_MAX_SECONDS` is set."""
    from mvp import _pipeline

    limit = ka._effective_limit(configured)
    assert 0 < limit <= _pipeline._HOLD_TTL_SECONDS - 300


def test_a_shorter_configured_limit_is_kept():
    assert ka._effective_limit(870.0) == 870.0


def test_time_limit_applies_to_a_source_whose_frames_are_always_ready():
    async def flood():
        for _ in range(2_000_000):
            yield DELTA

    async def scenario():
        count = 0
        async for frame in ka.keep_alive(flood(), ka.ANTHROPIC, ping_interval=10, max_seconds=0.05):
            count += 1
            last = frame
        return count, last

    count, last = asyncio.run(scenario())
    assert last.startswith(b"event: error\n")
    assert count < 2_000_000


@pytest.mark.parametrize("stalled_on", ["frame", "ping"])
def test_a_reader_that_stops_pulling_does_not_hold_the_source_past_the_limit(stalled_on):
    """The deadline must not depend on the client draining the response: the
    source's cleanup is what settles the credit hold."""
    closed: list = []

    async def scenario():
        stream = ka.keep_alive(
            _source(START, 30.0, STOP, closed=closed),
            ka.ANTHROPIC,
            ping_interval=0.02,
            max_seconds=0.1,
        )
        assert await stream.__anext__() == START
        if stalled_on == "ping":
            assert await stream.__anext__() == ka.ANTHROPIC.ping
        await asyncio.sleep(0.3)  # not pulling
        assert closed == [True]
        rest = [frame async for frame in stream]
        assert len(rest) == 1 and rest[0].startswith(b"event: error\n")

    asyncio.run(scenario())


def test_a_reader_stalled_on_the_last_frame_gets_no_error():
    async def scenario():
        stream = ka.keep_alive(
            _source(STOP, 0.01), ka.ANTHROPIC, ping_interval=1, max_seconds=0.05
        )
        assert await stream.__anext__() == STOP
        await asyncio.sleep(0.15)
        assert [frame async for frame in stream] == []

    asyncio.run(scenario())


def test_a_reader_stalled_after_the_terminal_frame_does_not_hold_the_source(monkeypatch):
    monkeypatch.setattr(ka, "_ENDING_GRACE_SECONDS", 0.05)
    closed: list = []

    async def scenario():
        stream = ka.keep_alive(
            _source(STOP, 30.0, STOP, closed=closed),
            ka.ANTHROPIC, ping_interval=1, max_seconds=0.05,
        )
        assert await stream.__anext__() == STOP
        await asyncio.sleep(0.3)  # not pulling
        assert closed == [True]
        assert [frame async for frame in stream] == []  # no error after the end

    asyncio.run(scenario())


def test_a_failed_close_at_the_limit_is_logged(monkeypatch):
    errors: list = []
    monkeypatch.setattr(ka.logger, "error", lambda event, **kw: errors.append(event))

    async def source():
        try:
            yield START
        finally:
            raise RuntimeError("settle failed")

    async def scenario():
        stream = ka.keep_alive(source(), ka.ANTHROPIC, ping_interval=1, max_seconds=0.05)
        assert await stream.__anext__() == START
        await asyncio.sleep(0.2)
        assert errors == ["stream_source_close_failed"]
        await stream.aclose()

    asyncio.run(scenario())


def test_a_disconnect_during_the_limit_cut_does_not_interrupt_settlement():
    settled: list = []

    async def source():
        try:
            yield START
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.2)  # settlement in progress
            settled.append(True)

    async def scenario():
        stream = ka.keep_alive(source(), ka.ANTHROPIC, ping_interval=1, max_seconds=0.05)

        async def consume():
            async for _ in stream:
                pass

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.1)  # inside the cut
        consumer.cancel()
        await asyncio.wait({consumer})
        await asyncio.sleep(0.4)
        assert settled == [True]

    asyncio.run(scenario())


def test_a_stall_that_begins_after_the_grace_period_is_still_closed(monkeypatch):
    monkeypatch.setattr(ka, "_ENDING_GRACE_SECONDS", 0.05)
    closed: list = []

    async def scenario():
        stream = ka.keep_alive(
            _source(STOP, 0.3, DELTA, 30.0, closed=closed),
            ka.ANTHROPIC, ping_interval=1, max_seconds=0.05,
        )
        assert await stream.__anext__() == STOP
        assert await stream.__anext__() == DELTA  # past limit and grace
        await asyncio.sleep(0.2)  # not pulling
        assert closed == [True]
        await stream.aclose()

    asyncio.run(scenario())


def test_a_finished_response_waiting_behind_a_ping_is_not_replaced_by_an_error():
    async def scenario():
        stream = ka.keep_alive(
            _source(START, 0.04, STOP), ka.ANTHROPIC, ping_interval=0.02, max_seconds=0.15
        )
        assert await stream.__anext__() == START
        assert await stream.__anext__() == ka.ANTHROPIC.ping
        await asyncio.sleep(0.25)
        assert [frame async for frame in stream] == [STOP]

    asyncio.run(scenario())


def test_a_source_that_fails_while_being_cancelled_is_logged(monkeypatch):
    errors: list = []
    monkeypatch.setattr(ka.logger, "error", lambda event, **kw: errors.append(event))

    async def source():
        try:
            yield START
            await asyncio.sleep(30)
        finally:
            raise RuntimeError("settle failed")

    async def scenario():
        stream = ka.keep_alive(source(), ka.ANTHROPIC, ping_interval=1, max_seconds=0.05)
        assert [f async for f in stream][-1].startswith(b"event: error\n")
        assert errors == ["stream_source_close_failed"]

    asyncio.run(scenario())


def test_a_source_that_cancelled_itself_does_not_break_the_timer():
    failures: list = []

    async def source():
        yield START
        await asyncio.sleep(0.03)
        raise asyncio.CancelledError

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: failures.append(ctx))
        stream = ka.keep_alive(source(), ka.ANTHROPIC, ping_interval=0.01, max_seconds=0.1)
        assert await stream.__anext__() == START
        assert await stream.__anext__() == ka.ANTHROPIC.ping  # parked on it
        await asyncio.sleep(0.2)
        assert failures == []
        await stream.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "frame",
    [
        b'data: {"type":"response.created","response":{"metadata":{"type":"error"}}}\n\n',
        b'data: {"type":"response.in_progress","response":{"tools":[{"type":"response.completed"}]}}\n\n',
        b'event: response.created\ndata: {"metadata":{"type":"error"},"type":"response.created"}\n\n',
    ],
)
def test_only_the_top_level_type_ends_a_responses_stream(frame):
    assert not ka.OPENAI_RESPONSES.terminal.search(frame)
