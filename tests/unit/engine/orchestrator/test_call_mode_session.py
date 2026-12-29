"""The call session refuses incomplete or divergent source evidence."""

from __future__ import annotations

from copy import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from elspeth.contracts.audit import NodeAttempt
from elspeth.contracts.call_data import HTTPCallError, HTTPCallRequest, LLMCallError
from elspeth.contracts.call_mode import SourceRequestNotSentError
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CallStatus, CallType, Determinism, NodeStateStatus, NodeType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, VerificationMismatchError
from elspeth.contracts.row_data import CallDataResult, CallDataState
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession, _verification_response
from tests.fixtures.landscape import make_recorder_with_run, register_test_node

_CURRENT_TOKEN = CoordinationToken(run_id="current", worker_id="worker:current:test", leader_epoch=1)


@pytest.mark.parametrize("answer", [2, 1], ids=["different", "equal"])
def test_verify_call_free_deterministic_result(answer: int) -> None:
    db = LandscapeDB.in_memory()
    try:
        hashes = []
        for run_id, value in (("source", 1), ("current", answer)):
            run = make_recorder_with_run(db=db, run_id=run_id, source_node_id="input")
            node = register_test_node(run.data_flow, run_id, "calculate")
            _, token = run.data_flow.create_row_with_token(
                "input", 0, {"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=run.coordination_token
            )
            member = run.coordination_token.membership
            state = run.execution.begin_node_state(token.token_id, node, 1, {"x": 1}, member_token=member)
            completed = run.execution.complete_node_state(
                state.state_id, NodeStateStatus.COMPLETED, output_data={"answer": value}, duration_ms=1.0, member_token=member
            )
            hashes.append(completed.output_hash)
        assert (hashes[0] == hashes[1]) == (answer == 1)
        session = AuditedCallModeSession(
            run.factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=run.coordination_token
        )
        if answer == 1:
            session.assert_complete()
        else:
            with pytest.raises(VerificationMismatchError, match=r": 1 difference\..*calculate.*row 0"):
                session.assert_complete()
    finally:
        db.close()


def _verify_pair(db: LandscapeDB, *, mode: RunMode = RunMode.VERIFY) -> AuditedCallModeSession:
    from tests.fixtures.landscape import leader_token_for, make_factory

    return AuditedCallModeSession(
        make_factory(db), current_run_id="current", source_run_id="source", mode=mode, coordination_token=leader_token_for(db, "current")
    )


@pytest.mark.parametrize(
    ("case", "differences"),
    [
        ("expand-order", 1),
        ("expand-count", 1),
        ("batch-order", 1),
        ("batch-count", 1),
        ("skipped", 1),
        ("extra", 1),
        ("failed", 1),
        ("retry", 2),
        ("same-retry", 0),
        ("resumed", 0),
        ("resumed-change", 1),
        ("diverted", 1),
        ("replay", 0),
        ("external", 0),
    ],
)
def test_verify_step_evidence(case: str, differences: int) -> None:
    with LandscapeDB.in_memory() as db:
        for run_id in ("source", "current"):
            current = run_id == "current"
            run = make_recorder_with_run(db=db, run_id=run_id, source_node_id="input")
            node_type = NodeType.AGGREGATION if case.startswith("batch") else NodeType.TRANSFORM
            run.data_flow.register_node(
                coordination_token=run.coordination_token,
                plugin_name="probe",
                node_type=node_type,
                plugin_version="1.0",
                config={},
                node_id="probe",
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                determinism=Determinism.EXTERNAL_CALL if case == "external" else Determinism.DETERMINISTIC,
            )
            _, token = run.data_flow.create_row_with_token(
                "input", 0, {"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=run.coordination_token
            )
            if case == ("skipped" if current else "extra"):
                continue
            claim = 0
            if case.startswith("resumed") and not current:
                run.execution.record_completed_node_state(
                    token.token_id, "probe", 1, {}, {"lost": True}, 1.0, coordination_token=run.coordination_token
                )
                claim = 3
            retry = case == "same-retry" or (case == "retry" and not current)
            if retry or (case in ("failed", "diverted") and current):
                member = run.coordination_token.membership
                state = run.execution.begin_node_state(token.token_id, "probe", 1, {}, member_token=member)
                run.execution.complete_node_state(
                    state.state_id,
                    NodeStateStatus.FAILED,
                    duration_ms=1.0,
                    error={"reason": "bad_row"},
                    output_data={"diverted_to": "errors"} if case == "diverted" else None,
                    member_token=member,
                )
                if not retry:
                    continue
            output = [{"item": 1}, {"item": 2}]
            if current:
                if case.endswith("count"):
                    output.pop()
                elif case.endswith("order") or case in ("external", "replay", "resumed-change"):
                    output.reverse()
            run.execution.record_completed_node_state(
                token.token_id,
                "probe",
                1,
                {},
                output,
                1.0,
                coordination_token=run.coordination_token,
                attempt=NodeAttempt(claim + int(retry), claim),
            )
        session = _verify_pair(db, mode=RunMode.REPLAY if case == "replay" else RunMode.VERIFY)
        if differences:
            with pytest.raises(VerificationMismatchError, match=rf": {differences} differences?\..*probe.*row 0"):
                session.assert_complete()
        else:
            session.assert_complete()


def test_verify_reports_first_in_ingest_then_step_order_and_counts_all() -> None:
    with LandscapeDB.in_memory() as db:
        for run_id in ("source", "current"):
            run = make_recorder_with_run(db=db, run_id=run_id, source_node_id="input")
            for node in ("a", "z"):
                register_test_node(run.data_flow, run_id, node)
            for index in (1, 0):
                _, token = run.data_flow.create_row_with_token(
                    "input", index, {}, source_row_index=index, ingest_sequence=index, coordination_token=run.coordination_token
                )
                for step, node in ((2, "a"), (1, "z")):
                    run.execution.record_completed_node_state(
                        token.token_id, node, step, {}, {"answer": run_id}, 1.0, coordination_token=run.coordination_token
                    )
        with pytest.raises(VerificationMismatchError, match=r": 4 differences\. First at step 1 .*z.*row 0"):
            _verify_pair(db).assert_complete()


def _factory() -> tuple[Mock, SimpleNamespace]:
    factory = Mock(spec=RecorderFactory)
    call = SimpleNamespace(
        call_id="source-call",
        state_id="source-state",
        operation_id=None,
        call_type=CallType.HTTP,
        call_index=0,
        status=CallStatus.SUCCESS,
        error_json=None,
        latency_ms=12.0,
        limiter_wait_ms=2500.0,
    )
    factory.query.get_all_calls_for_run.return_value = [call]
    factory.execution.superseded_call_ids.return_value = frozenset()
    factory.execution.get_all_operation_calls_for_run.return_value = []
    factory.execution.find_call_for_current_parent.return_value = call
    factory.execution.get_call_request_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data={"method": "GET", "url": "https://example.org/"}
    )
    factory.execution.get_call_response_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data={"status_code": 200, "transport": {"body_b64": ""}}
    )
    return factory, call


