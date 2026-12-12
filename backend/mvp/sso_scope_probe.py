"""The scope probe: telling a user's own AWS session from one scoped down for a tool.

A signed `GetCallerIdentity` proves who signed it and nothing else. IAM cannot deny
that call, so temporary credentials narrowed with `sts:GetScopedCredentials`
(released 2026-12-12) still return the same Arn, even when the scope denies every
action, and could sign in as the user who handed them to a coding agent.

The CLI therefore signs a second request with the same credential: the probe,
`GetScopedCredentials` with a Policy that is not JSON (`PROBE_BODY`, shared with the
CLI through `contracts/sts_scope_probe.json`). STS authorizes the action before it
parses the Policy, so the probe is answered without issuing anything:

* 400 `MalformedPolicyDocument` -- the action was authorized: the session is not
  scoped, or its scope still allows `sts:GetScopedCredentials`.
* 403 `AccessDenied` -- the action was refused: a scope that does not allow it, an
  identity policy that lacks it, or a long-term key.

Measured against STS on 2026-12-13 in three regions, including an explicit
`Deny sts:GetScopedCredentials` next to `Allow *` (403) and a scoped
`GetSessionToken` session (403).

Why not the call that reports the layer count: `GetScopedCredentials` with a real
deny-all policy returns `ScopedPoliciesCount` and catches every scope, but it also
returns a credential. That credential denies everything yet passes
`GetCallerIdentity`, and the same signed request replays at STS for the SigV4 window
(200 at +600 s, measured), minting a fresh one each time. Whoever sees the request --
the gateway, its TLS edge -- could then sign in as the user at every other verifier
that trusts `GetCallerIdentity` (Vault, EKS). The probe mints nothing.

What the probe does not see, stated where it is relied on: a scope that itself allows
`sts:GetScopedCredentials` (`Allow *`, `sts:*`, a deny-list scope) answers like an
unscoped session. Adding `Deny sts:GetScopedCredentials` to a scope closes that.

The order "authorize, then parse" is observed, not documented. The canary below
checks it against STS in the background with the gateway's own credential, and
probe answers are trusted only while it passes.
"""
from __future__ import annotations

import enum
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Mapping, NoReturn, Optional
from urllib.parse import quote, urlparse

import httpx
from fastapi import HTTPException

from core.logging import get_logger

from .sso_sts import AUDIENCE_HEADER
from .sso_sts import _sigv4_parameters as sigv4_parameters

_log = get_logger(__name__)

STS_NS = "https://sts.amazonaws.com/doc/2011-06-15/"
#: A regional STS endpoint (`GetScopedCredentials` is not served on the global one).
REGIONAL_STS_HOST_RE = re.compile(r"^sts\.[a-z]{2}(-[a-z]+)+-\d\.amazonaws\.com$")

PROBE_ACTION = "GetScopedCredentials"
#: Byte for byte; never parsed (STS accepts a body that repeats a parameter, so a
#: parser here could read a different request than the one STS answers).
PROBE_BODY = (
    "Action=GetScopedCredentials&DurationSeconds=1"
    "&Policy=stratoclave-scope-probe&Version=2011-06-15"
)
PROBE_CONTENT_TYPE = "application/x-www-form-urlencoded"
UNSCOPED_ANSWER = (400, "MalformedPolicyDocument")
SCOPED_ANSWER = (403, "AccessDenied")

#: The only headers a probe may carry, and the only ones forwarded.
_PROBE_HEADERS = frozenset({
    "host", "content-type", "x-amz-date", "x-amz-security-token",
    "x-amz-content-sha256", "authorization", AUDIENCE_HEADER,
})
#: Headers the probe's signature must cover, so the binding below is to what STS
#: verified rather than to what the presenter wrote next to it.
_PROBE_SIGNED = frozenset({"host", "content-type", "x-amz-date", AUDIENCE_HEADER})
#: The probe and the GetCallerIdentity it accompanies are one sign-in attempt.
MAX_SIGNING_GAP_SECONDS = 60
_MAX_SKEW_SECONDS = 300


