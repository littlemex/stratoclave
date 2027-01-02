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

import json
import math
import threading
import time
from typing import Optional

import httpx

from core.logging import get_logger

from ..models import ModelEntry
from ..provider_outcome import marker_headers
from . import vllm

logger = get_logger(__name__)

CONNECT_TIMEOUT_SECONDS = 3.0
#: Wall time of one call, headers and body.
CALL_SECONDS = 30.0
MAX_RESPONSE_BYTES = 1024 * 1024
#: How long a passed `/info` check is relied on. A failed one is never cached.
VERIFY_TTL_SECONDS = 60.0

_clock = time.monotonic
#: Tests put an `httpx.MockTransport` here.
_transport: Optional[httpx.BaseTransport] = None
_clients: dict[str, httpx.Client] = {}
_verified: dict[tuple, float] = {}
_lock = threading.Lock()


class TeiError(Exception):
    """The endpoint answered something other than 200 (a redirect included)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"tei {status_code}")
        self.status_code = status_code


class Unreadable(Exception):
    """It answered 200, so it computed, and the answer cannot be used."""


def reset_for_test() -> None:
    with _lock:
        for client in _clients.values():
            client.close()
        _clients.clear()
        _verified.clear()


def _client(base: str) -> httpx.Client:
    with _lock:
        if base not in _clients:
            # `trust_env=False`: a proxy variable must not send inputs elsewhere.
            _clients[base] = httpx.Client(
                base_url=base, trust_env=False, follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
                transport=_transport)
        return _clients[base]


def _request(entry: ModelEntry, method: str, path: str, *,
             marker: Optional[dict] = None, **kwargs) -> bytes:
    """The body of a 200, within `CALL_SECONDS` and `MAX_RESPONSE_BYTES`."""
    base = vllm.endpoints()[entry.endpoint_key]
    deadline = _clock() + CALL_SECONDS
    timeout = httpx.Timeout(CALL_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
    with _client(base).stream(method, path, timeout=timeout,
                              headers=marker_headers(marker), **kwargs) as response:
        if response.status_code != 200:
            raise TeiError(response.status_code)
        # None was asked for; decompressing one would step past the size bound.
        if response.headers.get("content-encoding", "identity") != "identity":
            raise Unreadable("unexpected content-encoding")
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise Unreadable("response too large")
            if _clock() > deadline:
                raise httpx.ReadTimeout("the response took too long")
    return bytes(body)


def verify(entry: ModelEntry) -> bool:
    """Whether the endpoint reports the configuration the money bounds rest on."""
    spec = entry.embedding
    key = (entry.endpoint_key, entry.bedrock_model_id, spec.revision, spec.max_input_tokens)
    if _clock() < _verified.get(key, -math.inf):
        return True
    try:
        info = json.loads(_request(entry, "GET", "/info"))
        wrong = [name for name, ok in (
            # Truncation would answer 200 for a text the model never read whole.
            ("auto_truncate", info.get("auto_truncate") is False),
            ("max_input_length", info.get("max_input_length") == spec.max_input_tokens),
            ("served_model_name", info.get("served_model_name") == entry.bedrock_model_id),
            # Absent or null (a server started without `--revision`, or from a
            # local directory) is a mismatch.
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
    count is unusable. Raises `httpx` errors, `TeiError` or `Unreadable`."""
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
