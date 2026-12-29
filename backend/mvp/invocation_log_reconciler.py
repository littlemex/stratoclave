"""Reconcile a RETAINED pool hold against Bedrock's own model invocation log.

`docs/design/charge-loss.md` section 6b measured this end to end: a Converse
call abandoned on a client read timeout was retrieved from the invocation log
**by the `sc_attempt_id` marker alone** (`provider_outcome.attempt_request_metadata`,
stamped on every provider call before it is sent) and carried the exact token
counts the account was billed — `in 22 / out 1,493` — delivered 35-41 s after the
call (n=2). A stream the consumer closed after two events turned up with
`in 0 / out 0`: two independent instruments (the log record and the CloudWatch
`AWS/Bedrock` counters) agreeing it produced nothing, which needs no policy
guess.

Prerequisite, entirely the operator's own AWS account configuration, which this
gateway cannot turn on for them: Bedrock **model invocation logging**
(https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html)
delivering to a CloudWatch Logs log group. Text (prompt/completion) delivery is
NOT required — only `requestMetadata` and the `input`/`output` token-count
fields are read here, the same "metadata only" mode section 6b measured against.
`STRATOCLAVE_INVOCATION_LOG_GROUP` names that log group; `policy == "reconcile"`
with it unset finds nothing, by design (`log_group()` returns `None` and
`reconcile` returns `None` without ever calling AWS), which the caller must read
as "no evidence", not as "zero cost".

What this module deliberately is NOT:

- **Not a poll.** It is called once per sweep tick, for holds already old enough
  that a record could plausibly exist (`min_age_seconds` in the resolution
  settings, kept at or above the measured delivery-lag floor below). A hold with
  no record yet is simply tried again on the next sweep.
- **Not Cost Explorer or CUR.** Neither carries a per-request identifier
  (`docs/MEASUREMENTS.md` finding 3); CloudWatch metrics are account/model/minute
  aggregates, not per-attempt. The invocation log is the only AWS-documented
  source that can be keyed by this gateway's own marker, which is why this reads
  CloudWatch Logs Insights and nothing else.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from core.logging import get_logger

logger = get_logger(__name__)

LOG_GROUP_ENV = "STRATOCLAVE_INVOCATION_LOG_GROUP"
REGION_ENV = "STRATOCLAVE_INVOCATION_LOG_REGION"

#: Measured floor (charge-loss.md section 6b, n=2): 35-41 s. A hold younger than
#: this has no chance of a record existing yet, so querying it would be pure
#: waste on a path that runs on every sweep tick. This is a FLOOR from two
#: observations, not a guarantee; `docs/design/charge-loss.md` section 4's
#: staleness-canary discipline applies to it the same way it applies to the
#: billing-policy rows this reconciler feeds — re-measure before trusting it at
#: a materially different number.
MEASURED_DELIVERY_LAG_FLOOR_SECONDS = 41

#: How far back a query looks for the record. Generous: delivery lag is measured
#: in seconds, but a hold can go un-swept for longer than that (traffic-driven
#: sweep cadence), and a record found late is still a record.
_QUERY_LOOKBACK_SECONDS = 7 * 24 * 3600

#: CloudWatch Logs Insights queries are asynchronous; this bounds how long one
#: sweep tick will wait for a single hold's query, not how long the overall
#: sweep may take across many holds. Both pulled from the same "a reaper never
#: blocks the request driving it for long" discipline `_pipeline.py` already
#: applies to DynamoDB calls on this path.
_QUERY_TIMEOUT_SECONDS = 8
_QUERY_POLL_INTERVAL_SECONDS = 1


@dataclass(frozen=True)
class ReconciledOutcome:
    """What the invocation log record for one attempt actually says.

    `input_tokens`/`output_tokens` are the fields the log schema names
    `input.inputTokenCount`/`output.outputTokenCount` — the same counters
    `docs/MEASUREMENTS.md` pins as the billing-relevant instrument, not
    `Invocations`. Both fields present and zero IS evidence (a rejected or
    closed-before-any-output call); this type is only ever constructed when a
    record was actually found, so there is no "evidence of nothing" case here —
    that is `None` from `reconcile`, read by the caller as "retry next sweep"."""

    input_tokens: int
    output_tokens: int
    model_id: Optional[str]


def log_group() -> Optional[str]:
    """The invocation log group `reconcile` reads, or `None` if unconfigured."""
    return os.getenv(LOG_GROUP_ENV) or None


def _region() -> str:
    return os.getenv(REGION_ENV) or os.getenv("AWS_REGION") or "us-east-1"


def _client():
    # Mirrors `_bedrock_clients.py`'s explicit timeouts: a hung Logs Insights
    # call must not pin a reaper thread for an unbounded duration. One attempt
    # only — a retry belongs to the next sweep tick, not to this call, the same
    # "the transport makes exactly one attempt" rule `charge-loss.md` section 3
    # applies to the Bedrock calls this reconciler is cleaning up after.
    return boto3.client(
        "logs",
        region_name=_region(),
        config=Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 1}),
    )


def _field(row: list[dict[str, str]], name: str) -> Optional[str]:
    for entry in row:
        if entry.get("field") == name:
            return entry.get("value")
    return None


def _run_insights_query(
    client: Any, *, group: str, attempt_marker: str, since_epoch: int, until_epoch: int
) -> Optional[list[list[dict[str, str]]]]:
    """Run the Insights query and wait (bounded) for its result.

    `None` on any failure, timeout or non-"Complete" terminal status — all of
    which the caller treats identically to "no record found", never as an error
    that should stop the sweep (the same `except Exception` discipline the rest
    of the reaper applies on this path)."""
    # Single-quoted string literal inside the query; attempt_marker is always a
    # gateway-minted hold id (`str(uuid.uuid4())`, checked by
    # `provider_outcome.marker_value_ok`'s character class before it is ever
    # sent as `requestMetadata`), so it cannot itself contain a quote.
    query = (
        "fields @timestamp, requestMetadata.sc_attempt_id, "
        "input.inputTokenCount, output.outputTokenCount, modelId "
        f"| filter requestMetadata.sc_attempt_id = '{attempt_marker}' "
        "| sort @timestamp desc | limit 1"
    )
    started = client.start_query(
        logGroupName=group, startTime=since_epoch, endTime=until_epoch, queryString=query,
    )
    query_id = started["queryId"]
    deadline = time.monotonic() + _QUERY_TIMEOUT_SECONDS
    while True:
        resp = client.get_query_results(queryId=query_id)
        status = resp.get("status")
        if status == "Complete":
            return resp.get("results") or []
        if status in ("Failed", "Cancelled", "Timeout"):
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(_QUERY_POLL_INTERVAL_SECONDS)


def reconcile(
    *, attempt_marker: Optional[str], age_seconds: Optional[int], now_epoch: Optional[int] = None,
) -> Optional[ReconciledOutcome]:
    """The invocation log's own record for one attempt, or `None` for "no evidence yet".

    `None` is returned, never guessed around, when: invocation logging is not
    configured (`log_group()` is unset); there is no marker to search by (a hold
    written before this marker shipped, or whose correlation was dropped —
    `provider_outcome.attempt_request_metadata`'s own degradation path);
    `age_seconds` has not reached the measured delivery-lag floor yet; the query
    itself failed or timed out; or it completed with no matching row. The caller
    (`mvp._pipeline`) reads every one of these the same way: this hold is tried
    again on a later sweep, under `reconcile_fallback` or simply next time."""
    group = log_group()
    if not group or not attempt_marker:
        return None
    if age_seconds is not None and age_seconds < MEASURED_DELIVERY_LAG_FLOOR_SECONDS:
        return None
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    try:
        client = _client()
        rows = _run_insights_query(
            client, group=group, attempt_marker=attempt_marker,
            since_epoch=max(0, now - _QUERY_LOOKBACK_SECONDS), until_epoch=now,
        )
    except (ClientError, BotoCoreError, KeyError) as exc:
        logger.warning(
            "invocation_log_reconcile_query_failed", attempt_marker=attempt_marker,
            error=str(exc),
        )
        return None
    if not rows:
        return None
    row = rows[0]
    in_raw = _field(row, "input.inputTokenCount")
    out_raw = _field(row, "output.outputTokenCount")
    if in_raw is None and out_raw is None:
        # A row with neither field present is not the shape this reads — e.g. a
        # schema this module was not written against. Safer to report "no
        # evidence" than to charge or release from a row we did not understand.
        return None
    try:
        input_tokens = max(int(float(in_raw)), 0) if in_raw is not None else 0
        output_tokens = max(int(float(out_raw)), 0) if out_raw is not None else 0
    except (TypeError, ValueError):
        return None
    return ReconciledOutcome(
        input_tokens=input_tokens, output_tokens=output_tokens,
        model_id=_field(row, "modelId"),
    )
