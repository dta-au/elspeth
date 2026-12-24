"""PostgreSQL digest guard and caller-owned transition cases."""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_digest_state_graph import DigestStateGraphCases
from tests.unit.core.payload_ledger.test_transitions import TransitionCases, _apply, _assert_unchanged, _prepare, _writes

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadDigestState as State
from elspeth.core.payload_ledger.transitions import PayloadTransitionError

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
def ignore_digest_insert(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_digest() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql("CREATE TRIGGER ignore_digest BEFORE INSERT ON payload_digests FOR EACH ROW EXECUTE FUNCTION skip_digest()")


@pytest.fixture
def ignore_decision_insert(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_decision() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER ignore_decision BEFORE INSERT ON payload_audit_events "
            "FOR EACH ROW WHEN (NEW.event_kind = 'DECISION') EXECUTE FUNCTION skip_decision()"
        )


class TestPostgresDigestStateGraph(DigestStateGraphCases):
    """Exercise the digest guard on PostgreSQL."""


@pytest.fixture
def rewrite_decision_id(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE FUNCTION other_decision_id() RETURNS trigger AS $$ "
            "BEGIN NEW.event_id := 'f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0'; RETURN NEW; END; $$ LANGUAGE plpgsql"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER rewrite_decision_id BEFORE INSERT ON payload_audit_events "
            "FOR EACH ROW WHEN (NEW.event_kind = 'DECISION') EXECUTE FUNCTION other_decision_id()"
        )


class TestPostgresTransitions(TransitionCases):
    """Exercise transitions on PostgreSQL."""

    @pytest.mark.usefixtures("rewrite_decision_id")
    def test_decision_returns_other_identity(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """NEGATIVE CONTROL for a decision row stored under another identity, without a database exception.

        PostgreSQL only: a SQLite trigger cannot rewrite the inserted row.
        """
        binding = _prepare(ledger_db, tmp_path / "payloads", State.ACTIVE)
        with ledger_db.write_connection() as conn:
            writes = _writes(conn)
            with pytest.raises(PayloadTransitionError) as error:
                _apply(conn, binding, State.ACTIVE)
            assert type(error.value) is PayloadTransitionError
            assert writes == ["update payload_digests", "insert payload_audit_events"]
        _assert_unchanged(ledger_db, binding, State.ACTIVE)
