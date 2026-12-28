"""Source inheritance on PostgreSQL, including a waiting reader and a concurrent source change."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, make_url, select, text
from tests.fixtures.run_payload_admission import completed_source, promoted, staged
from tests.helpers.payload_writes import owner_uses
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_inheritance import InheritanceCases
from tests.unit.engine.orchestrator.test_replay_payload_authority import (
    exercise_promoted_child,
    exercise_replayed_calls,
    exercise_replayed_descriptors,
)

from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.binding import recheck_payload_binding

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def schema_url(postgres_url: str) -> str:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    return url.render_as_string(hide_password=False)


@pytest.fixture
def ledger_db(schema_url: str) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(schema_url) as db:
        yield db


class TestSourceInheritancePostgres(InheritanceCases):
    """Use a fresh schema per decision on an isolated PostgreSQL target."""


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_promoted_child_with_source_roles(schema_url: str, tmp_path: Path, mode: RunMode) -> None:
    exercise_promoted_child(schema_url, tmp_path, mode)


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_replayed_calls_with_source_roles(schema_url: str, tmp_path: Path, mode: RunMode) -> None:
    exercise_replayed_calls(schema_url, tmp_path, mode)


def test_blob_descriptor_roles(schema_url: str, tmp_path: Path) -> None:
    exercise_replayed_descriptors(schema_url, tmp_path)


def test_prepare_rechecks_source_after_waiting_for_a_concurrent_change(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    completed_source(ledger_db, tmp_path, payloads=2)
    target = staged(ledger_db, tmp_path, source_run_id="origin")
    blocked = text("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND :writer = ANY(pg_blocking_pids(pid)))")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as writer:
            recheck_payload_binding(writer, target.store.binding)
            assert writer.execute(runs_table.update().where(runs_table.c.run_id == "origin").values(status=RunStatus.FAILED)).rowcount == 1
            blocker = writer.execute(select(func.pg_backend_pid())).scalar_one()
            reader = pool.submit(promoted, target, mode=RunMode.REPLAY)
            deadline = monotonic() + 20
            while not writer.scalar(blocked, {"writer": blocker}):
                if reader.done() or monotonic() >= deadline:
                    pytest.fail("Source preparation did not wait for the source transaction")
        with pytest.raises(PayloadLedgerError):
            reader.result()
    assert not owner_uses(ledger_db, "RUN", target.run_id)
    with ledger_db.read_only_connection() as conn:
        assert conn.execute(select(runs_table.c.run_id)).scalars().all() == ["origin"]
