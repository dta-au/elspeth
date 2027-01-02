"""Admission and source-row reconstruction for replay and verification runs.

The source run is terminal and immutable.  Capture its rows before plugin
startup so missing payloads or incomplete quarantine evidence cannot turn a
replay request into a partly live execution.
"""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from elspeth.contracts import SourceRow
from elspeth.contracts.audit import DISCARD_SINK_NAME, NodeStateCompleted, NodeStateFailed, TokenOutcome, ValidationErrorRecord
from elspeth.contracts.enums import NodeType, RoutingMode, RunMode, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    ContractViolation,
    ExtraFieldViolation,
    MissingFieldViolation,
    OrchestrationInvariantError,
    TypeMismatchViolation,
    VerificationMismatchError,
    source_quarantine_reason,
)
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.payload_dependencies import PublishedRef
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.contracts.row_data import RowDataState
from elspeth.contracts.scheduler import is_current_source_read
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.secret_scrub import scrub_text_for_audit
from elspeth.contracts.source_end import SourceNotReadToEndError, SourceReading, SourceStop
from elspeth.contracts.source_read_verification import SourceReadVerificationPolicy
from elspeth.contracts.type_normalization import CONTRACT_TYPE_MAP
from elspeth.contracts.types import NodeID
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_loads
from elspeth.core.config import sanitize_node_config_for_audit
from elspeth.core.landscape.data_flow.serialization import read_node_error
from elspeth.core.landscape.schema import SOURCE_DELIVERS_NO_MORE_STATES, RunSourceLifecycleState
from elspeth.core.operations import track_operation
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.quarantine_storable import storable_quarantine_row
from elspeth.core.replay_payload_store import SOURCE_PAGE, require_published_ref, source_page
from elspeth.engine.orchestrator.quarantine_router import _bound_quarantine_error
from elspeth.engine.orchestrator.schema_reconstruction import reconstruct_schema_from_json
from elspeth.engine.orchestrator.source_read_verification import source_load_input_data, source_read_verification_policy
from elspeth.engine.orchestrator.source_stream import managed_source_rows, rows_then_end

if TYPE_CHECKING:
    from elspeth.contracts import SourceProtocol
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory


@dataclass(frozen=True, slots=True)
class AuditedSource:
    """One source's complete, validated input and metadata snapshot."""

    name: str
    source_run_node_id: str
    rows: tuple[SourceRow, ...]
    schema_contract: SchemaContract | None
    source_schema_json: str
    field_resolution: Mapping[str, str] | None
    normalization_version: str | None
    validation_errors: tuple[ValidationErrorRecord, ...] = ()
    # Set if the source stopped before the end of its input.
    stop: SourceStop | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "field_resolution")


def _validation_signature(error: ValidationErrorRecord) -> tuple[int | str | None, ...]:
    """Compare retained decisions independently of run-local IDs and timestamps."""
    return (
        error.source_error_ordinal,
        error.row_hash,
        error.row_data_json,
        error.error,
        error.schema_mode,
        error.destination,
        error.violation_type,
        error.original_field_name,
        error.normalized_field_name,
        error.expected_type,
        error.actual_type,
    )


def _restore_contract_violation(error: ValidationErrorRecord, original: Any) -> ContractViolation | None:
    """Reconstruct owned violation metadata without resolving arbitrary classes."""
    fields = (error.original_field_name, error.normalized_field_name, error.expected_type, error.actual_type)
    failure = f"Source replay validation error {error.error_id}: structured violation cannot be reconstructed"
    if error.violation_type is None:
        if any(value is not None for value in fields):
            raise AuditIntegrityError(failure)
        return None
    if type(error.original_field_name) is not str or type(error.normalized_field_name) is not str:
        raise AuditIntegrityError(failure)
    if error.violation_type in {"missing_field", "extra_field"}:
        if error.expected_type is not None or error.actual_type is not None:
            raise AuditIntegrityError(failure)
        violation_class = MissingFieldViolation if error.violation_type == "missing_field" else ExtraFieldViolation
        return violation_class(normalized_name=error.normalized_field_name, original_name=error.original_field_name)
    if error.violation_type != "type_mismatch" or error.expected_type not in CONTRACT_TYPE_MAP or type(original) is not dict:
        raise AuditIntegrityError(failure)
    actual_types = {**CONTRACT_TYPE_MAP, "list": list, "dict": dict, "tuple": tuple}
    if error.actual_type not in actual_types:
        raise AuditIntegrityError(failure)
    if error.normalized_field_name in original:
        actual_value = original[error.normalized_field_name]
    elif error.original_field_name in original:
        actual_value = original[error.original_field_name]
    else:
        raise AuditIntegrityError(failure)
    return TypeMismatchViolation(
        normalized_name=error.normalized_field_name,
        original_name=error.original_field_name,
        expected_type=CONTRACT_TYPE_MAP[error.expected_type],
        actual_type=actual_types[error.actual_type],
        actual_value=actual_value,
    )


