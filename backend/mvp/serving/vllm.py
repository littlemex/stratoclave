"""Self-hosted vLLM serving branch (hybrid serving, P0).

This module is the ENTIRE vLLM transport, reachable from FOUR call sites, only
one of which goes through InfraRouter:

  * ``infrarouter._attempt_invoke`` calls ``vllm_invoke`` for the streaming
    branch of `anthropic.messages` (`_stream_messages`'s `_invoke` always
    calls `routing.route_stream`, for every `served_by`, Bedrock or vLLM
    alike — unchanged by hybrid serving).
  * `chat_completions.chat_completions`'s streaming branch (`_stream_chat`'s
    `_invoke`) calls ``vllm_invoke`` DIRECTLY, bypassing InfraRouter, for the
    same reason the two non-streaming branches below do — see
    `_stream_chat`'s own comment. (Unlike `anthropic.messages`, this route's
    streaming dispatch is NOT routed for a vLLM entry; it IS still routed,
    through `deployment_client().converse_stream()`, for a Bedrock one.)
  * Both routes' NON-streaming branches call ``vllm_invoke_blocking``
    DIRECTLY — neither goes through the router at all (see
    `vllm_invoke_blocking`'s own docstring).

Every one of the four is reachable ONLY when both are true:

  * ``HYBRID_SERVING_ENABLED=true`` on the ECS task, AND
  * the committed ``Target.served_by == "vllm"`` (the two routed-or-direct
    STREAMING call sites) / the resolved ``ModelEntry.served_by == "vllm"``
    (the two DIRECT non-streaming call sites).

With the flag off (the shipped default) and every registry entry defaulting
``served_by="bedrock"``, nothing here is imported on the hot path and no HTTP
client is ever constructed — the Bedrock path is byte-behaviour-identical.

WHY A SYNCHRONOUS, BEDROCK-SHAPED GENERATOR
-------------------------------------------
``_attempt_invoke`` is called via ``asyncio.to_thread`` and returns a
``converse_stream``-shaped dict whose ``["stream"]`` is a BLOCKING iterable of
Bedrock-shaped event dicts. ``_peek_first_event`` (a daemon thread), the
first-event-commit, the fault-injection hook and ``_converse_core`` all consume
exactly that shape. So the vLLM branch:

  1. runs fully synchronously inside the worker thread (no coroutine — you
     cannot ``to_thread`` a coroutine),
  2. translates the OpenAI-compatible SSE stream into the SAME Bedrock event
     dicts BEFORE they reach ``_peek_first_event``/``normalized_events`` (so
     those run unchanged), and
  3. returns ``{"stream": <blocking generator>, "ResponseMetadata": {...}}``.

FIRST-EVENT COMMIT
------------------
The first SSE chunk (usually the role-only delta) is translated to a
``messageStart`` event — deliberately symmetric with the Bedrock stream's
commit point. A 200 that never sends a chunk yields nothing: the existing
``_peek_first_event`` first-event timeout fires and the attempt fails
pre-commit, so no money is committed.

EXCEPTION TAXONOMY (so ``classify()`` is untouched)
---------------------------------------------------
``classify()`` keys FAILOVER off botocore/stdlib timeout + ``OSError``. httpx
raises its OWN exception hierarchy (not ``OSError`` subclasses), so a raw httpx
error would fall through to FATAL (a 500 to the client) — wrong for a dead
self-hosted endpoint. We therefore translate at THIS boundary:

  * connect failure / timeout / read timeout / protocol error / mid-stream
    disconnect / HTTP 5xx / 429  -> ``ConnectionError`` or ``TimeoutError``
    (both route to FAILOVER; a single-target vLLM chain then exhausts and the
    request fails cleanly with that error — never a silent success),
  * a clean 200 that closes with zero chunks -> ``RuntimeError("empty stream:
    vllm")`` (the existing empty-stream FAILOVER branch),
  * HTTP 4xx (a malformed request, incl. an old build rejecting
    ``stream_options``) -> ``VllmClientError`` -> FATAL (retrying/failing over
    a bad request is pointless).

MONEY
-----
The synthesized ``metadata`` event ALWAYS carries the full four usage keys with
the cache fields hard-zero (vLLM has no Bedrock cache-token split), so
``normalized_events`` populates ``Usage`` with cache_read=cache_write=0. If the
stream ends cleanly with NO usage chunk we emit NO metadata event; the
``_budget_flow`` finalizer (the sole money authority) then settles at the
reserved amount (over-charge-safe) — this module never fabricates usage.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Iterator, Optional

import httpx

from core.logging import get_logger

from ..provider_outcome import marker_headers

logger = get_logger(__name__)


# --------------------------------------------------------------------------
# Flag + endpoint allowlist (SSRF guard: the URL set is closed at process
# start from an operator-set env/param; never from a request or the registry).
# --------------------------------------------------------------------------

def hybrid_serving_enabled() -> bool:
    """Master switch, checked at request time (not import time) so an operator
    can flip it via env without a code change — same pattern as SAAR_ENABLED."""
    return os.getenv("HYBRID_SERVING_ENABLED", "false").lower() == "true"


class VllmClientError(Exception):
    """A 4xx from the vLLM endpoint: a malformed/unservable REQUEST (bad params,
    an old build rejecting stream_options, ...). Routes to FATAL in classify()
    because retrying or failing over an invalid request cannot help.

    `status_code` is the HTTP status this maps to for the LEDGER only
    (`provider_outcome.classify_exception` reads it via `classify_http_
    status`, the SAME function `chat_completions.py`'s other OpenAI-
    compatible proxy already uses for an identical shape). It does NOT
    change what the caller sees -- every call site still reports this as a
    flat 400 `invalid_request_error` regardless of the real status, on
    purpose: a self-hosted endpoint's 401/403 (operator auth misconfigured
    on the server side) is not the CALLER's request being invalid, but
    billing it as a refused-before-inference attempt is still correct
    regardless of whose fault the refusal was. Widening the caller-facing
    status to match would be a separate change this one does not make.
    Defaults to 400 because every site that raises this WITHOUT reading a
    real response -- `_converse_to_openai`'s tool/non-text checks, an
    unknown `endpoint_key` -- is itself a request-shaped refusal, never a
    request this process actually sent. The one site that DID read a real
    response (`status >= 400` below) passes the status it read instead."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


