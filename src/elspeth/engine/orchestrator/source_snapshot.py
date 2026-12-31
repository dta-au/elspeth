"""Bounded, content-addressed snapshots of finite source emissions.

The source plugin parses and validates the entire input before any downstream
effect. The snapshot stores valid emissions and the same storable quarantine
values and substitution evidence used in streaming intake. A resumed worker never
reopens the mutable input path or reruns source validation.

The last line says how the source ended: at the end of its input, or before it,
why, and which validation error records that. A snapshot without that line is not complete.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, QuarantineSubstitution
from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.source_end import SourceNotReadToEndError, SourceReading, SourceStop
from elspeth.core.checkpoint.serialization import checkpoint_dumps, checkpoint_loads
from elspeth.core.landscape.execution.operation_payloads import SOURCE_SNAPSHOT_VERSION, source_snapshot_ref
from elspeth.core.payload_ledger.row_references import require_direct_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import site_prefix
from elspeth.core.quarantine_storable import QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS, storable_quarantine_row
from elspeth.engine.admission import WorkAdmissionRefused, admit_work, advance_source

SOURCE_SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024

if TYPE_CHECKING:
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.core.landscape.factory import RecorderFactory


def load_committed_source_snapshot(
    factory: RecorderFactory,
    payload_store: PayloadStore,
    *,
    run_id: str,
    source_id: str,
    source_name: str,
) -> SourceReading:
    """Load the sole completed source-load snapshot admitted by Landscape."""
    operations = [
        operation
        for operation in factory.execution.get_operations_for_run(run_id)
        if operation.node_id == source_id and operation.operation_type == "source_load"
    ]
    if len(operations) != 1 or operations[0].status != "completed" or operations[0].output_data_ref is None:
        raise AuditIntegrityError(f"Source {source_name!r} has no unique completed snapshot operation")
    if isinstance(payload_store, RunPayloadStore):
        if payload_store.run_id != run_id:
            raise AuditIntegrityError("Source snapshot payload authority belongs to a different run")
        if operations[0].output_data_hash != operations[0].output_data_ref:
            raise AuditIntegrityError("Source metadata differs from its committed hash")
        prefix = site_prefix(run_id=run_id, table="operations", durable_key=operations[0].operation_id)
        with payload_store.db.read_only_connection() as conn:
            require_direct_on(conn, payload_store, prefix, "output_data_ref", operations[0].output_data_ref)
    metadata_bytes = payload_store.retrieve_bounded(operations[0].output_data_ref, max_bytes=1024)
    if metadata_bytes is None:
        raise AuditIntegrityError(f"Source {source_name!r} snapshot metadata exceeds its bound")
    snapshot_ref = source_snapshot_ref(metadata_bytes, expected_hash=operations[0].output_data_hash)
    if isinstance(payload_store, RunPayloadStore):
        with payload_store.db.read_only_connection() as conn:
            require_direct_on(conn, payload_store, prefix, "source_snapshot_ref", snapshot_ref)
    content = payload_store.retrieve_bounded(snapshot_ref, max_bytes=SOURCE_SNAPSHOT_MAX_BYTES)
    if content is None:
        raise AuditIntegrityError(f"Source {source_name!r} snapshot exceeds its byte bound")
    return decode_source_snapshot(content, source_name=source_name)


def capture_source_snapshot_rows(
    rows: Iterable[SourceRow], ctx: PluginContext, *, check_advance: Callable[[], None] | None = None
) -> Iterator[SourceRow]:
    """Bind each quarantined emission to its already recorded validation error.

    Consume provenance before requesting the next emission, while the source's
    context still owns the pending error. Equal payloads remain separate
    emissions with separate IDs; resume never reconstructs identity from data.
    Check admission before acquiring the iterator, before each subsequent
    advance, and again at exhaustion. If supplied, ``check_advance`` runs
    first at each check and its exception propagates rather than appearing as EOF.
    """
    source_iterator: Iterator[SourceRow] | None = None
    while True:
        if check_advance is not None:
            check_advance()
        permit = admit_work(ctx.shutdown_event)
        if permit is None:
            raise WorkAdmissionRefused("shutdown requested during source snapshot capture")
        if source_iterator is None:
            source_iterator = iter(rows)
        try:
            source_row = advance_source(permit, source_iterator)
        except StopIteration:
            if check_advance is not None:
                check_advance()
            if admit_work(ctx.shutdown_event) is None:
                raise WorkAdmissionRefused("shutdown requested at source snapshot exhaustion") from None
            return
        except SourceNotReadToEndError as end:
            if end.last_row is None:
                raise
            last_row = _with_its_refusal(end.last_row, ctx)
            raise SourceNotReadToEndError(end.stop.reason, error_id=end.stop.error_id, last_row=last_row) from None
        if type(source_row) is not SourceRow:
            raise TypeError("source snapshot requires SourceRow values")
        yield _with_its_refusal(source_row, ctx) if source_row.is_quarantined else source_row


def _with_its_refusal(source_row: SourceRow, ctx: PluginContext) -> SourceRow:
    """Name the recorded validation error in a quarantined row that a source just gave."""
    if source_row.quarantine_substitutions:
        raise OrchestrationInvariantError("Source plugins cannot supply snapshot substitutions")
    error_id = ctx.pop_pending_quarantine_validation_error_id(source_row.row)
    if error_id is None:
        raise OrchestrationInvariantError("quarantined source snapshot emission has no recorded validation error")
    return replace(source_row, validation_error_id=error_id)


def encode_source_snapshot(rows: Iterable[SourceRow], *, source_name: str, max_bytes: int) -> bytes:
    """Serialize one finite source stream, and how it ended, with a strict byte cap."""
    if not source_name or max_bytes <= 0:
        raise ValueError("source snapshot requires a source name and positive byte cap")
    content = bytearray((json.dumps({"version": SOURCE_SNAPSHOT_VERSION, "source_name": source_name}) + "\n").encode("utf-8"))
    if len(content) > max_bytes:
        raise ValueError("source snapshot exceeds the configured byte cap")
    seen_indexes: set[int] = set()
    seen_error_ids: set[str] = set()
    stops: list[SourceStop] = []
    for source_row in _rows_until_stop(rows, stops):
        if type(source_row) is not SourceRow or source_row.source_row_index is None:
            raise TypeError("source snapshot requires indexed SourceRow values")
        if source_row.source_row_index in seen_indexes:
            raise ValueError("source snapshot contains duplicate source row indexes")
        seen_indexes.add(source_row.source_row_index)
        if source_row.is_quarantined and source_row.validation_error_id is None:
            raise ValueError("quarantined source snapshot emission has no validation error identity")
        if source_row.validation_error_id is not None:
            if source_row.validation_error_id in seen_error_ids:
                raise ValueError("source snapshot contains duplicate validation error identities")
            seen_error_ids.add(source_row.validation_error_id)
        contract = source_row.quarantine_header_contract if source_row.is_quarantined else source_row.contract
        row = source_row.row
        substitutions = source_row.quarantine_substitutions
        if source_row.is_quarantined:
            prepared = storable_quarantine_row(row)
            row = prepared.value
            if substitutions and prepared.substitutions:
                raise ValueError("Sealed quarantine data requires further substitutions")
            substitutions = substitutions or prepared.substitutions
        record = {
            "source_row_index": source_row.source_row_index,
            "row": row,
            "is_quarantined": source_row.is_quarantined,
            "quarantine_error": source_row.quarantine_error,
            "quarantine_destination": source_row.quarantine_destination,
            "validation_error_id": source_row.validation_error_id,
            "quarantine_substitutions": [asdict(item) for item in substitutions],
            "contract": contract.to_checkpoint_format() if contract is not None else None,
        }
        encoded = (checkpoint_dumps(record) + "\n").encode("utf-8")
        if len(content) + len(encoded) > max_bytes:
            raise ValueError("source snapshot exceeds the configured byte cap")
        content.extend(encoded)
    end = (json.dumps({"cut_short": asdict(stops[0]) if stops else None}) + "\n").encode("utf-8")
    if len(content) + len(end) > max_bytes:
        raise ValueError("source snapshot exceeds the configured byte cap")
    content.extend(end)
    return bytes(content)


def _rows_until_stop(rows: Iterable[SourceRow], stops: list[SourceStop]) -> Iterator[SourceRow]:
    """Give every row; put the stop into ``stops`` if the source stopped before the end of its input."""
    try:
        yield from rows
    except SourceNotReadToEndError as end:
        if end.last_row is not None:
            yield end.last_row
        stops.append(end.stop)


def _points_to_null(row: object, path: str) -> bool:
    """Resolve an exact JSON Pointer against the rejected value, before sink wrapping."""
    if path == "":
        return row is None
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        return False
    for part in path[1:].split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if type(row) is dict and key in row:
            row = row[key]
        elif type(row) is list and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(row):
            row = row[int(key)]
        else:
            return False
    return row is None


def _snapshot_substitutions(row: object, raw: object) -> tuple[QuarantineSubstitution, ...]:
    """Admit only the ordered, bounded evidence the quarantine storage encoder writes."""
    if type(raw) is not list or storable_quarantine_row(row).substitutions:
        raise AuditIntegrityError("Invalid stored quarantine value or substitutions")
    items: list[QuarantineSubstitution] = []
    for record in raw:
        if type(record) is not dict or set(record) != {"path", "type", "repr"} or any(type(value) is not str for value in record.values()):
            raise AuditIntegrityError("Invalid quarantine substitution record")
        item = QuarantineSubstitution(record["path"], record["type"], record["repr"])
        if (
            not 0 < len(item.type) <= QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS
            or not 0 < len(item.repr) <= QUARANTINE_SUBSTITUTION_REPR_MAX_CHARS
            or (items and items[-1].path >= item.path)
            or not _points_to_null(row, item.path)
        ):
            raise AuditIntegrityError("Invalid quarantine substitution evidence")
        item.type.encode("utf-8")
        item.repr.encode("utf-8")
        items.append(item)
    return tuple(items)


def _snapshot_end(line: str) -> SourceStop | None:
    """Read the last line: the stop if the source stopped before the end of its input."""
    try:
        end = json.loads(line)
    except json.JSONDecodeError as exc:
        raise AuditIntegrityError("source snapshot does not say how the source ended") from exc
    if type(end) is not dict or set(end) != {"cut_short"}:
        raise AuditIntegrityError("source snapshot does not say how the source ended")
    stop = end["cut_short"]
    if stop is None:
        return None
    if type(stop) is not dict or set(stop) != {"reason", "error_id"} or any(type(value) is not str for value in stop.values()):
        raise AuditIntegrityError("source snapshot gives no valid stop for a source that was cut short")
    try:
        return SourceStop(**stop)
    except ValueError as exc:
        raise AuditIntegrityError("source snapshot gives no valid stop for a source that was cut short") from exc


def decode_source_snapshot(content: bytes, *, source_name: str) -> SourceReading:
    """Restore an admitted snapshot; malformed retained bytes are audit faults."""
    try:
        lines = content.decode("utf-8").splitlines()
        header = json.loads(lines[0])
    except (IndexError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuditIntegrityError("source snapshot header is invalid") from exc
    if (
        type(header) is not dict
        or set(header) != {"version", "source_name"}
        or type(header["version"]) is not int
        or header["version"] != SOURCE_SNAPSHOT_VERSION
        or header["source_name"] != source_name
    ):
        raise AuditIntegrityError("source snapshot identity or version differs from the admitted source")
    if len(lines) < 2:
        raise AuditIntegrityError("source snapshot does not say how the source ended")
    stop = _snapshot_end(lines[-1])
    restored: list[SourceRow] = []
    seen_indexes: set[int] = set()
    seen_error_ids: set[str] = set()
    for line in lines[1:-1]:
        try:
            record = checkpoint_loads(line)
            if type(record) is not dict or set(record) != {
                "source_row_index",
                "row",
                "is_quarantined",
                "quarantine_error",
                "quarantine_destination",
                "validation_error_id",
                "quarantine_substitutions",
                "contract",
            }:
                raise AuditIntegrityError("source snapshot row has an invalid shape")
            source_row_index = record["source_row_index"]
            if type(source_row_index) is not int or source_row_index < 0 or source_row_index in seen_indexes:
                raise AuditIntegrityError("source snapshot row index is invalid or duplicated")
            seen_indexes.add(source_row_index)
            if record["is_quarantined"] is True:
                header_data = record["contract"]
                if header_data is not None and type(header_data) is not dict:
                    raise AuditIntegrityError("quarantined source snapshot row has invalid header metadata")
                if type(record["validation_error_id"]) is not str or not record["validation_error_id"].strip():
                    raise AuditIntegrityError("quarantined source snapshot row has no validation error identity")
                if record["validation_error_id"] in seen_error_ids:
                    raise AuditIntegrityError("source snapshot contains duplicate validation error identities")
                seen_error_ids.add(record["validation_error_id"])
                source_row = SourceRow.quarantined(
                    record["row"],
                    error=record["quarantine_error"],
                    destination=record["quarantine_destination"],
                    source_row_index=source_row_index,
                    validation_error_id=record["validation_error_id"],
                    header_contract=SchemaContract.from_checkpoint(header_data) if header_data is not None else None,
                )
                substitutions = _snapshot_substitutions(source_row.row, record["quarantine_substitutions"])
                if substitutions:
                    source_row = replace(source_row, quarantine_substitutions=substitutions)
            elif record["is_quarantined"] is False:
                if (
                    record["quarantine_error"] is not None
                    or record["quarantine_destination"] is not None
                    or record["quarantine_substitutions"] != []
                ):
                    raise AuditIntegrityError("valid source snapshot row has quarantine metadata")
                if record["validation_error_id"] is not None:
                    raise AuditIntegrityError("valid source snapshot row has validation error identity")
                contract_data = record["contract"]
                if type(contract_data) is not dict or type(record["row"]) is not dict:
                    raise AuditIntegrityError("valid source snapshot row has no row contract")
                source_row = SourceRow.valid(
                    record["row"], contract=SchemaContract.from_checkpoint(contract_data), source_row_index=source_row_index
                )
            else:
                raise AuditIntegrityError("source snapshot row quarantine flag is invalid")
        except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise AuditIntegrityError("source snapshot row is invalid") from exc
        restored.append(source_row)
    return SourceReading(tuple(restored), stop)
