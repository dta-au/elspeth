"""Journal payload preparation against real call writers and configured roots."""

from __future__ import annotations

import json
from pathlib import Path
from time import monotonic

import pytest
from sqlalchemy import Column, MetaData, String, Table, event, select

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadAttemptError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape import journal as journal_module
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.journal_payloads import JournalHold
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import calls_table, sidecar_journal_outbox_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.admission import admit_run_on
from elspeth.core.payload_ledger.liveness import NestedAcquisitionError
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN, _header, _reserve, _seat
from tests.unit.core.payload_ledger.test_store import _store


def _open_journal(tmp_path: Path, *, strict: bool, root: str = "journal-root") -> LandscapeDB:
    return LandscapeDB.from_url(
        f"sqlite:///{tmp_path / 'audit.db'}",
        dump_to_jsonl=True,
        dump_to_jsonl_path=str(tmp_path / "audit.jsonl"),
        dump_to_jsonl_include_payloads=True,
        dump_to_jsonl_payload_base_path=str(tmp_path / root),
        dump_to_jsonl_fail_on_error=strict,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
    )


def _operation(first: RecorderFactory) -> str:
    register_test_node(first.data_flow, "run", "source", node_type=NodeType.SOURCE, plugin_name="csv")
    return first.execution.begin_operation("source", "source_load", coordination_token=leader_coordination_token(first, "run")).operation_id


@pytest.mark.parametrize("explicit", [False, True])
def test_enrichment_uses_configured_root_and_final_call_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    reader = FilesystemPayloadStore(tmp_path / "journal-root")
    reader.store(b"{}")
    request_ref = reader.store(b'{"existing":1}')
    response_ref = reader.store(b'{"answer":2}')
    db = _open_journal(tmp_path, strict=True)
    try:
        store = active_run_payload(db, tmp_path / "main-root", "run")
        assert store.store(b'{"existing":1}') == request_ref
        first = RecorderFactory(db, payload_store=store)
        second = RecorderFactory(db, payload_store=store)
        operation_id = _operation(first)
        first_token, second_token = leader_coordination_token(first, "run"), leader_coordination_token(second, "run")
        assert first.execution.allocate_operation_call_index(operation_id, coordination_token=first_token) == 0
        assert second.execution.allocate_operation_call_index(operation_id, coordination_token=second_token) == 0
        first.execution.record_operation_call(
            operation_id, CallType.HTTP, CallStatus.SUCCESS, request_data=RawCallPayload({}), call_index=0, coordination_token=first_token
        )

        reads: list[str] = []
        retrieve = FilesystemPayloadStore.retrieve
        bounded = FilesystemPayloadStore.retrieve_bounded

        def observe(source: FilesystemPayloadStore, ref: str) -> None:
            require_no_active_transaction(db.engine)
            assert source.base_path == reader.base_path
            reads.append(ref)

        def unbounded_read(source: FilesystemPayloadStore, ref: str) -> bytes:
            observe(source, ref)
            return retrieve(source, ref)

        def bounded_read(source: FilesystemPayloadStore, ref: str, *, max_bytes: int) -> bytes | None:
            observe(source, ref)
            return bounded(source, ref, max_bytes=max_bytes)

        monkeypatch.setattr(FilesystemPayloadStore, "retrieve", unbounded_read)
        monkeypatch.setattr(FilesystemPayloadStore, "retrieve_bounded", bounded_read)
        recorded = second.execution.record_operation_call(
            operation_id,
            CallType.LLM,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"existing": 1}),
            response_data=RawCallPayload({"answer": 2}),
            request_ref=request_ref,
            call_id="governed" if explicit else None,
            call_index=0,
            coordination_token=second_token,
        )
        assert recorded.call_index == 1
        assert recorded.call_id == ("governed" if explicit else f"call_{operation_id}_1")
        assert reads == [request_ref, request_ref, response_ref]
        rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_bytes().splitlines()]
        inserted, updated = [row for row in rows if "request_ref" in row and row["request_ref"] == request_ref]
        assert inserted["request_payload"] == updated["request_payload"] == '{"existing":1}'
        assert inserted["response_ref"] is None
        assert updated["response_ref"] == response_ref
        assert updated["response_payload"] == '{"answer":2}'
        for row in (inserted, updated):
            assert recorded.call_id in row["parameters"]
            assert all(not key.startswith("_") for key in row)
    finally:
        db.close()


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("alternate", ["missing", "corrupt"])
def test_alternate_identity_precedes_available_main_bytes(tmp_path: Path, strict: bool, alternate: str) -> None:
    reader = FilesystemPayloadStore(tmp_path / "journal-root")
    db = _open_journal(tmp_path, strict=strict)
    try:
        main = active_run_payload(db, tmp_path / "main-root", "run")
        ref = main.store(b'{"existing":1}')
        if alternate == "corrupt":
            assert reader.store(b'{"existing":1}') == ref
            (reader.base_path / ref[:2] / ref).write_bytes(b"different")
        factory = RecorderFactory(db, payload_store=main)
        operation_id = _operation(factory)
        token = leader_coordination_token(factory, "run")

        def record() -> None:
            factory.execution.record_operation_call(
                operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"existing": 1}),
                request_ref=ref,
                coordination_token=token,
            )

        if alternate == "corrupt" or strict:
            with pytest.raises(AuditIntegrityError if alternate == "corrupt" else PayloadNotFoundError):
                record()
            with db.engine.connect() as conn:
                assert conn.execute(select(calls_table)).all() == []
        else:
            record()
            rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_bytes().splitlines()]
            (row,) = [row for row in rows if "request_ref" in row]
            assert row["request_ref"] == ref
            assert row["request_payload"] is None
            assert row["request_payload_error"].startswith("payload_read_failed:")
    finally:
        db.close()


