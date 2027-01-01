"""Tests for AuditedHTTPClient (GET and POST methods).

Coverage goals:
- POST method recording to Landscape
- Header fingerprinting (auth tokens, API keys)
- Response format handling (JSON, text, binary)
- Telemetry emission error handling
- Rate limiting integration
"""

import base64
import gzip
import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audited_url import fingerprint_url
from elspeth.contracts.call_data import HTTPCallError, HTTPCallRequest, HTTPCallResponse
from elspeth.contracts.call_mode import ReplayCallEvidence, VerificationDecision
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.enums import CallEffect, RunMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, VerificationMismatchError
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES, KnownSentValues
from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
    ServiceReportedFailureError,
    ServiceReportedFailureReason,
)
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients.base import CallTiming
from elspeth.plugins.infrastructure.clients.deadline import DeadlineBoundTransport, DeadlineHTTPTransport, GuardedClient
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPResponseBodyRefused, ResponseParse, _is_same_address
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import make_recorder_with_run, register_test_node
from tests.fixtures.mock_audit import mock_audit_authority
from tests.fixtures.provider_runs import make_comparison_run, make_provider_run


@pytest.mark.parametrize(
    ("family", "reason", "cause"),
    [
        *[
            (MalformedResponseError, reason, None)
            for reason in MalformedResponseReason
            if reason is not MalformedResponseReason.CLASSIFIER_FAILED
        ],
        *[(ResponseRefusedError, reason, None) for reason in ResponseRefusedReason],
        *[
            (
                ServiceReportedFailureError,
                reason,
                "Bad.Input-1" if reason in (ServiceReportedFailureReason.JOB_FAILED, ServiceReportedFailureReason.JOB_CANCELED) else None,
            )
            for reason in ServiceReportedFailureReason
        ],
    ],
    ids=lambda value: value.__name__ if isinstance(value, type) else str(value),
)
@respx.mock
def test_response_rejection_persists_closed_evidence(family, reason, cause) -> None:
    source = make_recorder_with_run()
    parsed: list[httpx.Response] = []

    def reject(response: httpx.Response) -> None:
        parsed.append(response)
        if family is ServiceReportedFailureError:
            raise family("private", reason=reason, cause=cause)
        raise family("private", reason=reason)

    parse = ResponseParse(reject)
    with closing(source.db):
        op = source.execution.begin_operation(source.source_node_id, "source_load", coordination_token=source.coordination_token)
        respx.get("https://api.example.com/data").respond(200, content=b"data")
        with closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=source.execution,
                state_id=None,
                operation_id=op.operation_id,
                run_id=source.run_id,
                coordination_token=source.coordination_token,
                telemetry_emit=lambda _event: None,
            )
        ) as client:
            response = client.get("https://api.example.com/data", response_classifier=parse.classify)
            with pytest.raises(family):
                parse(response)
            assert parsed == [response]
        [call] = source.execution.get_operation_calls(op.operation_id)
        assert call.status is CallStatus.ERROR
        assert call.error_json is not None
        expected = {"type": family.__name__, "reason": reason.value, "message": reason.value, "status_code": 200}
        if cause is not None:
            expected["cause"] = cause
        assert json.loads(call.error_json) == expected


@pytest.mark.parametrize("family", [MalformedResponseError, ResponseRefusedError, ServiceReportedFailureError])
@respx.mock
def test_unregistered_reason_is_a_classifier_failure(family, http_client, mock_execution) -> None:
    def reject(response: httpx.Response) -> None:
        raise family("private", reason="not_registered")

    respx.get("https://api.example.com/data").respond(200, content=b"data")
    with pytest.raises(ValueError, match="classification"):
        http_client.get("https://api.example.com/data", response_classifier=ResponseParse(reject).classify)
    [call] = mock_execution.record_call.call_args_list
    assert call.kwargs["status"] is CallStatus.ERROR
    assert call.kwargs["error"].to_dict()["reason"] == "classifier_failed"


@pytest.mark.parametrize("cause", ["", "private message", "a" * 129, "code\n"])
def test_service_cause_must_be_a_bounded_token(cause: str) -> None:
    with pytest.raises(ValueError):
        HTTPCallError(type="ServiceReportedFailureError", message="job.failed", reason=ServiceReportedFailureReason.JOB_FAILED, cause=cause)


@pytest.mark.parametrize(
    ("error_type", "reason"),
    [
        pytest.param("MalformedResponseError", ResponseRefusedReason.SIZE_LIMIT, id="refused-as-malformed"),
        pytest.param("ResponseRefusedError", MalformedResponseReason.INVALID_JSON, id="malformed-as-refused"),
        pytest.param("HTTPError", ServiceReportedFailureReason.JOB_FAILED, id="service-as-transport"),
    ],
)
def test_recorded_error_type_must_match_its_reason_family(error_type: str, reason: ResponseReason) -> None:
    with pytest.raises(ValueError, match="invalid HTTP response classification"):
        HTTPCallError(type=error_type, message="private", reason=reason)


def test_recorded_error_type_matching_its_reason_family_is_accepted() -> None:
    error = HTTPCallError(type="ResponseRefusedError", message="private", reason=ResponseRefusedReason.SIZE_LIMIT)

    assert error.to_dict()["reason"] == "response.size_limit"


@pytest.mark.parametrize(
    "kind", ["MalformedResponseError", "ResponseRefusedError", "ServiceReportedFailureError", "HTTPResponseBodyRefused"]
)
def test_classified_http_errors_require_a_reason(kind: str) -> None:
    with pytest.raises(ValueError, match="classified reason"):
        HTTPCallError(type=kind, message="unclassified")
    assert HTTPCallError(type="ReadError", message="closed").to_dict() == {"type": "ReadError", "message": "closed"}


@pytest.mark.parametrize("reason", ["coding.invalid", ServiceReportedFailureReason.JOB_FAILED, None])
def test_http_body_refusal_rejects_unowned_reason(reason: Any) -> None:
    with pytest.raises(ValueError, match="classification"):
        HTTPResponseBodyRefused(reason=reason, response_payload=HTTPCallResponse(200, {}))


@contextmanager
def recorded_row() -> Iterator[tuple[PluginContext, RecorderFactory]]:
    """Bind the real row recorder and the scheduler's claim to the same token."""
    from tests.fixtures.factories import make_context, make_token_info
    from tests.fixtures.landscape import claim_test_work_item

    setup = make_recorder_with_run(run_id="run-1")
    factory = setup.factory
    with closing(setup.db):
        leader = setup.coordination_token
        register_test_node(factory.data_flow, setup.run_id, "transform-1", plugin_name="transform")
        factory.data_flow.create_row_with_token(
            setup.source_node_id,
            0,
            {"name": "test"},
            row_id="row-1",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader,
            token_id="tok-1",
        )
        state = factory.execution.begin_node_state(
            "tok-1", "transform-1", 0, {"name": "test"}, state_id="state-1", member_token=leader.membership
        )
        item = claim_test_work_item(factory, member_token=leader.membership, token_id=state.token_id, node_id=state.node_id)
        state_id = state.state_id
        yield (
            make_context(
                run_id="run-1",
                state_id=state_id,
                node_id="transform-1",
                token=make_token_info(token_id=item.token_id, row_id=item.row_id),
                coordination_token=leader,
                member_token=leader.membership,
                work_item=item,
                landscape=factory.plugin_audit_writer(),
            ),
            factory,
        )


