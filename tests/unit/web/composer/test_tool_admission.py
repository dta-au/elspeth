"""An operation belongs to a bound model, subject and specific input state."""

import asyncio
from dataclasses import replace

import pytest

from elspeth.contracts.composer_admission import AdmittedOperation
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.audit import (
    BufferingRecorder,
    DispatchAudit,
    PrivateCandidateStatus,
    PrivateCandidateWithoutResult,
    PrivatePlannerCandidate,
    begin_dispatch_or_arg_error,
    finish_arg_error,
    finish_cancelled,
    finish_plugin_crash,
    finish_success,
    rebind_dispatch_arguments,
)
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tool_admission import AdmissionCapture
from tests.helpers.tool_calls import begin_dispatch, execute_discovery_tool_with_context, execute_tool
from tests.unit.web.composer.test_admitted_arguments import _bind
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state


def test_handler_admission_is_private_and_precedes_the_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context()
    state = _empty_state()
    capture = AdmissionCapture.for_call("set_metadata", state, session_scope="session:alpha", plugin_snapshot=context.plugin_snapshot)
    assert capture.operation is None

    def fail_after_admission(*args: object, **kwargs: object) -> None:
        assert capture.operation is not None
        raise RuntimeError("post-admission")

    monkeypatch.setattr(type(state), "with_metadata", fail_after_admission)
    with pytest.raises(RuntimeError, match="post-admission"):
        execute_tool(
            "set_metadata",
            {"patch": {"description": "unpublished draft"}},
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            admission=capture,
        )
    operation = capture.operation
    assert operation is not None
    assert operation.scope.subject_hash == stable_hash({"session_scope": "session:alpha"})
    assert operation.scope.content_hash == composition_content_hash(state)
    assert operation.scope.version == state.version
    assert operation.scope.policy_hash is not None
    assert operation.scope.baseline_hash is None
    assert "unpublished draft" not in operation.canonical
    assert "session:alpha" not in operation.canonical


@pytest.mark.parametrize(
    ("value", "expected"),
    [(2**60, "numbers that JSON can represent exactly"), ("\ud800", "valid UTF-8 text")],
    ids=["integer-beyond-json", "lone-surrogate"],
)
def test_a_value_without_a_canonical_form_is_refused_with_its_own_reason(value: object, expected: str) -> None:
    context = _context()
    state = _empty_state()
    capture = AdmissionCapture.for_call("patch_output_options", state, session_scope="session:a", plugin_snapshot=context.plugin_snapshot)
    with pytest.raises(ToolArgumentError) as refused:
        execute_tool(
            "patch_output_options",
            {"sink_name": "main", "patch": {"limit": value}},
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            admission=capture,
        )
    assert refused.value.expected == expected
    assert capture.refused


def test_meaning_comes_from_the_bound_values_and_their_interpretation_scope() -> None:
    state = _empty_state()
    ctx = _context()
    first = AdmissionCapture.for_call("list_models", state, session_scope="session:a", plugin_snapshot=ctx.plugin_snapshot)
    second = AdmissionCapture.for_call("list_models", state, session_scope="session:a", plugin_snapshot=ctx.plugin_snapshot)
    execute_discovery_tool_with_context("list_models", {}, state, ctx, admission=first)
    execute_discovery_tool_with_context("list_models", {}, state, ctx, admission=second)
    assert first.operation is not None
    assert first.operation == second.operation
    explicit = AdmissionCapture.for_call("list_models", state, session_scope="session:a", plugin_snapshot=ctx.plugin_snapshot)
    execute_discovery_tool_with_context("list_models", {"limit": 50}, state, ctx, admission=explicit)
    assert explicit.operation is not None and explicit.operation != first.operation
    args = _bind("list_models", {}).admitted_arguments
    assert args is not None
    assert first.operation.arguments_hash == stable_hash(args.to_dict())
    other = state.with_metadata({"description": "another state"})
    changed = replace(other, version=state.version)
    for scope, base, snap in (
        ("session:b", state, ctx.plugin_snapshot),
        ("session:a", state, replace(ctx.plugin_snapshot, snapshot_hash="b" * 64)),
        ("session:a", changed, ctx.plugin_snapshot),
        ("session:a", replace(state, version=state.version + 1), ctx.plugin_snapshot),
    ):
        attempt = AdmissionCapture.for_call("list_models", base, session_scope=scope, plugin_snapshot=snap)
        attempt.record(_bind("list_models", {}), base, snap)
        assert attempt.operation is not None
        assert first.operation.digest != attempt.operation.digest


