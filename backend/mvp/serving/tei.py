"""Self-hosted embeddings on Text Embeddings Inference (#525).

Reached for a `served_by="vllm"` embedding entry, through the same closed
endpoint allowlist as `serving/vllm.py`. The connection is what the operator's URL
says (plain HTTP inside a private network is expected) and carries NO
authentication: only the gateway should be able to reach the endpoint.

`verify` reads `GET /info`. It catches a misconfigured server, not a dishonest
one: the served name and `model_sha` are the server's own launch arguments
(`--served-model-name`, `--revision`) echoed back, not a hash of the weights.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Optional

import httpx

from core.logging import get_logger

from ..models import ModelEntry
from ..provider_outcome import marker_headers
from . import vllm

logger = get_logger(__name__)

CONNECT_TIMEOUT_SECONDS = 3.0
#: Wall time of one call: connect, headers and body.
CALL_SECONDS = 30.0
MAX_RESPONSE_BYTES = 1024 * 1024
#: How long a passed `/info` check is relied on. A failed one is never cached.
VERIFY_TTL_SECONDS = 60.0

_clock = time.monotonic
#: Tests put an `httpx.MockTransport` here.
_transport: Optional[httpx.AsyncBaseTransport] = None
_verified: dict[tuple, float] = {}
#: Built once: building one per client costs tens of milliseconds.
_ssl_context = httpx.create_ssl_context(trust_env=False)


class TeiError(Exception):
    """The endpoint answered something other than 200 (a redirect included)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"tei {status_code}")
        self.status_code = status_code


class Unreadable(Exception):
    """It answered 200, so it computed, and the answer cannot be used."""


def reset_for_test() -> None:
    _verified.clear()


def _new_client(base: str) -> httpx.AsyncClient:
    # `trust_env=False`: a proxy variable must not send inputs elsewhere.
    return httpx.AsyncClient(
        base_url=base, trust_env=False, follow_redirects=False, verify=_ssl_context,
        timeout=httpx.Timeout(CALL_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        headers={"Accept-Encoding": "identity"}, transport=_transport)


async def _exchange(base: str, method: str, path: str, marker: Optional[dict],
                    **kwargs) -> bytes:
    async with _new_client(base) as client:
        async with client.stream(method, path, headers=marker_headers(marker),
                                 **kwargs) as response:
            if response.status_code != 200:
                raise TeiError(response.status_code)
            # None was asked for; decompressing one would step past the size bound.
            if response.headers.get("content-encoding", "identity") != "identity":
                raise Unreadable("unexpected content-encoding")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise Unreadable("response too large")
            return bytes(body)


def _request(entry: ModelEntry, method: str, path: str, *,
             marker: Optional[dict] = None, **kwargs) -> bytes:
    """The body of a 200, within `CALL_SECONDS` and `MAX_RESPONSE_BYTES`.

    httpx's own timeouts restart at every read, so a peer that trickles headers or
    body is never timed out by them: the deadline is on the whole exchange. That
    takes the async client, on a loop and connection of this call's own. A hung DNS
    lookup is the exception: closing the loop waits for the resolver to give up."""
    base = vllm.endpoints()[entry.endpoint_key]

    async def bounded() -> bytes:
        return await asyncio.wait_for(
            _exchange(base, method, path, marker, **kwargs), CALL_SECONDS)

    try:
        return asyncio.run(bounded())
    except asyncio.TimeoutError:
        raise httpx.ReadTimeout("the call took too long") from None


def _check_key(entry: ModelEntry) -> tuple:
    spec = entry.embedding
    return (entry.endpoint_key, entry.bedrock_model_id, spec.revision, spec.max_input_tokens)


def verify(entry: ModelEntry) -> bool:
    """Whether the endpoint reports the configuration the money bounds rest on."""
    spec = entry.embedding
    key = _check_key(entry)
    if _clock() < _verified.get(key, -math.inf):
        return True
    try:
        info = json.loads(_request(entry, "GET", "/info"))
        wrong = [name for name, ok in (
            # Truncation would answer 200 for a text the model never read whole.
            ("auto_truncate", info.get("auto_truncate") is False),
            ("max_input_length", info.get("max_input_length") == spec.max_input_tokens),
            ("served_model_name", info.get("served_model_name") == entry.bedrock_model_id),
            # Absent or null (a server started without `--revision`) is a
            # mismatch. With one it is echoed back, for a local directory too.
            ("model_sha", info.get("model_sha") == spec.revision),
        ) if not ok]
    except Exception as exc:  # noqa: BLE001 — any failure is "not verified".
        wrong = [type(exc).__name__]
    if wrong:
        _verified.pop(key, None)
        logger.warning("embeddings_endpoint_unverified",
                       endpoint_key=entry.endpoint_key, mismatched=wrong)
        return False
    _verified[key] = _clock() + VERIFY_TTL_SECONDS
    return True


def embed(entry: ModelEntry, text: str, *, marker: Optional[dict]) -> tuple[list, Optional[int]]:
    """One input's `(vector, input tokens)`; tokens is None when the reported
    count is unusable. Raises `httpx` errors, `TeiError` or `Unreadable`.

    A 200 that cannot be used drops the passed endpoint check, so the next request
    reads `/info` again before sending anything."""
    try:
        return _embed(entry, text, marker)
    except Unreadable:
        _verified.pop(_check_key(entry), None)
        raise


def _embed(entry: ModelEntry, text: str, marker: Optional[dict]) -> tuple[list, Optional[int]]:
    spec = entry.embedding
    raw = _request(
        entry, "POST", "/v1/embeddings",
        json={"model": entry.bedrock_model_id, "input": [text], "encoding_format": "float"},
        marker=marker)
    try:
        data = json.loads(raw)
        (item,) = data["data"]
        vector = item["embedding"]
        usable = (
            data["model"] == entry.bedrock_model_id and item["index"] == 0
            and isinstance(vector, list) and len(vector) == spec.default_dimensions
            and all(type(v) in (int, float) and math.isfinite(v) for v in vector))
    except (ValueError, KeyError, TypeError) as exc:
        raise Unreadable("malformed response") from exc
    if not usable:
        raise Unreadable("unexpected model, index or vector")
    usage = data.get("usage")
    tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    # An input is at least one token, so less than that is no count at all.
    if type(tokens) is not int or tokens < 1:
        tokens = None
    return vector, tokens