# This used to be a small, fixed pair (2.0 / 8.0) picked only to be "well
# under" the router's first-event backstop (infrarouter._FIRST_EVENT_TIMEOUT_S,
# itself derived from `_bedrock_clients.READ_TIMEOUT_SECONDS` — "sized for
# Bedrock's own documented worst case before a first token"), so a dead
# connection would be reaped quickly. That reasoning conflates two different
# things: how fast a GENUINELY dead connection should be noticed, and how long
# a REAL model is allowed to take before its first token. httpx's `read`
# timeout bounds the gap before every frame, including the very first one — on
# a self-hosted endpoint serving a real, non-trivial model (as opposed to the
# tiny one `docs/LOCAL_MODELS.md`'s laptop walkthrough uses), prefill under
# load can easily take longer than 8 seconds, and this timeout firing on a
# merely-slow-but-healthy request is indistinguishable, to the router, from
# the endpoint being dead: both raise `TimeoutError` -> FAILOVER. The
# first-event commit's own module docstring already says this translation is
# "deliberately symmetric with the Bedrock stream's commit point" — the
# tolerance for a slow-but-real first token should be symmetric too, not a
# second, independently-chosen number a fraction of the size. Importing
# `_bedrock_clients`'s own constants (not duplicating their values) means a
# future change to Bedrock's own budget cannot silently leave this module
# holding a stale copy the way the old 2.0/8.0 pair never tracked anything.
#
# This is not a free trade. The read timeout is ALSO the bound on how long a
# connection that accepted the TCP handshake but then never answers (not
# "dead", just silent) stays open before `_translate_sse`'s `finally` closes
# it — that bound rises from 8s to `_BEDROCK_READ_TIMEOUT_S` (120s at the time
# of writing) too, including after the CLIENT has disconnected (the pooled
# httpx client has no idea the caller went away until its own read times
# out). A single-target vLLM chain exhausting and failing over to Bedrock
# after a dead self-hosted endpoint now takes up to 120s instead of up to 8s
# before the caller sees anything. Both costs are accepted, not overlooked:
# a slow-but-real first token wrongly timing out and failing a request that
# would have succeeded is judged worse than a dead endpoint being noticed
# more slowly, for the same reason the router's own first-event backstop is
# sized this large for Bedrock. The CONNECT timeout is raised from 2.0s to
# `_BEDROCK_CONNECT_TIMEOUT_S` (10s) for the same "track one source of
# truth, don't hold a second independently-chosen number" reason, not
# because a TCP handshake to a healthy self-hosted endpoint plausibly takes
# anywhere near 10s — that number has no slow-prefill justification of its
# own the way the read timeout does; it only has to not be the one case this
# file goes back to duplicating a value nothing else tracks.
from .._bedrock_clients import (  # noqa: E402 — after the module docstring/imports above
    CONNECT_TIMEOUT_SECONDS as _BEDROCK_CONNECT_TIMEOUT_S,
    READ_TIMEOUT_SECONDS as _BEDROCK_READ_TIMEOUT_S,
)