def test_replay_consumes_exact_source_call_and_fails_on_missing_occurrence() -> None:
    factory, _ = _factory()
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(AuditIntegrityError, match="unconsumed"):
        session.assert_complete()

    evidence = session.replay_call(
        call_type=CallType.HTTP,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )
    assert evidence.source_call_id == "source-call"
    assert session.source_call_repeated("source-call")
    assert (evidence.latency_ms, evidence.limiter_wait_ms) == (12.0, 2500.0)
    session.assert_complete()
    with pytest.raises(AuditIntegrityError, match="already consumed"):
        session.replay_call(
            call_type=CallType.HTTP,
            request_data={"method": "GET", "url": "https://example.org/"},
            current_state_id="current-state",
            current_operation_id=None,
            current_call_index=0,
        )
    lookup = factory.execution.find_call_for_current_parent.call_args.kwargs
    assert lookup["source_run_id"] == "source"
    assert lookup["current_state_id"] == "current-state"
    assert lookup["current_call_index"] == 0


def test_replay_source_node_state_reads_call_free_follower() -> None:
    factory, _ = _factory()
    factory.execution.source_state_id_for_current_state.return_value = "source-follower-state"
    source_state = SimpleNamespace(state_id="source-follower-state", success_reason_json='{"metadata":{}}')
    factory.execution.get_node_state.return_value = source_state
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
    )
    assert session.source_node_state(current_state_id="current-follower-state") is source_state
    factory.execution.source_state_id_for_current_state.assert_called_once_with(
        source_run_id="source", current_state_id="current-follower-state"
    )


def test_replay_preserves_canonical_double_in_error_evidence() -> None:
    factory, call = _factory()
    call.status = CallStatus.ERROR
    call.error_json = canonical_json({"kind": "source_error", "value": float(2**60)})
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
    )

    evidence = session.replay_call(
        call_type=CallType.HTTP,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )

    assert evidence.error_data is not None
    assert evidence.error_data["value"] == float(2**60)
    assert type(evidence.error_data["value"]) is float


def test_missing_archived_response_refuses_before_replay() -> None:
    factory, _ = _factory()
    factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.HASH_ONLY, data=None)
    with pytest.raises(AuditIntegrityError, match="complete response archive"):
        AuditedCallModeSession(
            factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
        )
    factory.execution.find_call_for_current_parent.assert_not_called()


def test_verify_persists_mismatch_and_refuses_success() -> None:
    factory, _ = _factory()
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    assert (
        session.admit_verify_call(
            call_type=CallType.HTTP,
            request_data={"method": "GET", "url": "https://example.org/"},
            current_state_id="current-state",
            current_operation_id=None,
            current_call_index=0,
        )
        == "source-call"
    )
    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.SUCCESS,
        live_response_data={"status_code": 503},
        live_error_data=None,
    )
    assert decision.is_match is False
    recorded = factory.execution.record_verification_decision.call_args.kwargs
    assert recorded["current_call_id"] == "current-call"
    assert recorded["source_call_id"] == "source-call"
    assert recorded["is_match"] is False
    with pytest.raises(VerificationMismatchError, match=r": 1 mismatches\.") as exc:
        session.assert_complete()
    message = str(exc.value)
    assert "Fixed response comparison policy" in message
    assert "LLM raw_response.id and raw_response.created" in message
    assert "HTTP/HTTP_REDIRECT Date headers (case-insensitive)" in message
    assert "HTTP POST paths ending /chat/completions with a parsed body.choices array" in message
    assert "body.id, body.created, Content-Length headers, body_size, and transport.body_b64" in message
    assert "All other response fields are compared" in message
    assert "x-request-id, Set-Cookie, cf-ray, rate-limit headers, and system_fingerprint" in message
    assert "Both complete raw responses remain in the audit trail" in message
    session.record_row_mismatch(current_state_id="current-state")
    factory.query.verify_deterministic_results.side_effect = AuditIntegrityError("unavailable step evidence")
    with pytest.raises(AuditIntegrityError) as integrity:
        session.assert_complete(sink_difference="Verify sink output differs from the source run")
    combined = str(integrity.value)
    assert combined.startswith(message)
    assert combined.index("Verify row outcomes differ") < combined.index("Verify sink output differs") < combined.index("unavailable step")


