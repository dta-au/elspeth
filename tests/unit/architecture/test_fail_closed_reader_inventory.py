"""Guard typed absence against broad exception handling at stored reads.

For direct production parameter calls, even a Callable signature leaves the
reader target unknown. Check these separately from unresolved reader names.
The callback rule does not follow local or closure aliases, calls on expressions,
unresolved method receivers (including fields), or test callbacks.
"""

from __future__ import annotations

import ast
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from elspeth.web.sessions.protocol import CompositionStateNotFoundError, RunNotFoundError, SessionNotFoundError
from tests.helpers.tree_gate import iter_gate_files

_ROOT = Path(__file__).resolve().parents[3]
_ERRORS = frozenset(
    {
        "elspeth.web.sessions.protocol.SessionNotFoundError",
        "elspeth.web.sessions.protocol.CompositionStateNotFoundError",
        "elspeth.web.sessions.protocol.RunNotFoundError",
    }
)
_BROAD = {"ValueError", "Exception", "BaseException"}
_REVIEWED_UNRESOLVED: dict[tuple[str, str], str] = {
    ("src/elspeth/cli.py", "elspeth.cli.health"): "SQL connection execute is not an owned session reader.",
    (
        "src/elspeth/core/landscape/data_flow/tokens.py",
        "elspeth.core.landscape.data_flow.tokens.RowTokenRepository.finalize_coalesce_effect",
    ): "Landscape SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/core/rate_limit/limiter.py",
        "elspeth.core.rate_limit.limiter.RateLimiter._attempt",
    ): "SQLite execute sets the rate-limit connection's busy timeout.",
    (
        "src/elspeth/core/rate_limit/limiter.py",
        "elspeth.core.rate_limit.limiter._RollbackSQLiteBucket.leak",
    ): "SQLite execute starts the quota bucket's immediate transaction.",
    (
        "src/elspeth/engine/orchestrator/join_admission.py",
        "elspeth.engine.orchestrator.join_admission.JoinAdmissionService.join_run",
    ): "Landscape run-lifecycle read; core code cannot raise the session-store absence errors.",
    (
        "src/elspeth/engine/orchestrator/resume.py",
        "elspeth.engine.orchestrator.resume.ResumeCoordinator.resume",
    ): "Landscape run-lifecycle read; the handler replaces only LockWaitStopped, by the signal of an interrupted run.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/operator_telemetry.py",
        "elspeth.web._aws_ecs_acceptance.operator_telemetry._read_landscape_started_at",
    ): "Landscape run-lifecycle read, not a session reader.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/operator_telemetry.py",
        "elspeth.web._aws_ecs_acceptance.operator_telemetry._read_landscape_terminal_status",
    ): "Landscape run-lifecycle read, not a session reader.",
    (
        "src/elspeth/web/blobs/service.py",
        "elspeth.web.blobs.service.BlobServiceImpl._cleanup_blobs_for_fork_sync",
    ): "Blob-store SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/blobs/service.py",
        "elspeth.web.blobs.service._stored_blob_row",
    ): "Raw SQL execute of one blob's row; a value that cannot be loaded or decoded is raised as that blob's own damage.",
    (
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "elspeth.web.coordination.composer_operation_authority.ComposerAsyncOperationAuthority.list_failure_outcomes",
    ): "Raw SQL execute; a value the driver cannot load is raised as the operation's own damage.",
    (
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "elspeth.web.coordination.composer_operation_authority._decode_each_alone",
    ): "Raw SQL execute on the caller's connection; a value the driver cannot load marks only its own row damaged.",
    (
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "elspeth.web.coordination.composer_operation_authority._read",
    ): "Raw SQL execute on the caller's connection; a value the driver cannot load is raised as the operation's own damage.",
    (
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "elspeth.web.coordination.composer_operation_authority._read_at_database_now",
    ): "Raw SQL execute on the caller's connection; a value the driver cannot load is raised as the operation's own damage.",
    (
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "elspeth.web.coordination.composer_operation_authority._sound_records",
    ): "Raw SQL execute on the caller's connection; a page the driver cannot load is read again one row at a time.",
    (
        "src/elspeth/web/coordination/repository.py",
        "elspeth.web.coordination.repository._SessionOperationAuthorityRepository.release_ended_run_leases",
    ): "Raw SQL execute of the ended lease rows; where one cannot be decoded only the sessions are listed, and each row is read by itself.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._initialize_via_engine",
    ): "Schema initialization SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._inspect_via_engine",
    ): "Schema inspection SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/schema_probe.py",
        "elspeth.web.schema_probe._run_locked",
    ): "Schema probe SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl.load_graph_recovery_context._sync",
    ): "Raw SQL execute has an unrelated receiver despite the shared method tail.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl.prepare_graph_recovery._sync",
    ): "Raw SQL execute has an unrelated receiver; a head that cannot be read keeps its note of owed decisions.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl.read_current_composition_graph._sync",
    ): "Raw SQL execute has an unrelated receiver despite the shared method tail.",
    (
        "tests/helpers/app_failed_physical_child.py",
        "tests.helpers.app_failed_physical_child.run_failed_actual_callback_control",
    ): "Cancellation control uses a task receiver, not a session reader.",
    (
        "tests/helpers/execute_failed_physical_join_child.py",
        "tests.helpers.execute_failed_physical_join_child.run_failed_callback_control",
    ): "Cancellation control uses a task receiver, not a session reader.",
    (
        "tests/integration/web/test_compose_loop_concurrent_sessions.py",
        "tests.integration.web.test_compose_loop_concurrent_sessions.test_cross_allocator_save_state_serialises_with_persist_turn._persist_worker",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/property/web/composer/test_compose_loop_invariants.py",
        "tests.property.web.composer.test_compose_loop_invariants._make_harness",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/core/landscape/test_write_intent_begin.py",
        "tests.unit.core.landscape.test_write_intent_begin.TestLockAtBegin.test_two_write_intent_transactions_serialize.second_writer",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/core/landscape/test_write_intent_begin.py",
        "tests.unit.core.landscape.test_write_intent_begin.TestStaticPoolConnectionSerialization.test_concurrent_write_connections_on_static_pool_do_not_collide.writer",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/engine/test_sink_effect_executor.py",
        "tests.unit.engine.test_sink_effect_executor.test_preparation_claim_stays_live_while_adapter_installs_local_stage",
    ): "Sink-effect executor call is not an owned session reader.",
    (
        "tests/unit/engine/test_sink_effect_lease_wait.py",
        "tests.unit.engine.test_sink_effect_lease_wait.test_execution_heartbeat_prevents_takeover_during_blocked_publication.run_holder",
    ): "Sink-effect executor call is not an owned session reader.",
    (
        "tests/unit/web/composer/test_provider_quota_end_to_end.py",
        "tests.unit.web.composer.test_provider_quota_end_to_end.test_legacy_retry_settlement_failure_preserves_original_provider_evidence",
    ): "Task cancellation control is not an owned session reader.",
    (
        "tests/unit/web/execution/test_file_inject_upload_only_readiness.py",
        "tests.unit.web.execution.test_file_inject_upload_only_readiness._run_admission",
    ): "Pipeline executor call is not a session reader.",
    (
        "tests/unit/web/execution/test_inline_blob_prompt_surface_readiness.py",
        "tests.unit.web.execution.test_inline_blob_prompt_surface_readiness._run_admission",
    ): "Pipeline executor call is not a session reader.",
    (
        "tests/unit/web/sessions/test_run_composer_turn.py",
        "tests.unit.web.sessions.test_run_composer_turn.test_retained_history_registered_child_cancel_hands_original_after_actual_sql",
    ): "Task cancellation control is not an owned session reader.",
}