class _CallArgs:
    def __init__(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.args = args
        self.kwargs = kwargs

    def __getitem__(self, index: int) -> tuple[Any, ...] | dict[str, Any]:
        if index == 0:
            return self.args
        if index == 1:
            return self.kwargs
        raise IndexError(index)


class _CallRecorder:
    def __init__(self, *, return_value: Any = None, side_effect: Exception | None = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.call_args: _CallArgs | None = None
        self.call_args_list: list[_CallArgs] = []

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args = _CallArgs(args, kwargs)
        self.call_args_list.append(self.call_args)
        if self.side_effect is not None:
            raise self.side_effect
        return self.return_value

    def assert_called_once(self) -> None:
        assert self.call_count == 1


class _ExecutionRepositoryFake:
    def __init__(self) -> None:
        self._next_call_index = 0
        self.record_call = _CallRecorder(return_value=SimpleNamespace(call_id="call-1"))

    def allocate_call_index(self, _state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        call_index = self._next_call_index
        self._next_call_index += 1
        return call_index

    def allocate_operation_call_index(self, _operation_id: str, *, coordination_token: CoordinationToken) -> int:
        call_index = self._next_call_index
        self._next_call_index += 1
        return call_index

    begin_call = begin_recording

    def record_operation_call(self, **kwargs: Any) -> Any:
        return self.record_call(**kwargs)


class _LimiterFake:
    def __init__(self) -> None:
        self.acquire = _CallRecorder()


@pytest.fixture
def mock_execution():
    """Create mock ExecutionRepository."""
    return _ExecutionRepositoryFake()


@pytest.fixture
def mock_telemetry_emit():
    """Create mock telemetry emit callback."""
    return _CallRecorder()


@pytest.fixture
def http_client(mock_execution, mock_telemetry_emit):
    """Create AuditedHTTPClient with mocked dependencies."""
    return AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
        timeout=30.0,
    )


@pytest.mark.parametrize("path", ["direct", "pinned", "policy", "write"])
@pytest.mark.parametrize("status", [200, 401, 429, 503])
@respx.mock
def test_response_replaces_sent_credentials_before_status_policy_or_audit(
    path: str, status: int, mock_execution, mock_telemetry_emit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "response-replacement-test-key")
    credential = "transport-key-123456"
    sent = f"Bearer {credential}"
    safe_request = _pinned_request()
    pinned = path in {"pinned", "policy"}
    url = safe_request.connection_url if pinned else safe_request.original_url
    method = "POST" if path == "write" else "GET"
    body = json.dumps({"echo": credential}).encode()
    respx.request(method, url).respond(
        status,
        content=body,
        headers={"content-type": "application/json", "retry-after": "7", "x-echo": sent},
    )
    policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if path == "policy" else HTTPAuditPolicy.GENERIC
    client = AuditedHTTPClient(
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="state",
        run_id="run",
        telemetry_emit=mock_telemetry_emit,
        audit_policy=policy,
        max_response_body_bytes=1024 if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 else None,
        known_sent_values=KnownSentValues((credential,)),
    )
    with closing(client):
        if pinned:
            response, _, _ = client.request_ssrf_safe(
                method, safe_request, headers={"Authorization": sent}, response_classifier=accept_http_response
            )
        elif path == "write":
            response = client.post(safe_request.original_url, headers={"Authorization": sent}, response_classifier=accept_http_response)
        else:
            response = client.get(safe_request.original_url, headers={"Authorization": sent}, response_classifier=accept_http_response)
    retained = repr((response.content, response.headers, mock_execution.record_call.call_args, mock_telemetry_emit.call_args))
    assert response.status_code == status and response.headers["retry-after"] == "7"
    assert REDACTED_CREDENTIAL_TEXT in retained and credential not in retained


@pytest.mark.parametrize(
    ("header", "sent", "known", "answered", "kept"),
    [
        ("Authorization", "Bearer 1234567890123456", "1234567890123456", "Bearer 1234567890123456", "Bearer <redacted-secret>"),
        ("Authorization", "Bearer 123456789", "123456789", "Bearer 123456789", "Bearer 123456789"),
        ("Authorization", "Shared-Key 1234567890123456", "1234567890123456", "1234567890123456", "<redacted-secret>"),
        ("X-API-Key", "correct horse battery staple", "correct horse battery staple", "horse battery staple", "horse battery staple"),
        (
            "X-API-Key",
            "correct horse battery staple",
            "correct horse battery staple",
            "a correct horse battery staple",
            "a <redacted-secret>",
        ),
        ("X-API-Key", "short", "short", "a short answer", "a short answer"),
    ],
    ids=["sixteen-byte-bearer-token", "nine-byte-bearer-token", "named-scheme", "part-of-a-key", "whole-key", "short-key"],
)
@pytest.mark.parametrize("answer", ["text", "no-content", "refused-coding"])
@respx.mock
def test_only_a_whole_sent_credential_is_replaced_in_each_kind_of_answer(
    header: str,
    sent: str,
    known: str,
    answered: str,
    kept: str,
    answer: str,
    http_client,
    mock_execution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "whole-credential-test-key")
    respx.get("https://api.example.com/whole").mock(
        return_value=httpx.Response(
            204 if answer == "no-content" else 400,
            headers={"x-echo": answered} | ({"content-encoding": "unknown"} if answer == "refused-coding" else {}),
            stream=httpx.ByteStream(b"" if answer == "no-content" else answered.encode()),
            extensions={"reason_phrase": answered.encode()},
        )
    )
    request = partial(
        http_client.get,
        "https://api.example.com/whole",
        headers={header: sent},
        known_sent_values=KnownSentValues((known,)),
        response_classifier=accept_http_response,
    )
    if answer == "refused-coding":
        with pytest.raises(HTTPResponseBodyRefused):
            request()
    else:
        response = request()
        assert (response.headers["x-echo"], response.reason_phrase) == (kept, kept)
        assert response.text == ("" if answer == "no-content" else kept)
    assert mock_execution.record_call.call_args.kwargs["response_data"].to_dict()["headers"]["x-echo"] == kept


@respx.mock
def test_an_address_field_of_an_ordinary_request_stays_ordinary_text(http_client) -> None:
    respx.get("https://api.example.com/read?sig=an-ordinary-search-word").respond(200, text="found an-ordinary-search-word")
    response = http_client.get("https://api.example.com/read?sig=an-ordinary-search-word", response_classifier=accept_http_response)
    assert response.text == "found an-ordinary-search-word"


@pytest.mark.parametrize("pinned", [False, True], ids=["ordinary", "pinned"])
@pytest.mark.parametrize("replay", [False, True], ids=["live", "replay"])
@pytest.mark.parametrize("outcome", ["usable", "classifier-crash", "classifier-and-telemetry-crash", "malformed"])
@respx.mock(assert_all_called=False)
def test_final_response_is_classified_before_audit(pinned, replay, outcome, mock_execution, mock_telemetry_emit, respx_mock):
    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    url = str(httpx.URL(safe_request.connection_url if pinned else safe_request.original_url))
    payload = {
        "status_code": 200,
        "transport": {"body_b64": "b2s=", "headers": [], "request_url": url, "logical_url": safe_request.original_url},
    }

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

    client: AuditedHTTPClient = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
        call_mode_session=ReplaySession() if replay else None,
    )
    route = respx_mock.get(url).respond(200, content=b"ok")
    seen: list[httpx.Response] = []
    failure = KeyError("classifier invariant")
    telemetry_failure = TypeError("telemetry invariant")
    classifier_crashes = outcome in {"classifier-crash", "classifier-and-telemetry-crash"}
    if outcome == "classifier-and-telemetry-crash":
        mock_telemetry_emit.side_effect = telemetry_failure

    def classify(response: httpx.Response) -> MalformedResponseReason | None:
        assert mock_execution.record_call.call_count == 0
        seen.append(response)
        if classifier_crashes:
            raise failure
        return MalformedResponseReason.INVALID_JSON if outcome == "malformed" else None

    def request() -> httpx.Response:
        if pinned:
            response, _, _ = client.get_ssrf_safe(safe_request, response_classifier=classify)
            return response
        return client.get(safe_request.original_url, response_classifier=classify)

    try:
        if classifier_crashes:
            if replay:
                with pytest.raises(AuditIntegrityError, match="classifier_failed") as caught:
                    request()
                assert caught.value.__cause__ is failure
            else:
                with pytest.raises(KeyError) as caught_live:
                    request()
                assert caught_live.value is failure
            assert failure.__cause__ is (telemetry_failure if outcome == "classifier-and-telemetry-crash" else None)
        elif outcome == "malformed" and replay:
            with pytest.raises(AuditIntegrityError, match="contradictory usable-response classification"):
                request()
            assert mock_execution.record_call.call_count == 0
        else:
            result = request()
            assert result is seen[0]
    finally:
        client.close()

    assert len(seen) == 1
    assert route.call_count == (0 if replay else 1)
    if not (outcome == "malformed" and replay):
        mock_execution.record_call.assert_called_once()
        recorded = mock_execution.record_call.call_args.kwargs
        if outcome == "usable":
            assert recorded["status"] is CallStatus.SUCCESS
            assert recorded["error"] is None
        else:
            assert recorded["status"] is CallStatus.ERROR
            reason = "classifier_failed" if classifier_crashes else "json.invalid"
            error = recorded["error"].to_dict()
            assert error["reason"] == reason
            assert error["status_code"] == 200
            assert error["type"] == ("KeyError" if classifier_crashes else "MalformedResponseError")


@pytest.mark.parametrize("pinned", [False, True], ids=["ordinary", "pinned"])
@respx.mock
def test_secondary_failure_keeps_the_classifier_own_cause(pinned, mock_execution, mock_telemetry_emit):
    safe_request = SSRFSafeRequest(
        "https://api.example.com/raw", "93.184.216.34", "api.example.com", 443, "/raw", "https", "api.example.com"
    )
    respx.get(safe_request.connection_url if pinned else safe_request.original_url).respond(200, content=b"ok")
    root = ValueError("classifier root cause")
    failure = KeyError("classifier invariant")
    mock_telemetry_emit.side_effect = TypeError("telemetry invariant")

    def classify(_response: httpx.Response) -> MalformedResponseReason | None:
        raise failure from root

    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
    )
    try:
        with pytest.raises(KeyError) as caught:
            if pinned:
                client.get_ssrf_safe(safe_request, response_classifier=classify)
            else:
                client.get(safe_request.original_url, response_classifier=classify)
    finally:
        client.close()

    assert caught.value is failure
    assert failure.__cause__ is root
    assert failure.__notes__ == ["secondary failure after the audit write: TypeError"]
    mock_execution.record_call.assert_called_once()


def test_request_methods_require_a_keyword_classifier(http_client, mock_execution):
    request = SSRFSafeRequest("https://api.example.com/", "93.184.216.34", "api.example.com", 443, "/", "https", "api.example.com")
    methods: tuple[tuple[Callable[..., object], tuple[object, ...]], ...] = (
        (http_client.get, (request.original_url,)),
        (http_client.post, (request.original_url,)),
        (http_client.get_ssrf_safe, (request,)),
        (http_client.request_ssrf_safe, ("GET", request)),
    )
    for method, args in methods:
        with pytest.raises(TypeError, match="response_classifier"):
            method(*args)
    assert mock_execution.record_call.call_count == 0