def test_verify_rehashes_canonical_double_in_recorded_error_equal_to_live_error() -> None:
    factory, call = _factory()
    call.status = CallStatus.ERROR
    error = {"kind": "source_error", "value": float(2**60)}
    call.error_json = canonical_json(error)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    session.admit_verify_call(
        call_type=CallType.HTTP,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )

    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.ERROR,
        live_response_data={"status_code": 200, "transport": {"body_b64": ""}},
        live_error_data=dict(error),
    )

    assert decision.differences == {}
    assert decision.is_match is True
    recorded = factory.execution.record_verification_decision.call_args.kwargs
    assert recorded["is_match"] is True
    assert recorded["differences_json"] == "{}"
    session.assert_complete()


@pytest.mark.parametrize("call_type", [CallType.HTTP, CallType.HTTP_REDIRECT])
def test_http_comparison_excludes_only_date_headers(call_type: CallType) -> None:
    headers = {
        "dAtE": "today",
        "Content-Length": "7",
        "x-request-id": "request-id",
        "Set-Cookie": "session-id",
        "cf-ray": "ray-id",
        "x-ratelimit-remaining": "100",
    }
    response = {"headers": headers, "transport": {"headers": list(map(list, headers.items())), "body_b64": "cGF5bG9hZA=="}}
    comparison = _verification_response(call_type, response)
    retained = {name: value for name, value in headers.items() if name != "dAtE"}
    assert comparison == {
        "headers": retained,
        "transport": {"headers": list(map(list, retained.items())), "body_b64": "cGF5bG9hZA=="},
    }
    assert response["headers"]["dAtE"] == "today"
    assert response["transport"]["headers"][0] == ["dAtE", "today"]


@pytest.mark.parametrize("refused", [False, True])
def test_redirect_comparison_applies_date_policy_to_completed_hops_only(refused: bool) -> None:
    def chain(date: str, *, tag: str = "fixed", service: str = "local") -> dict:
        first = {
            "request": {"url": "https://example.org/two"},
            "response": {
                "status_code": 302,
                "headers": {"Date": date, "ETag": tag, "Location": "/three"},
                "transport": {"headers": [["DATE", date], ["ETag", tag], ["Location", "/three"]]},
            },
        }
        last = {"request": {"url": "https://example.org/three"}}
        if refused:
            last["error"] = dict(LimiterWaitExceeded(service, 1.0).to_audit_dict())
        else:
            last["response"] = {"status_code": 200, "headers": {"date": date}}
        return {"status_code": 301, "headers": {"Location": "/two"}, "transport": {"redirect_hops": [first, last]}}

    before = chain("today")
    comparison = _verification_response(CallType.HTTP, before)
    assert comparison == _verification_response(CallType.HTTP, chain("tomorrow"))
    assert comparison != _verification_response(CallType.HTTP, chain("today", tag="updated"))
    if refused:
        assert comparison != _verification_response(CallType.HTTP, chain("today", service="other"))
    assert before == chain("today")


def test_llm_comparison_excludes_only_raw_response_identity() -> None:
    response = {
        "id": "semantic-id",
        "raw_response": {"id": "request-id", "created": 123, "system_fingerprint": "fingerprint", "choices": [{"text": "answer"}]},
    }
    assert _verification_response(CallType.LLM, response) == {
        "id": "semantic-id",
        "raw_response": {"system_fingerprint": "fingerprint", "choices": [{"text": "answer"}]},
    }
    assert response["raw_response"]["id"] == "request-id"


@pytest.mark.parametrize("chat_completion_request", [False, True])
def test_chat_completion_comparison_requires_admitted_request(chat_completion_request: bool) -> None:
    response = {
        "body": {"id": "request-id", "created": 123, "system_fingerprint": "fingerprint", "choices": []},
        "body_size": 100,
        "headers": {"DATE": "today", "Content-Length": "100", "x-request-id": "request-id"},
        "transport": {"headers": [["Date", "today"], ["content-length", "100"]], "body_b64": "e30="},
    }
    comparison = _verification_response(CallType.HTTP, response, chat_completion_request=chat_completion_request)
    if chat_completion_request:
        assert comparison == {
            "body": {"system_fingerprint": "fingerprint", "choices": []},
            "headers": {"x-request-id": "request-id"},
            "transport": {"headers": []},
        }
    else:
        assert comparison == {
            "body": response["body"],
            "body_size": 100,
            "headers": {"Content-Length": "100", "x-request-id": "request-id"},
            "transport": {"headers": [["content-length", "100"]], "body_b64": "e30="},
        }
    assert response["body"]["id"] == "request-id"
    assert response["transport"]["body_b64"] == "e30="


