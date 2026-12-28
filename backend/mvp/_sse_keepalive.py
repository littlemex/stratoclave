"""Keep a streamed response alive across upstream silence, and end it properly
when it cannot be kept alive (#415).

Every hop in front of this process closes a connection that goes quiet:
CloudFront after its origin read timeout (120 s), the ALB after its idle timeout
(150 s), API Gateway after its streaming idle timeout. A model that is still
working can be quiet for longer than that — before its first token, while it
reasons, or while it assembles a large tool input. So the gateway writes a
keepalive frame whenever it has had nothing else to write for a while.

API Gateway also ends any response at 15 minutes, keepalives or not, and that
limit cannot be raised. Where it applies, `STREAM_MAX_SECONDS` makes the gateway
end the stream first, with an error frame the client can read.

No stream is unlimited: the credit hold behind it is reclaimed at its TTL, so the
gateway ends a stream before then whatever `STREAM_MAX_SECONDS` says.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
from dataclasses import dataclass
from typing import AsyncGenerator, Optional

from core.logging import get_logger

from ._pipeline import _HOLD_TTL_SECONDS

logger = get_logger(__name__)

DEFAULT_PING_INTERVAL_SECONDS = 15.0


def _seconds_env(name: str, default: float) -> float:
    """A non-negative number of seconds; `0` switches the behaviour off."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    value = float(raw)
    if not 0 <= value < float("inf"):
        raise ValueError(f"{name} must be a non-negative number of seconds, got {raw!r}")
    return value


PING_INTERVAL_SECONDS = _seconds_env(
    "STREAM_PING_INTERVAL_SECONDS", DEFAULT_PING_INTERVAL_SECONDS
)
# Room to settle between the end of a stream and the expiry of its hold.
_HOLD_SETTLE_MARGIN_SECONDS = 300.0
# How long past the limit a reader may sit on a response that has already said how
# it ends, before its source is closed too.
_ENDING_GRACE_SECONDS = 30.0


def _effective_limit(configured: float) -> float:
    """The configured limit (`0`: none), never past what the credit hold allows."""
    ceiling = _HOLD_TTL_SECONDS - _HOLD_SETTLE_MARGIN_SECONDS
    return min(configured, ceiling) if configured else ceiling


MAX_STREAM_SECONDS = _effective_limit(_seconds_env("STREAM_MAX_SECONDS", 0.0))


def _limit_message(seconds: float) -> str:
    return (
        f"the gateway ended this stream at its {seconds:g} second limit "
        f"(STREAM_MAX_SECONDS, or the credit hold's lifetime); the response is incomplete"
    )


@dataclass(frozen=True)
class Wire:
    """What one wire format needs from the keepalive loop."""

    ping: bytes
    # A frame matching this means the response has said how it ends: nothing is
    # added after it.
    terminal: "re.Pattern[bytes] | _ResponsesEnd"

    def limit_frame(self, seconds: float) -> bytes:
        raise NotImplementedError


class _AnthropicWire(Wire):
    def limit_frame(self, seconds: float) -> bytes:
        data = {
            "type": "error",
            "error": {"type": "api_error", "message": _limit_message(seconds)},
        }
        return f"event: error\ndata: {json.dumps(data)}\n\n".encode()


class _OpenAIChatWire(Wire):
    def limit_frame(self, seconds: float) -> bytes:
        data = {"error": {"type": "api_error", "message": _limit_message(seconds)}}
        return f"data: {json.dumps(data)}\n\n".encode()


class _OpenAIResponsesWire(Wire):
    def limit_frame(self, seconds: float) -> bytes:
        data = {"type": "error", "code": "api_error", "message": _limit_message(seconds)}
        return f"event: error\ndata: {json.dumps(data)}\n\n".encode()


ANTHROPIC = _AnthropicWire(
    ping=b'event: ping\ndata: {"type": "ping"}\n\n',
    terminal=re.compile(rb"\Aevent: (message_delta|message_stop|error)\n"),
)
# An SSE comment: ignored by every parser, and neither OpenAI wire has a ping.
_COMMENT = b": keepalive\n\n"
OPENAI_CHAT = _OpenAIChatWire(
    ping=_COMMENT, terminal=re.compile(rb'\Adata: (\[DONE\]|\{"error")')
)
# These frames are the upstream's bytes, which usually carry the event name only
# as the payload's `type` (no `event:` line). Only the payload's own `type` counts:
# the response echoes caller-supplied objects, which may carry any `type`.
_RESPONSES_END = frozenset(
    {b"response.completed", b"response.incomplete", b"response.failed", b"error"}
)


class _ResponsesEnd:
    def search(self, frame: bytes) -> bool:
        for event in re.split(rb"\r?\n\r?\n", frame):
            lines = event.splitlines()
            if any(
                line.startswith(b"event: ") and line[7:] in _RESPONSES_END
                for line in lines
            ):
                return True
            data = b"\n".join(line[5:] for line in lines if line.startswith(b"data:"))
            # Most frames are deltas: parse only one that could name an ending.
            if not any(name in data for name in _RESPONSES_END):
                continue
            try:
                payload = json.loads(data)
            except (ValueError, RecursionError):
                continue
            kind = payload.get("type") if isinstance(payload, dict) else None
            if isinstance(kind, str) and kind.encode() in _RESPONSES_END:
                return True
        return False