def replay_source_rows(audited: AuditedSource, ctx: PluginContext) -> Iterator[SourceRow]:
    """Restore every admitted validation decision with new run-local links."""
    replay_error_ids: dict[str, str] = {}
    for error in audited.validation_errors:
        if error.row_data_json is None:
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: payload missing")
        original = canonical_json_loads(error.row_data_json)
        token = ctx.record_validation_error(
            row=original,
            error=error.error,
            schema_mode=error.schema_mode,
            destination=error.destination,
            contract_violation=_restore_contract_violation(error, original),
        )
        if token.error_id is None:
            raise OrchestrationInvariantError("Source replay validation error was not recorded")
        if error.destination != "discard" and ctx.pop_pending_quarantine_validation_error_id(original) != token.error_id:
            raise OrchestrationInvariantError("Source replay quarantine validation error was not recorded")
        replay_error_ids[error.error_id] = token.error_id
    rows = tuple(
        replace(row, validation_error_id=replay_error_ids[row.validation_error_id]) if row.validation_error_id is not None else row
        for row in audited.rows
    )
    stop = None if audited.stop is None else replace(audited.stop, error_id=replay_error_ids[audited.stop.error_id])
    yield from rows_then_end(SourceReading(rows, stop))


def _verified_reading(source: SourceProtocol, ctx: PluginContext, audited: AuditedSource) -> SourceReading:
    """Read one live source until it ends and reject every source-level difference, its end included."""
    rows: list[SourceRow] = []
    missing = object()
    live_stop: SourceStop | None = None

    def until_end(stream: Iterator[SourceRow]) -> Iterator[SourceRow]:
        nonlocal live_stop
        try:
            yield from stream
        except SourceNotReadToEndError as end:
            live_stop = end.stop
            if end.last_row is not None:
                yield replace(end.last_row, validation_error_id=ctx.pop_pending_quarantine_validation_error_id(end.last_row.row))

    with managed_source_rows(source.load(ctx)) as stream:
        for ordinal, (live, recorded) in enumerate(itertools.zip_longest(until_end(stream), audited.rows, fillvalue=missing)):
            if live is missing or recorded is missing:
                raise VerificationMismatchError(f"Verify source {audited.name!r}: row count differs at ordinal {ordinal}")
            if type(live) is not SourceRow or type(recorded) is not SourceRow:
                raise OrchestrationInvariantError(f"Verify source {audited.name!r}: source yielded a non-SourceRow value")
            live_data = live.row
            if live.is_quarantined and recorded.is_quarantined:
                live_storage = storable_quarantine_row(live.row)
                if live_storage.substitutions:
                    raise VerificationMismatchError(f"Verify source {audited.name!r}: row {ordinal} substitutions differ from audited run")
                live_data = live_storage.value
            if (
                live.source_row_index != recorded.source_row_index
                or live.is_quarantined != recorded.is_quarantined
                or stable_hash(live_data) != stable_hash(recorded.row)
                or (_bound_quarantine_error(live.quarantine_error) if live.quarantine_error is not None else None)
                != recorded.quarantine_error
                or live.quarantine_destination != recorded.quarantine_destination
                or live.quarantine_header_contract != recorded.quarantine_header_contract
                or (live.contract.version_hash() if live.contract is not None else None)
                != (recorded.contract.version_hash() if recorded.contract is not None else None)
            ):
                raise VerificationMismatchError(f"Verify source {audited.name!r}: row {ordinal} differs from audited run")
            # SourceRow is frozen, but its payload may be a mutable object reused
            # by the source generator. Preserve the exact value we compared before
            # advancing the generator to its next yield.
            rows.append(replace(live, row=copy.deepcopy(live.row)))
    if (live_stop is None) is not (audited.stop is None):
        raise VerificationMismatchError(f"Verify source {audited.name!r}: only one of the two runs read the input to its end")
    if live_stop is not None and audited.stop is not None and live_stop.reason != audited.stop.reason:
        raise VerificationMismatchError(f"Verify source {audited.name!r}: the two runs stopped for different reasons")
    return SourceReading(tuple(rows), live_stop)