def test_comparison_scope_is_locked_before_the_handler_runs() -> None:
    state = _empty_state()
    attempt = AdmissionCapture.for_call("diff_pipeline", state, session_scope="session:a", plugin_snapshot=None)
    assert attempt.scope.baseline_hash is None
    attempt.bind_comparison(state, "request_start")
    assert attempt.scope.baseline_hash is not None
    attempt.record(_bind("diff_pipeline", {}), state, None)
    with pytest.raises(FrameworkBugError):
        attempt.bind_comparison(state, "last_validated")
    assert attempt.operation is not None
    assert attempt.scope == attempt.operation.scope


def test_precondition_refusal_is_not_an_operation_and_cannot_be_replaced() -> None:
    state = _empty_state()
    attempt = AdmissionCapture.for_call("create_blob", state, session_scope="session:a", plugin_snapshot=None)
    refusal = _bind("create_blob", {})
    attempt.record(refusal, state, None)
    assert attempt.operation is None
    with pytest.raises(FrameworkBugError):
        attempt.record(refusal, state, None)


def test_binding_from_a_different_call_state_or_policy_is_refused() -> None:
    state = _empty_state()
    ctx = _context()
    bound = _bind("list_models", {})
    for wrong, base, snapshot in (
        (_bind("set_metadata", {"patch": {}}), state, ctx.plugin_snapshot),
        (bound, state.with_metadata({"description": "other"}), ctx.plugin_snapshot),
        (bound, state, None),
    ):
        capture = AdmissionCapture.for_call("list_models", state, session_scope="session:a", plugin_snapshot=ctx.plugin_snapshot)
        with pytest.raises(FrameworkBugError):
            capture.record(wrong, base, snapshot)
        assert capture.operation is None


def test_diff_has_separate_baseline_and_preview_has_settings() -> None:
    state = _empty_state()
    first = AdmissionCapture.for_call(
        "diff_pipeline", state, session_scope="session:a", plugin_snapshot=None, baseline=state, baseline_kind="request_start"
    )
    second = AdmissionCapture.for_call(
        "diff_pipeline", state, session_scope="session:a", plugin_snapshot=None, baseline=state, baseline_kind="last_validated"
    )
    assert first.scope.baseline_hash != second.scope.baseline_hash
    assert first.scope.content_hash == second.scope.content_hash
    third = AdmissionCapture.for_call("preview_pipeline", state, session_scope="session:a", plugin_snapshot=None, settings_hash="x")
    fourth = AdmissionCapture.for_call("preview_pipeline", state, session_scope="session:a", plugin_snapshot=None, settings_hash="y")
    assert third.scope.policy_hash != fourth.scope.policy_hash


def test_a_completed_call_cannot_be_recorded_without_its_operation() -> None:
    state = _empty_state()

    def envelope(capture: AdmissionCapture | None) -> DispatchAudit:
        return begin_dispatch("call", "set_metadata", {"patch": {}}, actor="primary", version_before=state.version, admission=capture)

    def attempt() -> AdmissionCapture:
        return AdmissionCapture.for_call("set_metadata", state, session_scope="session:a", plugin_snapshot=None)

    refused = attempt()
    refused.refuse()
    for capture in (None, attempt(), refused):
        with pytest.raises(FrameworkBugError, match="must record the operation"):
            finish_success(envelope(capture), result_payload={"success": True}, version_after=state.version)
    for capture in (None, attempt()):
        with pytest.raises(FrameworkBugError, match="must record the operation"):
            finish_success(envelope(capture), result_payload={"success": False}, version_after=state.version)
    # Only a call refused before its arguments were bound has no operation to record.
    closed = finish_success(envelope(refused), result_payload={"success": False}, version_after=state.version)
    unopened = finish_success(envelope(None), result_payload={"success": False}, version_after=state.version, refused_before_admission=True)
    assert closed.admission is unopened.admission is None


