"""Which PostgreSQL errors say that the Landscape database gave no answer."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, make_url, text
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from tests.fixtures.unanswered_run import (
    _complete_and_check_output,
    _crashed_with_one_pending_row,
    _during_first_transform_call,
    _status,
    _successor,
    _time_of_the_departed_leader_runs_out,
)
from tests.helpers.payload_arbitration import limits
from tests.helpers.payload_waits import hold_database
from tests.helpers.postgres_target import postgres_test_target
from tests.testcontainer.core import test_payload_arbitration_postgres as ledger_postgres

from elspeth.contracts import RunStatus
from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.landscape.unanswered import store_unanswered_reason, watch_engine_errors
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, _transaction
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer
ledger_db = ledger_postgres.ledger_db

# The server ends the session that runs this, so the statement in progress
# loses its connection.
_END_THIS_SESSION = text("SELECT pg_terminate_backend(pg_backend_pid())")


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture(scope="module")
def audit(postgres_url: str) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(postgres_url) as db:
        watch_engine_errors(db.engine)
        yield db


def test_a_connection_cut_during_a_repository_statement_is_no_answer(audit: LandscapeDB) -> None:
    with pytest.raises(LandscapeRecordError) as cut:
        DatabaseOps(audit).execute_fetchone(_END_THIS_SESSION)

    assert isinstance(cut.value.__cause__, DBAPIError)
    assert store_unanswered_reason(cut.value) == "disconnect"


def test_a_connection_cut_during_a_raw_statement_is_no_answer(audit: LandscapeDB) -> None:
    with pytest.raises(DBAPIError) as cut, audit.engine.begin() as conn:
        conn.execute(_END_THIS_SESSION)

    assert store_unanswered_reason(cut.value) == "disconnect"


def test_a_statement_that_the_server_judged_is_an_answer(audit: LandscapeDB) -> None:
    with pytest.raises(LandscapeRecordError) as refused:
        DatabaseOps(audit).execute_fetchone(text("SELECT * FROM no_such_table"))

    assert isinstance(refused.value.__cause__, DBAPIError)
    assert store_unanswered_reason(refused.value) is None


def test_a_refused_password_is_an_answer(postgres_url: str) -> None:
    engine = create_engine(make_url(postgres_url).set(password=f"no_such_{uuid4().hex}"))
    report_refused_sessions(engine)
    watch_engine_errors(engine)
    try:
        with pytest.raises(OperationalError) as refused:
            engine.connect()
    finally:
        engine.dispose()

    assert store_unanswered_reason(refused.value) is None


def test_a_server_that_cannot_be_reached_is_no_answer(postgres_url: str) -> None:
    """The control for the refused password: the same connect, ended before the server judged it."""
    engine = create_engine(make_url(postgres_url).set(port=1))
    report_refused_sessions(engine)
    watch_engine_errors(engine)
    try:
        with pytest.raises(OperationalError) as unreachable:
            engine.connect()
    finally:
        engine.dispose()

    assert store_unanswered_reason(unreachable.value) == "connect"


def test_a_payload_step_that_gave_up_on_a_held_lock_is_no_answer(audit: LandscapeDB, tmp_path: Path) -> None:
    """Another session really holds the row lock needed for registration, for longer than the step may take."""
    binding = provision_payload_root(audit, tmp_path / "payload")

    with (
        hold_database(audit, Event()),
        pytest.raises((PayloadContentionError, PayloadDeadlineError)) as given_up,
        _transaction(audit, limits(), monotonic() + 1) as conn,
    ):
        recheck_payload_binding(conn, binding)

    reason = "lock" if isinstance(given_up.value, PayloadContentionError) else "deadline"
    assert store_unanswered_reason(given_up.value) == reason
    for wrapper in (LandscapeRecordError, LandscapePostCommitError):
        with pytest.raises(wrapper) as wrapped:
            raise wrapper("the payload step failed") from given_up.value
        assert store_unanswered_reason(wrapped.value) == reason


class _SessionCuts:
    """End the server session of each of the next statements of one engine, right before the statement is sent."""

    def __init__(self, engine: Engine, admin: Engine) -> None:
        self._admin = admin
        self._remaining = 0
        self.cut = 0
        event.listen(engine, "before_cursor_execute", self._before)

    def arm(self, statements: int) -> None:
        self._remaining = statements

    def _before(self, conn: Connection, cursor: Any, *rest: object) -> None:
        del conn, rest
        if self._remaining > 0:
            self._remaining -= 1
            self.cut += 1
            with self._admin.connect() as admin:
                admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": cursor.connection.info.backend_pid})


@pytest.mark.parametrize("statements", [3, 1_000_000])
def test_a_session_that_stays_cut_leaves_the_run_for_a_successor(
    postgres_url: str, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statements: int
) -> None:
    """A resumed row is in work when the sessions begin to end, so the engine's own failure handling meets the outage too."""
    crashed = _crashed_with_one_pending_row(tmp_path, db=ledger_db)
    admin = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        with _successor(crashed) as first:
            cuts = _SessionCuts(first.db.engine, admin)
            _during_first_transform_call(monkeypatch, lambda: cuts.arm(statements))

            with pytest.raises((SQLAlchemyError, AuditIntegrityError, PayloadLedgerError)) as ended:
                first.resume(store_unanswered=StoreUnansweredPolicy.LEAVE, payload_policy=RunPayloadPolicy(operation_seconds=10))

            assert cuts.cut >= 2, ended.value
            assert first.sink.results == []
    finally:
        admin.dispose()
    assert _status(crashed) is RunStatus.RUNNING, repr(ended.value)

    _time_of_the_departed_leader_runs_out(crashed)
    _complete_and_check_output(crashed)
