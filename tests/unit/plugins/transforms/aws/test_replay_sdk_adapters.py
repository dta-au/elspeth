"""Mode-aware AWS adapters reconstruct complete typed results before SDK dispatch."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_item_audit_authority
from tests.unit.plugins.transforms.aws.test_textract_client import make_poll

from elspeth.contracts import CallStatus, RunMode
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.plugins.transforms.aws.guardrails_client import BedrockGuardrailsClient, GuardrailResponseError
from elspeth.plugins.transforms.aws.replay_sdk import DeferredAWSClient, ReplayOnlySDK
from elspeth.plugins.transforms.aws.textract_bucket_region import BucketRegionUnverifiedError, HeadBucketClient
from elspeth.plugins.transforms.aws.textract_client import TextractClient, TextractInlineClient, TextractServiceError


@dataclass
class Recorder:
    calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, _state_id: str, **_kwargs: object) -> int:
        return len(self.calls)

    begin_call = begin_recording

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(call_id=f"new-{len(self.calls)}")


@dataclass
class Session:
    evidence: ReplayCallEvidence
    mode: RunMode = RunMode.REPLAY
    source_run_id: str = "source-run"
    requests: list[dict[str, Any]] = field(default_factory=list)
    verifications: list[dict[str, Any]] = field(default_factory=list)
    admissions: list[dict[str, Any]] = field(default_factory=list)
    admission_error: Exception | None = None

    def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
        self.requests.append(kwargs)
        return self.evidence

    def verify_call(self, **kwargs: Any) -> None:
        self.verifications.append(kwargs)

    def admit_verify_call(self, **kwargs: Any) -> None:
        self.admissions.append(kwargs)
        if self.admission_error is not None:
            raise self.admission_error

    def archived_call_request(self, **kwargs: Any) -> object:
        # A verify poll reads the archived source request (to substitute the
        # source job id) before admission; an invalid source call refuses here.
        del kwargs
        if self.admission_error is not None:
            raise self.admission_error
        raise AssertionError("this fake archives no source request")


def _evidence(
    payload: dict[str, Any] | None, *, status: CallStatus = CallStatus.SUCCESS, error: dict[str, Any] | None = None
) -> ReplayCallEvidence:
    return ReplayCallEvidence("source-call", status, payload, error, 4.0)


def test_textract_replay_start_and_page_without_sdk_dispatch() -> None:
    recorder = Recorder()
    session = Session(
        _evidence(
            {
                "operation": "start_document_analysis",
                "status": "success",
                "job_id": "job-1",
                "request_id_present": True,
                "attempts": 2,
            }
        )
    )
    client = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100_000,
        call_mode_session=session,
    )
    receipt = client.start_document_analysis(
        bucket="docs",
        key="invoice.pdf",
        version=None,
        feature_types=("FORMS",),
        queries=(),
        client_request_token="a" * 64,
        source_client_request_token_fingerprint="b" * 64,
    )
    assert receipt.job_id == "job-1"
    assert recorder.calls[0]["source_call_id"] == "source-call"
    assert session.requests[0]["current_state_id"] == "state-1"
    assert session.requests[0]["request_data"]["client_request_token_fingerprint"] == "b" * 64

    session.evidence = _evidence(
        {
            "operation": "get_document_analysis",
            "status": "success",
            "attempts": 1,
            "request_id_present": True,
            "next_token_present": False,
            "next_token": None,
            "next_token_fingerprint": None,
            "semantic_response": {
                "JobStatus": "SUCCEEDED",
                "DocumentMetadata": {"Pages": 1},
                "AnalyzeDocumentModelVersion": "1.0",
                "Blocks": [{"BlockType": "PAGE", "Id": "p", "Page": 1}],
            },
        }
    )
    page = client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)
    assert page.semantic_response["JobStatus"] == "SUCCEEDED"
    assert page.next_token is None
    assert len(recorder.calls) == 2


def test_textract_replay_rejects_legacy_page_without_raw_next_token() -> None:
    recorder = Recorder()
    session = Session(
        _evidence(
            {
                "operation": "get_document_analysis",
                "status": "success",
                "attempts": 1,
                "request_id_present": True,
                "next_token_present": True,
                "next_token_fingerprint": "a" * 64,
                "semantic_response": {"JobStatus": "IN_PROGRESS"},
            }
        )
    )
    client = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100_000,
        call_mode_session=session,
    )
    with pytest.raises(AuditIntegrityError, match="incomplete response evidence"):
        client.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)
    assert recorder.calls == []


def test_textract_inline_replay_returns_exact_semantic_payload() -> None:
    recorder = Recorder()
    session = Session(
        _evidence(
            {
                "operation": "analyze_document",
                "status": "success",
                "attempts": 3,
                "request_id_present": True,
                "semantic_response": {
                    "DocumentMetadata": {"Pages": 1},
                    "AnalyzeDocumentModelVersion": "1.0",
                    "Blocks": [{"BlockType": "PAGE", "Id": "p", "Page": 1}],
                },
            }
        )
    )
    client = TextractInlineClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100_000,
        call_mode_session=session,
    )
    result = client.analyze_document(
        max_blocks=100_000,
        document_bytes=b"document",
        document_sha256="a" * 64,
        document_format="pdf",
        feature_types=("FORMS",),
        queries=(),
    )
    assert result.sdk_attempts == 3
    assert result.semantic_response["DocumentMetadata"]["Pages"] == 1
    assert len(recorder.calls) == 1


@pytest.mark.parametrize(("latency", "wait"), [(None, None), (0.0, 0.0), (1.75, 4.5)])
def test_s3_region_replay_returns_proof_without_sdk_dispatch(latency: float | None, wait: float | None) -> None:
    recorder = Recorder()
    events: list[Any] = []
    session = Session(
        _evidence(
            {
                "operation": "head_bucket_region",
                "status": "verified",
                "observed_region": "ap-southeast-2",
                "proof_source": "response_header",
                "provider_code": None,
                "http_status": 200,
                "attempts": 1,
            }
        )
    )
    session.evidence = replace(session.evidence, latency_ms=latency, limiter_wait_ms=wait)
    client = HeadBucketClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=events.append,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        call_mode_session=session,
    )
    proof = client.verify_bucket_region("docs")
    assert proof.region == "ap-southeast-2"
    assert recorder.calls[0]["source_call_id"] == "source-call"
    assert recorder.calls[0]["latency_ms"] == events[0].latency_ms == latency
    assert recorder.calls[0]["limiter_wait_ms"] == events[0].limiter_wait_ms == wait


@pytest.mark.parametrize(("latency", "wait"), [(None, None), (0.0, 0.0), (1.75, 4.5)])
def test_guardrail_replay_uses_source_run_target_identity_and_restores_request_id(latency: float | None, wait: float | None) -> None:
    recorder = Recorder()
    events: list[Any] = []
    session = Session(
        _evidence(
            {
                "operation": "apply_guardrail",
                "status": "safe",
                "attempts": 1,
                "detected": False,
                "intervened": False,
                "matched_filters": (),
                "usage": {
                    "contentPolicyUnits": 1,
                    "contextualGroundingPolicyUnits": 0,
                    "sensitiveInformationPolicyFreeUnits": 0,
                    "sensitiveInformationPolicyUnits": 0,
                    "topicPolicyUnits": 0,
                    "wordPolicyUnits": 0,
                },
                "request_id": "provider-request",
                "request_id_present": True,
            }
        )
    )
    session.evidence = replace(session.evidence, latency_ms=latency, limiter_wait_ms=wait)
    client = BedrockGuardrailsClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=events.append,
        guardrail_identifier="guardrail",
        guardrail_version="1",
        region="us-east-1",
        audit_salt=b"current-run-key-current-run-key-01",
        source_audit_salt=b"source-run-key-source-run-key-01",
        sdk_client=ReplayOnlySDK(),
        call_mode_session=session,
    )
    decision = client.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    assert decision.request_id == "provider-request"
    assert recorder.calls[0]["latency_ms"] == events[0].latency_ms == latency
    assert recorder.calls[0]["limiter_wait_ms"] == events[0].limiter_wait_ms == wait
    assert session.requests[0]["request_data"]["target_fingerprint"] != recorder.calls[0]["request_data"].to_dict()["target_fingerprint"]
    assert "private text" not in repr(recorder.calls)


def test_guardrail_replay_refuses_legacy_response_missing_request_id() -> None:
    recorder = Recorder()
    session = Session(
        _evidence(
            {
                "operation": "apply_guardrail",
                "status": "safe",
                "attempts": 1,
                "detected": False,
                "intervened": False,
                "matched_filters": (),
                "usage": {},
                "request_id_present": True,
            }
        )
    )
    client = BedrockGuardrailsClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        guardrail_identifier="guardrail",
        guardrail_version="1",
        region="us-east-1",
        audit_salt=b"current-run-key-current-run-key-01",
        source_audit_salt=b"source-run-key-source-run-key-01",
        sdk_client=ReplayOnlySDK(),
        call_mode_session=session,
    )
    with pytest.raises(AuditIntegrityError, match="incomplete response evidence"):
        client.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    assert recorder.calls == []


def test_textract_replay_restores_recorded_service_failure_without_sdk_dispatch() -> None:
    recorder = Recorder()
    session = Session(
        _evidence(
            {"operation": "start_document_analysis", "status": "service_error", "attempts": 3},
            status=CallStatus.ERROR,
            error={"type": "service_error", "code": "ThrottlingException", "retryable": True},
        )
    )
    client = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100_000,
        call_mode_session=session,
    )
    with pytest.raises(TextractServiceError) as exc_info:
        client.start_document_analysis(
            bucket="docs",
            key="invoice.pdf",
            version=None,
            feature_types=("FORMS",),
            queries=(),
            client_request_token="a" * 64,
            source_client_request_token_fingerprint="b" * 64,
        )
    assert exc_info.value.retryable is True
    assert recorder.calls[0]["status"] is CallStatus.ERROR
    assert recorder.calls[0]["source_call_id"] == "source-call"


def test_textract_verify_records_live_call_and_compares_source_request_identity() -> None:
    class LiveSDK:
        def start_document_analysis(self, **_kwargs: Any) -> object:
            return {"JobId": "live-job", "ResponseMetadata": {"RequestId": "req", "RetryAttempts": 0}}

        def close(self) -> None:
            return None

    recorder = Recorder()
    session = Session(_evidence(None), mode=RunMode.VERIFY)
    client = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=LiveSDK(),
        max_response_bytes=100_000,
        call_mode_session=session,
    )
    receipt = client.start_document_analysis(
        bucket="docs",
        key="invoice.pdf",
        version=None,
        feature_types=("FORMS",),
        queries=(),
        client_request_token="a" * 64,
        source_client_request_token_fingerprint="b" * 64,
    )
    assert receipt.job_id == "live-job"
    assert recorder.calls[0]["source_call_id"] is None
    assert session.verifications[0]["current_call_id"] == "new-1"
    assert session.verifications[0]["request_data"]["client_request_token_fingerprint"] == "b" * 64
    assert session.admissions[0]["request_data"]["client_request_token_fingerprint"] == "b" * 64


def test_guardrail_verify_compares_source_target_without_auditing_private_text() -> None:
    class LiveSDK:
        def apply_guardrail(self, **_kwargs: Any) -> object:
            return {
                "usage": {
                    "contentPolicyUnits": 1,
                    "contextualGroundingPolicyUnits": 0,
                    "sensitiveInformationPolicyFreeUnits": 0,
                    "sensitiveInformationPolicyUnits": 0,
                    "topicPolicyUnits": 0,
                    "wordPolicyUnits": 0,
                },
                "action": "NONE",
                "outputs": [],
                "assessments": [
                    {
                        "contentPolicy": {
                            "filters": [
                                {
                                    "type": "PROMPT_ATTACK",
                                    "confidence": "NONE",
                                    "action": "NONE",
                                    "detected": False,
                                }
                            ]
                        }
                    }
                ],
                "ResponseMetadata": {"RequestId": "provider-request", "RetryAttempts": 0},
            }

        def close(self) -> None:
            return None

    recorder = Recorder()
    session = Session(_evidence(None), mode=RunMode.VERIFY)
    client = BedrockGuardrailsClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        guardrail_identifier="guardrail",
        guardrail_version="1",
        region="us-east-1",
        audit_salt=b"current-run-key-current-run-key-01",
        source_audit_salt=b"source-run-key-source-run-key-01",
        sdk_client=LiveSDK(),
        call_mode_session=session,
    )
    decision = client.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    assert decision.request_id == "provider-request"
    assert (
        session.verifications[0]["request_data"]["target_fingerprint"] != recorder.calls[0]["request_data"].to_dict()["target_fingerprint"]
    )
    assert session.verifications[0]["current_call_id"] == "new-1"
    assert "private text" not in repr(recorder.calls)


@pytest.mark.parametrize("operation", ["s3", "bedrock"])
def test_provider_latency_ends_before_local_validation(operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed = 0.0
    monkeypatch.setattr("time.perf_counter", lambda: elapsed)

    class SlowResponse(dict[str, object]):
        def __iter__(self) -> Iterator[str]:
            nonlocal elapsed
            elapsed += 1
            return super().__iter__()

    def respond(**_kwargs: object) -> SlowResponse:
        nonlocal elapsed
        elapsed += 0.125
        return SlowResponse(unexpected=True)

    recorder = Recorder()
    events: list[Any] = []
    common = {
        **mock_item_audit_authority("run-1"),
        "execution": recorder,
        "state_id": "state-1",
        "run_id": "run-1",
        "telemetry_emit": events.append,
        "region": "us-east-1",
    }
    if operation == "s3":
        s3 = HeadBucketClient(**common, sdk_client=SimpleNamespace(head_bucket=respond))
        with pytest.raises(BucketRegionUnverifiedError):
            s3.verify_bucket_region("docs")
    else:
        guardrail = BedrockGuardrailsClient(
            **common,
            guardrail_identifier="guardrail",
            guardrail_version="1",
            audit_salt=b"current-run-key-current-run-key-01",
            sdk_client=SimpleNamespace(apply_guardrail=respond),
        )
        with pytest.raises(GuardrailResponseError):
            guardrail.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    assert elapsed > 1
    assert recorder.calls[0]["latency_ms"] == events[0].latency_ms == 125.0
    assert recorder.calls[0]["limiter_wait_ms"] is events[0].limiter_wait_ms is None


@pytest.mark.parametrize("admission_message", ["missing source call", "ambiguous source call"])
def test_verify_invalid_source_call_prevents_all_aws_sdk_construction_and_dispatch(admission_message: str) -> None:
    builds: list[str] = []

    def forbidden_build() -> object:
        builds.append("constructed")
        raise AssertionError("SDK construction escaped verify admission")

    recorder = Recorder()
    session = Session(_evidence(None), mode=RunMode.VERIFY, admission_error=AuditIntegrityError(admission_message))
    sdk = DeferredAWSClient(forbidden_build)
    common = {
        **mock_item_audit_authority("run-1"),
        "execution": recorder,
        "state_id": "state-1",
        "run_id": "run-1",
        "telemetry_emit": lambda _event: None,
        "call_mode_session": session,
    }
    textract = TextractClient(**common, region="ap-southeast-2", sdk_client=sdk, max_response_bytes=100_000)
    inline = TextractInlineClient(**common, region="ap-southeast-2", sdk_client=sdk, max_response_bytes=100_000)
    head_bucket = HeadBucketClient(**common, region="ap-southeast-2", sdk_client=sdk)
    guardrail = BedrockGuardrailsClient(
        **common,
        guardrail_identifier="guardrail",
        guardrail_version="1",
        region="us-east-1",
        audit_salt=b"current-run-key-current-run-key-01",
        source_audit_salt=b"source-run-key-source-run-key-01",
        sdk_client=sdk,
    )
    with pytest.raises(AuditIntegrityError, match=admission_message):
        textract.start_document_analysis(
            bucket="docs",
            key="invoice.pdf",
            version=None,
            feature_types=("FORMS",),
            queries=(),
            client_request_token="a" * 64,
            source_client_request_token_fingerprint="b" * 64,
        )
    with pytest.raises(AuditIntegrityError, match=admission_message):
        textract.get_document_analysis(poll=make_poll(), job_id="job-1", next_token=None)
    with pytest.raises(AuditIntegrityError, match=admission_message):
        inline.analyze_document(
            max_blocks=100_000,
            document_bytes=b"document",
            document_sha256="a" * 64,
            document_format="pdf",
            feature_types=("FORMS",),
            queries=(),
        )
    with pytest.raises(AuditIntegrityError, match=admission_message):
        head_bucket.verify_bucket_region("docs")
    with pytest.raises(AuditIntegrityError, match=admission_message):
        guardrail.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    # The Textract poll refuses at the archived-request read (source job id
    # substitution), one step before admission; the other four refuse at admission.
    assert len(session.admissions) == 4
    assert builds == []
    assert recorder.calls == []


def test_guardrail_direct_verify_client_defers_sdk_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    builds: list[str] = []

    def forbidden_build(_region: str) -> object:
        builds.append("constructed")
        raise AssertionError("SDK constructed before verify admission")

    monkeypatch.setattr("elspeth.plugins.transforms.aws.guardrails_client.build_bedrock_runtime_client", forbidden_build)
    recorder = Recorder()
    session = Session(_evidence(None), mode=RunMode.VERIFY, admission_error=AuditIntegrityError("missing source call"))
    client = BedrockGuardrailsClient(
        **mock_item_audit_authority("run-1"),
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        guardrail_identifier="guardrail",
        guardrail_version="1",
        region="us-east-1",
        audit_salt=b"current-run-key-current-run-key-01",
        source_audit_salt=b"source-run-key-source-run-key-01",
        call_mode_session=session,
    )
    with pytest.raises(AuditIntegrityError, match="missing source call"):
        client.apply_guardrail(text="private text", source="INPUT", required_filters=("PROMPT_ATTACK",))
    assert builds == []
    assert recorder.calls == []


@pytest.mark.parametrize("matches", [True, False], ids=["same-error", "different-error"])
def test_textract_verify_aggregate_preserves_local_ids(matches: bool) -> None:
    import json
    from contextlib import closing

    from tests.fixtures.landscape import claim_test_work_item, leader_coordination_token, make_recorder_with_run, register_test_node
    from tests.unit.plugins.transforms.aws.test_textract_client import FakeSDK, _metadata

    from elspeth.contracts import Call, NodeType
    from elspeth.contracts.errors import VerificationMismatchError
    from elspeth.contracts.hashing import CANONICAL_VERSION
    from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession

    source = make_recorder_with_run(run_id="source")
    execution = source.execution

    def run_job(run_id: str, session: AuditedCallModeSession | None) -> tuple[Call, Call]:
        leader = leader_coordination_token(source.factory, run_id)
        register_test_node(source.data_flow, run_id, "transform-1", plugin_name="transform")
        _, token = source.data_flow.create_row_with_token(
            source.source_node_id, 0, {}, source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
        state = execution.begin_node_state(token.token_id, "transform-1", 0, {}, member_token=leader.membership)
        item = claim_test_work_item(source.factory, member_token=leader.membership, token_id=state.token_id, node_id=state.node_id)
        data = {
            "ResponseMetadata": _metadata(),
            "JobStatus": "SUCCEEDED",
            "DocumentMetadata": {"Pages": 1},
            "AnalyzeDocumentModelVersion": "1.0",
            "Blocks": [{"BlockType": "PAGE", "Page": 1, "Id": "duplicate"}],
        }
        client = TextractClient(
            execution=execution,
            state_id=state.state_id,
            run_id=run_id,
            member_token=leader.membership,
            work_item=item,
            region="ap-southeast-2",
            sdk_client=FakeSDK(get_responses=[{**data, "NextToken": "page-2"}, data]),
            max_response_bytes=100000,
            telemetry_emit=lambda _event: None,
            call_mode_session=session,
        )
        poll = make_poll()
        if session is None and not matches:
            # Same provider pages, but the source refused the total before checking duplicate IDs.
            poll.max_blocks = 1
        part = client.get_document_analysis(job_id="job-1", next_token=None, poll=poll)
        client.get_document_analysis(job_id="job-1", next_token=part.next_token, poll=poll)
        first, last = sorted(execution.get_all_calls_for_run(run_id), key=lambda c: c.call_index)
        assert first.status is CallStatus.SUCCESS and last.status is CallStatus.ERROR and last.error_json is not None
        error = json.loads(last.error_json)
        assert error["prior_page_call_ids"] == [first.call_id]
        assert error["reason"] == ("result.aggregate_invalid" if session is not None or matches else "result.limit_exceeded")
        return first, last

    with closing(source.db):
        initial, terminal = run_job(source.run_id, None)
        current = source.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id="current",
            run_mode=RunMode.VERIFY,
            replay_from_run_id=source.run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        register_test_node(source.data_flow, current.run_id, source.source_node_id, node_type=NodeType.SOURCE, plugin_name="source")
        session = AuditedCallModeSession(
            source.factory,
            current_run_id=current.run_id,
            source_run_id=source.run_id,
            mode=RunMode.VERIFY,
            coordination_token=leader_coordination_token(source.factory, current.run_id),
        )
        first, last = run_job(current.run_id, session)
        assert first.call_id != initial.call_id
        decisions = {d.current_call_id: d for d in execution.get_verification_decisions_for_run(current.run_id)}
        assert decisions[first.call_id].is_match is True
        decision = decisions[last.call_id]
        assert decision.source_call_id == terminal.call_id
        assert decision.is_match is matches
        if matches:
            session.assert_complete()
        else:
            assert "error_hash" in json.loads(decision.differences_json)
            with pytest.raises(VerificationMismatchError):
                session.assert_complete()


@pytest.mark.parametrize("change", ["none", "page-id", "status", "blocks", "token", "missing-semantic"])
def test_terminal_aggregate_replay_rechecks_retained_pages(change: str) -> None:
    import json

    from tests.unit.plugins.clients.test_http import recorded_row
    from tests.unit.plugins.transforms.aws.test_textract_client import FakeSDK, _metadata

    data = {
        "ResponseMetadata": _metadata(),
        "JobStatus": "SUCCEEDED",
        "DocumentMetadata": {"Pages": 1},
        "AnalyzeDocumentModelVersion": "1.0",
        "Blocks": [{"BlockType": "PAGE", "Page": 1, "Id": "duplicate"}],
    }
    with recorded_row() as (ctx, factory):
        sdk = FakeSDK(get_responses=[{**data, "NextToken": "page-2"}, data])
        live = TextractClient(
            execution=factory.execution,
            state_id="state-1",
            run_id=ctx.run_id,
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
            region="ap-southeast-2",
            sdk_client=sdk,
            max_response_bytes=100000,
            telemetry_emit=lambda _event: None,
        )
        poll = make_poll()
        part = live.get_document_analysis(job_id="job-1", next_token=None, poll=poll)
        terminal = live.get_document_analysis(job_id="job-1", next_token=part.next_token, poll=poll)
        first, last = sorted(factory.execution.get_all_calls_for_run(ctx.run_id), key=lambda c: c.call_index)
        assert first.status is CallStatus.SUCCESS and last.status is CallStatus.ERROR and last.error_json is not None
        assert terminal.verdict.row_error == {"reason": "malformed_response", "error_type": "result_validation"}
        error = json.loads(last.error_json)
        assert error == {
            "type": "malformed_response",
            "reason": "result.aggregate_invalid",
            "prior_page_call_ids": [first.call_id],
            "includes_current_call": True,
            "retryable": False,
        }
        initial = factory.execution.get_call_response_data(first.call_id).data
        retained = factory.execution.get_call_response_data(last.call_id).data
        assert initial is not None and retained is not None
        assert initial["next_token"] == "page-2" and retained["semantic_response"]["Blocks"][0]["Id"] == "duplicate"

    session = Session(ReplayCallEvidence(first.call_id, first.status, initial, None, 1.0))
    recorder = Recorder()
    replay = TextractClient(
        **mock_item_audit_authority("run-1"),
        execution=cast(CallRecorder, recorder),
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100000,
        call_mode_session=cast(CallModeSession, session),
    )
    poll = make_poll()
    part = replay.get_document_analysis(job_id="job-1", next_token=None, poll=poll)
    payload = dict(retained)
    if change == "page-id":
        error["prior_page_call_ids"] = ["wrong-page"]
    elif change == "blocks":
        payload["semantic_response"] = {**retained["semantic_response"], "Blocks": []}
    elif change == "token":
        payload["next_token"] = "extra"
    elif change == "missing-semantic":
        del payload["semantic_response"]
    status = CallStatus.SUCCESS if change == "status" else last.status
    session.evidence = ReplayCallEvidence(last.call_id, status, payload, error, 1.0)
    if change == "none":
        result = replay.get_document_analysis(job_id="job-1", next_token=part.next_token, poll=poll)
        assert result.verdict == terminal.verdict
        assert recorder.calls[-1]["status"] is CallStatus.ERROR
        assert recorder.calls[-1]["error"].to_dict()["prior_page_call_ids"] == ["new-1"]
    else:
        with pytest.raises(AuditIntegrityError):
            replay.get_document_analysis(job_id="job-1", next_token=part.next_token, poll=poll)
        assert len(recorder.calls) == 1


@pytest.mark.parametrize("change", ["none", "success", "reason", "classifier-crash"])
def test_inline_replay_rechecks_semantic_error(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.plugins.transforms.aws.test_textract_inline_client import _analyze

    payload = {
        "operation": "analyze_document",
        "status": "malformed_response",
        "request_id_present": True,
        "attempts": 1,
        "semantic_response": {"DocumentMetadata": {"Pages": 1}, "AnalyzeDocumentModelVersion": "1.0"},
    }
    error = {
        "type": "malformed_response",
        "reason": "result.invalid_page" if change == "reason" else "result.inline_invalid",
        "retryable": False,
    }
    evidence = _evidence(payload, status=CallStatus.ERROR, error=error)
    if change == "success":
        evidence = _evidence({**payload, "status": "success"})
    recorder = Recorder()
    client = TextractInlineClient(
        **mock_item_audit_authority("run-1"),
        execution=cast(CallRecorder, recorder),
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        region="ap-southeast-2",
        sdk_client=ReplayOnlySDK(),
        max_response_bytes=100000,
        call_mode_session=cast(CallModeSession, Session(evidence)),
    )
    if change == "classifier-crash":

        def broken(**kwargs: object) -> None:
            raise RuntimeError("unexpected")

        monkeypatch.setattr("elspeth.plugins.transforms.aws.textract_client.normalize_analyze_document_result", broken)
        with pytest.raises(AuditIntegrityError, match="classifier_failed"):
            _analyze(client)
        assert recorder.calls[0]["error"].to_dict()["reason"] == "classifier_failed"
    elif change == "none":
        result = _analyze(client)
        assert result.verdict.row_error == {"reason": "malformed_response", "error_type": "result_validation"}
        assert recorder.calls[0]["error"].to_dict() == error
    else:
        with pytest.raises(AuditIntegrityError, match="contradictory"):
            _analyze(client)
        assert recorder.calls == []
