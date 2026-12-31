"""SourceLifecycleRecorder: record source lifecycle / field-resolution evidence.

Extracted from ``SourceIterationDriver`` (archived issue elspeth-27d7bfc14b). These
two methods are the driver's "write source metadata to Landscape" concern:
the field-resolution mapping (provisional on first row, authoritative at EOF —
elspeth-fb108a77c9) and the run_source lifecycle record with the latest schema
evidence. Both take ``factory`` + ``active_source`` explicitly and hold no
cross-method state beyond the ``RunCeremony`` used for telemetry, so they move
to a focused collaborator the driver delegates to.

Deliberately left on the driver: ``restore_source_iteration_context`` (two-line
node/operation identity restoration threaded through the hot loop and the
finalizer) — moving it would only churn hot-path call sites without narrowing
this recorder's single concern. ``record_run_source_lifecycle`` records a source
that is being read or was interrupted, ``record_source_end`` one that ended. The
end takes a ``SourceEnd``, so an early stop cannot be recorded without its
refusal. Both share the assembly of the schema evidence.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Literal

from elspeth.contracts.events import FieldResolutionApplied
from elspeth.contracts.types import NodeID
from elspeth.core.canonical import stable_hash
from elspeth.core.config import node_identity_config
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.engine.orchestrator.ceremony import RunCeremony
from elspeth.engine.orchestrator.source_stream import SourceEnd

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from elspeth.contracts import SourceProtocol
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.source_end import SourceStop
    from elspeth.engine.orchestrator.source_replay import AuditedSource


def _source_field_resolution(
    active_source: SourceProtocol, audited_source: AuditedSource | None
) -> tuple[Mapping[str, str], str | None] | None:
    if audited_source is None:
        return active_source.get_field_resolution()
    if audited_source.field_resolution is None:
        return None
    return audited_source.field_resolution, audited_source.normalization_version


class SourceReadProgress:
    """The lifecycle state that this process last recorded for each source of a run it leads.

    A copy in memory of what the recorder wrote, kept for the one question
    that cannot be put to the audit database: has this run read all of its
    input, asked at the moment that database gives no answer. A state is
    noted only after its write returned, so this never runs ahead of the
    record; a source that was declared and not yet noted is ``ready``.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._states: dict[str, dict[str, str]] = {}

    def note(self, run_id: str, source_name: str, lifecycle_state: RunSourceLifecycleState) -> None:
        with self._lock:
            if run_id not in self._states:
                self._states[run_id] = {}
            self._states[run_id][source_name] = lifecycle_state.value

    def states(self, run_id: str, declared_sources: Iterable[str]) -> dict[str, str]:
        """The state of every declared source of the run."""
        with self._lock:
            noted = dict(self._states[run_id]) if run_id in self._states else {}
        return {name: noted[name] if name in noted else RunSourceLifecycleState.READY.value for name in declared_sources}

    def forget(self, run_id: str) -> None:
        with self._lock:
            if run_id in self._states:
                del self._states[run_id]