@pytest.mark.parametrize(
    ("call_type", "recorded", "live"),
    [
        (
            CallType.LLM,
            {"content": "answer", "model": "model", "raw_response": {"id": "first", "created": 100, "choices": [{"text": "answer"}]}},
            {"content": "answer", "model": "model", "raw_response": {"id": "second", "created": 200, "choices": [{"text": "answer"}]}},
        ),
        (
            CallType.HTTP,
            {
                "status_code": 200,
                "headers": {"date": "Mon, 01 Jan 2024 00:00:00 GMT", "content-type": "text/plain"},
                "transport": {"body_b64": "b2s=", "headers": [["date", "Mon, 01 Jan 2024 00:00:00 GMT"]]},
            },
            {
                "status_code": 200,
                "headers": {"date": "Tue, 02 Jan 2024 00:00:00 GMT", "content-type": "text/plain"},
                "transport": {"body_b64": "b2s=", "headers": [["date", "Tue, 02 Jan 2024 00:00:00 GMT"]]},
            },
        ),
    ],
)
def test_verify_ignores_response_generated_identity_and_date(call_type: CallType, recorded: dict, live: dict) -> None:
    factory, call = _factory()
    call.call_type = call_type
    factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=recorded)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    session.admit_verify_call(
        call_type=call_type,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )

    decision = session.verify_call(
        call_type=call_type,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.SUCCESS,
        live_response_data=live,
        live_error_data=None,
    )

    assert decision.is_match is True
    session.assert_complete()


def test_verify_keeps_generic_http_json_identity_material() -> None:
    factory, _ = _factory()
    factory.execution.get_call_response_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE,
        data={"status_code": 200, "headers": {"content-type": "application/json"}, "body_size": 14, "body": {"id": "first"}},
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    request = {"method": "GET", "url": "https://example.org/items/1"}
    session.admit_verify_call(
        call_type=CallType.HTTP,
        request_data=request,
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )

    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data=request,
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.SUCCESS,
        live_response_data={"status_code": 200, "headers": {"content-type": "application/json"}, "body_size": 14, "body": {"id": "other"}},
        live_error_data=None,
    )

    assert decision.is_match is False
    with pytest.raises(VerificationMismatchError, match=r": 1 mismatches\."):
        session.assert_complete()


def test_verify_refuses_unmatched_request_before_live_dispatch() -> None:
    factory, _ = _factory()
    factory.execution.find_call_for_current_parent.return_value = None
    factory.execution.list_source_calls_for_current_parent.return_value = []
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(AuditIntegrityError, match="No exact source"):
        session.admit_verify_call(
            call_type=CallType.HTTP,
            request_data={"method": "GET", "url": "https://unrecorded.example/"},
            current_state_id="current-state",
            current_operation_id=None,
            current_call_index=0,
        )
    with pytest.raises(AuditIntegrityError, match="missing or ambiguous"):
        session.preflight_verify_request(
            call_type=CallType.LLM,
            request_data={"model": "unrecorded"},
            current_state_id="current-state",
            current_operation_id=None,
        )
    factory.execution.record_verification_decision.assert_not_called()


def test_managed_identity_verify_accepts_rotating_auth_after_non_auth_preflight() -> None:
    factory, call = _factory()
    archived = {
        "method": "GET",
        "url": "https://example.org/",
        "resolved_ip": "93.184.216.34",
        "headers": {"Host": "example.org", "Authorization": f"<fingerprint:{'0' * 64}>"},
        "params": None,
    }
    current = {
        **archived,
        "headers": {"Host": "example.org", "Authorization": f"<fingerprint:{'1' * 64}>"},
    }
    call.request_hash = "unused-for-semantic-match"
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    partial = {key: value for key, value in current.items() if key != "resolved_ip"}
    partial["headers"] = {"Host": "example.org"}
    evidence = session.preflight_verify_http_managed_identity(
        request_data=partial, current_state_id="current-state", current_operation_id=None
    )
    assert evidence.source_call_id == "source-call"
    assert (
        session.admit_verify_http_managed_identity(
            request_data=current,
            current_state_id="current-state",
            current_operation_id=None,
            current_call_index=0,
            source_call_id=evidence.source_call_id,
        )
        == "source-call"
    )
    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data=current,
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.SUCCESS,
        live_response_data={"status_code": 200, "transport": {"body_b64": ""}},
        live_error_data=None,
    )
    assert decision.is_match is True
    session.assert_complete()
    assert factory.execution.find_call_for_current_parent.call_args.kwargs["request_hash"] is None