class _CountingByteStream(httpx.SyncByteStream):
    """Streaming fixture that exposes how many chunks the client consumed."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.yielded: list[bytes] = []

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._chunks:
            self.yielded.append(chunk)
            yield chunk


# ============================================================================
# POST Method Tests
# ============================================================================


@respx.mock
def test_post_records_call_to_landscape(http_client, mock_execution):
    """POST should record request/response to Landscape."""
    respx.post("https://api.example.com/v1/process").mock(return_value=httpx.Response(200, json={"result": "success"}))

    response = http_client.post(
        "https://api.example.com/v1/process",
        response_classifier=accept_http_response,
        json={"data": "value"},
    )

    assert response.status_code == 200

    # Verify Landscape recording
    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args[1]

    assert call_args["state_id"] == "test-state-001"
    assert call_args["call_type"] == CallType.HTTP
    assert call_args["status"] == CallStatus.SUCCESS
    assert call_args["request_data"].to_dict()["method"] == "POST"
    assert call_args["request_data"].to_dict()["url"] == "https://api.example.com/v1/process"
    assert call_args["request_data"].to_dict()["json"] == {"data": "value"}
    assert call_args["response_data"].to_dict()["status_code"] == 200
    assert call_args["response_data"].to_dict()["body"] == {"result": "success"}
    assert call_args["latency_ms"] > 0


@respx.mock
def test_http_audit_keeps_exact_replay_transport(http_client, mock_execution):
    """A parsed JSON body and flattened headers cannot rebuild httpx.Response."""
    raw_body = b'{  "result": "success"  }\n'
    respx.get("https://api.example.com/raw").mock(
        return_value=httpx.Response(
            200,
            content=raw_body,
            headers=[("content-type", "application/json"), ("x-item", "one"), ("x-item", "two")],
        )
    )

    http_client.get("https://api.example.com/raw", response_classifier=accept_http_response)

    response_payload = mock_execution.record_call.call_args[1]["response_data"].to_dict()
    assert response_payload["body"] == {"result": "success"}
    assert response_payload["transport"] == {
        "body_b64": base64.b64encode(raw_body).decode("ascii"),
        "headers": [["content-type", "application/json"], ["x-item", "one"], ["x-item", "two"], ["content-length", "26"]],
        "request_url": "https://api.example.com/raw",
    }


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@respx.mock
def test_recorded_credential_replacement_is_the_live_replay_and_verify_answer(mode: RunMode, mock_execution, mock_telemetry_emit) -> None:
    credential = "comparison-key-123456"
    marker = REDACTED_CREDENTIAL_TEXT.encode()
    route = respx.get("https://api.example.com/compare").respond(200, content=credential.encode())
    kwargs = {
        **mock_audit_authority(),
        "execution": mock_execution,
        "state_id": "state",
        "run_id": "run",
        "telemetry_emit": mock_telemetry_emit,
        "known_sent_values": KnownSentValues((credential,)),
    }
    with closing(AuditedHTTPClient(post_effect=CallEffect.CHANGES, **kwargs)) as live_client:
        live = live_client.get(
            "https://api.example.com/compare",
            headers={"Authorization": credential},
            response_classifier=accept_http_response,
        )
    source = mock_execution.record_call.call_args.kwargs
    payload = source["response_data"].to_dict()
    verified: list[dict[str, Any]] = []

    class Session:
        source_run_id = "source-run"

        def __init__(self) -> None:
            self.mode = mode

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

        def admit_verify_call(self, **_kwargs: Any) -> str:
            return "source-call"

        def verify_call(self, **current: Any) -> VerificationDecision:
            verified.append(current)
            return VerificationDecision("call-1", "source-call", True)

    with closing(AuditedHTTPClient(post_effect=CallEffect.CHANGES, **kwargs, call_mode_session=Session())) as current_client:
        current = current_client.get(
            "https://api.example.com/compare",
            headers={"Authorization": credential},
            response_classifier=accept_http_response,
        )
    assert live.content == current.content == marker
    assert route.call_count == (1 if mode is RunMode.REPLAY else 2)
    assert [item["live_response_data"] for item in verified] == ([payload] if mode is RunMode.VERIFY else [])
    assert credential not in repr((payload, mock_execution.record_call.call_args_list, mock_telemetry_emit.call_args_list))


@pytest.mark.parametrize("pinned", [False, True], ids=["ordinary", "pinned"])
@pytest.mark.parametrize("cap", [None, 2])
@pytest.mark.parametrize("status", [200, 422])
@pytest.mark.parametrize(
    ("coding", "chunked"),
    [(None, False), ("identity", False), ("gzip", False), (None, True), ("gzip", True)],
)
def test_decoded_replay_preserves_observable_and_received_headers(
    mock_execution, mock_telemetry_emit, pinned, cap, status, coding, chunked
):
    target = SSRFSafeRequest("https://example.test/data", "93.184.216.34", "example.test", 443, "/data", "https", "example.test")
    wire = gzip.compress(b"ok", mtime=0) if coding == "gzip" else b"ok"
    received = {"content-type": "text/plain"}
    if coding is not None:
        received["content-encoding"] = coding
    received.update({"transfer-encoding": "chunked"} if chunked else {"content-length": str(len(wire))})
    observable = {"content-type": "text/plain"}
    observable.update({"transfer-encoding": "chunked"} if chunked else {"content-length": "2"})

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=received, stream=httpx.ByteStream(wire), request=request)

    def classify(response: httpx.Response) -> MalformedResponseReason | None:
        if dict(response.headers) != observable or response.content != b"ok":
            return MalformedResponseReason.CONTENT_INVALID
        return None

    def dispatch(client: AuditedHTTPClient) -> httpx.Response:
        if pinned:
            return client.get_ssrf_safe(target, response_classifier=classify)[0]
        return client.get(target.original_url, response_classifier=classify)

    kwargs = {
        **mock_audit_authority(),
        "execution": mock_execution,
        "state_id": "test-state-001",
        "run_id": "test-run-001",
        "telemetry_emit": mock_telemetry_emit,
        "max_response_body_bytes": cap,
    }
    with (
        patch(
            "elspeth.plugins.infrastructure.clients.http.deadline_bound_client",
            side_effect=lambda **options: httpx.Client(transport=httpx.MockTransport(respond), **options),
        ),
        closing(AuditedHTTPClient(known_sent_values=NO_KNOWN_SENT_VALUES, post_effect=CallEffect.CHANGES, **kwargs)) as client,
    ):
        live = dispatch(client)
    [source] = mock_execution.record_call.call_args_list
    payload = source.kwargs["response_data"].to_dict()
    assert payload["headers"] == received
    assert dict(live.headers) == observable
    assert source.kwargs["status"] is (CallStatus.SUCCESS if status == 200 else CallStatus.ERROR)
    assert dict(payload["transport"]["headers"]) == observable
    assert base64.b64decode(payload["transport"]["body_b64"]) == b"ok"
    error = None if status == 200 else source.kwargs["error"].to_dict()

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", source.kwargs["status"], payload, error, 1.0)

    with (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")),
        closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES, post_effect=CallEffect.CHANGES, **kwargs, call_mode_session=ReplaySession()
            )
        ) as replay,
    ):
        restored = dispatch(replay)
    assert restored.status_code == live.status_code == status
    assert restored.content == live.content == b"ok"
    assert restored.headers.multi_items() == live.headers.multi_items()
    _, copy = mock_execution.record_call.call_args_list
    assert copy.kwargs["status"] is source.kwargs["status"]
    assert copy.kwargs["response_data"].to_dict() == payload
    assert (None if status == 200 else copy.kwargs["error"].to_dict()) == error


def test_http_audit_accepts_unbound_response_without_replay_transport(http_client, mock_execution, mock_telemetry_emit):
    response_from_mock = httpx.Response(200, json={"result": "success"})
    with patch.object(http_client, "_request_with_optional_body_cap", return_value=response_from_mock):
        response = http_client.post("https://api.example.com/submit", response_classifier=accept_http_response, json={"input": "test"})

    assert response is response_from_mock
    assert mock_execution.record_call.call_count == 1
    recorded = mock_execution.record_call.call_args[1]
    assert recorded["status"] is CallStatus.SUCCESS
    response_payload = recorded["response_data"].to_dict()
    assert response_payload["body"] == {"result": "success"}
    assert "transport" not in response_payload
    assert mock_telemetry_emit.call_count == 1


@respx.mock
def test_http_audit_rejects_replay_transport_with_redacted_header(http_client, mock_execution):
    respx.get("https://api.example.com/login").mock(
        return_value=httpx.Response(200, text="ok", headers={"set-cookie": "session=secret123"})
    )

    http_client.get("https://api.example.com/login", response_classifier=accept_http_response)

    response_payload = mock_execution.record_call.call_args[1]["response_data"].to_dict()
    assert "transport" not in response_payload
    assert "secret123" not in str(response_payload)


@pytest.mark.parametrize("sent", [False, True, 0], ids=["refusal", "contradictory", "wrong-type"])
def test_replay_header_refusal(mock_execution, mock_telemetry_emit, sent):
    error = {"type": "invalid_http_header_value", "message": "Outbound HTTP header value rejected.", "request_sent": False}

    class ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.ERROR, None, {**error, "request_sent": sent}, None)

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("unexpected HTTP")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=ReplaySession(),
        )
        if sent is not False:
            with pytest.raises(AuditIntegrityError, match="header refusal"):
                client.get("https://api.example.com/raw", response_classifier=accept_http_response)
            assert mock_execution.record_call.call_count == 0
            return
        with pytest.raises(InvalidHTTPHeaderValue) as caught:
            client.get("https://api.example.com/raw", response_classifier=accept_http_response)
    assert caught.value.args == (error["message"],)
    assert mock_execution.record_call.call_count == 1
    assert mock_execution.record_call.call_args[1]["error"].to_dict() == error
    assert mock_execution.record_call.call_args[1]["source_call_id"] == "source-call"


def _pinned_request(path: str = "/raw") -> SSRFSafeRequest:
    return SSRFSafeRequest(
        original_url="https://api.example.com" + path,
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path=path,
        scheme="https",
        bare_hostname="api.example.com",
    )


@pytest.mark.parametrize("path", ["get", "post", "pinned", "policy"])
def test_header_refusal_keeps_wait_without_dispatch(path, tmp_path, monkeypatch):
    """Replay restores the refusal and wait. Verify performs a fresh local admission."""
    marker = uuid4().hex
    headers = {"X-Test": marker + "é"}
    timing = CallTiming(latency_ms=12.0, limiter_wait_ms=42.0)
    now = 0.0

    def acquire():
        nonlocal now
        assert mode is not RunMode.REPLAY
        now += 0.25 if mode is RunMode.VERIFY else 0.125

    def unexpected_send(self, request):
        pytest.fail("Rejected request reached the transport")

    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(DeadlineBoundTransport, "handle_request", unexpected_send)
    monkeypatch.setattr(DeadlineHTTPTransport, "handle_request", unexpected_send)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.base.time", SimpleNamespace(perf_counter=lambda: now))
    source = make_provider_run(tmp_path / "payloads", run_id=RunMode.LIVE.value)
    with closing(source.db):
        for mode in (RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY):
            current = source if mode is RunMode.LIVE else make_comparison_run(source, mode, run_id=mode.value)
            token = current.coordination_token
            execution = current.execution
            operation = execution.begin_operation(current.source_node_id, "source_load", coordination_token=token)
            session = None
            if mode is not RunMode.LIVE:
                session = AuditedCallModeSession(
                    current.factory, current_run_id=current.run_id, source_run_id=source.run_id, mode=mode, coordination_token=token
                )
            events = []
            with (
                closing(
                    AuditedHTTPClient(
                        known_sent_values=NO_KNOWN_SENT_VALUES,
                        post_effect=CallEffect.CHANGES,
                        execution=execution,
                        state_id=None,
                        operation_id=operation.operation_id,
                        run_id=mode.value,
                        coordination_token=token,
                        telemetry_emit=events.append,
                        limiter=SimpleNamespace(acquire=acquire),
                        call_mode_session=session,
                        audit_policy=HTTPAuditPolicy.POWER_AUTOMATE_V1 if path == "policy" else HTTPAuditPolicy.GENERIC,
                        max_response_body_bytes=1024 if path == "policy" else None,
                    )
                ) as client,
                pytest.raises(InvalidHTTPHeaderValue) as caught,
            ):
                if path == "get":
                    client.get(_pinned_request().original_url, headers=headers, timing=timing, response_classifier=accept_http_response)
                elif path == "post":
                    client.post(_pinned_request().original_url, headers=headers, timing=timing, response_classifier=accept_http_response)
                else:
                    client.request_ssrf_safe(
                        "GET", _pinned_request(), headers=headers, timing=timing, response_classifier=accept_http_response
                    )

            if session is not None:
                session.assert_complete()
            assert caught.value.__cause__ is caught.value.__context__ is None
            (call,) = execution.get_operation_calls(operation.operation_id)
            (event,) = events
            assert call.status is CallStatus.ERROR and call.response_ref is None and call.error_json
            assert json.loads(call.error_json) == {
                "type": "invalid_http_header_value",
                "message": "Outbound HTTP header value rejected.",
                "request_sent": False,
            }
            store = current.factory.payload_store
            assert store is not None
            assert call.request_ref and marker not in repr((caught.value, vars(caught.value), store.retrieve(call.request_ref), event))
            expected_wait = 250.0 if mode is RunMode.VERIFY else 125.0
            assert timing.limiter_wait_ms == call.limiter_wait_ms == event.limiter_wait_ms == expected_wait
            assert timing.latency_ms is call.latency_ms is event.latency_ms is None
            if mode is RunMode.LIVE:
                source_call_id = call.call_id
                execution.complete_operation(operation.operation_id, "completed", coordination_token=token, duration_ms=expected_wait)
                source.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=token)
                source.factory.run_coordination.release_seat(token=token)
            elif mode is RunMode.REPLAY:
                assert call.source_call_id == source_call_id
            else:
                (decision,) = execution.get_verification_decisions_for_run(mode.value)
                assert decision.is_match and decision.source_call_id == source_call_id


@pytest.mark.parametrize(
    "change", ["none", "status", "response", "extra", "message", "missing", "latency", "usage", "invalid-wait", "llm-type"]
)
def test_ssrf_replay_header_evidence(mock_execution, mock_telemetry_emit, change):
    error = {"type": "invalid_http_header_value", "message": "Outbound HTTP header value rejected.", "request_sent": False}
    if change == "extra":
        error["detail"] = "other"
    if change == "message":
        error["message"] = "other"
    if change == "missing":
        del error["request_sent"]
    if change == "llm-type":
        error["type"] = InvalidHTTPHeaderValue.__name__

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["call_type"] is CallType.HTTP
            status = CallStatus.SUCCESS if change == "status" else CallStatus.ERROR
            return ReplayCallEvidence(
                "source-call",
                status,
                {} if change == "response" else None,
                error,
                0.0 if change == "latency" else None,
                token_usage=TokenUsage(prompt_tokens=0 if change == "usage" else None),
                limiter_wait_ms=-1.0 if change == "invalid-wait" else 125.0,
            )

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("unexpected HTTP")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=ReplaySession(),
        )
        if change != "none":
            with pytest.raises(AuditIntegrityError, match="limiter_wait_ms" if change == "invalid-wait" else "header refusal"):
                client.request_ssrf_safe("GET", _pinned_request(), response_classifier=accept_http_response)
            assert not mock_execution.record_call.call_count
            return
        timing = CallTiming()
        with pytest.raises(InvalidHTTPHeaderValue):
            client.request_ssrf_safe("GET", _pinned_request(), timing=timing, response_classifier=accept_http_response)
    mock_execution.record_call.assert_called_once()
    assert mock_execution.record_call.call_args.kwargs["source_call_id"] == "source-call"
    assert mock_execution.record_call.call_args.kwargs["error"].to_dict() == error
    assert timing.latency_ms is mock_execution.record_call.call_args.kwargs["latency_ms"] is None
    assert timing.limiter_wait_ms == mock_execution.record_call.call_args.kwargs["limiter_wait_ms"] == 125.0


@pytest.mark.parametrize("pinned", [False, True], ids=["ordinary", "pinned"])
@pytest.mark.parametrize("source_error", [False, True], ids=["success", "transport-error"])
def test_replay_admits_live_sensitive_headers(mock_execution, mock_telemetry_emit, monkeypatch, pinned, source_error):
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    marker = uuid4().hex
    request = _pinned_request()
    headers = {"Authorization": "Bearer " + marker + "é"}
    timing = CallTiming()

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["request_data"]["headers"] == ({"Host": request.host_header} if pinned else {})
            if source_error:
                error = {"type": "ConnectTimeout", "message": "connect timeout"}
                return ReplayCallEvidence("source-call", CallStatus.ERROR, None, error, 1.0, limiter_wait_ms=2.0)
            transport = {"body_b64": "", "headers": [], "request_url": request.original_url}
            if pinned:
                transport.update(request_url=str(httpx.URL(request.connection_url)), logical_url=request.original_url)
            payload = {"status_code": 200, "headers": {}, "transport": transport}
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0, limiter_wait_ms=2.0)

    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="replay-run",
        telemetry_emit=mock_telemetry_emit,
        call_mode_session=ReplaySession(),
    )
    with pytest.raises(InvalidHTTPHeaderValue) as caught:
        if pinned:
            client.get_ssrf_safe(request, headers=headers, timing=timing, response_classifier=accept_http_response)
        else:
            client.get(request.original_url, headers=headers, timing=timing, response_classifier=accept_http_response)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert marker not in repr((caught.value, caught.value.args, vars(caught.value)))
    assert not mock_execution.record_call.call_count
    assert timing.latency_ms is timing.limiter_wait_ms is None


@pytest.mark.parametrize(
    ("location", "hostname", "host_header"),
    [
        (b"https://xn--caf-dma.example:8443/end", "xn--caf-dma.example", "xn--caf-dma.example:8443"),
        (b"/relative", "api.example.com", "api.example.com"),
        (b"https://service.example:443/end", "service.example", "service.example"),
        (b"https://[2606:4700:4700::1111]:8443/end", "2606:4700:4700::1111", "[2606:4700:4700::1111]:8443"),
        ("https://café.example:8443/end".encode(), None, None),
    ],
    ids=["idna", "relative", "default-port", "ipv6", "raw"],
)
def test_ssrf_redirect_uses_admitted_headers_and_fresh_client(
    mock_execution, mock_telemetry_emit, monkeypatch, location, hostname, host_header
):
    """Exercise both header guards before the transport returns a synthetic response."""
    from concurrent.futures import Future

    monkeypatch.setenv("no_proxy", "*")
    requests = []
    credential = "redirect-key-123456"

    def respond(self, request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": location, "Set-Cookie": "page=one"})
        if len(requests) == 2:
            return httpx.Response(301, headers={"Location": "/final", "Set-Cookie": "page=two"})
        return httpx.Response(200, content=credential.encode())

    def resolve(name):
        assert name == hostname
        result: Future[list[str]] = Future()
        result.set_result(["93.184.216.34"])
        return result

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr("elspeth.core.security.web._submit_dns_resolution", resolve)
    live = AuditedHTTPClient(
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="state",
        run_id="live",
        telemetry_emit=mock_telemetry_emit,
        known_sent_values=KnownSentValues((credential,)),
    )
    with closing(live):
        if host_header is None:
            with pytest.raises(SSRFBlockedError, match="Location is not ASCII"):
                live.request_ssrf_safe("GET", _pinned_request(), follow_redirects=True, response_classifier=accept_http_response)
            assert len(requests) == 1
            return
        result, _, _ = live.request_ssrf_safe(
            "GET",
            _pinned_request(),
            headers={"Accept": "text/plain", "Authorization": credential, "X-Test": "one  two"},
            follow_redirects=True,
            response_classifier=accept_http_response,
        )
    assert result.status_code == 200 and result.content == REDACTED_CREDENTIAL_TEXT.encode()
    assert credential not in repr((mock_execution.record_call.call_args_list, mock_telemetry_emit.call_args_list))
    primary, first, second = requests
    assert primary.headers["Accept"] == "text/plain" and primary.headers["X-Test"] == "one  two"
    for hop in (first, second):
        assert dict(hop.headers) == {**dict(primary.headers), "host": host_header}
        assert "Cookie" not in hop.headers


def test_http_replay_rejects_legacy_payload_without_constructing_httpx_client(mock_execution, mock_telemetry_emit):
    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="source-call",
                status=CallStatus.SUCCESS,
                response_data={"status_code": 200, "headers": {}, "body_size": 2, "body": "ok"},
                error_data=None,
                latency_ms=1.0,
            )

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )
        with pytest.raises(AuditIntegrityError, match="lacks exact transport"):
            client.get("https://api.example.com/raw", response_classifier=accept_http_response)


@pytest.mark.parametrize(
    ("transport", "message"),
    [
        ({"body_b64": "b2s=", "request_url": "https://api.example.com/raw"}, "required transport fields"),
        ({"body_b64": "b2s=", "headers": "content-type: text/plain", "request_url": "https://api.example.com/raw"}, "ordered headers"),
        ({"body_b64": "b2s=", "headers": [["content-type"]], "request_url": "https://api.example.com/raw"}, "invalid headers"),
        (
            {"body_b64": "b2s=", "headers": [["link", '</caf\u00e9>; rel="next"']], "request_url": "https://api.example.com/raw"},
            "unsafe transport headers",
        ),
        ({"body_b64": "b2s=", "headers": [], "request_url": "https://api.example.com/other"}, "incomplete or divergent transport"),
    ],
)
def test_http_replay_refuses_corrupt_transport_without_client(mock_execution, mock_telemetry_emit, transport, message):
    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence(
                source_call_id="source-call",
                status=CallStatus.SUCCESS,
                response_data={"status_code": 200, "headers": {}, "body_size": 2, "body": "ok", "transport": transport},
                error_data=None,
                latency_ms=1.0,
            )

    with (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")),
        pytest.raises(AuditIntegrityError, match=message),
    ):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )
        client.get("https://api.example.com/raw", response_classifier=accept_http_response)
    assert mock_execution.record_call.call_count == 0
    assert mock_execution.record_call.call_count == 0


def test_http_replay_restores_exact_response_without_network_client(mock_execution, mock_telemetry_emit):
    raw_body = b'{  "result": "success"  }\n'
    payload = {
        "status_code": 200,
        "headers": {"content-type": "application/json"},
        "body_size": len(raw_body),
        "body": {"result": "success"},
        "transport": {
            "body_b64": base64.b64encode(raw_body).decode("ascii"),
            "headers": [["content-type", "application/json"], ["x-item", "one"], ["x-item", "two"]],
            "request_url": "https://api.example.com/raw",
        },
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )

        response = client.get("https://api.example.com/raw", response_classifier=accept_http_response)

    assert response.content == raw_body
    assert response.status_code == 200
    assert response.headers.get_list("x-item") == ["one", "two"]
    assert str(response.request.url) == "https://api.example.com/raw"
    assert mock_execution.record_call.call_args[1]["source_call_id"] == "source-call"


def test_http_replay_accepts_unfollowed_redirect_recorded_as_parent_error(mock_execution, mock_telemetry_emit):
    payload = {
        "status_code": 302,
        "body_size": 0,
        "transport": {"body_b64": "", "headers": [["location", "/next"]], "request_url": "https://api.example.com/raw"},
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            error = HTTPCallError(type="HTTPError", message="HTTP 302", status_code=302)
            return ReplayCallEvidence("source-call", CallStatus.ERROR, payload, error.to_dict(), 1.0)

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )
        response = client.get("https://api.example.com/raw", response_classifier=accept_http_response)

    assert response.status_code == 302
    assert mock_execution.record_call.call_args[1]["status"] is CallStatus.ERROR


@pytest.mark.parametrize(
    ("changes", "matches"),
    [
        pytest.param({}, True, id="matches"),
        pytest.param({"type": "MalformedResponseError"}, False, id="error-type"),
        pytest.param({"status_code": 502}, False, id="status-code"),
        pytest.param({"reason": "json.invalid"}, False, id="malformed-reason"),
        pytest.param({"message": "HTTP 502"}, False, id="message"),
    ],
)
def test_non_2xx_replay_compares_complete_error_evidence(changes, matches, mock_execution, mock_telemetry_emit):
    url = "https://api.example.com/raw"
    payload = {"status_code": 500, "body_size": 0, "transport": {"body_b64": "", "headers": [], "request_url": url}}
    expected = HTTPCallError(type="HTTPError", message="HTTP 500", status_code=500).to_dict()

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.ERROR, payload, {**expected, **changes}, 1.0)

    def classify(_response: httpx.Response) -> None:
        raise AssertionError("a non-2xx response does not invoke the classifier")

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=ReplaySession(),
        )
        if matches:
            assert client.get(url, response_classifier=classify).status_code == 500
            mock_execution.record_call.assert_called_once()
            assert mock_execution.record_call.call_args.kwargs["error"].to_dict() == expected
        else:
            with pytest.raises(AuditIntegrityError, match="contradictory usable-response classification"):
                client.get(url, response_classifier=classify)
            assert mock_execution.record_call.call_count == 0


@pytest.mark.parametrize("cause", ["BadInput", "Other", None], ids=["matches", "changed", "omitted"])
def test_replay_checks_service_cause(cause, mock_execution, mock_telemetry_emit):
    url = "https://api.example.com/raw"
    payload = {"status_code": 200, "body_size": 0, "transport": {"body_b64": "", "headers": [], "request_url": url}}
    error = {"type": "ServiceReportedFailureError", "status_code": 200, "reason": "job.failed", "message": "job.failed"}
    if cause is not None:
        error["cause"] = cause

    class ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.ERROR, payload, error, 1.0)

    def reject(response: httpx.Response) -> None:
        raise ServiceReportedFailureError("failed", reason=ServiceReportedFailureReason.JOB_FAILED, cause="BadInput")

    with closing(
        AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=ReplaySession(),
        )
    ) as client:
        parse = ResponseParse(reject)
        if cause == "BadInput":
            response = client.get(url, response_classifier=parse.classify)
            with pytest.raises(ServiceReportedFailureError):
                parse(response)
            assert mock_execution.record_call.call_args.kwargs["error"].to_dict() == error
        else:
            with pytest.raises(AuditIntegrityError, match="contradictory"):
                client.get(url, response_classifier=parse.classify)
            assert mock_execution.record_call.call_count == 0


@pytest.mark.parametrize(
    ("method", "authority", "retained_authority"),
    [
        ("GET", "api.example.com", "api.example.com"),
        ("POST", "api.example.com:443", "api.example.com:443"),
        ("POST", "api.example.com:443", "api.example.com"),
        ("POST", "api.example.com:443", "api.example.com:8443"),
    ],
)
def test_ssrf_http_replay_uses_archived_pin_without_network_client(
    mock_execution, mock_telemetry_emit, method, authority, retained_authority
):
    payload = {
        "status_code": 200,
        "headers": {"content-type": "text/plain"},
        "body_size": 2,
        "body": "ok",
        "transport": {
            "body_b64": base64.b64encode(b"ok").decode("ascii"),
            "headers": [["content-type", "text/plain"]],
            "request_url": "https://93.184.216.34/raw",
            "logical_url": f"https://{retained_authority}/raw",
        },
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

    safe_request = SSRFSafeRequest(
        original_url=f"https://{authority}/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )
        if retained_authority == "api.example.com:8443":
            with pytest.raises(AuditIntegrityError, match="changed URL"):
                client.request_ssrf_safe(method, safe_request, response_classifier=accept_http_response)
            assert mock_execution.record_call.call_count == 0
            return
        response, final_url, _call = client.request_ssrf_safe(method, safe_request, response_classifier=accept_http_response)

    assert response.content == b"ok"
    assert final_url == f"https://{retained_authority}/raw"
    assert mock_execution.record_call.call_args[1]["source_call_id"] == "source-call"


_GIVEN = "https://api.example.com/a/b?x=1&y=2"


@pytest.mark.parametrize(
    ("recorded", "given"),
    [
        (_GIVEN, _GIVEN),
        (_GIVEN, "HTTPS://api.example.com/a/b?x=1&y=2"),
        (_GIVEN, "https://API.Example.com/a/b?x=1&y=2"),
        (_GIVEN, "https://api.example.com:443/a/b?x=1&y=2"),
        (_GIVEN, "https://api.example.com/a/b?x=1&y=2#part"),
        ("https://xn--bcher-kva.example/", "https://b\u00fccher.example"),
        ("https://api.example.com/%D9%85%E2%80%8C?q=%C3%A9", "https://api.example.com/\u0645\u200c?q=\u00e9"),
    ],
)
def test_two_spellings_of_one_request_are_the_same_address(recorded, given):
    sent = [httpx.Request("GET", address).url for address in (recorded, given)]
    assert len({(url.raw_scheme, url.raw_host, url.port, url.raw_path) for url in sent}) == 1
    assert _is_same_address(recorded, given)
    assert _is_same_address(given.partition("#")[0], recorded)


@pytest.mark.parametrize(
    "other",
    [
        "https://api.example.com/a/c?x=1&y=2",
        "https://api.example.com/A/b?x=1&y=2",
        "https://api.example.com/a/b/?x=1&y=2",
        "https://api.example.com/a%2Fb?x=1&y=2",
        "https://api.example.com/%61/b?x=1&y=2",
        "https://api.example.com/a/b?y=2&x=1",
        "https://api.example.com/a/b?x=1&y=3",
        "https://api.example.com/a/b?x=1&&y=2",
        "https://api.example.com/a/b?x=1;y=2",
        "https://api.example.com/a/b?x=1&y=%32",
        "https://api.example.com/a/b",
        "https://api.example.com:8443/a/b?x=1&y=2",
        "https://api2.example.com/a/b?x=1&y=2",
        "http://api.example.com/a/b?x=1&y=2",
    ],
)
def test_another_request_is_another_address(other):
    assert not _is_same_address(_GIVEN, other)
    assert not _is_same_address(other, _GIVEN)


@pytest.mark.parametrize("recorded", ["https://1.2.3.400/raw", "https://api.example.com/" + "a" * 70_000], ids=["host", "length"])
def test_a_recorded_address_which_no_request_can_have_is_refused(recorded):
    """The live run sent its request, so only a damaged record has such an address."""
    with pytest.raises(AuditIntegrityError, match="Invalid retained request address"):
        _is_same_address(recorded, _GIVEN)


@pytest.mark.parametrize("damaged", ["request_url", "logical_url", "location"])
def test_replay_refuses_a_recorded_address_with_a_hidden_part(mock_execution, mock_telemetry_emit, monkeypatch, damaged):
    """Live keeps no response for such an address, so only a damaged record has one."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-fingerprinting")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    address = "https://api.example.com/raw" if damaged == "location" else "https://api.example.com/raw?token=value-1"
    headers = [["location", "https://user:value-1@api.example.com/"]] if damaged == "location" else []
    recorded = fingerprint_url(address)
    transport = {"body_b64": base64.b64encode(b"ok").decode("ascii"), "headers": headers, "request_url": recorded, "logical_url": recorded}
    payload = {"status_code": 200, "headers": {}, "body_size": 2, "body": "ok", "transport": transport}

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="replay-run",
        telemetry_emit=mock_telemetry_emit,
        call_mode_session=_ReplaySession(),
    )
    safe_request = SSRFSafeRequest(
        original_url=address,
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw?token=value-1",
        scheme="https",
        bare_hostname="api.example.com",
    )
    if damaged != "logical_url":
        with pytest.raises(AuditIntegrityError, match="unsafe transport URL" if damaged == "request_url" else "unsafe transport headers"):
            client.get(address, response_classifier=accept_http_response)
    else:
        with pytest.raises(AuditIntegrityError, match="unsafe logical URL"):
            client.request_ssrf_safe("GET", safe_request, response_classifier=accept_http_response)
    assert mock_execution.record_call.call_count == 0


