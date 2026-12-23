"""Run admission and serialized retry against PostgreSQL."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, event, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_admission import (
    _PERMIT,
    _RUN,
    AdmissionCases,
    _assert_reservation_refused,
    _header,
    _reserve,
    _seat,
)

from elspeth.contracts.payload_admission import AuditOnlyAdmission
from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadHolderKind, PayloadLedgerError, PayloadRunMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import payload_holders_table, run_coordination_table, runs_table
from elspeth.core.payload_ledger import authority as authority_module
from elspeth.core.payload_ledger.admission import RunAdmissionResult, admit_run_on, resolve_run_authority_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


class TestPostgresAdmission(AdmissionCases):
    """Run the shared cases against PostgreSQL."""


@pytest.mark.parametrize("audit_first", [True, False])
def test_initial_reservation_and_audit_only_header_exclude_each_other(ledger_db: LandscapeDB, tmp_path: Path, audit_first: bool) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    coordinator = RunCoordinationRepository(ledger_db.engine)
    competing = Event()

    def create(conn: Connection, *, audit_only: bool) -> None:
        if audit_only:
            with admit_run_on(conn, run_id=_RUN, admission=AuditOnlyAdmission(), permit=None) as issued:
                _header(conn, issued, permit=None)
                _seat(conn, coordinator)
        else:
            reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id=_RUN,
                owner_id="worker",
                request_id="request",
                expires_at=read_landscape_decision_time(conn) + timedelta(minutes=3),
            )

    def compete() -> None:
        try:
            with ledger_db.write_connection() as second:

                @event.listens_for(second, "before_cursor_execute")
                def before(conn: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                    if "pg_advisory_xact_lock" in statement:
                        competing.set()

                create(second, audit_only=not audit_first)
        finally:
            # A contender that skipped arbitration would finish while the
            # first decision is still invisible on its connection.
            competing.set()

    with ThreadPoolExecutor(max_workers=1) as worker:
        with ledger_db.write_connection() as first:
            create(first, audit_only=audit_first)
            loser = worker.submit(compete)
            assert competing.wait(20)
        with pytest.raises(PayloadLedgerError):
            loser.result()
    with ledger_db.read_only_connection() as reader:
        assert reader.scalars(select(runs_table.c.run_id)).all() == ([_RUN] if audit_first else [])
        assert reader.scalars(select(payload_holders_table.c.holder_id)).all() == ([] if audit_first else [_RUN])


def test_reservation_sees_the_cancellation_that_released_its_holder(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    request = replace(_reserve(ledger_db, tmp_path, permit=_PERMIT), mode=PayloadRunMode.CANCELLED, cancellation_id="cancel")
    waiting = Event()

    def reserve_again() -> None:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "before_cursor_execute")
            def before(connection: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                if "FROM payload_holders" in statement and "FOR UPDATE" in statement:
                    waiting.set()

            _assert_reservation_refused(second, request.binding)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with ledger_db.write_connection() as first, admit_run_on(first, run_id=_RUN, admission=request, permit=_PERMIT) as created:
            _header(first, created)
            first.execute(
                run_coordination_table.insert().values(run_id=_RUN, leader_epoch=1, updated_at=read_landscape_decision_time(first))
            )
            blocked = worker.submit(reserve_again)
            assert waiting.wait(20)
        blocked.result()
    with ledger_db.read_only_connection() as reader:
        assert reader.scalars(select(payload_holders_table.c.generation)).all() == [request.staging.holder.generation]


def test_rebind_rechecks_run_after_contended_leader_fence(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    request = _reserve(ledger_db, tmp_path)
    coordinator = RunCoordinationRepository(ledger_db.engine)
    with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=None) as created:
        _header(conn, created, permit=None)
        token = _seat(conn, coordinator)
    waiting = Event()

    def rebind() -> None:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "before_cursor_execute")
            def before(connection: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                if "FROM run_coordination" in statement and "FOR UPDATE" in statement:
                    waiting.set()

            resolve_run_authority_on(second, request.binding, token=token)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with ledger_db.write_connection() as first:
            first.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == _RUN).with_for_update()).one()
            first.execute(
                runs_table.update()
                .where(runs_table.c.run_id == _RUN)
                .values(status="failed", completed_at=read_landscape_decision_time(first))
            )
            blocked = worker.submit(rebind)
            assert waiting.wait(20)
        with pytest.raises(PayloadLedgerError):
            blocked.result()


def test_concurrent_retry_observes_the_exact_committed_header(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    request = _reserve(ledger_db, tmp_path, permit=_PERMIT)
    coordinator = RunCoordinationRepository(ledger_db.engine)
    waiting = Event()

    def retry() -> RunAdmissionResult:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "before_cursor_execute")
            def observe(conn: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                if "FROM payload_holders" in statement and "FOR UPDATE" in statement:
                    waiting.set()

            with admit_run_on(second, run_id=_RUN, admission=request, permit=_PERMIT) as result:
                assert result.existing
                return result

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=request, permit=_PERMIT) as first:
            assert not first.existing
            _header(conn, first)
            _seat(conn, coordinator)
            previous = pool.submit(retry)
            assert waiting.wait(20)
        assert previous.result().admission_hash == first.admission_hash
    with ledger_db.engine.connect() as reader:
        assert reader.execute(select(runs_table.c.payload_generation)).scalars().all() == [first.generation]
        assert reader.execute(select(run_coordination_table.c.leader_epoch)).scalars().all() == [1]


def test_expiry_is_sampled_after_waiting_for_the_holder_and_namespace(
    ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _reserve(ledger_db, tmp_path)
    waiting = Event()
    locked: list[str] = []
    samples: list[tuple[str, ...]] = []

    def after_lock(connection: Connection) -> datetime:
        samples.append(tuple(locked))
        return deadline

    def promote() -> None:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "before_cursor_execute")
            def before(conn: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                if "FROM payload_holders" in statement and "FOR UPDATE" in statement:
                    waiting.set()

            @event.listens_for(second, "after_cursor_execute")
            def after(conn: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                if "FOR UPDATE" in statement:
                    for table in ("payload_holders", "payload_namespaces"):
                        if f"FROM {table}" in statement and table not in locked:
                            locked.append(table)

            with admit_run_on(second, run_id=_RUN, admission=request, permit=None):
                pytest.fail("expired stage reached the caller's header INSERT")

    # Hold the real PostgreSQL row. Move the decision sample exactly to
    # expiry on the waiting connection, without racing a wall-clock sleep.
    with ThreadPoolExecutor(max_workers=1) as worker:
        with ledger_db.write_connection() as first:
            deadline = first.execute(select(payload_holders_table.c.expires_at).with_for_update()).scalar_one()
            monkeypatch.setattr(authority_module, "read_landscape_decision_time", after_lock)
            blocked = worker.submit(promote)
            assert waiting.wait(20)
            assert not locked
        with pytest.raises(PayloadAuthorityError, match="made no progress for"):
            blocked.result()
    assert samples == [("payload_holders", "payload_namespaces")]
    with ledger_db.engine.connect() as reader:
        assert reader.execute(select(runs_table)).all() == []