# Keep callback reviews independent of unresolved receivers. A function may
# contain both, and removing either must make its own entry stale.
_REVIEWED_CALLBACKS: dict[tuple[str, str], str] = {
    (
        "src/elspeth/cli.py",
        "elspeth.cli._run_doctor_command",
    ): "A deployment collector failure produces a redacted failed check and a nonzero CLI exit.",
    (
        "src/elspeth/core/checkpoint/serialization.py",
        "elspeth.core.checkpoint.serialization._parse_string_envelope",
    ): "InvalidOperation or ValueError parsing a checkpoint value becomes a chained AuditIntegrityError.",
    (
        "src/elspeth/engine/dependency_resolver.py",
        "elspeth.engine.dependency_resolver.resolve_dependencies",
    ): "Engine crash errors pass through. Any other failed dependency run becomes a chained DependencyFailedError.",
    (
        "src/elspeth/core/landscape/execution/audit_export_snapshots.py",
        "elspeth.core.landscape.execution.audit_export_snapshots._verify_snapshot_graph",
    ): "Record or manifest verification failures reject the export snapshot with a chained AuditIntegrityError.",
    (
        "src/elspeth/core/payload_ledger/durability.py",
        "elspeth.core.payload_ledger.durability._confirm",
    ): "A failed connection or confirmation query leaves the commit unproven and raises PayloadCommitUnknown.",
    (
        "src/elspeth/core/payload_ledger/durability.py",
        "elspeth.core.payload_ledger.durability._stable_write",
    ): "Connection opening errors propagate. A lost connection after dispatch requires explicit commit confirmation.",
    (
        "src/elspeth/core/payload_ledger/provisioning.py",
        "elspeth.core.payload_ledger.provisioning._root_state",
    ): "A telemetry emission error stays chained to the refusal to provision a symlink root.",
    (
        "src/elspeth/engine/executors/sink.py",
        "elspeth.engine.executors.sink.SinkExecutor._handle_discard_diversions",
    ): "Checkpoint failure after recording a discard stops processing with a chained AuditIntegrityError.",
    (
        "src/elspeth/engine/executors/sink.py",
        "elspeth.engine.executors.sink.SinkExecutor._write_group",
    ): "Checkpoint failure after a durable sink effect becomes an AuditIntegrityError to prevent silent replay.",
    (
        "src/elspeth/engine/executors/sink_effects.py",
        "elspeth.engine.executors.sink_effects.SinkEffectCoordinator._build_returned_record",
    ): "Result construction errors propagate after recording refusal or loss. Missing refusal timing is a framework error.",
    (
        "src/elspeth/engine/orchestrator/audit_export_effects.py",
        "elspeth.engine.orchestrator.audit_export_effects._contain_cleanup_failure",
    ): "Export cleanup errors are logged to preserve the export outcome. Tier-1 failures propagate separately.",
    (
        "src/elspeth/engine/orchestrator/cleanup.py",
        "elspeth.engine.orchestrator.cleanup.cleanup_plugins.run_hook",
    ): "Plugin hook failures are collected so remaining hooks run. Tier-1 failures escape immediately.",
    (
        "src/elspeth/engine/orchestrator/idle_timeout_pump.py",
        "elspeth.engine.orchestrator.idle_timeout_pump.IdleTimeoutPump.fetch",
    ): "Source fetch errors wait for the pump to park and propagate unless a flush error takes priority.",
    (
        "src/elspeth/engine/orchestrator/resume.py",
        "elspeth.engine.orchestrator.resume.ResumeCoordinator.reconstruct_resume_state",
    ): "The caller takes over the refreshed resume point; the handler replaces only a stop, by the signal of an interrupted run.",
    (
        "src/elspeth/engine/orchestrator/resume.py",
        "elspeth.engine.orchestrator.resume.ResumeCoordinator.process_resumed_rows",
    ): "A coordination latch failure is chained to a failed run carrying the partial counters for cleanup.",
    (
        "src/elspeth/engine/orchestrator/run_lifecycle.py",
        "elspeth.engine.orchestrator.run_lifecycle.RunLifecycleCoordinator.run",
    ): (
        "Every failure of a run is raised again after its ending is recorded or left to a successor. "
        "A stopped wait for a lock becomes the interrupted run, chained from its cause."
    ),
    (
        "src/elspeth/plugins/infrastructure/batching/mixin.py",
        "elspeth.plugins.infrastructure.batching.mixin.BatchTransformMixin._process_and_complete",
    ): "Processor exceptions complete the pending ticket with the exception and traceback for the consumer.",
    (
        "src/elspeth/plugins/infrastructure/clients/http.py",
        "elspeth.plugins.infrastructure.clients.http.AuditedHTTPClient._run_before_send",
    ): "Dispatch authority errors propagate or refuse the send with HTTPPolicyError under the restricted audit policy.",
    (
        "src/elspeth/plugins/infrastructure/power_automate.py",
        "elspeth.plugins.infrastructure.power_automate._PowerAutomateOptions._safe_config_errors",
    ): "Validator ValueErrors reject configuration with a fixed message to avoid disclosing supplied values.",
    (
        "src/elspeth/plugins/transforms/aws/textract_client.py",
        "elspeth.plugins.transforms.aws.textract_client._classify",
    ): "Response parser errors produce a nonretryable classifier failure retaining the original exception.",
    (
        "src/elspeth/telemetry/factory.py",
        "elspeth.telemetry.factory._resolve_exporter_name",
    ): "Exporter construction failures abort discovery with a chained TelemetryExporterError.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/approvals.py",
        "elspeth.web._aws_ecs_acceptance.approvals.approval_verify",
    ): "Verifier errors refuse approval with a fixed signature check failure.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/bedrock.py",
        "elspeth.web._aws_ecs_acceptance.bedrock._fd_step_failure",
    ): "Descriptor OSError or ValueError is reported by step and class so cleanup diagnostics omit private values.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/bedrock.py",
        "elspeth.web._aws_ecs_acceptance.bedrock.verify_bedrock",
    ): "Completion errors fail the Bedrock provider check without emitting the provider response.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/bedrock.py",
        "elspeth.web._aws_ecs_acceptance.bedrock.verify_bedrock_guardrails",
    ): "Settings, registry and live checker errors fail the corresponding guardrail acceptance step.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/bedrock.py",
        "elspeth.web._aws_ecs_acceptance.bedrock.run_bedrock_guardrails_live",
    ): "Settings, policy or telemetry initialization failure prevents the live check from claiming readiness.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/ecs_metadata.py",
        "elspeth.web._aws_ecs_acceptance.ecs_metadata.fetch_task_identity",
    ): "Metadata request decoding and type failures reject task identity with a fixed ECSMetadataError.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/operator_telemetry.py",
        "elspeth.web._aws_ecs_acceptance.operator_telemetry.AWSOperatorMetricEmitter.__init__",
    ): "Cleanup owner startup errors propagate alone or grouped with failures during bootstrap teardown.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/operator_telemetry.py",
        "elspeth.web._aws_ecs_acceptance.operator_telemetry.verify_operator_telemetry_live",
    ): "Settings, client, audit or emitter construction failures reject telemetry acceptance with a fixed phase.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/operator_telemetry.py",
        "elspeth.web._aws_ecs_acceptance.operator_telemetry.verify_connection_budget_live",
    ): "Settings and max-connections query failures refuse database budget acceptance.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/orphan_sweep.py",
        "elspeth.web._aws_ecs_acceptance.orphan_sweep._orphan_call",
    ): "Only explicit AWS missing-resource codes yield absence. Other client errors fail the sweep.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/orphan_sweep.py",
        "elspeth.web._aws_ecs_acceptance.orphan_sweep.orphan_sweep",
    ): "Clock failure during sweep processing aborts acceptance instead of inferring resource age.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/s3.py",
        "elspeth.web._aws_ecs_acceptance.s3.verify_s3",
    ): "Sink, source and client factory failures are recorded per S3 check so cleanup can still run.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/textract.py",
        "elspeth.web._aws_ecs_acceptance.textract._probe_invocable",
    ): "Unexpected probe failures reject the action. Only specific client responses establish invocability.",
    (
        "src/elspeth/web/_aws_ecs_acceptance/textract.py",
        "elspeth.web._aws_ecs_acceptance.textract.verify_textract",
    ): "Plugin manager or SDK construction failure refuses Textract acceptance with the failing step.",
    (
        "src/elspeth/web/app.py",
        "elspeth.web.app._run_session_engine_finalizer",
    ): "Session engine teardown errors propagate alone or are logged to preserve an existing primary failure.",
    (
        "src/elspeth/web/app.py",
        "elspeth.web.app._run_auth_audit_finalizer",
    ): "Auth audit shutdown failure is logged only when a primary error already escapes. Otherwise it propagates.",
    (
        "src/elspeth/web/auth/local.py",
        "elspeth.web.auth.local.LocalAuthProvider.register_open_user_with_audit",
    ): "Token audit failure propagates after compensation. Failed compensation escalates to AuditIntegrityError.",
    (
        "src/elspeth/web/blobs/service.py",
        "elspeth.web.blobs.service.BlobServiceImpl._stage_output_blob_error_and_remove_bytes",
    ): "Metadata commit errors propagate after byte reconciliation. Impossible restoration raises an integrity error.",
    (
        "src/elspeth/web/composer/composer_preflight.py",
        "elspeth.web.composer.composer_preflight._resolved_local_paths._record",
    ): "Path resolution OS, type or value errors mark that path unresolvable for the preflight comparison.",
    (
        "src/elspeth/web/composer/pipeline_planner.py",
        "elspeth.web.composer.pipeline_planner._build_valid_pipeline_plan",
    ): "Candidate construction key, type or value failures reject the candidate with a chained planner error.",
    (
        "src/elspeth/web/coordination/lifecycle.py",
        "elspeth.web.coordination.lifecycle.SessionOperationLease.until_answered",
    ): "A statement that got no answer is tried again within one lease length; every other error is raised unchanged.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._inspect_via_engine",
    ): "Schema inspection failures yield a failed diagnostic check and no schema state.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._initialize_via_engine",
    ): "Schema initializer or verification errors yield a failed initialization check with sanitized detail.",
    (
        "src/elspeth/web/execution/_validation_runtime.py",
        "elspeth.web.execution._validation_runtime.load_runtime_settings",
    ): "Settings loader value or type failures yield a failed settings check and no runtime settings.",
    (
        "src/elspeth/web/execution/service.py",
        "elspeth.web.execution.service._lease_holds",
    ): "Reads only what the lease renewal already met in this process; a loss ends the wait for a worker, and the run meets the loss itself.",
    (
        "src/elspeth/web/sessions/locking.py",
        "elspeth.web.sessions.locking._run_lock_cleanup",
    ): "Lock cleanup failure propagates alone or is attached to the primary error to preserve its priority.",
    (
        "src/elspeth/web/sessions/routes/_helpers.py",
        "elspeth.web.sessions.routes._helpers._log_last_resort_diagnostic",
    ): "Logging transport errors cannot displace the original route outcome. Tier-1 errors still escape.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl._run_required_preparation_read",
    ): "Projection errors finish the work ticket and propagate alone or grouped with deferred cancellations.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl._run_sync_with_post_commit_projection",
    ): "Post-commit projection errors propagate directly or as the cause of an already observed cancellation.",
}


