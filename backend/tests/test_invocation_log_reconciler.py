"""`mvp.invocation_log_reconciler` — the CloudWatch Logs Insights lookup that
backs the "reconcile" retained-hold policy.

No real AWS call is made: `boto3.client("logs")` is replaced with a fake that
records what it was asked and returns a scripted response, the same
`unittest.mock`-style substitution the rest of the suite uses for anything
that would otherwise need real network access. This cannot be exercised
end-to-end under moto — CloudWatch Logs Insights (`start_query` /
`get_query_results`) is not emulated there — which is also why the function
boundary here is a single `_client()` call this test replaces wholesale,
rather than something moto could stand in for.
"""
from __future__ import annotations

from botocore.exceptions import ClientError

from mvp import invocation_log_reconciler as recon


class _FakeLogsClient:
    def __init__(self, *, results=None, status="Complete", raise_on_start=None):
        self.results = results if results is not None else []
        self.status = status
        self.raise_on_start = raise_on_start
        self.start_query_calls: list[dict] = []

    def start_query(self, **kwargs):
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self.start_query_calls.append(kwargs)
        return {"queryId": "q-1"}

    def get_query_results(self, **kwargs):
        return {"status": self.status, "results": self.results}


def _row(input_tokens, output_tokens, model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0"):
    return [
        {"field": "input.inputTokenCount", "value": str(input_tokens)},
        {"field": "output.outputTokenCount", "value": str(output_tokens)},
        {"field": "modelId", "value": model_id},
    ]


def test_unconfigured_log_group_never_calls_aws(monkeypatch):
    monkeypatch.delenv(recon.LOG_GROUP_ENV, raising=False)
    fake = _FakeLogsClient(results=[_row(22, 1493)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    out = recon.reconcile(attempt_marker="hold-1", age_seconds=1000)
    assert out is None
    assert fake.start_query_calls == []


def test_no_marker_means_nothing_to_search_by(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(22, 1493)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    assert recon.reconcile(attempt_marker=None, age_seconds=1000) is None
    assert fake.start_query_calls == []


def test_too_young_to_have_a_record_is_not_even_queried(monkeypatch):
    """Below the measured delivery-lag floor (charge-loss.md section 6b), a
    query is pure waste -- this must not call AWS at all, not merely return
    None after calling it."""
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(22, 1493)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    out = recon.reconcile(
        attempt_marker="hold-1",
        age_seconds=recon.MEASURED_DELIVERY_LAG_FLOOR_SECONDS - 1,
    )
    assert out is None
    assert fake.start_query_calls == []


def test_a_found_record_is_returned_with_exact_token_counts(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(22, 1493)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    out = recon.reconcile(
        attempt_marker="hold-1", age_seconds=recon.MEASURED_DELIVERY_LAG_FLOOR_SECONDS,
    )
    assert out == recon.ReconciledOutcome(
        input_tokens=22, output_tokens=1493,
        model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
    )
    assert fake.start_query_calls[0]["logGroupName"] == "/aws/bedrock/invocations"


def test_a_zero_token_record_is_evidence_not_absence(monkeypatch):
    """The stream-closed-early case (charge-loss.md section 6b finding 2): both
    fields present and zero is a real record, not 'nothing found'."""
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(0, 0)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    out = recon.reconcile(attempt_marker="hold-1", age_seconds=1000)
    assert out == recon.ReconciledOutcome(
        input_tokens=0, output_tokens=0,
        model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
    )


def test_no_matching_row_is_none(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    assert recon.reconcile(attempt_marker="hold-1", age_seconds=1000) is None


def test_a_non_complete_terminal_status_is_none_not_an_exception(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(22, 1493)], status="Failed")
    monkeypatch.setattr(recon, "_client", lambda: fake)
    assert recon.reconcile(attempt_marker="hold-1", age_seconds=1000) is None


def test_a_client_error_is_absorbed_as_no_evidence(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(
        raise_on_start=ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "StartQuery"
        )
    )
    monkeypatch.setattr(recon, "_client", lambda: fake)
    assert recon.reconcile(attempt_marker="hold-1", age_seconds=1000) is None


def test_the_query_filters_by_the_exact_attempt_marker(monkeypatch):
    monkeypatch.setenv(recon.LOG_GROUP_ENV, "/aws/bedrock/invocations")
    fake = _FakeLogsClient(results=[_row(22, 1493)])
    monkeypatch.setattr(recon, "_client", lambda: fake)
    recon.reconcile(attempt_marker="hold-abc-123", age_seconds=1000)
    query = fake.start_query_calls[0]["queryString"]
    assert "requestMetadata.sc_attempt_id = 'hold-abc-123'" in query
