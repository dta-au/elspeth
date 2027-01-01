"""Reviewed consumer obligations for the bounded exception-field inventory.

Each message pair changes one constructor input. Structured cases exercise
the declared serializer, not a claim that every caller invokes it. Richer
operator, audit and retry obligations use actual production consumers.
"""

import asyncio
import json
import os
from collections.abc import Mapping
from contextlib import redirect_stderr
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from elspeth.composer_mcp import session
from elspeth.contracts import errors
from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.checkpoint import RESUME_NOTICE, ResumeRefusalCause
from elspeth.contracts.coordination import RegisteredWorker
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.field_spelling import HeaderSpelling
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.core.checkpoint import recovery
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.required_work import (
    ComposerFailureReceipt,
    OwnedCompletionWitness,
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkSource,
    make_required_work_key,
    reduce_composer_failures,
    required_failure_leaves,
)
from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error
from tests.fixtures.abandon_refusal_diagnostics import assert_abandon_refusal_cause_reaches_cli
from tests.fixtures.exception_diagnostic_consumers import (
    exercise_audit_failed_turn,
    exercise_capacity_status_code,
    exercise_coalesce_metadata,
    exercise_graceful_shutdown_summary,
    exercise_plugin_retryable_decision,
    exercise_plugin_status_code,
)
from tests.fixtures.exception_session_damage_consumer import exercise_damaged_session_id, exercise_damaged_session_state
from tests.helpers.exception_diagnostics import DiagnosticCase


def _exercise_message(
    exception: type[BaseException],
    baseline: Mapping[str, Any],
    parameter: str,
    variants: tuple[tuple[Any, str], tuple[Any, str]],
) -> None:
    """Check content, not merely inequality (two arbitrary wrong texts differ)."""
    (first, first_fragment), (second, second_fragment) = variants
    first_message = str(exception(**dict(baseline, **{parameter: first})))
    second_message = str(exception(**dict(baseline, **{parameter: second})))
    assert first_fragment in first_message, "diagnostic fragment missing from first observation"
    assert second_fragment not in first_message, "diagnostic fragment leaked from second observation"
    assert second_fragment in second_message, "diagnostic fragment missing from second observation"
    assert first_fragment not in second_message, "diagnostic fragment leaked from first observation"


def _message_case(
    exception: type[BaseException],
    baseline: Mapping[str, Any],
    field: str,
    variants: tuple[tuple[Any, str], tuple[Any, str]],
    *,
    parameter: str | None = None,
) -> DiagnosticCase:
    return DiagnosticCase(
        exception,
        frozenset({field}),
        "message",
        "The real exception renderer preserves this independently varied observation.",
        partial(_exercise_message, exception, baseline, parameter or field, variants),
    )


def _text_cases(exception: type[BaseException], baseline: Mapping[str, Any], *fields: str) -> tuple[DiagnosticCase, ...]:
    return tuple(
        _message_case(
            exception,
            baseline,
            field,
            ((f"alpha_{field}_value", f"alpha_{field}_value"), (f"omega_{field}_value", f"omega_{field}_value")),
        )
        for field in fields
    )


def _exercise_stage_of_a_stopped_start() -> None:
    """Each stage tells its user something else: start again, resume, or run the same resume again."""
    said = {
        "start": "Stopped before the run started; nothing was written",
        "activation": "Stopped while the run was starting, before its first row",
        "takeover": "Stopped before the run was taken over; nothing was changed",
    }
    messages = {
        "start": str(errors.RunStartStoppedError("fixed-run", stage="start")),
        "activation": str(errors.RunStartStoppedError("fixed-run", stage="activation")),
        "takeover": str(errors.RunStartStoppedError("fixed-run", stage="takeover")),
    }
    for stage, message in messages.items():
        assert "run_id=fixed-run" in message, "diagnostic fragment missing: the run"
        for other, text in said.items():
            assert (text in message) == (other == stage), f"diagnostic fragment of {other} in the message of {stage}"


def _exercise_stopped_model_check() -> None:
    stopped = errors.ModelCheckStopped(0, "fixed-run")
    assert isinstance(stopped, errors.GracefulShutdownError)
    assert (stopped.run_id, stopped.rows_processed) == ("fixed-run", 0)
    assert str(stopped) == "The model service did not answer the start-up check before the run was stopped.", "diagnostic fragment missing"
    refused = errors.ModelCheckStopped(0, "fixed-run", refusal="key_refused")
    credit = errors.ModelCheckStopped(0, "fixed-run", refusal="no_credit")
    assert str(refused) == "The model service refused the key during the start-up check. The run was stopped.", (
        "diagnostic fragment missing"
    )
    assert str(credit) == "The model service reported no credit during the start-up check. The run was stopped.", (
        "diagnostic fragment missing"
    )


def _exercise_join_not_ready_inherited() -> None:
    try:
        raise errors.JoinNotReadyError("fixed-run", "graph registration is pending")
    except errors.JoinRefusedError as error:
        assert error.run_id == "fixed-run"
        assert error.reason == "graph registration is pending"