@pytest.mark.parametrize("archived_auth", [False, True])
@pytest.mark.parametrize("malformed_final", [False, True], ids=["usable-final", "malformed-final"])
def test_ssrf_http_replay_records_redirect_hop_before_parent_without_network(
    mock_execution, mock_telemetry_emit, archived_auth, malformed_final
):
    auth_headers = {"Authorization": "<fingerprint:" + "a" * 64 + ">"} if archived_auth else {}
    hop_response = {
        "status_code": 200,
        "headers": {"content-type": "text/plain"},
        "transport": {
            "body_b64": base64.b64encode(b"ok").decode("ascii"),
            "headers": [["content-type", "text/plain"]],
            "request_url": "https://93.184.216.34/end",
        },
    }
    hop_request = {
        "method": "GET",
        "url": "https://api.example.com/end",
        "headers": {"Host": "api.example.com", **auth_headers},
        "params": None,
        "resolved_ip": "93.184.216.34",
        "hop_number": 1,
        "redirect_from": "https://api.example.com/start",
    }
    top_response = {
        "status_code": 200,
        "headers": {"content-type": "text/plain"},
        "body_size": 2,
        "body": "ok",
        "redirect_count": 1,
        "transport": {
            "body_b64": base64.b64encode(b"ok").decode("ascii"),
            "headers": [["content-type", "text/plain"]],
            "request_url": "https://93.184.216.34/end",
            "logical_url": "https://api.example.com/end",
            "redirect_hops": [{"request": hop_request, "response": hop_response}],
        },
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def archived_call_request(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                source_call_id="top-source-call",
                request_data={
                    "method": "GET",
                    "url": "https://api.example.com/start",
                    "headers": {"Host": "api.example.com", **auth_headers},
                    "params": None,
                    "resolved_ip": "93.184.216.34",
                },
            )

        def replay_call(self, *, call_type: CallType, **_kwargs: Any) -> ReplayCallEvidence:
            if call_type is CallType.HTTP:
                if malformed_final:
                    error = HTTPCallError(
                        type="MalformedResponseError", message="json.invalid", status_code=200, reason=MalformedResponseReason.INVALID_JSON
                    )
                    return ReplayCallEvidence("top-source-call", CallStatus.ERROR, top_response, error.to_dict(), 2.0)
                return ReplayCallEvidence("top-source-call", CallStatus.SUCCESS, top_response, None, 2.0)
            return ReplayCallEvidence("hop-source-call", CallStatus.SUCCESS, hop_response, None, 1.0)

    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/start",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/start",
        scheme="https",
        bare_hostname="api.example.com",
    )
    recorded: list[dict[str, Any]] = []
    classified: list[httpx.Response] = []

    def classify(response: httpx.Response) -> MalformedResponseReason | None:
        classified.append(response)
        return MalformedResponseReason.INVALID_JSON if malformed_final else None

    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
            archived_auth_for_replay=archived_auth,
        )

        def _record(**kwargs: Any) -> Any:
            recorded.append(kwargs)
            return SimpleNamespace(call_id=f"new-call-{len(recorded)}")

        client._record_call = _record
        response, final_url, _call = client.request_ssrf_safe("GET", safe_request, response_classifier=classify, follow_redirects=True)

    assert response.content == b"ok"
    assert len(classified) == 1 and classified[0] is response
    assert final_url == "https://api.example.com/end"
    assert [(item["call_type"], item["call_index"], item["source_call_id"]) for item in recorded] == [
        (CallType.HTTP_REDIRECT, 1, "hop-source-call"),
        (CallType.HTTP, 0, "top-source-call"),
    ]
    assert recorded[0]["status"] is CallStatus.SUCCESS
    assert recorded[1]["status"] is (CallStatus.ERROR if malformed_final else CallStatus.SUCCESS)
    if archived_auth:
        for item in recorded:
            assert item["request_data"].to_dict()["replay_credential_origin"] == {
                "source_run_id": "source-run",
                "source_call_id": item["source_call_id"],
                "identity": "archived_fingerprint",
            }


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("key", [None, ""])
@pytest.mark.parametrize("allow_raw", ["false", "true"])
@respx.mock
def test_ssrf_forced_header_without_key_refuses_before_transport_or_audit_record(
    method, key, allow_raw, mock_execution, mock_telemetry_emit, monkeypatch
):
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", allow_raw)
    route = respx.route(method=method, url="https://93.184.216.34/search").mock(return_value=httpx.Response(200, text="ok"))
    request = SSRFSafeRequest(
        original_url="https://example.com/search",
        resolved_ip="93.184.216.34",
        host_header="example.com",
        port=443,
        path="/search",
        scheme="https",
        bare_hostname="example.com",
    )
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
    )
    try:
        with pytest.raises(FrameworkBugError, match="ELSPETH_FINGERPRINT_KEY") as error:
            client.request_ssrf_safe(
                method,
                request,
                response_classifier=accept_http_response,
                headers={"X-Requested-With": "0000"},
                fingerprinted_header_names=frozenset({"x-requested-with"}),
            )
    finally:
        client.close()
    assert "0000" not in str(error.value)
    assert route.call_count == 0
    assert mock_execution.record_call.call_count == 0
    assert mock_telemetry_emit.call_count == 0