def test_same_root_supplied_bytes_must_match_the_exact_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = FilesystemPayloadStore(tmp_path / "journal-root")
    ref = reader.store(b"body")
    with _open_journal(tmp_path, strict=False) as db:
        journal = db.journal
        assert journal is not None

        def unexpected(*args: object, **kwargs: object) -> None:
            raise AssertionError("verified supplied bytes should not need a second read")

        monkeypatch.setattr(FilesystemPayloadStore, "retrieve_bounded", unexpected)
        prepared = journal.prepare_call(request_ref=ref, response_ref=None, source=reader, request_bytes=b"body")
        assert prepared is not None and prepared.request is not None
        assert prepared.request.resolve(strict=False) == ("body", None)
        changed = journal.prepare_call(request_ref=ref, response_ref=None, source=reader, request_bytes=b"other")
        assert changed is not None and changed.request is not None
        with pytest.raises(AuditIntegrityError, match="declared reference"):
            changed.request.resolve(strict=False)


def test_oversize_is_explicit_and_distinct_from_absent_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = FilesystemPayloadStore(tmp_path / "journal-root")
    ref = reader.store(b"body")
    with _open_journal(tmp_path, strict=False) as db:
        journal = db.journal
        assert journal is not None
        monkeypatch.setitem(journal_module._MAX_INLINE_BYTES, "sqlite", 3)
        prepared = journal.prepare_call(request_ref=ref, response_ref=None)
        assert prepared is not None and prepared.request is not None and prepared.response is None
        payload, error = prepared.request.resolve(strict=False)
        assert payload is None and error is not None and "exceeds" in error
        with pytest.raises(OSError, match="exceeds"):
            prepared.request.resolve(strict=True)


def test_nested_preparation_refuses_before_reader_or_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _open_journal(tmp_path, strict=True)
    ref = FilesystemPayloadStore(tmp_path / "journal-root").store(b"body")
    try:
        journal = db.journal
        assert journal is not None

        def unexpected(*args: object, **kwargs: object) -> None:
            raise AssertionError("nested preparation reached a reader or checkout")

        with db.engine.begin():
            event.listen(db.engine, "checkout", unexpected)
            with monkeypatch.context() as patcher:
                patcher.setattr(FilesystemPayloadStore, "retrieve_bounded", unexpected)
                with pytest.raises(NestedAcquisitionError):
                    journal.prepare_call(request_ref=ref, response_ref=None)
            event.remove(db.engine, "checkout", unexpected)
    finally:
        db.close()


def test_journal_uses_the_exact_held_member_without_opening_the_unheld_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_journal(tmp_path, strict=True, root="payload") as db:
        journal = db.journal
        assert journal is not None
        store = _store(db, tmp_path)
        sealed = store.acquire(b"held", deadline=monotonic() + 10)
        hold = JournalHold(store, sealed)
        second = store.acquire(b"another", deadline=monotonic() + 10)

        def unexpected(*args: object, **kwargs: object) -> None:
            raise AssertionError("unheld read attempted")

        monkeypatch.setattr(FilesystemPayloadStore, "retrieve_bounded", unexpected)
        with pytest.raises(PayloadAttemptError, match="not a member"):
            journal.prepare_call(request_ref=second.members[0].sha256, response_ref=None, hold=hold)
        prepared = journal.prepare_call(request_ref=sealed.members[0].sha256, response_ref=None, hold=hold)
        assert prepared is not None and prepared.request is not None
        assert prepared.request.resolve(strict=True) == ("held", None)