def _exercise_join_departure_failure() -> None:
    from tests.unit.cli.test_refusal_causes import test_join_refusal_reports_departure_failure

    # The command starts in the checkout root; a ``.env`` there would be named on stderr.
    with TemporaryDirectory() as temp_dir, patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}):
        test_join_refusal_reports_departure_failure(Path(temp_dir), "json", "SQLAlchemyError: departure unavailable")
        test_join_refusal_reports_departure_failure(Path(temp_dir), "console", "SQLAlchemyError: departure unavailable")


def _exercise_structured(
    exception: type[BaseException],
    baseline: Mapping[str, Any],
    field: str,
    variants: tuple[Any, Any],
) -> None:
    for value in variants:
        error = exception(**dict(baseline, **{field: value}))
        assert isinstance(error, AuditEvidenceBase)
        payload = error.to_audit_dict()
        expected = sorted(value) if isinstance(value, frozenset) else value
        assert field in payload, f"diagnostic field missing: {field}"
        assert payload[field] == expected, f"diagnostic field differs: {field}"


def _structured_cases(
    exception: type[BaseException], baseline: Mapping[str, Any], variants: Mapping[str, tuple[Any, Any]]
) -> tuple[DiagnosticCase, ...]:
    return tuple(
        DiagnosticCase(
            exception,
            frozenset({field}),
            "structured",
            "The public audit serializer preserves this field; this alone does not prove caller invocation.",
            partial(_exercise_structured, exception, baseline, field, pair),
        )
        for field, pair in variants.items()
    )


def _exercise_private_value() -> None:
    for private_value in ("private-row-alpha@example.invalid", "private-row-omega@example.invalid"):
        error = errors.TypeMismatchViolation(
            normalized_name="amount", original_name="Amount", expected_type=int, actual_type=str, actual_value=private_value
        )
        # Retention is intentional debugging context; the user-data value is
        # explicitly excluded from message and quarantine reason by class Note.
        assert error.actual_value == private_value
        assert private_value not in str(error), "private diagnostic leaked"
        reason = error.to_error_reason()
        assert "actual_value" not in reason
        assert private_value not in json.dumps(reason)
        assert "int" in str(error) and "str" in str(error)


def _exercise_private_context() -> None:
    for private_value in ("private-context-alpha@example.invalid", "private-context-omega@example.invalid"):
        error = errors.CommencementGateFailedError(
            gate_name="readiness", condition="ready == true", reason="not ready", context_snapshot={"customer": private_value}
        )
        # The retained immutable context is for in-process diagnosis, not
        # generic exception/audit disclosure. The real CLI has a separate
        # producer-to-output privacy regression test.
        assert error.context_snapshot["customer"] == private_value
        assert private_value not in str(error), "private diagnostic leaked"
        payload = errors.ExecutionError(exception=str(error), exception_type=type(error).__name__).to_dict()
        assert private_value not in json.dumps(payload)
        assert "context_snapshot" not in payload


def _exercise_worker_roster() -> None:
    from elspeth.cli import _emit_write_lock_held

    # Equal-length rosters plus one-coordinate changes catch count-only,
    # constant PID, collapsed null, missing host, role and status projections.
    records = (
        RegisteredWorker("worker-alpha", "leader", "active", 17011, "host-alpha"),
        RegisteredWorker("worker-omega", "leader", "active", 17011, "host-alpha"),
        RegisteredWorker("worker-alpha", "follower", "active", 17011, "host-alpha"),
        RegisteredWorker("worker-alpha", "leader", "departed", 17011, "host-alpha"),
        RegisteredWorker("worker-alpha", "leader", "active", 27023, "host-alpha"),
        RegisteredWorker("worker-alpha", "leader", "active", None, "host-alpha"),
        RegisteredWorker("worker-alpha", "leader", "active", 17011, "host-omega"),
        RegisteredWorker("worker-alpha", "leader", "active", 17011, None),
    )
    for worker in records:
        error = errors.WriteLockHeldError(run_id="diagnostic-run", workers=(worker,))
        generic_message = str(error)
        assert worker.worker_id not in generic_message
        if worker.hostname is not None:
            assert worker.hostname not in generic_message
        if worker.pid is not None:
            assert str(worker.pid) not in generic_message
        output = StringIO()
        with redirect_stderr(output):
            _emit_write_lock_held(error, "json")
        payload = json.loads(output.getvalue())
        assert payload["registered_workers"] == [
            {"worker_id": worker.worker_id, "role": worker.role, "status": worker.status, "pid": worker.pid, "hostname": worker.hostname}
        ]
        assert payload["lock_owner_identified"] is False
    output = StringIO()
    with redirect_stderr(output):
        _emit_write_lock_held(errors.WriteLockHeldError(run_id="diagnostic-run", workers=()), "json")
    assert json.loads(output.getvalue())["registered_workers"] == []


def _exercise_resume_cause() -> None:
    from elspeth.cli import _emit_not_resumable_event

    for cause in ResumeRefusalCause:
        output = StringIO()
        with redirect_stderr(output):
            _emit_not_resumable_event(recovery.NonResumableRunError("same-run", "identical explanation", cause=cause), "json")
        assert json.loads(output.getvalue()) == {
            "event": "not_resumable",
            "resume_notice": RESUME_NOTICE,
            "run_id": "same-run",
            "reason": cause.value,
            "message": "identical explanation",
        }


