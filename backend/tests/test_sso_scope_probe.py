"""The scope probe (`mvp.sso_scope_probe`): the second signed request a sign-in with
temporary credentials carries, which tells the user's own session from one scoped
down with `sts:GetScopedCredentials` for a tool.

The STS answers below are the shapes real STS returned on 2026-12-13, with values
replaced.
"""
from __future__ import annotations

import json
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from mvp import sso_scope_probe as probe
from mvp import sso_sts

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "contracts" / "sts_scope_probe.json").read_text())
HOST = "sts.us-east-1.amazonaws.com"
URL = f"https://{HOST}/"
GCI_BODY = "Action=GetCallerIdentity&Version=2011-06-15"
ASSUMED = "arn:aws:sts::123456789012:assumed-role/dev/alice"
IAM_USER = "arn:aws:iam::123456789012:user/alice"
MINTED_SECRET = "MINTED-SECRET-MUST-NEVER-BE-LOGGED"
#: The real function, kept before the autouse fixture stands it in for most tests.
CANARY_VOUCHES = probe.canary_vouches


def _gci(arn=ASSUMED, user_id="AROAEXAMPLE:alice") -> str:
    return ('<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
            f"<GetCallerIdentityResult><Arn>{arn}</Arn><UserId>{user_id}</UserId>"
            "<Account>123456789012</Account></GetCallerIdentityResult></GetCallerIdentityResponse>")


def _err(code: str, message: str = "m") -> str:
    return ('<ErrorResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><Error>'
            f"<Type>Sender</Type><Code>{code}</Code><Message>{message}</Message>"
            "</Error><RequestId>r</RequestId></ErrorResponse>")


UNSCOPED = (400, _err("MalformedPolicyDocument", "Unexpected IOException: Unexpected character"))
SCOPED = (403, _err("AccessDenied", "User: arn:aws:sts::123456789012:assumed-role/dev/alice is not "
                    "authorized to perform: sts:GetScopedCredentials on resource: "
                    "arn:aws:sts::123456789012:self because no session policy allows the "
                    "sts:GetScopedCredentials action"))
NOT_PERMITTED = (403, _err("AccessDenied", "User: x is not authorized to perform: "
                           "sts:GetScopedCredentials because no identity-based policy allows it"))
LONG_TERM = (403, _err("AccessDenied", "Cannot call GetScopedCredentials with long-term credentials. "
                       "Use GetSessionToken to obtain temporary security credentials first"))


def _now(delta: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta)).strftime("%Y%m%dT%H%M%SZ")


def _headers(key="ASIAEXAMPLE", token="tok", audience="d1.cloudfront.net", date=None,
             region="us-east-1", host=HOST, signed_extra=(), unsigned=(), extra=None,
             signature="abc"):
    h = {"host": host, "content-type": "application/x-www-form-urlencoded",
         "x-amz-date": date or _now()}
    if token is not None:
        h["x-amz-security-token"] = token
    if audience is not None:
        h["x-stratoclave-audience"] = audience
    signed = sorted((set(h) | set(signed_extra)) - set(unsigned))
    h["authorization"] = (f"AWS4-HMAC-SHA256 Credential={key}/20261213/{region}/sts/aws4_request, "
                          f"SignedHeaders={';'.join(signed)}, Signature={signature}")
    h.update(extra or {})
    return h


class _Sts:
    """A fake STS that answers GetCallerIdentity with `identity` and the probe with
    `probe`, recording what the gateway sent."""

    def __init__(self, identity=(200, _gci()), probe_answer=UNSCOPED):
        self.identity, self.probe, self.calls = identity, probe_answer, []

    def install(self, monkeypatch):
        sts = self

        class _Resp:
            def __init__(self, status, text):
                self.status_code, self.text = status, text

        class _Client:
            def __init__(self, *a, **k):
                sts.client_kwargs = k
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def request(self, method, url, headers, content):
                return self.post(url, headers=headers, content=content)
            def post(self, url, headers, content):
                body = content.decode()
                sts.calls.append({"url": url, "headers": dict(headers), "body": body})
                return _Resp(*(sts.probe if body == probe.PROBE_BODY else sts.identity))

        monkeypatch.setattr(sso_sts.httpx, "Client", _Client)
        return self