def test_ssrf_http_replay_refuses_archived_cross_origin_bound_header(mock_execution, mock_telemetry_emit, monkeypatch):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-fingerprinting")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    hop_response = {"transport": {"request_url": "https://93.184.216.34/end"}}
    top_response = {
        "redirect_count": 1,
        "transport": {
            "redirect_hops": [
                {
                    "request": {"method": "GET", "url": "https://other.example/end"},
                    "response": hop_response,
                }
            ]
        },
    }

    class _ReplaySession:
        mode = RunMode.REPLAY

        def replay_call(self, *, call_type: CallType, **_kwargs: Any) -> ReplayCallEvidence:
            if call_type is CallType.HTTP:
                return ReplayCallEvidence("top-source-call", CallStatus.SUCCESS, top_response, None, 1.0)
            return ReplayCallEvidence("hop-source-call", CallStatus.SUCCESS, hop_response, None, 1.0)

    safe_request = SSRFSafeRequest(
        original_url="https://source.example/start",
        resolved_ip="93.184.216.34",
        host_header="source.example",
        port=443,
        path="/start",
        scheme="https",
        bare_hostname="source.example",
    )
    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
        )
        with pytest.raises(SSRFBlockedError, match="origin"):
            client.request_ssrf_safe(
                "GET",
                safe_request,
                response_classifier=accept_http_response,
                headers={"X-Requested-With": "public-search"},
                fingerprinted_header_names=frozenset({"x-requested-with"}),
                follow_redirects=True,
            )