# A broad production arm that raises something other than the exception it
# caught turns whatever reached it, a corrupt stored row included, into that
# new exception. Each such arm around a reader is listed here with the reason
# the replacement is safe, keyed by file and enclosing function.
_REVIEWED_REPLACEMENTS: dict[tuple[str, str], str] = {
    (
        "src/elspeth/web/sessions/routes/workflow/library.py",
        "elspeth.web.sessions.routes.workflow.library.create_library_router.fork_entry",
    ): "A failed compensating archive re-raises the seed failure it compensates, with the archive failure as its cause.",
    (
        "src/elspeth/web/shareable_reviews/importer.py",
        "elspeth.web.shareable_reviews.importer._consume",
    ): "Failed withdrawal or archival re-raises the original import error with the cleanup failure chained through ImportArchiveFailed.",
}
# A test that expects ValueError from a call whose resolved target can raise a
# typed absence error. Each listed test expects a ValueError from another source
# on that path; a test that expected the absence itself must name the owned type.
_REVIEWED_TEST_VALUE_ERRORS: dict[tuple[str, str], str] = {
    (
        "tests/unit/web/sessions/test_service.py",
        "tests.unit.web.sessions.test_service.TestAdr019LegacyCounterReadCompatibility.test_completed_requires_landscape_run_id",
    ): "An existing run cannot complete without its Landscape id.",
    (
        "tests/unit/web/sessions/test_service.py",
        "tests.unit.web.sessions.test_service.TestAdr019LegacyCounterReadCompatibility.test_operator_completion_status_requires_landscape_run_id",
    ): "The completion status requires a Landscape id on the existing run.",
    (
        "tests/unit/web/sessions/test_service.py",
        "tests.unit.web.sessions.test_service.TestAdr019LegacyCounterReadCompatibility.test_failed_requires_error",
    ): "The failed status requires an error message on the existing run.",
    (
        "tests/unit/web/sessions/test_service.py",
        "tests.unit.web.sessions.test_service.TestLandscapeRunIdWriteOnce.test_overwrite_landscape_run_id_raises",
    ): "The existing run already has a different Landscape id, which is write-once.",
    (
        "tests/unit/web/execution/test_service.py",
        "tests.unit.web.execution.test_service.TestOperatorFailureDiagnostic.test_diagnostic_log_fires_even_when_audit_row_is_already_terminal",
    ): "The orchestrator stub raises a bare ValueError; the stubbed session reads cannot raise an absence error.",
    (
        "tests/unit/web/execution/test_service.py",
        "tests.unit.web.execution.test_service.TestWebRuntimeConfigLoading.test_file_backed_template_options_fail_before_runtime_graph",
    ): "Settings validation rejects the file-backed option with a ValueError; the stubbed session reads cannot raise.",
    (
        "tests/unit/web/execution/test_service_lifecycle.py",
        "tests.unit.web.execution.test_service_lifecycle.TestCancelMechanism.test_running_transition_does_not_swallow_non_illegal_value_errors",
    ): "The status stub raises a bare ValueError to prove only the transition subclass is handled.",
    (
        "tests/unit/web/execution/test_service_lifecycle.py",
        "tests.unit.web.execution.test_service_lifecycle.TestCompletionPathExternalCancellation.test_completion_guard_does_not_swallow_non_illegal_value_errors",
    ): "The status stub raises a bare ValueError to prove only the transition subclass is handled.",
    (
        "tests/unit/web/execution/test_service_lifecycle.py",
        "tests.unit.web.execution.test_service_lifecycle.TestPostCompletionExceptionRecovery.test_post_completion_get_run_probe_value_error_propagates",
    ): "The run probe stub raises a hydration ValueError, which must surface as itself.",
}
_FIXTURE_DECORATORS = frozenset({"pytest.fixture", "pytest_asyncio.fixture"})
_ITERATOR_ANNOTATIONS = frozenset(
    {
        "collections.abc.AsyncGenerator",
        "collections.abc.AsyncIterator",
        "collections.abc.Generator",
        "collections.abc.Iterator",
        "typing.AsyncGenerator",
        "typing.AsyncIterator",
        "typing.Generator",
        "typing.Iterator",
    }
)


@dataclass(frozen=True)
class _Site:
    path: str
    function: str
    line: int
    shape: str
    caught: frozenset[str]
    # How control leaves an ``except`` arm: "reraise" (the caught object, unchanged),
    # "replace" (every path raises, but not always the caught object) or "swallow".
    exit: str = "swallow"


def _module(path: Path) -> str:
    parts = path.with_suffix("").parts
    marker = parts.index("src") if "src" in parts else parts.index("tests")
    return ".".join(parts[marker + (1 if parts[marker] == "src" else 0) :])


def _is_test_module(path: Path) -> bool:
    return _module(path).split(".", 1)[0] == "tests"