def _exercise_limiter_interruption() -> None:
    from elspeth.plugins.infrastructure.clients.http import _http_error_evidence

    interruption = errors.LimiterWaitInterrupted()
    assert isinstance(interruption, InterruptedError)
    message = "Limiter wait interrupted before dispatch"
    assert str(interruption) == message
    expected = {"type": "InterruptedError", "message": message}
    assert _http_error_evidence(interruption).to_dict() == {**expected, "request_sent": False}
    assert _http_error_evidence(InterruptedError(message)).to_dict() == expected


def _exercise_preflight_cause() -> None:
    from elspeth.contracts.config import RuntimeRetryConfig
    from elspeth.contracts.generation import LLMClientError, MalformedGenerationError
    from elspeth.engine import retry
    from elspeth.engine.orchestrator.runtime_preflight import _runtime_preflight_is_retryable

    manager = retry.RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=1.0, max_delay=5.0, jitter=0.0, exponential_base=2.0))

    def retry_waits(cause: LLMClientError) -> list[float]:
        failure = errors.RuntimePreflightFailedError(plugin_name="llm", provider="diagnostic-provider", cause=cause)
        assert failure.cause is cause
        outcomes = iter((failure, None))

        def dispatch() -> str:
            error = next(outcomes)
            if error is not None:
                raise error
            return "ready"

        waits: list[float] = []
        with patch.object(retry, "time", new=SimpleNamespace(sleep=waits.append)):
            assert (
                manager.execute_with_retry(dispatch, is_retryable=_runtime_preflight_is_retryable, check_coordination_latch=None) == "ready"
            )
        return waits

    # Both causes are retryable and have identical text. Only the rejected
    # generation can be tried again without a capacity wait.
    assert retry_waits(MalformedGenerationError("empty_completion")) == []
    assert retry_waits(LLMClientError("empty_completion", retryable=True)) == [1.0]


def _exercise_preflight_retryable() -> None:
    from elspeth.engine.orchestrator.runtime_preflight import _runtime_preflight_is_retryable

    for retryable in (False, True):
        error = errors.RuntimePreflightFailedError(
            plugin_name="diagnostic-plugin",
            provider="diagnostic-provider",
            cause=errors.PluginRetryableError("same cause", retryable=retryable),
        )
        assert _runtime_preflight_is_retryable(error) is retryable
    assert (
        _runtime_preflight_is_retryable(
            errors.RuntimePreflightFailedError(
                plugin_name="diagnostic-plugin", provider="diagnostic-provider", cause=ValueError("permanent")
            )
        )
        is False
    )


def _exercise_group_members() -> None:
    # The declared message identifies the closer/group/member. Frame kind is
    # internal topology metadata, not promised as another message coordinate.
    for coordinate in ("closer_name", "group_id", "member_key"):
        baseline = {"closer_name": "closer-fixed", "group_id": "group-fixed", "member_key": "member-fixed", "kind": FrameKind.FORK}
        _exercise_message(
            recovery.GroupUnsatisfiableResumeError,
            {"run_id": "fixed-run"},
            "members",
            (
                ([recovery.UnsatisfiableGroupMember(**dict(baseline, **{coordinate: "coordinate-alpha"}))], "coordinate-alpha"),
                ([recovery.UnsatisfiableGroupMember(**dict(baseline, **{coordinate: "coordinate-omega"}))], "coordinate-omega"),
            ),
        )


def _exercise_inherited_message(exception: type[BaseException], baseline: Mapping[str, Any]) -> None:
    _exercise_message(exception, baseline, "message", (("diagnostic-alpha", "diagnostic-alpha"), ("diagnostic-omega", "diagnostic-omega")))


def _exercise_inherited_args(exception: type[BaseException]) -> None:
    for message in ("diagnostic-alpha", "diagnostic-omega"):
        assert str(exception(message)) == message


def _exercise_inherited_contract(exception: type[BaseException]) -> None:
    _exercise_message(
        exception,
        {"normalized_name": "fixed-normalized"},
        "original_name",
        (("Original Alpha", "Original Alpha"), ("Original Omega", "Original Omega")),
    )


