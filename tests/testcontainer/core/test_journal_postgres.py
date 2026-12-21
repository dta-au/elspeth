"""Real PostgreSQL commit-failure durability tests for the JSONL journal."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Lock, Thread
from typing import cast

import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, String, Table, bindparam, create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError
from sqlalchemy.exc import OperationalError
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.journal import JournalRecord, JournalStatus, LandscapeJournal, defer_journal_delivery
from elspeth.core.landscape.schema import sidecar_journal_outbox_table, sidecar_journal_receipts_table
from elspeth.core.landscape.transaction_ownership import install_transaction_ownership
from elspeth.core.payload_ledger.durability import PayloadDurabilityError
from elspeth.core.payload_store import FilesystemPayloadStore

pytestmark = pytest.mark.testcontainer


class _ConcurrentProbeJournal(LandscapeJournal):
    """Force unfenced PostgreSQL drains past publication checks together."""

    def __init__(self, path: str, barrier: Barrier) -> None:
        super().__init__(path, fail_on_error=True)
        self._barrier = barrier
        self._probe_lock = Lock()
        self._probe_used = False

    def _append_payload_locked(self, payload: str, record_count: int) -> bool:
        with self._probe_lock:
            probe = not self._probe_used
            self._probe_used = True
        if probe:
            with suppress(BrokenBarrierError):
                self._barrier.wait(timeout=1)
        return super()._append_payload_locked(payload, record_count)


@pytest.fixture
def postgres_engine() -> Iterator[Engine]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        engine = create_engine(postgres_url)
        try:
            yield engine
        finally:
            engine.dispose()


def test_postgres_prepared_payloads_follow_bound_update_id_and_savepoints(postgres_engine: Engine, tmp_path: Path) -> None:
    install_transaction_ownership(postgres_engine)
    calls = Table(
        "calls", MetaData(), Column("call_id", String, primary_key=True), Column("request_ref", String), Column("response_ref", String)
    )
    calls.create(postgres_engine)
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    store = FilesystemPayloadStore(tmp_path / "payloads")
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=True, include_payloads=True, payload_base_path=str(store.base_path))
    journal.attach(postgres_engine)
    req, resp = store.store(b"request"), store.store(b"response")
    first = journal.prepare_call(request_ref=req, response_ref=None)
    both = journal.prepare_call(request_ref=req, response_ref=resp)
    assert first is not None and both is not None
    stmt = calls.update().where(calls.c.call_id == bindparam("journal_call_id", "final")).values(request_ref=req, response_ref=resp)
    with postgres_engine.begin() as conn:
        conn.execute(calls.insert().values(call_id="final", request_ref=req, response_ref=None), execution_options=first.bind("final"))
        savepoint = conn.begin_nested()
        conn.execute(stmt, execution_options=both.bind("obsolete"))
        savepoint.rollback()
    with pytest.raises(AuditIntegrityError, match="final call ID"), postgres_engine.begin() as conn:
        conn.execute(stmt, execution_options=both.bind("obsolete"))
    with postgres_engine.begin() as conn:
        assert conn.scalar(select(calls.c.response_ref)) is None
        conn.execute(stmt, execution_options=both.bind("final"))
    inserted, updated = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert inserted["request_payload"] == updated["request_payload"] == "request"
    assert inserted["response_ref"] is None
    assert updated["response_payload"] == "response"
    assert updated["parameters"]["journal_call_id"] == "final"


def test_postgres_refuses_weak_business_commit_and_drain(postgres_engine: Engine, tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    rows = Table("journal_rows", MetaData(), Column("id", Integer, primary_key=True))
    rows.create(postgres_engine)
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    journal.attach(postgres_engine)
    with pytest.raises(PayloadDurabilityError), postgres_engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        conn.execute(rows.insert().values(id=1))
    with pytest.raises(PayloadDurabilityError), defer_journal_delivery(postgres_engine) as delivery:
        with postgres_engine.begin() as conn:
            conn.execute(rows.insert().values(id=2))
        (ticket,) = delivery.tickets
        assert journal.resolve(ticket) is JournalStatus.PENDING
        with postgres_engine.begin() as conn:
            conn.exec_driver_sql("SET synchronous_commit = off")
    assert not path.exists()
    with pytest.raises(PayloadDurabilityError):
        journal.resolve(ticket)
    with postgres_engine.begin() as conn:
        conn.exec_driver_sql("RESET synchronous_commit")
        assert conn.scalars(select(rows.c.id)).all() == [2]
        assert conn.scalar(select(sidecar_journal_receipts_table.c.batch_id)) is None
    assert journal.drain_page() == (ticket,)
    assert journal.resolve(ticket) is JournalStatus.DELIVERED
    assert json.loads(path.read_bytes())["journal_batch_id"] == ticket.batch_id


def test_postgres_deferred_constraint_commit_failure_publishes_no_records(
    postgres_engine: Engine,
    tmp_path: Path,
) -> None:
    journal_path = tmp_path / "journal.jsonl"
    metadata = MetaData()
    parent = Table("journal_parent", metadata, Column("id", Integer, primary_key=True))
    child = Table(
        "journal_child",
        metadata,
        Column("id", Integer, primary_key=True),
        Column(
            "parent_id",
            Integer,
            ForeignKey(parent.c.id, deferrable=True, initially="DEFERRED"),
            nullable=False,
        ),
    )
    metadata.create_all(postgres_engine)
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    journal = LandscapeJournal(str(journal_path), fail_on_error=True)
    journal.attach(postgres_engine)

    with postgres_engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(child.insert().values(id=1, parent_id=999))
        with pytest.raises(SQLAlchemyIntegrityError):
            transaction.commit()
        connection.rollback()

    assert not journal_path.exists() or journal_path.read_text(encoding="utf-8") == ""
    with postgres_engine.connect() as connection:
        assert connection.scalar(select(child.c.id)) is None


def test_postgres_committed_batch_is_published_and_outbox_acknowledged(
    postgres_engine: Engine,
    tmp_path: Path,
) -> None:
    journal_path = tmp_path / "journal.jsonl"
    metadata = MetaData()
    rows = Table("journal_rows", metadata, Column("id", Integer, primary_key=True))
    metadata.create_all(postgres_engine)
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    journal = LandscapeJournal(str(journal_path), fail_on_error=True)
    journal.attach(postgres_engine)

    with postgres_engine.begin() as connection:
        connection.execute(rows.insert().values(id=1))

    records = journal_path.read_text(encoding="utf-8").splitlines()
    assert len(records) == 1
    with postgres_engine.connect() as connection:
        assert connection.execute(select(sidecar_journal_outbox_table)).all() == []


def test_postgres_allocates_sequences_in_destination_commit_order(postgres_engine: Engine, tmp_path: Path) -> None:
    """A delayed producer must not be overtaken before its reserved batch becomes visible."""
    path = tmp_path / "ordered.jsonl"
    rows = Table("journal_rows", MetaData(), Column("id", Integer, primary_key=True))
    rows.create(postgres_engine)
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    journal.attach(postgres_engine)
    with postgres_engine.begin() as first:
        first.execute(rows.insert().values(id=1))
        journal._prepare_commit(first)
        with pytest.raises(OperationalError, match="lock timeout"), postgres_engine.begin() as second:
            second.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
            second.execute(rows.insert().values(id=2))
        assert not path.exists()
    with postgres_engine.begin() as second:
        second.execute(rows.insert().values(id=2))
    with postgres_engine.connect() as conn:
        assert conn.scalars(select(rows.c.id).order_by(rows.c.id)).all() == [1, 2]
        receipts = conn.execute(select(sidecar_journal_receipts_table).order_by(sidecar_journal_receipts_table.c.sequence)).all()
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [record["parameters"]["id"] for record in records] == [1, 2]
    assert [record["journal_batch_id"] for record in records] == [receipt.batch_id for receipt in receipts]


def test_postgres_concurrent_same_owner_recovery_publishes_batch_once(
    postgres_engine: Engine,
    tmp_path: Path,
) -> None:
    journal_path = tmp_path / "shared.jsonl"
    sidecar_journal_outbox_table.create(postgres_engine)
    sidecar_journal_receipts_table.create(postgres_engine)
    barrier = Barrier(2)
    journal_a = _ConcurrentProbeJournal(str(journal_path), barrier)
    journal_b = _ConcurrentProbeJournal(str(journal_path), barrier)
    batch_id = "f" * 32
    record = cast(
        JournalRecord,
        {
            "timestamp": "2026-01-15T12:00:00+00:00",
            "statement": "INSERT INTO rows (id) VALUES (%s)",
            "parameters": ["row-1"],
            "executemany": False,
            "journal_batch_id": batch_id,
            "journal_batch_ordinal": 0,
            "journal_batch_size": 1,
        },
    )
    with postgres_engine.begin() as connection:
        connection.execute(
            sidecar_journal_outbox_table.insert().values(
                batch_id=batch_id,
                journal_owner=journal_a._owner_key,
                created_at=datetime.now(UTC),
                records_json=json.dumps([record]),
            )
        )

    url = postgres_engine.url.render_as_string(hide_password=False)
    engine_a = create_engine(url)
    engine_b = create_engine(url)
    journal_a.attach(engine_a)
    journal_b.attach(engine_b)
    errors: list[BaseException] = []

    def recover(journal: LandscapeJournal, engine: Engine) -> None:
        try:
            journal.recover_pending(engine)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        Thread(target=recover, args=(journal_a, engine_a)),
        Thread(target=recover, args=(journal_b, engine_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(journal_path.read_text(encoding="utf-8").splitlines()) == 1
    with postgres_engine.connect() as connection:
        assert connection.execute(select(sidecar_journal_outbox_table)).all() == []
    engine_a.dispose()
    engine_b.dispose()
