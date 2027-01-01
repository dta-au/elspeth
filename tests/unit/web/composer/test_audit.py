"""Unit tests for the web composer's BufferingRecorder + audit envelope helper.

Pin the invariants:
- record() / invocations snapshot semantics (mutation after snapshot doesn't affect snapshot)
- the redacted writer produces the public chat invocation envelope
- thread-safe append under concurrent record() calls
- resolve_session is a no-op (Protocol conformance)
"""

from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import pytest

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus
from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus, LLMCallPublicRecord
from elspeth.contracts.composer_planner_audit import (
    ComposerPlannerAttempt,
    ComposerPlannerAttemptLedTo,
    ComposerPlannerAttemptOutcome,
    ComposerPlannerAttemptPhase,
    ComposerPlannerInformationClass,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, canonical_json_loads
from elspeth.contracts.literal_values import literal_values
from elspeth.web.composer.audit import (
    _PRIVATE_CANDIDATE_TERMINAL_STATUSES,
    BufferingRecorder,
    PrivateCandidateDisposition,
    PrivateCandidateStatus,
    PrivateCandidateStatusWithoutResult,
    PrivateCandidateStatusWithResult,
    PrivateCandidateWithoutResult,
    PrivateCandidateWithResult,
    PrivatePlannerCandidate,
    dispatch_with_audit,
    interleave_planner_audit_records,
    llm_call_audit_envelope,
    planner_attempt_audit_envelope,
    planner_attempt_audit_summary,
)
from elspeth.web.composer.audit_storage import RecordedObject, redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.pipeline_commit import _bind_executor_content_hash
from tests.helpers.proposal_admission import admitted
from tests.helpers.tool_calls import begin_dispatch


def _make_invocation(seq: int) -> ComposerToolInvocation:
    payload = {"seq": seq}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    h = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    t = datetime(2026, 5, 4, 12, 0, seq % 60, tzinfo=UTC)
    return ComposerToolInvocation(
        tool_call_id=f"tc-{seq}",
        tool_name="upsert_node",
        arguments_canonical=canon,
        arguments_hash=h,
        result_canonical=canon,
        result_hash=h,
        status=ComposerToolStatus.SUCCESS,
        error_class=None,
        error_message=None,
        version_before=seq,
        version_after=seq + 1,
        started_at=t,
        finished_at=t,
        latency_ms=1,
        actor="test",
    )


def test_dispatch_binding_rehashes_large_canonical_double() -> None:
    value = float(2**60)
    payload = canonical_json({"threshold": value})
    invocation = replace(_make_invocation(1), result_canonical=payload, result_hash=hashlib.sha256(payload.encode()).hexdigest())

    bound = _bind_executor_content_hash(invocation, executor_content_hash="f" * 64)

    assert bound.result_canonical is not None
    decoded = canonical_json_loads(bound.result_canonical)
    assert decoded["threshold"] == value
    assert hashlib.sha256(bound.result_canonical.encode()).hexdigest() == bound.result_hash
    assert decoded["pipeline_content_hash"] == "f" * 64
    assert decoded["pipeline_content_hash_schema"] == "composer.pipeline-dispatch-result.v1"


def _make_planner_attempt(ordinal: int, planner_call_ordinal: int) -> ComposerPlannerAttempt:
    return ComposerPlannerAttempt(
        ordinal=ordinal,
        planner_call_ordinal=planner_call_ordinal,
        phase=ComposerPlannerAttemptPhase.DISCOVERY,
        outcome=ComposerPlannerAttemptOutcome.DISCOVERY_EXECUTED,
        planner_code=None,
        selected_tools=("get_plugin_schema",),
        requested_information=(ComposerPlannerInformationClass.PLUGIN_SCHEMA,),
        new_information=(ComposerPlannerInformationClass.PLUGIN_SCHEMA,),
        rejection_codes=(),
        candidate_shape_hash=None,
        repeated_fingerprint=False,
        led_to=ComposerPlannerAttemptLedTo.CONTINUE,
    )


def _make_planner_llm_call(
    planner_call_ordinal: int,
    *,
    status: ComposerLLMCallStatus = ComposerLLMCallStatus.SUCCESS,
) -> ComposerLLMCall:
    t = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
    failed = status is not ComposerLLMCallStatus.SUCCESS
    return ComposerLLMCall(
        model_requested="test/planner",
        model_returned=None if failed else "test/planner-v1",
        status=status,
        prompt_tokens=None if failed else 13,
        completion_tokens=None if failed else 8,
        total_tokens=None if failed else 21,
        latency_ms=42,
        provider_request_id=None,
        messages_hash="m" * 64,
        tools_spec_hash="t" * 64,
        declared_tool_names=("emit_pipeline_proposal",),
        started_at=t,
        finished_at=t,
        error_class="APIError" if failed else None,
        error_message="APIError" if failed else None,
        temperature=0.0,
        seed=42,
        max_completion_tokens_requested=800,
        planner_policy_hash="a" * 64,
        planner_call_ordinal=planner_call_ordinal,
    )


def test_record_appends_in_order() -> None:
    rec = BufferingRecorder()
    for i in range(5):
        rec.record(_make_invocation(i))
    invs = rec.invocations
    assert len(invs) == 5
    assert [inv.tool_call_id for inv in invs] == [f"tc-{i}" for i in range(5)]


def test_invocations_returns_immutable_snapshot() -> None:
    """A snapshot taken via .invocations should not reflect later mutations."""
    rec = BufferingRecorder()
    rec.record(_make_invocation(0))
    snapshot = rec.invocations
    rec.record(_make_invocation(1))
    rec.record(_make_invocation(2))
    # Original snapshot unchanged.
    assert len(snapshot) == 1
    assert snapshot[0].tool_call_id == "tc-0"
    # New snapshot reflects later state.
    assert len(rec.invocations) == 3


def test_concurrent_records_all_landed() -> None:
    """Thread-safe append: 100 concurrent records land all 100 entries."""
    rec = BufferingRecorder()
    threads = [threading.Thread(target=rec.record, args=(_make_invocation(i),)) for i in range(100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(rec.invocations) == 100


def test_planner_attempts_are_buffered_as_immutable_ordered_snapshots() -> None:
    recorder = BufferingRecorder()
    recorder.record_planner_attempt(_make_planner_attempt(1, 2))
    snapshot = recorder.planner_attempts
    recorder.record_planner_attempt(_make_planner_attempt(2, 4))

    assert [attempt.planner_call_ordinal for attempt in snapshot] == [2]
    assert [attempt.planner_call_ordinal for attempt in recorder.planner_attempts] == [2, 4]


@pytest.mark.parametrize("status", list(PrivateCandidateStatus))
def test_private_candidate_constructor_without_result_matches_status(status: PrivateCandidateStatus) -> None:
    if status in {
        PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED,
        PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,
        PrivateCandidateStatus.ACCEPTED,
    }:
        assert PrivateCandidateWithoutResult(status).status is status
    else:
        with pytest.raises(AuditIntegrityError):
            PrivateCandidateWithoutResult(status)


@pytest.mark.parametrize("status", list(PrivateCandidateStatus))
def test_private_candidate_constructor_with_result_matches_status(status: PrivateCandidateStatus) -> None:
    if status in {PrivateCandidateStatus.REJECTED, PrivateCandidateStatus.ARG_ERROR}:
        disposition = PrivateCandidateWithResult(status, '{"success":false}')
        assert disposition.status is status
        assert disposition.result_canonical == '{"success":false}'
    else:
        with pytest.raises(AuditIntegrityError):
            PrivateCandidateWithResult(status, '{"success":false}')


class _ForeignCandidateStatus(StrEnum):
    ACCEPTED = PrivateCandidateStatus.ACCEPTED.value
    REJECTED = PrivateCandidateStatus.REJECTED.value


@pytest.mark.parametrize("status", [PrivateCandidateStatus.ACCEPTED.value, _ForeignCandidateStatus.ACCEPTED])
def test_private_candidate_without_result_rejects_equal_non_nominal_status(status: str) -> None:
    with pytest.raises(AuditIntegrityError):
        PrivateCandidateWithoutResult(status)


@pytest.mark.parametrize("status", [PrivateCandidateStatus.REJECTED.value, _ForeignCandidateStatus.REJECTED])
def test_private_candidate_with_result_rejects_equal_non_nominal_status(status: str) -> None:
    with pytest.raises(AuditIntegrityError):
        PrivateCandidateWithResult(status, "{}")


class _StringSubclass(str):
    pass


@pytest.mark.parametrize("result", [None, 0, _StringSubclass("{}")])
def test_private_candidate_with_result_requires_exact_string(result: object) -> None:
    with pytest.raises(AuditIntegrityError):
        PrivateCandidateWithResult(PrivateCandidateStatus.REJECTED, result)


def test_private_candidate_lifecycle_classifies_every_status() -> None:
    assert {status: status in _PRIVATE_CANDIDATE_TERMINAL_STATUSES for status in PrivateCandidateStatus} == {
        PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED: False,
        PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED: False,
        PrivateCandidateStatus.ACCEPTED: True,
        PrivateCandidateStatus.REJECTED: True,
        PrivateCandidateStatus.ARG_ERROR: True,
    }


def test_private_candidate_result_statuses_are_disjoint_and_exhaustive() -> None:
    without_result = set(literal_values(PrivateCandidateStatusWithoutResult))
    with_result = set(literal_values(PrivateCandidateStatusWithResult))
    assert without_result.isdisjoint(with_result)
    assert without_result | with_result == {status.value for status in PrivateCandidateStatus}


def test_private_candidate_settlement_replaces_by_identity_under_the_recorder_lock() -> None:
    recorder = BufferingRecorder()
    replaced_indices: list[int] = []

    class LockCheckedCandidates(list[PrivatePlannerCandidate]):
        def __setitem__(self, index: int, candidate: PrivatePlannerCandidate, /) -> None:
            # Lock.locked() is not an ownership check. Only the settling
            # thread can hold this recorder's lock when a replacement runs.
            assert recorder._lock.locked(), "private candidate replacement must hold the recorder lock"
            super().__setitem__(index, candidate)
            replaced_indices.append(index)

    recorder._private_candidates = LockCheckedCandidates()
    arguments = '{"pipeline":{}}'
    first = PrivatePlannerCandidate("evidence-1", "shared-call", "emit_pipeline_proposal", arguments, arguments, arguments)
    second = PrivatePlannerCandidate("evidence-2", "shared-call", "emit_pipeline_proposal", arguments, arguments, arguments)
    recorder.record_private_candidate(first)
    recorder.record_private_candidate(second)
    snapshot = recorder.private_candidates
    assert snapshot == (first, second)
    assert all(type(item.status) is str and item.status == "received_not_dispatched" and item.result_canonical is None for item in snapshot)

    with pytest.raises(AuditIntegrityError, match="planner private candidate identity repeats"):
        recorder.record_private_candidate(replace(first, tool_call_id="another-call"))
    accepted = PrivateCandidateWithoutResult(PrivateCandidateStatus.ACCEPTED)
    with pytest.raises(AuditIntegrityError, match="planner private candidate identity is absent"):
        recorder.settle_private_candidate("shared-call", disposition=accepted)
    assert recorder.private_candidates == snapshot

    result = '{"success":false}'
    rejected = PrivateCandidateWithResult(PrivateCandidateStatus.REJECTED, result)
    started = PrivateCandidateWithoutResult(PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED)
    recorder.settle_private_candidate(first.evidence_id, disposition=started)
    recorder.settle_private_candidate(second.evidence_id, disposition=started)
    # Still exercise worker-thread settlement, but keep the caller out of
    # the recorder and use one worker so no peer can mask an unlocked write.
    with ThreadPoolExecutor(max_workers=1) as pool:
        second_update = pool.submit(recorder.settle_private_candidate, second.evidence_id, disposition=accepted)
        first_update = pool.submit(recorder.settle_private_candidate, first.evidence_id, disposition=rejected)
        first_update.result()
        second_update.result()

    assert replaced_indices == [0, 1, 1, 0]
    assert snapshot == (first, second)
    settled = recorder.private_candidates
    assert settled == (replace(first, disposition=rejected), replace(second, disposition=accepted))
    assert all(type(item.status) is str for item in settled)
    assert [(item.status, item.result_canonical) for item in settled] == [("rejected", result), ("accepted", None)]

    assert settled[0].result_canonical == result


@pytest.mark.parametrize(
    ("path", "refused"),
    [
        pytest.param((), PrivateCandidateStatus.ACCEPTED, id="received-to-terminal"),
        pytest.param((), PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED, id="received-to-received"),
        pytest.param(
            (PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,), PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED, id="started-twice"
        ),
        pytest.param(
            (PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,), PrivateCandidateStatus.RECEIVED_NOT_DISPATCHED, id="started-to-received"
        ),
        pytest.param(
            (PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED, PrivateCandidateStatus.REJECTED),
            PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,
            id="rejected-to-started",
        ),
        pytest.param(
            (PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED, PrivateCandidateStatus.ACCEPTED),
            PrivateCandidateStatus.REJECTED,
            id="accepted-to-rejected",
        ),
        pytest.param(
            (PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED, PrivateCandidateStatus.ARG_ERROR),
            PrivateCandidateStatus.ARG_ERROR,
            id="arg-error-twice",
        ),
    ],
)
def test_private_candidate_settlement_only_moves_forward(path: tuple[PrivateCandidateStatus, ...], refused: PrivateCandidateStatus) -> None:
    """A candidate is received, then started, then settled once; a terminal record is never rewritten."""

    def disposition(status: PrivateCandidateStatus) -> PrivateCandidateDisposition:
        if status in (PrivateCandidateStatus.REJECTED, PrivateCandidateStatus.ARG_ERROR):
            return PrivateCandidateWithResult(status, '{"success":false}')
        return PrivateCandidateWithoutResult(status)

    recorder = BufferingRecorder()
    arguments = '{"pipeline":{}}'
    recorder.record_private_candidate(
        PrivatePlannerCandidate("evidence-1", "call", "emit_pipeline_proposal", arguments, arguments, arguments)
    )
    for status in path:
        recorder.settle_private_candidate("evidence-1", disposition=disposition(status))
    before = recorder.private_candidates

    with pytest.raises(AuditIntegrityError, match=r"must move received -> started -> terminal"):
        recorder.settle_private_candidate("evidence-1", disposition=disposition(refused))
    assert recorder.private_candidates == before


def test_planner_attempt_envelope_and_summary_are_value_free() -> None:
    attempt = _make_planner_attempt(1, 2)

    envelope = planner_attempt_audit_envelope(attempt)
    summary = json.loads(planner_attempt_audit_summary(attempt))

    assert envelope == {"_kind": "planner_attempt_audit", "attempt": attempt.to_dict()}
    assert summary == {
        "_kind": "planner_attempt_audit",
        "ordinal": 1,
        "planner_call_ordinal": 2,
        "phase": "discovery",
        "outcome": "discovery_executed",
        "planner_code": None,
        "led_to": "continue",
    }
    serialized = json.dumps(envelope)
    assert "argument" not in serialized
    assert "content" not in serialized


def test_planner_rows_interleave_logical_attempt_after_matching_physical_call() -> None:
    failed_call = _make_planner_llm_call(1, status=ComposerLLMCallStatus.API_ERROR)
    response_call = _make_planner_llm_call(2)
    attempt = _make_planner_attempt(1, 2)

    records = interleave_planner_audit_records((failed_call, response_call), (attempt,))

    assert records == (failed_call, response_call, attempt)


def test_planner_rows_reject_a_semantic_response_without_exactly_one_attempt() -> None:
    response_call = _make_planner_llm_call(1)

    with pytest.raises(AuditIntegrityError, match="semantic response has no planner attempt"):
        interleave_planner_audit_records((response_call,), ())


def test_planner_rows_require_strictly_increasing_physical_call_ordinals() -> None:
    later_call = _make_planner_llm_call(3)
    earlier_call = _make_planner_llm_call(2)

    with pytest.raises(AuditIntegrityError, match="physical ordinals must be strictly increasing"):
        interleave_planner_audit_records(
            (later_call, earlier_call),
            (_make_planner_attempt(1, 3), _make_planner_attempt(2, 2)),
        )


def test_planner_rows_require_response_order_to_match_attempt_order() -> None:
    first_response = _make_planner_llm_call(2)
    second_response = _make_planner_llm_call(5)

    with pytest.raises(AuditIntegrityError, match="response order must match semantic attempt order"):
        interleave_planner_audit_records(
            (first_response, second_response),
            (_make_planner_attempt(1, 5), _make_planner_attempt(2, 2)),
        )


def test_planner_rows_allow_gaps_between_strictly_increasing_physical_ordinals() -> None:
    first_response = _make_planner_llm_call(2)
    second_response = _make_planner_llm_call(5)

    assert interleave_planner_audit_records(
        (first_response, second_response),
        (_make_planner_attempt(1, 2), _make_planner_attempt(2, 5)),
    ) == (
        first_response,
        _make_planner_attempt(1, 2),
        second_response,
        _make_planner_attempt(2, 5),
    )


def test_resolve_session_is_no_op() -> None:
    """The web recorder's session_id is known up front; resolve is no-op."""
    rec = BufferingRecorder()
    # Should not raise; returns None.
    result = rec.resolve_session("abc123def456")
    assert result is None
    # No record was created by resolve.
    assert rec.invocations == ()


def test_audit_envelope_kind_discriminator() -> None:
    """Every audit envelope must carry the _kind: 'audit' discriminator."""
    inv = admitted(replace(_make_invocation(1), tool_name="unregistered_test_tool"))
    _, env = redacted_tool_invocation_content_and_envelope(inv)
    assert env["_kind"] == "audit"
    assert "invocation" in env
    inv_payload = env["invocation"]
    assert isinstance(inv_payload, dict)
    assert inv_payload["tool_call_id"] == "tc-1"
    assert inv_payload["status"] == "success"
    assert "authority_arguments_canonical" not in inv_payload
    assert "authority_arguments_hash" not in inv_payload


def test_audit_envelope_invocation_is_json_serializable() -> None:
    """The envelope must round-trip through json.dumps without raising."""
    inv = admitted(replace(_make_invocation(1), tool_name="unregistered_test_tool"))
    _, env = redacted_tool_invocation_content_and_envelope(inv)
    serialized = json.dumps(env)
    round_tripped = json.loads(serialized)
    assert round_tripped["_kind"] == "audit"
    assert round_tripped["invocation"]["tool_call_id"] == "tc-1"


def test_llm_call_audit_envelope_omits_provider_reasoning_artifacts() -> None:
    t = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
    call = ComposerLLMCall(
        model_requested="openrouter/openai/gpt-5.5",
        model_returned="openai/gpt-5.5-2026-05-01",
        status=ComposerLLMCallStatus.SUCCESS,
        prompt_tokens=13,
        completion_tokens=8,
        total_tokens=21,
        latency_ms=42,
        provider_request_id="chatcmpl-reasoning",
        messages_hash="m" * 64,
        tools_spec_hash="t" * 64,
        declared_tool_names=("set_source", "splice_transform"),
        started_at=t,
        finished_at=t,
        error_class=None,
        error_message=None,
        temperature=0.0,
        seed=42,
        reasoning_tokens=5,
        reasoning_content="hidden prompt and row details",
        reasoning_details=[{"type": "reasoning.text", "text": "hidden chain detail"}],
        thinking_blocks=[{"type": "thinking", "thinking": "hidden provider thought"}],
        provider_cost=0.0037,
        provider_cost_source="response_usage.cost",
        max_completion_tokens_requested=800,
        planner_policy_hash="a" * 64,
        planner_call_ordinal=2,
    )

    env = llm_call_audit_envelope(call)

    assert env["_kind"] == "llm_call_audit"
    payload = env["call"]
    assert isinstance(payload, dict)
    assert payload["provider_request_id"] == "chatcmpl-reasoning"
    assert payload["declared_tool_names"] == ["set_source", "splice_transform"]
    assert payload["reasoning_tokens"] == 5
    assert payload["provider_cost"] == 0.0037
    assert payload["max_completion_tokens_requested"] == 800
    assert payload["planner_policy_hash"] == "a" * 64
    assert payload["planner_call_ordinal"] == 2
    assert "reasoning_content" not in payload
    assert "reasoning_details" not in payload
    assert "thinking_blocks" not in payload
    assert "hidden" not in json.dumps(env)
    # Every other recorded field is stored, unchanged, in the order the record type names.
    recorded = call.to_dict()
    withheld = {"reasoning_content", "reasoning_details", "thinking_blocks"}
    assert set(LLMCallPublicRecord.__annotations__) == set(recorded) - withheld
    # As text, so that 0, 0.0 and false are three different values.
    assert json.dumps(payload) == json.dumps({name: recorded[name] for name in LLMCallPublicRecord.__annotations__})


def test_a_recorded_object_is_made_from_its_text_only() -> None:
    make: Any = RecordedObject
    for arguments in (({"success": True},), (object(), {"success": True}), ()):
        with pytest.raises((AuditIntegrityError, TypeError)):
            make(*arguments)
    assert RecordedObject.decode('{"success":true}').to_wire() == {"success": True}


@pytest.mark.asyncio
async def test_dispatch_with_audit_records_plugin_crash_when_success_payload_extraction_fails() -> None:
    """A bad successful result shape must not bypass the audit recorder."""

    @dataclass(frozen=True, slots=True)
    class _UpdatedState:
        version: int

    class _BadResult:
        updated_state = _UpdatedState(version=2)

        def to_dict(self) -> list[str]:
            return ["not", "a", "mapping"]

    async def _dispatch() -> _BadResult:
        return _BadResult()

    recorder = BufferingRecorder()
    audit = begin_dispatch(
        "tc-bad-result",
        "set_metadata",
        {"patch": {"name": "bad-result"}},
        version_before=1,
        actor="assistant",
    )

    with pytest.raises(TypeError, match=r"result.to_dict\(\) returned list"):
        await dispatch_with_audit(
            recorder=recorder,
            audit=audit,
            do_dispatch=_dispatch,
            version_after_provider=lambda result: result.updated_state.version,
            arg_error_payload_factory=lambda _exc: {"error": "unused"},
        )

    invocations = recorder.invocations
    assert len(invocations) == 1
    inv = invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_call_id == "tc-bad-result"
    assert inv.error_class == "TypeError"
    assert inv.error_message == "TypeError"
    assert inv.version_before == 1
    assert inv.version_after is None


_PAIR_CORPUS = (
    {"b": 1, "a": [1.5, "x", None, True]},
    {"when": datetime(2026, 5, 4, 12, 0, tzinfo=UTC), "nested": ({"k": (1, 2)},)},
    ["scalar", 0, -0.0, 10**15],
    "plain text",
    {"sources": {"s": {"plugin": "csv", "options": {}}}, "nodes": [], "edges": [], "outputs": []},
)


@pytest.mark.parametrize("value", _PAIR_CORPUS)
def test_canonical_json_and_hash_is_exactly_the_separate_pair(value: object) -> None:
    from elspeth.core.canonical import canonical_json, stable_hash
    from elspeth.web.composer.authority_hashing import canonical_json_and_hash

    assert canonical_json_and_hash(value) == (canonical_json(value), stable_hash(value))


def test_canonical_json_and_hash_refuses_what_the_separate_pair_refuses() -> None:
    from elspeth.core.canonical import canonical_json
    from elspeth.web.composer.authority_hashing import canonical_json_and_hash

    for bad in ({"x": float("nan")}, {"x": object()}):
        with pytest.raises((ValueError, TypeError)) as separate:
            canonical_json(bad)
        with pytest.raises(type(separate.value)):
            canonical_json_and_hash(bad)


def test_dispatch_envelopes_carry_the_same_canonical_text_and_hashes_as_before() -> None:
    """Byte identity with the pre-fix-14 separate ``canonical_json`` / ``stable_hash`` calls."""
    from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
    from elspeth.core.canonical import canonical_json, stable_hash
    from elspeth.web.composer.audit import begin_dispatch_or_arg_error, finish_arg_error, finish_success, rebind_dispatch_arguments
    from elspeth.web.composer.authority_hashing import composer_authority_canonical_json, composer_authority_hash
    from elspeth.web.composer.call_arguments import CustodySafeArguments

    arguments = _PAIR_CORPUS[-1]
    audit = begin_dispatch("tc", "set_pipeline", arguments, version_before=1, actor="t")
    assert (audit.arguments_canonical, audit.arguments_hash) == (canonical_json(arguments), stable_hash(arguments))
    assert (audit.authority_arguments_canonical, audit.authority_arguments_hash) == (
        composer_authority_canonical_json(arguments),
        composer_authority_hash(arguments),
    )
    raw = begin_dispatch("tc", "set_pipeline", "{not json", version_before=1, actor="t")
    sentinel = {"_unparseable_arguments": "{not json", "_truncated": False}
    assert (raw.arguments_canonical, raw.arguments_hash) == (canonical_json(sentinel), stable_hash(sentinel))
    rebound = rebind_dispatch_arguments(audit, CustodySafeArguments.of_call("set_pipeline", _PAIR_CORPUS[0]))
    assert (rebound.arguments_canonical, rebound.arguments_hash) == (canonical_json(_PAIR_CORPUS[0]), stable_hash(_PAIR_CORPUS[0]))
    assert rebound.authority_arguments_hash == composer_authority_hash(_PAIR_CORPUS[0])
    failed, exc = begin_dispatch_or_arg_error(
        "tc", "upsert_node", CustodySafeArguments.of_call("upsert_node", {"x": float("nan")}), version_before=1, actor="t"
    )
    assert exc is not None
    assert failed.arguments_hash == hashlib.sha256(failed.arguments_canonical.encode("utf-8")).hexdigest()

    success = finish_success(audit, result_payload={"success": True, "n": [1, 2]}, version_after=2)
    assert (success.result_canonical, success.result_hash) == (
        canonical_json({"success": True, "n": [1, 2]}),
        stable_hash({"success": True, "n": [1, 2]}),
    )
    category = next(iter(ToolArgumentErrorCategory))
    with_payload = finish_arg_error(audit, error_class="E", error_category=category, error_message="m", error_payload={"e": 1})
    assert (with_payload.result_canonical, with_payload.result_hash) == (canonical_json({"e": 1}), stable_hash({"e": 1}))
    without = finish_arg_error(audit, error_class="E", error_category=category, error_message="m")
    assert (without.result_canonical, without.result_hash) == (None, None)