@pytest.fixture(autouse=True)
def _gateway(monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_API_ENDPOINT", "https://d1.cloudfront.net")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    for name in ("STRATOCLAVE_STS_AUDIENCES", "STRATOCLAVE_STS_AUDIENCE_REQUIRED",
                 "STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED"):
        monkeypatch.delenv(name, raising=False)
    import dynamo.sso_nonces as nonces
    consumed: list[str] = []

    def consume(self, *, authorization, x_amz_date):
        if authorization in consumed:
            raise nonces.NonceReplayError("replay")
        consumed.append(authorization)

    monkeypatch.setattr(nonces.SsoNoncesRepository, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(nonces.SsoNoncesRepository, "consume", consume)
    marks: dict[str, int] = {}
    monkeypatch.setattr(nonces.SsoNoncesRepository, "mark",
                        lambda self, key, ttl_seconds: marks.__setitem__(key, ttl_seconds))
    monkeypatch.setattr(nonces.SsoNoncesRepository, "is_marked", lambda self, key: key in marks)
    monkeypatch.setattr(probe, "canary_vouches", lambda **k: True)
    probe._reset_for_tests()
    yield consumed
    probe._reset_for_tests()


def _required(monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", "true")


def _probe(headers=None, url=URL, body=None, method="POST"):
    return sso_sts.SignedStsRequest(method=method, url=url, headers=headers or _headers(signature="probe"),
                                    body=probe.PROBE_BODY if body is None else body)


def _verify(identity_headers=None, scope_probe="default"):
    identity_headers = identity_headers or _headers()
    if scope_probe == "default":
        scope_probe = _probe(_headers(date=identity_headers["x-amz-date"], signature="probe"))
    return sso_sts.verify_and_call_sts("POST", URL, identity_headers, GCI_BODY, scope_probe=scope_probe)


def _refusal(exc: pytest.ExceptionInfo):
    detail = exc.value.detail
    return detail["type"] if isinstance(detail, dict) else detail


@pytest.fixture
def logs(monkeypatch):
    seen: list[tuple[str, dict]] = []

    class _Log:
        def _record(self, event, **fields):
            seen.append((event, fields))
        info = warning = error = _record

    monkeypatch.setattr(sso_sts, "_log", _Log())
    monkeypatch.setattr(probe, "_log", _Log())
    return seen


# --- the contract ---------------------------------------------------------------------------


def test_the_probe_is_the_shared_contract():
    assert probe.PROBE_BODY == CONTRACT["body"]
    assert probe.PROBE_CONTENT_TYPE == CONTRACT["content_type"]
    assert probe.PROBE_ACTION == CONTRACT["action"]
    assert probe.UNSCOPED_ANSWER == (CONTRACT["unscoped_status"], CONTRACT["unscoped_error_code"])
    assert probe.SCOPED_ANSWER == (CONTRACT["scoped_status"], CONTRACT["scoped_error_code"])
    assert "Policy=stratoclave-scope-probe" in probe.PROBE_BODY


# --- reading STS's answer -------------------------------------------------------------------


@pytest.mark.parametrize("answer, outcome, hint", [
    (UNSCOPED, probe.Outcome.UNSCOPED, None),
    (SCOPED, probe.Outcome.REFUSED, "scoped_credential"),
    (NOT_PERMITTED, probe.Outcome.REFUSED, "not_permitted"),
    (LONG_TERM, probe.Outcome.REFUSED, "long_term_key"),
    ((200, "<anything/>"), probe.Outcome.ANOMALY, None),
    ((400, _err("ValidationError")), probe.Outcome.INDETERMINATE, None),
    ((403, _err("ExpiredToken")), probe.Outcome.INDETERMINATE, None),
    ((400, _err("Throttling")), probe.Outcome.INDETERMINATE, None),
    ((503, _err("ServiceUnavailable")), probe.Outcome.INDETERMINATE, None),
    ((400, "not xml"), probe.Outcome.INDETERMINATE, None),
    ((400, _err("MalformedPolicyDocument").replace("ErrorResponse", "Other")), probe.Outcome.INDETERMINATE, None),
    ((403, _err("MalformedPolicyDocument")), probe.Outcome.INDETERMINATE, None),
    ((400, _err("AccessDenied")), probe.Outcome.INDETERMINATE, None),
])
def test_an_answer_is_read_by_status_and_exact_error_code(answer, outcome, hint):
    assert probe.classify(*answer) == (outcome, hint)


# --- report-only (the requirement off) ------------------------------------------------------


def test_an_unscoped_session_signs_in_and_both_requests_reach_sts(monkeypatch, logs):
    sts = _Sts().install(monkeypatch)
    identity = _verify()
    assert identity.arn == ASSUMED
    assert [c["body"] for c in sts.calls] == [GCI_BODY, probe.PROBE_BODY]
    assert sts.calls[1]["url"] == URL
    assert sts.client_kwargs.get("follow_redirects") is False
    verified = [f for e, f in logs if e == "sso_sts_exchange_verified"]
    assert verified[0]["scope_probe"] == "unscoped"


def test_while_not_required_a_refused_probe_is_only_reported(monkeypatch, logs):
    _Sts(probe_answer=SCOPED).install(monkeypatch)
    assert _verify().arn == ASSUMED
    verified = [f for e, f in logs if e == "sso_sts_exchange_verified"][0]
    assert (verified["scope_probe"], verified["scope_probe_hint"]) == ("refused", "scoped_credential")


def test_while_not_required_a_sign_in_without_a_probe_is_accepted(monkeypatch, logs):
    _Sts().install(monkeypatch)
    assert _verify(scope_probe=None).arn == ASSUMED
    assert [f for e, f in logs if e == "sso_sts_exchange_verified"][0]["scope_probe"] == "absent"


# --- the requirement on ---------------------------------------------------------------------


def test_once_required_temporary_credentials_without_a_probe_are_refused_before_sts(monkeypatch):
    _required(monkeypatch)
    sts = _Sts().install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(scope_probe=None)
    assert _refusal(exc) == "sts_scope_probe_required"
    assert sts.calls == []


def test_once_required_a_long_term_iam_user_key_signs_in_without_a_probe(monkeypatch):
    _required(monkeypatch)
    _Sts(identity=(200, _gci(IAM_USER, "AIDAEXAMPLE"))).install(monkeypatch)
    identity = _verify(_headers(key="AKIAEXAMPLE", token=None), scope_probe=None)
    assert identity.identity_type == "iam_user"


def test_once_required_an_akia_claim_is_believed_only_when_sts_reports_an_iam_user(monkeypatch):
    _required(monkeypatch)
    _Sts().install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(_headers(key="AKIAEXAMPLE", token=None), scope_probe=None)
    assert _refusal(exc) == "sts_scope_probe_required"


def test_once_required_an_akia_key_with_a_session_token_is_not_long_term(monkeypatch):
    _required(monkeypatch)
    sts = _Sts(identity=(200, _gci(IAM_USER, "AIDAEXAMPLE"))).install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(_headers(key="AKIAEXAMPLE", token="tok"), scope_probe=None)
    assert _refusal(exc) == "sts_scope_probe_required"
    assert sts.calls == []


def test_once_required_an_unscoped_probe_signs_in(monkeypatch):
    _required(monkeypatch)
    _Sts().install(monkeypatch)
    assert _verify().arn == ASSUMED


def test_a_get_session_token_session_takes_the_probe(monkeypatch):
    _required(monkeypatch)
    _Sts(identity=(200, _gci(IAM_USER, "AIDAEXAMPLE"))).install(monkeypatch)
    assert _verify().identity_type == "iam_user"


@pytest.mark.parametrize("answer, hint", [(SCOPED, "scoped_credential"), (NOT_PERMITTED, "not_permitted")])
def test_once_required_a_refused_probe_refuses_the_sign_in(monkeypatch, answer, hint):
    _required(monkeypatch)
    _Sts(probe_answer=answer).install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify()
    assert exc.value.status_code == 401
    assert exc.value.detail["type"] == "sts_scope_probe_refused"
    assert exc.value.detail["hint"] == hint


@pytest.mark.parametrize("answer", [(400, _err("Throttling")), (503, "down"), (200, "<x/>")])
def test_once_required_an_answer_that_is_neither_is_not_proof(monkeypatch, answer):
    _required(monkeypatch)
    _Sts(probe_answer=answer).install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify()
    assert exc.value.status_code == 503
    assert _refusal(exc) == "sts_scope_probe_unverified"


def test_once_required_an_unscoped_answer_is_not_trusted_while_the_canary_fails(monkeypatch):
    _required(monkeypatch)
    _Sts().install(monkeypatch)
    monkeypatch.setattr(probe, "canary_vouches", lambda **k: False)
    with pytest.raises(HTTPException) as exc:
        _verify()
    assert _refusal(exc) == "sts_scope_probe_unverified"


def test_a_probe_answered_200_marks_the_canary_failed(monkeypatch, logs):
    _Sts(probe_answer=(200, "<x/>")).install(monkeypatch)
    _verify()
    assert probe._state.failed_at is not None
    assert any(e == "sso_sts_scope_canary_failed" for e, _ in logs)


def _second_attempt():
    second = _headers(signature="second")
    return _verify(second, scope_probe=_probe(_headers(date=second["x-amz-date"], signature="probe2")))


def test_a_key_refused_as_scoped_stays_refused_and_wakes_the_canary(monkeypatch, logs):
    _required(monkeypatch)
    sts = _Sts(probe_answer=SCOPED).install(monkeypatch)
    with pytest.raises(HTTPException):
        _verify()
    sts.probe = UNSCOPED
    probe._state.wake.clear()
    with pytest.raises(HTTPException) as exc:
        _second_attempt()
    assert _refusal(exc) == "sts_scope_probe_key_refused"
    assert probe._state.failed_at is None, "user traffic must not fail the gateway as a whole"
    assert probe._state.wake.is_set()
    assert any(e == "sso_sts_scope_probe_inconsistent" for e, _ in logs)


def test_a_key_refused_for_lacking_the_permission_is_not_remembered(monkeypatch):
    _required(monkeypatch)
    sts = _Sts(probe_answer=NOT_PERMITTED).install(monkeypatch)
    with pytest.raises(HTTPException):
        _verify()
    sts.probe = UNSCOPED
    assert _second_attempt().arn == ASSUMED


def test_a_refused_key_whose_record_could_not_be_written_is_still_remembered(monkeypatch):
    _required(monkeypatch)
    import dynamo.sso_nonces as nonces

    def unwritable(self, key, ttl_seconds):
        raise RuntimeError("throttled")

    monkeypatch.setattr(nonces.SsoNoncesRepository, "mark", unwritable)
    sts = _Sts(probe_answer=SCOPED).install(monkeypatch)
    with pytest.raises(HTTPException):
        _verify()
    sts.probe = UNSCOPED
    with pytest.raises(HTTPException) as exc:
        _second_attempt()
    assert _refusal(exc) == "sts_scope_probe_key_refused"


def test_while_not_required_a_remembered_key_is_reported(monkeypatch, logs):
    sts = _Sts(probe_answer=SCOPED).install(monkeypatch)
    _verify()
    sts.probe = UNSCOPED
    _second_attempt()
    verified = [f for e, f in logs if e == "sso_sts_exchange_verified"]
    assert verified[-1]["scope_probe"] == "refused_before"


def test_once_required_an_unreadable_refused_key_record_fails_closed(monkeypatch):
    _required(monkeypatch)
    _Sts().install(monkeypatch)
    import dynamo.sso_nonces as nonces

    def unreadable(self, key):
        raise RuntimeError("table unavailable")

    monkeypatch.setattr(nonces.SsoNoncesRepository, "is_marked", unreadable)
    with pytest.raises(HTTPException) as exc:
        _verify()
    assert _refusal(exc) == "sts_scope_probe_unverified"


def test_the_caller_is_charged_before_the_probe_is_sent(monkeypatch):
    _required(monkeypatch)
    sts = _Sts(probe_answer=SCOPED).install(monkeypatch)
    charged = []
    identity = _headers()
    with pytest.raises(HTTPException):
        sso_sts.verify_and_call_sts(
            "POST", URL, identity, GCI_BODY,
            scope_probe=_probe(_headers(date=identity["x-amz-date"], signature="probe")),
            on_verified=lambda who: charged.append((who.arn, len(sts.calls))))
    assert charged == [(ASSUMED, 1)], "charged after GetCallerIdentity, before the probe"


def test_a_token_not_valid_in_the_gateways_region_is_a_refusal_not_a_retry(monkeypatch):
    _required(monkeypatch)
    _Sts(probe_answer=(403, _err("InvalidClientTokenId"))).install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify()
    assert exc.value.detail["type"] == "sts_scope_probe_refused"
    assert exc.value.detail["hint"] == "region_not_enabled"


def test_a_probe_for_any_region_but_the_gateways_own_is_refused(monkeypatch):
    sts = _Sts().install(monkeypatch)
    other = "sts.us-west-2.amazonaws.com"
    with pytest.raises(HTTPException) as exc:
        _verify(scope_probe=_probe(_headers(host=other, region="us-west-2", signature="probe"),
                                   url=f"https://{other}/"))
    assert exc.value.status_code == 400
    assert sts.calls == []


# --- one shape, bound to the GetCallerIdentity beside it ------------------------------------


@pytest.mark.parametrize("body", [
    "",
    GCI_BODY,
    probe.PROBE_BODY + "&Policy=%7B%7D",
    probe.PROBE_BODY.replace("DurationSeconds=1", "DurationSeconds=900"),
    probe.PROBE_BODY.replace("stratoclave-scope-probe", "%7B%7D"),
    "Version=2011-06-15&Action=GetScopedCredentials&DurationSeconds=1&Policy=stratoclave-scope-probe",
])
def test_any_body_but_the_canonical_one_is_refused_before_sts(monkeypatch, body):
    sts = _Sts().install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(scope_probe=_probe(body=body))
    assert exc.value.status_code == 400
    assert sts.calls == []


@pytest.mark.parametrize("url", [
    "https://sts.amazonaws.com/", "https://sts.us-east-1.amazonaws.com/x",
    "https://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity",
    "https://sts.us-east-1.amazonaws.com:8443/", "http://sts.us-east-1.amazonaws.com/",
    "https://sts.us-east-1.amazonaws.com.evil.example/", "https://evil.example/",
])
def test_a_probe_sent_anywhere_but_a_regional_root_is_refused(monkeypatch, url):
    sts = _Sts().install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(scope_probe=_probe(url=url))
    assert exc.value.status_code == 400
    assert sts.calls == []


@pytest.mark.parametrize("headers", [
    _headers(extra={"x-amz-target": "AWSSecurityTokenServiceV20110615.GetCallerIdentity"}),
    _headers(extra={"accept": "application/json"}),
    _headers(extra={"content-type": "application/json"}),
    _headers(host="sts.us-west-2.amazonaws.com"),
])
def test_a_probe_header_outside_the_one_shape_is_refused(monkeypatch, headers):
    sts = _Sts().install(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _verify(scope_probe=_probe(headers))
    assert exc.value.status_code == 400
    assert sts.calls == []


@pytest.mark.parametrize("probe_headers", [
    pytest.param(lambda d: _headers(key="ASIAOTHER", date=d), id="another-access-key"),
    pytest.param(lambda d: _headers(token="other", date=d), id="another-session-token"),
    pytest.param(lambda d: _headers(token=None, date=d), id="no-session-token"),
    pytest.param(lambda d: _headers(audience="other.example", date=d), id="another-audience"),
    pytest.param(lambda d: _headers(audience=None, date=d), id="no-audience"),
    pytest.param(lambda d: _headers(unsigned=("x-stratoclave-audience",), date=d), id="audience-unsigned"),
    pytest.param(lambda d: _headers(unsigned=("x-amz-security-token",), date=d), id="token-unsigned"),
    pytest.param(lambda d: _headers(region="us-west-2", date=d), id="scope-region-mismatch"),
    pytest.param(lambda d: _headers(date=_now(-90)), id="signed-apart"),
])
def test_a_probe_that_is_not_the_same_attempt_is_refused_before_sts(monkeypatch, probe_headers):
    sts = _Sts().install(monkeypatch)
    identity = _headers()
    with pytest.raises(HTTPException) as exc:
        _verify(identity, scope_probe=_probe(probe_headers(identity["x-amz-date"])))
    assert exc.value.status_code == 400
    assert sts.calls == []


def test_the_probe_is_single_use_like_the_sign_in(monkeypatch, _gateway):
    _Sts().install(monkeypatch)
    identity = _headers()
    reused = _probe(_headers(date=identity["x-amz-date"], signature="probe"))
    _verify(identity, scope_probe=reused)
    assert reused.headers["authorization"] in _gateway
    fresh_identity = {**identity, "authorization": identity["authorization"].replace(
        "Signature=abc", "Signature=fresh")}
    with pytest.raises(HTTPException) as exc:
        _verify(fresh_identity, scope_probe=reused)
    assert exc.value.status_code == 401


def test_only_the_probe_headers_are_forwarded(monkeypatch):
    sts = _Sts().install(monkeypatch)
    _verify()
    forwarded = {k.lower() for k in sts.calls[1]["headers"]}
    assert forwarded <= {"host", "content-type", "x-amz-date", "x-amz-security-token",
                         "x-amz-content-sha256", "authorization", "x-stratoclave-audience"}


# --- the canary -----------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _run(result, reason="r"):
    return lambda host: (result, reason)


PASS, FAIL, UNKNOWN = probe.CanaryResult.PASS, probe.CanaryResult.FAIL, probe.CanaryResult.INDETERMINATE
MISCONFIGURED = probe.CanaryResult.MISCONFIGURED


def _no_shared():
    return False


@pytest.fixture(autouse=True)
def _no_shared_writes(monkeypatch):
    shared_marks = []
    monkeypatch.setattr(probe, "_mark_shared_failure", lambda: shared_marks.append(True))
    return shared_marks


def test_a_failure_is_shared_with_other_tasks_and_read_from_them(_no_shared_writes):
    clock = _Clock()
    probe.check_once(runner=_run(FAIL), clock=clock, shared=_no_shared)
    assert _no_shared_writes == [True]
    probe._reset_for_tests()
    probe.check_once(runner=_run(PASS), clock=clock, shared=lambda: True)
    assert not CANARY_VOUCHES(clock=clock), "another task's failure holds here too"
    clock.now += 1
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert CANARY_VOUCHES(clock=clock)


def test_an_unreadable_shared_record_does_not_vouch():
    def unreadable():
        raise RuntimeError("table unavailable")
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert probe.check_once(runner=_run(PASS), clock=clock, shared=unreadable) is UNKNOWN
    assert not CANARY_VOUCHES(clock=clock)


def test_an_unreadable_shared_record_is_logged(logs):
    def unreadable():
        raise RuntimeError("table unavailable")
    probe.check_once(runner=_run(FAIL), clock=_Clock(), shared=unreadable)
    assert "sso_sts_scope_canary_shared_unreadable" in repr(logs)


def test_a_failure_seen_while_the_shared_record_is_unreadable_is_still_held(_no_shared_writes):
    def unreadable():
        raise RuntimeError("table unavailable")
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert probe.check_once(runner=_run(FAIL), clock=clock, shared=unreadable) is FAIL
    assert _no_shared_writes == [True]
    clock.now += probe.CANARY_INTERVAL_SECONDS
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert not CANARY_VOUCHES(clock=clock)


def test_the_canary_notices_when_the_scoped_refusal_is_reworded(monkeypatch, logs):
    reworded = (403, _err("AccessDenied", "User: x is not authorized to perform: sts:GetScopedCredentials"))
    _CanarySts(negative=reworded).install(monkeypatch)
    assert probe.run_canary(HOST)[0] is probe.CanaryResult.PASS
    assert "sso_sts_scope_canary_hint_changed" in repr(logs)


def test_a_misconfigured_gateway_is_trusted_again_on_the_next_pass_without_the_hold(logs):
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    probe.check_once(runner=_run(MISCONFIGURED), clock=clock, shared=_no_shared)
    assert not CANARY_VOUCHES(clock=clock)
    clock.now += probe.CANARY_INTERVAL_SECONDS
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert CANARY_VOUCHES(clock=clock)
    assert any(e == "sso_sts_scope_canary_misconfigured" for e, _ in logs)


def test_one_unanswered_run_does_not_lapse_the_grace():
    worst_run = 30
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    clock.now += 2 * (probe.CANARY_INTERVAL_SECONDS + worst_run)
    assert CANARY_VOUCHES(clock=clock)


def test_the_canary_vouches_only_after_a_pass_and_only_while_fresh():
    clock = _Clock()
    assert not CANARY_VOUCHES(clock=clock)
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert CANARY_VOUCHES(clock=clock)
    clock.now += probe.CANARY_GRACE_SECONDS
    assert CANARY_VOUCHES(clock=clock)
    clock.now += 1
    assert not CANARY_VOUCHES(clock=clock)


def test_an_unanswered_canary_does_not_extend_the_last_pass():
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    while clock.now <= 1000.0 + probe.CANARY_GRACE_SECONDS:
        clock.now += probe.CANARY_RETRY_SECONDS
        probe.check_once(runner=_run(UNKNOWN), clock=clock, shared=_no_shared)
    assert not CANARY_VOUCHES(clock=clock)


def test_a_failure_holds_for_the_hold_period_whatever_passes_follow():
    clock = _Clock()
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    probe.check_once(runner=_run(FAIL), clock=clock, shared=_no_shared)
    while clock.now < 1000.0 + probe.CANARY_FAILURE_HOLD_SECONDS - probe.CANARY_INTERVAL_SECONDS:
        clock.now += probe.CANARY_INTERVAL_SECONDS
        probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
        assert not CANARY_VOUCHES(clock=clock)
    clock.now += 2 * probe.CANARY_INTERVAL_SECONDS
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert CANARY_VOUCHES(clock=clock)


def test_a_failure_during_the_hold_restarts_it():
    clock = _Clock()
    probe.check_once(runner=_run(FAIL), clock=clock, shared=_no_shared)
    clock.now += probe.CANARY_FAILURE_HOLD_SECONDS - 1
    probe.check_once(runner=_run(FAIL), clock=clock, shared=_no_shared)
    clock.now += 2
    probe.check_once(runner=_run(PASS), clock=clock, shared=_no_shared)
    assert not CANARY_VOUCHES(clock=clock)


def test_a_canary_that_raises_is_unanswered_not_a_crash(logs):
    def boom(host):
        raise RuntimeError("metadata timeout")
    assert probe.check_once(runner=boom, clock=_Clock(), shared=_no_shared) is UNKNOWN
    assert any(e == "sso_sts_scope_canary_indeterminate" for e, _ in logs)


def test_the_canary_checks_the_one_probe_endpoint(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
    seen = []
    probe.check_once(runner=lambda host: seen.append(host) or (PASS, "ok"), clock=_Clock(),
                     shared=_no_shared)
    assert seen == ["sts.ap-northeast-1.amazonaws.com"]


class _CanarySts:
    """Answers the canary's three calls by which credential signed them."""

    def __init__(self, positive=UNSCOPED, mint=None, negative=SCOPED):
        self.positive, self.negative = positive, negative
        self.mint = mint if mint is not None else (200, (
            '<GetScopedCredentialsResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
            "<GetScopedCredentialsResult><Credentials><AccessKeyId>ASIAMINTED</AccessKeyId>"
            f"<SecretAccessKey>{MINTED_SECRET}</SecretAccessKey><SessionToken>mtok</SessionToken>"
            "<Expiration>2026-12-13T01:01:00Z</Expiration></Credentials>"
            "<ScopedPoliciesCount>1</ScopedPoliciesCount></GetScopedCredentialsResult>"
            "</GetScopedCredentialsResponse>"))
        self.calls = []

    def install(self, monkeypatch):
        from botocore.credentials import ReadOnlyCredentials
        sts = self
        monkeypatch.setattr(probe, "_gateway_credentials",
                            lambda: ReadOnlyCredentials("ASIATASK", "tasksecret", "tasktok"))

        class _Resp:
            def __init__(self, status, text):
                self.status_code, self.text = status, text

        class _Client:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def post(self, url, headers, content):
                body, auth = content.decode(), dict(headers)["Authorization"]
                sts.calls.append((body, auth))
                if body != probe.PROBE_BODY:
                    return _Resp(*sts.mint)
                return _Resp(*(sts.negative if "ASIAMINTED" in auth else sts.positive))

        monkeypatch.setattr(probe.httpx, "Client", _Client)
        return self


def test_the_canary_passes_when_sts_tells_the_two_sessions_apart(monkeypatch, logs):
    sts = _CanarySts().install(monkeypatch)
    assert probe.run_canary(HOST)[0] is probe.CanaryResult.PASS
    bodies = [b for b, _ in sts.calls]
    assert bodies[0] == probe.PROBE_BODY and bodies[2] == probe.PROBE_BODY
    assert "Policy=%7B" in bodies[1] and "sts%3AGetScopedCredentials" not in bodies[1]
    assert "ASIAMINTED" in sts.calls[2][1]
    assert MINTED_SECRET not in repr(logs)


@pytest.mark.parametrize("sts, result", [
    pytest.param(dict(negative=UNSCOPED), probe.CanaryResult.FAIL, id="sts-parses-first"),
    pytest.param(dict(negative=(200, "<x/>")), probe.CanaryResult.FAIL, id="sts-issues"),
    pytest.param(dict(positive=NOT_PERMITTED), probe.CanaryResult.MISCONFIGURED, id="task-role-lacks-action"),
    pytest.param(dict(positive=(200, "<x/>")), probe.CanaryResult.FAIL, id="sts-issues-to-the-task-role"),
    pytest.param(dict(positive=(503, "down")), probe.CanaryResult.INDETERMINATE, id="no-answer"),
    pytest.param(dict(mint=(403, _err("AccessDenied"))), probe.CanaryResult.MISCONFIGURED, id="refused-to-scope"),
    pytest.param(dict(mint=(400, _err("Throttling"))), probe.CanaryResult.INDETERMINATE, id="scoping-throttled"),
    pytest.param(dict(mint=(403, _err("SignatureDoesNotMatch"))), probe.CanaryResult.INDETERMINATE, id="clock-step"),
    pytest.param(dict(mint=(403, _err("InvalidClientTokenId"))), probe.CanaryResult.INDETERMINATE, id="rotated"),
    pytest.param(dict(mint=(500, "down")), probe.CanaryResult.INDETERMINATE, id="scoping-unanswered"),
    pytest.param(dict(mint=(200, "<GetScopedCredentialsResponse xmlns=\"https://sts.amazonaws.com/doc/2011-06-15/\"/>")),
                 probe.CanaryResult.INDETERMINATE, id="scoping-incomplete"),
    pytest.param(dict(negative=(400, _err("Throttling"))), probe.CanaryResult.INDETERMINATE, id="throttled"),
    pytest.param(dict(negative=(403, _err("InvalidClientTokenId"))), probe.CanaryResult.INDETERMINATE,
                 id="minted-session-unrecognised"),
    pytest.param(dict(positive=(403, _err("InvalidClientTokenId"))), probe.CanaryResult.INDETERMINATE,
                 id="task-session-unrecognised"),
])
def test_the_canary_fails_on_a_wrong_answer_and_waits_on_no_answer(monkeypatch, sts, result):
    _CanarySts(**sts).install(monkeypatch)
    assert probe.run_canary(HOST)[0] is result


def test_the_canary_without_gateway_credentials_is_indeterminate(monkeypatch):
    monkeypatch.setattr(probe, "_gateway_credentials", lambda: None)
    assert probe.run_canary(HOST)[0] is probe.CanaryResult.INDETERMINATE


# --- startup and discovery ------------------------------------------------------------------


@pytest.mark.parametrize("environment, value, required", [
    pytest.param("production", None, True, id="deployment-unset-is-on"),
    pytest.param("production", "", True, id="deployment-empty-is-on"),
    pytest.param("production", "false", False, id="deployment-explicit-off"),
    pytest.param(None, None, True, id="unset-environment-is-a-deployment"),
    pytest.param("", None, True, id="empty-environment-is-a-deployment"),
    pytest.param("development", None, False, id="local-unset-is-off"),
    pytest.param("local", "false", False, id="local-explicit-off"),
    pytest.param("test", "true", True, id="local-explicit-on"),
])
def test_the_requirement_is_on_by_default_outside_a_local_environment(monkeypatch, environment, value, required):
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)
    if value is None:
        monkeypatch.delenv("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", raising=False)
    else:
        monkeypatch.setenv("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", value)
    assert probe.scope_probe_required() is required


def test_an_unrecognised_required_value_fails_startup(monkeypatch):
    monkeypatch.setenv("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", "enabled")
    with pytest.raises(Exception):
        probe.validate_scope_probe_config()


def test_startup_says_so_when_the_probe_is_not_required(monkeypatch, logs):
    _threads(monkeypatch)
    probe.validate_scope_probe_config()
    assert any(e == "sso_sts_scope_probe_not_required" for e, _ in logs)


def _threads(monkeypatch):
    started = []

    class _Thread:
        def __init__(self, target, name, daemon):
            started.append((target, daemon))
        def start(self): pass

    monkeypatch.setattr(probe.threading, "Thread", _Thread)
    return started


@pytest.mark.parametrize("environment, required, runs", [
    ("production", "", True), ("production", "true", True),
    ("test", "", False), ("test", "true", True),
])
def test_startup_runs_the_canary_outside_local_or_when_required(monkeypatch, environment, required, runs):
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED", required)
    started = _threads(monkeypatch)
    probe.validate_scope_probe_config()
    assert started == ([(probe._canary_loop, True)] if runs else [])


def test_the_well_known_document_advertises_the_probe_and_its_region(monkeypatch):
    from mvp.well_known import _sso_hints
    _required(monkeypatch)
    monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
    hints = _sso_hints()
    assert (hints.scope_probe, hints.scope_probe_required, hints.scope_probe_region) == (
        True, True, "ap-northeast-1")


def test_the_exchange_request_takes_the_probe_and_nothing_else():
    from pydantic import ValidationError
    from mvp.sso_exchange import SsoExchangeRequest

    signed = {"method": "POST", "url": URL, "headers": {}, "body": GCI_BODY}
    request = SsoExchangeRequest(**signed, scope_probe={**signed, "body": probe.PROBE_BODY})
    assert request.scope_probe.body == probe.PROBE_BODY
    with pytest.raises(ValidationError):
        SsoExchangeRequest(**signed, scope_proof=signed)


# --- through the route ----------------------------------------------------------------------


def _route(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import mvp.sso_exchange as sso_exchange

    import core.rate_limit_ddb as ddb
    monkeypatch.setattr(ddb, "_check", lambda scope, key, limit, window: None)
    charged = []
    monkeypatch.setattr(sso_exchange, "check_identity_rate_limit",
                        lambda scope, kind, key, address, limit: charged.append(key))
    app = FastAPI()
    app.include_router(sso_exchange.router)
    return TestClient(app), charged


def _exchange_body(probe_signature="probe"):
    identity = _headers()
    return {"method": "POST", "url": URL, "headers": identity, "body": GCI_BODY,
            "scope_probe": {"method": "POST", "url": URL, "body": probe.PROBE_BODY,
                            "headers": _headers(date=identity["x-amz-date"], signature=probe_signature)}}


def test_a_scoped_credential_is_refused_through_the_route_and_charged_once(monkeypatch):
    _required(monkeypatch)
    _Sts(probe_answer=SCOPED).install(monkeypatch)
    client, charged = _route(monkeypatch)
    resp = client.post("/api/mvp/auth/sso-exchange", json=_exchange_body())
    assert resp.status_code == 401
    assert resp.json()["detail"]["type"] == "sts_scope_probe_refused"
    assert charged == ["123456789012:AROAEXAMPLE"]


def test_an_unscoped_session_passes_the_probe_through_the_route_and_is_charged_once(monkeypatch):
    _required(monkeypatch)
    _Sts().install(monkeypatch)
    import mvp.sso_exchange as sso_exchange
    monkeypatch.setattr(sso_exchange, "validate_sso_identity", lambda identity: (_ for _ in ()).throw(
        HTTPException(status_code=403, detail="not trusted")))
    client, charged = _route(monkeypatch)
    resp = client.post("/api/mvp/auth/sso-exchange", json=_exchange_body())
    assert resp.status_code == 403, resp.text  # past the probe, stopped by the trust gate
    assert charged == ["123456789012:AROAEXAMPLE"]