OPENAI_RESPONSES = _OpenAIResponsesWire(ping=_COMMENT, terminal=_ResponsesEnd())


# The event loop holds tasks weakly; a stop outlives a cancelled caller.
_stopping_tasks: set[asyncio.Task] = set()


def _is_mid_response(pull: asyncio.Task, wire: Wire) -> bool:
    return pull.exception() is None and not wire.terminal.search(pull.result())


async def keep_alive(
    frames: AsyncGenerator[bytes, None],
    wire: Wire,
    *,
    ping_interval: Optional[float] = None,
    max_seconds: Optional[float] = None,
) -> AsyncGenerator[bytes, None]:
    """Yield `frames` (whole SSE events), adding keepalives during silence.

    The source is pulled one frame at a time, only when the consumer asks, as
    iterating it directly would. Each pull is a task so that waiting for it can
    time out without cancelling it; all of them share one context, so context
    variables the source sets survive from one pull to the next.

    Closing or cancelling this generator cancels or closes the source, whose own
    ending (the billing hold's) then runs.

    A reader that stops pulling leaves this generator parked at a `yield`, where
    it cannot watch the clock, so a timer ends the source at the limit then.
    """
    interval = PING_INTERVAL_SECONDS if ping_interval is None else ping_interval
    limit = MAX_STREAM_SECONDS if max_seconds is None else max_seconds
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit if limit else None
    context = contextvars.copy_context()
    pull: Optional[asyncio.Task] = None
    ending = False
    parked = False  # suspended at a `yield`, waiting for the reader
    cut = False  # the timer stopped the source under a parked reader
    stopping: Optional[asyncio.Task] = None

    async def stop_source() -> None:
        nonlocal pull
        if pull is not None:
            pull.cancel()
            await asyncio.wait({pull})
            error = None if pull.cancelled() else pull.exception()
            if error is not None and not isinstance(error, StopAsyncIteration):
                logger.error("stream_source_close_failed", exc_info=error)
            pull = None
        await frames.aclose()

    def report(task: asyncio.Task) -> None:
        _stopping_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("stream_source_close_failed", exc_info=task.exception())

    def begin_stop() -> asyncio.Task:
        """Stop the source once, in a task no caller's cancellation reaches."""
        nonlocal stopping
        if stopping is None:
            stopping = loop.create_task(stop_source(), context=context)
            _stopping_tasks.add(stopping)
            stopping.add_done_callback(report)
        return stopping

    def cut_if_parked(even_if_ending: bool) -> bool:
        nonlocal cut
        if not parked or stopping is not None:
            return False
        if not even_if_ending:
            # A response that has finished, even if not yet delivered, is not cut.
            if ending or (pull is not None and pull.done() and not pull.cancelled()
                          and not _is_mid_response(pull, wire)):
                return False
        logger.warning("stream_max_seconds_reached", limit_seconds=limit)
        cut = True
        begin_stop()
        return True

    def last_call() -> None:
        nonlocal final_timer
        if not cut_if_parked(True) and stopping is None:
            final_timer = loop.call_later(_ENDING_GRACE_SECONDS, last_call)

    deadline_timer = final_timer = None
    if deadline is not None:
        deadline_timer = loop.call_at(deadline, cut_if_parked, False)
        final_timer = loop.call_at(deadline + _ENDING_GRACE_SECONDS, last_call)
    try:
        while True:
            if pull is None:
                pull = loop.create_task(frames.__anext__(), context=context)
            timeout = None
            if not ending:
                timeout = interval or None
                if deadline is not None:
                    remaining = max(deadline - loop.time(), 0.0)
                    timeout = remaining if timeout is None else min(timeout, remaining)
            done, _ = await asyncio.wait({pull}, timeout=timeout)
            expired = not ending and deadline is not None and loop.time() >= deadline
            # A source whose next frame is always ready never leaves `done`
            # empty, so a completed pull is cut too unless it ends the response.
            if expired and (not done or _is_mid_response(pull, wire)):
                logger.warning("stream_max_seconds_reached", limit_seconds=limit)
                # Stop the source before the caller hears of the limit.
                await asyncio.wait({begin_stop()})
                yield wire.limit_frame(limit)
                return
            if not done:
                frame = wire.ping
            else:
                finished, pull = pull, None
                try:
                    frame = finished.result()
                except StopAsyncIteration:
                    return
                if wire.terminal.search(frame):
                    ending = True
            parked = True
            yield frame
            parked = False
            if cut:
                await asyncio.wait({begin_stop()})
                if not ending:
                    yield wire.limit_frame(limit)
                return
    finally:
        for timer in (deadline_timer, final_timer):
            if timer is not None:
                timer.cancel()
        # `wait`, so that a cancellation here does not reach the source's cleanup.
        stopped = begin_stop()
        await asyncio.wait({stopped})
        if not cut and not stopped.cancelled():  # a cut's failure is only logged
            stopped.result()
