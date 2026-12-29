"""scripts/check-deploy.py: tells pre-#418 code from current, and never shows the key."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "check-deploy.py"
KEY = "sk-secret-value"


def _serve(answer):
    """`answer(long: bool) -> (status, body bytes, extra headers)`."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("authorization"))
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            status, data, headers = answer(isinstance(body["messages"], list))
            self.send_response(status)
            headers.setdefault("content-length", str(len(data)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = seen
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _current(long):
    return (200, b"{}", {}) if long else (400, b'{"error":{"message":"not a list"}}', {})


def _old(long):
    if long:
        return 422, b'{"detail":[{"msg":"at most 500 items"}]}', {}
    return 422, b'{"detail":[{"input":"check-deploy-echo-marker"}]}', {}


def _run(url, key=KEY, args=("--model", "m")):
    env = {"NO_PROXY": "*"}
    if url is not None:
        env.update(STRATOCLAVE_URL=url, STRATOCLAVE_KEY=key)
    r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                       text=True, timeout=60, env=env)
    assert "secret-value" not in r.stdout + r.stderr
    assert "Traceback" not in r.stderr
    return r


@pytest.mark.parametrize("answer, code", [(_current, 0), (_old, 1)])
def test_exit_code_says_whether_the_deployment_is_current(answer, code):
    server = _serve(answer)
    try:
        r = _run(server.url)
    finally:
        server.shutdown()
    assert r.returncode == code, r.stdout + r.stderr
    assert ("FAIL" in r.stdout) is (code == 1)


def test_missing_settings_are_reported_without_a_request():
    r = _run(None)
    assert r.returncode == 2 and "STRATOCLAVE_URL" in r.stderr


@pytest.mark.parametrize("key", [KEY + "\r\n", "  " + KEY + " \n"])
def test_surrounding_whitespace_in_the_key_is_removed(key):
    server = _serve(_current)
    try:
        assert _run(server.url, key).returncode == 0
    finally:
        server.shutdown()
    assert set(server.seen) == {"Bearer " + KEY}


@pytest.mark.parametrize("key", ["sk-\r\nsecret-value", "sk secret-value", "sk-é-secret-value"])
def test_a_key_that_cannot_be_a_header_is_refused_unsent(key):
    server = _serve(_current)
    try:
        r = _run(server.url, key)
    finally:
        server.shutdown()
    assert r.returncode == 2 and not server.seen


def test_a_redirect_is_not_followed():
    elsewhere = _serve(_current)
    server = _serve(lambda _long: (302, b"", {"location": elsewhere.url + "/x"}))
    try:
        r = _run(server.url)
    finally:
        server.shutdown()
        elsewhere.shutdown()
    assert r.returncode == 2 and not elsewhere.seen


@pytest.mark.parametrize("url", [
    "http://gateway.example.com", "ftp://127.0.0.1", "not a url", "https://",
    "https://user:secret-value@example.com", "http://[broken",
])
def test_only_https_or_this_machine(url):
    r = _run(url)
    assert r.returncode == 2 and "STRATOCLAVE_URL" in r.stderr


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 429, 500, 503, 529])
@pytest.mark.parametrize("which", ["long", "bad"])
def test_any_other_answer_is_not_checked_rather_than_failed(status, which):
    def answer(long):
        if long == (which == "long") and not (which == "bad" and status == 400):
            return status, b"{}", {}
        return _current(long)

    server = _serve(answer)
    try:
        r = _run(server.url)
    finally:
        server.shutdown()
    expected = 0 if (which, status) == ("bad", 400) else 2
    assert r.returncode == expected, r.stdout + r.stderr


def test_a_truncated_reply_is_not_checked():
    server = _serve(lambda _long: (200, b"{", {"content-length": "1000"}))
    server.daemon_threads = True
    try:
        r = _run(server.url)
    finally:
        server.shutdown()
    assert r.returncode == 2, r.stdout + r.stderr


def test_a_local_http_address_is_not_sent_through_a_proxy():
    proxy = _serve(_current)
    server = _serve(_current)
    try:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--model", "m"], capture_output=True, text=True,
            timeout=60, env={"STRATOCLAVE_URL": server.url, "STRATOCLAVE_KEY": KEY,
                             "http_proxy": proxy.url, "HTTP_PROXY": proxy.url})
    finally:
        server.shutdown()
        proxy.shutdown()
    assert r.returncode == 0 and server.seen and not proxy.seen, r.stdout + r.stderr
