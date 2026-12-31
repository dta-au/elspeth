"""SQLite recovery proofs for the Database sink target-side effect ledger."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
import sqlalchemy
from sqlalchemy import CheckConstraint, Column, Integer, MetaData, Table, Text, create_engine, func, insert, inspect, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.plugins.sinks.database_sink import DatabaseEffectLedgerError, DatabaseSink, database_effect_ledger_table
from tests.fixtures.base_classes import inject_write_failure

_SCHEMA = {"mode": "fixed", "fields": ["id: int", "name: str"]}
_LEDGER = {
    "table": "_elspeth_sink_effects",
    "schema_version": 1,
    "permissions": ["select", "insert"],
}
_CTX = RestrictedSinkEffectContext(
    run_id="run-database-effect",
    run_started_at=datetime(2026, 7, 16, tzinfo=UTC),
    operation_id="operation-database-effect",
    sink_node_id="sink-database-effect",
)


def _member(ordinal: int, row: dict[str, object]) -> SinkEffectMember:
    payload = canonical_json(row).encode()
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{ordinal}",
        row_id=f"row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json="[]",
        lineage_hash=sha256(b"[]").hexdigest(),
        payload_hash=sha256(payload).hexdigest(),
        row=row,
        member_effect_id=sha256(f"member-{ordinal}".encode()).hexdigest(),
    )


def _config(url: str, *, ledger: dict[str, object] | None = _LEDGER) -> dict[str, object]:
    config: dict[str, object] = {"url": url, "table": "output", "schema": _SCHEMA, "if_exists": "append"}
    if ledger is not None:
        config["effect_ledger"] = ledger
    return config


def _provision(url: str, *, ledger: bool = True, table: str = "output") -> None:
    engine = create_engine(url)
    metadata = MetaData()
    Table(
        table,
        metadata,
        Column("id", Integer, nullable=False, unique=True),
        Column("name", Text, nullable=False),
    )
    if ledger:
        database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.create_all(engine)
    engine.dispose()


def _prepare(sink: DatabaseSink, rows: tuple[dict[str, object], ...], *, effect_id: str = "a" * 64):
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(effect_id=effect_id, target="{}", predecessor_descriptor=None),
        _CTX,
    )
    return sink.prepare_effect(
        SinkEffectPrepareRequest(
            effect_id=effect_id,
            effect_input=SinkEffectPipelineMembersInput(
                members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
            ),
            inspection=inspection,
        ),
        _CTX,
    )


@pytest.mark.parametrize(("table", "encoded"), [("sales@2026", "sales%402026"), ("sales%402026", "sales%25402026")])
def test_quoted_table_survives_commit_and_recovery(tmp_path: Path, table: str, encoded: str) -> None:
    url = f"sqlite:///{tmp_path / 'sales.db'}"
    _provision(url, table=table)
    options = {**_config(url), "table": table}
    sink = inject_write_failure(DatabaseSink(options))
    try:
        plan = _prepare(sink, ({"id": 1, "name": "one"},))
        committed = sink.commit_effect(plan, _CTX)
        assert committed.descriptor.path_or_uri == f"db+quoted://{encoded}@{url}"
        assert committed.descriptor.metadata == {"table": table, "row_count": 1}
    finally:
        sink.close()
    reopened = inject_write_failure(DatabaseSink(options))
    try:
        recovered = reopened.reconcile_effect(plan, _CTX)
        assert recovered.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
        assert recovered.descriptor == committed.descriptor
    finally:
        reopened.close()


def test_inspection_is_read_only_and_refuses_missing_operator_ledger(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'missing-ledger.db'}"
    _provision(url, ledger=False)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    engine = create_engine(url)
    before = set(inspect(engine).get_table_names())

    with pytest.raises(DatabaseEffectLedgerError, match="provision"):
        sink.inspect_effect(
            SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None),
            _CTX,
        )

    assert set(inspect(engine).get_table_names()) == before
    engine.dispose()


@pytest.mark.parametrize(
    "nullable_value",
    ["missing", None, 0],
)
def test_inspection_rejects_missing_or_non_boolean_provider_nullable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nullable_value: object,
) -> None:
    url = f"sqlite:///{tmp_path / 'nullable-contract.db'}"
    _provision(url)
    engine = create_engine(url)
    delegate = inspect(engine)

    class DivergentNullableInspector:
        def has_table(self, table_name: str) -> bool:
            return delegate.has_table(table_name)

        def get_columns(self, table_name: str) -> list[dict[str, object]]:
            columns = [dict(column) for column in delegate.get_columns(table_name)]
            if table_name == "_elspeth_sink_effects":
                if nullable_value == "missing":
                    columns[0].pop("nullable")
                else:
                    columns[0]["nullable"] = nullable_value
            return columns

        def get_pk_constraint(self, table_name: str) -> dict[str, object]:
            return dict(delegate.get_pk_constraint(table_name))

    monkeypatch.setattr(sqlalchemy, "inspect", lambda _engine: DivergentNullableInspector())
    sink = inject_write_failure(DatabaseSink(_config(url)))
    sink._engine = engine

    with pytest.raises(DatabaseEffectLedgerError, match="nullable"):
        sink.inspect_effect(
            SinkEffectInspectionRequest(effect_id="9" * 64, target="{}", predecessor_descriptor=None),
            _CTX,
        )

    engine.dispose()


@pytest.mark.parametrize(
    "missing_key",
    [
        "dialect",
        "effect_id",
        "ledger_schema_version",
        "ledger_table",
        "target_columns",
        "target_table",
    ],
)
def test_owned_database_inspection_evidence_requires_every_consumed_field(tmp_path: Path, missing_key: str) -> None:
    url = f"sqlite:///{tmp_path / 'inspection-contract.db'}"
    _provision(url)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    effect_id = "91" * 32
    members = (_member(0, {"id": 1, "name": "one"}),)
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(effect_id=effect_id, target="{}", predecessor_descriptor=None),
        _CTX,
    )
    evidence = dict(inspection.evidence)
    evidence.pop(missing_key)
    divergent = replace(inspection, evidence=evidence)

    with pytest.raises(KeyError, match=missing_key):
        sink.prepare_effect(
            SinkEffectPrepareRequest(
                effect_id=effect_id,
                effect_input=SinkEffectPipelineMembersInput(
                    members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
                ),
                inspection=divergent,
            ),
            _CTX,
        )


@pytest.mark.parametrize(
    "missing_key",
    [
        "accepted_ordinals_json",
        "accepted_payload_hash",
        "completed",
        "descriptor_json",
        "diversion_hashes_json",
        "diverted_ordinals_json",
        "effect_id",
        "evidence_json",
        "payload_hash",
        "plan_hash",
        "protocol_version",
        "schema_version",
    ],
)
def test_owned_database_marker_requires_every_field(tmp_path: Path, missing_key: str) -> None:
    url = f"sqlite:///{tmp_path / 'marker-contract.db'}"
    _provision(url)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    plan = _prepare(sink, ({"id": 1, "name": "one"},), effect_id="92" * 32)
    sink.commit_effect(plan, _CTX)
    engine = create_engine(url)
    ledger = Table("_elspeth_sink_effects", MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        marker = dict(conn.execute(select(ledger).where(ledger.c.effect_id == plan.effect_id)).mappings().one())
    marker.pop(missing_key)

    with pytest.raises(KeyError, match=missing_key):
        sink._result_from_marker(marker, plan, member_count=1)

    engine.dispose()


@pytest.mark.parametrize("missing_key", ["table", "row_count"])
def test_owned_database_marker_descriptor_metadata_requires_every_field(tmp_path: Path, missing_key: str) -> None:
    url = f"sqlite:///{tmp_path / 'marker-descriptor-contract.db'}"
    _provision(url)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    plan = _prepare(sink, ({"id": 1, "name": "one"},), effect_id="93" * 32)
    sink.commit_effect(plan, _CTX)
    engine = create_engine(url)
    ledger = Table("_elspeth_sink_effects", MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        marker = dict(conn.execute(select(ledger).where(ledger.c.effect_id == plan.effect_id)).mappings().one())
    descriptor = json.loads(marker["descriptor_json"])
    descriptor["metadata"].pop(missing_key)
    marker["descriptor_json"] = canonical_json(descriptor)

    with pytest.raises(KeyError, match=missing_key):
        sink._result_from_marker(marker, plan, member_count=1)

    engine.dispose()


def test_sqlite_constraint_diversion_reasons_name_the_failure_kind_not_the_driver_message(tmp_path: Path) -> None:
    """The SQLite half of review-C1C3-residuals-r1 F2 (the PostgreSQL half is a testcontainer test).

    SQLite's own constraint messages name columns and constraints only
    (``UNIQUE constraint failed: reasons.email``), but the reason is built the
    same way on every dialect — from the driver's error code, never its message
    — so no dialect's text can carry a row value into the audit trail.
    """
    url = f"sqlite:///{tmp_path / 'reasons.db'}"
    engine = create_engine(url)
    metadata = MetaData()
    target = Table(
        "reasons",
        metadata,
        Column("id", Integer, nullable=False, unique=True),
        Column("email", Text, nullable=False, unique=True),
        Column("qty", Integer, nullable=False),
        CheckConstraint("qty >= 0", name="qty_non_negative"),
    )
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(target), [{"id": 100, "email": "SNTL_SQLITE_DUP@example.com", "qty": 1}])
    config = {
        **_config(url),
        "table": "reasons",
        "schema": {"mode": "fixed", "fields": ["id: int", "email: str", "qty: int?"]},
    }
    sink = inject_write_failure(DatabaseSink(config))
    plan = _prepare(
        sink,
        (
            {"id": 1, "email": "ok-1@example.com", "qty": 1},
            {"id": 2, "email": "SNTL_SQLITE_DUP@example.com", "qty": 1},
            {"id": 3, "email": "SNTL_SQLITE_CHECK@example.com", "qty": -5},
            {"id": 4, "email": "SNTL_SQLITE_NOTNULL@example.com", "qty": None},
        ),
    )

    committed = sink.commit_effect(plan, _CTX)

    assert committed.diverted_ordinals == (1, 2, 3)
    reasons = [item.reason for item in sink._get_diversions()]
    assert reasons == [
        "Constraint violation: unique_violation (SQLITE_CONSTRAINT_UNIQUE)",
        "Constraint violation: check_violation (SQLITE_CONSTRAINT_CHECK)",
        "Constraint violation: not_null_violation (SQLITE_CONSTRAINT_NOTNULL)",
    ]
    assert not any("SNTL_SQLITE" in reason for reason in reasons)
    engine.dispose()


def test_marker_and_accepted_rows_commit_once_with_constraint_diversion(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'effect.db'}"
    _provision(url)
    engine = create_engine(url)
    target = Table("output", MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(insert(target), [{"id": 2, "name": "existing"}])

    sink = inject_write_failure(DatabaseSink(_config(url)))
    plan = _prepare(sink, ({"id": 1, "name": "one"}, {"id": 2, "name": "duplicate"}, {"id": 3, "name": "three"}))
    assert plan.descriptor_mode is SinkEffectDescriptorMode.RESULT_DERIVED
    assert plan.expected_descriptor is None

    first = sink.commit_effect(plan, _CTX)
    replay = inject_write_failure(DatabaseSink(_config(url))).commit_effect(plan, _CTX)
    reconciled = inject_write_failure(DatabaseSink(_config(url))).reconcile_effect(plan, _CTX)

    assert replay == first
    assert first.accepted_ordinals == (0, 2)
    assert first.diverted_ordinals == (1,)
    assert first.descriptor.metadata == {"table": "output", "row_count": 2}
    assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert reconciled.descriptor == first.descriptor
    assert reconciled.accepted_ordinals == (0, 2)
    assert reconciled.diverted_ordinals == (1,)

    ledger = Table("_elspeth_sink_effects", MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(target)) == 3
        marker = conn.execute(select(ledger).where(ledger.c.effect_id == plan.effect_id)).mappings().one()
    assert json.loads(marker["accepted_ordinals_json"]) == [0, 2]
    assert json.loads(marker["diverted_ordinals_json"]) == [1]
    assert marker["accepted_payload_hash"] == first.descriptor.content_hash
    assert "duplicate" not in marker["diversion_hashes_json"]
    # Full attribution is durable in the marker and bound into the evidence
    # before finalization (elspeth-e0342d547f).
    marker_attribution = json.loads(marker["diversion_hashes_json"])
    assert [set(item) for item in marker_attribution] == [{"error_hash", "ordinal", "reason_hash"}]
    assert marker_attribution[0]["ordinal"] == 1
    assert json.loads(marker["evidence_json"])["diversion_attribution"] == marker_attribution
    # The live diversion log carries the real constraint reason for routing.
    live = sink._get_diversions()
    assert [item.row_index for item in live] == [1]
    assert live[0].reason.startswith("Constraint violation:")
    assert [dict(item) for item in first.evidence["diversion_attribution"]] == marker_attribution
    engine.dispose()


def test_response_loss_recovers_exact_zero_row_result_from_marker(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'zero.db'}"
    _provision(url)
    engine = create_engine(url)
    target = Table("output", MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(insert(target), [{"id": 7, "name": "existing"}])

    rows = ({"id": 7, "name": "duplicate-a"}, {"id": 7, "name": "duplicate-b"})
    plan = _prepare(inject_write_failure(DatabaseSink(_config(url))), rows, effect_id="b" * 64)
    # A fresh instance holds no commit rows; the executor restages them from
    # the durable members before every commit.
    committing = inject_write_failure(DatabaseSink(_config(url)))
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    committing.restage_effect(
        plan,
        SinkEffectPipelineMembersInput(members=members, target_snapshot_members=members, target_delivered_member_count=len(members)),
        _CTX,
    )
    lost_result = committing.commit_effect(plan, _CTX)
    recovered = inject_write_failure(DatabaseSink(_config(url))).reconcile_effect(plan, _CTX)

    assert lost_result.accepted_ordinals == ()
    assert lost_result.diverted_ordinals == (0, 1)
    assert lost_result.descriptor.metadata == {"table": "output", "row_count": 0}
    assert recovered.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert recovered.descriptor == lost_result.descriptor
    assert recovered.accepted_ordinals == ()
    assert recovered.diverted_ordinals == (0, 1)
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(target)) == 1
    engine.dispose()


def test_reconcile_missing_is_not_applied_and_divergent_marker_is_unknown(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'reconcile.db'}"
    _provision(url)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    plan = _prepare(sink, ({"id": 1, "name": "one"},), effect_id="c" * 64)

    missing = sink.reconcile_effect(plan, _CTX)
    assert missing.kind is SinkEffectReconcileKind.NOT_APPLIED

    sink.commit_effect(plan, _CTX)
    engine = create_engine(url)
    ledger = Table("_elspeth_sink_effects", MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(ledger.update().where(ledger.c.effect_id == plan.effect_id).values(plan_hash="f" * 64))
    divergent = inject_write_failure(DatabaseSink(_config(url))).reconcile_effect(plan, _CTX)
    assert divergent.kind is SinkEffectReconcileKind.UNKNOWN
    engine.dispose()


def test_marker_insert_failure_rolls_back_accepted_rows_in_same_transaction(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'atomic-rollback.db'}"
    engine = create_engine(url)
    metadata = MetaData()
    target = Table(
        "output",
        metadata,
        Column("id", Integer, nullable=False, unique=True),
        Column("name", Text, nullable=False),
    )
    ledger = database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    ledger.append_constraint(CheckConstraint("plan_hash = '" + ("f" * 64) + "'", name="force_marker_rejection"))
    metadata.create_all(engine)
    sink = inject_write_failure(DatabaseSink(_config(url)))
    plan = _prepare(sink, ({"id": 1, "name": "one"},), effect_id="e" * 64)

    with pytest.raises(IntegrityError):
        sink.commit_effect(plan, _CTX)

    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(target)) == 0
        assert conn.scalar(select(func.count()).select_from(ledger)) == 0
    engine.dispose()