def test_managed_identity_preflight_compares_frozen_form_without_auth_value() -> None:
    factory, call = _factory()
    request = HTTPCallRequest(
        method="POST",
        url="https://example.org/search",
        headers={
            "Host": "example.org",
            "Authorization": f"<fingerprint:{'0' * 64}>",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
        form=(("q", "Café"), ("scope", "public")),
    ).to_dict()
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data={**request, "resolved_ip": "93.184.216.34"}
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    partial = {key: value for key, value in request.items() if key != "resolved_ip"}
    partial["headers"] = {"Host": "example.org", "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}

    evidence = session.preflight_verify_http_managed_identity(
        request_data=partial, current_state_id="current-state", current_operation_id=None
    )
    assert evidence.source_call_id == "source-call"


def test_managed_identity_preflight_counts_the_calls_of_a_row_without_the_request() -> None:
    factory, call = _factory()
    archived = {
        "method": "GET",
        "url": "https://example.org/",
        "resolved_ip": "93.184.216.34",
        "headers": {"Host": "example.org", "Authorization": f"<fingerprint:{'0' * 64}>"},
    }
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    other = {"method": "GET", "url": "https://example.org/other", "headers": {"Host": "example.org"}}
    with pytest.raises(SourceRequestNotSentError, match="missing before token acquisition") as unsent:
        session.preflight_verify_http_managed_identity(request_data=other, current_state_id="current-state", current_operation_id=None)
    assert unsent.value.recorded_calls == 1
    assert session.source_call_count(call_type=CallType.HTTP, current_state_id="current-state") == 1
    assert session.source_call_ids(call_type=CallType.HTTP, current_state_id="current-state") == (call.call_id,)
    assert not session.source_call_repeated(call.call_id)


def test_a_row_mismatch_is_reported_at_the_end_of_a_verify_run() -> None:
    factory, _call = _factory()
    factory.query.get_all_calls_for_run.return_value = []
    verify, replay = (
        AuditedCallModeSession(factory, current_run_id="current", source_run_id="source", mode=mode, coordination_token=_CURRENT_TOKEN)
        for mode in (RunMode.VERIFY, RunMode.REPLAY)
    )
    verify.assert_complete()
    for state_id in ("one", "two", "one"):
        verify.record_row_mismatch(current_state_id=state_id)
    with pytest.raises(VerificationMismatchError, match=r": 2 rows, and 0 call results\."):
        verify.assert_complete()
    with pytest.raises(AuditIntegrityError, match="requires verify mode"):
        replay.record_row_mismatch(current_state_id="one")


@pytest.mark.parametrize("error", [VerificationMismatchError, AuditIntegrityError])
def test_step_failure_keeps_known_row_result(error: type[Exception]) -> None:
    factory, _ = _factory()
    factory.query.get_all_calls_for_run.return_value = []
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    session.record_row_mismatch(current_state_id="one")
    factory.query.verify_deterministic_results.side_effect = error("at step 3")
    with pytest.raises(error, match=r"^Verify row outcomes differ.*at step 3"):
        session.assert_complete()
    with pytest.raises(error, match=r"^Verify row outcomes differ.*Verify sink output differs.*at step 3"):
        session.assert_complete(sink_difference="Verify sink output differs from the source run")


def test_a_missing_call_is_reported_before_a_row_mismatch() -> None:
    factory, _call = _factory()
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    session.record_row_mismatch(current_state_id="one")
    with pytest.raises(AuditIntegrityError, match="1 unconsumed source calls"):
        session.assert_complete()


def test_managed_identity_verify_refuses_missing_auth_and_ambiguous_parent() -> None:
    factory, call = _factory()
    archived = {
        "method": "GET",
        "url": "https://example.org/",
        "resolved_ip": "93.184.216.34",
        "headers": {"Host": "example.org"},
        "params": None,
    }
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    partial = {key: value for key, value in archived.items() if key != "resolved_ip"}
    with pytest.raises(AuditIntegrityError, match="fingerprinted Authorization"):
        session.preflight_verify_http_managed_identity(request_data=partial, current_state_id="current-state", current_operation_id=None)

    archived["headers"] = {"Host": "example.org", "Authorization": f"<fingerprint:{'0' * 64}>"}
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    factory.execution.list_source_calls_for_current_parent.return_value = [call, SimpleNamespace(**vars(call))]
    with pytest.raises(AuditIntegrityError, match="ambiguous before token"):
        session.preflight_verify_http_managed_identity(request_data=partial, current_state_id="current-state", current_operation_id=None)


@pytest.mark.parametrize("managed_identity", [False, True])
@pytest.mark.parametrize("archived_ip", [None, "not-an-ip"])
def test_http_verify_refuses_missing_or_invalid_archived_dns_pin_before_egress(managed_identity: bool, archived_ip: str | None) -> None:
    factory, call = _factory()
    archived: dict[str, object] = {
        "method": "GET",
        "url": "https://example.org/",
        "headers": {"Host": "example.org", "Authorization": f"<fingerprint:{'0' * 64}>"},
        "params": None,
    }
    if archived_ip is not None:
        archived["resolved_ip"] = archived_ip
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    request = {key: value for key, value in archived.items() if key != "resolved_ip"}
    if managed_identity:
        request["headers"] = {"Host": "example.org"}
        preflight = session.preflight_verify_http_managed_identity
    else:
        preflight = session.preflight_verify_http_request
    with pytest.raises(AuditIntegrityError, match="archived DNS pin"):
        preflight(request_data=request, current_state_id="current-state", current_operation_id=None)


def test_http_verify_preflight_compares_frozen_form_request_to_current_wire_shape() -> None:
    factory, call = _factory()
    request = HTTPCallRequest(
        method="POST",
        url="https://example.org/search",
        headers={"Host": "example.org", "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        form=(("q", "Café"), ("scope", "public"), ("scope", "active")),
    ).to_dict()
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data={**request, "resolved_ip": "93.184.216.34"}
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )

    evidence = session.preflight_verify_http_request(request_data=request, current_state_id="current-state", current_operation_id=None)
    assert evidence.source_call_id == "source-call"

    changed = {**request, "form": [["q", "Different"], ["scope", "public"], ["scope", "active"]]}
    with pytest.raises(SourceRequestNotSentError, match="missing before DNS") as unsent:
        session.preflight_verify_http_request(request_data=changed, current_state_id="current-state", current_operation_id=None)
    assert unsent.value.recorded_calls == 1


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_missing_address_gives_the_source_row_and_its_mode(mode: RunMode) -> None:
    factory, call = _factory()
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    factory.execution.get_call_request_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data={"url": "https://example.org/other", "resolved_ip": "93.184.216.34"}
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=mode, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(SourceRequestNotSentError, match="Archived DNS pin is missing") as unsent:
        session.replay_ssrf_request(
            original_url="https://example.org/", call_type=CallType.HTTP, current_state_id="current-state", current_operation_id=None
        )
    assert unsent.value.mode is mode
    assert unsent.value.recorded_calls == 1
    assert unsent.value.state is factory.execution.get_node_state.return_value


@pytest.mark.parametrize("defect", ["operation", "ambiguous"])
def test_missing_operation_address_and_two_addresses_stay_corrupt(defect: str) -> None:
    factory, call = _factory()
    calls = [] if defect == "operation" else [call, SimpleNamespace(**{**vars(call), "call_id": "other-call"})]
    factory.execution.list_source_calls_for_current_parent.return_value = calls
    addresses = {"source-call": "93.184.216.34", "other-call": "93.184.216.35"}
    factory.execution.get_call_request_data.side_effect = lambda call_id: CallDataResult(
        state=CallDataState.AVAILABLE, data={"url": "https://example.org/", "resolved_ip": addresses[call_id]}
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(AuditIntegrityError, match="Archived DNS pin is") as corrupt:
        session.replay_ssrf_request(
            original_url="https://example.org/",
            call_type=CallType.HTTP,
            current_state_id=None if defect == "operation" else "current-state",
            current_operation_id="current-operation" if defect == "operation" else None,
        )
    assert type(corrupt.value) is AuditIntegrityError


def _source_load_factory() -> tuple[Mock, SimpleNamespace]:
    factory, call = _factory()
    call.state_id = None
    call.operation_id = "source-operation"
    factory.query.get_all_calls_for_run.return_value = []
    factory.execution.get_all_operation_calls_for_run.return_value = [call]
    factory.execution.get_operation.return_value = SimpleNamespace(operation_type="source_load")
    factory.execution.list_source_calls_for_current_parent.return_value = [call]
    return factory, call


def _repeated_source_reads() -> tuple[Mock, SimpleNamespace, SimpleNamespace, dict[str, object]]:
    factory, first = _source_load_factory()
    # Other operation calls can occupy the intervening indices. Neither the
    # filtered list position nor the order returned by a repository is identity.
    first.call_index = 2
    second = copy(first)
    second.call_id = "source-repeat"
    second.call_index = 5
    request: dict[str, object] = {
        "method": "GET",
        "url": "https://example.org/source/page",
        "headers": {"Authorization": f"<fingerprint:{'0' * 64}>", "Accept": "application/json"},
    }
    factory.execution.get_all_operation_calls_for_run.return_value = [first, second]
    factory.execution.list_source_calls_for_current_parent.return_value = [second, first]
    factory.execution.find_call_for_current_parent.side_effect = lambda **kw: {2: first, 5: second}[kw["current_call_index"]]
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=request)
    return factory, first, second, request


def test_source_load_verifies_identical_requests_in_parent_local_order() -> None:
    factory, first, second, request = _repeated_source_reads()
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    partial = {**request, "headers": {"Accept": "application/json"}}
    for expected in (first, second):
        # Metadata is checked before both credential construction and token acquisition.
        for _ in range(2):
            evidence = session.preflight_verify_operation_http_managed_identity(
                request_data=partial, current_operation_id="current-operation"
            )
            assert evidence.source_call_id == expected.call_id
        session.admit_verify_operation_http_managed_identity(
            request_data=request,
            current_operation_id="current-operation",
            current_call_index=expected.call_index,
            source_call_id=expected.call_id,
        )
        decision = session.verify_call(
            call_type=CallType.HTTP,
            request_data=request,
            current_state_id=None,
            current_operation_id="current-operation",
            current_call_index=expected.call_index,
            current_call_id=f"current-{expected.call_index}",
            live_status=CallStatus.SUCCESS,
            live_response_data={"status_code": 200, "transport": {"body_b64": ""}},
            live_error_data=None,
        )
        assert decision.is_match and decision.source_call_id == expected.call_id
    session.assert_complete()
    with pytest.raises(AuditIntegrityError, match="missing or ambiguous"):
        session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")


@pytest.mark.parametrize("defect", ["parent", "duplicate-index", "duplicate-id", "skip", "changed-header", "missing", "later-auth"])
def test_source_load_preflight_refuses_competing_or_out_of_order_attempts(defect: str) -> None:
    factory, first, second, request = _repeated_source_reads()
    other = {**request, "url": "https://example.org/source/other"}
    if defect == "parent":
        second.operation_id = "other-source-operation"
    elif defect == "duplicate-index":
        second.call_index = first.call_index
    elif defect == "duplicate-id":
        second.call_id = first.call_id
    elif defect == "missing":
        factory.execution.list_source_calls_for_current_parent.return_value = []
    elif defect == "later-auth":
        other["headers"] = {"Accept": "application/json"}
    factory.execution.get_call_request_data.side_effect = lambda call_id: CallDataResult(
        state=CallDataState.AVAILABLE, data=request if call_id == first.call_id else other
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    partial = {**(other if defect == "skip" else request), "headers": {"Accept": "application/json"}}
    if defect == "changed-header":
        partial["headers"] = {"Accept": "application/xml"}
    with pytest.raises(AuditIntegrityError, match="fingerprinted Authorization" if defect == "later-auth" else "missing or ambiguous"):
        session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")
    factory.execution.record_verification_decision.assert_not_called()


def test_source_load_will_not_go_back_before_an_already_verified_attempt() -> None:
    factory, first, second, request = _repeated_source_reads()
    other = {**request, "url": "https://example.org/source/other"}
    factory.execution.get_call_request_data.side_effect = lambda call_id: CallDataResult(
        state=CallDataState.AVAILABLE, data=request if call_id == first.call_id else other
    )
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    session.admit_verify_call(
        call_type=CallType.HTTP, request_data=other, current_state_id=None, current_operation_id="current-operation", current_call_index=5
    )
    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data=other,
        current_state_id=None,
        current_operation_id="current-operation",
        current_call_index=5,
        current_call_id="current-5",
        live_status=CallStatus.SUCCESS,
        live_response_data={"status_code": 200, "transport": {"body_b64": ""}},
        live_error_data=None,
    )
    assert decision.is_match and decision.source_call_id == second.call_id
    with pytest.raises(AuditIntegrityError, match="out of order"):
        session.preflight_verify_operation_http_managed_identity(request_data=request, current_operation_id="current-operation")


def test_source_load_managed_identity_requires_pre_token_admission_and_verdict() -> None:
    factory, _ = _source_load_factory()
    archived = {
        "method": "GET",
        "url": "https://example.org/source/page",
        "headers": {"Authorization": f"<fingerprint:{'0' * 64}>", "Accept": "application/json"},
    }
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(AuditIntegrityError, match="unconsumed"):
        session.assert_complete()
    partial = {**archived, "headers": {"Accept": "application/json"}}
    evidence = session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")
    current = {**archived, "headers": {"Authorization": f"<fingerprint:{'1' * 64}>", "Accept": "application/json"}}
    assert (
        session.admit_verify_operation_http_managed_identity(
            request_data=current,
            current_operation_id="current-operation",
            current_call_index=0,
            source_call_id=evidence.source_call_id,
        )
        == "source-call"
    )
    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data=current,
        current_state_id=None,
        current_operation_id="current-operation",
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.SUCCESS,
        live_response_data={"status_code": 200, "transport": {"body_b64": ""}},
        live_error_data=None,
    )
    assert decision.is_match is True
    session.assert_complete()


def test_source_load_managed_identity_refuses_missing_auth_before_token() -> None:
    factory, _ = _source_load_factory()
    archived = {"method": "GET", "url": "https://example.org/source/page", "headers": {"Accept": "application/json"}}
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    with pytest.raises(AuditIntegrityError, match="fingerprinted Authorization"):
        session.preflight_verify_operation_http_managed_identity(request_data=archived, current_operation_id="current-operation")


@pytest.mark.parametrize("source_refused", [True, False])
@pytest.mark.parametrize("live_refused", [True, False])
def test_source_load_verifies_no_send_separately_from_completed_dispatch(source_refused: bool, live_refused: bool) -> None:
    factory, call = _source_load_factory()
    partial = {"method": "GET", "url": "https://example.org/source/page", "headers": {"Accept": "application/json"}}
    sent = {**partial, "headers": {"Authorization": f"<fingerprint:{'0' * 64}>", "Accept": "application/json"}}
    refusal = LimiterWaitExceeded("source", 2.0)
    factory.execution.get_call_request_data.return_value = CallDataResult(
        state=CallDataState.AVAILABLE, data=partial if source_refused else sent
    )
    if source_refused:
        call.latency_ms = None
        call.error_json = canonical_json(refusal.to_audit_dict())
        call.status = CallStatus.ERROR
        factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.NEVER_STORED, data=None)
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    evidence = session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")
    current = partial if live_refused else sent
    session.admit_verify_operation_http_managed_identity(
        request_data=current,
        current_operation_id="current-operation",
        current_call_index=0,
        source_call_id=evidence.source_call_id,
        refusal=refusal if live_refused else None,
    )
    decision = session.verify_call(
        call_type=CallType.HTTP,
        request_data=current,
        current_state_id=None,
        current_operation_id="current-operation",
        current_call_index=0,
        current_call_id="current-call",
        live_status=CallStatus.ERROR if live_refused else CallStatus.SUCCESS,
        live_response_data=None if live_refused else {"status_code": 200, "transport": {"body_b64": ""}},
        live_error_data=refusal.to_audit_dict() if live_refused else None,
    )
    assert decision.is_match is (source_refused == live_refused)
    if source_refused == live_refused:
        session.assert_complete()
    else:
        with pytest.raises(VerificationMismatchError):
            session.assert_complete()


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("missing", "complete request archive"),
        ("headers", "structured headers"),
        ("authorization", "not a fingerprint"),
        ("dispatch", "fingerprinted Authorization"),
        ("latency", "header refusal evidence"),
        ("error", "header refusal evidence"),
        ("response", "header refusal evidence"),
    ],
)
def test_source_header_refusal_requires_intact_archive(defect: str, reason: str) -> None:
    factory, call = _source_load_factory()
    partial = {"method": "GET", "url": "https://example.org/source/page", "headers": {"Accept": "application/json"}}
    archived = dict(partial)
    if defect == "headers":
        archived["headers"] = None
    if defect == "authorization":
        archived["headers"] = {"Accept": "application/json", "Authorization": "not-fingerprinted"}
    factory.execution.get_call_request_data.return_value = (
        CallDataResult(state=CallDataState.HASH_ONLY, data=None)
        if defect == "missing"
        else CallDataResult(state=CallDataState.AVAILABLE, data=archived)
    )
    call.status = CallStatus.ERROR
    call.latency_ms = 0.0 if defect == "latency" else None
    error = HTTPCallError.invalid_header().to_dict()
    if defect == "error":
        error["request_sent"] = 0
    if defect == "dispatch":
        error = {"type": "ReadTimeout", "message": "response unavailable"}
    call.error_json = canonical_json(error)
    if defect != "response":
        factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.NEVER_STORED, data=None)
    with pytest.raises(AuditIntegrityError, match=reason):
        session = AuditedCallModeSession(
            factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
        )
        session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")
    factory.execution.record_verification_decision.assert_not_called()


