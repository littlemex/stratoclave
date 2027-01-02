"""`POST /v1/embeddings`, OpenAI-compatible (#524).

One reservation covers the whole request, which fans out into one provider call
per input and ends its hold once. A self-hosted model (#525) gets one input per
call too: TEI computes a whole batch before it reports one input's error.

  - every call succeeded: charged the input tokens the provider reported;
  - some did: the request fails and returns no vectors, and what ran is charged;
  - none did, all refused or never sent: everything is released.

A call that departed and whose outcome was never seen is charged its own upper
bound (released instead when `STRATOCLAVE_UNOBSERVED_HOLDS` is off). A call that
succeeded without reporting usage is always charged its bound. Both flag the usage
record. Calls never sent cost nothing.

There is no model fallback, ever: vectors of different models are not comparable.
Neither inputs nor vectors are stored or logged.

A task killed mid-request records nothing here: its hold is left to the reaper.
Clients have no idempotency key on this route, so their retry is a new charge;
that is why a failure after anything was sent carries `x-should-retry: false`.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import struct
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, Optional

from botocore.config import Config
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from core.logging import get_logger

from . import _money
from . import provider_outcome as _outcome
from ._bedrock_clients import bedrock_runtime_client
from ._pipeline import release_pool, reserve_credit_for_model, settle_reservation_and_log
from .authz import require_permission
from .deps import AuthenticatedUser, extract_model_pin, get_request_context
from .embedding_providers import build_body, input_token_bound, parse_response
from .models import resolve_model
from .observability.context import RequestContext, response_headers
from .serving import tei, vllm
from .task_tag import asserted as _asserted_task_tag

logger = get_logger(__name__)
router = APIRouter(tags=["mvp-embeddings"])

MAX_INPUTS = 256
MAX_TOTAL_BYTES = 1024 * 1024

#: Concurrent provider calls of one request, and concurrent requests of this
#: process and of one tenant in it. Over either, the request is refused at once.
REQUEST_CONCURRENCY = 8
PROCESS_REQUESTS = 8
TENANT_REQUESTS = 2

#: Self-hosted models have their own, smaller limits and workers, so a slow CPU
#: endpoint cannot use up the Bedrock ones.
SELF_HOSTED_REQUEST_CONCURRENCY = 2
SELF_HOSTED_PROCESS_REQUESTS = 4

# The CDN gives up on the origin at 120 s, so the whole request is held to less.
TOTAL_BUDGET_SECONDS = 100
CONNECT_TIMEOUT_SECONDS = 3
# Per socket read, not per call.
READ_TIMEOUT_SECONDS = 30
SETTLE_MARGIN_SECONDS = 10
SUBMIT_CUTOFF_SECONDS = (TOTAL_BUDGET_SECONDS - CONNECT_TIMEOUT_SECONDS
                         - READ_TIMEOUT_SECONDS - SETTLE_MARGIN_SECONDS)

#: A throttled call cost nothing, so it alone is retried, on the same model. The
#: account's limit is per minute, so the waits grow to seconds; none is started
#: that would end past the submit cutoff.
THROTTLE_RETRIES = 5
THROTTLE_BACKOFF_SECONDS = 1.0
THROTTLE_BACKOFF_CAP_SECONDS = 8.0

USAGE_NOT_REPORTED = "embeddings_usage_not_reported"
USAGE_EXCEEDS_BOUND = "embeddings_usage_exceeds_bound"
OUTCOME_UNKNOWN = "embeddings_call_outcome_unknown"

_clock = time.monotonic
_sleep = time.sleep

_POOL_SIZE = PROCESS_REQUESTS * REQUEST_CONCURRENCY
_executor = ThreadPoolExecutor(max_workers=_POOL_SIZE, thread_name_prefix="embeddings")
_self_hosted_executor = ThreadPoolExecutor(
    max_workers=SELF_HOSTED_PROCESS_REQUESTS * SELF_HOSTED_REQUEST_CONCURRENCY,
    thread_name_prefix="embeddings-selfhosted")
_clients: dict[str, Any] = {}
_clients_lock = threading.Lock()


def _client(region: str):
    with _clients_lock:
        if region not in _clients:
            _clients[region] = bedrock_runtime_client(region, config=Config(
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                read_timeout=READ_TIMEOUT_SECONDS,
                retries={"total_max_attempts": 1, "mode": "standard"},
                max_pool_connections=_POOL_SIZE,
            ))
        return _clients[region]


class _Slots:
    """Non-blocking per-process and per-tenant request slots."""

    def __init__(self, *, process: int, tenant: int) -> None:
        self._process, self._tenant = process, tenant
        self._held: dict[str, int] = {}
        self._lock = threading.Lock()

    def acquire(self, tenant_id: str) -> bool:
        with self._lock:
            mine = self._held.get(tenant_id, 0)
            if mine >= self._tenant or sum(self._held.values()) >= self._process:
                return False
            self._held[tenant_id] = mine + 1
            return True

    def release(self, tenant_id: str) -> None:
        with self._lock:
            left = self._held.get(tenant_id, 0) - 1
            if left > 0:
                self._held[tenant_id] = left
            else:
                self._held.pop(tenant_id, None)


_slots = _Slots(process=PROCESS_REQUESTS, tenant=TENANT_REQUESTS)
_self_hosted_slots = _Slots(process=SELF_HOSTED_PROCESS_REQUESTS, tenant=TENANT_REQUESTS)


class EmbeddingsRequest(BaseModel):
    """`input` is deliberately untyped: a typed list makes the validator visit and
    report every bad element of a million-element token array."""

    model_config = ConfigDict(extra="forbid", strict=True)

    model: str
    input: Any = None
    encoding_format: Optional[str] = None
    dimensions: Optional[int] = None
    input_type: Optional[str] = None
    # OpenAI's end-user tag. Accepted, not forwarded, not stored: it does not
    # change a vector.
    user: Optional[str] = None


def _error(status: int, message: str, *, type: str = "invalid_request_error",
           code: Optional[str] = None, headers: Optional[dict] = None,
           extra: Optional[dict] = None) -> JSONResponse:
    body = {**(extra or {}), "message": message, "type": type, "code": code}
    return JSONResponse({"error": body}, status_code=status, headers=headers)


class _Refused(Exception):
    def __init__(self, message: str, code: str = "invalid_value") -> None:
        self.response = _error(400, message, code=code)


def _texts(value: Any, max_chars: int) -> tuple[list[str], int]:
    """The inputs and their total UTF-8 bytes, or `_Refused` at the first bad one."""
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items:
        raise _Refused("input must be a string or a non-empty array of strings")
    if len(items) > MAX_INPUTS:
        raise _Refused(f"input has more than {MAX_INPUTS} items", "too_many_inputs")
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item:
            raise _Refused(
                f"input[{index}] must be a non-empty string; token arrays are not supported")
        if len(item) > max_chars:
            raise _Refused(f"input[{index}] exceeds {max_chars} characters", "input_too_long")
        try:
            total += len(item.encode("utf-8"))
        except UnicodeEncodeError:
            raise _Refused(f"input[{index}] is not valid Unicode") from None
        if total > MAX_TOTAL_BYTES:
            raise _Refused(f"input exceeds {MAX_TOTAL_BYTES} bytes in total", "input_too_large")
    return items, total


@dataclass
class _Call:
    """What one input's provider call came to. The default is "never sent"."""

    sent: bool = False
    vector: Optional[list] = None
    tokens: Optional[int] = None   # as reported
    succeeded: bool = False
    state: Optional[str] = None    # `provider_outcome` state of a failure
    error_code: str = ""
    timed_out: bool = False
    #: Charge no more than the bound, whatever is reported.
    capped: bool = False

    @property
    def unknown(self) -> bool:
        return self.state is not None and not _outcome.refunds_immediately(self.state)

    @property
    def ok(self) -> bool:
        return self.succeeded and self.vector is not None