def prepare_verified_sources(
    factory: RecorderFactory,
    run_id: str,
    audited_sources: Mapping[str, AuditedSource],
    sources: Mapping[str, SourceProtocol],
    ctx: PluginContext,
    coordination_token: CoordinationToken,
) -> Mapping[str, SourceReading]:
    """Verify every complete live source stream before transform startup.

    Each source.load executes exactly once under its own source_load audit
    operation. The caller invokes this after source.on_start and before any
    transform or sink on_start, then passes the cached rows to the driver.
    """
    if coordination_token.run_id != run_id or ctx.run_id != run_id:
        raise OrchestrationInvariantError("Verify source preflight run identity mismatch")
    if ctx.run_mode is not RunMode.VERIFY:
        raise OrchestrationInvariantError("Verify source preflight requires verify run mode")
    if set(audited_sources) != set(sources):
        raise AuditIntegrityError("Verify source preflight declarations differ from audited snapshot")
    verified: dict[str, SourceReading] = {}
    saved_node_id = ctx.node_id
    saved_operation_id = ctx.operation_id
    try:
        for name, source in sources.items():
            audited = audited_sources[name]
            if type(audited) is not AuditedSource:
                raise OrchestrationInvariantError(f"Verify source {name!r}: audited snapshot has wrong type")
            if source.node_id is None:
                raise OrchestrationInvariantError(f"Verify source {name!r}: node ID is unassigned")
            source_id = NodeID(source.node_id)
            ctx.node_id = source_id
            with track_operation(
                recorder=factory.execution,
                run_id=run_id,
                node_id=source_id,
                operation_type="source_load",
                ctx=ctx,
                input_data=dict(source_load_input_data(source)),
            ) as operation:
                ctx.operation_id = operation.operation.operation_id
                policy_scope: AbstractContextManager[None] = nullcontext()
                if source_read_verification_policy(source) is not None:
                    if ctx.call_mode_session is None:
                        raise OrchestrationInvariantError("Canonical source verification requires a call-mode session")
                    policy_scope = ctx.call_mode_session.source_read_scope(source=source, current_operation_id=ctx.operation_id)
                with policy_scope:
                    verified[name] = _verified_reading(source, ctx, audited)
                live_errors = tuple(
                    error for error in factory.data_flow.get_validation_errors_for_run(run_id) if error.node_id == source_id
                )
                if tuple(map(_validation_signature, live_errors)) != tuple(map(_validation_signature, audited.validation_errors)):
                    raise VerificationMismatchError(f"Verify source {name!r}: validation decisions differ from audited run")
            ctx.operation_id = None
    finally:
        ctx.node_id = saved_node_id
        ctx.operation_id = saved_operation_id
    return verified


_ENDS_OF_A_REJECTED_ROW = frozenset(
    {TerminalPath.QUARANTINED_AT_SOURCE, TerminalPath.SINK_FALLBACK_TO_FAILSINK, TerminalPath.SINK_DISCARDED}
)


def _require_recorded_refusal(
    factory: RecorderFactory | LandscapeReadRepositories, *, run_id: str, row_id: str, outcome: TokenOutcome, quarantine_node_id: str
) -> None:
    """Hold the end of a rejected row that its quarantine output refused to the row's own states.

    The refusing output has one failed state. With a fallback, that state holds
    the one route there, and the fallback has the row's last state: completed if
    it took the row, failed if the row was discarded there.
    """
    states = sorted(
        (state for state in factory.query.get_node_states_for_token(outcome.token_id) if state.step_index > 0),
        key=lambda state: state.step_index,
    )
    disagree = AuditIntegrityError(f"Source replay row {row_id}: the refusal by the quarantine output disagrees with the row's end")
    discarded = outcome.path is TerminalPath.SINK_DISCARDED
    if not states or states[0].node_id != quarantine_node_id or (outcome.sink_name == DISCARD_SINK_NAME) != discarded:
        raise disagree
    ends = []
    for state in states:
        if type(state) is NodeStateFailed and state.error_json is not None:
            error = read_node_error(state.error_json)
            ends.append(error["type"] if "type" in error else None)
        else:
            ends.append("written" if type(state) is NodeStateCompleted else None)
    routes = factory.query.get_routing_events(states[0].state_id)
    if not routes:
        if ends != ["SinkDiscard"] or not discarded:
            raise disagree
        return
    if ends != ["SinkDiversion", "SinkDiscard" if discarded else "written"] or len(routes) != 1 or routes[0].mode is not RoutingMode.DIVERT:
        raise disagree
    edge = factory.data_flow.get_edge(routes[0].edge_id)
    if (edge.run_id, edge.from_node_id, edge.to_node_id, edge.label) != (run_id, quarantine_node_id, states[1].node_id, "__failsink__"):
        raise disagree