def _exercise_owned_settlement_failure() -> None:
    context = SessionOperationContext(
        SessionOperationFence(str(uuid4()), str(uuid4()), "diagnostic-token", 1), SessionOperationKind.COMPOSE
    )
    authority = RequiredWorkAuthority(RequiredAuthorityKind.DURABLE_COMPOSE, context, str(uuid4()), 1)

    def receipt(root: BaseException, source: RequiredWorkSource) -> ComposerFailureReceipt:
        key = make_required_work_key(authority, source)
        return ComposerFailureReceipt(key, root, required_failure_leaves(root), OwnedCompletionWitness(key))

    stop = asyncio.CancelledError("private stop")
    stop_receipt = receipt(stop, RequiredWorkSource.DURABLE_STOP_SIGNAL)
    for secret in ("private-settlement-alpha", "private-settlement-omega"):
        marker = errors.ComposerOwnedSettlementFailure()
        marker.__cause__ = RuntimeError(secret)
        assert str(marker) == "Composer owned settlement did not complete"
        assert marker.__cause__.args == (secret,)
        assert required_failure_leaves(marker) == (marker,)
        reduction = reduce_composer_failures((stop_receipt, receipt(marker, RequiredWorkSource.PROVIDER_SETTLEMENT_SQL)))
        assert reduction.category_rank == 50
        assert reduction.winner.original_root is marker
        assert reduction.witnesses == (marker,)
        projected = reduction.project(request_id="diagnostic-correlation", timeout_seconds=5)
        assert projected.http_status == 500
        assert projected.error_type == "operation_failed"
        detail = projected.body["detail"]
        assert isinstance(detail, dict)
        assert detail["request_id"] == "diagnostic-correlation"
        assert secret not in json.dumps(projected.body)

    known = RequiredGenerationUnavailable("private-generation-diagnostic")
    owned = errors.ComposerOwnedSettlementFailure()
    owned.__cause__ = known
    assert required_failure_leaves(owned) == (known,)
    recognized = reduce_composer_failures((receipt(owned, RequiredWorkSource.PROVIDER_SETTLEMENT_SQL),))
    assert recognized.category_rank == 20
    assert recognized.winner.original_root is owned
    assert recognized.witnesses == (known,)
    safe = recognized.project(request_id="diagnostic-correlation", timeout_seconds=5)
    assert safe.http_status == 503
    assert safe.body == {
        "detail": "Database is currently unavailable. Please retry in a moment.",
        "error_type": "database_unavailable",
        "request_id": "diagnostic-correlation",
    }
    assert "private-generation-diagnostic" not in json.dumps(safe.body)

    unowned = RuntimeError("private unowned wrapper")
    unowned.__cause__ = known
    assert required_failure_leaves(unowned) == (unowned,)
    assert project_composer_operation_error(unowned, request_id="diagnostic-correlation").http_status == 500


def _inherited_cases() -> tuple[DiagnosticCase, ...]:
    explanation = "No locally owned constructor fields; execute the inherited renderer. Imported-base fields are outside discovery scope."
    cases = [
        DiagnosticCase(exception, frozenset(), "inherited", explanation, partial(_exercise_inherited_args, exception))
        for exception in (
            errors.SinkEffectCapabilityError,
            errors.VerificationMismatchError,
            errors.PipelineLoweringError,
            errors.OrchestrationInvariantError,
            errors.PluginContractViolation,
            errors.TransformEvidenceViolation,
            errors.SinkTransactionalInvariantError,
        )
    ]
    cases.extend(
        DiagnosticCase(exception, frozenset(), "inherited", explanation, partial(_exercise_inherited_contract, exception))
        for exception in (errors.MissingFieldViolation, errors.ExtraFieldViolation)
    )
    payloads = (
        (errors.DeclaredRequiredInputFieldsViolation, {"declared": ["a"], "effective_input_fields": [], "missing": ["a"]}),
        (
            errors.DeclaredOutputFieldsViolation,
            {
                "declared": ["a"],
                "violation_count": 1,
                "violations_truncated": False,
                "violations": [{"emitted_index": 0, "runtime_observed": [], "missing": ["a"]}],
            },
        ),
        (
            errors.UndeclaredOutputFieldsViolation,
            {
                "stamped": ["a"],
                "carried": [],
                "violation_count": 1,
                "violations_truncated": False,
                "violations": [{"emitted_index": 0, "undeclared": ["b"]}],
            },
        ),
        (errors.SourceGuaranteedFieldsViolation, {"declared": ["a"], "runtime_observed": [], "missing": ["a"]}),
        (errors.SinkRequiredFieldsViolation, {"declared": ["a"], "runtime_observed": [], "missing": ["a"]}),
        (
            errors.SchemaConfigModeViolation,
            {"emitted_index": 0, "declared_mode": "fixed", "observed_mode": "observed", "declared_locked": True, "observed_locked": False},
        ),
        (errors.UnexpectedEmptyEmissionViolation, {"passes_through_input": True, "can_drop_rows": False, "emitted_count": 0}),
    )
    for exception, payload in payloads:
        cases.append(
            DiagnosticCase(
                exception,
                frozenset(),
                "inherited",
                explanation,
                partial(
                    _exercise_inherited_message,
                    exception,
                    {
                        "plugin": "diagnostic-plugin",
                        "node_id": "diagnostic-node",
                        "run_id": "diagnostic-run",
                        "row_id": "diagnostic-row",
                        "token_id": "diagnostic-token",
                        "payload": payload,
                    },
                ),
            )
        )
    return tuple(cases)


_PREFLIGHT = {"plugin_name": "fixed-plugin", "provider": "fixed-provider", "cause": ValueError("fixed cause")}
_TYPE_MISMATCH = {"normalized_name": "field", "original_name": "Field", "expected_type": int, "actual_type": str, "actual_value": "private"}