@respx.mock
def test_http_verify_submits_live_transport_and_call_identity(mock_execution, mock_telemetry_emit):
    decisions: list[dict[str, Any]] = []

    class _VerifySession:
        mode = RunMode.VERIFY
        source_run_id = "source-run"

        def admit_verify_call(self, **kwargs: Any) -> str:
            decisions.append({"admission": kwargs})
            return "source-call"

        def verify_call(self, **kwargs: Any) -> VerificationDecision:
            decisions.append(kwargs)
            return VerificationDecision("call-1", "source-call", True)

    respx.get("https://api.example.com/raw").mock(
        return_value=httpx.Response(200, content=b"raw\n", headers={"content-type": "text/plain"})
    )
    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", wraps=GuardedClient) as client_factory:
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="verify-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_VerifySession(),
        )
        assert client_factory.call_count == 0
        response = client.get("https://api.example.com/raw", response_classifier=accept_http_response)
        assert client_factory.call_count == 1
        client.close()

    assert response.content == b"raw\n"
    assert len(decisions) == 2
    assert decisions[0]["admission"]["call_type"] is CallType.HTTP
    assert decisions[1]["current_call_id"] == "call-1"
    assert decisions[1]["call_type"] is CallType.HTTP
    assert decisions[1]["live_response_data"]["transport"]["body_b64"] == base64.b64encode(b"raw\n").decode("ascii")


@pytest.mark.parametrize("pinned", [False, True], ids=["ordinary", "pinned"])
@pytest.mark.parametrize("matches", [True, False], ids=["match", "mismatch"])
@respx.mock
def test_classified_http_verify_persists_decision(tmp_path: Path, pinned: bool, matches: bool) -> None:
    request = SSRFSafeRequest("https://api.example.com/raw", "93.184.216.34", "api.example.com", 443, "/raw", "https", "api.example.com")
    route = respx.get(request.connection_url if pinned else request.original_url).respond(200, content=b"ok")
    source = make_provider_run(tmp_path / "payloads")

    def classify(_response: httpx.Response) -> MalformedResponseReason:
        return MalformedResponseReason.INVALID_JSON

    def send(client: AuditedHTTPClient, classifier: Callable[[httpx.Response], MalformedResponseReason | None]) -> httpx.Response:
        if pinned:
            response, _, _ = client.get_ssrf_safe(request, response_classifier=classifier)
            return response
        return client.get(request.original_url, response_classifier=classifier)

    with closing(source.db):
        source_op = source.execution.begin_operation(source.source_node_id, "source_load", coordination_token=source.coordination_token)
        with closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=source.execution,
                state_id=None,
                operation_id=source_op.operation_id,
                run_id=source.run_id,
                coordination_token=source.coordination_token,
                telemetry_emit=lambda _event: None,
            )
        ) as source_client:
            send(source_client, classify if matches else accept_http_response)

        source.execution.complete_operation(
            source_op.operation_id, "completed", coordination_token=source.coordination_token, duration_ms=1.0
        )
        source.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=source.coordination_token)
        source.factory.run_coordination.release_seat(token=source.coordination_token)
        current = make_comparison_run(source, RunMode.VERIFY)
        token = current.coordination_token
        current_op = current.execution.begin_operation(current.source_node_id, "source_load", coordination_token=token)
        session = AuditedCallModeSession(
            current.factory,
            current_run_id=current.run_id,
            source_run_id=source.run_id,
            mode=RunMode.VERIFY,
            coordination_token=token,
        )
        with closing(
            AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                execution=current.execution,
                state_id=None,
                operation_id=current_op.operation_id,
                run_id=current.run_id,
                coordination_token=token,
                telemetry_emit=lambda _event: None,
                call_mode_session=session,
            )
        ) as current_client:
            assert send(current_client, classify).content == b"ok"

        [source_call] = source.execution.get_operation_calls(source_op.operation_id)
        [current_call] = current.execution.get_operation_calls(current_op.operation_id)
        [decision] = current.execution.get_verification_decisions_for_run(current.run_id)
        assert route.call_count == 2
        assert current_call.status is CallStatus.ERROR
        assert (decision.current_call_id, decision.source_call_id) == (current_call.call_id, source_call.call_id)
        assert (decision.current_run_id, decision.source_run_id) == (current.run_id, source.run_id)
        assert decision.is_match is matches
        differences = json.loads(decision.differences_json)
        if matches:
            assert differences == {}
            session.assert_complete()
        else:
            assert differences["status"] == {"source": "success", "current": "error"}
            with pytest.raises(VerificationMismatchError, match="1 mismatches"):
                session.assert_complete()


@respx.mock
def test_http_verify_refuses_unmatched_request_before_network(mock_execution, mock_telemetry_emit):
    route = respx.get("https://api.example.com/raw").mock(return_value=httpx.Response(200, content=b"should not arrive"))

    class _VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_call(self, **_kwargs: Any) -> str:
            raise AuditIntegrityError("No source call matches the intended HTTP request")

    with (
        patch(
            "elspeth.plugins.infrastructure.clients.deadline.GuardedClient",
            side_effect=AssertionError("client constructed before admission"),
        ),
        pytest.raises(AuditIntegrityError, match="No source call"),
    ):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="verify-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_VerifySession(),
        )
        client.get("https://api.example.com/raw", response_classifier=accept_http_response)

    assert route.call_count == 0
    assert mock_execution.record_call.call_count == 0


def test_ssrf_http_verify_refuses_unmatched_request_before_network(mock_execution, mock_telemetry_emit):
    class _VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_call(self, **_kwargs: Any) -> str:
            raise AuditIntegrityError("No source call matches the intended SSRF-safe request")

    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    with (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")),
        pytest.raises(AuditIntegrityError, match="No source call"),
    ):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="verify-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_VerifySession(),
        )
        client.request_ssrf_safe("GET", safe_request, response_classifier=accept_http_response)

    assert mock_execution.record_call.call_count == 0


@respx.mock
def test_ssrf_managed_identity_verify_admits_current_fingerprint_before_dispatch(mock_execution, mock_telemetry_emit, monkeypatch):
    admissions: list[dict[str, Any]] = []
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-managed-identity-verify")
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "false")

    class _VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_http_managed_identity(self, **kwargs: Any) -> str:
            assert route.call_count == 0
            admissions.append(kwargs)
            return "source-call"

        def verify_call(self, **_kwargs: Any) -> VerificationDecision:
            return VerificationDecision("call-1", "source-call", True)

    route = respx.get("https://93.184.216.34/raw").mock(return_value=httpx.Response(200, content=b"current response"))
    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="verify-run",
        telemetry_emit=mock_telemetry_emit,
        call_mode_session=_VerifySession(),
        semantic_managed_identity_verify=True,
    )

    response, _final_url, _call = client.request_ssrf_safe(
        "GET",
        safe_request,
        response_classifier=accept_http_response,
        headers={"Authorization": "Bearer current-token"},
        verify_source_call_id="source-call",
    )

    assert response.content == b"current response"
    assert route.call_count == 1
    assert admissions[0]["source_call_id"] == "source-call"
    current_fingerprint = admissions[0]["request_data"]["headers"]["Authorization"]
    assert current_fingerprint.startswith("<fingerprint:")
    assert "current-token" not in str(admissions)
    assert mock_execution.record_call.call_args[1]["request_data"].to_dict()["headers"]["Authorization"] == current_fingerprint


def test_ssrf_managed_identity_verify_rejects_missing_or_divergent_preflight_before_network(
    mock_execution, mock_telemetry_emit, monkeypatch
):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-managed-identity-verify")
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "false")

    class _VerifySession:
        mode = RunMode.VERIFY

        def admit_verify_http_managed_identity(self, **_kwargs: Any) -> str:
            raise AuditIntegrityError("Current managed identity request differs from source")

    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="verify-run",
        telemetry_emit=mock_telemetry_emit,
        call_mode_session=_VerifySession(),
        semantic_managed_identity_verify=True,
    )

    with (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")),
        pytest.raises(AuditIntegrityError, match="requires a preflight source call"),
    ):
        client.request_ssrf_safe(
            "GET", safe_request, response_classifier=accept_http_response, headers={"Authorization": "Bearer current-token"}
        )

    with (
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")),
        pytest.raises(AuditIntegrityError, match="differs from source"),
    ):
        client.request_ssrf_safe(
            "GET",
            safe_request,
            response_classifier=accept_http_response,
            headers={"Authorization": "Bearer current-token"},
            verify_source_call_id="source-call",
        )

    assert mock_execution.record_call.call_count == 0