class SourceLifecycleRecorder:
    """Record source field-resolution and run_source lifecycle evidence.

    Holds the ``RunCeremony`` used to emit ``FieldResolutionApplied``
    telemetry and the ``SourceReadProgress`` that keeps each recorded
    lifecycle state in memory; all per-source state arrives through method
    arguments.
    """

    def __init__(self, *, ceremony: RunCeremony, progress: SourceReadProgress | None = None) -> None:
        self._ceremony = ceremony
        self._progress = progress if progress is not None else SourceReadProgress()

    def record_field_resolution(
        self,
        factory: RecorderFactory,
        *,
        active_source: SourceProtocol,
        audited_source: AuditedSource | None = None,
        previously_recorded: tuple[Mapping[str, str], str | None] | None = None,
        coordination_token: CoordinationToken,
    ) -> tuple[Mapping[str, str], str | None] | None:
        """Record the source field-resolution mapping if available.

        Called on first iteration (provisional — after the generator body
        executes) and again from ``finalize_source_iteration`` (authoritative —
        sparse sources can extend the mapping on later rows, and the run-level
        column is an overwrite UPDATE; elspeth-fb108a77c9). Empty sources
        (header-only files where the loop never runs) record once at finalize.

        ``previously_recorded`` is the snapshot returned by the earlier call;
        when the source's current resolution is identical, the write and its
        ``FieldResolutionApplied`` telemetry are skipped, so an unchanged
        mapping (fixed-header sources — the common case) emits exactly one
        event and a grown union emits a provisional then an authoritative one.

        Returns:
            The recorded (mapping, normalization_version) snapshot, or None if
            the source has no field resolution.
        """
        field_resolution = _source_field_resolution(active_source, audited_source)
        if field_resolution is None:
            return None
        if previously_recorded is not None and field_resolution == previously_recorded:
            return previously_recorded

        resolution_mapping, normalization_version = field_resolution
        factory.run_lifecycle.record_source_field_resolution(
            resolution_mapping=resolution_mapping,
            normalization_version=normalization_version,
            coordination_token=coordination_token,
        )
        # Emit telemetry AFTER Landscape succeeds
        self._ceremony.emit_telemetry(
            FieldResolutionApplied(
                timestamp=datetime.now(UTC),
                run_id=coordination_token.run_id,
                source_plugin=active_source.name,
                field_count=len(resolution_mapping),
                normalization_version=normalization_version,
                resolution_mapping=resolution_mapping,
            )
        )
        return field_resolution

    def record_run_source_lifecycle(
        self,
        factory: RecorderFactory,
        source_id: NodeID,
        source_name: str,
        active_source: SourceProtocol,
        lifecycle_state: Literal[RunSourceLifecycleState.LOADING, RunSourceLifecycleState.INTERRUPTED],
        *,
        audited_source: AuditedSource | None = None,
        coordination_token: CoordinationToken,
    ) -> None:
        """Record a source that has not ended, with the latest source schema evidence."""
        self._record(factory, source_id, source_name, active_source, lifecycle_state, None, audited_source, coordination_token)

    def record_source_end(
        self,
        factory: RecorderFactory,
        source_id: NodeID,
        source_name: str,
        active_source: SourceProtocol,
        end: SourceEnd,
        *,
        audited_source: AuditedSource | None = None,
        coordination_token: CoordinationToken,
    ) -> None:
        """Record how a source ended, with the latest source schema evidence."""
        self._record(factory, source_id, source_name, active_source, end.lifecycle_state, end.stop, audited_source, coordination_token)

    def _record(
        self,
        factory: RecorderFactory,
        source_id: NodeID,
        source_name: str,
        active_source: SourceProtocol,
        lifecycle_state: RunSourceLifecycleState,
        stop: SourceStop | None,
        audited_source: AuditedSource | None,
        coordination_token: CoordinationToken,
    ) -> None:
        field_resolution = _source_field_resolution(active_source, audited_source)
        resolution_mapping: Mapping[str, str] | None = None
        normalization_version: str | None = None
        if field_resolution is not None:
            resolution_mapping, normalization_version = field_resolution

        factory.run_lifecycle.record_run_source(
            source_node_id=source_id,
            source_name=source_name,
            plugin_name=active_source.name,
            config_hash=stable_hash(node_identity_config(active_source.config, plugin_name=active_source.name)),
            source_schema_json=audited_source.source_schema_json
            if audited_source is not None
            else json.dumps(active_source.output_schema.model_json_schema()),
            schema_contract=audited_source.schema_contract if audited_source is not None else active_source.get_schema_contract(),
            field_resolution_mapping=resolution_mapping,
            normalization_version=normalization_version,
            lifecycle_state=lifecycle_state,
            cut_short_error_id=stop.error_id if stop is not None else None,
            coordination_token=coordination_token,
        )
        self._progress.note(coordination_token.run_id, source_name, lifecycle_state)