@pytest.mark.parametrize("outcome", ["guard", "limiter", "wrong_type", "fields", "response", "status", "error", "request"])
def test_source_header_refusal_checks_each_live_outcome(outcome: str) -> None:
    factory, call = _source_load_factory()
    partial = {"method": "GET", "url": "https://example.org/source/page", "headers": {"Accept": "application/json"}}
    prepared = {**partial, "headers": {"Accept": "application/json", "Authorization": f"<fingerprint:{'0' * 64}>"}}
    factory.execution.get_call_request_data.return_value = CallDataResult(state=CallDataState.AVAILABLE, data=prepared)
    factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.NEVER_STORED, data=None)
    call.status = CallStatus.ERROR
    call.latency_ms = call.limiter_wait_ms = None
    call.error_json = canonical_json(HTTPCallError.invalid_header().to_dict())
    session = AuditedCallModeSession(
        factory, current_run_id="current", source_run_id="source", mode=RunMode.VERIFY, coordination_token=_CURRENT_TOKEN
    )
    source = session.preflight_verify_operation_http_managed_identity(request_data=partial, current_operation_id="current-operation")
    current = prepared if outcome == "guard" else partial
    if outcome == "fields":
        current = {**current, "headers": {"Accept": "application/xml"}}
    refusal: HTTPCallError | LimiterWaitExceeded = HTTPCallError.invalid_header()
    if outcome == "limiter":
        refusal = LimiterWaitExceeded("source", 2.0)
    if outcome == "wrong_type":
        refusal = HTTPCallError.interrupted_before_send()

    def compare() -> bool | None:
        session.admit_verify_operation_http_managed_identity(
            request_data=current,
            current_operation_id="current-operation",
            current_call_index=0,
            source_call_id=source.source_call_id,
            refusal=refusal,
        )
        error = refusal.to_dict() if isinstance(refusal, HTTPCallError) else dict(refusal.to_audit_dict())
        if outcome == "error":
            error["request_sent"] = 0
        return session.verify_call(
            call_type=CallType.HTTP,
            request_data={**current, "method": "POST"} if outcome == "request" else current,
            current_state_id=None,
            current_operation_id="current-operation",
            current_call_index=0,
            current_call_id="current-call",
            live_status=CallStatus.SUCCESS if outcome == "status" else CallStatus.ERROR,
            live_response_data={} if outcome == "response" else None,
            live_error_data=error,
        ).is_match

    if outcome == "guard":
        assert compare() is True
        session.assert_complete()
    elif outcome == "limiter":
        assert compare() is False
        with pytest.raises(VerificationMismatchError):
            session.assert_complete()
    else:
        with pytest.raises(AuditIntegrityError, match=r"refusal|request"):
            compare()
        factory.execution.record_verification_decision.assert_not_called()


