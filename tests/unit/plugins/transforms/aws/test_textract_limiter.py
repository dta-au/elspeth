"""Textract admission is per SDK call, separate from provider time and poll deadlines."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from tests.fixtures.mock_audit import mock_item_audit_authority
from tests.unit.plugins.transforms.aws import test_textract_client as asynchronous
from tests.unit.plugins.transforms.aws import test_textract_document_analysis as document
from tests.unit.plugins.transforms.aws import test_textract_inline_analysis as inline
from tests.unit.plugins.transforms.aws import test_textract_inline_client as synchronous
from tests.unit.plugins.transforms.aws.test_replay_sdk_adapters import Recorder, Session

from elspeth.contracts import CallStatus, RunMode
from elspeth.contracts.call_mode import ArchivedCallRequestEvidence, ReplayCallEvidence
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.plugins.transforms.aws.replay_sdk import ReplayOnlySDK
from elspeth.plugins.transforms.aws.textract_client import TextractClient, TextractInlineClient

_DOCUMENT = "aws_textract_document_analysis"
_INLINE = "aws_textract_inline_analysis"


@pytest.mark.parametrize("operation", ["submit", "poll", "inline"])
def test_interrupted_admission_propagates_without_a_call_or_event(operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt() -> None:
        raise InterruptedError("shutdown requested")

    if operation == "inline":
        sync_sdk = synchronous.FakeSyncSDK()
        sync_client, recorder, events, limiter = synchronous._client(sync_sdk)
        monkeypatch.setattr(limiter, "acquire", interrupt)
        with pytest.raises(LimiterWaitInterrupted):
            inline._run(inline._transform_for_client(sync_client))
        assert sync_sdk.analyze_requests == []
    else:
        sdk = asynchronous.FakeSDK()
        client, recorder, events, limiter = asynchronous._client(sdk)
        monkeypatch.setattr(limiter, "acquire", interrupt)
        with pytest.raises(LimiterWaitInterrupted):
            if operation == "submit":
                document._run(document._transform_for_client(client))
            else:
                client.get_document_analysis(job_id="job-1", next_token=None, poll=asynchronous.make_poll())
        assert sdk.start_requests == sdk.get_requests == []
    assert recorder.calls == events == []


@pytest.mark.parametrize("refuse_at", ["submit", "poll", "inline"])
def test_refusal_ends_only_this_row_and_preserves_prior_attempts(refuse_at: str, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _INLINE if refuse_at == "inline" else _DOCUMENT
    refusal = LimiterWaitExceeded(service, 1.25)
    permits = 0

    def acquire(*, timeout: float | None = None) -> None:
        nonlocal permits
        permits += 1
        if refuse_at != "poll" or permits == 2:
            raise refusal

    if refuse_at == "inline":
        sync_sdk = synchronous.FakeSyncSDK()
        sync_client, recorder, _, limiter = synchronous._client(sync_sdk)
        monkeypatch.setattr(limiter, "acquire", acquire)
        result = inline._run(inline._transform_for_client(sync_client))
        assert sync_sdk.analyze_requests == []
    else:
        sdk = asynchronous.FakeSDK(start_response={"JobId": "job-1", "ResponseMetadata": asynchronous._metadata(retries=2)})
        client, recorder, _, limiter = asynchronous._client(sdk)
        monkeypatch.setattr(limiter, "acquire", acquire)
        result = document._run(document._transform_for_client(client))
        assert len(sdk.start_requests) == (1 if refuse_at == "poll" else 0)
        assert sdk.get_requests == []
        assert result.reason["bucket_region_verification"]["flight_id"] == "state-1"

    assert result.status == "error" and result.retryable is False
    assert refusal.to_transform_error_reason().items() <= result.reason.items()
    assert permits == len(recorder.calls)
    assert [call["response_data"].to_dict()["attempts"] for call in recorder.calls] == ([3, 0] if refuse_at == "poll" else [0])


@pytest.mark.parametrize(
    ("provider_time", "expected"),
    [
        pytest.param(0.125, "success", id="timely"),
        pytest.param(0.9995, "error", id="backoff-overrun"),
        pytest.param(1.25, "error", id="sdk-overrun"),
    ],
)
def test_poll_deadline_excludes_all_permit_waits_but_charges_sdk_and_backoff(
    provider_time: float, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed, perf_counter=lambda: elapsed)
    monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_document_analysis.time", clock)
    monkeypatch.setattr("elspeth.contracts.limiter_wait.time", clock)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.base.time", clock)
    page = document._page(blocks=document._basic_blocks())
    sdk = asynchronous.FakeSDK(get_responses=[asynchronous._client_error("ThrottlingException"), dict(page.semantic_response)])
    client, recorder, _, limiter = asynchronous._client(sdk)
    transform = document._transform_for_client(client, poll_timeout_seconds=1.0)
    original_get = sdk.get_document_analysis
    timeouts: list[float | None] = []

    def acquire(*, timeout: float | None = None) -> None:
        nonlocal elapsed
        timeouts.append(timeout)
        elapsed += 9

    def get(**kwargs: Any) -> object:
        nonlocal elapsed
        elapsed += provider_time if sdk.get_requests else 0
        return original_get(**kwargs)

    def backoff(seconds: float) -> bool:
        nonlocal elapsed
        elapsed += seconds
        return False

    monkeypatch.setattr(limiter, "acquire", acquire)
    monkeypatch.setattr(sdk, "get_document_analysis", get)
    monkeypatch.setattr(transform, "_wait_for_shutdown", backoff)
    result = document._run(transform)

    assert result.status == expected
    if expected == "error":
        assert result.reason["reason"] == "poll_timeout"
    assert timeouts == [None, None, None]
    assert [call["limiter_wait_ms"] for call in recorder.calls] == [9000.0] * 3
    assert [call["latency_ms"] for call in recorder.calls] == pytest.approx([0.0, 0.0, provider_time * 1000])


def _refusal(operation: str) -> ReplayCallEvidence:
    refusal = LimiterWaitExceeded(_INLINE if operation == "analyze_document" else _DOCUMENT, 2.0)
    return ReplayCallEvidence(
        "source-call",
        CallStatus.ERROR,
        {"operation": operation, "status": "rate_limiter_refusal", "attempts": 0},
        refusal.to_audit_dict(),
        None,
        limiter_wait_ms=2001.25,
    )


@pytest.mark.parametrize("operation", ["start_document_analysis", "get_document_analysis", "analyze_document"])
@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_refusal_replay_reuses_archived_wait_and_verify_measures_fresh_wait(
    operation: str, mode: RunMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    session = Session(_refusal(operation), mode=mode)
    limiter = asynchronous.FakeLimiter()
    service = _INLINE if operation == "analyze_document" else _DOCUMENT
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.base.time", SimpleNamespace(perf_counter=lambda: 0.0))

    def refuse() -> None:
        assert mode is RunMode.VERIFY and len(session.admissions) == 1
        limiter.acquisitions += 1
        raise LimiterWaitExceeded(service, 2.0)

    monkeypatch.setattr(limiter, "acquire", refuse)
    arguments = {
        **mock_item_audit_authority("run-1"),
        "execution": recorder,
        "state_id": "state-1",
        "run_id": "run-1",
        "telemetry_emit": lambda _event: None,
        "region": "ap-southeast-2",
        "sdk_client": ReplayOnlySDK(),
        "limiter": limiter,
        "max_response_bytes": 100_000,
        "call_mode_session": session,
    }
    with pytest.raises(LimiterWaitExceeded) as caught:
        if operation == "analyze_document":
            synchronous._analyze(TextractInlineClient(**arguments))
        elif operation == "get_document_analysis":
            request = ArchivedCallRequestEvidence(
                "source-call", {"operation": operation, "job_id": "job-1", "next_token_fingerprint": None}
            )
            monkeypatch.setattr(session, "archived_call_request", lambda **_kwargs: request)
            TextractClient(**arguments).get_document_analysis(job_id="job-1", next_token=None, poll=asynchronous.make_poll())
        else:
            TextractClient(**arguments).start_document_analysis(
                bucket="docs",
                key="invoice.pdf",
                version=None,
                feature_types=("FORMS",),
                queries=(),
                client_request_token="a" * 64,
                source_client_request_token_fingerprint="b" * 64,
            )
    assert caught.value.to_audit_dict() == session.evidence.error_data
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["latency_ms"] is None
    assert call["error"].to_dict() == session.evidence.error_data
    assert call["response_data"].to_dict() == session.evidence.response_data
    if mode is RunMode.REPLAY:
        assert limiter.acquisitions == 0
        assert call["source_call_id"] == session.evidence.source_call_id
        assert call["limiter_wait_ms"] == session.evidence.limiter_wait_ms
    else:
        assert limiter.acquisitions == 1
        assert call["limiter_wait_ms"] == 0.0
        assert session.verifications[0]["live_error_data"] == session.evidence.error_data
        assert session.verifications[0]["live_response_data"] == session.evidence.response_data


@pytest.mark.parametrize("wait", [None, 0.0], ids=["absent", "measured-zero"])
def test_replay_requires_a_measured_wait_for_refusal(wait: float | None) -> None:
    client, recorder, _, limiter = asynchronous._client(asynchronous.FakeSDK())
    client._call_mode_session = Session(replace(_refusal("get_document_analysis"), limiter_wait_ms=wait))
    with pytest.raises(AuditIntegrityError if wait is None else LimiterWaitExceeded):
        client.get_document_analysis(job_id="job-1", next_token=None, poll=asynchronous.make_poll())
    assert limiter.acquisitions == 0
    assert [call["limiter_wait_ms"] for call in recorder.calls] == ([] if wait is None else [0.0])


@pytest.mark.parametrize(
    ("response", "error", "latency"),
    [
        ({"attempts": False}, {}, None),
        ({"attempts": 1}, {}, None),
        ({"status": "service_error"}, {"type": "service_error", "code": "Timeout", "retryable": True}, None),
        ({"job_id": "job-1"}, {}, None),
        ({}, {"request_sent": True}, None),
        ({}, {"retryable": True}, None),
        ({}, {"retryable": False, "pricing_model": None, "provider_cost": None, "provider_cost_source": "not_available"}, None),
        ({}, {}, 0.0),
    ],
)
def test_replay_requires_consistent_no_send(response: dict[str, object], error: dict[str, object], latency: float | None) -> None:
    source = _refusal("get_document_analysis")
    assert source.response_data is not None and source.error_data is not None
    evidence = replace(
        source,
        response_data={**source.response_data, **response},
        error_data={**source.error_data, **error},
        latency_ms=latency,
    )
    client, recorder, _, limiter = asynchronous._client(asynchronous.FakeSDK())
    client._call_mode_session = Session(evidence)
    with pytest.raises(AuditIntegrityError):
        client.get_document_analysis(job_id="job-1", next_token=None, poll=asynchronous.make_poll())
    assert recorder.calls == [] and limiter.acquisitions == 0
