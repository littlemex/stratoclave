#!/usr/bin/env python3
"""Check that a deployed backend behaves like the code you think you deployed (#446).

    STRATOCLAVE_URL=https://... STRATOCLAVE_KEY=sk-... scripts/check-deploy.py --model <alias>

Needs a key with `messages:send`. Sends two small requests; one reaches the model
with `max_tokens` 1. Exit status: 0 passed, 1 a check failed, 2 not run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

_MARKER = "check-deploy-echo-marker"


def _post(url: str, key: str, payload: dict) -> tuple[int, str]:
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/messages", json.dumps(payload).encode(),
        {"content-type": "application/json", "anthropic-version": "2023-06-01",
         "authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", default="claude-haiku-4-5")
    args = parser.parse_args()
    url, key = os.environ.get("STRATOCLAVE_URL"), os.environ.get("STRATOCLAVE_KEY")
    if not url or not key:
        print("set STRATOCLAVE_URL and STRATOCLAVE_KEY", file=sys.stderr)
        return 2

    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": "a"}
             for i in range(501)]
    try:
        long_status, _ = _post(url, key, {
            "model": args.model, "max_tokens": 1, "messages": turns})
        bad_status, bad_body = _post(url, key, {
            "model": args.model, "max_tokens": 1, "messages": _MARKER})
    except (urllib.error.URLError, OSError) as e:
        print(f"could not reach the deployment: {e}", file=sys.stderr)
        return 2
    if long_status in (401, 402, 403, 429):
        print(f"not checked: the key was refused with {long_status}", file=sys.stderr)
        return 2

    checks = [
        ("a 501-message request is accepted (#416)", long_status == 200,
         f"status {long_status}"),
        ("a refused request is a 400 that does not echo its input (#416)",
         bad_status == 400 and _MARKER not in bad_body, f"status {bad_status}"),
    ]
    for name, passed, seen in checks:
        print(f"{'ok  ' if passed else 'FAIL'} {name} [{seen}]")
    return 0 if all(passed for _, passed, _ in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