_CONNECT_TIMEOUT_S = float(_BEDROCK_CONNECT_TIMEOUT_S)
_READ_TIMEOUT_S = float(_BEDROCK_READ_TIMEOUT_S)

_ENDPOINTS: Optional[dict[str, str]] = None
_endpoints_lock = threading.Lock()
_clients: dict[str, httpx.Client] = {}
_clients_lock = threading.Lock()


def _load_endpoints() -> dict[str, str]:
    """Parse the operator endpoint allowlist from STRATOCLAVE_VLLM_ENDPOINTS
    (a JSON object ``{"<endpoint_key>": "<internal-url>"}``). Values are
    internal VPC URLs set by IaC; keys are the opaque tokens the registry
    references. Malformed or absent config yields an empty map (every vLLM
    entry becomes unservable — fail-closed to Bedrock-only).

    `VLLM_ENDPOINTS` (bare, unnamespaced) is the deprecated predecessor name.
    It is honoured as a fallback, only when the new name is unset, so an
    existing deployment does not silently lose its allowlist on upgrade. The
    result is cached by `endpoints()` (this function only runs again after a
    `reset_for_test()`), so the deprecation warning below is a natural
    once-per-process log line rather than a per-request one."""
    raw = os.getenv("STRATOCLAVE_VLLM_ENDPOINTS", "").strip()
    if not raw:
        legacy = os.getenv("VLLM_ENDPOINTS", "").strip()
        if legacy:
            logger.warning(
                "vllm_endpoints_env_deprecated",
                old_name="VLLM_ENDPOINTS",
                new_name="STRATOCLAVE_VLLM_ENDPOINTS",
            )
            raw = legacy
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception as e:  # noqa: BLE001 — malformed config must not crash boot.
        logger.warning("vllm_endpoints_parse_failed", error=str(e))
        return {}
    if not isinstance(parsed, dict):
        logger.warning("vllm_endpoints_not_object")
        return {}
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, str) and v.startswith(("http://", "https://")):
            out[k] = v.rstrip("/")
    return out


def endpoints() -> dict[str, str]:
    global _ENDPOINTS
    if _ENDPOINTS is None:
        with _endpoints_lock:
            if _ENDPOINTS is None:
                _ENDPOINTS = _load_endpoints()
    return _ENDPOINTS


def endpoint_is_servable(endpoint_key: Optional[str]) -> bool:
    """True iff hybrid serving is on AND the key resolves to an allowlisted URL.
    Used by the registry/chain layer to mark a vLLM entry servable or not — the
    SAME servability filtering an unavailable Bedrock region gets."""
    return bool(endpoint_key) and hybrid_serving_enabled() and endpoint_key in endpoints()


def reset_for_test() -> None:
    """Drop cached endpoint map + clients so a test can vary STRATOCLAVE_VLLM_ENDPOINTS."""
    global _ENDPOINTS
    with _endpoints_lock:
        _ENDPOINTS = None
    with _clients_lock:
        for c in _clients.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        _clients.clear()


def _client_for(endpoint_key: str) -> tuple[httpx.Client, str]:
    """Lazily build (and memoize) a pooled sync httpx client for an endpoint
    key. Lazy so the flag-off path constructs nothing. Returns (client, base_url).

    ``retries`` are left at httpx's default of 0 (no transport retries): the
    router's own attempt/failover machinery is the ONLY retry mechanism, and a
    hidden client retry would both mask the exception taxonomy and multiply load
    on a browning endpoint."""
    base = endpoints().get(endpoint_key)
    if not base:
        # SSRF guard: an unknown key never reaches here (servability filter),
        # but fail-closed defensively rather than inventing a URL.
        raise VllmClientError(f"unknown vllm endpoint_key: {endpoint_key!r}")
    with _clients_lock:
        client = _clients.get(endpoint_key)
        if client is None:
            timeout = httpx.Timeout(
                connect=_CONNECT_TIMEOUT_S, read=_READ_TIMEOUT_S,
                write=_CONNECT_TIMEOUT_S, pool=_CONNECT_TIMEOUT_S,
            )
            client = httpx.Client(base_url=base, timeout=timeout)
            _clients[endpoint_key] = client
    return client, base


