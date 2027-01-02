"""Unit tests for the audited Amazon Textract SDK adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_item_audit_authority

from elspeth.contracts import CallStatus
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, PluginRetryableError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.transforms.aws import textract_client
from elspeth.plugins.transforms.aws.textract_client import (
    TextractClient,
    TextractIdempotencyInvariantError,
    TextractPoll,
    TextractResponseError,
    TextractServiceError,
    _mapping,
    _replay_error,
    build_textract_sdk_client,
)


@dataclass
class FakeExecution:
    calls: list[dict[str, Any]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    fail_record: bool = False

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        assert state_id == "state-1"
        return len(self.calls)

    begin_call = begin_recording

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.order.append("audit")
        if self.fail_record:
            raise RuntimeError("audit unavailable")
        self.calls.append(kwargs)
        return SimpleNamespace(call_id=f"call-{len(self.calls)}")


@dataclass
class FakeLimiter:
    acquisitions: int = 0

    def acquire(self, weight: int = 1, timeout: float | None = None) -> None:
        assert weight == 1
        assert timeout is None
        self.acquisitions += 1


@dataclass
class FakeSDK:
    start_response: object = field(default_factory=lambda: {"JobId": "job-1", "ResponseMetadata": _metadata()})
    get_responses: list[object] = field(default_factory=list)
    start_requests: list[dict[str, Any]] = field(default_factory=list)
    get_requests: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False

    def start_document_analysis(self, **kwargs: Any) -> object:
        self.start_requests.append(kwargs)
        if isinstance(self.start_response, Exception):
            raise self.start_response
        return self.start_response

    def get_document_analysis(self, **kwargs: Any) -> object:
        self.get_requests.append(kwargs)
        response = self.get_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self) -> None:
        self.closed = True


def _metadata(*, retries: int = 0) -> dict[str, Any]:
    return {
        "RequestId": "request-1",
        "RetryAttempts": retries,
        "HTTPStatusCode": 200,
        "HTTPHeaders": {"provider-header": "discard"},
    }


def make_poll() -> TextractPoll:
    return TextractPoll(feature_types=("FORMS",), s3_version=None, max_blocks=200_000, max_result_bytes=100_000, max_result_pages=1000)


def _client(
    sdk: FakeSDK,
    *,
    fail_record: bool = False,
    max_response_bytes: int = 100_000,
) -> tuple[TextractClient, FakeExecution, list[Any], FakeLimiter]:
    execution = FakeExecution(fail_record=fail_record)
    events: list[Any] = []
    limiter = FakeLimiter()
    client = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=execution,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: (execution.order.append("telemetry"), events.append(event)),
        region="ap-southeast-2",
        sdk_client=sdk,
        max_response_bytes=max_response_bytes,
        limiter=limiter,
        token_id="token-1",
    )
    return client, execution, events, limiter


def _start(client: TextractClient):
    return client.start_document_analysis(
        bucket="docs",
        key="invoice.pdf",
        version="v1",
        feature_types=("FORMS", "TABLES"),
        queries=(),
        client_request_token="a" * 64,
    )


@pytest.mark.parametrize("operation", ["start", "poll"])
def test_limiter_refusal_is_audited_without_sdk_send(operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = FakeSDK()
    client, recorder, events, limiter = _client(sdk)
    waits: list[float | None] = []

    def refuse(weight: int = 1, timeout: float | None = None) -> None:
        waits.append(timeout)
        raise LimiterWaitExceeded("aws_textract_document_analysis", 1.25)

    monkeypatch.setattr(limiter, "acquire", refuse)
    with pytest.raises(LimiterWaitExceeded) as caught:
        if operation == "start":
            _start(client)
        else:
            client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)
    assert caught.value.retryable is False
    assert waits == [None]
    assert sdk.start_requests == [] and sdk.get_requests == []
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["status"] is CallStatus.ERROR
    assert call["error"].to_dict() == caught.value.to_audit_dict()
    assert call["response_data"].to_dict() == {
        "operation": "start_document_analysis" if operation == "start" else "get_document_analysis",
        "status": "rate_limiter_refusal",
        "attempts": 0,
    }
    assert call["latency_ms"] is events[0].latency_ms is None
    assert call["limiter_wait_ms"] == events[0].limiter_wait_ms >= 0.0


def test_start_records_before_telemetry_and_returns_job_id() -> None:
    sdk = FakeSDK()
    client, recorder, events, limiter = _client(sdk)

    receipt = _start(client)

    assert receipt.job_id == "job-1"
    assert sdk.start_requests == [
        {
            "DocumentLocation": {"S3Object": {"Bucket": "docs", "Name": "invoice.pdf", "Version": "v1"}},
            "FeatureTypes": ["FORMS", "TABLES"],
            "ClientRequestToken": "a" * 64,
        }
    ]
    assert limiter.acquisitions == 1
    assert recorder.order == ["audit", "telemetry"]
    audited = recorder.calls[0]
    assert audited["status"] is CallStatus.SUCCESS
    request_payload = audited["request_data"].to_dict()
    assert request_payload["client_request_token_fingerprint"]
    assert "a" * 64 not in repr(recorder.calls[0])
    assert events[0].provider == "aws-textract"


def test_start_omits_version_and_queries_when_absent() -> None:
    sdk = FakeSDK()
    client, _, _, _ = _client(sdk)

    client.start_document_analysis(
        bucket="docs",
        key="invoice.pdf",
        version=None,
        feature_types=("TABLES",),
        queries=(),
        client_request_token="b" * 64,
    )

    assert sdk.start_requests == [
        {
            "DocumentLocation": {"S3Object": {"Bucket": "docs", "Name": "invoice.pdf"}},
            "FeatureTypes": ["TABLES"],
            "ClientRequestToken": "b" * 64,
        }
    ]


def test_start_sorts_features_and_builds_queries_config() -> None:
    sdk = FakeSDK()
    client, recorder, _, _ = _client(sdk)

    client.start_document_analysis(
        bucket="docs",
        key="invoice.pdf",
        version=None,
        feature_types=("TABLES", "QUERIES", "FORMS"),
        queries=(
            {"text": "What is the total?", "alias": "total", "pages": ["1-3"]},
            {"text": "Who approved it?", "alias": None, "pages": []},
        ),
        client_request_token="c" * 64,
    )

    assert sdk.start_requests[0]["FeatureTypes"] == ["FORMS", "QUERIES", "TABLES"]
    assert sdk.start_requests[0]["QueriesConfig"] == {
        "Queries": [
            {"Text": "What is the total?", "Alias": "total", "Pages": ["1-3"]},
            {"Text": "Who approved it?"},
        ]
    }
    assert recorder.calls[0]["request_data"].to_dict()["queries"] == [
        {"Text": "What is the total?", "Alias": "total", "Pages": ["1-3"]},
        {"Text": "Who approved it?"},
    ]


def test_get_retains_next_token_for_replay_only_in_protected_call_response(caplog: pytest.LogCaptureFixture) -> None:
    marker = "provider-document-text"
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "DocumentMetadata": {"Pages": 1},
                "AnalyzeDocumentModelVersion": "1.0",
                "Blocks": [{"BlockType": "LINE", "Id": "line-1", "Text": marker, "Page": 1}],
                "NextToken": "opaque-next-token",
                "ResponseMetadata": _metadata(retries=2),
            }
        ]
    )
    client, recorder, events, limiter = _client(sdk)

    page = client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert page.next_token == "opaque-next-token"
    assert recorder.calls[0]["status"] is CallStatus.SUCCESS
    assert page.semantic_response["Blocks"][0]["Text"] == marker
    assert sdk.get_requests == [{"JobId": "job-1", "MaxResults": 1000}]
    assert limiter.acquisitions == 1
    audited = recorder.calls[0]["response_data"].to_dict()
    assert audited["attempts"] == 3
    assert audited["next_token_present"] is True
    assert audited["next_token"] == "opaque-next-token"
    assert audited["next_token_fingerprint"]
    assert "opaque-next-token" not in repr(recorder.calls[0]["request_data"].to_dict())
    assert "opaque-next-token" not in repr(events)
    assert "opaque-next-token" not in caplog.text
    assert marker in repr(audited)
    assert marker not in repr(events)
    assert "provider-header" not in repr(audited)


def test_get_supplies_raw_next_token_only_to_sdk() -> None:
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "IN_PROGRESS",
                "DocumentMetadata": {"Pages": 1},
                "Blocks": [],
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk)

    page = client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token="private-token")

    assert sdk.get_requests == [{"JobId": "job-1", "MaxResults": 1000, "NextToken": "private-token"}]
    assert page.next_token is None
    assert "private-token" not in repr(recorder.calls)
    assert recorder.calls[0]["status"] is CallStatus.SUCCESS
    assert recorder.calls[0]["request_data"].to_dict()["next_token_present"] is True


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"JobId": ""},
        {"JobId": 7},
        {"JobId": "job-1", "ResponseMetadata": {"RetryAttempts": -1}},
    ],
)
def test_malformed_start_response_is_audited_and_fails_closed(response: object) -> None:
    sdk = FakeSDK(start_response=response)
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractResponseError):
        _start(client)

    assert recorder.calls[0]["status"] is CallStatus.ERROR
    assert recorder.calls[0]["error"].to_dict()["type"] == "malformed_response"


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {"JobStatus": "SUCCEEDED", "Blocks": [], "NextToken": 7},
        {"JobStatus": "SUCCEEDED", "Blocks": [], "ResponseMetadata": {"RetryAttempts": 99}},
    ],
)
def test_malformed_get_response_is_audited_and_fails_closed(response: object) -> None:
    sdk = FakeSDK(get_responses=[response])
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractResponseError):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert recorder.calls[0]["status"] is CallStatus.ERROR


def test_unencodable_next_token_is_audited_before_failure() -> None:
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "Blocks": [],
                "NextToken": "\ud800",
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractResponseError):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["status"] is CallStatus.ERROR


def test_deep_provider_shape_is_audited_before_failure() -> None:
    nested: dict[str, object] = {}
    cursor = nested
    for _ in range(2_000):
        child: dict[str, object] = {}
        cursor["child"] = child
        cursor = child
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "Blocks": [],
                "Deep": nested,
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractResponseError):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["status"] is CallStatus.ERROR


def test_oversized_semantic_response_is_audited_and_fails_closed() -> None:
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "Blocks": [{"BlockType": "LINE", "Id": "line-1", "Text": "x" * 1000}],
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk, max_response_bytes=100)

    with pytest.raises(TextractResponseError, match="maximum response size"):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert recorder.calls[0]["error"].to_dict()["type"] == "response_too_large"
    assert "x" * 1000 not in repr(recorder.calls)


def test_oversized_semantic_response_is_rejected_before_deep_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden_freeze(value: object) -> object:
        raise AssertionError("deep_freeze must not run for oversized responses")

    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_client.deep_freeze", forbidden_freeze)
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "Blocks": [{"BlockType": "LINE", "Id": "line-1", "Text": "x" * 1000}],
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk, max_response_bytes=100)

    with pytest.raises(TextractResponseError, match="maximum response size"):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert recorder.calls[0]["error"].to_dict()["type"] == "response_too_large"


def _client_error(code: str, *, message: str = "provider-private-message", retries: int = 0) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"RequestId": "request-error", "RetryAttempts": retries},
        },
        "StartDocumentAnalysis",
    )


@pytest.mark.parametrize(("code", "expected"), [("ServiceÉchec", "ServiceÉchec"), ("failure-\ud800", "unknown")])
def test_provider_error_code_can_be_recorded(code: str, expected: str) -> None:
    client, recorder, _, _ = _client(FakeSDK(start_response=_client_error(code, retries=2)))
    with pytest.raises(TextractServiceError) as raised:
        _start(client)

    (call,) = recorder.calls
    assert canonical_json(call["error"].to_dict()) == canonical_json({"type": "service_error", "code": expected, "retryable": False})
    assert call["response_data"].to_dict()["attempts"] == 3
    assert raised.value.code == expected
    assert not raised.value.retryable


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("InternalServerError", True),
        ("ThrottlingException", True),
        ("ProvisionedThroughputExceededException", True),
        ("LimitExceededException", True),
        ("AccessDeniedException", False),
        ("InvalidS3ObjectException", False),
        ("BadDocumentException", False),
        ("UnsupportedDocumentException", False),
        ("DocumentTooLargeException", False),
        ("InvalidParameterException", False),
    ],
)
def test_client_error_codes_are_sanitized_and_classified(code: str, retryable: bool) -> None:
    sdk = FakeSDK(start_response=_client_error(code, retries=2))
    client, recorder, events, _ = _client(sdk)

    with pytest.raises(TextractServiceError) as exc_info:
        _start(client)

    assert exc_info.value.code == code
    assert exc_info.value.retryable is retryable
    audited = recorder.calls[0]
    assert audited["response_data"].to_dict()["attempts"] == 3
    assert audited["error"].to_dict() == {"type": "service_error", "code": code, "retryable": retryable}
    assert "provider-private-message" not in repr((exc_info.value, recorder.calls, events))


def test_transport_error_is_retryable_and_sanitized() -> None:
    sdk = FakeSDK(start_response=EndpointConnectionError(endpoint_url="https://private.example.invalid"))
    client, recorder, events, _ = _client(sdk)

    with pytest.raises(TextractServiceError) as exc_info:
        _start(client)

    assert exc_info.value.code == "transport_error"
    assert exc_info.value.retryable is True
    assert recorder.calls[0]["response_data"].to_dict()["attempts"] == 1
    assert "private.example.invalid" not in repr((exc_info.value, recorder.calls, events))


class AttemptFiringSDK(FakeSDK):
    """Fake SDK that fires the per-attempt send handler the way botocore does."""

    attempts_per_call: int = 1

    def start_document_analysis(self, **kwargs: Any) -> object:
        for _ in range(self.attempts_per_call):
            textract_client._hooks.before_send(request=object(), event_name="before-send.textract.StartDocumentAnalysis")
        return super().start_document_analysis(**kwargs)

    def get_document_analysis(self, **kwargs: Any) -> object:
        for _ in range(self.attempts_per_call):
            textract_client._hooks.before_send(request=object(), event_name="before-send.textract.GetDocumentAnalysis")
        return super().get_document_analysis(**kwargs)


def test_transport_error_records_observed_attempts_not_configured_max() -> None:
    sdk = AttemptFiringSDK(get_responses=[EndpointConnectionError(endpoint_url="https://private.example.invalid")])
    sdk.attempts_per_call = 2
    client, recorder, events, _ = _client(sdk)

    with pytest.raises(TextractServiceError) as exc_info:
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert exc_info.value.code == "transport_error"
    assert recorder.calls[0]["response_data"].to_dict()["attempts"] == 2
    assert events[0].response_payload.to_dict()["attempts"] == 2


def test_native_transport_error_records_sanitized_row_retry() -> None:
    sdk = AttemptFiringSDK(get_responses=[ConnectionResetError("private socket detail")])
    sdk.attempts_per_call = 2
    client, recorder, events, _ = _client(sdk)
    with pytest.raises(PluginRetryableError) as caught:
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)
    assert caught.value.retryable
    (call,) = recorder.calls
    assert call["status"] is CallStatus.ERROR
    assert call["response_data"].to_dict() == {"operation": "get_document_analysis", "status": "transport_error", "attempts": 2}
    assert call["error"].to_dict() == {"type": "transport_error", "code": "connection", "retryable": True}
    assert "private socket detail" not in repr((caught.value, recorder.calls, events))


@pytest.mark.parametrize(
    "change", [{"type": "service_error"}, {"code": "unknown"}, {"code": 1}, {"retryable": 1}, {"retryable": False}, {"extra": "unexpected"}]
)
def test_native_transport_replay_requires_exact_error_evidence(change: dict[str, object]) -> None:
    operation = "start_document_analysis"
    evidence = ReplayCallEvidence(
        "source-call",
        CallStatus.ERROR,
        {"operation": operation, "status": "transport_error", "attempts": 1},
        {"type": "transport_error", "code": "timeout", "retryable": True, **change},
        1.0,
    )
    with pytest.raises(AuditIntegrityError):
        _replay_error(evidence, operation=operation)


def test_inline_replay_refuses_document_transport_evidence() -> None:
    evidence = ReplayCallEvidence(
        "source-call",
        CallStatus.ERROR,
        {"operation": "analyze_document", "status": "transport_error", "attempts": 1},
        {"type": "transport_error", "code": "connection", "retryable": True},
        1.0,
    )
    with pytest.raises(AuditIntegrityError):
        _replay_error(evidence, operation="analyze_document", inline=True)


def test_transport_attempt_counter_resets_between_calls() -> None:
    sdk = AttemptFiringSDK(
        start_response=EndpointConnectionError(endpoint_url="https://private.example.invalid"),
        get_responses=[EndpointConnectionError(endpoint_url="https://private.example.invalid")],
    )
    sdk.attempts_per_call = 2
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractServiceError):
        _start(client)
    sdk.attempts_per_call = 1
    with pytest.raises(TextractServiceError):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)

    assert recorder.calls[0]["response_data"].to_dict()["attempts"] == 2
    assert recorder.calls[1]["response_data"].to_dict()["attempts"] == 1


def test_success_attempts_still_derive_from_response_metadata() -> None:
    sdk = AttemptFiringSDK(start_response={"JobId": "job-1", "ResponseMetadata": _metadata(retries=2)})
    sdk.attempts_per_call = 1
    client, recorder, _, _ = _client(sdk)

    _start(client)

    assert recorder.calls[0]["response_data"].to_dict()["attempts"] == 3


def test_idempotency_mismatch_raises_distinct_invariant_error_after_audit() -> None:
    sdk = FakeSDK(start_response=_client_error("IdempotentParameterMismatchException"))
    client, recorder, _, _ = _client(sdk)

    with pytest.raises(TextractIdempotencyInvariantError):
        _start(client)

    assert recorder.calls[0]["error"].to_dict()["type"] == "idempotency_invariant"


def test_audit_failure_suppresses_telemetry() -> None:
    sdk = FakeSDK()
    client, recorder, events, _ = _client(sdk, fail_record=True)

    with pytest.raises(RuntimeError, match="audit unavailable"):
        _start(client)

    assert recorder.order == ["audit"]
    assert events == []


def _fake_boto3_client(registrations: list[tuple[str, Any]]) -> SimpleNamespace:
    return SimpleNamespace(
        close=lambda: None,
        meta=SimpleNamespace(events=SimpleNamespace(register=lambda event, handler: registrations.append((event, handler)))),
    )


def test_builder_uses_standard_retry_policy_and_explicit_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    registrations: list[tuple[str, Any]] = []
    sentinel = _fake_boto3_client(registrations)

    def fake_client(service: str, **kwargs: Any) -> object:
        captured["service"] = service
        captured["kwargs"] = kwargs
        return sentinel

    monkeypatch.setattr("boto3.client", fake_client)

    built = build_textract_sdk_client(
        region="ap-southeast-2",
        aws_access_key_id="resolved-access-id",
        aws_secret_access_key="resolved-secret-key",
        aws_session_token="resolved-session-token",
    )

    assert built is sentinel
    assert captured["service"] == "textract"
    kwargs = captured["kwargs"]
    assert kwargs["region_name"] == "ap-southeast-2"
    assert kwargs["aws_access_key_id"] == "resolved-access-id"
    assert kwargs["aws_secret_access_key"] == "resolved-secret-key"
    assert kwargs["aws_session_token"] == "resolved-session-token"
    assert kwargs["config"].connect_timeout == 10
    assert kwargs["config"].read_timeout == 30
    assert kwargs["config"].retries == {"mode": "standard", "total_max_attempts": 3}
    assert [name for name, _ in registrations] == ["before-send.textract", "before-sign.textract", "response-received.textract"]
    hooks = textract_client._hooks
    assert registrations[0] == ("before-send.textract", hooks.before_send)
    assert registrations[1] == ("before-sign.textract", hooks.before_sign)
    assert registrations[2] == ("response-received.textract", hooks.response_received)


def test_registered_send_event_fires_per_attempt_on_real_botocore() -> None:
    from elspeth.plugins.transforms.aws import textract_client as module

    built = build_textract_sdk_client(
        region="ap-southeast-2",
        aws_access_key_id=None,
        aws_secret_access_key=None,
        aws_session_token=None,
    )
    try:
        invocation = module._hooks.invocation(None)
        events = built.meta.events  # type: ignore[attr-defined]
        with invocation.provider_call(CallTiming()):
            events.emit("before-send.textract.GetDocumentAnalysis", request=None)
            events.emit("before-send.textract.GetDocumentAnalysis", request=None)
            assert invocation.count == 2
    finally:
        built.close()


def test_builder_omits_all_explicit_credentials_for_default_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    registrations: list[tuple[str, Any]] = []

    def fake_client(service: str, **kwargs: Any) -> object:
        captured.update(kwargs)
        return _fake_boto3_client(registrations)

    monkeypatch.setattr("boto3.client", fake_client)

    build_textract_sdk_client(
        region="ap-southeast-2",
        aws_access_key_id=None,
        aws_secret_access_key=None,
        aws_session_token=None,
    )

    assert "aws_access_key_id" not in captured
    assert "aws_secret_access_key" not in captured
    assert "aws_session_token" not in captured


def test_start_audit_identity_projects_request_payload_without_bucket() -> None:
    sdk = FakeSDK()
    client, recorder, _events, _limiter = _client(sdk)

    client.start_document_analysis(
        bucket="operator-owned-docs",
        key="org-prefix/scans/invoice.pdf",
        version=None,
        feature_types=("FORMS",),
        queries=(),
        client_request_token="c" * 64,
        audit_identity={"profile": "acceptance-docs", "key": "scans/invoice.pdf"},
    )

    assert sdk.start_requests == [
        {
            "DocumentLocation": {"S3Object": {"Bucket": "operator-owned-docs", "Name": "org-prefix/scans/invoice.pdf"}},
            "FeatureTypes": ["FORMS"],
            "ClientRequestToken": "c" * 64,
        }
    ]
    request_payload = recorder.calls[0]["request_data"].to_dict()
    assert request_payload["profile"] == "acceptance-docs"
    assert request_payload["key"] == "scans/invoice.pdf"
    assert "bucket" not in request_payload
    assert "operator-owned-docs" not in repr(recorder.calls[0])


@pytest.mark.parametrize("value", [None, [], "JobId", {1: "not a str key"}])
def test_mapping_boundary_rejects_non_mapping_and_non_string_keys(value: object) -> None:
    # ``@trust_boundary`` honesty proof for ``_mapping``'s ``value`` parameter:
    # every SDK response passes through it before any member is read.
    with pytest.raises(TextractResponseError):
        _mapping(value)


@pytest.mark.parametrize("inline", [False, True], ids=["poll", "inline"])
@pytest.mark.parametrize("secondary", [False, True], ids=["classifier", "classifier-and-telemetry"])
def test_unexpected_classifier_exception_is_audited_then_reraised(inline: bool, secondary: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tests.unit.plugins.clients.test_http import recorded_row
    from tests.unit.plugins.transforms.aws.test_textract_inline_client import FakeSyncSDK, _analyze

    from elspeth.plugins.transforms.aws.textract_client import TextractInlineClient

    failure = RuntimeError("private classifier detail")
    telemetry_failure = TypeError("telemetry")

    def emit(event: object) -> None:
        if secondary:
            raise telemetry_failure

    def broken(*args: object, **kwargs: object) -> None:
        raise failure

    with recorded_row() as (ctx, factory):
        with pytest.raises(RuntimeError) as exc:
            if inline:
                monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_client.normalize_analyze_document_result", broken)
                _analyze(
                    TextractInlineClient(
                        execution=factory.execution,
                        state_id="state-1",
                        run_id=ctx.run_id,
                        member_token=ctx.require_member_token(),
                        work_item=ctx.require_work_item(),
                        region="ap-southeast-2",
                        sdk_client=FakeSyncSDK(),
                        max_response_bytes=100000,
                        telemetry_emit=emit,
                    )
                )
            else:
                monkeypatch.setattr(TextractPoll, "admit", broken)
                sdk = FakeSDK(get_responses=[{"ResponseMetadata": _metadata(), "JobStatus": "IN_PROGRESS"}])
                client = TextractClient(
                    execution=factory.execution,
                    state_id="state-1",
                    run_id=ctx.run_id,
                    member_token=ctx.require_member_token(),
                    work_item=ctx.require_work_item(),
                    region="ap-southeast-2",
                    sdk_client=sdk,
                    max_response_bytes=100000,
                    telemetry_emit=emit,
                )
                client.get_document_analysis(job_id="job-1", next_token=None, poll=make_poll())
        assert exc.value is failure
        if secondary:
            assert exc.value.__cause__ is telemetry_failure
        [call] = factory.execution.get_all_calls_for_run(ctx.run_id)
        assert call.status is CallStatus.ERROR and call.error_json is not None
        assert json.loads(call.error_json) == {"type": "RuntimeError", "reason": "classifier_failed", "retryable": False}
        payload = factory.execution.get_call_response_data(call.call_id).data
        assert payload is not None and payload["status"] == "classifier_failed" and "semantic_response" in payload


def test_bad_block_on_continuation_is_rejected_on_its_own_call() -> None:
    sdk = FakeSDK(
        get_responses=[
            {
                "JobStatus": "SUCCEEDED",
                "DocumentMetadata": {"Pages": 1},
                "AnalyzeDocumentModelVersion": "1.0",
                "Blocks": [{"BlockType": "LINE", "Id": "line-no-page"}],
                "NextToken": "retained",
                "ResponseMetadata": _metadata(),
            }
        ]
    )
    client, recorder, _, _ = _client(sdk)
    poll = make_poll()
    page = client.get_document_analysis(job_id="job-1", next_token=None, poll=poll)
    assert page.verdict.row_error == {"reason": "malformed_response", "error_type": "result_validation"}
    assert poll.pages == [] and poll.call_ids == []
    [call] = recorder.calls
    assert call["status"] is CallStatus.ERROR
    assert call["error"].to_dict() == {"type": "malformed_response", "reason": "result.invalid_page", "retryable": False}
    retained = call["response_data"].to_dict()
    assert retained["next_token"] == "retained"
    assert retained["semantic_response"]["Blocks"][0]["Id"] == "line-no-page"
