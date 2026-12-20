"""PostgreSQL visibility and arbitration of exact logical retirement decisions."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from queue import Queue
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_retirement import GuardMutations, RetirementCases, X, _finish, _terminal_token, _writer

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.retirement import matches_retirement_on, retire_on, retirement_page_on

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


@pytest.fixture
def guards() -> GuardMutations:
    return GuardMutations(
        claim="DROP TRIGGER trg_payload_claims_update ON payload_claims",
        acquisition="DROP TRIGGER trg_payload_acquisitions_update ON payload_acquisitions",
        attempt="DROP TRIGGER trg_payload_attempts_update ON payload_attempts",
        delete_claim="DROP TRIGGER trg_payload_claims_delete ON payload_claims",
    )


@pytest.fixture
def skip_last_acquisition(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE FUNCTION skip_member() RETURNS trigger AS $$ BEGIN "
            "IF OLD.attempt_id = (SELECT MAX(attempt_id) FROM payload_acquisitions) THEN RETURN NULL; END IF; "
            "RETURN NEW; END; $$ LANGUAGE plpgsql"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_acquisition BEFORE UPDATE OF protection_ended_by ON payload_acquisitions FOR EACH ROW "
            "WHEN (NEW.protection_ended_by='lost') EXECUTE FUNCTION skip_member()"
        )


@pytest.fixture
def skip_association(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_field() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_association BEFORE UPDATE OF retirement_id ON payload_associations FOR EACH ROW "
            "WHEN (NEW.field_name='field-105') EXECUTE FUNCTION skip_field()"
        )


class TestRetirementPostgres(RetirementCases):
    """Exercise both projections and all rejection cases on PostgreSQL."""


def test_independent_observer_sees_grade_mark_and_decision_in_one_step(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    writer = _writer(ledger_db, tmp_path)
    seal = writer.seal(X)
    with writer.transaction() as conn:
        writer.publish(conn, (seal,), (PayloadAssociation("x", X, True),))
    cutoff = _finish(writer)
    with ledger_db.write_connection() as conn:
        (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
    with _terminal_token(ledger_db, candidate) as token:
        transaction = partial(fenced_leader_transaction, ledger_db.engine, token=token, window_seconds=80, verb="retire")
        with durable_transaction(ledger_db, transaction=transaction, confirm=lambda c: matches_retirement_on(c, receipt)) as conn:
            receipt = retire_on(conn, writer.binding, candidate, token=token, retirement_id="decision", actor_id="planner")
            with ledger_db.read_only_connection() as observer:
                assert observer.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one() == (
                    None,
                    Grade.REPLAY_REPRODUCIBLE,
                )
                assert observer.scalar(select(receipts.c.retirement_id)) is None
        with ledger_db.read_only_connection() as observer:
            assert matches_retirement_on(observer, receipt)
            assert observer.execute(select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)).one() == (
                receipt.retired_at,
                Grade.ATTRIBUTABLE_ONLY,
            )
            assert observer.scalar(select(receipts.c.retirement_id)) == "decision"


def test_waiting_retirement_rechecks_newly_committed_source_pin(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    from datetime import timedelta

    from psycopg import Connection as PostgresConnection

    from elspeth.contracts.payload_identity import PinMember
    from elspeth.core.landscape.run_coordination_repository import verify_and_extend_leader_fence
    from elspeth.core.payload_ledger.pins import issue_source_pin_on

    writer = _writer(ledger_db, tmp_path)
    seal = writer.seal(X)
    with writer.transaction() as conn:
        writer.publish(conn, (seal,), (PayloadAssociation("x", X, True),))
    cutoff = _finish(writer)
    with ledger_db.write_connection() as conn:
        (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
    waiting: Queue[int] = Queue(maxsize=1)
    with _terminal_token(ledger_db, candidate) as token, ThreadPoolExecutor(max_workers=1) as pool:

        def attempt() -> None:
            with ledger_db.write_connection() as conn:
                # The peer can block in the very first fence. Report its PID
                # from the driver, without running SQL before that CAS.
                driver = conn.connection.driver_connection
                assert isinstance(driver, PostgresConnection)
                waiting.put(driver.info.backend_pid)
                verify_and_extend_leader_fence(conn, token=token, window_seconds=80, verb="retire")
                retire_on(conn, writer.binding, candidate, token=token, retirement_id="decision", actor_id="planner")

        with ledger_db.write_connection() as owner:
            issue_source_pin_on(
                owner,
                writer.binding,
                source=candidate.holder,
                members=(PinMember(X, candidate.incarnation, seal.attempt_id),),
                pin_id="reader",
                owner_id="copy",
                duration=timedelta(minutes=1),
            )
            pending = pool.submit(attempt)
            waiter = waiting.get(timeout=20)
            blocker = owner.execute(select(func.pg_backend_pid())).scalar_one()
            deadline = monotonic() + 20
            while blocker not in owner.execute(select(func.pg_blocking_pids(waiter))).scalar_one():
                if pending.done():
                    pending.result()
                    pytest.fail("Retirement completed before the source pin committed")
                if monotonic() >= deadline:
                    pytest.fail("The deciding transaction did not wait for the pin owner")
        with pytest.raises(PayloadLedgerError, match="no longer eligible"):
            pending.result()
    with ledger_db.read_only_connection() as observer:
        assert observer.scalar(select(runs.c.payloads_purged_at)) is None
        assert observer.scalar(select(receipts.c.retirement_id)) is None


def test_large_reference_readback_streams_evidence_and_resets_cursor_mode(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """The driver otherwise pre-buffers even a generator consumed via yield_per()."""
    from psycopg import ServerCursor
    from sqlalchemy import Connection, event
    from tests.unit.core.payload_ledger.test_retirement import _retire

    writer = _writer(ledger_db, tmp_path)
    seal = writer.seal(X)
    with writer.transaction() as conn:
        writer.publish(conn, (seal,), tuple(PayloadAssociation(f"field-{i:03}", X, i == 105) for i in range(106)))
    cutoff = _finish(writer)
    with ledger_db.write_connection() as conn:
        (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
    receipt = _retire(writer, candidate)
    assert receipt.critical
    observed: list[bool] = []
    with ledger_db.read_only_connection() as observer:

        @event.listens_for(observer, "before_cursor_execute")
        def observe(connection: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
            observed.append(isinstance(cursor, ServerCursor))

        assert matches_retirement_on(observer, receipt)
        assert observed.count(True) == 3
        assert observer.scalar(select(receipts.c.retirement_id)) == "decision"
        assert not observed[-1]