class Outcome(str, enum.Enum):
    UNSCOPED = "unscoped"            # 400 MalformedPolicyDocument
    REFUSED = "refused"              # 403 AccessDenied
    ANOMALY = "anomaly"              # 200: STS issued something for a malformed policy
    INDETERMINATE = "indeterminate"  # anything else: throttling, 5xx, transport


class Refusal(str, enum.Enum):
    """`detail.type` of a refused sign-in. The CLI branches on these, never on text."""

    #: Temporary credentials signed in without a probe on a gateway that requires it.
    PROBE_REQUIRED = "sts_scope_probe_required"
    #: STS refused the probe (403). `detail.hint` says which kind, for the message only.
    PROBE_REFUSED = "sts_scope_probe_refused"
    #: The probe could not be evaluated, or the canary does not currently vouch for it.
    PROBE_UNVERIFIED = "sts_scope_probe_unverified"
    #: The probe is not the same sign-in attempt as the GetCallerIdentity beside it.
    PROBE_UNBOUND = "sts_scope_probe_unbound"
    #: STS refused this access key's probe as scoped down before; its scope cannot
    #: have changed since, so it stays refused whatever STS answers now.
    KEY_REFUSED_BEFORE = "sts_scope_probe_key_refused"


def refuse(reason: Refusal, message: str, status_code: int = 401,
           hint: Optional[str] = None) -> NoReturn:
    _log.warning("sso_sts_scope_probe_refused", reason=reason.value, hint=hint, message=message)
    detail = {"type": reason.value, "message": message}
    if hint:
        detail["hint"] = hint
    raise HTTPException(status_code=status_code, detail=detail)


def scope_probe_required() -> bool:
    """On unless set to a falsy value, except in a local environment, where it is off
    unless set: a developer machine has no task role for the canary to check STS with.
    Strict, like `STRATOCLAVE_STS_AUDIENCE_REQUIRED`: a typo fails startup."""
    from core.deployment import is_local_environment, strict_flag

    return strict_flag("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", default=not is_local_environment())


# --------------------------------------------------------------- the request


@dataclass(frozen=True)
class ProbeRequest:
    host: str
    region: str
    access_key_id: str
    headers: Mapping[str, str]


def _lowered(headers: Mapping[str, str]) -> dict[str, str]:
    lowered = {k.lower(): v for k, v in headers.items()}
    if len(lowered) != len(headers):
        raise HTTPException(status_code=400, detail="header names repeat with different case")
    return lowered


