"""Immutable finite-source spool codec for same-run continuation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from elspeth.contracts import NodeType
from elspeth.contracts.audit import Operation
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError, QuarantineSubstitution
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.contracts.source_end import SourceNotReadToEndError, SourceReading, SourceStop
from elspeth.core.canonical import stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps, checkpoint_loads
from elspeth.core.landscape.execution.operation_payloads import source_snapshot_ref
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator.source_snapshot import (
    capture_source_snapshot_rows,
    decode_source_snapshot,
    encode_source_snapshot,
    load_committed_source_snapshot,
)
from tests.fixtures.landscape import RecorderSetup, leader_token_for, make_factory, make_landscape_db, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload


@pytest.fixture
def snapshot_run(tmp_path: Path) -> Iterator[tuple[RecorderSetup, RunPayloadStore]]:
    with make_landscape_db() as db:
        run_id = "snapshot"
        store = active_run_payload(db, tmp_path / "payloads", run_id)
        factory = make_factory(db, payload_store=store)
        source = register_test_node(factory.data_flow, run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        yield RecorderSetup(db, factory, run_id, source, leader_token_for(db, run_id)), store


def test_snapshot_round_trip_preserves_sparse_source_indexes_and_contracts() -> None:
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(FieldContract(normalized_name="query", original_name="query", python_type=str, required=False, source="inferred"),),
        locked=True,
    )
    rows = (
        SourceRow.valid({"query": "Alpha"}, contract=contract, source_row_index=0),
        SourceRow.valid({"query": "Beta"}, contract=contract, source_row_index=2),
    )
    encoded = encode_source_snapshot(rows, source_name="primary", max_bytes=4096)
    restored = decode_source_snapshot(encoded, source_name="primary").rows
    assert [row.source_row_index for row in restored] == [0, 2]
    assert [row.row for row in restored] == [row.row for row in rows]
    assert [row.contract.version_hash() for row in restored if row.contract is not None] == [contract.version_hash()] * 2


def test_snapshot_rejects_oversized_input_before_dispatch() -> None:
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(FieldContract(normalized_name="query", original_name="query", python_type=str, required=False, source="inferred"),),
        locked=True,
    )
    rows = (SourceRow.valid({"query": "x" * 1000}, contract=contract, source_row_index=0),)
    with pytest.raises(ValueError, match="snapshot exceeds"):
        encode_source_snapshot(rows, source_name="primary", max_bytes=100)


def test_quarantine_spelling_round_trip_refuses_a_stored_validation_contract() -> None:
    contract = SchemaContract("OBSERVED", (FieldContract("value", "Value", object, False, "inferred", nullable=True),))
    row = SourceRow.quarantined(
        {"value": "bad"}, "invalid", "quarantine", source_row_index=0, validation_error_id="e1", header_contract=contract
    )
    encoded = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    assert decode_source_snapshot(encoded, source_name="primary") == SourceReading((row,), None)
    header, row_line, end = encoded.decode().splitlines()
    record = checkpoint_loads(row_line)
    record["contract"] = replace(contract, locked=True).to_checkpoint_format()
    with pytest.raises(AuditIntegrityError, match="snapshot row is invalid"):
        decode_source_snapshot(f"{header}\n{checkpoint_dumps(record)}\n{end}\n".encode(), source_name="primary")


def test_snapshot_preserves_distinct_error_identities_for_equal_payloads() -> None:
    rows = tuple(
        SourceRow.quarantined(123, error="invalid object", destination="quarantine", source_row_index=index, validation_error_id=error_id)
        for index, error_id in enumerate(("error-first", "error-second"))
    )
    encoded = encode_source_snapshot(rows, source_name="primary", max_bytes=4096)
    restored = decode_source_snapshot(encoded, source_name="primary").rows
    assert restored == rows
    assert [row.validation_error_id for row in restored] == ["error-first", "error-second"]


def test_substituted_snapshot_preserves_pointers_and_refuses_plugin_provenance() -> None:
    row = SourceRow.quarantined(
        {"a~/b": [float("inf"), None], "": float("nan"), "quarantine_substitutions": 7},
        "invalid",
        "bad",
        source_row_index=3,
        validation_error_id="e3",
    )
    encoded = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    (restored,) = decode_source_snapshot(encoded, source_name="primary").rows
    assert restored.row == {"a~/b": [None, None], "": None, "quarantine_substitutions": 7}
    assert restored.validation_error_id == "e3"
    assert restored.quarantine_substitutions == (
        QuarantineSubstitution("/", "builtins.float", "nan"),
        QuarantineSubstitution("/a~0~1b/0", "builtins.float", "inf"),
    )
    assert encode_source_snapshot((restored,), source_name="primary", max_bytes=4096) == encoded
    with pytest.raises(ValueError, match="validation error identity"):
        replace(restored, validation_error_id=None)
    with pytest.raises(OrchestrationInvariantError, match="plugins cannot supply"):
        tuple(capture_source_snapshot_rows((restored,), PluginContext(run_id="run", config={})))


_SUBSTITUTION = {"path": "/n/0", "type": "builtins.float", "repr": "inf"}


@pytest.mark.parametrize(
    "records",
    [
        None,
        [{}],
        [_SUBSTITUTION | {"unexpected": 0}],
        [_SUBSTITUTION | {"type": 1}],
        [_SUBSTITUTION | {"repr": "x" * 201}],
        [_SUBSTITUTION | {"path": "/n/00"}],
        [_SUBSTITUTION | {"path": "/n/1"}],
        [_SUBSTITUTION | {"path": "/n/2"}],
        [_SUBSTITUTION | {"path": "/~2"}],
        [_SUBSTITUTION, _SUBSTITUTION],
        [_SUBSTITUTION | {"path": "/z"}, _SUBSTITUTION],
    ],
)
def test_snapshot_refuses_invalid_substitution_evidence(records: object) -> None:
    row = SourceRow.quarantined({"n": [float("inf"), 3], "z": None}, "invalid", "bad", source_row_index=0, validation_error_id="e0")
    header, line, end = encode_source_snapshot((row,), source_name="primary", max_bytes=4096).decode().splitlines()
    record = checkpoint_loads(line)
    record["quarantine_substitutions"] = records
    with pytest.raises(AuditIntegrityError, match="substitution"):
        decode_source_snapshot(f"{header}\n{checkpoint_dumps(record)}\n{end}\n".encode(), source_name="primary")


def test_snapshot_refuses_raw_numeric_overflow_in_retained_quarantine() -> None:
    row = SourceRow.quarantined([123], "invalid", "bad", source_row_index=0, validation_error_id="e0")
    content = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    malformed = content.replace(b"[123]", b"[1e999]")
    assert malformed != content
    with pytest.raises(AuditIntegrityError):
        decode_source_snapshot(malformed, source_name="primary")


def test_valid_snapshot_row_cannot_carry_substitutions() -> None:
    contract = SchemaContract("OBSERVED", (), locked=True)
    row = SourceRow.valid({"n": [None]}, contract=contract, source_row_index=0)
    with pytest.raises(ValueError, match="quarantined row"):
        replace(row, quarantine_substitutions=(QuarantineSubstitution("/n/0", "builtins.float", "inf"),))
    header, line, end = encode_source_snapshot((row,), source_name="primary", max_bytes=4096).decode().splitlines()
    record = checkpoint_loads(line)
    record["quarantine_substitutions"] = [_SUBSTITUTION]
    with pytest.raises(AuditIntegrityError, match="quarantine metadata"):
        decode_source_snapshot(f"{header}\n{checkpoint_dumps(record)}\n{end}\n".encode(), source_name="primary")


@pytest.mark.parametrize("invalid_id", [None, "", " ", 123, False])
def test_snapshot_rejects_invalid_retained_validation_error_identity(invalid_id: object) -> None:
    row = SourceRow.quarantined(
        123, error="invalid object", destination="quarantine", source_row_index=0, validation_error_id="error-first"
    )
    encoded = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    header, row_line, end = encoded.decode().splitlines()
    record = checkpoint_loads(row_line)
    record["validation_error_id"] = invalid_id
    malformed = f"{header}\n{checkpoint_dumps(record)}\n{end}\n".encode()
    with pytest.raises(AuditIntegrityError, match="no validation error identity"):
        decode_source_snapshot(malformed, source_name="primary")


def test_snapshot_rejects_unrecorded_quarantine_before_dispatch() -> None:
    row = SourceRow.quarantined(123, error="invalid object", destination="quarantine", source_row_index=0)
    with pytest.raises(ValueError, match="no validation error identity"):
        encode_source_snapshot((row,), source_name="primary", max_bytes=4096)


def test_snapshot_refuses_reusing_one_error_for_multiple_emissions() -> None:
    row = SourceRow.quarantined(
        123, error="invalid object", destination="quarantine", source_row_index=0, validation_error_id="error-first"
    )
    encoded = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    header, row_line, end = encoded.decode().splitlines()
    record = checkpoint_loads(row_line)
    record["source_row_index"] = 1
    malformed = f"{header}\n{row_line}\n{checkpoint_dumps(record)}\n{end}\n".encode()
    with pytest.raises(AuditIntegrityError, match="duplicate validation error identities"):
        decode_source_snapshot(malformed, source_name="primary")


@pytest.mark.parametrize("version", [True, 2, 3.0, 3])
def test_snapshot_header_requires_exact_integer_version(version: object) -> None:
    content = (json.dumps({"version": version, "source_name": "primary"}) + '\n{"cut_short": null}\n').encode()
    if type(version) is int and version == 3:
        assert decode_source_snapshot(content, source_name="primary") == SourceReading((), None)
    else:
        with pytest.raises(AuditIntegrityError, match="identity or version"):
            decode_source_snapshot(content, source_name="primary")


def _cut_short_after_one_row() -> Iterator[SourceRow]:
    yield SourceRow.valid({"n": 1}, contract=SchemaContract("OBSERVED", (), locked=True), source_row_index=0)
    raise SourceNotReadToEndError("the quoted field in the record that starts at line 3 is never closed", error_id="verr_1")


def test_the_copy_keeps_the_end_of_a_source_that_was_cut_short() -> None:
    encoded = encode_source_snapshot(_cut_short_after_one_row(), source_name="primary", max_bytes=4096)

    snapshot = decode_source_snapshot(encoded, source_name="primary")

    assert [row.row for row in snapshot.rows] == [{"n": 1}]
    assert snapshot.stop == SourceStop(reason="the quoted field in the record that starts at line 3 is never closed", error_id="verr_1")


def test_the_refusal_that_ended_the_source_may_also_be_a_rejected_row_of_the_copy() -> None:
    """Two rows may not share a validation error, but the last line names the one of the last row."""
    refused = SourceRow.quarantined({"line": 3}, "a quote is open", "quarantine", source_row_index=0, validation_error_id="verr_1")

    def rows() -> Iterator[SourceRow]:
        yield refused
        raise SourceNotReadToEndError("a quote is open", error_id="verr_1")

    copy = decode_source_snapshot(encode_source_snapshot(rows(), source_name="primary", max_bytes=4096), source_name="primary")

    assert [row.validation_error_id for row in copy.rows] == ["verr_1"]
    assert copy.stop == SourceStop(reason="a quote is open", error_id="verr_1")


def test_the_line_that_says_how_the_source_ended_counts_against_the_byte_cap() -> None:
    size = len(encode_source_snapshot(_cut_short_after_one_row(), source_name="primary", max_bytes=4096))
    encode_source_snapshot(_cut_short_after_one_row(), source_name="primary", max_bytes=size)

    with pytest.raises(ValueError, match="exceeds the configured byte cap"):
        encode_source_snapshot(_cut_short_after_one_row(), source_name="primary", max_bytes=size - 1)


@pytest.mark.parametrize(
    "end",
    [
        "",
        '{"cut_short": "a reason"}\n',
        '{"cut_short": {"reason": "a reason"}}\n',
        '{"cut_short": {"reason": " ", "error_id": "verr_1"}}\n',
        '{"cut_short": {"reason": "a reason", "error_id": ""}}\n',
        '{"cut_short": {"reason": "a reason", "error_id": 1}}\n',
        '{"cut_short": {"reason": "a reason", "error_id": "verr_1", "more": 1}}\n',
        '{"cut_short": false}\n',
        '{"cut_short": null, "more": 1}\n',
        "null\n",
        '{"cut_sh',
    ],
)
def test_a_copy_without_a_valid_end_is_refused(end: str) -> None:
    whole = encode_source_snapshot(_cut_short_after_one_row(), source_name="primary", max_bytes=4096).decode()
    header, row_line, _end = whole.splitlines()

    with pytest.raises(AuditIntegrityError, match=r"how the source ended|no valid stop"):
        decode_source_snapshot(f"{header}\n{row_line}\n{end}".encode(), source_name="primary")
    with pytest.raises(AuditIntegrityError, match=r"how the source ended|no valid stop"):
        decode_source_snapshot(f"{header}\n{end}".encode(), source_name="primary")


def test_snapshot_metadata_requires_decodable_json() -> None:
    with pytest.raises(AuditIntegrityError, match="snapshot metadata is invalid"):
        source_snapshot_ref(b"\xff", expected_hash=None)


def test_snapshot_rejects_substituted_metadata_before_decoding(snapshot_run: tuple[RecorderSetup, RunPayloadStore]) -> None:
    setup, store = snapshot_run
    operation = setup.factory.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    snapshot_ref = store.for_operation(operation.operation_id).store(encode_source_snapshot((), source_name="primary", max_bytes=4096))
    setup.factory.execution.complete_operation(
        operation.operation_id,
        "completed",
        coordination_token=setup.coordination_token,
        output_data={"source_snapshot_version": 3, "source_snapshot_ref": snapshot_ref},
        duration_ms=0,
    )
    record = setup.factory.execution.get_operations_for_run(setup.run_id)[0]
    factory = MagicMock(spec=RecorderFactory)
    factory.execution = MagicMock(spec=ExecutionRepository)
    factory.execution.get_operations_for_run.return_value = [replace(record, output_data_ref=store.store(b"\xff"))]

    with pytest.raises(AuditIntegrityError, match="Source metadata differs from its committed hash"):
        load_committed_source_snapshot(factory, store, run_id=setup.run_id, source_id=setup.source_node_id, source_name="primary")
    assert setup.factory.execution.get_operations_for_run(setup.run_id) == [record]


@pytest.mark.parametrize("version", [True, 2, 3.0, 3])
def test_snapshot_operation_requires_exact_integer_version(tmp_path: Path, version: object) -> None:
    store = FilesystemPayloadStore(tmp_path / "payloads")
    snapshot_ref = store.store(encode_source_snapshot((), source_name="primary", max_bytes=4096))
    metadata = {"source_snapshot_ref": snapshot_ref, "source_snapshot_version": version}
    metadata_ref = store.store(json.dumps(metadata).encode())
    now = datetime.now(UTC)
    operation = Operation(
        operation_id="op-source",
        run_id="run-source",
        node_id="source",
        operation_type="source_load",
        started_at=now,
        completed_at=now,
        duration_ms=0,
        status="completed",
        output_data_ref=metadata_ref,
        output_data_hash=stable_hash(metadata),
    )
    factory = MagicMock(spec=RecorderFactory)
    factory.execution = MagicMock(spec=ExecutionRepository)
    factory.execution.get_operations_for_run.return_value = [operation]
    if type(version) is int and version == 3:
        assert load_committed_source_snapshot(
            factory, store, run_id="run-source", source_id="source", source_name="primary"
        ) == SourceReading((), None)
        factory.execution.get_operations_for_run.return_value = [replace(operation, output_data_hash="0" * 64)]
        with pytest.raises(AuditIntegrityError, match="metadata differs from the completed operation"):
            load_committed_source_snapshot(factory, store, run_id="run-source", source_id="source", source_name="primary")
    else:
        with pytest.raises(AuditIntegrityError, match="invalid version"):
            load_committed_source_snapshot(factory, store, run_id="run-source", source_id="source", source_name="primary")


@pytest.mark.parametrize(
    ("error", "destination"),
    [("retained failure", None), (None, "quarantine"), ("retained failure", "quarantine")],
)
def test_committed_snapshot_refuses_quarantine_facts_on_an_ordinary_row(
    snapshot_run: tuple[RecorderSetup, RunPayloadStore], error: str | None, destination: str | None
) -> None:
    setup, store = snapshot_run
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(FieldContract(normalized_name="query", original_name="query", python_type=str, required=False, source="inferred"),),
        locked=True,
    )
    row = SourceRow.valid({"query": "Alpha"}, contract=contract, source_row_index=0)
    header, row_line, end = encode_source_snapshot((row,), source_name="primary", max_bytes=4096).decode().splitlines()
    record = checkpoint_loads(row_line)
    record["quarantine_error"] = error
    record["quarantine_destination"] = destination
    content = f"{header}\n{checkpoint_dumps(record)}\n{end}\n".encode()
    operation = setup.factory.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    snapshot_ref = store.for_operation(operation.operation_id).store(content)
    setup.factory.execution.complete_operation(
        operation.operation_id,
        "completed",
        coordination_token=setup.coordination_token,
        output_data={"source_snapshot_ref": snapshot_ref, "source_snapshot_version": 3},
        duration_ms=0,
    )
    before = setup.factory.execution.get_operations_for_run(setup.run_id)

    with pytest.raises(AuditIntegrityError, match="quarantine metadata"):
        load_committed_source_snapshot(setup.factory, store, run_id=setup.run_id, source_id=setup.source_node_id, source_name="primary")

    assert setup.factory.execution.get_operations_for_run(setup.run_id) == before
    assert store.retrieve(snapshot_ref) == content


@pytest.mark.parametrize("is_quarantined", [False, True])
def test_committed_snapshot_preserves_each_valid_source_decision(
    snapshot_run: tuple[RecorderSetup, RunPayloadStore], is_quarantined: bool
) -> None:
    setup, store = snapshot_run
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(FieldContract(normalized_name="query", original_name="query", python_type=str, required=False, source="inferred"),),
        locked=True,
    )
    row = (
        SourceRow.quarantined(123, error="invalid object", destination="quarantine", source_row_index=0, validation_error_id="error-first")
        if is_quarantined
        else SourceRow.valid({"query": "Alpha"}, contract=contract, source_row_index=0)
    )
    content = encode_source_snapshot((row,), source_name="primary", max_bytes=4096)
    operation = setup.factory.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    snapshot_ref = store.for_operation(operation.operation_id).store(content)
    setup.factory.execution.complete_operation(
        operation.operation_id,
        "completed",
        coordination_token=setup.coordination_token,
        output_data={"source_snapshot_ref": snapshot_ref, "source_snapshot_version": 3},
        duration_ms=0,
    )
    before = setup.factory.execution.get_operations_for_run(setup.run_id)

    assert load_committed_source_snapshot(
        setup.factory, store, run_id=setup.run_id, source_id=setup.source_node_id, source_name="primary"
    ) == SourceReading((row,), None)
    assert setup.factory.execution.get_operations_for_run(setup.run_id) == before
    assert store.retrieve(snapshot_ref) == content

    setup.factory.run_coordination.release_seat(token=setup.coordination_token)
    token = setup.factory.run_coordination.acquire_run_leadership(
        run_id=setup.run_id,
        worker_id=mint_worker_id(setup.run_id),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        entry_point="resume",
        payload_binding=store.binding,
    )
    try:
        resumed = RunPayloadStore.resume(setup.db, binding=store.binding, token=token)
        factory = make_factory(setup.db, payload_store=resumed)
        assert load_committed_source_snapshot(
            factory, resumed, run_id=setup.run_id, source_id=setup.source_node_id, source_name="primary"
        ) == SourceReading((row,), None)
        assert factory.execution.get_operations_for_run(setup.run_id) == before
        assert resumed.retrieve(snapshot_ref) == content
    finally:
        setup.factory.run_coordination.release_seat(token=token)
