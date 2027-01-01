"""Independent classification, role coverage and stable snapshots."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import Column, Connection, MetaData, String, Table, Text, inspect, select

from elspeth.contracts import CallStatus, CallType, Determinism
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import metadata
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger.semantics import FieldRole, classify_landscape_fields
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import promoted, staged
from tests.helpers.payload_writes import _source, owner_uses
from tests.unit.architecture.payload_purge_sites import OTHER_TEXT


@contextmanager
def _snapshot(db: LandscapeDB) -> Iterator[Connection]:
    with db.engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        with conn.begin():
            yield conn


def test_live_landscape_classification_preserves_width_and_interpretation() -> None:
    fields = classify_landscape_fields(metadata, other_text=OTHER_TEXT)
    assert fields["rows.source_data_ref"].width == 256
    assert fields["tokens.token_data_ref"].width == 64
    assert fields["calls.response_ref"].role is FieldRole.RESPONSE
    assert fields["calls.request_ref"].role is FieldRole.REQUEST
    assert fields["coalesce_effects.expected_token_data_ref"].role is FieldRole.COALESCE
    assert fields["sink_effect_members.payload_hash"].role is FieldRole.SINK_MEMBER
    assert fields["audit_export_snapshot_chunks.content_ref"].role is FieldRole.EXPORT
    assert {k for k, v in fields.items() if v.role is FieldRole.LEDGER} == {
        "payload_uses.digest",
        "payload_refusals.digest",
        "payload_grants.grant_hash",
    }
    assert {k for k, v in fields.items() if v.role is FieldRole.ENVELOPE} == {
        "runs.payload_inputs_json",
        "node_states.success_reason_json",
        "token_work_items.row_payload_json",
    }
    assert fields["node_states.success_reason_json"].role is FieldRole.ENVELOPE
    assert fields["artifacts.idempotency_key"].role is FieldRole.OTHER
    assert fields["artifacts.idempotency_key"].width == 256
    assert fields["runs.settings_json"].width is None


@pytest.mark.parametrize("mutant", ["extra-text", "extra-wide", "lost", "duplicate", "width"])
def test_registry_refuses_unreviewed_columns(mutant: str) -> None:
    model = MetaData()
    for table in metadata.tables.values():
        table.to_metadata(model)
    other = dict(OTHER_TEXT)
    if mutant == "lost":
        del other["runs"]
    elif mutant == "duplicate":
        other["calls"] = (*other["calls"], "response_ref")
    elif mutant == "width":
        model.tables["rows"].c.source_data_ref.type = String(64)
    else:
        Table("new", model, Column("unreviewed", Text() if mutant == "extra-text" else String(256)))
    with pytest.raises(PayloadLedgerError):
        classify_landscape_fields(model, other_text=other)


class SemanticCases:
    def test_physical_columns_are_classified(self, ledger_db: LandscapeDB) -> None:
        inspector = inspect(ledger_db.engine)
        tables = {name for name in inspector.get_table_names() if name.startswith("payload_")}
        assert tables == {
            "payload_store_identity",
            "payload_namespaces",
            "payload_uses",
            "payload_refusals",
            "payload_grants",
            "payload_imports",
        }
        live = {
            f"{name}.{col['name']}": col["type"].length
            for name in tables
            for col in inspector.get_columns(name)
            if isinstance(col["type"], String)
        }
        fields = classify_landscape_fields(metadata, other_text=OTHER_TEXT)
        assert live == {key: field.width for key, field in fields.items() if key.partition(".")[0] in tables}

    def test_header_and_membership_share_one_snapshot(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        active = context.activate(token=promoted(context))
        other = staged(ledger_db, tmp_path, run_id="other")
        key = other.store.store(b"shared")
        assert active.store(b"shared") == key
        query = select(uses.c.owner_id).where(uses.c.digest == key).order_by(uses.c.owner_id)
        with _snapshot(ledger_db) as conn, ThreadPoolExecutor(max_workers=1) as pool:
            assert conn.scalars(query).all() == [context.run_id]
            pool.submit(promoted, other).result(timeout=20)
            assert conn.scalars(query).all() == [context.run_id]
        with _snapshot(ledger_db) as conn:
            assert conn.scalars(query).all() == [context.run_id, "other"]

    @pytest.mark.parametrize("determinism", [Determinism.DETERMINISTIC, Determinism.IO_READ])
    def test_real_operations_and_both_call_fields_have_distinct_sites(
        self, ledger_db: LandscapeDB, tmp_path: Path, determinism: Determinism
    ) -> None:
        context = staged(ledger_db, tmp_path)
        leader = promoted(context)
        store = context.activate(token=leader)
        _source(store, determinism)
        execution = make_factory(ledger_db, payload_store=store).execution
        shared = {"source_plugin": "csv"}
        operation = execution.begin_operation("source", "source_load", coordination_token=leader, input_data=shared)
        call = execution.record_operation_call(
            operation.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"request": "body"}),
            RawCallPayload(shared),
            effect_class=CallEffect.READS,
            coordination_token=leader,
        )
        execution.complete_operation(
            operation.operation_id,
            "completed",
            coordination_token=leader,
            output_data=shared,
            duration_ms=0.125,
        )
        assert call.response_ref == stable_hash(shared)
        assert call.request_ref is not None and call.request_ref != call.response_ref

        expected = {
            (store.binding.namespace, "RUN", store.run_id, "CONTENT", stable_hash((store.run_id, table, key)) + stable_hash(role), digest)
            for table, key, role, digest in (
                ("operations", operation.operation_id, "input_data_ref", stable_hash(shared)),
                ("operations", operation.operation_id, "output_data_ref", stable_hash(shared)),
                ("calls", call.call_id, "request_ref", stable_hash({"request": "body"})),
                ("calls", call.call_id, "response_ref", stable_hash(shared)),
            )
        }
        assert owner_uses(ledger_db, "RUN", store.run_id) == expected


class TestSQLiteSemantics(SemanticCases):
    """File-backed SQLite."""
