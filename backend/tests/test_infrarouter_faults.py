"""Tests for fault injection + first-event commit + reader thread cleanup.

Validates the InfraRouter failover path deterministically using the
fault injection hook (the same mechanism used for live testing).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest
from botocore.exceptions import ClientError

from mvp.routing import fault
from mvp.routing.infrarouter import route_stream, _cooldowns
from mvp.routing.types import RouteRequest


@pytest.fixture(autouse=True)
def _enable_faults_and_clean(monkeypatch):
    monkeypatch.setenv("SC_FAULT_INJECTION", "1")
    _cooldowns.clear()
    fault._attempt_counters.clear()
    yield
    _cooldowns.clear()
    fault._attempt_counters.clear()


def _req(fault_spec=None, rid="r1"):
    return RouteRequest(
        alias="us.anthropic.claude-sonnet-4-6",
        payload={"messages": [], "inferenceConfig": {"maxTokens": 20}},
        tenant_id="test",
        request_id=rid,
        fault_spec=fault_spec,
    )


def _mock_stream():
    return iter([
        {"contentBlockDelta": {"delta": {"text": "hi"}}},
        {"messageStop": {"stopReason": "end_turn"}},
    ])


class TestFaultInjectionDisabled:
    def test_fault_noop_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("SC_FAULT_INJECTION", raising=False)
        # 429-pre should be a no-op when injection is disabled
        fault.maybe_raise_pre_stream("429-pre", "r1", 1)  # must not raise


class TestFailover:
    def test_429_attempt_1_only_fails_over(self, monkeypatch):
        from unittest.mock import MagicMock, patch

        call_regions = []

        def mock_client(region):
            call_regions.append(region)
            c = MagicMock()
            c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(fault_spec="429-attempt-1-only"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())
            # Attempt 1 raises 429 (fault), attempt 2 succeeds
            assert any(a.outcome == "failover" for a in routed.attempt_facts)
            assert routed.attempt_facts[-1].outcome == "success"
            assert len(events) == 2

    def test_empty_stream_1_fails_over(self):
        from unittest.mock import MagicMock, patch

        with patch("mvp.routing.infrarouter.bedrock_client") as mock_pool:
            c = MagicMock()
            c.converse_stream.return_value = {"stream": _mock_stream()}
            mock_pool.return_value = c

            async def run():
                routed = await route_stream(_req(fault_spec="empty-stream-1"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())
            # Attempt 1 empty → failover, attempt 2 real stream
            assert any(a.outcome == "failover" for a in routed.attempt_facts)
            assert len(events) == 2

    def test_failover_commits_to_a_DIFFERENT_region(self, monkeypatch):
        """The core failover contract: when the PRIMARY region keeps failing,
        the committed target must be a DIFFERENT (failover) region — not just
        "a failover happened". This is the assertion the older tests omitted
        (Fable review): they retried the same target. Uses a region-aware mock
        (no fault injection) so the real classify → advance-region path runs on
        a genuine ClientError shape.
        """
        from unittest.mock import MagicMock, patch

        from mvp.routing import chains

        # Explicit chain: primary us-east-1 + us-west-2 + us-east-2 (all us-*, so
        # the jurisdiction filter is irrelevant and the chain is deterministic).
        monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
        monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "us-west-2,us-east-2")
        chains.reset_catalog()

        seen_regions: list[str] = []

        def mock_client(region):
            seen_regions.append(region)
            c = MagicMock()
            if region == "us-east-1":
                # Primary throttles on every attempt → FAILOVER to next region.
                c.converse_stream.side_effect = ClientError(
                    {"Error": {"Code": "ThrottlingException", "Message": "rate"}},
                    "ConverseStream",
                )
            else:
                c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(rid="rdiff"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())

        chains.reset_catalog()

        # Committed target is a real failover region, NOT the primary.
        assert routed.target.region != "us-east-1"
        assert routed.target.region in {"us-west-2", "us-east-2"}
        # The primary was actually attempted (and failed over) before commit.
        assert "us-east-1" in seen_regions
        assert any(
            a.outcome == "failover" and a.target.region == "us-east-1"
            for a in routed.attempt_facts
        )
        assert routed.attempt_facts[-1].outcome == "success"
        assert len(events) == 2

    def test_fail_region_spec_targets_only_that_region(self, monkeypatch):
        """The `fail-region-<R>` fault fails ONLY region R, so a real failover to
        a healthy region succeeds — the mechanism the live E2E uses to prove a
        successful cross-region commit (region-agnostic specs can only show
        exhaustion). Here fault injection IS enabled (autouse fixture)."""
        from unittest.mock import MagicMock, patch

        from mvp.routing import chains

        monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
        monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "us-west-2")
        chains.reset_catalog()

        seen: list[str] = []

        def mock_client(region):
            seen.append(region)
            c = MagicMock()
            c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(fault_spec="fail-region-us-east-1", rid="rfr"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())

        chains.reset_catalog()

        # us-east-1 is synthetically unavailable → committed on us-west-2.
        # NOTE: the fault raises BEFORE _attempt_invoke builds the client, so
        # `seen` (populated inside the client factory) only records the region
        # that actually got a client (us-west-2). The us-east-1 attempt is
        # visible in attempt_facts, which is the authoritative record.
        assert routed.target.region == "us-west-2"
        assert seen == ["us-west-2"]
        assert any(
            a.outcome == "failover" and a.target.region == "us-east-1"
            for a in routed.attempt_facts
        )
        assert len(events) == 2

    def test_all_regions_throttle_raises_after_exhausting_chain(self, monkeypatch):
        """If every region fails over, the chain exhausts and the last error is
        raised (fail-closed) rather than committing to nothing."""
        from unittest.mock import MagicMock, patch

        from mvp.routing import chains

        monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
        monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "us-west-2")
        chains.reset_catalog()

        def mock_client(region):
            c = MagicMock()
            c.converse_stream.side_effect = ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "rate"}},
                "ConverseStream",
            )
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                return await route_stream(_req(rid="rexhaust"))

            with pytest.raises(ClientError):
                asyncio.run(run())

        chains.reset_catalog()


class TestFirstEventTimeout:
    def test_timeout_first_event_never_settles_as_success(self, monkeypatch):
        """timeout-first-event: every attempt hangs past the first-event
        guard, so no attempt commits. The chain exhausts and route_stream
        raises (release path), never returning a success stream.

        Regression: the fault used to `asyncio.sleep` and then invoke the real
        Bedrock client, so it produced a *successful* response instead of
        exercising the first-event timeout — the guard was never tested.
        """
        from unittest.mock import MagicMock, patch

        # Shrink the guard so the test is fast; the fault feeds a stream that
        # never yields, so wait_for must time out on every attempt.
        monkeypatch.setattr("mvp.routing.infrarouter._FIRST_EVENT_TIMEOUT_S", 0.5)

        invoked = {"n": 0}

        def mock_client(region):
            invoked["n"] += 1
            c = MagicMock()
            # If the router ever reached a real invoke under this fault, it
            # would get a valid stream — and the test would wrongly pass. It
            # must NOT: the hang path bypasses _attempt_invoke entirely.
            c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(fault_spec="timeout-first-event", rid="hang"))
                # Should not get here; if we do, drain to surface the bug.
                return [e async for e in routed.events]

            with pytest.raises(Exception) as exc:
                asyncio.run(run())
            # The surfaced error is the timeout/last-exc, not a success.
            assert not isinstance(exc.value, StopAsyncIteration)
            # Every attempt classified as failover (timeout), none succeeded.
            # (invoked may be 0 because the hang path never calls the client.)


class TestFirstEventTimeoutSizing:
    """Pins #354: the first-event guard must not be a smaller, independent
    literal than the Bedrock client's own documented silent-stretch
    boundary, and must comfortably cover the real-world evidence that
    surfaced the bug.

    Before the fix, `_FIRST_EVENT_TIMEOUT_S` was a bare `10.0` nothing
    derived from anything else. A long-essay prompt (`max_tokens=4000`)
    measured on live hardware took 20.7s to its first streamed event and
    completed cleanly in 60.6-62.3s with zero exceptions when the identical
    `boto3` `converse_stream` call was issued directly, outside this guard
    — so every attempt through the gateway failed over, retried, and failed
    over again on a call that was never actually broken.
    """

    def test_derived_from_the_bedrock_clients_read_timeout_not_a_separate_literal(self):
        from mvp._bedrock_clients import READ_TIMEOUT_SECONDS
        from mvp.routing.infrarouter import _FIRST_EVENT_TIMEOUT_S

        assert _FIRST_EVENT_TIMEOUT_S == READ_TIMEOUT_SECONDS, (
            "the first-event guard must be derived from "
            "_bedrock_clients.READ_TIMEOUT_SECONDS (the client's own "
            "documented boundary for 'the longest plausible silent stretch "
            "before a first token'), not a second, independently chosen "
            "number that can silently drift shorter than what Bedrock "
            "itself is explicitly allowed to take."
        )

    def test_covers_the_measured_real_world_evidence_with_margin(self):
        from mvp.routing.infrarouter import _FIRST_EVENT_TIMEOUT_S

        # #354, live hardware, 2026-12-22 — see the class docstring.
        measured_first_event_latency_s = 20.7
        assert _FIRST_EVENT_TIMEOUT_S >= 3 * measured_first_event_latency_s, (
            f"_FIRST_EVENT_TIMEOUT_S ({_FIRST_EVENT_TIMEOUT_S}s) leaves "
            "less than a 3x margin over the real-world first-event "
            f"latency ({measured_first_event_latency_s}s) that caused "
            "#354 — a request whose legitimate first token arrives "
            "anywhere near that latency will fail over, retry, and fail "
            "over again."
        )


class TestFrontDoorTimeoutsCoverTheGatewayBudget:
    """Pins #380: PR #375 raised THIS gateway's own first-event guard from
    10s to `READ_TIMEOUT_SECONDS` (120s), but did nothing about whatever is
    in front of the gateway in the real, deployed topology (CloudFront, the
    ALB, API Gateway). Read-only checks against the real account (2026-12-23)
    found the production topology's CloudFront custom origin and the
    internal ALB were BOTH still at their 60s AWS defaults — well under this
    budget — so a legitimate call that went quiet for more than 60s could be
    cut by an intermediary before this gateway's own #375 guard ever got to
    decide anything.

    `READ_TIMEOUT_SECONDS` is duplicated in `iac/lib/_common.ts` as
    `GATEWAY_FIRST_EVENT_BUDGET_SECONDS` — TypeScript cannot import a Python
    constant directly, so, same as `_DEFAULT_FAILOVER_REGIONS` /
    `DEFAULT_FAILOVER_REGIONS` above, each side pins the number it assumes
    and a test on EACH side fails the moment the two drift apart. This is
    the Python side; `iac/test/apigw-entry.test.ts`'s "every hop in front
    of the gateway stays at or above its first-event budget" describe block
    is the TypeScript side, and asserts — against a real `cdk synth --all`
    of the actual production topology — that CloudFront's origin read
    timeout, the internal ALB's idle timeout, and the API Gateway
    integration timeout all stay at or above this number.
    """

    def test_bedrock_read_timeout_matches_the_iac_front_door_budget(self):
        from mvp._bedrock_clients import READ_TIMEOUT_SECONDS

        assert READ_TIMEOUT_SECONDS == 120, (
            f"_bedrock_clients.READ_TIMEOUT_SECONDS changed to {READ_TIMEOUT_SECONDS}. "
            "Update GATEWAY_FIRST_EVENT_BUDGET_SECONDS in iac/lib/_common.ts to match "
            "(and re-check ORIGIN_READ_TIMEOUT_SECONDS against this account's real "
            "CloudFront 'Response timeout per origin' quota, L-AECE9FA7 — raising this "
            "number further widens the #380 gap between the gateway's own guard and "
            "what is in front of it)."
        )


class TestChainDeadlineStaysAheadOfFirstEventTimeout:
    """Pins the failover side of #354's review findings: raising
    `_FIRST_EVENT_TIMEOUT_S` without also raising `CHAIN_DEADLINE_SECONDS`
    would make failover-on-hang dead code — a hang revealed at the new,
    much larger guard would always arrive after the (unrelated, unchanged)
    chain deadline had long passed, so the very next deadline check broke
    out of the loop before a failover attempt could ever start.
    """

    def test_chain_deadline_is_derived_from_first_event_timeout_not_a_bare_literal(self):
        from mvp.routing.infrarouter import CHAIN_DEADLINE_SECONDS, _FIRST_EVENT_TIMEOUT_S

        assert CHAIN_DEADLINE_SECONDS == _FIRST_EVENT_TIMEOUT_S + 2.0, (
            "CHAIN_DEADLINE_SECONDS must be derived from _FIRST_EVENT_TIMEOUT_S "
            "with a fixed per-attempt overhead margin, not an independent "
            "literal that can silently stop covering it the way the old "
            "12.0 (vs. the old 10.0 guard) did once the guard grew to 120.0."
        )
        assert CHAIN_DEADLINE_SECONDS > _FIRST_EVENT_TIMEOUT_S, (
            "if the chain deadline does not stay AHEAD of the first-event "
            "guard, a hang that reveals itself exactly at the guard already "
            "has no budget left to attempt a different target."
        )

    def test_a_hung_primary_region_still_fails_over_to_a_healthy_one(self, monkeypatch):
        """Mechanism check, not just a constant check: GIVEN the derived
        relationship above holds, a target whose connection hangs past the
        first-event guard must still fail over to the next target in the
        chain and commit there — not merely time out and raise. Uses a
        region-aware mock (no fault injection), the same style as
        `test_failover_commits_to_a_DIFFERENT_region`, so the real
        `_peek_first_event` guard and the real deadline check both run.
        """
        from unittest.mock import MagicMock, patch

        from mvp.routing import chains, infrarouter

        # Shrink BOTH constants, preserving the production derivation
        # (chain deadline = first-event timeout + the same fixed margin),
        # so the test is fast without changing what relationship it exercises.
        shrunk_first_event_s = 0.3
        monkeypatch.setattr(infrarouter, "_FIRST_EVENT_TIMEOUT_S", shrunk_first_event_s)
        monkeypatch.setattr(infrarouter, "_CHAIN_DEADLINE_S", shrunk_first_event_s + 2.0)

        monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
        monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "us-west-2")
        chains.reset_catalog()

        def mock_client(region):
            c = MagicMock()
            if region == "us-east-1":
                # Never yields a first event -- a genuinely hung connection,
                # not a raised exception. `_never_yields()`'s own internal
                # hard backstop (shrunk_first_event_s + 2.0) bounds the
                # reader thread even with no `stop` wired through.
                c.converse_stream.return_value = {"stream": infrarouter._never_yields()}
            else:
                c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(rid="rhang"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())

        chains.reset_catalog()

        assert routed.target.region == "us-west-2", (
            "the hung primary must not be where this request committed"
        )
        assert any(
            a.outcome == "failover" and a.target.region == "us-east-1"
            for a in routed.attempt_facts
        ), "the hang must be classified as a failover attempt, not silently dropped"
        assert routed.attempt_facts[-1].outcome == "success"
        assert len(events) == 2

    def test_a_slow_to_open_then_hanging_primary_still_fails_over(self, monkeypatch):
        """Round-3 review (#354): the test above feeds a stream that is
        already "open" (converse_stream returns immediately) and only then
        hangs. That exercises the margin's own fixed overhead, but does
        NOT exercise what `route_stream`'s round-3 fix actually changed —
        whether time spent INSIDE `_attempt_invoke` (i.e. inside
        `converse_stream` itself, before a stream object even exists)
        counts against `_FIRST_EVENT_TIMEOUT_S` or is free, unbounded time
        tacked on BEFORE that guard's own clock starts.

        Values are chosen so the two possible designs disagree on the
        outcome, not just on timing: with `_FIRST_EVENT_TIMEOUT_S = 1.0`
        and `_CHAIN_DEADLINE_S = 1.5`, a primary whose `converse_stream`
        itself blocks for 0.8s before returning a stream that then never
        yields --
          - the PRE-round-3 design (two independent timers: an unbounded
            `_attempt_invoke` followed by `_peek_first_event`'s own,
            separate `wait_for(_FIRST_EVENT_TIMEOUT_S)`) only discovers the
            hang at 0.8 + 1.0 = 1.8s -- past the 1.5s chain deadline, so
            the very next deadline check breaks out of the `for target`
            loop WITHOUT ever attempting the healthy second target;
          - the round-3 design (one `wait_for(_invoke_and_peek(),
            timeout=_FIRST_EVENT_TIMEOUT_S)` wrapping the invoke AND the
            peek together) discovers the hang at exactly 1.0s -- still
            inside the 1.5s deadline -- and fails over.

        This is the test the round-3 review asked for: a regression test
        that would have failed against the pre-round-3 code, not merely
        one that happens to still pass under both.
        """
        from unittest.mock import MagicMock, patch

        from mvp.routing import chains, infrarouter

        shrunk_first_event_s = 1.0
        slow_open_s = 0.8  # time converse_stream() itself blocks before returning
        monkeypatch.setattr(infrarouter, "_FIRST_EVENT_TIMEOUT_S", shrunk_first_event_s)
        monkeypatch.setattr(infrarouter, "_CHAIN_DEADLINE_S", shrunk_first_event_s + 0.5)

        monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
        monkeypatch.setenv("STRATOCLAVE_FAILOVER_REGIONS", "us-west-2")
        chains.reset_catalog()

        def slow_then_hang(**_kwargs):
            time.sleep(slow_open_s)
            return {"stream": infrarouter._never_yields()}

        def mock_client(region):
            c = MagicMock()
            if region == "us-east-1":
                c.converse_stream.side_effect = slow_then_hang
            else:
                c.converse_stream.return_value = {"stream": _mock_stream()}
            return c

        with patch("mvp.routing.infrarouter.bedrock_client", side_effect=mock_client):
            async def run():
                routed = await route_stream(_req(rid="rslowhang"))
                events = [e async for e in routed.events]
                return routed, events

            routed, events = asyncio.run(run())

        chains.reset_catalog()

        assert routed.target.region == "us-west-2", (
            "a primary that is slow to open its stream, and then hangs, "
            "must still fail over to the healthy second target -- it must "
            "not consume so much of the chain deadline opening the "
            "connection that no attempt at the second target is ever made"
        )
        assert any(
            a.outcome == "failover" and a.target.region == "us-east-1"
            for a in routed.attempt_facts
        ), "the slow-then-hung primary must be classified as a failover attempt"
        assert routed.attempt_facts[-1].outcome == "success"
        assert len(events) == 2


class TestFirstEventCommit:
    def test_mid_stream_failure_no_retry(self):
        """500-mid-stream: after first event committed, error propagates,
        NO failover to another target."""
        from unittest.mock import MagicMock, patch

        with patch("mvp.routing.infrarouter.bedrock_client") as mock_pool:
            c = MagicMock()
            c.converse_stream.return_value = {"stream": _mock_stream()}
            mock_pool.return_value = c

            async def run():
                routed = await route_stream(_req(fault_spec="500-mid-stream"))
                events = []
                with pytest.raises(RuntimeError, match="mid-stream"):
                    async for e in routed.events:
                        events.append(e)
                return routed, events

            routed, events = asyncio.run(run())
            # Committed on first event, only ONE success attempt (no retry)
            assert routed.attempt_facts[-1].outcome == "success"
            assert sum(1 for a in routed.attempt_facts if a.outcome == "success") == 1
            # First event was delivered before the mid-stream failure
            assert len(events) == 1


class TestReaderThreadCleanup:
    def test_reader_thread_stops_on_consumer_abandon(self):
        """When the consumer abandons the stream, the reader thread exits."""
        from unittest.mock import MagicMock, patch

        baseline = sum(1 for t in threading.enumerate() if t.name == "sc-reader")

        def slow_stream():
            for i in range(1000):
                time.sleep(0.01)
                yield {"contentBlockDelta": {"delta": {"text": str(i)}}}

        with patch("mvp.routing.infrarouter.bedrock_client") as mock_pool:
            c = MagicMock()
            c.converse_stream.return_value = {"stream": slow_stream()}
            mock_pool.return_value = c

            async def run():
                routed = await route_stream(_req(rid="cleanup"))
                agen = routed.events.__aiter__()
                # Consume only 2 events then abandon
                await agen.__anext__()
                await agen.__anext__()
                await agen.aclose()

            asyncio.run(run())
            # Give the reader a moment to observe the stop flag
            time.sleep(0.2)
            after = sum(1 for t in threading.enumerate() if t.name == "sc-reader")
            # Reader threads should not accumulate (daemon + stop flag)
            assert after <= baseline + 1