# --------------------------------------------------------------------------
# Converse payload -> OpenAI chat.completions (text + system + inferenceConfig).
# P0 does NOT map tools/multimodal: this branch only ever handles plain text
# turns, and `_converse_to_openai` below REJECTS (raises `VllmClientError`,
# the same "a malformed/unservable REQUEST" taxonomy a 4xx from the endpoint
# itself gets -- retrying or failing over cannot help either) a `toolConfig`
# or any non-text content block rather than silently dropping it. There is no
# pre-reserve filter upstream of this that makes those requests unservable --
# unlike a Bedrock-only capability check (#387's thinking, #395's
# max_output_tokens), nothing in `models.py`/`chains.py` inspects a REQUEST'S
# own `tools`/content shape at resolve time, only the registry ENTRY's static
# fields, so this assertion is the only place in the whole vLLM path tools or
# multimodal content is ever actually rejected rather than merely assumed
# absent by whoever wrote the comment that used to say so here.
# --------------------------------------------------------------------------

def _converse_to_openai(model_id: str, payload: dict) -> dict:
    if payload.get("toolConfig"):
        raise VllmClientError(
            "vllm: tool use is not supported on a self-hosted (served_by=\"vllm\") "
            "entry; resend without `tools`/`tool_choice`"
        )

    messages: list[dict] = []
    system = payload.get("system")
    if system:
        # Bedrock system is a list of {"text": ...} blocks (or a bare string).
        if isinstance(system, list):
            sys_text = "".join(b.get("text", "") for b in system if isinstance(b, dict))
        else:
            sys_text = str(system)
        if sys_text:
            messages.append({"role": "system", "content": sys_text})

    for m in payload.get("messages", []):
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            # Every block must be plain text, OR one of two shapes that carry
            # no content of their own and are safe to drop silently:
            #   - `cachePoint`: a zero-byte prompt-cache marker (Anthropic's
            #     `cache_control` becomes exactly this in `anthropic.py`'s
            #     Messages->Converse translation) -- there is no text to lose,
            #     only a caching HINT this endpoint has no cache to honour.
            #   - `reasoningContent`: a PRIOR turn's thinking echoed back by
            #     the caller for conversation history, not new content the
            #     caller is asking this request to use -- the visible answer
            #     from that same turn is its own separate `text` block and is
            #     kept; only the hidden reasoning trace is dropped, and this
            #     endpoint cannot replay it as hidden state regardless.
            # A `toolUse`/`toolResult`/image block, by contrast, silently
            # rendered as empty text would be a request the caller believes
            # included that turn's real content, losing it without a trace
            # (the exact shape of defect C13.1 names for a dropped
            # parameter). Reject rather than drop: this can only be reached
            # via a PRIOR turn still carrying tool content even when the
            # CURRENT request's own `tools` is absent (an agentic loop
            # continuing a conversation that used tools earlier), since the
            # `toolConfig` check above already catches a request that
            # declares `tools` on this turn.
            _safe_to_drop = ("cachePoint", "reasoningContent")
            _non_text = [
                b for b in content
                if not (isinstance(b, dict) and ("text" in b or any(k in b for k in _safe_to_drop)))
            ]
            if _non_text:
                raise VllmClientError(
                    "vllm: non-text content ({}) is not supported on a "
                    "self-hosted (served_by=\"vllm\") entry".format(
                        ", ".join(sorted({
                            next(iter(b.keys() - {"text"}), "unknown") for b in _non_text
                            if isinstance(b, dict)
                        })) or "unknown"
                    )
                )
            text = "".join(b.get("text", "") for b in content)
        else:
            text = str(content)
        messages.append({"role": role, "content": text})

    body: dict = {
        "model": model_id,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    inf = payload.get("inferenceConfig") or {}
    if "maxTokens" in inf:
        body["max_tokens"] = int(inf["maxTokens"])
    if "temperature" in inf:
        body["temperature"] = float(inf["temperature"])
    if "topP" in inf:
        body["top_p"] = float(inf["topP"])
    if inf.get("stopSequences"):
        body["stop"] = list(inf["stopSequences"])
    return body


_FINISH_TO_BEDROCK = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",   # unreachable in P0 (tools filtered pre-reserve)
    "content_filter": "content_filtered",
}


