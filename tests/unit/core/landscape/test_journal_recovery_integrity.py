"""Recovery must distinguish an EOF tear from changed committed evidence."""

from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, create_engine, event, select, text
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape import journal as journal_module
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.journal import JournalStatus, JournalTicket, LandscapeJournal, defer_journal_delivery
from elspeth.core.landscape.schema import sidecar_journal_outbox_table, sidecar_journal_receipts_table
from elspeth.core.payload_ledger.durability import PayloadDurabilityError
from tests.unit.core.landscape.test_journal import _insert_outbox_batch, _outbox_records


def test_page_budget_keeps_an_oversized_transaction_indivisible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "journal.jsonl"
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    journal = LandscapeJournal(str(path), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    small = len(json.dumps(_outbox_records("a")))
    monkeypatch.setattr(journal_module, "_PAGE_BYTES", 2 * small)
    for batch_id, size in (("a", 1), ("b", 5), ("c", 1), ("d", 1)):
        _insert_outbox_batch(engine, journal, batch_id, _outbox_records(batch_id, size=size))
    journal.attach(engine)
    tickets = [JournalTicket(journal._owner_key, batch) for batch in "abcd"]
    try:
        assert journal.drain_page() == (tickets[0],)
        assert journal.resolve(tickets[1]) is JournalStatus.PENDING
        assert journal.drain_page() == (tickets[1],)
        assert journal.drain_page() == tuple(tickets[2:])
        assert journal.drain_page() == ()
        assert journal.resolve(tickets[0]) is JournalStatus.DELIVERED
        assert journal.resolve(JournalTicket(journal._owner_key, "e")) is JournalStatus.UNKNOWN
        with pytest.raises(ValueError, match="destination"):
            journal.resolve(JournalTicket("0" * 64, "a"))
        assert [json.loads(line)["journal_batch_id"] for line in path.read_bytes().splitlines()] == list("abbbbbcd")
    finally:
        engine.dispose()


@pytest.mark.parametrize("committed", [False, True])
def test_deferred_ack_crash_resolves_by_exact_ticket_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    path = tmp_path / "journal.jsonl"
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    engine = create_engine(url, pool_size=1, max_overflow=0)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE rows(id integer)")
    journal.attach(engine)
    commit = journal._dialect_do_commit
    assert commit is not None

    def lose_ack(connection: Any) -> None:
        if committed:
            commit(connection)
        raise OSError("lost acknowledgement")

    monkeypatch.setattr(journal, "_dialect_do_commit", lose_ack)
    try:
        with defer_journal_delivery(engine) as delivery:
            with defer_journal_delivery(engine) as nested, engine.begin() as conn:
                assert nested is delivery
                conn.exec_driver_sql("INSERT INTO rows VALUES (1)")
            (ticket,) = delivery.tickets
            assert journal.resolve(ticket) is JournalStatus.PENDING
            assert not path.exists()
        published = path.read_bytes()
        assert json.loads(published)["journal_batch_id"] == ticket.batch_id
    finally:
        engine.dispose()
    engine = create_engine(url)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    journal.attach(engine)
    try:
        assert journal.resolve(ticket) is (JournalStatus.DELIVERED if committed else JournalStatus.PENDING)
        journal.recover_pending(engine)
        assert journal.resolve(ticket) is JournalStatus.DELIVERED
        assert path.read_bytes() == published
        with engine.connect() as conn:
            assert conn.scalars(text("SELECT id FROM rows")).all() == [1]
    finally:
        engine.dispose()


def test_checkin_discards_failed_commit_tickets_before_pool_reuse(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0)
    journal = LandscapeJournal(str(tmp_path / "journal.jsonl"), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE rows(id integer)")
    journal.attach(engine)

    def fail_after_journal(conn: Connection) -> None:
        assert conn.scalar(select(sidecar_journal_outbox_table.c.batch_id))
        raise ValueError("late refusal")

    event.listen(engine, "commit", fail_after_journal)
    try:
        with pytest.raises(ValueError, match="late refusal"), engine.begin() as conn:
            driver = conn.connection.driver_connection
            conn.exec_driver_sql("INSERT INTO rows VALUES (1)")
        event.remove(engine, "commit", fail_after_journal)
        with defer_journal_delivery(engine) as delivery:
            with engine.begin() as conn:
                assert conn.connection.driver_connection is driver
                conn.exec_driver_sql("INSERT INTO rows VALUES (2)")
            (ticket,) = delivery.tickets
        assert journal.resolve(ticket) is JournalStatus.DELIVERED
        with engine.connect() as conn:
            assert conn.scalars(text("SELECT id FROM rows")).all() == [2]
    finally:
        engine.dispose()


def test_weak_sqlite_transaction_cannot_publish_or_ack(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0)
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE rows(id integer)")
        conn.exec_driver_sql("PRAGMA synchronous=NORMAL")
    _insert_outbox_batch(engine, journal, "a", _outbox_records("a"))
    journal.attach(engine)
    try:
        with pytest.raises(PayloadDurabilityError), engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO rows VALUES (1)")
        with pytest.raises(PayloadDurabilityError):
            journal.drain_page()
        assert not path.exists()
        with engine.begin() as conn:
            assert conn.scalars(select(sidecar_journal_outbox_table.c.batch_id)).all() == ["a"]
            assert conn.scalar(text("SELECT id FROM rows")) is None
            conn.exec_driver_sql("PRAGMA synchronous=FULL")
        assert journal.drain_page() == (JournalTicket(journal._owner_key, "a"),)
    finally:
        engine.dispose()


def test_postcommit_contention_reports_exact_ticket_for_retry(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    journal = LandscapeJournal(str(tmp_path / "journal.jsonl"), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE rows(id integer)")
    journal.attach(engine)
    try:
        with patch.object(journal, "_read_page", side_effect=sqlite3.OperationalError("locked")), capture_logs() as events:
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO rows VALUES (1)")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                journal.recover_pending(engine)
        with engine.connect() as conn:
            assert conn.scalars(text("SELECT id FROM rows")).all() == [1]
            ticket = JournalTicket(journal._owner_key, conn.execute(select(sidecar_journal_outbox_table.c.batch_id)).scalar_one())
        (failure,) = [entry for entry in events if entry["event"] == "journal_outbox_delivery_unknown"]
        assert failure["owner"] == ticket.journal_owner
        assert failure["batches"] == [ticket.batch_id]
        assert journal.resolve(ticket) is JournalStatus.PENDING
        assert journal.drain_page() == (ticket,)
    finally:
        engine.dispose()


@pytest.mark.parametrize("deferred", [False, True], ids=["immediate", "deferred"])
@pytest.mark.parametrize("interface", [False, True], ids=["operational", "interface"])
def test_sqlcipher_postcommit_failure_leaves_exact_ticket_for_retry(tmp_path: Path, deferred: bool, interface: bool) -> None:
    sqlcipher = pytest.importorskip("sqlcipher3")
    error = sqlcipher.InterfaceError if interface else sqlcipher.OperationalError
    open_db = LandscapeDB.from_url if deferred else LandscapeDB
    with open_db(f"sqlite:///{tmp_path / 'audit.db'}", passphrase="journal test", dump_to_jsonl=True) as db:
        journal = db.journal
        assert journal is not None
        with db.engine.begin() as conn:
            assert isinstance(conn.connection.driver_connection, sqlcipher.Connection)
            conn.exec_driver_sql("CREATE TABLE journal_probe(id integer)")
        with patch.object(journal, "_read_page", side_effect=error("driver detail")), capture_logs() as events:
            with defer_journal_delivery(db.engine) if deferred else nullcontext(), db.engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO journal_probe VALUES (1)")
            with pytest.raises(error, match="driver detail"):
                journal.recover_pending(db.engine)
        with db.engine.connect() as conn:
            assert conn.scalars(text("SELECT id FROM journal_probe")).all() == [1]
            ticket = JournalTicket(journal._owner_key, conn.execute(select(sidecar_journal_outbox_table.c.batch_id)).scalar_one())
        (failure,) = [entry for entry in events if entry["event"] == "journal_outbox_delivery_unknown"]
        assert failure["owner"] == ticket.journal_owner
        assert failure["batches"] == [ticket.batch_id]
        assert failure["status"] == "unknown" and failure["error_type"] == error.__name__
        assert "driver detail" not in str(failure)
        assert journal.resolve(ticket) is JournalStatus.PENDING
        assert journal.drain_page() == (ticket,)
        assert journal.resolve(ticket) is JournalStatus.DELIVERED
        assert journal.drain_page() == ()


@pytest.mark.parametrize("kind", ["programming", "integrity", "interrupt"])
def test_sqlcipher_postcommit_preserves_fatal_errors(tmp_path: Path, kind: str) -> None:
    sqlcipher = pytest.importorskip("sqlcipher3")
    error = {"programming": sqlcipher.ProgrammingError, "integrity": AuditIntegrityError, "interrupt": KeyboardInterrupt}[kind]
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", passphrase="journal test", dump_to_jsonl=True) as db:
        journal = db.journal
        assert journal is not None
        with db.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE journal_probe(id integer)")
        with (
            patch.object(journal, "_read_page", side_effect=error("fatal")),
            pytest.raises(error, match="fatal"),
            db.engine.begin() as conn,
        ):
            conn.exec_driver_sql("INSERT INTO journal_probe VALUES (1)")


def test_live_drain_bounds_backlog_and_preserves_exact_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "journal.jsonl"
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE rows(id integer)")
    batches = [f"{value:032x}" for value in range(20, 0, -1)]
    for batch_id in batches:
        _insert_outbox_batch(engine, journal, batch_id, _outbox_records(batch_id))
    journal.attach(engine)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO rows VALUES (5)"))
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT id FROM rows")) == 5
            pending = conn.scalars(select(sidecar_journal_outbox_table.c.batch_id).order_by(sidecar_journal_outbox_table.c.sequence)).all()
            assert 1 < len(pending) < len(batches)
        published = [json.loads(line)["journal_batch_id"] for line in path.read_bytes().splitlines()]
        assert published + list(pending[:-1]) == batches
        boundary = path.read_bytes().splitlines(keepends=True)
        last_start = sum(map(len, boundary[:-1]))
        assert last_start > 0
        reads: list[tuple[int, int]] = []
        open_sidecar = journal._open_owner_only_read_write

        def observe_boundary() -> BinaryIO:
            handle = open_sidecar()
            read = handle.read

            def observed_read(size: int = -1) -> bytes:
                reads.append((handle.tell(), size))
                return read(size)

            monkeypatch.setattr(handle, "read", observed_read)
            return handle

        monkeypatch.setattr(journal, "_open_owner_only_read_write", observe_boundary)
        journal.recover_pending(engine)
        journal.recover_pending(engine)
        assert min(position for position, _ in reads) == last_start
        assert all(size >= 0 for _, size in reads)
        with engine.connect() as conn:
            receipts = conn.execute(select(sidecar_journal_receipts_table).order_by(sidecar_journal_receipts_table.c.sequence)).all()
            assert not conn.execute(select(sidecar_journal_outbox_table)).all()
        assert [r.batch_id for r in receipts] == [*batches, pending[-1]]
        lines = path.read_bytes().splitlines(keepends=True)
        offset = 0
        for receipt, line in zip(receipts, lines, strict=True):
            assert json.loads(line)["journal_batch_id"] == receipt.batch_id
            assert receipt.journal_owner == journal._owner_key
            assert receipt.start_offset == offset
            offset += len(line)
            assert receipt.end_offset == offset
            assert receipt.payload_sha256 == sha256(line).hexdigest()
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", ["removed", "truncated", "altered", "extra"])
def test_checkpoint_refuses_changed_durable_boundary(tmp_path: Path, change: str) -> None:
    path = tmp_path / "journal.jsonl"
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    _insert_outbox_batch(engine, journal, "a", _outbox_records("a"))
    journal.attach(engine)
    journal.recover_pending(engine)
    try:
        original = path.read_bytes()
        if change == "removed":
            path.unlink()
        elif change == "truncated":
            path.write_bytes(original[:-1])
        elif change == "altered":
            path.write_bytes(original.replace(b"row-0", b"row-1"))
        else:
            path.write_bytes(original + original)
        before = path.read_bytes() if path.exists() else None
        assert before != original
        with pytest.raises(AuditIntegrityError):
            journal.recover_pending(engine)
        assert (path.read_bytes() if path.exists() else None) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("fail_on_error", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        ("journal_batch_ordinal", False),
        ("journal_batch_ordinal", 0.0),
        ("journal_batch_size", True),
        ("journal_batch_size", 1.0),
    ],
)
def test_recovery_refuses_numeric_metadata_impostors_without_appending_or_acknowledging(
    tmp_path: Path, field: str, value: bool | float, fail_on_error: bool
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=fail_on_error)
    records = json.loads(json.dumps(_outbox_records("a" * 32)))
    records[0][field] = value
    _insert_outbox_batch(engine, journal, "a" * 32, records)
    original_bytes = b"{}\n"
    path.write_bytes(original_bytes)
    path.chmod(0o600)
    journal.attach(engine)
    with engine.connect() as conn:
        before = conn.execute(select(sidecar_journal_outbox_table)).all()
    try:
        with pytest.raises(AuditIntegrityError, match="metadata is inconsistent"):
            journal.recover_pending(engine)
        assert path.read_bytes() == original_bytes
        with engine.connect() as conn:
            assert conn.execute(select(sidecar_journal_outbox_table)).all() == before
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "corruption",
    ["invalid-json", "not-list", "empty", "non-object", "missing-id", "wrong-id", "wrong-ordinal", "wrong-size"],
)
def test_recovery_preserves_corrupt_outbox_until_evidence_is_repaired(tmp_path: Path, corruption: str) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=True)
    batch_id = "a" * 32
    records = _outbox_records(batch_id, size=2)
    raw = json.loads(json.dumps(records))
    if corruption == "invalid-json":
        encoded = "["
    elif corruption == "not-list":
        encoded = "{}"
    elif corruption == "empty":
        encoded = "[]"
    elif corruption == "non-object":
        encoded = "[1]"
    else:
        if corruption == "missing-id":
            del raw[0]["journal_batch_id"]
        elif corruption == "wrong-id":
            raw[0]["journal_batch_id"] = "b" * 32
        elif corruption == "wrong-ordinal":
            raw[1]["journal_batch_ordinal"] = 0
        else:
            raw[0]["journal_batch_size"] = 3
        encoded = json.dumps(raw)
    _insert_outbox_batch(engine, journal, batch_id, records)
    with engine.begin() as conn:
        conn.execute(sidecar_journal_outbox_table.update().values(records_json=encoded))
    journal.attach(engine)
    with engine.connect() as conn:
        before = conn.execute(select(sidecar_journal_outbox_table)).all()
    with pytest.raises(AuditIntegrityError):
        journal.recover_pending(engine)
    with engine.connect() as conn:
        assert conn.execute(select(sidecar_journal_outbox_table)).all() == before
    assert not path.exists()
    connection = engine.raw_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("UPDATE sidecar_journal_outbox SET records_json = ?", (json.dumps(records),))
        connection.commit()
        cursor.close()
    finally:
        connection.close()
    journal.recover_pending(engine)
    journal.recover_pending(engine)
    assert path.read_text().splitlines() == [journal._serialize_record(record) for record in records]
    with engine.connect() as conn:
        assert conn.execute(select(sidecar_journal_outbox_table)).all() == []
    engine.dispose()


@pytest.mark.parametrize(
    "corruption",
    [
        "missing-ordinal",
        "wrong-size",
        "string-ordinal",
        "wrong-ordinal",
        "changed-content",
        "duplicate",
        "partial-then-unrelated",
        "unacknowledged-history",
        "invalid-utf8",
        "unrecognized-tail",
        "changed-second-tail",
        "complete-with-tail",
    ],
)
def test_recovery_refuses_changed_sidecar_without_acknowledging(tmp_path: Path, corruption: str) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=True)
    batch_id = "a" * 32
    records = _outbox_records(batch_id, size=2)
    _insert_outbox_batch(engine, journal, batch_id, records)
    expected = [journal._serialize_record(record).encode() + b"\n" for record in records]
    first = dict(records[0])
    if corruption == "missing-ordinal":
        del first["journal_batch_ordinal"]
    elif corruption == "wrong-size":
        first["journal_batch_size"] = 3
    elif corruption == "string-ordinal":
        first["journal_batch_ordinal"] = "0"
    elif corruption == "wrong-ordinal":
        first["journal_batch_ordinal"] = 1
    elif corruption == "changed-content":
        first["statement"] = "DELETE FROM rows"
    if corruption in {"missing-ordinal", "wrong-size", "string-ordinal", "wrong-ordinal", "changed-content"}:
        data = json.dumps(first).encode() + b"\n"
    elif corruption == "duplicate":
        data = b"".join(expected + expected)
    elif corruption == "partial-then-unrelated":
        data = expected[0] + b"{}\n"
    elif corruption == "unacknowledged-history":
        data = b"\n{}\n" + expected[0]
    elif corruption == "invalid-utf8":
        data = b"\xff\n"
    elif corruption == "unrecognized-tail":
        data = b"garbled"
    elif corruption == "changed-second-tail":
        data = expected[0] + b"garbled"
    else:
        data = b"".join(expected) + b"garbled"
    path.write_bytes(data)
    path.chmod(0o600)
    journal.attach(engine)
    with engine.connect() as conn:
        before = conn.execute(select(sidecar_journal_outbox_table)).all()
    with pytest.raises(AuditIntegrityError):
        journal.recover_pending(engine)
    assert path.read_bytes() == data
    with engine.connect() as conn:
        assert conn.execute(select(sidecar_journal_outbox_table)).all() == before
    path.write_bytes(b"")
    journal.recover_pending(engine)
    journal.recover_pending(engine)
    assert path.read_bytes() == b"".join(expected)
    engine.dispose()


