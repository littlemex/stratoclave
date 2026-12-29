"""scripts/check-deploy.py tells a current deployment from one that is behind."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "check-deploy.py"


def _serve(current: bool):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            messages = body["messages"]
            if not isinstance(messages, list):
                status, reply = 400, {"error": {"message": "messages: not a list"}}
                if not current:
                    status, reply = 422, {"detail": [{"input": messages}]}
            elif len(messages) > 500 and not current:
                status, reply = 422, {"detail": [{"msg": "at most 500 items"}]}
            else:
                status, reply = 200, {"type": "message"}
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("current, code", [(True, 0), (False, 1)])
def test_exit_code_says_whether_the_deployment_is_current(current, code):
    server = _serve(current)
    try:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--model", "m"], capture_output=True, text=True,
            timeout=60, env={"STRATOCLAVE_URL": f"http://127.0.0.1:{server.server_port}",
                             "STRATOCLAVE_KEY": "sk-secret-value", "NO_PROXY": "*"})
    finally:
        server.shutdown()
    assert r.returncode == code, r.stdout + r.stderr
    assert "sk-secret-value" not in r.stdout + r.stderr
    assert ("FAIL" in r.stdout) is (not current)


def test_missing_settings_are_reported_without_a_request():
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                       timeout=60, env={})
    assert r.returncode == 2 and "STRATOCLAVE_URL" in r.stderr