def _backed_off(attempt: int, cutoff: float, failed: threading.Event) -> bool:
    """Wait before retrying a throttled call. False when it must not be retried."""
    if attempt == THROTTLE_RETRIES:
        return False
    ceiling = min(THROTTLE_BACKOFF_CAP_SECONDS, THROTTLE_BACKOFF_SECONDS * 2 ** attempt)
    delay = random.uniform(ceiling / 2, ceiling)
    if _clock() + delay >= cutoff:
        return False
    _sleep(delay)
    # The request has failed meanwhile: what this call would return is thrown
    # away, so it is not paid for.
    return not failed.is_set()


def _call_one(call: _Call, *, client, model_id: str, body: bytes, dimensions: int,
              metadata: Optional[str], hold: _money.Hold, cutoff: float,
              failed: threading.Event) -> None:
    """One input's call, recorded on `call` as it goes: from the moment it departs
    it reads as unknown until the provider answers."""
    for attempt in range(THROTTLE_RETRIES + 1):
        if _clock() >= cutoff:
            return
        kwargs = {"modelId": model_id, "body": body,
                  "contentType": "application/json", "accept": "application/json"}
        if metadata:
            kwargs["requestMetadata"] = metadata
        hold.provider_call_starting()
        call.sent, call.state, call.error_code = True, _outcome.SUBMITTED_UNSETTLED, ""
        try:
            response = client.invoke_model(**kwargs)
        except Exception as exc:  # noqa: BLE001 — classified, never re-raised.
            call.state = _outcome.classify_exception(exc)
            error = getattr(exc, "response", None)
            call.error_code = str((error or {}).get("Error", {}).get("Code", ""))
            call.timed_out = "Timeout" in type(exc).__name__
            if (call.error_code != "ThrottlingException"
                    or not _backed_off(attempt, cutoff, failed)):
                return
            continue
        call.state, call.succeeded = None, True
        try:
            call.vector, call.tokens = parse_response(response["body"].read(), dimensions)
        except Exception:  # noqa: BLE001 — answered, but unreadable: no usage.
            pass
        return