def _translate_sse(resp: httpx.Response) -> Iterator[dict]:
    """Translate an OpenAI-compatible chat.completions SSE stream into the
    Bedrock event-dict sequence ``normalized_events`` consumes. Yields nothing
    until the first real chunk (first-event commit symmetry). Closes the HTTP
    response in ``finally`` on ANY exit (normal, error, or generator .close()
    on abandonment) so an abandoned/hung stream cannot leak the connection."""
    started = False
    block_open = False
    saw_any = False
    finish_reason: Optional[str] = None
    usage_event: Optional[dict] = None
    try:
        for line in resp.iter_lines():
            if not line:
                continue
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except Exception:  # noqa: BLE001 — a malformed frame is a broken stream.
                raise ConnectionError("vllm malformed SSE frame")
            saw_any = True

            # Usage chunk (choices == [] when stream_options.include_usage).
            usage = obj.get("usage")
            if usage and not obj.get("choices"):
                # Coerce defensively: a broken/hostile endpoint sending a
                # non-numeric prompt_tokens (or null) would make a bare int()
                # raise ValueError/TypeError, which is NOT in this generator's
                # translated-exception set and would leak out as a raw error ->
                # classify() has no branch for it -> FATAL (500 to the client) —
                # exactly the "a dead self-hosted endpoint must FAILOVER, not
                # FATAL" property this module exists to preserve. Treat a
                # malformed usage chunk as a broken stream (ConnectionError ->
                # FAILOVER), symmetric with the malformed-SSE-frame branch above.
                try:
                    # A missing count is not zero: without both, no usage is
                    # reported and the outcome stays unobserved.
                    in_tok, out_tok = (
                        None if usage.get(name) is None else int(usage[name])
                        for name in ("prompt_tokens", "completion_tokens"))
                except (ValueError, TypeError) as e:
                    raise ConnectionError(f"vllm malformed usage chunk: {e}") from e
                if in_tok is None or out_tok is None:
                    continue
                usage_event = {
                    "metadata": {
                        "usage": {
                            "inputTokens": in_tok,
                            "outputTokens": out_tok,
                            "cacheReadInputTokens": 0,
                            "cacheWriteInputTokens": 0,
                        }
                    }
                }
                continue

            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}

            if not started:
                started = True
                yield {"messageStart": {"role": delta.get("role", "assistant")}}

            text = delta.get("content")
            if text:
                if not block_open:
                    block_open = True
                    yield {"contentBlockStart": {"contentBlockIndex": 0, "start": {}}}
                yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}}

            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

        if not saw_any:
            # A 200 that closed with zero data frames: existing empty-stream
            # FAILOVER branch. (A truly zero-chunk connection never reaches
            # here — _peek_first_event's timeout fires first — but a stream that
            # opens and closes without a frame lands here.)
            raise RuntimeError("empty stream: vllm")

        if block_open:
            yield {"contentBlockStop": {"contentBlockIndex": 0}}
        yield {
            "messageStop": {
                "stopReason": _FINISH_TO_BEDROCK.get(finish_reason or "stop", "end_turn")
            }
        }
        # Emit usage LAST (Bedrock orders metadata after messageStop). If it is
        # missing we deliberately emit nothing — the finalizer settles at reserve.
        if usage_event is not None:
            yield usage_event
    except (RuntimeError, ConnectionError, TimeoutError, VllmClientError):
        raise
    except httpx.TimeoutException as e:
        raise TimeoutError(f"vllm read timeout: {e}") from e
    except httpx.HTTPError as e:
        # Mid-stream disconnect / protocol error.
        raise ConnectionError(f"vllm stream error: {e}") from e
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


