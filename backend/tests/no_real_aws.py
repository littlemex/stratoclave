"""Answer a test's request to AWS locally instead of sending it.

Code that a test does not mock (the app's lifespan reading the model registry,
for one) does reach for AWS. CI gets AWS's refusal of the dummy credentials and
carries on; a machine with no route to AWS hangs on the same call. This gives
both the same refusal. Requests moto handles never get this far. An opt-in live
check registers its own access key with `allow_live` (`live_aws.real_session`
does), and only requests signed with a registered key are sent.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session

_live_keys: set[str] = set()
_REFUSAL = (
    b'{"__type":"com.amazon.coral.service#UnrecognizedClientException",'
    b'"message":"The security token included in the request is invalid."}'
)


class _Body:
    def stream(self, *args, **kwargs):
        yield _REFUSAL


def allow_live(access_key: str) -> None:
    """Send requests signed with this key: the caller has asked for real AWS."""
    _live_keys.add(access_key)


def _signed_by_a_live_key(request) -> bool:
    authorization = request.headers.get("Authorization") or ""
    if isinstance(authorization, bytes):
        authorization = authorization.decode("latin-1")
    return any(f"Credential={key}/" in authorization for key in _live_keys)


def install() -> None:
    send = URLLib3Session.send

    def _send(self, request):
        host = urlsplit(request.url).hostname or ""
        if host.endswith(".amazonaws.com") and not _signed_by_a_live_key(request):
            return AWSResponse(
                request.url,
                400,
                {"content-type": "application/x-amz-json-1.0"},
                _Body(),
            )
        return send(self, request)

    URLLib3Session.send = _send