def _call_self_hosted(call: _Call, *, entry, body: str, metadata: Optional[dict],
                      hold: _money.Hold, cutoff: float, failed: threading.Event) -> None:
    """`_call_one` for a TEI endpoint. A refusal is recorded under the Bedrock
    code of the same meaning, which is what the ending and the log read."""
    call.capped = True
    for attempt in range(THROTTLE_RETRIES + 1):
        if _clock() >= cutoff:
            return
        hold.provider_call_starting()
        call.sent, call.state, call.error_code = True, _outcome.SUBMITTED_UNSETTLED, ""
        try:
            call.vector, call.tokens = tei.embed(entry, body, marker=metadata)
        except tei.Unreadable:
            pass  # Computed, but nothing to use: charged as unreported.
        except tei.TeiError as exc:
            call.state = _outcome.classify_http_status(exc.status_code)
            if exc.status_code in (400, 413, 422):
                call.error_code = "ValidationException"
            if exc.status_code != 429:
                return
            call.error_code = "ThrottlingException"
            if not _backed_off(attempt, cutoff, failed):
                return
            continue
        except Exception as exc:  # noqa: BLE001 — classified, never re-raised.
            call.state = _outcome.classify_exception(exc)
            call.timed_out = isinstance(exc, httpx.TimeoutException)
            return
        call.state, call.succeeded = None, True
        return


def _fan_out(bodies: list, calls: list[_Call], *, call_one=None, executor=None,
             concurrency: Optional[int] = None, **call_args) -> None:
    """One call per body, at most `concurrency` at a time. Stops submitting
    at the first failure or the cutoff, and always waits for what it submitted."""
    running: dict = {}
    next_index, failed = 0, threading.Event()
    cutoff = call_args["cutoff"]
    try:
        while True:
            while (not failed.is_set() and next_index < len(bodies)
                   and len(running) < (concurrency or REQUEST_CONCURRENCY)
                   and _clock() < cutoff):
                future = (executor or _executor).submit(
                    call_one or _call_one, calls[next_index], body=bodies[next_index],
                    failed=failed, **call_args)
                running[future] = next_index
                next_index += 1
            if not running:
                return
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                index = running.pop(future)
                future.result()
                if not calls[index].ok:
                    failed.set()
    finally:
        # A cancelled one was never sent. Wait for the rest before anyone settles.
        wait([f for f in running if not f.cancel()])


