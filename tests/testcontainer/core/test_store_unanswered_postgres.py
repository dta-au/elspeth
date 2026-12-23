"""Which PostgreSQL errors say that the Landscape database gave no answer."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import DBAPIError, OperationalError
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.refused_sessions import report_refused_sessions
from elspeth.core.landscape.unanswered import store_unanswered_reason, watch_engine_errors

pytestmark = pytest.mark.testcontainer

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