def _quarantine_details(
    factory: RecorderFactory | LandscapeReadRepositories,
    run_id: str,
    row_id: str,
    source_node_id: str,
    *,
    validation_error: ValidationErrorRecord | None,
    source_store: PayloadStore | None = None,
) -> tuple[str, str] | None:
    """Recover the source quarantine decision from its durable audit path.

    The output that the source chose may have refused the row. The row's end
    then names where it went from there, and the validation record the choice.
    """
    source_failures = [
        state
        for token in factory.query.get_tokens(row_id)
        for state in factory.query.get_node_states_for_token(token.token_id)
        if type(state) is NodeStateFailed and state.node_id == source_node_id and state.step_index == 0
    ]
    if not source_failures:
        return None
    if len(source_failures) != 1:
        raise AuditIntegrityError(f"Source replay row {row_id}: source validation error evidence missing")
    source_failure = source_failures[0]
    if source_failure.error_json is None:
        raise AuditIntegrityError(f"Source replay row {row_id}: source validation error evidence missing")
    outcomes = factory.data_flow.get_token_outcomes_for_row(run_id, row_id)
    quarantined = [
        outcome for outcome in outcomes if outcome.path in _ENDS_OF_A_REJECTED_ROW and outcome.token_id == source_failure.token_id
    ]
    if not quarantined:
        raise AuditIntegrityError(f"Source replay row {row_id}: failed source state has no quarantine outcome")
    if len(quarantined) != 1 or len(outcomes) != 1:
        raise AuditIntegrityError(f"Source replay row {row_id}: ambiguous quarantine outcomes")
    outcome = quarantined[0]
    if outcome.sink_name is None:
        raise AuditIntegrityError(f"Source replay row {row_id}: quarantine destination missing")
    try:
        error_record = read_node_error(source_failure.error_json)
    except AuditIntegrityError as exc:
        raise AuditIntegrityError(f"Source replay row {row_id}: malformed source validation error evidence") from exc
    if "exception" not in error_record:
        raise AuditIntegrityError(f"Source replay row {row_id}: malformed source validation error evidence")
    exception = error_record["exception"]
    if type(exception) is not str or not exception:
        raise AuditIntegrityError(f"Source replay row {row_id}: malformed source validation error evidence")
    events = factory.query.get_routing_events(source_failure.state_id)
    if len(events) != 1 or events[0].mode is not RoutingMode.DIVERT or events[0].ordinal != 0:
        raise AuditIntegrityError(f"Source replay row {row_id}: source quarantine DIVERT decision missing")
    event = events[0]
    edge = factory.data_flow.get_edge(event.edge_id)
    if edge.run_id != run_id or edge.from_node_id != source_node_id or edge.label != "__quarantine__":
        raise AuditIntegrityError(f"Source replay row {row_id}: source quarantine DIVERT edge differs")
    if event.reason_ref is None or event.reason_hash != event.reason_ref or factory.payload_store is None:
        raise AuditIntegrityError(f"Source replay row {row_id}: quarantine reason reference missing or inconsistent")
    if isinstance(source_store, RunPayloadStore):
        require_published_ref(
            source_store,
            source_run_id=run_id,
            owner_table="routing_events",
            owner_key=event.event_id,
            field_name="reason_ref",
            ref=event.reason_ref,
        )
    try:
        raw_reason = factory.payload_store.retrieve(event.reason_ref)
        reason = canonical_json_loads(raw_reason)
    except (IntegrityError, PayloadNotFoundError, ValueError, RecursionError) as exc:
        raise AuditIntegrityError(f"Source replay row {row_id}: unreadable quarantine reason") from exc
    if sha256(raw_reason).hexdigest() != event.reason_hash or type(reason) is not dict or "quarantine_error" not in reason:
        raise AuditIntegrityError(f"Source replay row {row_id}: malformed quarantine reason")
    error = reason["quarantine_error"]
    if type(error) is not str or not error.strip() or scrub_text_for_audit(error) != exception:
        raise AuditIntegrityError(f"Source replay row {row_id}: quarantine reason disagrees with failed state")
    if "substitutions" in reason:
        raise AuditIntegrityError(f"Source replay row {row_id}: replay cannot reproduce a row whose values were replaced for storage")
    try:
        expected = canonical_json(source_quarantine_reason(error, ())).encode("utf-8")
    except ValueError as exc:
        raise AuditIntegrityError(f"Source replay row {row_id}: unencodable quarantine reason") from exc
    if raw_reason != expected:
        raise AuditIntegrityError(f"Source replay row {row_id}: quarantine reason disagrees with the canonical ordinary reason")
    if outcome.path is TerminalPath.QUARANTINED_AT_SOURCE:
        return error, outcome.sink_name
    _require_recorded_refusal(factory, run_id=run_id, row_id=row_id, outcome=outcome, quarantine_node_id=edge.to_node_id)
    if validation_error is None:
        raise AuditIntegrityError(f"Source replay row {row_id}: quarantine validation evidence missing")
    return error, validation_error.destination