def test_ssrf_replay_uses_archived_managed_identity_fingerprint_with_explicit_origin(mock_execution, mock_telemetry_emit):
    source_request = {
        "method": "GET",
        "url": "https://api.example.com/raw",
        "resolved_ip": "93.184.216.34",
        "headers": {"Host": "api.example.com", "Authorization": "<fingerprint:" + "a" * 64 + ">"},
        "params": None,
    }
    payload = {
        "status_code": 200,
        "headers": {"content-type": "text/plain"},
        "body_size": 2,
        "body": "ok",
        "transport": {
            "body_b64": base64.b64encode(b"ok").decode("ascii"),
            "headers": [["content-type", "text/plain"]],
            "request_url": "https://93.184.216.34/raw",
            "logical_url": "https://api.example.com/raw",
        },
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def archived_call_request(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(source_call_id="source-call", request_data=source_request)

        def replay_call(self, **kwargs: Any) -> ReplayCallEvidence:
            assert kwargs["request_data"] == source_request
            return ReplayCallEvidence("source-call", CallStatus.SUCCESS, payload, None, 1.0)

    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
            archived_auth_for_replay=True,
        )
        response, _final_url, _call = client.request_ssrf_safe("GET", safe_request, response_classifier=accept_http_response)

    assert response.content == b"ok"
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["source_call_id"] == "source-call"
    request_record = call_args["request_data"].to_dict()
    assert request_record["headers"]["Authorization"] == "<fingerprint:" + "a" * 64 + ">"
    assert request_record["replay_credential_origin"] == {
        "source_run_id": "source-run",
        "source_call_id": "source-call",
        "identity": "archived_fingerprint",
    }


def test_ssrf_replay_refuses_archived_auth_when_non_auth_fields_differ(mock_execution, mock_telemetry_emit):
    source_request = {
        "method": "GET",
        "url": "https://api.example.com/other",
        "resolved_ip": "93.184.216.34",
        "headers": {"Host": "api.example.com", "Authorization": "<fingerprint:" + "a" * 64 + ">"},
        "params": None,
    }

    class _ReplaySession:
        mode = RunMode.REPLAY
        source_run_id = "source-run"

        def archived_call_request(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(source_call_id="source-call", request_data=source_request)

        def replay_call(self, **_kwargs: Any) -> ReplayCallEvidence:
            raise AssertionError("divergent request must fail before source response lookup")

    safe_request = SSRFSafeRequest(
        original_url="https://api.example.com/raw",
        resolved_ip="93.184.216.34",
        host_header="api.example.com",
        port=443,
        path="/raw",
        scheme="https",
        bare_hostname="api.example.com",
    )
    with patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", side_effect=AssertionError("network client constructed")):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            **mock_audit_authority(),
            execution=mock_execution,
            state_id="test-state-001",
            run_id="replay-run",
            telemetry_emit=mock_telemetry_emit,
            call_mode_session=_ReplaySession(),
            archived_auth_for_replay=True,
        )
        with pytest.raises(AuditIntegrityError, match="differs from archived non-auth fields"):
            client.request_ssrf_safe("GET", safe_request, response_classifier=accept_http_response)
    assert mock_execution.record_call.call_count == 0


@respx.mock
def test_post_handles_json_response(http_client):
    """POST should parse JSON responses correctly."""
    respx.post("https://api.example.com/endpoint").mock(
        return_value=httpx.Response(
            200,
            json={"status": "ok", "data": {"id": 123}},
            headers={"content-type": "application/json"},
        )
    )

    response = http_client.post(
        "https://api.example.com/endpoint",
        response_classifier=accept_http_response,
        json={"input": "test"},
    )

    data = response.json()
    assert data["status"] == "ok"
    assert data["data"]["id"] == 123


@respx.mock
def test_post_handles_text_response(http_client, mock_execution):
    """POST should handle text responses (non-JSON)."""
    respx.post("https://api.example.com/endpoint").mock(
        return_value=httpx.Response(
            200,
            text="Plain text response",
            headers={"content-type": "text/plain"},
        )
    )

    response = http_client.post(
        "https://api.example.com/endpoint",
        response_classifier=accept_http_response,
        json={"input": "test"},
    )

    assert response.text == "Plain text response"

    # Verify body stored as text (not dict)
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["response_data"].to_dict()["body"] == "Plain text response"


@respx.mock
def test_post_handles_binary_response(http_client, mock_execution):
    """POST should base64-encode binary responses."""
    binary_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

    respx.post("https://api.example.com/image").mock(
        return_value=httpx.Response(
            200,
            content=binary_data,
            headers={"content-type": "image/png"},
        )
    )

    response = http_client.post(
        "https://api.example.com/image",
        response_classifier=accept_http_response,
        json={"format": "png"},
    )

    assert response.content == binary_data

    # Verify body stored as base64
    call_args = mock_execution.record_call.call_args[1]
    assert "_binary" in call_args["response_data"].to_dict()["body"]
    decoded = base64.b64decode(call_args["response_data"].to_dict()["body"]["_binary"])
    assert decoded == binary_data


@respx.mock
def test_post_fingerprints_auth_headers(http_client, mock_execution):
    """POST should fingerprint sensitive headers (not store raw secrets)."""
    with patch.dict("os.environ", {"ELSPETH_FINGERPRINT_KEY": "test-key-12345", "ELSPETH_ALLOW_RAW_SECRETS": ""}):
        respx.post("https://api.example.com/secure").mock(return_value=httpx.Response(200, json={}))

        http_client.post(
            "https://api.example.com/secure",
            response_classifier=accept_http_response,
            json={},
            headers={"Authorization": "Bearer secret-token-xyz"},
        )

        # Verify auth header was fingerprinted (not stored raw)
        call_args = mock_execution.record_call.call_args[1]
        auth_header = call_args["request_data"].to_dict()["headers"]["Authorization"]

        assert "secret-token-xyz" not in auth_header
        assert auth_header.startswith("<fingerprint:")
        assert len(auth_header) > 20  # HMAC fingerprint is long


@respx.mock
def test_post_fingerprints_compact_secret_headers(http_client, mock_execution):
    """Compact secret header names (apikey/authkey) should be fingerprinted."""
    with patch.dict("os.environ", {"ELSPETH_FINGERPRINT_KEY": "test-key-12345", "ELSPETH_ALLOW_RAW_SECRETS": ""}):
        respx.post("https://api.example.com/secure").mock(return_value=httpx.Response(200, json={}))

        http_client.post(
            "https://api.example.com/secure",
            response_classifier=accept_http_response,
            json={},
            headers={"apikey": "api-secret", "authkey": "auth-secret"},
        )

        call_args = mock_execution.record_call.call_args[1]
        recorded_headers = call_args["request_data"].to_dict()["headers"]

        assert recorded_headers["apikey"].startswith("<fingerprint:")
        assert recorded_headers["authkey"].startswith("<fingerprint:")
        assert "api-secret" not in recorded_headers["apikey"]
        assert "auth-secret" not in recorded_headers["authkey"]


@respx.mock
def test_post_telemetry_failure_doesnt_corrupt_audit(http_client, mock_execution, mock_telemetry_emit):
    """Telemetry emission failure must not prevent Landscape recording."""
    # Make telemetry callback raise
    mock_telemetry_emit.side_effect = RuntimeError("Telemetry service unavailable")

    respx.post("https://api.example.com/endpoint").mock(return_value=httpx.Response(200, json={"ok": True}))

    # POST should succeed despite telemetry failure
    response = http_client.post("https://api.example.com/endpoint", response_classifier=accept_http_response, json={})

    assert response.status_code == 200

    # Landscape recording must have happened
    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["status"] == CallStatus.SUCCESS


@respx.mock
def test_post_telemetry_emits_token_id_when_configured(mock_execution, mock_telemetry_emit):
    """Telemetry event should include token_id when client has token context."""
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
        token_id="tok-123",
    )

    respx.post("https://api.example.com/token").mock(return_value=httpx.Response(200, json={"ok": True}))
    response = client.post("https://api.example.com/token", response_classifier=accept_http_response, json={"x": 1})

    assert response.status_code == 200
    assert mock_telemetry_emit.call_count == 1
    event = mock_telemetry_emit.call_args[0][0]
    assert event.token_id == "tok-123"


@respx.mock
def test_post_telemetry_token_id_none_when_unset(http_client, mock_telemetry_emit):
    """Telemetry event should allow token_id=None when token is not provided."""
    respx.post("https://api.example.com/no-token").mock(return_value=httpx.Response(200, json={"ok": True}))
    response = http_client.post("https://api.example.com/no-token", response_classifier=accept_http_response, json={"x": 1})

    assert response.status_code == 200
    assert mock_telemetry_emit.call_count == 1
    event = mock_telemetry_emit.call_args[0][0]
    assert event.token_id is None


@respx.mock
def test_post_with_error_response(http_client, mock_execution):
    """POST with 4xx/5xx should record as ERROR status."""
    respx.post("https://api.example.com/fail").mock(return_value=httpx.Response(500, text="Internal Server Error"))

    response = http_client.post("https://api.example.com/fail", response_classifier=accept_http_response, json={})

    assert response.status_code == 500

    # Verify recorded as ERROR
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["status"] == CallStatus.ERROR
    assert call_args["error"].type == "HTTPError"
    assert "500" in call_args["error"].message


@respx.mock
def test_transport_error_without_diagnostic_preserves_the_failure(http_client, mock_execution):
    respx.get("https://api.example.com/empty").mock(side_effect=httpx.ReadError(""))
    with pytest.raises(httpx.ReadError):
        http_client.get("https://api.example.com/empty", response_classifier=accept_http_response)
    [call] = mock_execution.record_call.call_args_list
    assert call.kwargs["status"] is CallStatus.ERROR
    assert call.kwargs["error"].to_dict() == {"type": "ReadError", "message": "ReadError"}


@respx.mock
def test_post_with_network_error(http_client, mock_execution):
    """POST network failure should record error and re-raise."""
    respx.post("https://api.example.com/unreachable").mock(side_effect=httpx.ConnectError("Connection refused"))

    with pytest.raises(httpx.ConnectError, match="Connection refused"):
        http_client.post("https://api.example.com/unreachable", response_classifier=accept_http_response, json={})

    # Verify error recorded to Landscape
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["status"] == CallStatus.ERROR
    assert call_args["error"].type == "ConnectError"


@respx.mock
def test_post_with_base_url(mock_execution, mock_telemetry_emit):
    """POST should properly join base_url with path."""
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state",
        run_id="test-run",
        telemetry_emit=mock_telemetry_emit,
        base_url="https://api.example.com/v2",
    )

    respx.post("https://api.example.com/v2/users").mock(return_value=httpx.Response(201, json={"id": 42}))

    response = client.post("/users", response_classifier=accept_http_response, json={"name": "Alice"})

    assert response.status_code == 201

    # Verify full URL was constructed correctly
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["request_data"].to_dict()["url"] == "https://api.example.com/v2/users"


@respx.mock
def test_post_malformed_json_response(http_client, mock_execution):
    """POST with Content-Type: application/json but invalid body should handle gracefully."""
    # Server claims JSON but sends malformed data
    respx.post("https://api.example.com/broken").mock(
        return_value=httpx.Response(
            200,
            text="Not valid JSON {{{",
            headers={"content-type": "application/json"},
        )
    )

    response = http_client.post("https://api.example.com/broken", response_classifier=accept_http_response, json={})

    # Should not crash
    assert response.status_code == 200

    # Verify audit trail records the parse failure
    call_args = mock_execution.record_call.call_args[1]
    body = call_args["response_data"].to_dict()["body"]

    assert body["_json_parse_failed"] is True
    assert "_error" in body
    assert "_raw_text" in body
    assert "Not valid JSON" in body["_raw_text"]


# ============================================================================
# GET Method Tests
# ============================================================================


@respx.mock
def test_get_records_call_to_landscape(http_client, mock_execution):
    """GET should record request/response to Landscape."""
    respx.get("https://api.example.com/status").mock(return_value=httpx.Response(200, json={"status": "healthy"}))

    response = http_client.get("https://api.example.com/status", response_classifier=accept_http_response)

    assert response.status_code == 200

    # Verify Landscape recording
    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args[1]

    assert call_args["request_data"].to_dict()["method"] == "GET"
    assert call_args["request_data"].to_dict()["url"] == "https://api.example.com/status"
    assert call_args["status"] == CallStatus.SUCCESS


@respx.mock
def test_get_with_params(http_client, mock_execution):
    """GET should include query parameters in request."""
    respx.get("https://api.example.com/search").mock(return_value=httpx.Response(200, json={"results": []}))

    response = http_client.get(
        "https://api.example.com/search",
        response_classifier=accept_http_response,
        params={"q": "test query", "limit": 10},
    )

    assert response.status_code == 200

    # Verify params recorded
    call_args = mock_execution.record_call.call_args[1]
    assert call_args["request_data"].to_dict()["params"] == {"q": "test query", "limit": 10}


@respx.mock
def test_get_telemetry_failure_doesnt_corrupt_audit(http_client, mock_execution, mock_telemetry_emit):
    """Telemetry emission failure must not prevent Landscape recording (GET)."""
    mock_telemetry_emit.side_effect = Exception("Telemetry down")

    respx.get("https://api.example.com/data").mock(return_value=httpx.Response(200, json={}))

    response = http_client.get("https://api.example.com/data", response_classifier=accept_http_response)

    assert response.status_code == 200
    mock_execution.record_call.assert_called_once()


