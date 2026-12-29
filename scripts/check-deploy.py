#!/usr/bin/env python3
"""Check that a deployed backend is not still running code from before #418 (#446).

    STRATOCLAVE_URL=https://... STRATOCLAVE_KEY=sk-... scripts/check-deploy.py --model <alias>

Needs a key with `messages:send`. Sends two requests, one of which reaches the
model (billable, `max_tokens` 1). Exit status: 0 passed, 1 the old behaviour was
seen, 2 not checked. The key is never printed, and redirects are not followed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

_MARKER = "check-deploy-echo-marker"
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    # Following one would send the key wherever it points.
    def redirect_request(self, *args, **kwargs):
        return None


def _usable_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or parts.username or parts.password:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in _LOCAL_HOSTS)


def _post(url: str, key: str, payload: dict) -> tuple[int, str]:
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/messages", json.dumps(payload).encode(),
        {"content-type": "application/json", "anthropic-version": "2023-06-01",
         "authorization": "Bearer " + key})
    handlers = [_NoRedirects]
    if urllib.parse.urlsplit(url).scheme == "http":
        # Plain http is only for this machine: a proxy would be sent the key in clear.
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=120) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _verdicts(long_status: int, bad_status: int, bad_body: str) -> list[tuple]:
    """`(check, passed, status)`; `passed` is None when the answer says neither."""
    accepted = {200: True, 422: False}.get(long_status)
    if bad_status == 422 or _MARKER in bad_body:
        refused = False
    else:
        refused = True if bad_status == 400 else None
    return [
        ("a 501-message request is accepted (#416)", accepted, long_status),
        ("a refused request is a 400 that does not echo its input (#416)",
         refused, bad_status),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", default="claude-haiku-4-5")
    args = parser.parse_args()
    url = os.environ.get("STRATOCLAVE_URL", "").strip()
    key = os.environ.get("STRATOCLAVE_KEY", "").strip()
    if not url or not key:
        print("set STRATOCLAVE_URL and STRATOCLAVE_KEY", file=sys.stderr)
        return 2
    if not _usable_url(url):
        print("STRATOCLAVE_URL must be an https URL without credentials "
              "(http only for this machine)", file=sys.stderr)
        return 2
    if not (key.isascii() and key.isprintable()) or " " in key:
        print("STRATOCLAVE_KEY has characters a key cannot have", file=sys.stderr)
        return 2

    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": "a"}
             for i in range(501)]
    try:
        long_status, _ = _post(url, key, {
            "model": args.model, "max_tokens": 1, "messages": turns})
        bad_status, bad_body = _post(url, key, {
            "model": args.model, "max_tokens": 1, "messages": _MARKER})
    except Exception as e:  # noqa: BLE001 — a message here could quote the headers.
        print(f"not checked: no complete answer ({type(e).__name__})", file=sys.stderr)
        return 2

    verdicts = _verdicts(long_status, bad_status, bad_body)
    for name, passed, status in verdicts:
        label = {True: "ok  ", False: "FAIL", None: "??  "}[passed]
        print(f"{label} {name} [status {status}]")
    if any(passed is False for _, passed, _ in verdicts):
        return 1
    if any(passed is None for _, passed, _ in verdicts):
        print("not checked: an answer above is neither the old nor the current one",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
