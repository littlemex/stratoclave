"""Answer a test's request to AWS locally instead of sending it.

Code that a test does not mock (the app's lifespan reading the model registry,
for one) does reach for AWS. CI gets AWS's refusal of the dummy credentials and
carries on; a machine with no route to AWS hangs on the same call. This gives
both the same refusal. Requests moto handles never get this far, and the opt-in
live checks lift it through `live_aws.real_session`.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session

_live = False
_REFUSAL = (
    b'{"__type":"com.amazon.coral.service#UnrecognizedClientException",'
    b'"message":"The security token included in the request is invalid."}'
)


class _Body:
    def stream(self, *args, **kwargs):
        yield _REFUSAL


def allow_live() -> None:
    """Let requests through: the caller has asked for real AWS."""
    global _live
    _live = True


def install() -> None:
    send = URLLib3Session.send

    def _send(self, request):
        host = urlsplit(request.url).hostname or ""
        if not _live and host.endswith(".amazonaws.com"):
            return AWSResponse(
                request.url,
                400,
                {"content-type": "application/x-amz-json-1.0"},
                _Body(),
            )
        return send(self, request)

    URLLib3Session.send = _send