DIAGNOSTIC_CASES = (
    DiagnosticCase(
        errors.ComposerOwnedSettlementFailure,
        frozenset(),
        "control",
        "An owned no-argument settlement marker preserves its cause, precedence, and safe public projection.",
        _exercise_owned_settlement_failure,
    ),
    DiagnosticCase(
        errors.RunStartStoppedError,
        frozenset({"stage", "args"}),
        "message",
        "The message names the stage, and with it what the stopped start or takeover left behind.",
        _exercise_stage_of_a_stopped_start,
    ),
    DiagnosticCase(
        errors.ModelCheckStopped,
        frozenset({"refusal"}),
        "message",
        "The stopped check distinguishes a refused key, missing credit and no answer.",
        _exercise_stopped_model_check,
    ),
    *_text_cases(errors.GracefulShutdownError, {"rows_processed": 7, "run_id": "fixed-run"}, "run_id"),
    DiagnosticCase(
        errors.GracefulShutdownError,
        frozenset(
            {
                "rows_processed",
                "rows_succeeded",
                "rows_failed",
                "rows_quarantined",
                "rows_sent_to_fallback",
                "rows_split_or_combined",
                "rows_routed_success",
                "rows_routed_failure",
                "routed_destinations",
            }
        ),
        "structured",
        "RunCeremony forwards counters and destination maps to the actual RunSummary subscriber.",
        exercise_graceful_shutdown_summary,
    ),
    _message_case(errors.MaxRetriesExceeded, {"attempts": 7, "last_error": ValueError("fixed")}, "attempts", ((107, "107"), (211, "211"))),
    _message_case(
        errors.MaxRetriesExceeded,
        {"attempts": 7},
        "last_error",
        ((ValueError("cause-alpha"), "cause-alpha"), (ValueError("cause-omega"), "cause-omega")),
    ),
    DiagnosticCase(
        errors.AuditIntegrityError,
        frozenset({"failed_turn"}),
        "structured",
        "Actual failed-turn producer to registered web response.",
        exercise_audit_failed_turn,
    ),
    DiagnosticCase(
        errors.AuditIntegrityError,
        frozenset({"damaged_session_state"}),
        "control",
        "The actual MCP server refuses one session for damage inside it, and stops for damage of unknown reach.",
        exercise_damaged_session_state,
    ),
    *_text_cases(
        errors.SchedulerLeaseLostError,
        {"work_item_id": "fixed-work", "lease_owner": "fixed-owner", "run_id": "fixed-run"},
        "work_item_id",
        "lease_owner",
        "run_id",
    ),
    *_text_cases(errors.HeartbeatUnansweredError, {"reason": "lock"}, "reason"),
    *_text_cases(
        errors.RunLeadershipLostError,
        {"run_id": "fixed-run", "worker_id": "fixed-worker", "leader_epoch": 7, "verb": "fixed-verb"},
        "run_id",
        "worker_id",
        "verb",
    ),
    _message_case(
        errors.RunLeadershipLostError,
        {"run_id": "fixed-run", "worker_id": "fixed-worker", "verb": "fixed-verb"},
        "leader_epoch",
        ((107, "107"), (211, "211")),
    ),
    *_text_cases(
        errors.RunMembershipLostError,
        {"run_id": "fixed-run", "worker_id": "fixed-worker", "verb": "fixed-verb"},
        "run_id",
        "worker_id",
        "verb",
    ),
    *_text_cases(
        errors.RunWorkerEvictedError,
        {"run_id": "fixed-run", "worker_id": "fixed-worker", "reason": "fixed-reason"},
        "run_id",
        "worker_id",
        "reason",
    ),
    *_text_cases(errors.JoinRefusedError, {"run_id": "fixed-run", "reason": "fixed-reason"}, "run_id", "reason"),
    DiagnosticCase(
        errors.JoinRefusedError,
        frozenset({"departure_failure"}),
        "operator",
        "The CLI join refusal handler renders the departure failure in both output formats.",
        _exercise_join_departure_failure,
    ),
    DiagnosticCase(
        errors.JoinNotReadyError,
        frozenset(),
        "inherited",
        "The retryable join refusal inherits its diagnostic fields and is caught by the join refusal handler.",
        _exercise_join_not_ready_inherited,
    ),
    *_text_cases(errors.FollowerSeatDeadError, {"run_id": "fixed-run", "worker_id": "fixed-worker"}, "run_id", "worker_id"),
    *_text_cases(
        errors.AbandonRefusedError,
        {"run_id": "fixed-run", "reason": "fixed-reason", "cause": ResumeRefusalCause.LEADER_LIVE},
        "run_id",
        "reason",
    ),
    DiagnosticCase(
        errors.AbandonRefusedError,
        frozenset({"cause"}),
        "structured",
        "Actual refusal race to CLI JSON, including changed database state after refusal.",
        assert_abandon_refusal_cause_reaches_cli,
    ),
    *_text_cases(errors.WriteLockHeldError, {"run_id": "fixed-run", "workers": ()}, "run_id"),
    DiagnosticCase(
        errors.WriteLockHeldError,
        frozenset({"workers"}),
        "operator",
        "The local CLI renders registration candidates, while generic text deliberately excludes identities.",
        _exercise_worker_roster,
    ),
    DiagnosticCase(
        errors.CoalesceCollisionError,
        frozenset({"metadata"}),
        "structured",
        "Actual coalesce union-collision group failure persists metadata through Landscape.",
        exercise_coalesce_metadata,
    ),
    *_text_cases(errors.EmptyResumeStateError, {"run_id": "fixed-run"}, "run_id"),
    *_text_cases(errors.IncompleteSourceResumeError, {"run_id": "fixed-run", "source_states": {"source": "loading"}}, "run_id"),
    _message_case(
        errors.IncompleteSourceResumeError,
        {"run_id": "fixed-run"},
        "source_states",
        (({"source-alpha": "loading"}, "source-alpha=loading"), ({"source-omega": "failed"}, "source-omega=failed")),
    ),
    DiagnosticCase(
        errors.PluginRetryableError,
        frozenset({"retryable"}),
        "control",
        "Actual pool retry behavior differs for permanent and transient errors.",
        exercise_plugin_retryable_decision,
    ),
    DiagnosticCase(
        errors.PluginRetryableError,
        frozenset({"status_code"}),
        "structured",
        "Actual pool timeout result preserves exact status or absence.",
        exercise_plugin_status_code,
    ),
    *_text_cases(errors.PayloadNotYetVisibleError, {"fields": ("fixed_field",)}, "sha256"),
    _message_case(
        errors.PayloadNotYetVisibleError,
        {"sha256": "fixed-file"},
        "fields",
        ((("field_alpha",), "Field: field_alpha."), (("field_omega",), "Field: field_omega.")),
    ),
    DiagnosticCase(
        errors.LimiterWaitInterrupted,
        frozenset(),
        "control",
        "HTTP audit records a known unsent request only for the typed limiter interruption.",
        _exercise_limiter_interruption,
    ),
    *_structured_cases(
        errors.LimiterWaitExceeded,
        {"service": "fixed-service", "wait_budget_seconds": 1.5},
        {"service": ("service-alpha", "service-omega"), "wait_budget_seconds": (0.25, 2.75)},
    ),
    *_structured_cases(
        errors.BatchDeliveryTimeout,
        {"token_id": "fixed-token", "state_id": "fixed-state", "flight_id": "fixed-flight"},
        {
            "token_id": ("token-alpha", "token-omega"),
            "state_id": ("state-alpha", "state-omega"),
            "flight_id": ("flight-alpha", "flight-omega"),
        },
    ),
    *_structured_cases(
        errors.BucketRegionRetryableError,
        {"code": "fixed-code", "flight_id": "fixed-flight", "inherited": False},
        {
            "flight_id": ("flight-alpha", "flight-omega"),
            "inherited": (False, True),
        },
    ),
    *_structured_cases(
        errors.VerifiedDocumentRetryableError,
        {"message": "fixed-message", "flight_id": "fixed-flight"},
        {"flight_id": ("flight-alpha", "flight-omega")},
    ),
    *_text_cases(errors.RuntimePreflightFailedError, _PREFLIGHT, "plugin_name", "provider"),
    _message_case(
        errors.RuntimePreflightFailedError,
        _PREFLIGHT,
        "cause_type",
        ((ValueError("same"), "ValueError"), (RuntimeError("same"), "RuntimeError")),
        parameter="cause",
    ),
    DiagnosticCase(
        errors.RuntimePreflightFailedError,
        frozenset({"cause"}),
        "control",
        "The retry manager uses the original preflight cause to distinguish generation rejections from capacity waits.",
        _exercise_preflight_cause,
    ),
    DiagnosticCase(
        errors.RuntimePreflightFailedError,
        frozenset({"retryable"}),
        "control",
        "The actual runtime-preflight classifier consumes wrapper retryability.",
        _exercise_preflight_retryable,
    ),
    # The field-name spelling rule's runtime residual (elspeth-5887fb7928): the
    # routed reason is its message plus the literal/canonical pairs, so both
    # observations must survive the renderer.
    _message_case(
        errors.HeaderSpelledDeclarationViolation,
        {
            "component": "Transform 'fixed'",
            "spellings": (HeaderSpelling(literal="Fixed", canonical="fixed", kind="read", leg="normalized"),),
        },
        "component",
        (("Transform 'alpha_component'", "Transform 'alpha_component'"), ("Sink 'omega_component'", "Sink 'omega_component'")),
    ),
    _message_case(
        errors.HeaderSpelledDeclarationViolation,
        {
            "component": "Transform 'fixed'",
            "spellings": (HeaderSpelling(literal="Fixed", canonical="fixed", kind="read", leg="normalized"),),
        },
        "spellings",
        (
            (
                (HeaderSpelling(literal="Alpha", canonical="alpha", kind="read", leg="normalized"),),
                "'Alpha' is a header spelling of 'alpha'",
            ),
            (
                (HeaderSpelling(literal="Omega", canonical="omega", kind="create", leg="normalized"),),
                "'Omega' is a header spelling of the arriving field 'omega'",
            ),
        ),
    ),
    # The routed half of a declared-input miss (ADR-013 Amendment 2026-09-27,
    # elspeth-5887fb7928 R2): the routed reason is its message plus the config
    # field names, so both observations must survive the renderer.
    _message_case(
        errors.DeclaredInputFieldAbsentViolation,
        {"component": "Transform 'fixed'", "fields": ("fixed_field",)},
        "component",
        (("Transform 'alpha_component'", "Transform 'alpha_component'"), ("Collector transform 'omega'", "Collector transform 'omega'")),
    ),
    _message_case(
        errors.DeclaredInputFieldAbsentViolation,
        {"component": "Transform 'fixed'", "fields": ("fixed_field",)},
        "fields",
        ((("alpha_field",), "['alpha_field']"), (("omega_one", "omega_two"), "['omega_one', 'omega_two']")),
    ),
    *_structured_cases(
        errors.BatchDeclaredInputFieldsViolation,
        {
            "message": "fixed-message",
            "failure_kind": "proven_field_absent",
            "plugin": "fixed-plugin",
            "node_kind": "Aggregation",
            "missing": frozenset({"fixed_field"}),
        },
        {
            "failure_kind": ("proven_field_absent", "contract_payload_divergence"),
            "plugin": ("plugin-alpha", "plugin-omega"),
            "node_kind": ("Aggregation", "Collector"),
            "missing": (frozenset({"alpha_field"}), frozenset({"omega_one", "omega_two"})),
        },
    ),
    *_structured_cases(
        errors.ZeroEmissionSuccessContractViolation,
        {
            "transform": "fixed-transform",
            "transform_node_id": "fixed-node",
            "run_id": "fixed-run",
            "row_id": "fixed-row",
            "token_id": "fixed-token",
            "passes_through_input": True,
            "can_drop_rows": False,
            "emitted_count": 0,
            "message": "fixed-message",
        },
        {
            "transform": ("transform-alpha", "transform-omega"),
            "transform_node_id": ("node-alpha", "node-omega"),
            "run_id": ("run-alpha", "run-omega"),
            "row_id": ("row-alpha", "row-omega"),
            "token_id": ("token-alpha", "token-omega"),
            "passes_through_input": (False, True),
            "can_drop_rows": (False, True),
            "emitted_count": (0, 2),
        },
    ),
    *_structured_cases(
        errors.BatchQuarantineContradictionError,
        {
            "message": "fixed-message",
            "failure_kind": "quarantine_metadata_invalid",
            "plugin": "fixed-plugin",
            "node_id": "fixed-node",
            "run_id": "fixed-run",
            "buffered_token_count": 3,
            "emitted_row_count": 1,
        },
        {
            "failure_kind": ("quarantine_metadata_invalid", "every_input_quarantined_with_emission"),
            "plugin": ("plugin-alpha", "plugin-omega"),
            "node_id": ("node-alpha", "node-omega"),
            "run_id": ("run-alpha", "run-omega"),
            "buffered_token_count": (1, 5),
            "emitted_row_count": (0, 2),
        },
    ),
    *_structured_cases(
        errors.BatchPassthroughShapeError,
        {
            "message": "fixed-message",
            "failure_kind": "row_count_mismatch",
            "plugin": "fixed-plugin",
            "node_id": "fixed-node",
            "run_id": "fixed-run",
            "buffered_token_count": 3,
            "emitted_row_count": 1,
        },
        {
            "failure_kind": ("single_row_result", "quarantined_indices_declared"),
            "plugin": ("plugin-alpha", "plugin-omega"),
            "node_id": ("node-alpha", "node-omega"),
            "run_id": ("run-alpha", "run-omega"),
            "buffered_token_count": (1, 5),
            "emitted_row_count": (0, 2),
        },
    ),
    # The routed half of ADR-014: the reason is its message plus the promised names.
    _message_case(
        errors.SchemaPromiseUnmetByRowViolation,
        {"component": "Transform 'fixed'", "absent_fields": ("fixed_field",), "unnamed_field_count": 1, "several_inputs": False},
        "component",
        (("Transform 'alpha_component'", "Transform 'alpha_component'"), ("Collector transform 'omega'", "Collector transform 'omega'")),
    ),
    _message_case(
        errors.SchemaPromiseUnmetByRowViolation,
        {"component": "Transform 'fixed'", "absent_fields": ("fixed_field",), "unnamed_field_count": 1, "several_inputs": False},
        "absent_fields",
        ((("alpha_field",), "['alpha_field']"), (("omega_one", "omega_two"), "['omega_one', 'omega_two']")),
    ),
    _message_case(
        errors.SchemaPromiseUnmetByRowViolation,
        {"component": "Transform 'fixed'", "absent_fields": ("fixed_field",), "unnamed_field_count": 1, "several_inputs": False},
        "unnamed_field_count",
        ((3, "3 field(s)"), (14, "14 field(s)")),
    ),
    _message_case(
        errors.SchemaPromiseUnmetByRowViolation,
        {"component": "Transform 'fixed'", "absent_fields": ("fixed_field",), "unnamed_field_count": 1, "several_inputs": False},
        "several_inputs",
        ((False, "the data brought none"), (True, "not every input row brought them")),
    ),
    *_structured_cases(
        errors.DeclaredOutputTypeViolation,
        {
            "transform": "fixed-transform",
            "field": "fixed-field",
            "expected_type": "int",
            "actual_type": "str",
            "emitted_index": 0,
            "authorship": "computed",
            "declared_by": "plugin",
        },
        {
            "transform": ("transform-alpha", "transform-omega"),
            "field": ("field-alpha", "field-omega"),
            "expected_type": ("int", "float"),
            "actual_type": ("str", "bool"),
            "emitted_index": (0, 2),
            "authorship": ("computed", "carried"),
            "declared_by": ("operator", "upstream"),
        },
    ),
    *_structured_cases(
        errors.PassThroughContractViolation,
        {
            "transform": "fixed-transform",
            "transform_node_id": "fixed-node",
            "run_id": "fixed-run",
            "row_id": "fixed-row",
            "token_id": "fixed-token",
            "static_contract": frozenset({"a", "b"}),
            "runtime_observed": frozenset({"a"}),
            "divergence_set": frozenset({"b"}),
            "message": "fixed-message",
        },
        {
            "transform": ("transform-alpha", "transform-omega"),
            "transform_node_id": ("node-alpha", "node-omega"),
            "static_contract": (frozenset({"a", "alpha"}), frozenset({"a", "omega"})),
            "runtime_observed": (frozenset({"a", "alpha"}), frozenset({"a", "omega"})),
            "divergence_set": (frozenset({"alpha"}), frozenset({"omega"})),
        },
    ),
    *_text_cases(
        errors.ContractViolation,
        {"normalized_name": "fixed-normalized", "original_name": "fixed-original"},
        "normalized_name",
        "original_name",
    ),
    _message_case(errors.TypeMismatchViolation, _TYPE_MISMATCH, "expected_type", ((float, "'float'"), (bytes, "'bytes'"))),
    _message_case(errors.TypeMismatchViolation, _TYPE_MISMATCH, "actual_type", ((float, "'float'"), (bytes, "'bytes'"))),
    DiagnosticCase(
        errors.TypeMismatchViolation,
        frozenset({"actual_value"}),
        "private",
        "Class Note excludes raw row values (PII) from message and error reason.",
        _exercise_private_value,
    ),
    *_text_cases(
        errors.ContractMergeError, {"field": "fixed-field", "type_a": "fixed-a", "type_b": "fixed-b"}, "field", "type_a", "type_b"
    ),
    *_text_cases(
        errors.DependencyFailedError,
        {"dependency_name": "fixed-dependency", "run_id": "fixed-run", "reason": "fixed-reason"},
        "dependency_name",
        "run_id",
        "reason",
    ),
    *_text_cases(
        errors.CommencementGateFailedError,
        {"gate_name": "fixed-gate", "condition": "fixed-condition", "reason": "fixed-reason", "context_snapshot": {}},
        "gate_name",
        "condition",
        "reason",
    ),
    DiagnosticCase(
        errors.CommencementGateFailedError,
        frozenset({"context_snapshot"}),
        "private",
        "Class Note retains frozen context privately; it is not a generic disclosure contract.",
        _exercise_private_context,
    ),
    *_text_cases(errors.RetrievalNotReadyError, {"collection": "fixed-collection", "reason": "fixed-reason"}, "collection", "reason"),
    DiagnosticCase(
        errors.CapacityError,
        frozenset({"status_code"}),
        "structured",
        "Actual pool timeout result preserves the capacity HTTP status.",
        exercise_capacity_status_code,
    ),
    *_text_cases(
        errors.TelemetryExporterError, {"exporter_name": "fixed-exporter", "message": "fixed-message"}, "exporter_name", "message"
    ),
    *_text_cases(
        recovery.NonResumableRunError,
        {"run_id": "fixed-run", "reason": "fixed-reason", "cause": ResumeRefusalCause.LEADER_LIVE},
        "run_id",
        "reason",
    ),
    DiagnosticCase(
        recovery.NonResumableRunError,
        frozenset({"cause"}),
        "structured",
        "Actual CLI emitter preserves every observed cause with identical free text.",
        _exercise_resume_cause,
    ),
    *_text_cases(
        recovery.GroupUnsatisfiableResumeError,
        {"run_id": "fixed-run", "members": [recovery.UnsatisfiableGroupMember("closer", "group", "member", FrameKind.FORK)]},
        "run_id",
    ),
    DiagnosticCase(
        recovery.GroupUnsatisfiableResumeError,
        frozenset({"members"}),
        "message",
        "The message identifies each closer/group/member, not merely the number of members.",
        _exercise_group_members,
    ),
    *_text_cases(session.InvalidSessionIdError, {"session_id": "fixed-session"}, "session_id"),
    *_text_cases(session.CorruptSessionFileError, {"session_id": "fixed-session", "reason": "fixed-reason"}, "session_id", "reason"),
    *_text_cases(
        session.StaleSessionVersionError, {"session_id": "fixed-session", "incoming_version": 7, "on_disk_version": 9}, "session_id"
    ),
    _message_case(
        session.StaleSessionVersionError,
        {"session_id": "fixed-session", "on_disk_version": 9},
        "incoming_version",
        ((107, "107"), (211, "211")),
    ),
    _message_case(
        session.StaleSessionVersionError,
        {"session_id": "fixed-session", "incoming_version": 7},
        "on_disk_version",
        ((107, "107"), (211, "211")),
    ),
    *_text_cases(
        session.SessionCheckoutMismatchError,
        {"requested_session_id": "fixed-requested", "active_session_id": "fixed-active"},
        "requested_session_id",
        "active_session_id",
    ),
    DiagnosticCase(
        session.DamagedSessionError,
        frozenset({"session_id"}),
        "structured",
        "The actual MCP refusal names the damaged session.",
        exercise_damaged_session_id,
    ),
    *_text_cases(session.SessionNotFoundError, {"session_id": "fixed-session"}, "session_id"),
    *_inherited_cases(),
)