def _charge(calls: list[_Call], bounds: list[int]) -> tuple[int, Optional[str]]:
    """`(input tokens to charge, why any of them is a bound rather than a report)`."""
    hold_unknown = _outcome.unobserved_holds_enforced()
    total, reason = 0, None
    for call, bound in zip(calls, bounds):
        if call.succeeded:
            if call.tokens is None:
                total, reason = total + bound, reason or USAGE_NOT_REPORTED
            elif call.capped and call.tokens > bound:
                total, reason = total + bound, reason or USAGE_EXCEEDS_BOUND
            else:
                total += call.tokens
        elif call.unknown and hold_unknown:
            total, reason = total + bound, OUTCOME_UNKNOWN
    return total, reason


def _end(hold: _money.Hold, calls: list[_Call], bounds: list[int], complete: bool) -> int:
    """End the reservation, once. Returns the input tokens charged."""
    total, reason = _charge(calls, bounds)
    # With unobserved holds off an unknown call is not charged, but a key's own cap
    # still keeps its bound (#347): hanging up must not be a way to get it back.
    key_extra = 0 if _outcome.unobserved_holds_enforced() else sum(
        bound for call, bound in zip(calls, bounds) if call.unknown)
    if total or key_extra or any(c.succeeded for c in calls):
        ending = hold.claim_settle(
            _money.Usage(input_tokens=total, output_tokens=0),
            status="completed" if complete else "partial_failure",
            bounded_reason=reason, key_extra_input_tokens=key_extra,
            request_status=None if complete else "failed")
    elif any(c.sent for c in calls):
        ending = hold.claim_unobserved(state=_outcome.REJECTED_PRE_INFERENCE)
    else:
        ending = hold.claim_unobserved(state=_outcome.NOT_SUBMITTED)
    _money.run_ending(ending)
    return total


def _reported_failure(calls: list[_Call]) -> Optional[tuple[int, _Call]]:
    """The failed input the caller and the log are told about: one that ran and was
    not throttled if there is one, so that an invalid input is not hidden behind a
    429 that invites a retry; otherwise the first. None when every call was ok."""
    failed = [(i, c) for i, c in enumerate(calls) if not c.ok]
    return next((f for f in failed
                 if f[1].sent and f[1].error_code != "ThrottlingException"),
                failed[0] if failed else None)


def _log_failure(calls: list[_Call], *, hold_id: Optional[str], tenant_id: str,
                 request_id: str) -> None:
    """One line per failed request. Codes and counts only: never the provider's
    message, which can quote the input."""
    found = _reported_failure(calls)
    if found is None:
        # Every call was ok and we failed afterwards.
        error_code, state = None, "failed_after_calls"
    else:
        call = found[1]
        error_code = call.error_code or None
        state = call.state or ("unusable_response" if call.sent
                               else _outcome.NOT_SUBMITTED)
    logger.warning(
        "embeddings_request_failed",
        error_code=error_code,
        state=state,
        inputs=len(calls),
        sent=sum(c.sent for c in calls),
        succeeded=sum(c.succeeded for c in calls),
        unknown=sum(c.unknown for c in calls),
        hold_id=hold_id, tenant_id=tenant_id, request_id=request_id,
    )


def _failure(calls: list[_Call]) -> tuple[int, str, str, str]:
    """`(status, type, code, message)` for the `_reported_failure`. The provider's
    own error text is never forwarded: it can quote the request."""
    found = _reported_failure(calls)
    if found is not None:
        index, call = found
        where = f"input[{index}]"
        if call.error_code == "ValidationException":
            return (400, "invalid_request_error", "provider_rejected_input",
                    f"the model refused {where}; it may exceed the model's token limit")
        if call.error_code == "ThrottlingException":
            return 429, "rate_limit_error", "provider_throttled", f"{where} was throttled"
        if call.timed_out or not call.sent:
            return (504, "api_error", "deadline_exceeded",
                    f"{where} was not answered within the time limit")
        return 502, "api_error", "provider_error", f"the provider call for {where} failed"
    return 500, "api_error", "internal_error", "the request failed"