def _signed_at(value: Optional[str]) -> datetime:
    try:
        return datetime.strptime(value or "", "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="the scope probe has no valid X-Amz-Date")


def validate_probe(method: str, url: str, headers: Mapping[str, str], body: str,
                   identity_headers: Mapping[str, str]) -> ProbeRequest:
    """Accept the probe in exactly one shape, bound to the GetCallerIdentity beside it.

    Shape: POST to the root of a regional STS endpoint, no query, the canonical body,
    an exact content type, no header outside the forwarded set. Binding: the same
    access key id (STS verifies both signatures against that key's secret, so a holder
    of a different credential cannot supply this half), the same session token, the
    same signed audience, signed within `MAX_SIGNING_GAP_SECONDS` of each other.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if method.upper() != "POST" or parsed.scheme != "https" or not REGIONAL_STS_HOST_RE.fullmatch(host):
        raise HTTPException(status_code=400, detail="the scope probe must be POSTed to a regional STS endpoint")
    if host != probe_host():
        # One endpoint, the one the canary checks: an answer from any other is one
        # nothing here vouches for.
        raise HTTPException(status_code=400, detail=f"the scope probe must be sent to {probe_host()}")
    if parsed.port or parsed.path not in ("", "/") or parsed.query or parsed.params or parsed.fragment:
        raise HTTPException(status_code=400, detail="the scope probe must be POSTed to / with no query string")
    if body != PROBE_BODY:
        raise HTTPException(status_code=400, detail="the scope probe must carry the canonical body")
    lowered = _lowered(headers)
    unexpected = sorted(set(lowered) - _PROBE_HEADERS)
    if unexpected:
        raise HTTPException(status_code=400, detail=f"the scope probe must not carry headers {unexpected}")
    if lowered.get("content-type", "").strip().lower() != PROBE_CONTENT_TYPE:
        raise HTTPException(status_code=400, detail=f"the scope probe must be sent as {PROBE_CONTENT_TYPE}")
    if lowered.get("host", host).strip().lower() != host:
        raise HTTPException(status_code=400, detail="the scope probe's Host header names another endpoint")
    signed_at = _signed_at(lowered.get("x-amz-date"))
    if abs((datetime.now(timezone.utc) - signed_at).total_seconds()) > _MAX_SKEW_SECONDS:
        raise HTTPException(status_code=400, detail="the scope probe's X-Amz-Date is out of range")

    params = sigv4_parameters(lowered.get("authorization", ""))
    signed = set(params["SignedHeaders"].split(";"))
    must_sign = _PROBE_SIGNED | ({"x-amz-security-token"} & set(lowered))
    if not must_sign <= signed:
        refuse(Refusal.PROBE_UNBOUND, f"the scope probe must sign {sorted(must_sign - signed)}", 400)
    key_id, _, scope = params["Credential"].partition("/")
    scope_parts = scope.split("/")
    region = host.split(".")[1]
    if len(scope_parts) != 4 or scope_parts[1:] != [region, "sts", "aws4_request"]:
        refuse(Refusal.PROBE_UNBOUND, "the scope probe must be signed for STS in its endpoint's region", 400)

    identity = _lowered(identity_headers)
    identity_params = sigv4_parameters(identity.get("authorization", ""))
    if not key_id or key_id != identity_params["Credential"].split("/", 1)[0]:
        refuse(Refusal.PROBE_UNBOUND, "the scope probe must be signed with the same access key", 400)
    if lowered.get("x-amz-security-token") != identity.get("x-amz-security-token"):
        refuse(Refusal.PROBE_UNBOUND, "the scope probe must carry the same session token", 400)
    audience = lowered.get(AUDIENCE_HEADER, "").strip().lower()
    if not audience or audience != identity.get(AUDIENCE_HEADER, "").strip().lower():
        refuse(Refusal.PROBE_UNBOUND, f"the scope probe must name the same {AUDIENCE_HEADER}", 400)
    gap = abs((signed_at - _signed_at(identity.get("x-amz-date"))).total_seconds())
    if gap > MAX_SIGNING_GAP_SECONDS:
        refuse(Refusal.PROBE_UNBOUND, "the scope probe was signed apart from the sign-in request", 400)
    return ProbeRequest(host=host, region=region, access_key_id=key_id,
                        headers={k: v for k, v in headers.items() if k.lower() in _PROBE_HEADERS})


# --------------------------------------------------------------- the answer


def classify(status_code: int, xml_text: str) -> tuple[Outcome, Optional[str]]:
    """STS's answer to a probe, read by status and the exact `Error/Code`.

    The second value is a hint taken from STS's message text. It chooses the message the
    caller reads and whether a refused key is remembered (`scoped_credential` only); it
    never turns a refusal into an acceptance. The canary logs when the hint for its own
    scoped session stops being `scoped_credential`, so a reworded message is noticed.
    """
    if status_code == 200:
        return Outcome.ANOMALY, None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return Outcome.INDETERMINATE, None
    error = root.find(f"{{{STS_NS}}}Error") if root.tag == f"{{{STS_NS}}}ErrorResponse" else None
    code_elem = error.find(f"{{{STS_NS}}}Code") if error is not None else None
    code = (code_elem.text or "").strip() if code_elem is not None else ""
    if (status_code, code) == UNSCOPED_ANSWER:
        return Outcome.UNSCOPED, None
    if (status_code, code) == SCOPED_ANSWER:
        message_elem = error.find(f"{{{STS_NS}}}Message")
        message = (message_elem.text or "") if message_elem is not None else ""
        if "long-term credentials" in message:
            return Outcome.REFUSED, "long_term_key"
        if "session policy" in message:
            return Outcome.REFUSED, "scoped_credential"
        return Outcome.REFUSED, "not_permitted"
    if (status_code, code) == (403, "InvalidClientTokenId"):
        # A session token not valid in this region, e.g. a gateway in an opt-in region
        # and a token from the global endpoint: permanent for this credential, so it is
        # a refusal rather than "try again".
        return Outcome.REFUSED, "region_not_enabled"
    return Outcome.INDETERMINATE, None


def send(host: str, headers: Mapping[str, str], body: str = PROBE_BODY) -> tuple[Outcome, Optional[str]]:
    """Forward a probe to the root of `host`, rebuilt rather than proxied, and classify
    STS's answer. A response body is read only for its error code."""
    try:
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            resp = client.post(f"https://{host}/", headers=dict(headers), content=body.encode())
    except httpx.HTTPError as e:
        _log.warning("sso_sts_scope_probe_unreachable", host=host, error=type(e).__name__)
        return Outcome.INDETERMINATE, None
    return classify(resp.status_code, resp.text)


# --------------------------------------------------------------- the endpoint


def gateway_region() -> str:
    import os

    return os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1"


def probe_host() -> str:
    """The one STS endpoint probes go to: the gateway's own region, which the canary
    checks and `/.well-known/stratoclave-config` advertises (`cli.sso`)."""
    return f"sts.{gateway_region()}.amazonaws.com"


# --------------------------------------------------------------- refused keys

#: How long a refused access key is remembered: the longest a scoped credential lives
#: (`DurationSeconds` up to 129600). A scoped credential's scope does not change, so
#: the same key answered unscoped later is STS answering inconsistently -- the case a
#: change rolling out unevenly across STS hosts would produce.
REFUSED_KEY_TTL_SECONDS = 129_600

#: Keys whose record could not be written, so a table error does not forget them.
_unrecorded_refused_keys: set[str] = set()


def _refused_key_id(access_key_id: str) -> str:
    import hashlib

    return "scope-refused:" + hashlib.sha256(access_key_id.encode()).hexdigest()


def remember_refused_key(access_key_id: str) -> None:
    from dynamo.sso_nonces import SsoNoncesRepository

    key = _refused_key_id(access_key_id)
    try:
        SsoNoncesRepository().mark(key, REFUSED_KEY_TTL_SECONDS)
    except Exception as e:
        _unrecorded_refused_keys.add(key)
        _log.error("sso_sts_scope_probe_refused_key_unrecorded", error=type(e).__name__)


def was_refused(access_key_id: str) -> Optional[bool]:
    """True when STS refused a probe for this key as scoped before; None when unknown."""
    from dynamo.sso_nonces import SsoNoncesRepository

    key = _refused_key_id(access_key_id)
    if key in _unrecorded_refused_keys:
        return True
    try:
        return SsoNoncesRepository().is_marked(key)
    except Exception as e:
        _log.error("sso_sts_scope_probe_refused_key_unreadable", error=type(e).__name__)
        return None


# --------------------------------------------------------------- the decision


def evaluate(probe: Optional[ProbeRequest], *, exempt: bool) -> tuple[str, Optional[str]]:
    """Send the probe (if any), keep what its answer teaches, and refuse the sign-in when
    the requirement is on and the answer does not show an unscoped session. `exempt` is a
    long-term IAM user key STS has verified. Returns the outcome and hint for the log."""
    if probe is None:
        if scope_probe_required() and not exempt:
            refuse(Refusal.PROBE_REQUIRED, (
                "only a long-term IAM user key may sign in without the scope probe on this "
                "gateway; update the CLI to 0.2.2 or later"))
        return "absent", None

    outcome, hint = send(probe.host, probe.headers)
    refused_before: Optional[bool] = False
    if outcome is Outcome.ANOMALY:
        record_anomaly("a probe was answered 200")
    elif outcome is Outcome.REFUSED and hint == "scoped_credential":
        remember_refused_key(probe.access_key_id)
    elif outcome is Outcome.UNSCOPED:
        refused_before = was_refused(probe.access_key_id)
        if refused_before:
            _log.error("sso_sts_scope_probe_inconsistent", host=probe.host)
            request_canary_run()
    label = "refused_before" if refused_before else outcome.value

    if not scope_probe_required() or exempt:
        return label, hint
    if refused_before:
        refuse(Refusal.KEY_REFUSED_BEFORE, (
            "STS refused the scope probe for these credentials before as scoped down for a "
            "tool; sign in with your own session"))
    if outcome is Outcome.REFUSED:
        refuse(Refusal.PROBE_REFUSED, _REFUSED_MESSAGES.get(hint, _REFUSED_MESSAGES["not_permitted"]),
               hint=hint)
    if outcome is not Outcome.UNSCOPED or refused_before is None or not canary_vouches():
        refuse(Refusal.PROBE_UNVERIFIED,
               "the scope probe could not be verified right now; try again shortly", 503)
    return label, hint


#: Messages for a refused probe, by `classify`'s hint.
_REFUSED_MESSAGES = {
    "scoped_credential": ("these AWS credentials were scoped down with GetScopedCredentials; "
                          "sign in with your own session, not a credential handed to a tool"),
    "not_permitted": ("STS refused the scope probe: allow sts:GetScopedCredentials for this "
                      "role (it acts on arn:aws:sts::<account>:self), or the credentials were "
                      "scoped down for a tool"),
    "long_term_key": ("a long-term key cannot take the scope probe, and STS did not report an "
                      "IAM user for it"),
    "region_not_enabled": ("these credentials are not valid in the gateway's region; use "
                           "credentials from a session valid there"),
}


# --------------------------------------------------------------- the canary

#: How often the canary checks the probe endpoint, in the background.
CANARY_INTERVAL_SECONDS = 60
#: How soon it tries again after getting no answer.
CANARY_RETRY_SECONDS = 10
#: How long the last pass vouches: three intervals plus two worst-case runs (three STS
#: calls of up to 10 seconds each), so one unanswered run never lapses it.
CANARY_GRACE_SECONDS = 3 * CANARY_INTERVAL_SECONDS + 60
#: How long a wrong answer stops the gateway trusting probe answers, at least. A
#: change rolling out unevenly can pass the canary on some hosts while failing on
#: others, so passes alone do not clear it. Shared by every task through the nonces
#: table, so a restart or another task does not clear it.
CANARY_FAILURE_HOLD_SECONDS = 3600
_SHARED_FAILURE_KEY = "scope-canary-failed"

#: What the canary scopes the gateway's own session to: an allowance that does not
#: include `sts:GetScopedCredentials`, so STS must refuse the probe signed with it.
#: Minting with this policy for 60 seconds was measured on 2026-12-13.
_CANARY_POLICY = json.dumps(
    {"Version": "2012-10-17",
     "Statement": [{"Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"}]},
    separators=(",", ":"),
)
_CANARY_MINT_BODY = (
    "Action=GetScopedCredentials&DurationSeconds=60&Policy="
    + quote(_CANARY_POLICY, safe="") + "&Version=2011-06-15"
)


class CanaryResult(str, enum.Enum):
    PASS = "pass"
    #: STS answered in a way this module does not rely on.
    FAIL = "fail"
    #: The gateway's own setup is wrong (its role lacks the action): not trusted until
    #: the next pass, without the hold, since fixing it is the operator's next step.
    MISCONFIGURED = "misconfigured"
    INDETERMINATE = "indeterminate"


@dataclass
class _CanaryState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_pass: Optional[float] = None
    failed_at: Optional[float] = None
    misconfigured: bool = False
    #: Whether another task recorded a failure still inside its hold, as last read.
    shared_failure: bool = False
    wake: threading.Event = field(default_factory=threading.Event)


_state = _CanaryState()


def _signed_headers(credentials, region: str, host: str, body: str) -> dict[str, str]:
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    request = AWSRequest(method="POST", url=f"https://{host}/", data=body,
                         headers={"Content-Type": PROBE_CONTENT_TYPE})
    SigV4Auth(credentials, "sts", region).add_auth(request)
    return dict(request.headers.items())


def _gateway_credentials():
    import boto3

    found = boto3.Session().get_credentials()
    return found.get_frozen_credentials() if found is not None else None


def _mint_scoped(credentials, region: str, host: str):
    """`(credentials, None)` for the gateway's own session scoped by `_CANARY_POLICY`,
    held in memory only, or `(None, (result, reason))`."""
    from botocore.credentials import ReadOnlyCredentials

    headers = _signed_headers(credentials, region, host, _CANARY_MINT_BODY)
    try:
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            resp = client.post(f"https://{host}/", headers=headers, content=_CANARY_MINT_BODY.encode())
    except httpx.HTTPError:
        return None, (CanaryResult.INDETERMINATE, "no answer to the scoping request")
    if resp.status_code != 200:
        code = ""
        try:
            code = (ET.fromstring(resp.text).findtext(f"{{{STS_NS}}}Error/{{{STS_NS}}}Code") or "")
        except ET.ParseError:
            pass
        if code in _MINT_MISCONFIGURED:
            return None, (CanaryResult.MISCONFIGURED, f"STS refused to scope the gateway's own session ({code})")
        return None, (CanaryResult.INDETERMINATE, f"STS did not scope the gateway's own session ({code or resp.status_code})")
    result = ET.fromstring(resp.text).find(f"{{{STS_NS}}}GetScopedCredentialsResult/{{{STS_NS}}}Credentials")
    values = [result.findtext(f"{{{STS_NS}}}{k}") if result is not None else None
              for k in ("AccessKeyId", "SecretAccessKey", "SessionToken")]
    if not all(values):
        return None, (CanaryResult.INDETERMINATE, "the scoped session came back incomplete")
    return ReadOnlyCredentials(*values), None


#: Answers to the canary's scoping request that mean the gateway's setup is wrong.
#: Anything else that is not a 200 (throttling, an expired or rotated credential, a
#: clock step) is no answer.
_MINT_MISCONFIGURED = frozenset({"AccessDenied", "ValidationError", "MalformedPolicyDocument",
                                 "PackedPolicyTooLarge"})


def run_canary(host: str) -> tuple[CanaryResult, str]:
    """Check against STS that the probe still tells the two answers apart.

    Positive control: the probe signed with the gateway's own session must be answered
    `UNSCOPED`. Negative control: signed with that session scoped by `_CANARY_POLICY`,
    it must be answered `REFUSED`. Both go through `send`, the path user probes take.
    """
    credentials = _gateway_credentials()
    if credentials is None:
        return CanaryResult.INDETERMINATE, "the gateway has no AWS credentials"
    region = host.split(".")[1]
    outcome, hint = send(host, _signed_headers(credentials, region, host, PROBE_BODY))
    if outcome is Outcome.INDETERMINATE or hint == "region_not_enabled":
        return CanaryResult.INDETERMINATE, "no usable answer to the positive control"
    if outcome is Outcome.REFUSED:
        return CanaryResult.MISCONFIGURED, ("the gateway's own session was refused the probe; "
                                            "its role needs sts:GetScopedCredentials")
    if outcome is not Outcome.UNSCOPED:
        return CanaryResult.FAIL, (f"the gateway's own session was answered {outcome.value}; "
                                   "STS no longer answers an unscoped probe as malformed")
    scoped, failure = _mint_scoped(credentials, region, host)
    if scoped is None:
        return failure
    outcome, hint = send(host, _signed_headers(scoped, region, host, PROBE_BODY))
    if outcome is Outcome.INDETERMINATE or hint == "region_not_enabled":
        # STS did not recognise the minted session, so it never reached authorization.
        return CanaryResult.INDETERMINATE, "no usable answer to the negative control"
    if outcome is not Outcome.REFUSED:
        return CanaryResult.FAIL, (f"a scoped session was answered {outcome.value}; STS no "
                                   "longer refuses the probe before parsing it")
    if hint != "scoped_credential":
        _log.warning("sso_sts_scope_canary_hint_changed", host=host, hint=hint)
    return CanaryResult.PASS, "ok"


def _shared_failure_marked() -> bool:
    from dynamo.sso_nonces import SsoNoncesRepository

    return SsoNoncesRepository().is_marked(_SHARED_FAILURE_KEY)


def _mark_shared_failure() -> None:
    from dynamo.sso_nonces import SsoNoncesRepository

    SsoNoncesRepository().mark(_SHARED_FAILURE_KEY, CANARY_FAILURE_HOLD_SECONDS)


def _record(result: CanaryResult, reason: str, now: float) -> None:
    host = probe_host()
    with _state.lock:
        if result is CanaryResult.PASS:
            _state.last_pass = now
            _state.misconfigured = False
            if _state.failed_at is not None and now - _state.failed_at >= CANARY_FAILURE_HOLD_SECONDS:
                _state.failed_at = None
                _log.warning("sso_sts_scope_canary_cleared", host=host)
        elif result is CanaryResult.FAIL:
            _state.failed_at = now
            _log.error("sso_sts_scope_canary_failed", host=host, reason=reason)
        elif result is CanaryResult.MISCONFIGURED:
            _state.misconfigured = True
            # An error only once refusing depends on it; while report-only, a warning.
            log = _log.error if scope_probe_required() else _log.warning
            log("sso_sts_scope_canary_misconfigured", host=host, reason=reason)
        else:
            _log.warning("sso_sts_scope_canary_indeterminate", host=host, reason=reason)
    if result is CanaryResult.FAIL:
        try:
            _mark_shared_failure()
        except Exception as e:
            _log.error("sso_sts_scope_canary_failure_unshared", error=type(e).__name__)


def check_once(*, runner: Callable[[str], tuple[CanaryResult, str]] = run_canary,
               clock: Callable[[], float] = time.monotonic,
               shared: Callable[[], bool] = _shared_failure_marked) -> CanaryResult:
    """Run the canary once, read whether another task recorded a failure, and record
    both. Never raises."""
    try:
        result, reason = runner(probe_host())
    except Exception as e:
        result, reason = CanaryResult.INDETERMINATE, f"the canary raised {type(e).__name__}"
    try:
        shared_failure = shared()
    except Exception as e:
        # Unknown counts as failed: the hold must not lapse because the table did. A
        # failure the runner saw is still recorded and shared.
        shared_failure = True
        _log.warning("sso_sts_scope_canary_shared_unreadable", error=type(e).__name__)
        if result is CanaryResult.PASS:
            result, reason = CanaryResult.INDETERMINATE, (
                f"could not read the shared failure record ({type(e).__name__})")
    with _state.lock:
        _state.shared_failure = shared_failure
    _record(result, reason, clock())
    return result


def record_anomaly(reason: str, *, clock: Callable[[], float] = time.monotonic) -> None:
    """STS answered a user's probe 200: not an answer this module relies on."""
    _record(CanaryResult.FAIL, reason, clock())


def request_canary_run() -> None:
    """Ask the background canary to check now rather than at its next interval."""
    _state.wake.set()


def canary_vouches(*, clock: Callable[[], float] = time.monotonic) -> bool:
    """Whether probe answers are trusted right now. A read of the state the background
    canary keeps; never does I/O."""
    now = clock()
    with _state.lock:
        if _state.failed_at is not None or _state.misconfigured or _state.shared_failure:
            return False
        return _state.last_pass is not None and now - _state.last_pass <= CANARY_GRACE_SECONDS


def _canary_loop() -> None:
    while True:
        try:
            result = check_once()
        except Exception as e:  # check_once does not raise; this keeps the thread alive if it ever does
            _log.error("sso_sts_scope_canary_loop_error", error=type(e).__name__)
            result = CanaryResult.INDETERMINATE
        delay = CANARY_RETRY_SECONDS if result is CanaryResult.INDETERMINATE else CANARY_INTERVAL_SECONDS
        _state.wake.wait(delay)
        _state.wake.clear()


def validate_scope_probe_config() -> None:
    """Startup: read the flag strictly and say plainly when it is off. Outside a local
    environment, or whenever the requirement is on, start the background canary, so its
    result is in the logs before an operator relies on it."""
    from core.deployment import is_local_environment

    required = scope_probe_required()
    if not required:
        _log.warning(
            "sso_sts_scope_probe_not_required",
            note=("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED is off: temporary AWS credentials "
                  "scoped down with sts:GetScopedCredentials can still sign in; probe "
                  "results are only logged"),
        )
    if required or not is_local_environment():
        threading.Thread(target=_canary_loop, name="scope-probe-canary", daemon=True).start()


def _reset_for_tests() -> None:
    with _state.lock:
        _state.last_pass = _state.failed_at = None
        _state.misconfigured = _state.shared_failure = False
    _unrecorded_refused_keys.clear()