def test_call_writer_requires_a_hold_from_the_call_run(tmp_path: Path) -> None:
    with _open_journal(tmp_path, strict=True, root="payload") as db:
        reservation = _reserve(db, tmp_path, permit=_PERMIT)
        coordinator = RunCoordinationRepository(db.engine)
        with db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=reservation, permit=_PERMIT) as result:
            _header(conn, result)
            token = _seat(conn, coordinator)
        store = RunPayloadStore.resume(db, binding=reservation.binding, token=token, prepared_permit=_PERMIT)
        hold = store.journal_hold(refs=(), supplied=(b'{"answer":2}',))
        factory = RecorderFactory(db, payload_store=store)
        node = factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=token,
        )
        op = factory.execution.begin_operation(node.node_id, "source_load", coordination_token=token)
        ref = hold.sealed.members[0].sha256
        factory.execution.calls.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            request_data=RawCallPayload({"answer": 2}),
            request_ref=ref,
            coordination_token=token,
            journal_hold=hold,
        )
        rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_bytes().splitlines()]
        assert [row["request_payload"] for row in rows if "request_ref" in row] == ['{"answer":2}']
        other_factory = RecorderFactory(db, payload_store=active_run_payload(db, tmp_path / "payload", "run"))
        other = _operation(other_factory)
        with pytest.raises(AuditIntegrityError, match="call run"):
            other_factory.execution.calls.record_operation_call(
                other,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"answer": 2}),
                request_ref=ref,
                coordination_token=leader_coordination_token(other_factory, "run"),
                journal_hold=hold,
            )
        with db.engine.connect() as conn:
            assert conn.scalars(select(calls_table.c.operation_id)).all() == [op.operation_id]


@pytest.mark.parametrize("corrupt", [False, True])
def test_failed_alternate_second_write_keeps_first_committed_call(tmp_path: Path, corrupt: bool) -> None:
    with _open_journal(tmp_path, strict=True) as db:
        main = active_run_payload(db, tmp_path / "main-root", "run")
        if corrupt:
            alternate = FilesystemPayloadStore(tmp_path / "journal-root")
            ref = alternate.store(b'{"answer":2}')
            (alternate.base_path / ref[:2] / ref).write_bytes(b"changed")
        factory = RecorderFactory(db, payload_store=main)
        operation_id = _operation(factory)
        with pytest.raises(LandscapePostCommitError) as caught:
            factory.execution.record_operation_call(
                operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                request_data=RawCallPayload({"answer": 2}),
                coordination_token=leader_coordination_token(factory, "run"),
            )
        assert isinstance(caught.value.__cause__, AuditIntegrityError if corrupt else PayloadNotFoundError)
        with db.engine.connect() as conn:
            assert conn.execute(select(calls_table.c.call_id, calls_table.c.request_ref)).all() == [(f"call_{operation_id}_0", None)]
        rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_bytes().splitlines()]
        assert [row["request_ref"] for row in rows if "request_ref" in row] == [None]


@pytest.mark.parametrize("mutation", ["id", "field", "ref", "missing", "foreign", "cardinality"])
def test_wrong_evidence_aborts_surviving_statement_and_not_a_discarded_savepoint(tmp_path: Path, mutation: str) -> None:
    from sqlalchemy import create_engine

    from elspeth.core.landscape.journal import LandscapeJournal
    from elspeth.core.landscape.schema import sidecar_journal_receipts_table

    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0)
    calls = Table(
        "calls", MetaData(), Column("call_id", String, primary_key=True), Column("request_ref", String), Column("response_ref", String)
    )
    calls.create(engine)
    sidecar_journal_outbox_table.create(engine)
    sidecar_journal_receipts_table.create(engine)
    store = FilesystemPayloadStore(tmp_path / "journal-root")
    ref = store.store(b"body")
    path = tmp_path / "journal.jsonl"
    journal = LandscapeJournal(str(path), fail_on_error=False, include_payloads=True, payload_base_path=str(store.base_path))
    journal.attach(engine)
    try:
        prepared = journal.prepare_call(request_ref=ref, response_ref=None)
        assert prepared is not None
        wrong = calls.insert().values(
            call_id="wrong" if mutation == "id" else "right",
            request_ref=None if mutation == "field" else store.store(b"other") if mutation == "ref" else ref,
            response_ref=ref if mutation == "field" else None,
        )
        options = {} if mutation == "missing" else prepared.bind("right")
        if mutation == "foreign":
            foreign = LandscapeJournal(
                str(tmp_path / "foreign.jsonl"), fail_on_error=False, include_payloads=True, payload_base_path=str(store.base_path)
            )
            other = create_engine("sqlite:///:memory:")
            try:
                foreign.attach(other)
                unrelated = foreign.prepare_call(request_ref=ref, response_ref=None)
                assert unrelated is not None
                options = unrelated.bind("right")
            finally:
                other.dispose()
        elif mutation == "cardinality":
            options = prepared.bind("right", ("another", prepared))
        with pytest.raises(AuditIntegrityError), engine.begin() as conn:
            conn.execute(wrong, execution_options=options)
        assert not path.exists()
        with engine.begin() as conn:
            assert conn.execute(select(calls)).all() == []
            assert conn.execute(select(sidecar_journal_outbox_table)).all() == []
            discarded = conn.begin_nested()
            conn.execute(wrong, execution_options=options)
            discarded.rollback()
            conn.execute(
                calls.insert().values(call_id="right", request_ref=ref, response_ref=None), execution_options=prepared.bind("right")
            )
        assert json.loads(path.read_bytes())["request_payload"] == "body"
    finally:
        engine.dispose()
