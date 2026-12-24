"""Web run recovery observes a leader as live only while its seat is live.

``observe_run`` feeds ``RunRecoveryCoordinator``: a live leader makes recovery
leave the run to its owner. A lapsed seat's incumbent is not evidence that the
owner is alive, so it must observe the same as a vacant seat.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from elspeth.contracts import RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table
from elspeth.web.execution.recovery import interrupted_by_its_owner, observe_run
from elspeth.web.sessions.protocol import DamagedRunRecordError
from tests.fixtures.landscape import expire_leader_seat, leader_coordination_token


def _seed_run(landscape_url: str, run_id: str, *, status: RunStatus, seat: str) -> None:
    with LandscapeDB.from_url(landscape_url, create_tables=True) as db:
        repositories = RecorderFactory(db)
        repositories.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id=run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        token = leader_coordination_token(repositories, run_id)
        if status is not RunStatus.RUNNING:
            repositories.run_lifecycle.complete_run(status, coordination_token=token)
        if seat == "lapsed":
            expire_leader_seat(db, run_id)
        elif seat == "released":
            repositories.run_coordination.release_seat(token=token)


@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.FAILED, RunStatus.INTERRUPTED], ids=["running", "failed", "interrupted"])
@pytest.mark.parametrize(("seat", "expected_live"), [("live", True), ("lapsed", False), ("released", False)])
def test_observe_run_reports_a_live_leader_only_for_a_live_seat(tmp_path: Path, status: RunStatus, seat: str, expected_live: bool) -> None:
    landscape_url = f"sqlite:///{tmp_path / 'audit.db'}"
    run_id = f"run-{status.value}-{seat}"
    _seed_run(landscape_url, run_id, status=status, seat=seat)

    observation = observe_run(landscape_url, run_id, create_tables=False)

    assert observation.status is status
    assert observation.live_leader is expected_live


@pytest.mark.parametrize(
    ("status", "seat", "damaged"),
    [
        (RunStatus.RUNNING, "lapsed", True),
        (RunStatus.RUNNING, "released", True),
        (RunStatus.RUNNING, "live", False),
        (RunStatus.FAILED, "lapsed", False),
        (RunStatus.INTERRUPTED, "released", False),
    ],
)
def test_an_unreadable_recorded_release_is_damage_only_to_a_run_that_waits_for_a_leader(
    tmp_path: Path, status: RunStatus, seat: str, damaged: bool
) -> None:
    """Its owner still leads a run at work, and an ended run is closed without its recorded release."""
    landscape_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_run(landscape_url, "run-a", status=status, seat=seat)
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(runs_table).values(runtime_val_manifest_json='{"x": 1}'))

    if damaged:
        with pytest.raises(DamagedRunRecordError) as found:
            observe_run(landscape_url, "run-a", create_tables=False)
        assert (found.value.run_id, found.value.error_type) == ("run-a", "CheckpointCorruptionError")
    else:
        assert observe_run(landscape_url, "run-a", create_tables=False).status is status


_RELEASE_READ, _CHECKPOINT_READ = "SELECT runs.runtime_val_manifest_json", "SELECT checkpoints."


@contextmanager
def _each_statement(seen: Callable[[str], None]) -> Iterator[None]:
    def before(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", before)
    try:
        yield
    finally:
        event.remove(Engine, "before_cursor_execute", before)


@pytest.mark.parametrize(
    ("unanswered", "raised"), [(_RELEASE_READ, LandscapeRecordError), (_CHECKPOINT_READ, OperationalError)], ids=["release", "checkpoint"]
)
def test_a_store_that_does_not_answer_these_reads_is_no_damage(tmp_path: Path, unanswered: str, raised: type[Exception]) -> None:
    landscape_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_run(landscape_url, "run-a", status=RunStatus.RUNNING, seat="lapsed")

    def no_answer(statement: str) -> None:
        if statement.startswith(unanswered):
            raise OperationalError(statement, {}, Exception("no answer"))

    with _each_statement(no_answer), pytest.raises(raised) as failed:
        observe_run(landscape_url, "run-a", create_tables=False)
    assert type(failed.value) is raised


def test_a_waiting_run_costs_one_read_of_its_release_and_one_of_its_checkpoint(tmp_path: Path) -> None:
    statements: dict[str, list[str]] = {}
    for seat in ("live", "lapsed"):
        landscape_url = f"sqlite:///{tmp_path / seat}.db"
        _seed_run(landscape_url, "run-a", status=RunStatus.RUNNING, seat=seat)
        statements[seat] = []
        with _each_statement(statements[seat].append):
            observe_run(landscape_url, "run-a", create_tables=False)
    read = [statement for statement in statements["lapsed"] if statement.startswith("SELECT")]
    more = read[len([statement for statement in statements["live"] if statement.startswith("SELECT")]) :]
    assert [statement.split(" FROM ")[0].split(".")[0] for statement in more] == ["SELECT runs", "SELECT checkpoints"]
    assert more[0].startswith(_RELEASE_READ)


@pytest.mark.parametrize(
    ("read", "columns"),
    [
        (observe_run, "FROM sink_effects WHERE sink_effects.run_id = ? AND sink_effects.state IN"),
        (interrupted_by_its_owner, "SELECT run_coordination_events.context_json FROM run_coordination_events"),
    ],
    ids=["rows-written", "who-interrupted"],
)
def test_the_database_refuses_a_write_on_the_connection_of_these_reads(tmp_path: Path, read: Callable[..., object], columns: str) -> None:
    """Recovery only looks here. A connection that could write takes part in the store's writes."""
    landscape_url = f"sqlite:///{tmp_path / 'audit.db'}"
    _seed_run(landscape_url, "run-a", status=RunStatus.INTERRUPTED, seat="released")
    refuses_writes: list[bool] = []

    def before(_conn: Any, cursor: Any, statement: str, *_rest: Any) -> None:
        if columns in " ".join(statement.split()):
            refuses_writes.append(cursor.connection.execute("PRAGMA query_only").fetchone() == (1,))

    event.listen(Engine, "before_cursor_execute", before)
    try:
        read(landscape_url, "run-a", create_tables=False)
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert refuses_writes == [True]
