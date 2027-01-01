"""Real PostgreSQL proof for atomic Database sink effect markers."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import CheckConstraint, Column, Integer, MetaData, Table, Text, create_engine, func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from tests.fixtures.base_classes import inject_write_failure
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
    SinkEffectTargetUnavailableError,
)
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table

pytestmark = pytest.mark.testcontainer

_CTX = RestrictedSinkEffectContext(
    run_id="run-postgres-effect",
    run_started_at=datetime(2026, 7, 16, tzinfo=UTC),
    operation_id="operation-postgres-effect",
    sink_node_id="sink-postgres-effect",
)


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


def _member(ordinal: int, row: dict[str, object]) -> SinkEffectMember:
    payload = canonical_json(row).encode()
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-pg-{ordinal}",
        row_id=f"row-pg-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json="[]",
        lineage_hash=sha256(b"[]").hexdigest(),
        payload_hash=sha256(payload).hexdigest(),
        row=row,
        member_effect_id=sha256(f"member-pg-{ordinal}".encode()).hexdigest(),
    )


def test_postgres_marker_rows_and_result_partition_commit_atomically(postgres_url: str) -> None:
    engine = create_engine(postgres_url)
    metadata = MetaData()
    target = Table(
        "database_effect_output",
        metadata,
        Column("id", Integer, nullable=False, unique=True),
        Column("name", Text, nullable=False),
    )
    ledger = database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.drop_all(engine, checkfirst=True)
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(target), [{"id": 2, "name": "existing"}])

    config = {
        "url": postgres_url,
        "table": "database_effect_output",
        "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]},
        "if_exists": "append",
        "effect_ledger": {
            "table": "_elspeth_sink_effects",
            "schema_version": 1,
            "permissions": ["select", "insert"],
        },
    }
    sink = inject_write_failure(DatabaseSink(config))
    members = tuple(
        _member(ordinal, row)
        for ordinal, row in enumerate(({"id": 1, "name": "one"}, {"id": 2, "name": "duplicate"}, {"id": 3, "name": "three"}))
    )
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(effect_id="d" * 64, target="{}", predecessor_descriptor=None),
        _CTX,
    )
    plan = sink.prepare_effect(
        SinkEffectPrepareRequest(
            effect_id="d" * 64,
            effect_input=SinkEffectPipelineMembersInput(
                members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
            ),
            inspection=inspection,
        ),
        _CTX,
    )

    effect_input = SinkEffectPipelineMembersInput(
        members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
    )
    racers = [inject_write_failure(DatabaseSink(config)) for _ in range(2)]
    for racer in racers:
        # The executor restages commit rows from durable members before every commit.
        racer.restage_effect(plan, effect_input, _CTX)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(racer.commit_effect, plan, _CTX) for racer in racers]
        committed, concurrent_replay = (future.result(timeout=10) for future in futures)
    recovered = inject_write_failure(DatabaseSink(config)).reconcile_effect(plan, _CTX)

    assert concurrent_replay == committed
    assert committed.accepted_ordinals == (0, 2)
    assert committed.diverted_ordinals == (1,)
    assert recovered.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert recovered.descriptor == committed.descriptor
    assert recovered.accepted_ordinals == committed.accepted_ordinals
    assert recovered.diverted_ordinals == committed.diverted_ordinals
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(target)) == 3
        assert conn.scalar(select(func.count()).select_from(ledger)) == 1
    engine.dispose()


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_deferred_constraint_names_the_commit_failure(postgres_url: str, driver: str) -> None:
    from uuid import uuid4

    from sqlalchemy import UniqueConstraint
    from tests.integration.plugins.sinks.test_database_sink_effects import _config, _prepare

    url = make_url(postgres_url).set(drivername=f"postgresql+{driver}").render_as_string(hide_password=False)
    engine = create_engine(url)
    metadata = MetaData()
    suffix = uuid4().hex
    target = Table(
        f"deferred_{suffix}",
        metadata,
        Column("id", Integer, nullable=False),
        Column("name", Text, nullable=False),
        UniqueConstraint("name", name=f"unique_{suffix}", deferrable=True, initially="DEFERRED"),
    )
    ledger = database_effect_ledger_table(metadata, f"_elspeth_{suffix}")
    metadata.create_all(engine)
    sink = inject_write_failure(
        DatabaseSink(
            _config(url, ledger={"table": ledger.name, "schema_version": 1, "permissions": ["select", "insert"]}) | {"table": target.name}
        )
    )
    try:
        plan = _prepare(sink, ({"id": 1, "name": "INVENTEDVALUE7Q"}, {"id": 2, "name": "INVENTEDVALUE7Q"}))
        with pytest.raises(IntegrityError) as failure:
            sink.commit_effect(plan, _CTX)
        assert "unique_violation (UniqueViolation)" in str(failure.value)
        assert "INVENTEDVALUE7Q" not in str(failure.value)
        assert failure.value.__cause__ is None and failure.value.__context__ is None
        with engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(target)) == 0
            assert conn.scalar(select(func.count()).select_from(ledger)) == 0
    finally:
        sink.close()
        metadata.drop_all(engine)
        engine.dispose()


_DUPLICATE_EMAIL = "SNTL_PG_DUP_EMAIL@example.com"
_CHECK_ROW_EMAIL = "SNTL_PG_CHECK_ROW@example.com"
_NOT_NULL_ROW_EMAIL = "SNTL_PG_NOTNULL_ROW@example.com"
_NOT_A_NUMBER = "SNTL_PG_NOT_A_NUMBER"


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_postgres_constraint_diversion_reasons_carry_no_row_value(postgres_url: str, driver: str) -> None:
    """A diverted row's reason names the failure kind, never the driver's message (review-C1C3-residuals-r1 F2).

    PostgreSQL puts row data in its constraint errors: a unique violation's
    DETAIL is ``Key (email)=(<value>) already exists``, a CHECK or NOT NULL
    violation's is ``Failing row contains (<the whole row>)``, and an invalid
    integer's message quotes the input. The reason is recorded in the audit
    trail and routed, so it is built from the driver's per-SQLSTATE error
    class only. Both PostgreSQL drivers ELSPETH accepts are exercised: bare
    ``postgresql://`` URLs use psycopg2, ``postgresql+psycopg://`` psycopg 3.
    """
    url = make_url(postgres_url).set(drivername=f"postgresql+{driver}").render_as_string(hide_password=False)
    engine = create_engine(url)
    metadata = MetaData()
    target = Table(
        "database_effect_reasons",
        metadata,
        Column("id", Integer, nullable=False, unique=True),
        Column("email", Text, nullable=False, unique=True),
        Column("qty", Integer, nullable=False),
        CheckConstraint("qty >= 0", name="qty_non_negative"),
    )
    database_effect_ledger_table(metadata, "_elspeth_sink_effects_reasons")
    metadata.drop_all(engine, checkfirst=True)
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(target), [{"id": 100, "email": _DUPLICATE_EMAIL, "qty": 1}])
    config = {
        "url": url,
        "table": "database_effect_reasons",
        "schema": {"mode": "fixed", "fields": ["id: int", "email: str", "qty: int?"]},
        "if_exists": "append",
        "effect_ledger": {"table": "_elspeth_sink_effects_reasons", "schema_version": 1, "permissions": ["select", "insert"]},
    }
    sink = inject_write_failure(DatabaseSink(config))
    rows: tuple[dict[str, object], ...] = (
        {"id": 1, "email": "ok-1@example.com", "qty": 1},
        {"id": 2, "email": _DUPLICATE_EMAIL, "qty": 1},
        {"id": 3, "email": _CHECK_ROW_EMAIL, "qty": -5},
        {"id": 4, "email": _NOT_NULL_ROW_EMAIL, "qty": None},
        {"id": 5, "email": "ok-5@example.com", "qty": _NOT_A_NUMBER},
    )
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    effect_id = ("e" if driver == "psycopg" else "f") * 64
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id=effect_id, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(
        SinkEffectPrepareRequest(
            effect_id=effect_id,
            effect_input=SinkEffectPipelineMembersInput(
                members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
            ),
            inspection=inspection,
        ),
        _CTX,
    )

    committed = sink.commit_effect(plan, _CTX)

    assert committed.accepted_ordinals == (0,)
    assert committed.diverted_ordinals == (1, 2, 3, 4)
    reasons = [item.reason for item in sink._get_diversions()]
    assert reasons == [
        # The constraint name is the server's structured CONSTRAINT NAME field
        # (a DDL identifier), not text from the message (review-codexfix-handoffs-r1 M2).
        "Constraint violation: unique_violation (UniqueViolation) on constraint database_effect_reasons_email_key",
        "Constraint violation: check_violation (CheckViolation) on constraint qty_non_negative",
        "Constraint violation: not_null_violation (NotNullViolation)",
        "Constraint violation: data_error (InvalidTextRepresentation)",
    ]
    for sentinel in (_DUPLICATE_EMAIL, _CHECK_ROW_EMAIL, _NOT_NULL_ROW_EMAIL, _NOT_A_NUMBER, "SNTL_PG"):
        assert not any(sentinel in reason for reason in reasons)
    engine.dispose()


@pytest.mark.parametrize("refused", [False, True], ids=["one-batch", "row-by-row"])
@pytest.mark.parametrize("reverse", [False, True], ids=["narrow-first", "wide-first"])
def test_postgres_stores_every_value_of_rows_with_different_fields(postgres_url: str, reverse: bool, refused: bool) -> None:
    engine = create_engine(postgres_url)
    metadata = MetaData()
    target = Table(
        "mixed_fields_output",
        metadata,
        Column("written", Integer, primary_key=True, autoincrement=True),
        Column("id", Integer, unique=True),
        Column("amount", Text),
        Column("note", Text, nullable=False, server_default="no note"),
        Column("level", Integer, server_default="7"),
    )
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.drop_all(engine, checkfirst=True)
    metadata.create_all(engine)
    rows: list[dict[str, object]] = [
        {"id": 1},
        {"id": 2, "amount": "two"},
        {"note": "three", "id": 3},
        {"id": 4, "level": None, "note": "four", "amount": "4"},
    ]
    if reverse:
        rows.reverse()
    if refused:  # a refused row makes the sink insert the rows one at a time
        rows.extend(({"id": 4, "note": "a duplicate id"}, {"id": 5, "colour": "no such column"}))
    sink = inject_write_failure(
        DatabaseSink(
            {
                "url": postgres_url,
                "table": "mixed_fields_output",
                "schema": {"mode": "observed"},
                "if_exists": "append",
                "effect_ledger": {"table": "_elspeth_sink_effects", "schema_version": 1, "permissions": ["select", "insert"]},
            }
        )
    )
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    effect_input = SinkEffectPipelineMembersInput(
        members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
    )
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="b" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="b" * 64, effect_input=effect_input, inspection=inspection), _CTX)

    result = sink.commit_effect(plan, _CTX)

    assert result.accepted_ordinals == (0, 1, 2, 3)
    assert result.diverted_ordinals == ((4, 5) if refused else ())
    absent: dict[str, object] = {"amount": None, "note": "no note", "level": 7}
    with engine.connect() as conn:
        stored = conn.execute(select(target).order_by(target.c.written)).mappings().all()
    assert [{name: value for name, value in row.items() if name != "written"} for row in stored] == [
        {**absent, **rows[ordinal]} for ordinal in result.accepted_ordinals
    ]
    engine.dispose()


@pytest.mark.parametrize("refused", [False, True], ids=["one-batch", "row-by-row"])
def test_postgres_role_with_insert_only_on_the_target_can_write(postgres_url: str, refused: bool) -> None:
    engine = create_engine(postgres_url)
    metadata = MetaData()
    target = Table(
        "insert_only_output",
        metadata,
        Column("written", Integer, primary_key=True, autoincrement=True),
        Column("id", Integer, unique=True),
        Column("note", Text),
    )
    ledger = database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.drop_all(engine, checkfirst=True)
    metadata.create_all(engine)
    url = make_url(postgres_url)
    role = url.set(username="insert_only_writer", password="insert-only")  # secret-scan: allow-this-line
    with engine.begin() as conn:
        if conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'insert_only_writer'")) is None:
            conn.execute(text("CREATE ROLE insert_only_writer LOGIN PASSWORD 'insert-only'"))  # secret-scan: allow-this-line
        conn.execute(text("GRANT USAGE ON SCHEMA public TO insert_only_writer"))
        conn.execute(text(f"GRANT INSERT ON {target.name} TO insert_only_writer"))
        conn.execute(text(f"GRANT USAGE ON SEQUENCE {target.name}_written_seq TO insert_only_writer"))
        conn.execute(text(f"GRANT SELECT, INSERT ON {ledger.name} TO insert_only_writer"))
    rows: list[dict[str, object]] = [{"id": 1}, {"id": 2, "note": "two"}]  # one row per field set
    if refused:  # a refused row makes the sink insert the rows one at a time
        rows.append({"id": 2, "note": "a duplicate id"})
    sink = inject_write_failure(
        DatabaseSink(
            {
                "url": role.render_as_string(hide_password=False),
                "table": target.name,
                "schema": {"mode": "observed"},
                "if_exists": "append",
                "effect_ledger": {"table": ledger.name, "schema_version": 1, "permissions": ["select", "insert"]},
            }
        )
    )
    members = tuple(_member(ordinal, row) for ordinal, row in enumerate(rows))
    effect_input = SinkEffectPipelineMembersInput(
        members=members, target_snapshot_members=members, target_delivered_member_count=len(members)
    )
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="c" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="c" * 64, effect_input=effect_input, inspection=inspection), _CTX)

    result = sink.commit_effect(plan, _CTX)

    assert result.accepted_ordinals == (0, 1)
    assert result.diverted_ordinals == ((2,) if refused else ())
    with engine.connect() as conn:
        assert conn.execute(select(target.c.id, target.c.note).order_by(target.c.id)).all() == [(1, None), (2, "two")]
    engine.dispose()


def test_postgres_that_gives_no_answer_about_a_write_is_asked_again(postgres_url: str) -> None:
    engine = create_engine(postgres_url)
    metadata = MetaData()
    target = Table("asked_again_output", metadata, Column("id", Integer))
    ledger = database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.drop_all(engine, checkfirst=True)
    metadata.create_all(engine)
    role = make_url(postgres_url).set(username="asked_again_writer", password="asked-again")  # secret-scan: allow-this-line
    with engine.begin() as conn:
        if conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'asked_again_writer'")) is None:
            conn.execute(text("CREATE ROLE asked_again_writer LOGIN PASSWORD 'asked-again'"))  # secret-scan: allow-this-line
        conn.execute(text("GRANT USAGE ON SCHEMA public TO asked_again_writer"))
        conn.execute(text(f"GRANT SELECT, INSERT ON {target.name}, {ledger.name} TO asked_again_writer"))
    config = {
        "url": role.render_as_string(hide_password=False),
        "table": target.name,
        "schema": {"mode": "fixed", "fields": ["id: int"]},
        "if_exists": "append",
        "effect_ledger": {"table": ledger.name, "schema_version": 1, "permissions": ["select", "insert"]},
    }
    sink = inject_write_failure(DatabaseSink(config))
    members = (_member(0, {"id": 1}),)
    effect_input = SinkEffectPipelineMembersInput(members=members, target_snapshot_members=members, target_delivered_member_count=1)
    inspection = sink.inspect_effect(SinkEffectInspectionRequest(effect_id="b" * 64, target="{}", predecessor_descriptor=None), _CTX)
    plan = sink.prepare_effect(SinkEffectPrepareRequest(effect_id="b" * 64, effect_input=effect_input, inspection=inspection), _CTX)
    sink.commit_effect(plan, _CTX)

    with engine.begin() as conn:
        conn.execute(text(f"REVOKE SELECT ON {ledger.name} FROM asked_again_writer"))
    with pytest.raises(SinkEffectTargetUnavailableError, match=r"it answered the check with an error \(ProgrammingError\)"):
        sink.reconcile_effect(plan, _CTX)
    with engine.begin() as conn:
        conn.execute(text(f"GRANT SELECT ON {ledger.name} TO asked_again_writer"))
        conn.execute(text("ALTER ROLE asked_again_writer NOLOGIN"))
    with pytest.raises(SinkEffectTargetUnavailableError, match=r"could not be reached .* \(OperationalError\)"):
        inject_write_failure(DatabaseSink(config)).reconcile_effect(plan, _CTX)
    with engine.begin() as conn:
        conn.execute(text("ALTER ROLE asked_again_writer LOGIN"))
    assert sink.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR

    ledger.drop(engine)
    assert sink.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.UNKNOWN
    target.drop(engine)
    with pytest.raises(SinkEffectTargetUnavailableError, match=r"it answered that it has no such table \(NoSuchTableError\)"):
        sink.reconcile_effect(plan, _CTX)
    engine.dispose()