def _imports(tree: ast.Module, module: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if node.level:
                package = module.rpartition(".")[0]
                for _ in range(node.level - 1):
                    package = package.rpartition(".")[0]
                source: str | None = f"{package}.{node.module}" if node.module else package
            else:
                source = node.module
            if source is None:
                continue
            for item in node.names:
                aliases[item.asname or item.name] = f"{source}.{item.name}"
        elif isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name
    return aliases


def _name(node: ast.expr, imports: dict[str, str], module: str) -> str | None:
    if isinstance(node, ast.Name):
        return imports.get(node.id, f"{module}.{node.id}")
    if isinstance(node, ast.Attribute):
        prefix = _name(node.value, imports, module)
        return f"{prefix}.{node.attr}" if prefix is not None else None
    return None


def _effects(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Visit effects in source order without retaining a visitor class or a list of descendants."""
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        yield from _effects(ast.iter_child_nodes(node))


@dataclass(frozen=True)
class _Function:
    name: str
    module: str
    owner: str | None
    node: ast.FunctionDef | ast.AsyncFunctionDef
    imports: dict[str, str]
    local_types: dict[str, str]
    field_types: dict[str, str]


def _class_bases(tree: ast.Module, module: str) -> dict[str, tuple[str, ...]]:
    """Map each class defined in the module to its import-resolved base classes."""
    imports = _imports(tree, module)
    bases: dict[str, tuple[str, ...]] = {}

    def visit(statements: list[ast.stmt], parent: str) -> None:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                qualified = f"{parent}.{node.name}"
                bases[qualified] = tuple(resolved for base in node.bases if (resolved := _name(base, imports, module)) is not None)
                visit(node.body, qualified)

    visit(tree.body, module)
    return bases


def _fixture_types(tree: ast.Module, module: str) -> dict[str, str]:
    """Map each pytest fixture defined in the module to the class of the value it provides.

    The class comes from the return annotation (the element type of an iterator
    annotation for a yield fixture), else from the constructor call the fixture
    returns or yields, directly or through one local name.
    """
    imports = _imports(tree, module)
    found: dict[str, str] = {}

    def provided(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
        annotation = node.returns
        if isinstance(annotation, ast.Subscript) and _name(annotation.value, imports, module) in _ITERATOR_ANNOTATIONS:
            element = annotation.slice
            annotation = element.elts[0] if isinstance(element, ast.Tuple) and element.elts else element
        if annotation is not None and (resolved := _name(annotation, imports, module)) is not None:
            return resolved
        constructed: dict[str, ast.Call] = {}
        for child in _effects(node.body):
            if isinstance(child, ast.Assign) and isinstance(child.value, ast.Call):
                for target in child.targets:
                    if isinstance(target, ast.Name):
                        constructed[target.id] = child.value
            value = child.value if isinstance(child, (ast.Return, ast.Yield)) else None
            if isinstance(value, ast.Name) and value.id in constructed:
                value = constructed[value.id]
            if isinstance(value, ast.Call) and (resolved := _name(value.func, imports, module)) is not None:
                return resolved
        return None

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                visit(node.body)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                _name(decorator.func if isinstance(decorator, ast.Call) else decorator, imports, module) in _FIXTURE_DECORATORS
                for decorator in node.decorator_list
            ):
                resolved = provided(node)
                if resolved is not None:
                    found[node.name] = resolved

    visit(tree.body)
    return found


def _functions(tree: ast.Module, module: str, fixtures: dict[str, str] | None = None) -> dict[str, _Function]:
    """Index the module's functions; an unannotated parameter named after a fixture takes the fixture's class."""
    imports = _imports(tree, module)
    fixture_types = fixtures or {}

    def visit(statements: list[ast.stmt], parent: str, owner: str | None, field_types: dict[str, str]) -> Iterator[_Function]:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                owned_fields: dict[str, str] = {}
                initializer = next(
                    (item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__"),
                    None,
                )
                if initializer is not None:
                    parameter_types = {
                        arg.arg: resolved
                        for arg in (*initializer.args.posonlyargs, *initializer.args.args, *initializer.args.kwonlyargs)
                        if arg.annotation is not None
                        if (resolved := _name(arg.annotation, imports, module)) is not None
                    }
                    for child in _effects(initializer.body):
                        if isinstance(child, ast.Assign) and isinstance(child.value, ast.Name) and child.value.id in parameter_types:
                            for target in child.targets:
                                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                                    owned_fields[target.attr] = parameter_types[child.value.id]
                yield from visit(node.body, f"{parent}.{node.name}", f"{parent}.{node.name}", owned_fields)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{parent}.{node.name}"
                local_types: dict[str, str] = {}
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    if arg.annotation is not None and (resolved := _name(arg.annotation, imports, module)) is not None:
                        local_types[arg.arg] = resolved
                    elif arg.annotation is None and arg.arg in fixture_types:
                        local_types[arg.arg] = fixture_types[arg.arg]
                for child in _effects(node.body):
                    if (
                        isinstance(child, ast.AnnAssign)
                        and isinstance(child.target, ast.Name)
                        and (resolved := _name(child.annotation, imports, module)) is not None
                    ):
                        local_types[child.target.id] = resolved
                yield _Function(qualified, module, owner, node, imports, local_types, field_types)
                yield from visit(node.body, qualified, owner, field_types)

    return {function.name: function for function in visit(tree.body, module, None, {})}


def _call_target(call: ast.Call, function: _Function, known: set[str]) -> str | None:
    target = call.func
    if isinstance(target, ast.Name):
        imported = _name(target, function.imports, function.module)
        nested = f"{function.name}.{target.id}"
        return nested if nested in known else imported
    if isinstance(target, ast.Attribute):
        if isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name) and target.value.value.id == "self":
            field_type = function.field_types.get(target.value.attr)
            if field_type is not None:
                return f"{field_type}.{target.attr}"
        if isinstance(target.value, ast.Name):
            receiver = target.value.id
            if receiver == "self" and function.owner is not None:
                return f"{function.owner}.{target.attr}"
            if receiver in function.local_types:
                return f"{function.local_types[receiver]}.{target.attr}"
        return _name(target, function.imports, function.module)
    return None


def _function_index(parsed: dict[Path, ast.Module]) -> dict[str, _Function]:
    return {name: fn for path, tree in parsed.items() for name, fn in _functions(tree, _module(path)).items()}


def _reader_effects(function: _Function) -> Iterator[tuple[ast.Call | ast.Raise, frozenset[str]]]:
    """Pair each call or raise with the owned exceptions intercepted by enclosing handlers."""

    def visit(node: ast.AST, blocked: frozenset[str]) -> Iterator[tuple[ast.Call | ast.Raise, frozenset[str]]]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            handled = frozenset(
                error
                for arm in node.handlers
                if _arm_exit(arm) != "reraise"
                for error in _ERRORS
                if error.rsplit(".", 1)[-1] in _caught(arm.type)
            )
            for statement in node.body:
                yield from visit(statement, blocked | handled)
            for child_node in (*node.handlers, *node.orelse, *node.finalbody):
                yield from visit(child_node, blocked)
            return
        if isinstance(node, (ast.Call, ast.Raise)):
            yield node, blocked
        for child in ast.iter_child_nodes(node):
            yield from visit(child, blocked)

    for statement in function.node.body:
        yield from visit(statement, frozenset())


def _ancestors(cls: str, bases: dict[str, tuple[str, ...]]) -> list[str]:
    """Breadth-first base classes of ``cls``, nearest first, each once."""
    order: list[str] = []
    queue = list(bases.get(cls, ()))
    while queue:
        base = queue.pop(0)
        if base in order or base == cls:
            continue
        order.append(base)
        queue.extend(bases.get(base, ()))
    return order


def _raising_functions(
    index: dict[str, _Function],
    *,
    bases: dict[str, tuple[str, ...]] | None = None,
    last_name_fallback: bool = False,
) -> dict[str, frozenset[str]]:
    known = set(index)
    direct: dict[str, set[str]] = {name: set() for name in known}
    edges: dict[str, list[tuple[str, frozenset[str]]]] = {}
    # An inherited method resolves to the nearest base that defines it, so a
    # subclass (a test harness included) dispatches to the owned reader.
    methods: dict[str, set[str]] = {}
    for name in known:
        owner, _, attr = name.rpartition(".")
        methods.setdefault(owner, set()).add(attr)
    for cls in bases or {}:
        for ancestor in _ancestors(cls, bases or {}):
            for attr in methods.get(ancestor, set()):
                alias = f"{cls}.{attr}"
                if alias not in known and alias not in direct:
                    direct[alias] = set()
                    edges[alias] = [(f"{ancestor}.{attr}", frozenset())]
    for name, function in index.items():
        edges[name] = []
        for node, blocked in _reader_effects(function):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                error = _name(node.exc.func, function.imports, function.module)
                if error in _ERRORS and error not in blocked:
                    direct[name].add(error)
            elif isinstance(node, ast.Call) and (target := _call_target(node, function, known)) is not None:
                edges[name].append((target, blocked))
    # An annotated protocol dispatches to the corresponding owned implementation.
    for name in known:
        if ".SessionServiceProtocol." in name:
            implementation = name.replace(".protocol.SessionServiceProtocol.", ".service.SessionServiceImpl.")
            if implementation in known:
                edges[name].append((implementation, frozenset()))
    raising = direct
    while True:
        changed = False
        by_tail: dict[str, set[str]] = {}
        if last_name_fallback:
            for candidate, errors in raising.items():
                by_tail.setdefault(candidate.rsplit(".", 1)[-1], set()).update(errors)
        for name, targets in edges.items():
            for target, blocked in targets:
                available = set(raising.get(target, set()))
                if last_name_fallback:
                    available.update(by_tail.get(target.rsplit(".", 1)[-1], set()))
                available.difference_update(blocked)
                if not available <= raising[name]:
                    raising[name].update(available)
                    changed = True
        if not changed:
            return {name: frozenset(errors) for name, errors in raising.items() if errors}


def _caught(node: ast.expr | None) -> frozenset[str]:
    if node is None:
        return frozenset({"BaseException"})
    if isinstance(node, ast.Tuple):
        return frozenset().union(*(_caught(item) for item in node.elts))
    if isinstance(node, ast.Name):
        return frozenset({node.id})
    if isinstance(node, ast.Attribute):
        return frozenset({node.attr})
    return frozenset()


def _always_reraises(statements: list[ast.stmt]) -> bool:
    """Conservatively accept only control flow that cannot leave a handler normally."""
    if any(isinstance(node, (ast.Return, ast.Break, ast.Continue)) for node in _effects(statements)):
        return False
    for statement in statements:
        if isinstance(statement, ast.Raise):
            return True
        if isinstance(statement, ast.If) and statement.orelse and _always_reraises(statement.body) and _always_reraises(statement.orelse):
            return True
        if isinstance(statement, (ast.Return, ast.Break, ast.Continue)):
            return False
    return False


def _raises_in(statements: list[ast.stmt], *, nested: bool = False) -> list[tuple[ast.Raise, bool]]:
    """Every ``raise`` the statements can run, flagged when it sits inside a nested handler."""
    found: list[tuple[ast.Raise, bool]] = []

    def visit(node: ast.AST, inside_handler: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return
        if isinstance(node, ast.Raise):
            found.append((node, inside_handler))
        for child in ast.iter_child_nodes(node):
            visit(child, inside_handler or isinstance(node, ast.ExceptHandler))

    for statement in statements:
        visit(statement, nested)
    return found


def _arm_exit(arm: ast.ExceptHandler) -> str:
    """Classify how control leaves an ``except`` arm.

    Only a bare ``raise`` at the arm's own level, or ``raise <the caught name>``,
    re-raises the caught object. A bare ``raise`` inside a nested handler
    re-raises that handler's exception, so it counts as a replacement.
    """
    if not _always_reraises(arm.body):
        return "swallow"
    rebound = arm.name is not None and any(
        (isinstance(node, ast.Name) and node.id == arm.name and isinstance(node.ctx, (ast.Store, ast.Del)))
        or (isinstance(node, ast.ExceptHandler) and node.name == arm.name)
        for node in _effects(arm.body)
    )
    for node, inside_handler in _raises_in(arm.body):
        if node.exc is None and not inside_handler:
            continue
        if isinstance(node.exc, ast.Name) and node.exc.id == arm.name and node.cause is None and not rebound:
            continue
        return "replace"
    return "reraise"


def _review_key(path: Path, function: str) -> tuple[str, str]:
    return (str(path.relative_to(_ROOT)) if path.is_relative_to(_ROOT) else str(path), function)


def _raises(
    statements: list[ast.stmt],
    function: _Function,
    raising: dict[str, frozenset[str]],
    known: set[str],
    *,
    last_name_fallback: bool = False,
    raising_tails: frozenset[str] = frozenset(),
) -> bool:
    for node in _effects(statements):
        if (
            isinstance(node, ast.Raise)
            and isinstance(node.exc, ast.Call)
            and _name(node.exc.func, function.imports, function.module) in _ERRORS
        ):
            return True
        if isinstance(node, ast.Call):
            target = _call_target(node, function, known)
            if target is not None and raising.get(target):
                return True
            if last_name_fallback and target is not None and target.rsplit(".", 1)[-1] in raising_tails:
                return True
    return False


@dataclass(frozen=True)
class _Readers:
    known: set[str]
    raising: dict[str, frozenset[str]]
    tails: frozenset[str]

    @classmethod
    def resolve(
        cls, index: dict[str, _Function], bases: dict[str, tuple[str, ...]] | None = None, *, last_name_fallback: bool = False
    ) -> _Readers:
        raising = _raising_functions(index, bases=bases, last_name_fallback=last_name_fallback)
        return cls(set(index) | set(raising), raising, frozenset(name.rsplit(".", 1)[-1] for name in raising))


def _callback_parameters(function: _Function, known: set[str]) -> set[str]:
    """A nominal receiver type is known, but a Callable signature does not identify the implementation.

    A class that is called through its own ``__call__`` is a signature too, in
    particular a callback protocol, so naming one does not end the review.
    """
    args = function.node.args
    return {
        arg.arg
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if arg.arg not in {"self", "cls"} and (arg.arg not in function.local_types or f"{function.local_types[arg.arg]}.__call__" in known)
    }


def _sites(
    path: Path, functions: Iterable[_Function], readers: _Readers, *, last_name_fallback: bool = False
) -> tuple[list[_Site], list[str]]:
    sites: list[_Site] = []
    unresolved: list[str] = []
    known, raising, raising_tails = readers.known, readers.raising, readers.tails
    production = not _is_test_module(path)
    for function in functions:
        for node in _effects(function.node.body):
            if isinstance(node, (ast.Try, ast.TryStar)):
                broad = [arm for arm in node.handlers if _caught(arm.type) & _BROAD]
                if not broad:
                    continue
                named = {
                    error
                    for error in _ERRORS
                    if any(error.rsplit(".", 1)[-1] in _caught(arm.type) for arm in node.handlers[: node.handlers.index(broad[0])])
                }
                if named == _ERRORS:
                    continue
                exits = [(arm, _arm_exit(arm)) for arm in broad]
                changes_error = any(exit_kind != "reraise" for _, exit_kind in exits)
                if changes_error or any("ValueError" in _caught(arm.type) for arm in broad):
                    callbacks = _callback_parameters(function, known) if production and changes_error else set()
                    for call in (child for child in _effects(node.body) if isinstance(child, ast.Call)):
                        if isinstance(call.func, ast.Name) and call.func.id in callbacks:
                            sites.append(_Site(str(path), function.name, call.lineno, "parameter_callback", frozenset()))
                            continue
                        target = _call_target(call, function, known)
                        if target is None or target not in known:
                            spelling = ast.unparse(call.func)
                            if spelling.rsplit(".", 1)[-1] in raising_tails:
                                unresolved.append(f"{path}:{call.lineno} {function.name}: {spelling}")
                if _raises(
                    node.body,
                    function,
                    raising,
                    known,
                    last_name_fallback=last_name_fallback,
                    raising_tails=raising_tails,
                ):
                    for arm, exit_kind in exits:
                        sites.append(_Site(str(path), function.name, arm.lineno, "except", _caught(arm.type), exit_kind))
                    for arm in node.handlers:
                        if any(
                            isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Name)
                            and child.func.id == "isinstance"
                            and len(child.args) >= 2
                            and "ValueError" in _caught(child.args[1])
                            for child in _effects(arm.body)
                        ):
                            sites.append(_Site(str(path), function.name, arm.lineno, "isinstance", frozenset({"ValueError"})))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                candidates = []
                for item in node.items:
                    if not isinstance(item.context_expr, ast.Call):
                        continue
                    target = _name(item.context_expr.func, function.imports, function.module)
                    names = frozenset().union(
                        *(_caught(arg) for arg in item.context_expr.args),
                        *(_caught(keyword.value) for keyword in item.context_expr.keywords if keyword.arg == "expected_exception"),
                    )
                    if target in {"contextlib.suppress", "pytest.raises"} and names & _BROAD:
                        candidates.append(_Site(str(path), function.name, node.lineno, target, names))
                if candidates and _raises(
                    node.body, function, raising, known, last_name_fallback=last_name_fallback, raising_tails=raising_tails
                ):
                    sites.extend(candidates)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"exception_handler", "add_exception_handler"} and node.args and "ValueError" in _caught(node.args[0]):
                    sites.append(_Site(str(path), function.name, node.lineno, "registered_handler", frozenset({"ValueError"})))
    return sites, unresolved


def _test_functions(path: Path, fixtures: dict[Path, dict[str, str]]) -> Iterable[_Function]:
    inherited: dict[str, str] = {}
    for directory in reversed(path.parents):
        conftest = directory / "conftest.py"
        if conftest != path:
            inherited.update(fixtures.get(conftest, {}))
    tree = ast.parse(path.read_text())
    module = _module(path)
    inherited.update(_fixture_types(tree, module))
    return _functions(tree, module, inherited).values()


def _inventory(
    paths: tuple[Path, ...] | None = None, *, last_name_fallback: bool = False, root: Path = _ROOT
) -> tuple[list[_Site], list[str]]:
    if paths is None:
        paths = (*iter_gate_files(root / "src" / "elspeth"), *iter_gate_files(root / "tests"))
    # A test harness can inherit a reader defined in another module. Collect
    # bases globally before resolution, but keep only production functions.
    source: dict[Path, dict[str, _Function]] = {}
    bases: dict[str, tuple[str, ...]] = {}
    fixtures: dict[Path, dict[str, str]] = {}
    unique_paths = dict.fromkeys(paths)
    for path in unique_paths:
        tree = ast.parse(path.read_text())
        module = _module(path)
        bases.update(_class_bases(tree, module))
        if path.name == "conftest.py":
            fixtures[path] = _fixture_types(tree, module)
        if not _is_test_module(path):
            source[path] = _functions(tree, module)
        del tree
    readers = _Readers.resolve(
        {name: fn for functions in source.values() for name, fn in functions.items()}, bases, last_name_fallback=last_name_fallback
    )
    sites: list[_Site] = []
    unresolved: list[str] = []
    for path in unique_paths:
        found, unknown = _sites(
            path,
            source.pop(path).values() if path in source else _test_functions(path, fixtures),
            readers,
            last_name_fallback=last_name_fallback,
        )
        sites.extend(found)
        unresolved.extend(unknown)
    return sites, unresolved


@dataclass(frozen=True)
class _Findings:
    unsafe: list[tuple[str, str, int, str]]
    stale_callbacks: set[tuple[str, str]]
    unexpected_unresolved: set[tuple[str, str]]
    stale_unresolved: set[tuple[str, str]]
    stale_replacements: set[tuple[str, str]]
    stale_test_value_errors: set[tuple[str, str]]


def _gate_findings(
    sites: list[_Site],
    unresolved: list[str],
    reviewed: dict[tuple[str, str], str],
    *,
    callbacks: dict[tuple[str, str], str] | None = None,
    replacements: dict[tuple[str, str], str] | None = None,
    test_value_errors: dict[tuple[str, str], str] | None = None,
) -> _Findings:
    """Judge an inventory against the reviewed lists.

    Production: a ValueError catch around a reader always fails; a broad arm
    fails when it swallows, and when it raises anything but the caught object
    unless its file and function are a reviewed replacement. An unresolved
    parameter call under a swallowing or translating arm needs its own review. Tests: a
    ValueError catch around a reader fails unless reviewed as expecting an
    unrelated ValueError. Every list fails on an entry that no longer matches.
    """
    reviewed_callbacks = callbacks or {}
    reviewed_replacements = replacements or {}
    reviewed_test_value_errors = test_value_errors or {}
    for reasons in (reviewed, reviewed_callbacks, reviewed_replacements, reviewed_test_value_errors):
        assert all(reason.strip() for reason in reasons.values())
    unsafe: list[tuple[str, str, int, str]] = []
    callback_keys: set[tuple[str, str]] = set()
    replacing: set[tuple[str, str]] = set()
    test_value_error_keys: set[tuple[str, str]] = set()
    for site in sites:
        key = _review_key(Path(site.path), site.function)
        if site.shape == "parameter_callback":
            callback_keys.add(key)
            if key not in reviewed_callbacks:
                unsafe.append((site.path, site.function, site.line, site.shape))
            continue
        if _is_test_module(Path(site.path)):
            if "ValueError" in site.caught:
                test_value_error_keys.add(key)
                if key not in reviewed_test_value_errors:
                    unsafe.append((site.path, site.function, site.line, site.shape))
            continue
        broad = site.caught & {"Exception", "BaseException"}
        if broad and site.exit == "replace":
            replacing.add(key)
        if (
            "ValueError" in site.caught
            or (broad and site.exit == "swallow")
            or (broad and site.exit == "replace" and key not in reviewed_replacements)
        ):
            unsafe.append((site.path, site.function, site.line, site.shape))
    observed = {_review_key(Path(site.split(":", 1)[0]), site.split(" ", 1)[1].split(": ", 1)[0]) for site in unresolved}
    return _Findings(
        unsafe=unsafe,
        stale_callbacks=reviewed_callbacks.keys() - callback_keys,
        unexpected_unresolved=observed - reviewed.keys(),
        stale_unresolved=reviewed.keys() - observed,
        stale_replacements=reviewed_replacements.keys() - replacing,
        stale_test_value_errors=reviewed_test_value_errors.keys() - test_value_error_keys,
    )


def test_inventory_controls(tmp_path: Path) -> None:
    source = _ROOT / "src/elspeth/web/sessions/routes/_helpers.py"
    original = source.read_text()
    assert 'except ValueError:\n        raise HTTPException(status_code=404, detail="Session not found")' not in original
    reverted = original.replace(
        'except SessionNotFoundError:\n        raise HTTPException(status_code=404, detail="Session not found")',
        'except ValueError:\n        raise HTTPException(status_code=404, detail="Session not found")',
        1,
    )
    assert reverted != original
    fixture = tmp_path / "src/elspeth/web/sessions/routes/_helpers.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(reverted)
    parsed = ast.parse(reverted)
    related = {
        fixture: parsed,
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }
    readers = _Readers.resolve(_function_index(related))
    hits, _ = _sites(fixture, _functions(parsed, _module(fixture)).values(), readers)
    assert any(site.function.endswith("._verify_session_ownership") and "ValueError" in site.caught for site in hits)
    fixture.write_text(original)
    hits, _ = _sites(fixture, _functions(ast.parse(original), _module(fixture)).values(), readers)
    assert not any(site.function.endswith("._verify_session_ownership") and "ValueError" in site.caught for site in hits)
    blob_source = _ROOT / "src/elspeth/web/blobs/routes.py"
    blob_tree = ast.parse(blob_source.read_text())
    miss, _ = _sites(blob_source, _functions(blob_tree, _module(blob_source)).values(), readers)
    assert not any(site.function.endswith(".create_blob_upload") and "ValueError" in site.caught for site in miss)


def test_gate_detects_new_value_error_arm_around_owned_read(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/web/blobs/routes.py"
    fixture.parent.mkdir(parents=True)
    original = (_ROOT / "src/elspeth/web/blobs/routes.py").read_text()
    fixture.write_text(
        original + "\n\ndef new_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n"
        "        return service.get_session(session_id)\n"
        "    except ValueError:\n"
        "        return None\n"
    )
    related = {
        fixture: ast.parse(fixture.read_text()),
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }
    readers = _Readers.resolve(_function_index(related))
    hits, unresolved = _sites(fixture, _functions(related[fixture], _module(fixture)).values(), readers)
    assert not any("new_reader:" in site for site in unresolved)
    planted = [(site.function, site.shape, site.caught) for site in hits if site.function.endswith(".new_reader")]
    assert planted == [("elspeth.web.blobs.routes.new_reader", "except", frozenset({"ValueError"}))]
    unsafe = _gate_findings(hits, unresolved, {}).unsafe
    assert any(function.endswith(".new_reader") for _, function, _, _ in unsafe)
    fixture.write_text(original)
    clean_hits, clean_unresolved = _sites(fixture, _functions(ast.parse(original), _module(fixture)).values(), readers)
    assert not any(site.function.endswith(".new_reader") for site in clean_hits)
    assert _gate_findings(clean_hits, clean_unresolved, {}).unsafe == []


def test_gate_detects_swallowing_broad_arm_and_unresolved_receiver(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/web/blobs/routes.py"
    fixture.parent.mkdir(parents=True)
    original = (_ROOT / "src/elspeth/web/blobs/routes.py").read_text()
    related = {
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }

    def scan(text: str) -> tuple[list[_Site], list[str]]:
        fixture.write_text(text)
        parsed = ast.parse(text)
        index = _function_index({**related, fixture: parsed})
        return _sites(fixture, _functions(parsed, _module(fixture)).values(), _Readers.resolve(index))

    broad, broad_unresolved = scan(
        original + "\n\ndef broad_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except Exception:\n        return None\n"
    )
    assert any(site.function.endswith(".broad_reader") and site.exit == "swallow" for site in broad)
    broad_unsafe = _gate_findings(broad, broad_unresolved, {}).unsafe
    assert any(function.endswith(".broad_reader") for _, function, _, _ in broad_unsafe)
    _, unresolved = scan(
        original + "\n\ndef unresolved_reader(receiver, run_id):\n"
        "    try:\n        return receiver.get_run(run_id)\n"
        "    except ValueError:\n        return None\n"
    )
    assert any(".unresolved_reader:" in site for site in unresolved)
    planted_key = _review_key(fixture, "elspeth.web.blobs.routes.unresolved_reader")
    assert planted_key in _gate_findings([], unresolved, {}).unexpected_unresolved
    clean, clean_unresolved = scan(original)
    assert not any(site.function.endswith((".broad_reader", ".unresolved_reader")) for site in clean)
    assert not any(".unresolved_reader:" in site for site in clean_unresolved)
    clean_findings = _gate_findings(clean, clean_unresolved, {planted_key: "reviewed receiver"})
    assert clean_findings.unsafe == []
    assert clean_findings.stale_unresolved == {planted_key}


def test_gate_requires_a_live_review_for_a_parameter_callback(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/probe.py"
    fixture.parent.mkdir(parents=True)
    key = _review_key(fixture, "elspeth.probe.consume")
    fixture.write_text("def consume(reader):\n    try:\n        return reader()\n    except Exception:\n        return None\n")
    sites, unresolved = _inventory((fixture,))
    assert _gate_findings(sites, unresolved, {}).unsafe == [(*key, 3, "parameter_callback")]
    reviewed = {key: "The diagnostic reader may fail without invalidating the main operation."}
    listed = _gate_findings(sites, unresolved, {}, callbacks=reviewed)
    assert not listed.unsafe and not listed.stale_callbacks
    fixture.write_text("def consume(reader):\n    return reader()\n")
    clean = _gate_findings(*_inventory((fixture,)), {}, callbacks=reviewed)
    assert not clean.unsafe and clean.stale_callbacks == {key}
    # A separate receiver review for this same function cannot keep a removed callback review alive.
    fixture.write_text(
        "from elspeth.web.sessions.protocol import RunNotFoundError\n"
        "def get_run(): raise RunNotFoundError()\n"
        "def consume(service):\n    try: service.get_run()\n    except Exception: pass\n"
    )
    receiver = _gate_findings(*_inventory((fixture,)), {key: "Unrelated receiver."}, callbacks=reviewed)
    assert not receiver.unexpected_unresolved and not receiver.stale_unresolved
    assert receiver.stale_callbacks == {key}


def test_gate_checks_parameter_callback_handlers_and_scope(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/probe.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(
        "from collections.abc import Callable\n"
        "def reader(): pass\n"
        "def shadowed(reader, /):\n    try: reader()\n    except: pass\n"
        "def signature(callback: Callable[[], int]):\n    try: callback()\n    except ValueError: pass\n"
        "class CallbackProtocol:\n    def __call__(self): ...\n"
        "def protocol(callback: CallbackProtocol):\n    try: callback()\n    except Exception: pass\n"
        "class KnownReader:\n    def read(self): ...\n"
        "def nominal(callback: KnownReader):\n    try: callback()\n    except Exception: pass\n"
        "async def translated(*, reader):\n    try: await reader()\n    except (KeyError, BaseException): raise RuntimeError()\n"
        "def grouped(reader):\n    try: reader()\n    except* Exception: pass\n"
        "def partial(reader):\n    try: reader()\n    except Exception:\n        if done: return\n        raise\n"
        "def exact(reader):\n    try: reader()\n    except Exception as exc:\n        if done: raise exc\n        else: raise\n"
        "def unrelated(reader):\n    try: reader()\n    except KeyError: pass\n"
        "def global_call():\n    try: reader()\n    except Exception: pass\n"
        "def receiver(reader):\n    try: reader.read()\n    except Exception: pass\n"
    )
    test = tmp_path / "tests/test_probe.py"
    test.parent.mkdir()
    test.write_text("def test_read(reader):\n    try: reader()\n    except Exception: pass\n")
    findings = _gate_findings(*_inventory((fixture, test)), {})
    assert {name for _, name, _, _ in findings.unsafe} == {
        "elspeth.probe.shadowed",
        "elspeth.probe.signature",
        "elspeth.probe.protocol",
        "elspeth.probe.translated",
        "elspeth.probe.grouped",
        "elspeth.probe.partial",
    }
    assert not findings.unexpected_unresolved


def test_gate_requires_exact_rethrow_of_the_original_reader_error(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/probe.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(
        "from elspeth.web.sessions.protocol import RunNotFoundError\n"
        "def read(): raise RunNotFoundError()\n"
        "def chained():\n    try: read()\n    except Exception as exc: raise exc from None\n"
        "def rebound():\n    try: read()\n    except Exception as exc:\n        exc = RuntimeError()\n        raise exc\n"
        "def nested():\n    try: read()\n    except Exception as exc:\n"
        "        try: cleanup()\n        except Exception as exc: raise exc\n        raise\n"
        "def partial():\n    try: read()\n    except Exception as exc:\n        if done: return\n        raise exc\n"
        "def exact():\n    try: read()\n    except Exception as exc:\n        if done: raise\n        else: raise exc\n"
    )
    findings = _gate_findings(*_inventory((fixture,)), {})
    assert {name for _, name, _, _ in findings.unsafe} == {
        "elspeth.probe.chained",
        "elspeth.probe.rebound",
        "elspeth.probe.nested",
        "elspeth.probe.partial",
    }


def test_gate_rejects_stale_reviewed_unresolved_entry() -> None:
    findings = _gate_findings([], [], {("src/elspeth/web/absent.py", "absent.reader"): "reviewed receiver"})
    assert not findings.unexpected_unresolved
    assert findings.stale_unresolved == {("src/elspeth/web/absent.py", "absent.reader")}


def test_gate_rejects_broad_arm_that_replaces_the_caught_exception(tmp_path: Path) -> None:
    """A broad arm around a reader that raises a new exception turns a corrupt row into that exception."""
    fixture = tmp_path / "src/elspeth/web/blobs/routes.py"
    fixture.parent.mkdir(parents=True)
    original = (_ROOT / "src/elspeth/web/blobs/routes.py").read_text()
    related = {
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }

    def scan(text: str) -> list[_Site]:
        fixture.write_text(text)
        parsed = ast.parse(text)
        index = _function_index({**related, fixture: parsed})
        return _sites(fixture, _functions(parsed, _module(fixture)).values(), _Readers.resolve(index))[0]

    def exits(sites: list[_Site], suffix: str) -> list[str]:
        return [site.exit for site in sites if site.function.endswith(suffix)]

    planted = scan(
        original + "\n\ndef translated_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except Exception:\n        raise HTTPException(status_code=404)\n"
        "\n\ndef nested_bare_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except Exception:\n"
        "        try:\n            service.get_session(session_id)\n"
        "        except Exception:\n            raise\n"
        "        raise\n"
        "\n\ndef reraising_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except Exception as failure:\n        raise failure\n"
        "\n\ndef bare_reraising_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except BaseException:\n        raise\n"
    )
    assert exits(planted, ".translated_reader") == ["replace"]
    # The outer arm re-raises the inner handler's exception; the inner arm itself re-raises.
    assert exits(planted, ".nested_bare_reader") == ["replace", "reraise"]
    assert exits(planted, ".reraising_reader") == ["reraise"]
    assert exits(planted, ".bare_reraising_reader") == ["reraise"]
    unsafe = {function.rsplit(".", 1)[-1] for _, function, _, _ in _gate_findings(planted, [], {}).unsafe}
    assert unsafe == {"translated_reader", "nested_bare_reader"}

    translated_key = _review_key(fixture, "elspeth.web.blobs.routes.translated_reader")
    nested_key = _review_key(fixture, "elspeth.web.blobs.routes.nested_bare_reader")
    reviewed = {translated_key: "reviewed replacement", nested_key: "reviewed replacement"}
    assert _gate_findings(planted, [], {}, replacements=reviewed).unsafe == []

    clean = scan(original)
    assert not any(site.function.endswith("_reader") for site in clean)
    clean_findings = _gate_findings(clean, [], {}, replacements=reviewed)
    assert clean_findings.unsafe == []
    assert clean_findings.stale_replacements == {translated_key, nested_key}


def test_gate_rejects_value_error_test_catch_around_resolved_reader(tmp_path: Path) -> None:
    """A test expecting ValueError from a typed-absence reader pins the conflation the class fix removed."""
    fixture = tmp_path / "tests/unit/web/sessions/test_planted_reader.py"
    fixture.parent.mkdir(parents=True)
    unrelated = "def test_unrelated_value_error():\n    with pytest.raises(ValueError):\n        int('not a number')\n"
    clean_text = (
        "import pytest\n"
        "from elspeth.web.sessions.service import SessionServiceImpl\n\n\n"
        "class _Harness(SessionServiceImpl):\n    pass\n\n\n"
        "@pytest.fixture\n"
        "def service(engine):\n    return _Harness(engine)\n\n\n" + unrelated
    )
    planted_text = clean_text + (
        "\n\nasync def test_missing_run(service, run_id):\n"
        "    with pytest.raises(ValueError, match='not found'):\n"
        "        await service.get_run(run_id)\n"
        "\n\nasync def test_missing_session(service, session_id):\n"
        "    try:\n        await service.get_session(session_id)\n"
        "    except (KeyError, ValueError):\n        return\n"
    )
    related = {
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }
    index = _function_index(related)

    def scan(text: str) -> tuple[list[_Site], list[str]]:
        fixture.write_text(text)
        parsed = ast.parse(text)
        readers = _Readers.resolve(index, bases=_class_bases(parsed, _module(fixture)))
        return _sites(fixture, _test_functions(fixture, {}), readers)

    planted, planted_unresolved = scan(planted_text)
    planted_unsafe = {function.rsplit(".", 1)[-1] for _, function, _, _ in _gate_findings(planted, planted_unresolved, {}).unsafe}
    assert planted_unsafe == {"test_missing_run", "test_missing_session"}

    reviewed_key = _review_key(fixture, "tests.unit.web.sessions.test_planted_reader.test_missing_run")
    reviewed = {reviewed_key: "expects an unrelated ValueError"}
    still_unsafe = _gate_findings(planted, planted_unresolved, {}, test_value_errors=reviewed).unsafe
    assert {function.rsplit(".", 1)[-1] for _, function, _, _ in still_unsafe} == {"test_missing_session"}

    clean, clean_unresolved = scan(clean_text)
    assert not any(site.function.endswith(("test_missing_run", "test_missing_session", "test_unrelated_value_error")) for site in clean)
    clean_findings = _gate_findings(clean, clean_unresolved, {}, test_value_errors=reviewed)
    assert clean_findings.unsafe == []
    assert clean_findings.stale_test_value_errors == {reviewed_key}


def test_inventory_releases_test_trees_and_resolves_inherited_fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither pass should retain the previous test's functions to resolve later fixtures."""
    reader = tmp_path / "src/elspeth/reader.py"
    reader.parent.mkdir(parents=True)
    reader.write_text(
        "from elspeth.web.sessions.protocol import RunNotFoundError\nclass Reader:\n    def read(self):\n        raise RunNotFoundError()\n"
    )
    tests = tmp_path / "tests"
    nested = tests / "nested"
    nested.mkdir(parents=True)
    parent = tests / "conftest.py"
    parent.write_text("import pytest\n@pytest.fixture\ndef service() -> object:\n    return object()\n")
    child = nested / "conftest.py"
    child.write_text(
        "import pytest\nfrom elspeth.reader import Reader\n"
        "class Harness(Reader):\n    pass\n"
        "@pytest.fixture\ndef service():\n    return Harness()\n"
    )
    probe = nested / "test_read.py"
    body = "import pytest\ndef test_read(service):\n    with pytest.raises(ValueError):\n        service.read()\n"
    probe.write_text(body)
    shadow = nested / "test_shadow.py"
    shadow.write_text(body + "@pytest.fixture\ndef service() -> object:\n    return object()\n")
    parse = ast.parse
    previous: weakref.ReferenceType[ast.stmt] | None = None

    def observe(source: str) -> ast.Module:
        nonlocal previous
        if previous is not None:
            assert previous() is None, "the preceding test function is still retained"
        tree = parse(source)
        if source.startswith(body):
            previous = weakref.ref(tree.body[1])
        return tree

    with monkeypatch.context() as scoped:
        scoped.setattr(ast, "parse", observe)
        sites, unresolved = _inventory((probe, shadow, parent, child, reader))
    assert previous is not None and previous() is None
    assert _gate_findings(sites, unresolved, {}).unsafe == [(str(probe), "tests.nested.test_read.test_read", 3, "pytest.raises")]

    # Default discovery must resolve the same reader through both roots,
    # without parsing unrelated Python files in excluded directories.
    for directory in (reader.parent / ".venv", tests / ".worktrees"):
        directory.mkdir()
        (directory / "excluded.py").write_text("not valid python!")
    discovered, unknown = _inventory(root=tmp_path)
    assert (discovered, unknown) == (sites, unresolved)


@pytest.mark.parametrize("error_type", (SessionNotFoundError, CompositionStateNotFoundError, RunNotFoundError))
def test_absence_errors_do_not_inherit_value_error(error_type: type[Exception]) -> None:
    assert not issubclass(error_type, ValueError), error_type.__name__


def test_stored_read_handlers_do_not_catch_value_error() -> None:
    sites, unresolved = _inventory()
    findings = _gate_findings(
        sites,
        unresolved,
        _REVIEWED_UNRESOLVED,
        callbacks=_REVIEWED_CALLBACKS,
        replacements=_REVIEWED_REPLACEMENTS,
        test_value_errors=_REVIEWED_TEST_VALUE_ERRORS,
    )
    groups = {
        "unsafe": sorted(findings.unsafe),
        "stale_callbacks": sorted(findings.stale_callbacks),
        "unexpected_unresolved": sorted(findings.unexpected_unresolved),
        "stale_unresolved": sorted(findings.stale_unresolved),
        "stale_replacements": sorted(findings.stale_replacements),
        "stale_test_value_errors": sorted(findings.stale_test_value_errors),
    }
    assert not any(groups.values()), "\n".join(f"{group}: {entry!r}" for group, entries in groups.items() for entry in entries)


def test_diagnostics_require_an_admission_and_this_runs_registration(tmp_path: Path) -> None:
    from elspeth.contracts.payload_identity import PayloadLedgerError
    from elspeth.contracts.payload_store import IntegrityError
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.payload_ledger.binding import PayloadBindingError
    from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore, run_requires_payload_binding
    from tests.helpers.payload_writes import _leader

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'diagnostic.db'}") as db:
        with pytest.raises(PayloadBindingError):
            run_requires_payload_binding(db, "absent")
        owner, _ = _leader(db, tmp_path)
        digest = owner.store(b"owner")
        reader = DiagnosticPayloadStore(db, tmp_path / "payload", run_id=owner.run_id)
        assert run_requires_payload_binding(db, owner.run_id)
        assert reader.retrieve(digest) == b"owner"
        other, _ = _leader(db, tmp_path, run_id="different")
        with pytest.raises(IntegrityError, match="Missing payload registration"):
            DiagnosticPayloadStore(db, tmp_path / "payload", run_id=other.run_id).exists(digest)
        with pytest.raises(PayloadLedgerError, match="Invalid payload digest"):
            reader.retrieve(digest.upper())