def test_prepared_arguments_open_a_second_attempt_and_keep_the_first_operation() -> None:
    state = _empty_state()
    capture = AdmissionCapture.for_call("set_metadata", state, session_scope="session:a", plugin_snapshot=None)
    with pytest.raises(FrameworkBugError):
        capture.for_prepared_arguments()
    capture.record(_bind("set_metadata", {"patch": {"description": "authored"}}), state, None)
    operation = capture.operation
    prepared = capture.for_prepared_arguments()
    prepared.record(_bind("set_metadata", {"patch": {"description": "prepared"}}), state, None)
    assert operation is not None and capture.operation is operation
    assert prepared.operation is not None and prepared.operation.arguments_hash != operation.arguments_hash
    assert prepared.scope == capture.scope


def test_all_finalizers_retain_first_admission_across_argument_rebinding() -> None:
    state = _empty_state()
    capture = AdmissionCapture.for_call("set_metadata", state, session_scope="session:a", plugin_snapshot=None)
    source = begin_dispatch("call", "set_metadata", {"patch": {}}, actor="primary", version_before=state.version, admission=capture)
    assert source.retry_hash == source.arguments_hash
    assert finish_cancelled(source, exc=asyncio.CancelledError()).admission is None
    capture.record(_bind("set_metadata", {"patch": {}}), state, None)
    audit = rebind_dispatch_arguments(source, CustodySafeArguments.of_call("set_metadata", {"patch": {"description": "prepared"}}))
    assert audit.arguments_hash != source.arguments_hash
    assert capture.operation is not None
    assert audit.retry_hash == capture.operation.digest
    for event in (
        finish_success(audit, result_payload={"success": True}, version_after=state.version),
        finish_success(audit, result_payload={"success": False}, version_after=state.version),
        finish_arg_error(
            audit, error_class="ToolArgumentError", error_category=ToolArgumentErrorCategory.MODEL_VALIDATION, error_message="bad"
        ),
        finish_cancelled(audit, exc=asyncio.CancelledError()),
        finish_plugin_crash(audit, exc=RuntimeError("failure")),
    ):
        assert event.admission is capture.operation
        assert "admission" not in event.to_dict()
        with pytest.raises(ValueError):
            replace(event, tool_name="list_models")
        with pytest.raises(ValueError):
            replace(event, version_before=state.version + 1)


def test_private_candidate_admission_is_linked_to_one_started_attempt() -> None:
    recorder = BufferingRecorder()
    received = PrivatePlannerCandidate("one", "shared", "emit_pipeline_proposal", "{}", "{}", "{}")
    recorder.record_private_candidate(received)
    recorder.record_private_candidate(replace(received, evidence_id="two"))
    capture = AdmissionCapture.for_call(received.tool_name, _empty_state(), session_scope="session:a", plugin_snapshot=None)
    operation = AdmittedOperation(received.tool_name, stable_hash({}), capture.scope)
    with pytest.raises(AuditIntegrityError):
        recorder.admit_private_candidate("one", operation)
    recorder.settle_private_candidate("one", disposition=PrivateCandidateWithoutResult(PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED))
    for wrong_id, wrong_operation in (("missing", operation), ("one", replace(operation, tool_name="list_models"))):
        with pytest.raises(AuditIntegrityError):
            recorder.admit_private_candidate(wrong_id, wrong_operation)
    recorder.admit_private_candidate("one", operation)
    with pytest.raises(AuditIntegrityError):
        recorder.admit_private_candidate("one", operation)
    assert [c.admission for c in recorder.private_candidates] == [operation, None]


def test_planner_dispatch_uses_the_same_admitted_projection() -> None:
    state = _empty_state()
    capture = AdmissionCapture.for_call("list_models", state, session_scope="session:a", plugin_snapshot=None)
    audit, refusal = begin_dispatch_or_arg_error(
        "id",
        "list_models",
        CustodySafeArguments.of_call("list_models", {}),
        actor="primary",
        version_before=state.version,
        admission=capture,
    )
    assert refusal is None
    bound = _bind("list_models", {})
    capture.record(bound, state, None)
    assert capture.admitted_arguments is bound.admitted_arguments
    assert audit.operation is capture.operation
    refused, failure = begin_dispatch_or_arg_error(
        "id",
        "list_models",
        CustodySafeArguments.of_call("list_models", {"invalid": float("nan")}),
        actor="primary",
        version_before=state.version,
        admission=capture,
    )
    assert failure is not None
    assert refused.operation is None