@pytest.mark.parametrize("tear", ["first-record", "after-first-record", "second-record", "complete-without-newline"])
def test_exact_committed_eof_prefix_recovers_once(tmp_path: Path, tear: str) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=True)
    # The bytes preceding the interrupted append must have a durable owner.
    _insert_outbox_batch(engine, journal, "b" * 32, _outbox_records("b" * 32))
    journal.attach(engine)
    journal.recover_pending(engine)
    prefix = path.read_bytes()
    records = _outbox_records("a" * 32, size=2)
    producer = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        _insert_outbox_batch(producer, journal, "a" * 32, records)
    finally:
        producer.dispose()
    lines = [journal._serialize_record(record).encode() + b"\n" for record in records]
    if tear == "first-record":
        data = lines[0][:20]
    elif tear == "after-first-record":
        data = lines[0]
    elif tear == "second-record":
        data = lines[0] + lines[1][:20]
    else:
        data = b"".join(lines)[:-1]
    path.write_bytes(prefix + data)
    path.chmod(0o600)
    journal.recover_pending(engine)
    journal.recover_pending(engine)
    assert path.read_bytes() == prefix + b"".join(lines)
    with engine.connect() as conn:
        assert conn.execute(select(sidecar_journal_outbox_table)).all() == []
    engine.dispose()