def _render(*, model: str, calls: list[_Call], tokens: int, encoding: str,
            headers: dict) -> Response:
    def vector(values: list):
        if encoding == "float":
            return values
        return base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode("ascii")

    return JSONResponse({
        "object": "list",
        "data": [{"object": "embedding", "index": i, "embedding": vector(c.vector)}
                 for i, c in enumerate(calls)],
        "model": model,
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }, headers=headers)


def _entry_clock() -> float:
    """Resolved first, so the time budget runs from request entry."""
    return _clock()


@router.post("/v1/embeddings")
def create_embeddings(
    body: EmbeddingsRequest,
    request: Request,
    started: float = Depends(_entry_clock),
    user: AuthenticatedUser = Depends(require_permission("messages:send")),
    ctx: RequestContext = Depends(get_request_context),
):
    try:
        entry = resolve_model(body.model) if body.model else None
    except ValueError as exc:
        return _error(400, str(exc), code="invalid_model")
    if entry is None:
        return _error(400, "model is required", code="invalid_model")
    if (entry.kind != "embedding" or entry.served_by not in ("bedrock", "vllm")
            or entry.virtual):
        return _error(400, f"model '{body.model}' is not an embedding model",
                      code="invalid_model")
    pin = extract_model_pin(request)
    if pin:
        try:
            pinned = resolve_model(pin)
        except ValueError:
            pinned = None
        if pinned is not entry:
            return _error(400, "a model pin may not change an embedding model",
                          code="invalid_model_pin")

    spec = entry.embedding
    encoding = body.encoding_format or "float"
    if encoding not in ("float", "base64"):
        return _error(400, "encoding_format must be float or base64", code="invalid_value")
    dimensions = (spec.default_dimensions if body.dimensions is None else body.dimensions)
    if dimensions not in spec.dimensions:
        return _error(400, f"dimensions must be one of {list(spec.dimensions)}",
                      code="unsupported_dimensions")
    if spec.input_types is None and body.input_type is not None:
        return _error(400, f"model '{body.model}' takes no input_type",
                      code="unsupported_parameter")
    if spec.input_types is not None and body.input_type not in spec.input_types:
        return _error(400, f"input_type is required, one of {list(spec.input_types)}",
                      code="invalid_input_type")
    try:
        texts, total_bytes = _texts(body.input, spec.max_chars_per_input)
    except _Refused as refused:
        return refused.response

    self_hosted = entry.served_by == "vllm"
    # The reservation path checks servability only for pins and cascades.
    if self_hosted and not vllm.endpoint_is_servable(entry.endpoint_key):
        return _error(400, f"model '{body.model}' is not available", code="invalid_model")
    slots = _self_hosted_slots if self_hosted else _slots
    if not slots.acquire(user.org_id):
        return _error(429, "too many embedding requests in progress; retry shortly",
                      type="rate_limit_error", code="embeddings_busy",
                      headers={"retry-after": "1"})
    try:
        return _serve(
            body=body, user=user, ctx=ctx, entry=entry, texts=texts,
            total_bytes=total_bytes, dimensions=dimensions, encoding=encoding,
            cutoff=started + SUBMIT_CUTOFF_SECONDS)
    finally:
        slots.release(user.org_id)


def _open_hold(**kwargs) -> _money.Hold:
    """The reservation this route took, as the object that owns ending it."""
    return _money.Hold(
        settle=lambda **kw: settle_reservation_and_log(**kw),
        release=lambda ctx: release_pool(ctx),
        **kwargs,
    )


