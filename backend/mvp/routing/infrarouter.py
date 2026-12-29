"""InfraRouter execution engine.

Retry + cross-region fallback with first-event commit semantics.
Sits below _budget_flow.run_stream as the invoke_stream callable.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time

from botocore.exceptions import ClientError
from typing import Any, AsyncIterator

from core.logging import get_logger

from .._bedrock_clients import READ_TIMEOUT_SECONDS as _BEDROCK_READ_TIMEOUT_S
from .. import provider_outcome as _outcome
from .chains import resolve_chain
from .classify import classify
from .clients import bedrock_client
from .types import (
    AttemptRecord,
    Chain,
    Disposition,
    RouteRequest,
    RoutedStream,
    Target,
)

logger = get_logger(__name__)

def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    if raw:
        logging.getLogger(__name__).warning(
            "%s is not a positive integer; using %d", name, default)
    return default


# Attempts at one target after an error that may have been billed (a 5xx): few,
# as each one can cost.
_MAX_RETRIES_PER_TARGET = 2
# Attempts at the last available target while it throttles. A throttled call is
# not billed, so waiting costs time only; `STRATOCLAVE_THROTTLE_MAX_ATTEMPTS=1`
# gives the failure to the client at once.
_THROTTLE_MAX_ATTEMPTS = _positive_int("STRATOCLAVE_THROTTLE_MAX_ATTEMPTS", 5)
_BASE_DELAY_S = 0.5
_MAX_DELAY_S = 8.0


def _is_throttle(exc: Exception) -> bool:
    return (isinstance(exc, ClientError)
            and exc.response.get("Error", {}).get("Code") == "ThrottlingException")


def _backoff(attempt_n: int) -> float:
    """The delay before the next attempt, with jitter so that callers throttled
    together do not come back together."""
    delay = min(_BASE_DELAY_S * (2 ** (attempt_n - 1)), _MAX_DELAY_S)
    return delay * random.uniform(0.5, 1.0)


async def _wait(req: "RouteRequest", seconds: float) -> None:
    """Sleep between attempts. A cancellation here leaves the caller told that
    nothing was in flight."""
    if req.on_waiting:
        req.on_waiting(True)
    await asyncio.sleep(seconds)
    if req.on_waiting:
        req.on_waiting(False)

# `_bedrock_clients.py`'s own `READ_TIMEOUT_SECONDS` (120s) is the Bedrock
# client's documented boundary for the longest plausible silent stretch
# before a first token: "a model that genuinely needs >120s of thinking
# before its first token is misconfigured for our path" (that module's own
# comment). This guard used to be a SEPARATE, undocumented 10.0s literal
# that nothing derived from that boundary — shorter than a SINGLE real,
# healthy Bedrock call measured on live hardware: a long-essay prompt
# (max_tokens=4000) took 20.7s to its first streamed event and completed
# cleanly in 60.6-62.3s with zero exceptions when called directly, while
# every attempt through this guard failed over, retried, and failed over
# again (#354). Deriving this from the SAME documented boundary — instead
# of a second, independent number that can silently drift shorter than
# what Bedrock itself is explicitly allowed to take — meant, before the
# round-3 fix below unified `_attempt_invoke` and `_peek_first_event`
# under one `wait_for`, that a legitimate call was never cut off before
# the transport's own client would have given up on the first-event read
# specifically (back then this guard timed only the peek). After
# unification, `_FIRST_EVENT_TIMEOUT_S` is a budget for BOTH steps
# together (opening the connection and receiving headers, THEN waiting for
# the first content event) — so a connection that is slow to open can now
# leave less than a full `READ_TIMEOUT_SECONDS` for the first-event wait,
# and this guard can in principle fire before the transport's own
# connect-timeout-plus-read-timeout budget would have. That tradeoff is
# accepted deliberately (see the round-3 comment on `CHAIN_DEADLINE_SECONDS`
# below): the alternative is exactly the bug the round-3 fix closes, where
# a hang is not always caught within `_FIRST_EVENT_TIMEOUT_S` of this
# attempt starting. `_peek_first_event` remains a useful backstop for a
# genuinely hung connection, including for the vLLM branch — `serving/
# vllm.py`'s own `_READ_TIMEOUT_S` used to be a much tighter, independently
# chosen 8.0s so a dead self-hosted endpoint was reaped well before this
# guard would need to fire, but that same short timeout also fired on a
# merely-slow-but-healthy first token from a real (non-trivial) self-hosted
# model, indistinguishable from a hang. It is now the SAME
# `_BEDROCK_READ_TIMEOUT_S` this guard derives from, so a genuinely hung
# vLLM connection is caught by httpx's own read timeout at roughly the same
# point this guard would have caught it anyway, rather than needlessly
# early.
_FIRST_EVENT_TIMEOUT_S = float(_BEDROCK_READ_TIMEOUT_S)

# Public, because this is now the retry budget the pipeline's reap-timeout
# derivation reads: with the SDK making exactly one attempt, this loop is the
# only thing that re-sends, so how long a provider charge can still arrive is
# bounded here rather than in the transport's config. Naming it keeps the two
# from drifting the way the transport's attempt count already did once.
#
# #354: there is no way to tell "this target is hung forever" from "this
# target is about to succeed, slowly" any earlier than
# `_FIRST_EVENT_TIMEOUT_S` says so — deciding any sooner is exactly the bug
# #354 reports (killing a legitimate, merely-slow generation). Failover to
# the NEXT target therefore cannot start sooner than that either, so this
# deadline is derived FROM `_FIRST_EVENT_TIMEOUT_S`, not a bare literal that
# can silently drift shorter than it again the way the old 12.0 did once
# `_FIRST_EVENT_TIMEOUT_S` grew from 10.0 to 120.0: a 12.0 chain deadline
# meant a hang revealed at the NEW 120s guard always arrived after the chain
# deadline had long passed, so the very next deadline check (top of the
# `for target` loop) broke out before a failover attempt could ever start —
# not "slow failover," but no failover at all.
#
# The `+ 2.0` margin is sufficient ONLY because `route_stream` wraps
# `_attempt_invoke` (the call that can itself block for a while just to
# return the stream object) and `_peek_first_event` under ONE
# `asyncio.wait_for(..., timeout=_FIRST_EVENT_TIMEOUT_S)`, so a hang is
# ALWAYS revealed at exactly `_FIRST_EVENT_TIMEOUT_S`, never later — an
# earlier version of this fix left `_attempt_invoke` unbounded before the
# peek's own (separate) timer started, which could silently add far more
# than 2.0s before the deadline check below ever saw it. With that unified,
# a hang on a GIVEN attempt is always caught within `_FIRST_EVENT_TIMEOUT_S`
# of that attempt starting, so `+ 2.0` does not need to absorb any part of
# `_FIRST_EVENT_TIMEOUT_S` itself. It still needs to cover more than "this
# loop's own per-attempt overhead" alone, though: an EARLIER attempt on the
# SAME target that failed fast (a retryable error, not a hang) also spends
# wall-clock time — its own latency plus this loop's backoff sleep between
# retries — before this attempt even starts, and that time comes out of the
# same budget. `+ 2.0` covers cooldown bookkeeping, building the next
# attempt's kwargs, AND one such earlier fast-failing attempt's latency
# plus backoff — not network time for the CURRENT attempt, which is what
# `_FIRST_EVENT_TIMEOUT_S` itself already bounds, but not zero-cost either.
# A target whose earlier attempts are slow-to-fail (not hung) can still
# exhaust this margin before a hang on a later attempt is even reached;
# unchanged from before this PR (the same margin, 2.0, sat between 10.0 and
# the old 12.0), so this is a pre-existing limitation, not a regression.
#
# This does NOT make failover "fast" again — once started, the NEXT
# attempt's own invoke+peek is bounded independently (this deadline is not
# re-checked mid-attempt), so a request that fails over after one hung
# target can wait up to TWO FULL `_FIRST_EVENT_TIMEOUT_S` windows before
# this gateway gives up on the whole chain. That is the cost of not
# treating "slow" as "dead" — #354 is explicit that the previous
# fast-but-wrong behaviour broke legitimate traffic. A non-hang failure
# (throttling, access-denied, ...) is not artificially slowed by the larger
# deadline either — it is still detected as fast as the provider responds;
# the deadline only widens how many targets/retries a SLOW-to-fail chain
# gets to exhaust before this gateway gives up, which is the same direction
# as the fix this PR makes for the hang case. The `_pipeline.py`
# hard-ceiling derivation (docs/design/hard-ceiling.md section 5) now reads
# `_FIRST_EVENT_TIMEOUT_S` by name too, precisely so a future change here
# cannot silently outgrow that invariant the way it silently stopped
# bounding failover here.
CHAIN_DEADLINE_SECONDS = _FIRST_EVENT_TIMEOUT_S + 2.0
_CHAIN_DEADLINE_S = CHAIN_DEADLINE_SECONDS

_cooldowns: dict[tuple[str, str], float] = {}
# The targets resting because they throttled: the only rest that is ignored when
# there is nowhere else to go.
_throttled: set[tuple[str, str]] = set()
_COOLDOWN_TTL_S = 15.0


def _is_cooled_down(target: Target) -> bool:
    key = (target.model_id, target.region)
    expiry = _cooldowns.get(key, 0)
    return time.monotonic() < expiry


def _mark_cooldown(target: Target, *, throttled: bool = False) -> None:
    key = (target.model_id, target.region)
    _cooldowns[key] = time.monotonic() + _COOLDOWN_TTL_S
    (_throttled.add if throttled else _throttled.discard)(key)


async def _attempt_invoke(target: Target, payload: dict) -> dict:
    """Invoke converse_stream on a target, offloaded to thread.

    Hybrid serving (P0): when the flag is on AND the committed target is
    vLLM-served, route through the self-hosted vLLM branch instead of Bedrock.
    Both branches return a ``converse_stream``-shaped dict whose ``["stream"]``
    is a blocking iterable of Bedrock-shaped event dicts, so everything below
    this line (peek, first-event commit, failover, normalized_events) is
    unchanged. With the flag off, the guard is a single short-circuited boolean
    and the Bedrock path is byte-identical to before."""
    if getattr(target, "served_by", "bedrock") == "vllm":
        from mvp.serving import vllm as _vllm

        if _vllm.hybrid_serving_enabled():
            return await asyncio.to_thread(_vllm.vllm_invoke, target, payload)

    client = bedrock_client(target.region)
    kwargs = dict(payload)
    kwargs["modelId"] = target.model_id
    return await asyncio.to_thread(client.converse_stream, **kwargs)


# Sentinel handed to _peek_first_event by the timeout-first-event fault so the
# reader's stop Event can be threaded into the hang loop (see _peek_first_event).
_HANG_MARKER = object()


def _never_yields(should_stop=None):
    """A synchronous stream that never produces a first event.

    Used only by the `timeout-first-event` fault: the reader thread spins in
    short sleeps and never reaches the `yield`, so no event is ever put on the
    queue. This forces the real first-event `wait_for` guard to fire exactly as
    a genuinely hung Bedrock connection would.

    `should_stop` is the reader's stop `Event` (a `threading.Event`). Once the
    first-event guard times out and the peek sets `stop`, this exits promptly —
    otherwise a leaked reader thread would nap in the shared threadpool and, at
    scale, starve the executor that also runs settles / rate-limit checks. A
    hard cap bounds it even if no stop is wired.
    """
    import time as _t

    deadline = _FIRST_EVENT_TIMEOUT_S + 2.0  # just past the guard; hard backstop
    waited = 0.0
    while waited < deadline:
        if should_stop is not None and should_stop.is_set():
            break
        _t.sleep(0.1)
        waited += 0.1
    return
    yield  # pragma: no cover - marks this a generator; never reached


# Events read from the provider and not yet taken by the consumer.
_STREAM_BUFFER_EVENTS = 64


async def _peek_first_event(
    stream: Any,
) -> tuple[dict, AsyncIterator[dict]]:
    """Await the first event from a Bedrock stream. Returns (first_event, rest).

    A dedicated daemon reader thread pumps events into an asyncio.Queue via
    call_soon_threadsafe (thread-safe). A stop flag lets the consumer signal
    the reader to exit on disconnect (checked between events), preventing
    thread leaks.

    At most `_STREAM_BUFFER_EVENTS` are in the queue: the reader waits for room
    and so slows the provider read down to the consumer's pace. No event is
    ever dropped: any one of them may be text, the usage block or the end.

    This function does NOT time itself out. `route_stream` wraps the call
    that invokes the provider AND this peek together, under ONE
    `asyncio.wait_for(..., timeout=_FIRST_EVENT_TIMEOUT_S)` (see the comment
    there). A SEPARATE timeout here, stacked on top of that one, would let a
    slow-to-open connection (`_attempt_invoke`'s own `converse_stream` call,
    which can itself take up to the provider client's connect+read timeout
    just to return the stream object) silently add its own delay BEFORE this
    peek's timer even starts — exactly the failover-is-effectively-disabled
    gap #354's review found. On cancellation (the outer timeout firing), the
    `except BaseException` below still signals `stop` so the reader thread
    exits promptly — `asyncio.CancelledError` does not subclass `Exception`
    (Python 3.8+), so a plain `except Exception` would miss it.
    """
    import threading
    import weakref

    loop = asyncio.get_running_loop()
    # Unbounded itself; `room` bounds it, on the reader's side, where waiting is
    # possible. A bounded queue's `put_nowait` raises when full, inside a loop
    # callback, and the item is gone.
    queue: asyncio.Queue = asyncio.Queue()
    room = threading.Semaphore(_STREAM_BUFFER_EVENTS)
    sentinel = object()
    stop = threading.Event()

    # The timeout-first-event fault passes a marker rather than a pre-built
    # generator, so the reader's stop Event can reach the hang loop and reap it
    # promptly once the guard times out (otherwise the reader naps in the shared
    # threadpool and can starve settles / rate-limit checks under load).
    if stream is _HANG_MARKER:
        stream = _never_yields(stop)

    def _put(item):
        while not room.acquire(timeout=0.1):
            if stop.is_set() or loop.is_closed():
                return  # the consumer is gone
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except RuntimeError:
            # Event loop closed (consumer gone) — nothing to deliver to.
            pass

    async def _take():
        item = await queue.get()
        room.release()
        return item

    def _reader():
        try:
            for item in stream:
                if stop.is_set():
                    break
                _put(item)
        except Exception as e:
            _put(e)
        finally:
            _put(sentinel)

    reader_thread = threading.Thread(target=_reader, name="sc-reader", daemon=True)
    reader_thread.start()

    try:
        first = await _take()
    except BaseException:
        stop.set()
        raise
    if first is sentinel:
        raise RuntimeError("Bedrock returned empty stream")
    if isinstance(first, Exception):
        raise first

    async def _rest():
        try:
            while True:
                item = await _take()
                if item is sentinel:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            # Consumer done/abandoned → signal reader to stop on next event.
            stop.set()

    rest = _rest()
    # A consumer that never starts reading never reaches `_rest`'s `finally`.
    weakref.finalize(rest, stop.set)
    return first, rest


async def route_stream(req: RouteRequest) -> RoutedStream:
    """Execute a request through the chain with retry + fallback.

    Returns a RoutedStream with the committed target and event iterator.
    The first event has already been consumed (first-event commit).
    """
    chain = resolve_chain(
        req.alias,
        exclude=req.exclude,
        pin=req.pin,
    )

    attempts: list[AttemptRecord] = []
    deadline = time.monotonic() + _CHAIN_DEADLINE_S
    last_exc: Exception | None = None

    # A cooldown steers to another target. With all of them resting from a
    # throttle it must not refuse; after other failures it still sheds load.
    all_throttled = all(
        _is_cooled_down(t) and (t.model_id, t.region) in _throttled for t in chain.targets)

    def _will_try(t: Target) -> bool:
        return all_throttled or not _is_cooled_down(t)

    for index, target in enumerate(chain.targets):
        if time.monotonic() > deadline:
            break
        if not _will_try(target):
            continue
        # Each target is tried once before any waiting: only the last one waits.
        nowhere_else = not any(_will_try(t) for t in chain.targets[index + 1:])

        for attempt_n in range(1, max(_MAX_RETRIES_PER_TARGET, _THROTTLE_MAX_ATTEMPTS) + 1):
            if time.monotonic() > deadline:
                break

            t0 = time.monotonic()
            try:
                # #354 review: this used to call `_attempt_invoke` (which can
                # itself block for a while just to return the stream object)
                # and THEN start `_peek_first_event`'s own, separate timeout —
                # so a slow-to-open connection could add its own delay before
                # the first-event guard's clock even started, well past what
                # `CHAIN_DEADLINE_SECONDS`'s margin accounts for. Wrapping
                # BOTH steps under ONE `wait_for` means a hang is ALWAYS
                # detected at exactly `_FIRST_EVENT_TIMEOUT_S`, never later —
                # the guarantee `CHAIN_DEADLINE_SECONDS`'s own comment above
                # depends on.
                async def _invoke_and_peek() -> tuple[dict, AsyncIterator[dict]]:
                    if req.fault_spec:
                        from . import fault
                        fault_attempt = fault.next_attempt(req.request_id)
                        fault.maybe_raise_pre_stream(
                            req.fault_spec, req.request_id, fault_attempt, region=target.region
                        )
                        if fault.maybe_hang(req.fault_spec):
                            # Feed _peek_first_event a stream that never yields
                            # a first event, so the real first-event guard (not
                            # an ad-hoc sleep) is what fires. This exercises
                            # the production timeout path: TimeoutError ->
                            # classify -> failover, and chain-exhaustion ->
                            # clean release.
                            return await _peek_first_event(_HANG_MARKER)
                        if fault.maybe_empty_stream(req.fault_spec, fault_attempt):
                            return await _peek_first_event(iter([]))
                        resp = await _attempt_invoke(target, req.payload)
                        return await _peek_first_event(resp.get("stream", iter([])))
                    resp = await _attempt_invoke(target, req.payload)
                    return await _peek_first_event(resp.get("stream", iter([])))

                first_event, rest = await asyncio.wait_for(
                    _invoke_and_peek(), timeout=_FIRST_EVENT_TIMEOUT_S
                )
            except Exception as e:
                latency = int((time.monotonic() - t0) * 1000)
                disposition = classify(e, target)
                if req.on_unknown_cost and not _outcome.refunds_immediately(
                        _outcome.classify_exception(e)):
                    req.on_unknown_cost()
                attempts.append(AttemptRecord(
                    target=target,
                    outcome=disposition.value,
                    error_class=type(e).__name__,
                    latency_ms=latency,
                ))

                if disposition == Disposition.FATAL:
                    raise

                delay = _backoff(attempt_n)
                if (nowhere_else and _is_throttle(e) and attempt_n < _THROTTLE_MAX_ATTEMPTS
                        and time.monotonic() + delay < deadline):
                    await _wait(req, delay)
                    last_exc = e
                    continue

                if disposition == Disposition.FAILOVER:
                    _mark_cooldown(target, throttled=_is_throttle(e))
                    last_exc = e
                    break

                if disposition == Disposition.RETRY_SAME:
                    if attempt_n < _MAX_RETRIES_PER_TARGET:
                        await _wait(req, delay)
                        last_exc = e
                        continue
                    else:
                        _mark_cooldown(target)
                        last_exc = e
                        break
                break
            else:
                latency = int((time.monotonic() - t0) * 1000)
                attempts.append(AttemptRecord(
                    target=target,
                    outcome="success",
                    latency_ms=latency,
                ))

                fault_spec = req.fault_spec

                async def _prepend(first, rest_iter, spec):
                    yield first
                    if spec:
                        from . import fault
                        if fault.should_fail_mid_stream(spec):
                            raise RuntimeError("injected mid-stream failure")
                    async for ev in rest_iter:
                        yield ev

                # P0-14: commit-time breaker snapshot (observational only).
                # This router uses an in-process per-target cooldown map rather
                # than a breaker object, so we report the committed target's
                # cooldown-derived state: "half_open" when the commit required
                # failing over past >=1 earlier attempt (the chain was degraded),
                # else "closed". Routing never reads this back.
                breaker_stage = "half_open" if len(attempts) > 1 else "closed"
                return RoutedStream(
                    target=target,
                    events=_prepend(first_event, rest, fault_spec),
                    attempt_facts=attempts,
                    breaker_stage=breaker_stage,
                )

    if last_exc:
        raise last_exc
    # Every attempt that fails leaves `last_exc`, so here none was made.
    raise _outcome.NothingSent("Chain exhausted with no attempts")