def vllm_invoke(target, payload: dict) -> dict:
    """Synchronous vLLM invoke. Runs inside ``asyncio.to_thread`` from
    ``_attempt_invoke``. Returns a ``converse_stream``-shaped dict; raises the
    Bedrock/stdlib exception taxonomy so ``classify()`` is untouched.

    All connect-phase failures raise BEFORE returning any stream, so the router
    sees zero events and fails over / exhausts the chain pre-commit."""
    endpoint_key = getattr(target, "endpoint_key", None)
    client, _base = _client_for(endpoint_key)
    body = _converse_to_openai(target.model_id, payload)

    # Open the stream synchronously. httpx.Client.stream is a context manager;
    # we must keep it open across the generator's lifetime, so drive it manually.
    try:
        # The correlation marker travels as headers, not in the body (C13.6): the
        # endpoint's model never sees it, and recording it is the endpoint's job.
        cm = client.stream(
            "POST", "/v1/chat/completions", json=body,
            headers={"Accept": "text/event-stream", "Accept-Encoding": "identity",
                     **marker_headers(payload.get("requestMetadata"))},
        )
        resp = cm.__enter__()
    except httpx.ConnectError as e:
        raise ConnectionError(f"vllm connect failed: {e}") from e
    except httpx.TimeoutException as e:
        raise TimeoutError(f"vllm connect timeout: {e}") from e
    except httpx.HTTPError as e:
        raise ConnectionError(f"vllm transport error: {e}") from e

    status = resp.status_code
    if status >= 500 or status == 429:
        try:
            resp.close()
        finally:
            cm.__exit__(None, None, None)
        raise ConnectionError(f"vllm {status}")
    if status >= 400:
        try:
            resp.close()
        finally:
            cm.__exit__(None, None, None)
        raise VllmClientError(f"vllm {status}", status_code=status)

    def _stream() -> Iterator[dict]:
        try:
            yield from _translate_sse(resp)
        finally:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    return {"stream": _stream(), "ResponseMetadata": {"HTTPStatusCode": status}}


def vllm_invoke_blocking(target, payload: dict) -> dict:
    """Synchronous, NON-streaming vLLM invoke: the same request `vllm_invoke`
    makes, drained into a single Converse ``converse()``-shaped response dict
    (``{"output": {"message": {...}}, "stopReason": ..., "usage": {...}}``)
    instead of a blocking generator.

    This exists because `anthropic.messages`'s and `chat_completions.
    chat_completions`'s non-streaming branches both call the provider
    DIRECTLY (``_bedrock_client().converse(**kwargs)`` /
    ``deployment_client().converse(**kwargs)``) rather than through
    InfraRouter's ``_attempt_invoke`` — the same way `chat_completions`'s
    own STREAMING sibling (`_stream_chat`) now also dispatches a vLLM entry
    directly rather than through the router (only `anthropic.messages`'s
    streaming branch still reaches `vllm_invoke` via the router for every
    `served_by`, unchanged by hybrid serving — see this module's own
    docstring). There is no Converse-shaped non-streaming call on the vLLM
    side to delegate to, so this drains `vllm_invoke`'s own translated event
    sequence instead of duplicating the HTTP/SSE handling above it.

    Raises the SAME exception taxonomy as `vllm_invoke`: everything up to
    and including `_translate_sse`'s own translations (connect failure,
    timeout, 5xx/429, 4xx, a malformed frame, a mid-stream disconnect, an
    empty stream) surfaces here exactly as it would to a caller iterating
    `vllm_invoke`'s stream directly — this function's `for` loop is that
    iteration, just eager rather than lazy. A caller already prepared to
    translate those exceptions via `bedrock_error_code`'s "no `.response`
    attribute -> `None`" fallback (every non-streaming Bedrock route already
    is, for the identical `ReadTimeoutError`/`ConnectionClosedError` case)
    needs no new branch for this function specifically.

    No usage chunk read (a clean stream that ended before the self-hosted
    server's own final `usage` frame — `docs/LOCAL_MODELS.md`'s "local
    server stopped mid-flight" case) -> no `"usage"` key in the returned
    dict at all, never a zero. Settling a vanished usage block as zero would
    be the exact "billed call recorded as free and fully observed" defect
    `anthropic.messages`'s own comment on this state warns against; omitting
    the key lets that EXISTING "upstream response carried no readable usage"
    502 + `claim_unobserved` handling run unchanged, the same as it already
    does for a Bedrock `converse()` response with an absent/malformed usage
    block.
    """
    resp = vllm_invoke(target, payload)
    text_parts: list[str] = []
    stop_reason_bedrock = "end_turn"
    usage: Optional[dict] = None
    for event in resp["stream"]:
        if "contentBlockDelta" in event:
            text = event["contentBlockDelta"].get("delta", {}).get("text")
            if text:
                text_parts.append(text)
        elif "messageStop" in event:
            stop_reason_bedrock = event["messageStop"].get("stopReason", stop_reason_bedrock)
        elif "metadata" in event:
            usage = event["metadata"].get("usage")
    out: dict = {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"text": "".join(text_parts)}] if text_parts else [],
            },
        },
        "stopReason": stop_reason_bedrock,
        "ResponseMetadata": resp.get("ResponseMetadata", {}),
    }
    if usage is not None:
        out["usage"] = usage
    return out
