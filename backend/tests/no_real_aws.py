"""Answer a test's request to AWS locally instead of sending it.

Code that a test does not mock (the app's lifespan reading the model registry,
for one) does reach for AWS. CI gets AWS's refusal of the dummy credentials and
carries on; a machine with no route to AWS hangs on the same call. This gives
both the same refusal. Requests moto handles never get this far. An opt-in live
check registers its own access key with `allow_live` (`live_aws.real_session`
does), and only requests signed with a registered key are sent.
"""
from __future__ import annotations

import socket
import threading
from urllib.parse import urlsplit

from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session

_SUFFIXES = (".amazonaws.com", ".amazonaws.com.cn", ".api.aws")
_CODE = "UnrecognizedClientException"
_MESSAGE = "The security token included in the request is invalid."
_live_keys: set[str] = set()
_sending_live = threading.local()


def _is_aws(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("latin-1")
    return isinstance(host, str) and host.rstrip(".").lower().endswith(_SUFFIXES)


def _text(value: object) -> str:
    return value.decode("latin-1") if isinstance(value, bytes) else str(value or "")


class _Body:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def stream(self, *args, **kwargs):
        yield self._content


def _refusal(request) -> AWSResponse:
    """The refusal in the shape the caller's protocol parses, so that it raises
    `ClientError` as AWS's own would."""
    authorization = _text(request.headers.get("Authorization"))
    scope = authorization.partition("Credential=")[2].split(",")[0].split("/")
    service = scope[3] if len(scope) > 3 else ""
    error = f"<Code>{_CODE}</Code><Message>{_MESSAGE}</Message>"
    headers = {"content-type": "text/xml", "x-amzn-errortype": _CODE}
    if service == "ec2":
        body = f"<Response><Errors><Error>{error}</Error></Errors></Response>"
    elif service in ("s3", "cloudfront", "route53"):
        body = f"<Error>{error}</Error>"
    elif "x-www-form-urlencoded" in _text(request.headers.get("Content-Type")):
        body = f"<ErrorResponse><Error>{error}</Error></ErrorResponse>"
    else:
        body = f'{{"__type":"{_CODE}","message":"{_MESSAGE}"}}'
        headers["content-type"] = "application/x-amz-json-1.0"
    status = 403 if service == "s3" else 400
    return AWSResponse(request.url, status, headers, _Body(body.encode()))


def allow_live(access_key: str) -> None:
    """Send requests signed with this key: the caller has asked for real AWS."""
    _live_keys.add(access_key)


def _signed_by_a_live_key(request) -> bool:
    authorization = _text(request.headers.get("Authorization"))
    return any(f"Credential={key}/" in authorization for key in _live_keys)


def install() -> None:
    send = URLLib3Session.send
    resolve = socket.getaddrinfo

    def _send(self, request):
        if not _is_aws(urlsplit(request.url).hostname):
            return send(self, request)
        if not _signed_by_a_live_key(request):
            return _refusal(request)
        _sending_live.on = True
        try:
            return send(self, request)
        finally:
            _sending_live.on = False

    def _getaddrinfo(host, *args, **kwargs):
        if _is_aws(host) and not getattr(_sending_live, "on", False):
            raise socket.gaierror(socket.EAI_NONAME, f"{host} refused in tests")
        return resolve(host, *args, **kwargs)

    URLLib3Session.send = _send
    socket.getaddrinfo = _getaddrinfo
