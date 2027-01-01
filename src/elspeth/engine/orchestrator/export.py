"""Post-run audit export functions.

This module handles:
- Exporting the Landscape audit trail to JSON or CSV format after run completion

The export functions support two modes:
- JSON format: All records written to a single sink (handles heterogeneous records)
- CSV format: Separate files per record type (CSV requires homogeneous schemas)

Resume schema reconstruction lives in schema_reconstruction.py. This module
keeps compatibility re-exports for older import paths.

IMPORTANT: Import Cycle Prevention
----------------------------------
This module uses TYPE_CHECKING for imports that would cause cycles.
LandscapeDB is typed but imported conditionally to avoid circular imports.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from elspeth.contracts import SinkProtocol
    from elspeth.contracts.audit import Run, SinkEffect
    from elspeth.contracts.audit_export import AuditExportContentStore, AuditExportContentStoreResolver
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.payload_identity import PayloadBinding
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.sink_effects import SinkEffectRuntimeBinding
    from elspeth.core.config import ElspethSettings
    from elspeth.core.landscape import LandscapeDB
    from elspeth.core.landscape.factory import RecorderFactory

from elspeth.contracts import Determinism
from elspeth.contracts.checkpoint import ResumeCheck, ResumeRefusalCause
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.engine.orchestrator.schema_reconstruction import (
    _create_schema_model as _create_schema_model,
)
from elspeth.engine.orchestrator.schema_reconstruction import (
    _json_schema_to_python_type as _json_schema_to_python_type,
)
from elspeth.engine.orchestrator.schema_reconstruction import (
    _model_name_for_field as _model_name_for_field,
)
from elspeth.engine.orchestrator.schema_reconstruction import (
    reconstruct_schema_from_json as reconstruct_schema_from_json,
)


def prepare_audit_export_binding(
    settings: ElspethSettings,
    sink_factory: Callable[[str], SinkEffectRuntimeBinding],
) -> tuple[SinkEffectRuntimeBinding, object]:
    """Construct and admit the exact delayed sink before export mutations."""
    from elspeth.contracts.sink_effects import AuditExportFormat, SinkEffectInputKind
    from elspeth.engine.orchestrator.preflight import (
        validate_audit_export_sink_type_capability,
        validate_pipeline_sink_effect_capabilities,
    )

    sink_name = settings.landscape.export.sink
    if sink_name is None:
        raise ValueError("Export sink name is None")
    # This precedes sink admission and snapshot I/O. Fresh CLI runs validate
    # earlier, before run start; direct and resume callers still fail closed.
    settings.landscape.export.public_snapshot_config()
    binding = sink_factory(sink_name)
    try:
        sink_name, sink, modes = _validate_audit_export_binding_provenance(settings, binding)
        admission = validate_pipeline_sink_effect_capabilities(
            {sink_name: sink},
            configured_modes=modes,
            required_input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT,
        )
        export_format = AuditExportFormat(settings.landscape.export.format)
        validate_audit_export_sink_type_capability(type(sink), export_format)
    except BaseException:
        _close_failed_export_binding(binding)
        raise
    return binding, admission


def _close_failed_export_binding(binding: SinkEffectRuntimeBinding | None) -> None:
    """Release a constructed sink while preserving the export failure."""
    from elspeth.contracts.sink_effects import SinkEffectRuntimeBinding
    from elspeth.engine._best_effort import best_effort

    if type(binding) is SinkEffectRuntimeBinding:
        with best_effort("Close failed audit export sink"):
            cast("SinkProtocol", binding.sink).close()


def _probe_audit_export_publication(
    settings: ElspethSettings,
    *,
    binding: SinkEffectRuntimeBinding,
) -> None:
    """Run the sole bounded non-declarative export probe before snapshot I/O."""
    from elspeth.contracts.errors import SinkEffectCapabilityError
    from elspeth.contracts.sink_effects import AuditExportFormat
    from elspeth.engine.orchestrator.preflight import validate_audit_export_sink_type_capability

    sink = cast("SinkProtocol", binding.sink)
    export_format = AuditExportFormat(settings.landscape.export.format)
    validate_audit_export_sink_type_capability(type(sink), export_format)
    if export_format is not AuditExportFormat.CSV:
        return
    publication_preflight = binding.audit_export_publication_preflight
    if publication_preflight is None:
        raise SinkEffectCapabilityError("CSV audit export requires a runtime-bound publication preflight")
    publication_preflight()


def _validate_audit_export_binding_provenance(
    settings: ElspethSettings,
    binding: SinkEffectRuntimeBinding,
) -> tuple[str, SinkProtocol, Mapping[str, str]]:
    """Bind one delayed-export runtime binding to its exact settings authority."""
    from elspeth.engine.orchestrator.preflight import (
        SinkEffectExecutionPurpose,
        SinkEffectRuntimeBinding,
        sink_effect_modes_from_runtime_bindings,
    )

    sink_name = settings.landscape.export.sink
    if sink_name is None:
        raise ValueError("Export sink name is None")
    if type(binding) is not SinkEffectRuntimeBinding:
        raise TypeError("Audit export sink factory must return an exact SinkEffectRuntimeBinding")
    sink = cast("SinkProtocol", binding.sink)
    modes = sink_effect_modes_from_runtime_bindings(
        {sink_name: sink},
        {sink_name: binding},
        purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT,
        configured_options={sink_name: settings.sinks[sink_name].options},
    )
    return sink_name, sink, modes


def export_landscape(
    db: LandscapeDB,
    run_id: str,
    settings: ElspethSettings,
    sink_factory: Callable[[str], SinkEffectRuntimeBinding],
    *,
    payload_store: PayloadStore,
    audit_export_content_store: AuditExportContentStore,
    audit_export_content_store_resolver: AuditExportContentStoreResolver,
    worker_id: str,
    coordination_token: CoordinationToken,
    prepared_binding: SinkEffectRuntimeBinding | None = None,
    sink_effect_admission: object | None = None,
    check_export_authority: Callable[[], None] | None = None,
) -> None:
    """Export audit trail to configured sink after run completion.

    ``coordination_token`` is the seat the caller holds on ``run_id`` — the
    run's leader token from the export phase, or the export seat a resume
    takes (ADR-048 §4) — and every durable sink-effect write fences on it.

    For JSON format: writes all records to a single sink (records are
    heterogeneous but JSON handles that naturally).

    For CSV format: writes separate files per record_type to a directory,
    since CSV requires homogeneous schemas per file.

    Args:
        db: LandscapeDB instance for reading audit data
        run_id: The completed run ID
        settings: Full settings containing export configuration
        sink_factory: Creates a fresh, unstarted sink instance by name.
            The export path needs its own sink instance because the
            pipeline's sinks have already completed their lifecycle.

    Raises:
        ValueError: If signing is requested but the environment variable named
                   by landscape.export.signing_secret_ref is missing or blank,
                   or if sink_factory raises for the configured sink name
    """
    try:
        from elspeth.contracts.audit_export import AuditExportContentStoreResolver
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.engine.orchestrator.audit_export_effects import execute_audit_export_effect, prepare_audit_export_snapshot

        export_config = settings.landscape.export
        if not export_config.enabled:
            raise ValueError("audit export is not enabled in settings")
        export_config.public_snapshot_config()

        if type(worker_id) is not str or not worker_id.strip():
            raise ValueError("audit export worker_id must be a non-empty exact string")
        # ADR-048 §2: the snapshot registry write is fenced against the seat this
        # token names, so a run_id that is not the token's run would fence one run
        # and write another. Fail closed before any export effect.
        if run_id != coordination_token.run_id:
            raise ValueError(f"audit export for run {run_id!r} attempted under a leader token for run {coordination_token.run_id!r}")

        # No isinstance gate on AuditExportContentStore: it is a runtime_checkable
        # Protocol, so the check admits any object carrying the right attribute names
        # and rejects honest dynamic-attribute ones (ADR-032 rule 3). The binding
        # controls are this durability proof, the resolver's own identifier and
        # namespace assertions in register(), and the two equality checks below that
        # bind the resolved store to the configured content_store policy. The
        # resolver argument keeps its type test because
        # AuditExportContentStoreResolver is a concrete class ELSPETH owns.
        if not audit_export_content_store.is_durable():
            raise ValueError("audit_export_content_store must prove durability")
        if type(audit_export_content_store_resolver) is not AuditExportContentStoreResolver:
            raise TypeError("audit_export_content_store_resolver must be exact AuditExportContentStoreResolver")
        audit_export_content_store_resolver.register(audit_export_content_store)
        configured_store = export_config.content_store
        if configured_store is None:
            raise ValueError("audit export requires an explicit durable content_store policy")
        if audit_export_content_store.content_store_id != configured_store.content_store_id:
            raise ValueError("resolved audit_export_content_store ID does not match configured content_store_id")
        if audit_export_content_store.namespace != configured_store.namespace:
            raise ValueError("resolved audit_export_content_store namespace does not match configured namespace")

        from elspeth.contracts.sink_effects import SinkEffectInputKind
        from elspeth.engine.orchestrator.preflight import require_sink_effect_admission

        if prepared_binding is None:
            prepared_binding, sink_effect_admission = prepare_audit_export_binding(settings, sink_factory)
        sink_name, sink, modes = _validate_audit_export_binding_provenance(settings, prepared_binding)
        require_sink_effect_admission(
            {sink_name: sink},
            configured_modes=modes,
            required_input_kind=SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT,
            admission=sink_effect_admission,
        )
        if check_export_authority is not None:
            check_export_authority()
        _probe_audit_export_publication(settings, binding=prepared_binding)

        # Get signing key from environment if signing enabled
        signing_key: bytes | None = None
        if export_config.sign:
            signing_secret_ref = export_config.signing_secret_ref
            if signing_secret_ref is None:
                raise ValueError("hmac_sha256 export requires an explicit signing_secret_ref")
            from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
            from elspeth.core.ids import generate_id
            from elspeth.core.landscape.secret_use_repository import SecretUseRepository
            from elspeth.core.security.secret_audit import SecretAccessRecorder

            secret_recorder = SecretAccessRecorder(
                SecretUseRepository(db),
                SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind="run", run_id=run_id),
            )
            secret_attempt = secret_recorder.begin(SecretDeclaration(env_var_name=signing_secret_ref, source="env"))
            try:
                key_str = os.environ[signing_secret_ref]
            except KeyError as exc:
                secret_attempt.failure("not_found", source="env")
                raise ValueError(f"{signing_secret_ref} environment variable required for signed export") from exc
            if not key_str.strip():
                secret_attempt.failure("not_found", source="env")
                raise ValueError(f"{signing_secret_ref} environment variable required for signed export")
            secret_attempt.success(source="env")
            signing_key = key_str.encode("utf-8")

        snapshot = prepare_audit_export_snapshot(
            db,
            coordination_token=coordination_token,
            config=export_config,
            signing_key=signing_key,
            content_store=audit_export_content_store,
            content_store_resolver=audit_export_content_store_resolver,
            check_export_authority=check_export_authority,
        )

        sink.node_id = f"export:{sink_name}"

        from elspeth.contracts import NodeType
        from elspeth.contracts.errors import AuditIntegrityError
        from elspeth.contracts.schema import SchemaConfig
        from elspeth.core.canonical import canonical_json, stable_hash
        from elspeth.core.config import sanitize_node_config_for_audit, sink_effect_target_config

        # Snapshot first: export audit rows can never recurse into their own bytes.
        factory = RecorderFactory(db, payload_store=payload_store)
        # Export-node registration is idempotent (elspeth-08350558e6): the node id
        # is deterministic (``export:<sink>``), so a retry after a failed or lost
        # publication response finds the row a prior attempt registered. Reuse it
        # so the retry reaches SinkEffectCoordinator reconciliation of the durable
        # effect instead of crashing on the nodes composite primary key. Fail
        # closed if the registered provenance is not exactly what this attempt
        # would register. A partial identity match would let a changed retry run
        # under stale audit attribution.
        existing_node = factory.data_flow.get_node(sink.node_id, run_id)
        if existing_node is None:
            if check_export_authority is not None:
                check_export_authority()
            factory.data_flow.register_node(
                coordination_token=coordination_token,
                node_id=sink.node_id,
                plugin_name=sink.name,
                node_type=NodeType.SINK,
                plugin_version=sink.plugin_version,
                config=dict(sink.config),
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                determinism=Determinism.IO_WRITE,
                source_file_hash=sink.source_file_hash,
            )
        else:
            audit_safe_config = sanitize_node_config_for_audit(dict(sink.config), plugin_name=sink.name)
            provenance_fields = (
                ("plugin_name", existing_node.plugin_name, sink.name),
                ("node_type", existing_node.node_type, NodeType.SINK),
                ("plugin_version", existing_node.plugin_version, sink.plugin_version),
                ("determinism", existing_node.determinism, Determinism.IO_WRITE),
                ("config_hash", existing_node.config_hash, stable_hash(audit_safe_config)),
                ("config_json", existing_node.config_json, canonical_json(audit_safe_config)),
                ("source_file_hash", existing_node.source_file_hash, sink.source_file_hash),
                ("sequence_in_pipeline", existing_node.sequence_in_pipeline, None),
                ("schema_mode", existing_node.schema_mode, "observed"),
                ("schema_fields", existing_node.schema_fields, None),
            )
            divergent_fields = [field_name for field_name, observed, expected in provenance_fields if observed != expected]
            if divergent_fields:
                raise AuditIntegrityError(
                    f"audit export node {sink.node_id!r} for run {run_id!r} is already registered "
                    f"with divergent provenance fields {divergent_fields!r}; refusing to reuse it for export sink {sink.name!r}"
                )
        execute_audit_export_effect(
            factory=factory,
            snapshot=snapshot,
            sink=sink,
            sink_node_id=sink.node_id,
            target_config=sink_effect_target_config(settings.sinks[sink_name].options, plugin_name=settings.sinks[sink_name].plugin),
            worker_id=worker_id,
            coordination_token=coordination_token,
            check_export_authority=check_export_authority,
        )
    except BaseException:
        _close_failed_export_binding(prepared_binding)
        raise
    else:
        sink.close()


def audit_export_resume_refusal(run: Run | None, run_id: str) -> ResumeCheck:
    """Return the observed admission verdict for resuming this run's audit export.

    Fail-closed eligibility gate shared by :func:`resume_audit_export` and its
    production drivers (elspeth-8fd1f415b9): resume applies only to runs that
    are immutable export-terminal and whose export has not already completed.
    """
    from elspeth.contracts import ExportStatus
    from elspeth.core.landscape.export_read_model import _EXPORT_TERMINAL

    if run is None:
        return ResumeCheck(False, f"run {run_id!r} not found in the audit database", ResumeRefusalCause.RUN_NOT_FOUND)
    status = run.status
    if status not in _EXPORT_TERMINAL:
        return ResumeCheck(
            False,
            f"run {run_id!r} has status {status.value!r}, which is not export-terminal; audit export resume requires a finalized run",
            ResumeRefusalCause.RUN_NOT_FINALIZED,
        )
    if run.export_status is ExportStatus.COMPLETED:
        return ResumeCheck(
            False,
            f"run {run_id!r} audit export already completed; refusing to re-run publication",
            ResumeRefusalCause.EXPORT_ALREADY_COMPLETED,
        )
    return ResumeCheck(True)


def _audit_export_resume_target_refusal(
    run: Run,
    settings: ElspethSettings,
    effects: Sequence[SinkEffect],
) -> str | None:
    """Refuse a resume whose settings diverge from its durable target identity."""
    from elspeth.contracts.sink_effects import SinkEffectInputKind
    from elspeth.core.config import sink_effect_target_config
    from elspeth.core.landscape.execution.sink_effect_identity import compute_sink_effect_target_hash

    export_config = settings.landscape.export
    if run.export_format is not None and run.export_format != export_config.format:
        return "audit export target identity differs from the persisted export format"
    if run.export_sink is not None and run.export_sink != export_config.sink:
        return "audit export target identity differs from the persisted export sink"
    sink_name = export_config.sink
    if sink_name is None:
        return None
    output = settings.sinks[sink_name]
    target_hash = compute_sink_effect_target_hash(sink_effect_target_config(output.options, plugin_name=output.plugin))
    audit_effects = tuple(effect for effect in effects if effect.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT)
    if not audit_effects:
        return None
    if len(audit_effects) != 1:
        return "audit export target identity is ambiguous because multiple durable export effects exist for the run"
    effect = audit_effects[0]
    if effect.sink_node_id != f"export:{sink_name}" or effect.config_hash != target_hash:
        return "audit export target identity differs from the existing durable effect"
    return None


def resume_audit_export(
    db: LandscapeDB,
    run_id: str,
    settings: ElspethSettings,
    sink_factory: Callable[[str], SinkEffectRuntimeBinding],
    *,
    payload_store: PayloadStore,
    audit_export_content_store: AuditExportContentStore,
    audit_export_content_store_resolver: AuditExportContentStoreResolver,
    worker_id: str,
    payload_binding: PayloadBinding | None = None,
) -> None:
    """Resume audit-export recovery for a finalized run (elspeth-8fd1f415b9).

    Production driver for the window after run finalization where a crash or
    transient target failure left the run's export PENDING/FAILED (or unset)
    and its durable sink effect PREPARED/IN_FLIGHT. Re-drives the export
    pipeline: the immutable snapshot winner is reused (never re-derived), the
    deterministic export node registration is idempotent, and
    SinkEffectCoordinator reconciles the durable effect so publication happens
    exactly once.

    Mirrors ``RunLifecycleCoordinator.execute_export_phase`` status semantics:
    export status transitions PENDING -> COMPLETED on success and
    PENDING -> FAILED (with the error recorded) on failure.

    Raises:
        ValueError: If export is disabled or its target identity is incompatible.
        NonResumableRunError: If the run is missing, is not export-terminal,
            its export already completed, or export leadership is refused.
        Exception: Re-raises any export failure after recording FAILED status.
    """
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine._best_effort import best_effort

    export_config = settings.landscape.export
    if not export_config.enabled:
        raise ValueError("audit export is not enabled in settings; nothing to resume")
    export_config.public_snapshot_config()

    factory = RecorderFactory(db, payload_store=payload_store)
    run = factory.run_lifecycle.get_run(run_id)
    refusal = audit_export_resume_refusal(run, run_id)
    if not refusal.can_resume:
        from elspeth.core.checkpoint.recovery import NonResumableRunError

        assert refusal.reason is not None and refusal.cause is not None
        raise NonResumableRunError(run_id, refusal.reason, cause=refusal.cause)
    assert run is not None
    from elspeth.core.landscape.execution.audit_export_snapshots import AuditExportSnapshotRepository

    with db.read_only_connection() as connection:
        if AuditExportSnapshotRepository.has_unsupported_version_for_run(connection, run_id):
            raise ValueError("audit-export lineage contains unsupported exporter_version")
    target_refusal = _audit_export_resume_target_refusal(
        run,
        settings,
        factory.execution.sink_effects.get_effects_for_run(run_id),
    )
    if target_refusal is not None:
        raise ValueError(target_refusal)

    # ADR-048 §4: an operator action that cannot take the seat must not write
    # the row. The export seat is a leader seat on a finalized run — no status
    # flip, refused while a live leader holds it — vacated after the export.
    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.engine.orchestrator.export_renewal import ExportAuthorityLost, ExportRenewal

    renewal = ExportRenewal(db, factory.run_coordination)
    coordination_token = None
    try:
        with renewal.reserve():
            coordination_token = factory.run_coordination.acquire_export_leadership(
                run_id=run_id,
                worker_id=worker_id,
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                payload_binding=payload_binding,
            )
            renewal.activate(coordination_token)
            _resume_audit_export_led(
                db,
                factory,
                settings,
                sink_factory,
                payload_store=payload_store,
                audit_export_content_store=audit_export_content_store,
                audit_export_content_store_resolver=audit_export_content_store_resolver,
                coordination_token=coordination_token,
                check_export_authority=renewal.check,
            )
    except RunLeadershipLostError as exc:
        raise ExportAuthorityLost() from exc
    finally:
        if coordination_token is not None:
            with best_effort("Export seat release", run_id=run_id):
                factory.run_coordination.release_seat(token=coordination_token)


def _resume_audit_export_led(
    db: LandscapeDB,
    factory: RecorderFactory,
    settings: ElspethSettings,
    sink_factory: Callable[[str], SinkEffectRuntimeBinding],
    *,
    payload_store: PayloadStore,
    audit_export_content_store: AuditExportContentStore,
    audit_export_content_store_resolver: AuditExportContentStoreResolver,
    coordination_token: CoordinationToken,
    check_export_authority: Callable[[], None],
) -> None:
    """The export-resume body, under the seat ``coordination_token`` proves."""
    import elspeth.contracts.errors as contract_errors
    from elspeth.contracts import ExportStatus
    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.engine._best_effort import best_effort
    from elspeth.engine.orchestrator.export_renewal import ExportAuthorityLost

    export_config = settings.landscape.export
    run_id = coordination_token.run_id
    pending_recorded = factory.run_lifecycle.set_export_pending_unless_completed(
        export_format=export_config.format,
        export_sink=export_config.sink,
        coordination_token=coordination_token,
    )
    if not pending_recorded:
        return
    try:
        export_landscape(
            db,
            run_id,
            settings,
            sink_factory,
            payload_store=payload_store,
            audit_export_content_store=audit_export_content_store,
            audit_export_content_store_resolver=audit_export_content_store_resolver,
            worker_id=coordination_token.worker_id,
            coordination_token=coordination_token,
            check_export_authority=check_export_authority,
        )
    except (RunLeadershipLostError, ExportAuthorityLost):
        # The next checked leader reconciles a potentially partial publication.
        raise
    except contract_errors.TIER_1_ERRORS:
        raise
    except Exception as export_error:
        from elspeth.engine.executors.sink_effects import SinkEffectLeaseHeld

        failure_recorded: bool | None = None
        check_export_authority()
        with best_effort(
            "Export status FAILED recording on resume",
            run_id=run_id,
            original_error=type(export_error).__name__,
        ):
            failure_recorded = factory.run_lifecycle.set_export_failed_unless_completed(
                error=str(export_error),
                coordination_token=coordination_token,
            )
        if failure_recorded is False and isinstance(export_error, SinkEffectLeaseHeld):
            return
        raise
    check_export_authority()
    factory.run_lifecycle.set_export_status(ExportStatus.COMPLETED, coordination_token=coordination_token)