@pytest.mark.parametrize(
    "response_headers",
    [
        {},
        {"content-length": "3"},
        {"transfer-encoding": "chunked"},
    ],
)
@respx.mock
def test_get_body_cap_streams_and_aborts_without_trusting_response_headers(
    response_headers: dict[str, str],
    mock_execution,
    mock_telemetry_emit,
) -> None:
    """Configured body cap aborts during streaming for absent, lying, and chunked lengths."""
    stream = _CountingByteStream([b"abc", b"def", b"must-not-read"])
    headers = {"content-type": "text/plain", **response_headers}
    respx.get("https://api.example.com/huge").mock(return_value=httpx.Response(200, headers=headers, stream=stream))
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state-001",
        run_id="test-run-001",
        telemetry_emit=mock_telemetry_emit,
        timeout=30.0,
        max_response_body_bytes=5,
    )

    with pytest.raises(HTTPResponseBodyRefused) as exc_info:
        client.get("https://api.example.com/huge", response_classifier=accept_http_response)

    assert exc_info.value.reason is ResponseRefusedReason.SIZE_LIMIT
    assert exc_info.value.body_size == 6
    assert exc_info.value.max_body_bytes == 5
    assert stream.yielded == [b"abc", b"def"]
    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args.kwargs
    assert call_args["status"] is CallStatus.ERROR
    assert call_args["error"].type == "ResponseRefusedError"
    assert call_args["error"].to_dict()["reason"] == "response.size_limit"
    response_data = call_args["response_data"].to_dict()
    assert response_data["body_size"] == 6
    assert response_data["body"] == {
        "_truncated": True,
        "_reason": "response.size_limit",
        "_captured_body": False,
        "_observed_body_size": 6,
        "_max_body_bytes": 5,
    }


def test_body_cap_error_audit_sanitizes_url_without_changing_raised_error(
    http_client: AuditedHTTPClient,
    mock_execution: _ExecutionRepositoryFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit errors must not persist URL credentials, fragments, or sensitive query values."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-error-audit")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    raw_url = "https://o'connor:password@api.example.com/huge?token=!!!!&view=summary#access_token=FRAGMENT_SECRET"
    response_payload = HTTPCallResponse(
        status_code=200,
        headers={},
        body_size=6,
        body={"_truncated": True, "_reason": "response.size_limit"},
    )
    failure = HTTPResponseBodyRefused(
        reason=ResponseRefusedReason.SIZE_LIMIT,
        body_size=6,
        max_body_bytes=5,
        response_payload=response_payload,
    )

    def raise_body_cap(*_args: object, **_kwargs: object) -> httpx.Response:
        raise failure

    monkeypatch.setattr(http_client, "_request_with_optional_body_cap", raise_body_cap)

    with pytest.raises(HTTPResponseBodyRefused) as exc_info:
        http_client.get(raw_url, response_classifier=accept_http_response)

    assert exc_info.value is failure
    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args
    assert call_args is not None
    recorded_message = call_args.kwargs["error"].message
    assert recorded_message == str(failure) == "response.size_limit"
    assert "o'connor" not in recorded_message
    assert "password" not in recorded_message
    assert "!!!!" not in recorded_message
    assert "FRAGMENT_SECRET" not in recorded_message


def test_http_error_audit_redacts_url_when_fingerprinting_is_unavailable(
    http_client: AuditedHTTPClient,
    mock_execution: _ExecutionRepositoryFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit sanitization failures redact the URL instead of aborting persistence."""
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

    http_client._record_call(
        call_index=0,
        call_type=CallType.HTTP,
        status=CallStatus.ERROR,
        request_data=HTTPCallRequest(method="GET", url="https://api.example.com/huge", headers={}),
        error=HTTPCallError(
            type="ConnectError",
            message="connection failed for https://api.example.com/huge?token=!!!!",
        ),
    )

    mock_execution.record_call.assert_called_once()
    call_args = mock_execution.record_call.call_args
    assert call_args is not None
    recorded_message = call_args.kwargs["error"].message
    assert recorded_message == "connection failed for <redacted-http-url>"
    assert "token" not in recorded_message
    assert "!!!!" not in recorded_message


@pytest.mark.parametrize(
    "raw_url",
    [
        "https://api.example.com/huge?token=<RAW_SECRET>",
        "https://alice:pass<word>@api.example.com/huge",
    ],
)
def test_http_error_audit_redacts_full_non_whitespace_url_token_on_ambiguous_delimiters(
    raw_url: str,
    http_client: AuditedHTTPClient,
    mock_execution: _ExecutionRepositoryFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Angle brackets inside an attacker URL cannot split off raw credentials."""
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

    http_client._record_call(
        call_index=0,
        call_type=CallType.HTTP,
        status=CallStatus.ERROR,
        request_data=HTTPCallRequest(method="GET", url="https://api.example.com/huge", headers={}),
        error=HTTPCallError(type="ConnectError", message=f"connection failed for {raw_url}"),
    )

    call_args = mock_execution.record_call.call_args
    assert call_args is not None
    persisted = call_args.kwargs["error"].message
    assert persisted.startswith("connection failed for ")
    assert "RAW_SECRET" not in persisted
    assert "alice" not in persisted
    assert "pass<word>" not in persisted


# ============================================================================
# Header Fingerprinting Tests
# ============================================================================


@respx.mock
def test_header_fingerprinting_with_missing_key_raises(http_client, mock_execution, monkeypatch):
    """Missing fingerprint key with sensitive headers raises FrameworkBugError.

    Regression test for elspeth-780f6e39b1: previously this path silently
    dropped the header with only a logger.warning.
    """
    from elspeth.contracts.errors import FrameworkBugError

    # Remove fingerprint key and raw secrets flag without clearing entire env
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

    respx.post("https://api.example.com/secure").mock(return_value=httpx.Response(200, json={}))

    with pytest.raises(FrameworkBugError, match="Sensitive header 'Authorization' cannot be fingerprinted"):
        http_client.post(
            "https://api.example.com/secure",
            response_classifier=accept_http_response,
            json={},
            headers={"Authorization": "Bearer secret"},
        )


@respx.mock
def test_header_fingerprinting_in_dev_mode(http_client, mock_execution, monkeypatch):
    """Dev mode (ELSPETH_ALLOW_RAW_SECRETS=true) should remove sensitive headers."""
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")

    respx.post("https://api.example.com/secure").mock(return_value=httpx.Response(200, json={}))

    http_client.post(
        "https://api.example.com/secure",
        response_classifier=accept_http_response,
        json={},
        headers={"Authorization": "Bearer dev-token", "X-Custom": "value"},
    )

    # Verify sensitive header removed, non-sensitive kept
    call_args = mock_execution.record_call.call_args[1]
    headers = call_args["request_data"].to_dict()["headers"]

    assert "Authorization" not in headers
    assert headers["X-Custom"] == "value"


def test_sensitive_header_detection(http_client):
    """Verify sensitive header detection logic.

    Uses word-boundary matching (dash-delimited segments) to avoid
    false positives from substring matching.
    """
    # Well-known sensitive headers (exact match)
    sensitive_exact = [
        "authorization",
        "Authorization",
        "apikey",
        "authkey",
        "X-API-Key",
        "api-key",
        "X-Auth-Token",
        "proxy-authorization",
        "cookie",
        "Cookie",
        "set-cookie",
        "www-authenticate",
        "proxy-authenticate",
        "x-access-token",
        "x-csrf-token",
        "x-xsrf-token",
        "Ocp-Apim-Subscription-Key",
    ]

    for header in sensitive_exact:
        assert http_client._is_sensitive_header(header), f"{header} should be sensitive (exact)"

    # Sensitive via word-segment matching (dash-delimited)
    sensitive_word = [
        "Custom-Auth-Header",  # segment "auth"
        "Secret-Key",  # segments "secret" and "key"
        "Bearer-Token",  # segment "token"
        "X-Session-Token",  # segment "token"
        "X-Authorization",  # segment "authorization"
        "X-Secret-Value",  # segment "secret"
        "X-Password-Hash",  # segment "password"
        "X-Credential-Id",  # segment "credential"
        "XAuthorization",  # compact x+authorization form
        # Concatenated forms without delimiters (regression: P2 header filtering)
        "X-AuthToken",  # "authtoken" compound word
        "X-AccessToken",  # "accesstoken" compound word
    ]

    for header in sensitive_word:
        assert http_client._is_sensitive_header(header), f"{header} should be sensitive (word)"

    # Non-sensitive headers — must NOT be flagged
    non_sensitive = [
        "Content-Type",
        "User-Agent",
        "Accept",
        "X-Request-ID",
        # Regression: these were false positives with substring matching
        "X-Author",  # "author" ≠ "auth"
        "X-Authored-By",  # "authored" ≠ "auth"
        "X-Monkey-Patch",  # "monkey" ≠ "key"
        "X-Turkey-Id",  # "turkey" ≠ "key"
        "X-Keyboard-Layout",  # "keyboard" ≠ "key"
        "X-Hotkey-Name",  # "hotkey" ≠ "key"
        "X-Secretary-Id",  # "secretary" ≠ "secret"
        "X-Tokenizer-Version",  # "tokenizer" ≠ "token"
    ]

    for header in non_sensitive:
        assert not http_client._is_sensitive_header(header), f"{header} should not be sensitive"


@respx.mock
def test_response_headers_filter_sensitive(http_client, mock_execution):
    """Response headers should have sensitive values filtered."""
    respx.get("https://api.example.com/login").mock(
        return_value=httpx.Response(
            200,
            json={},
            headers={
                "Set-Cookie": "session=secret123; HttpOnly",
                "Content-Type": "application/json",
                "X-Request-ID": "abc-123",
            },
        )
    )

    http_client.get("https://api.example.com/login", response_classifier=accept_http_response)

    # Verify Set-Cookie filtered out
    call_args = mock_execution.record_call.call_args[1]
    headers = call_args["response_data"].to_dict()["headers"]

    assert "set-cookie" not in headers
    assert headers["content-type"] == "application/json"
    assert headers["x-request-id"] == "abc-123"


# ============================================================================
# Rate Limiting Tests
# ============================================================================


@respx.mock
def test_rate_limiting_integration(mock_execution, mock_telemetry_emit):
    """Rate limiter should be invoked before HTTP call."""
    mock_limiter = _LimiterFake()

    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        **mock_audit_authority(),
        execution=mock_execution,
        state_id="test-state",
        run_id="test-run",
        telemetry_emit=mock_telemetry_emit,
        limiter=mock_limiter,
    )

    respx.get("https://api.example.com/endpoint").mock(return_value=httpx.Response(200, json={}))

    client.get("https://api.example.com/endpoint", response_classifier=accept_http_response)

    # Verify rate limiter was called
    mock_limiter.acquire.assert_called_once()


# ============================================================================
# Provider Extraction Tests (Security)
# ============================================================================


def test_extract_provider_strips_credentials(http_client):
    """Provider extraction must not leak credentials from URL."""
    # URL with embedded credentials (userinfo)
    url = "https://user:password@api.example.com/endpoint"

    provider = http_client._extract_provider(url)

    # Should return only hostname (no credentials)
    assert provider == "api.example.com"
    assert "user" not in provider
    assert "password" not in provider


def test_extract_provider_handles_port(http_client):
    """Provider extraction should return hostname without port."""
    url = "https://api.example.com:8443/endpoint"

    provider = http_client._extract_provider(url)

    assert provider == "api.example.com"


def test_extract_provider_unknown_url(http_client):
    """Provider extraction should return 'unknown' for malformed URLs."""
    url = "not-a-valid-url"

    provider = http_client._extract_provider(url)

    assert provider == "unknown"