@pytest.mark.parametrize("defect", [None, "unmeasured", "latency", "usage", "response", "wrong_shape"])
def test_queued_llm_refusal_has_no_provider_result(defect: str | None) -> None:
    factory, call = _factory()
    call.call_type = CallType.LLM
    call.status = CallStatus.ERROR
    call.latency_ms = 0.0 if defect == "latency" else None
    call.limiter_wait_ms = None if defect == "unmeasured" else 0.0
    call.prompt_tokens = 0 if defect == "usage" else None
    call.completion_tokens = call.cached_prompt_tokens = call.reasoning_tokens = call.returned_model = None
    refusal = LimiterWaitExceeded("provider", 0.1)
    wire = refusal.to_audit_dict() if defect == "wrong_shape" else LLMCallError.from_limiter_refusal(refusal).to_dict()
    call.error_json = canonical_json(wire)
    if defect != "response":
        factory.execution.get_call_response_data.return_value = CallDataResult(state=CallDataState.NEVER_STORED, data=None)

    def session() -> AuditedCallModeSession:
        return AuditedCallModeSession(
            factory, current_run_id="current", source_run_id="source", mode=RunMode.REPLAY, coordination_token=_CURRENT_TOKEN
        )

    if defect is not None:
        with pytest.raises(AuditIntegrityError, match="limiter"):
            session()
        return
    evidence = session().replay_call(
        call_type=CallType.LLM,
        request_data={"method": "GET", "url": "https://example.org/"},
        current_state_id="current-state",
        current_operation_id=None,
        current_call_index=0,
    )
    assert evidence.error_data == wire
    assert evidence.latency_ms is None
    assert evidence.limiter_wait_ms == 0.0