def _serve(*, body, user, ctx, entry, texts, total_bytes, dimensions, encoding, cutoff):
    # Everything that can fail on our side happens before money moves.
    self_hosted = entry.served_by == "vllm"
    client = None if self_hosted else _client(entry.bedrock_region)
    bodies = [build_body(text, dimensions) for text in texts]
    bounds = [input_token_bound(text, entry.embedding) for text in texts]
    headers = response_headers(ctx)
    if self_hosted:
        spec = entry.embedding
        # The server refuses a longer input (`verify`), so none can bill more.
        bounds = [min(b, spec.max_input_tokens) for b in bounds]
        # What the endpoint can finish in the time, shared by this process's slots.
        limit = (spec.tokens_per_second * SUBMIT_CUTOFF_SECONDS
                 // SELF_HOSTED_PROCESS_REQUESTS)
        if sum(bounds) > limit:
            return _error(400, f"input is too large for this model: at most {limit} "
                               f"estimated tokens per request", code="input_too_large",
                          headers=headers)
        if not tei.verify(entry):
            return _error(503, "the model's endpoint is not ready", type="api_error",
                          code="embeddings_endpoint_unverified", headers=headers)
    bound = sum(bounds)
    # The sound bound is priced from `input_bytes + extra_input_tokens`, so a
    # bound capped below the byte count has to cap `input_bytes` with it.
    sized_bytes = min(total_bytes, bound)
    digest = hashlib.sha256()
    digest.update(entry.bedrock_model_id.encode())
    for item in bodies:
        digest.update(len(item).to_bytes(8, "big"))
        digest.update(item)

    try:
        context = reserve_credit_for_model(
            user, bound, model_name=body.model, input_tokens_est=bound,
            max_output_tokens=0, request_id=ctx.request_id,
            task_tag=ctx.task_tag, task_tag_source=ctx.task_tag_source,
            input_bytes=sized_bytes, extra_input_tokens=bound - sized_bytes,
            payload_hash=digest.hexdigest(), no_fallback=True,
            require_exact_rate=True, force_strict_bound=True,
            require_nonzero_input_rate=self_hosted,
        )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        reason = detail.get("reason")
        return _error(
            exc.status_code, detail.get("message") or reason or "the request was refused",
            type=detail.get("type") or "api_error", code=reason,
            headers={**headers, **(exc.headers or {})}, extra=detail)

    hold = _open_hold(
        user=user, tenants_repo=context, reservation=bound,
        model_id=entry.bedrock_model_id, requested_model=body.model,
        request_id=ctx.request_id, route="embeddings",
        mark_departed=_money.hold_departure_marker(context),
        asserted_task_tag=_asserted_task_tag(ctx),
    )
    calls = [_Call() for _ in bodies]
    ended = False
    try:
        marker = hold.request_metadata()
        if self_hosted:
            _fan_out(
                texts, calls, call_one=_call_self_hosted, executor=_self_hosted_executor,
                concurrency=SELF_HOSTED_REQUEST_CONCURRENCY, entry=entry, hold=hold,
                cutoff=cutoff, metadata=marker)
        else:
            _fan_out(
                bodies, calls, client=client, model_id=entry.bedrock_model_id,
                dimensions=dimensions, hold=hold, cutoff=cutoff,
                metadata=json.dumps(marker, separators=(",", ":")) if marker else None)
        complete = all(c.ok for c in calls)
        # Rendered before settling: a response we cannot build is a failed request,
        # and the usage row has to say so.
        response = _render(
            model=body.model, calls=calls, tokens=_charge(calls, bounds)[0],
            encoding=encoding, headers=headers) if complete else None
        ended = True
        _end(hold, calls, bounds, complete)
        if response is not None:
            return response
        _log_failure(calls, hold_id=context.hold_id, tenant_id=user.org_id,
                     request_id=ctx.request_id)
        status, kind, code, message = _failure(calls)
        # Free only if no call ran and none may have: then a retry costs nothing extra.
        free = not any(c.succeeded or c.unknown for c in calls)
        return _error(status, message, type=kind, code=code,
                      headers=headers if free else {**headers, "x-should-retry": "false"})
    except Exception as exc:  # noqa: BLE001 — anything here may already be billed.
        logger.error("embeddings_failed_after_reserve", error_class=type(exc).__name__,
                     hold_id=context.hold_id, tenant_id=user.org_id)
        _log_failure(calls, hold_id=context.hold_id, tenant_id=user.org_id,
                     request_id=ctx.request_id)
        if not ended:
            try:
                _end(hold, calls, bounds, False)
            except Exception as settle_exc:  # noqa: BLE001 — the hold goes to the
                # reaper; the caller must still be told not to retry.
                logger.error("embeddings_settle_failed", hold_id=context.hold_id,
                             error_class=type(settle_exc).__name__, tenant_id=user.org_id)
        if hold.provider_call_started:
            headers = {**headers, "x-should-retry": "false"}
        return _error(500, "the request failed", type="api_error",
                      code="internal_error", headers=headers)