def prepare_audited_sources(
    factory: RecorderFactory | LandscapeReadRepositories,
    replay_from: str,
    sources: Mapping[str, SourceProtocol],
    *,
    source_store: PayloadStore | None = None,
) -> Mapping[str, AuditedSource]:
    """Validate and snapshot every audited source row before plugin effects.

    The caller checks the source run's terminal status before this function.
    The audit source names, plugin identity, config, row payload hashes and
    quarantine decisions must all be reconstructable.  No source plugin hook
    is called here.
    """
    lifecycle = factory.run_lifecycle.get_run_source_lifecycle_records(replay_from)
    by_name = {record.source_name: record for record in lifecycle.values()}
    if len(by_name) != len(lifecycle) or set(by_name) != set(sources):
        raise AuditIntegrityError(
            f"Source replay run {replay_from}: source declarations differ from audited run "
            f"(audited={sorted(by_name)}, configured={sorted(sources)})"
        )
    nodes = {node.node_id: node for node in factory.data_flow.get_nodes(replay_from) if node.node_type is NodeType.SOURCE}
    resolutions = factory.run_lifecycle.get_source_field_resolutions(replay_from)
    rows_by_source: dict[str, list[SourceRow]] = {name: [] for name in sources}
    schema_by_source: dict[str, type[Any]] = {}
    contract_by_source: dict[str, SchemaContract | None] = {}
    schema_json_by_source: dict[str, str] = {}
    mandatory_quarantine_ledger_sources: set[str] = set()

    for name, source in sources.items():
        record = by_name[name]
        if record.lifecycle_state not in SOURCE_DELIVERS_NO_MORE_STATES:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} may have rows that were not read")
        if record.source_node_id not in nodes:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} node is missing")
        node = nodes[record.source_node_id]
        if node.plugin_name != source.name:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} plugin identity differs")
        try:
            audited_config = canonical_json_loads(node.config_json)
            if type(audited_config) is not dict or stable_hash(audited_config) != node.config_hash:
                raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} audited config is corrupt")
        except (TypeError, ValueError):
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} audited config is corrupt") from None
        if "source_name" not in audited_config:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} audited name is missing")
        audited_name = audited_config.pop("source_name")
        if (
            audited_name != name
            or stable_hash(audited_config) != stable_hash(sanitize_node_config_for_audit(source.config, plugin_name=source.name))
            or node.plugin_version != source.plugin_version
            or node.source_file_hash != source.source_file_hash
        ):
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} implementation or configuration differs")
        if source_read_verification_policy(source) is SourceReadVerificationPolicy.POWER_AUTOMATE_CANONICAL_JSON_V1:
            # L3 issues this nominal policy only for the exact reviewed
            # builtin, which records every rejected candidate before yield.
            # Its quarantine decision must survive even for ordinary dicts
            # whose payload shape alone can be reconstructed unambiguously.
            mandatory_quarantine_ledger_sources.add(name)
        _, contract = factory.data_flow.get_node_contracts(replay_from, record.source_node_id)
        contract_by_source[name] = contract
        if record.source_schema_json is None:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} has no stored schema")
        try:
            source_schema = json.loads(record.source_schema_json)
        except json.JSONDecodeError as exc:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} has malformed schema JSON") from exc
        if type(source_schema) is not dict:
            raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} schema is not an object")
        schema_json_by_source[name] = record.source_schema_json

    if len(sources) > 1 and any(nodes[record.source_node_id].sequence_in_pipeline is None for record in by_name.values()):
        raise AuditIntegrityError(f"Source replay run {replay_from}: source order cannot be established from audit nodes")

    ordered_names = [
        name for name, record in sorted(by_name.items(), key=lambda item: nodes[item[1].source_node_id].sequence_in_pipeline or 0)
    ]
    if ordered_names != list(sources):
        raise AuditIntegrityError(
            f"Source replay run {replay_from}: source order differs from audited run (audited={ordered_names}, configured={list(sources)})"
        )
    node_name = {record.source_node_id: name for name, record in by_name.items()}
    errors_by_source: dict[str, list[ValidationErrorRecord]] = {name: [] for name in sources}
    quarantine_errors_by_row: dict[str, ValidationErrorRecord] = {}
    error_ids: set[str] = set()
    for error in factory.data_flow.get_validation_errors_for_run(replay_from):
        if error.run_id != replay_from or error.error_id in error_ids:
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: duplicate or foreign run evidence")
        error_ids.add(error.error_id)
        if error.node_id not in node_name:
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: undeclared source node {error.node_id}")
        if error.row_data_json is None or (error.destination == "discard") != (error.row_id is None):
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: payload or linkage is invalid")
        try:
            original = canonical_json_loads(error.row_data_json)
            restored_hash = stable_hash(original)
        except (ValueError, TypeError) as exc:
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: payload cannot be reconstructed") from exc
        if restored_hash != error.row_hash:
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: payload hash mismatch or noncanonical evidence")
        _restore_contract_violation(error, original)
        if error.row_id is not None:
            if error.row_id in quarantine_errors_by_row:
                raise AuditIntegrityError(f"Source replay row {error.row_id}: ambiguous quarantine validation evidence")
            quarantine_errors_by_row[error.row_id] = error
        prefix = errors_by_source[node_name[error.node_id]]
        if error.source_error_ordinal != len(prefix):
            raise AuditIntegrityError(f"Source replay validation error {error.error_id}: invalid source error sequence")
        prefix.append(error)
    linked_quarantine_rows: set[str] = set()
    for page in (
        rows for batch in factory.query.iter_rows_for_run(replay_from) for rows in itertools.batched(batch, SOURCE_PAGE, strict=False)
    ):
        refs = [PublishedRef(row.row_id, "source_data_ref", row.source_data_ref) for row in page]
        with source_page(source_store, source_run_id=replay_from, owner_table="rows", refs=refs):
            for row in page:
                if row.source_node_id not in node_name:
                    raise AuditIntegrityError(f"Source replay row {row.row_id}: undeclared source node {row.source_node_id}")
                if not is_current_source_read(row.source_read_ordinal):
                    raise AuditIntegrityError(f"Source replay row {row.row_id}: invalid source reading")
                row_source_name = node_name[row.source_node_id]
                payload = factory.query.get_row_data(row.row_id)
                if payload.state is not RowDataState.AVAILABLE or payload.data is None:
                    raise AuditIntegrityError(
                        f"Source replay row {row.row_id}: payload is {payload.state.value}; exact replay requires stored data"
                    )
                # RowDataResult freezes nested JSON arrays to tuples. Restore
                # their JSON shape before comparing with original validation
                # evidence or emitting rows back into the pipeline.
                data = deep_thaw(payload.data)
                validation_error = quarantine_errors_by_row.get(row.row_id)
                quarantine = _quarantine_details(
                    factory, replay_from, row.row_id, row.source_node_id, validation_error=validation_error, source_store=source_store
                )
                contract = None
                if row.source_contract_json is not None:
                    try:
                        contract_data = checkpoint_loads(row.source_contract_json)
                        if type(contract_data) is not dict:
                            raise AuditIntegrityError(f"Source replay row {row.row_id}: malformed source contract")
                        contract = SchemaContract.from_checkpoint(contract_data)
                    except (TypeError, ValueError):
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: malformed source contract") from None
                if quarantine is not None:
                    if validation_error is None and row_source_name in mandatory_quarantine_ledger_sources:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: quarantine validation evidence missing")
                    if stable_hash(data) != row.source_data_hash:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: quarantine payload hash mismatch")
                    raw_data: Any = data
                    if validation_error is not None:
                        if (
                            validation_error.node_id != row.source_node_id
                            or validation_error.destination != quarantine[1]
                            or _bound_quarantine_error(validation_error.error) != quarantine[0]
                        ):
                            raise AuditIntegrityError(
                                f"Source replay row {row.row_id}: quarantine decision disagrees with validation evidence"
                            )
                        linked_quarantine_rows.add(row.row_id)
                    if set(data) == {"_raw"}:
                        # Token ingestion wraps non-dict quarantined values in
                        # {"_raw": value}; a genuine dict with that sole key has
                        # identical stored bytes. The linked validation error is
                        # the only evidence that distinguishes their original
                        # shapes. Refuse if the source never recorded it.
                        if validation_error is None or validation_error.row_data_json is None:
                            raise AuditIntegrityError(f"Source replay row {row.row_id}: ambiguous _raw quarantine payload")
                        original = canonical_json_loads(validation_error.row_data_json)
                        if original == data:
                            raw_data = data
                        elif original == data["_raw"]:
                            raw_data = data["_raw"]
                        else:
                            raise AuditIntegrityError(
                                f"Source replay row {row.row_id}: quarantine payload disagrees with validation evidence"
                            )
                    if validation_error is not None and stable_hash(raw_data) != validation_error.row_hash:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: quarantine payload disagrees with validation evidence")
                    # The empty observed pipeline contract describes no original
                    # spellings, including when a rejected scalar was wrapped in _raw.
                    if contract == SchemaContract(mode="OBSERVED", fields=()):
                        contract = None
                    try:
                        source_row = SourceRow.quarantined(
                            raw_data,
                            quarantine[0],
                            quarantine[1],
                            source_row_index=row.source_row_index,
                            validation_error_id=validation_error.error_id if validation_error is not None else None,
                            header_contract=contract,
                        )
                    except (TypeError, ValueError):
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: malformed quarantine metadata") from None
                else:
                    if validation_error is not None:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: validation evidence has no quarantine decision")
                    if row_source_name not in schema_by_source:
                        schema_by_source[row_source_name] = reconstruct_schema_from_json(json.loads(schema_json_by_source[row_source_name]))
                    if contract is None:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: source contract missing")
                    try:
                        restored = schema_by_source[row_source_name].model_validate(data)
                    except ValidationError:
                        # The validator's message includes raw row values.
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: payload violates its stored schema") from None
                    validated = restored.to_row()
                    if stable_hash(validated) != row.source_data_hash:
                        raise AuditIntegrityError(f"Source replay row {row.row_id}: restored payload hash mismatch")
                    source_row = SourceRow.valid(validated, contract=contract, source_row_index=row.source_row_index)
                rows_by_source[row_source_name].append(source_row)

    if linked_quarantine_rows != set(quarantine_errors_by_row):
        raise AuditIntegrityError(f"Source replay run {replay_from}: quarantine validation evidence has missing rows")

    result: dict[str, AuditedSource] = {}
    for name, record in by_name.items():
        resolution = resolutions[record.source_node_id] if record.source_node_id in resolutions else None
        stop = None
        if record.lifecycle_state == RunSourceLifecycleState.CUT_SHORT:
            refusals = [error for error in errors_by_source[name] if error.error_id == record.cut_short_error_id]
            if len(refusals) != 1 or not refusals[0].error.strip():
                raise AuditIntegrityError(f"Source replay run {replay_from}: source {name!r} was cut short without a recorded reason")
            stop = SourceStop(reason=refusals[0].error, error_id=refusals[0].error_id)
        result[name] = AuditedSource(
            name=name,
            source_run_node_id=record.source_node_id,
            rows=tuple(rows_by_source[name]),
            schema_contract=contract_by_source[name],
            source_schema_json=schema_json_by_source[name],
            field_resolution=resolution.resolution_mapping if resolution is not None else None,
            normalization_version=record.normalization_version,
            validation_errors=tuple(errors_by_source[name]),
            stop=stop,
        )
    return result
