"""On PostgreSQL too, a stop that finds a run waiting for a held lock ends it as with the lock free."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.run_coordination import register_run_leader
from tests.integration.pipeline.test_a_cancelled_run_waits_for_held_locks import shorten_payload_steps, stop_ends_as_with_the_lock_free
from tests.integration.pipeline.test_barrier_hold_payload import run_pipeline
from tests.integration.pipeline.test_run_waits_for_held_locks import _LIFT, _build_resumable
from tests.testcontainer.core.test_start_waits_for_held_locks_postgres import _Holder, new_schema
from tests.unit.core.landscape.test_run_coordination_liveness import RUN_ID, _seed_run

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, StopCause, mint_worker_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockStillHeld
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, fenced_member_transaction

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target() as url:
        yield url


@pytest.fixture
def audits(postgres_url: str) -> Iterator[Callable[[], tuple[str, LandscapeDB]]]:
    opened: list[LandscapeDB] = []

    def audit() -> tuple[str, LandscapeDB]:
        url = new_schema(postgres_url)
        opened.append(LandscapeDB(url))
        return url, opened[-1]

    yield audit
    for db in opened:
        db.close()


@pytest.mark.parametrize("cause", [StopCause.USER, StopCause.HOST])
@pytest.mark.parametrize("step", ["content", "record"])
def test_a_stopped_run_waits_for_the_release_and_then_decides_and_writes(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, cause: StopCause
) -> None:
    """The run asks again for the lock of a payload step. Its other writes wait inside the server."""
    shorten_payload_steps(monkeypatch)
    envs: list[dict[str, Any]] = []
    urls: list[str] = []
    for name in ("held", "free"):
        (tmp_path / name).mkdir()
        url, db = audits()
        urls.append(url)
        envs.append(_build_resumable(tmp_path / name, monkeypatch, _LIFT, db=db))
    stop_ends_as_with_the_lock_free(envs[0], envs[1], _Holder(urls[0]), monkeypatch, run_pipeline, step, cause)


@pytest.mark.parametrize("fault", ["lock held", "session ended"], ids=lambda fault: fault.replace(" ", "-"))
def test_a_write_that_asks_once_calls_only_a_held_lock_one(postgres_url: str, fault: str) -> None:
    """The lock limit of the server and a lost session both come as an OperationalError."""
    with LandscapeDB(new_schema(postgres_url)) as db:
        _seed_run(db.engine)
        leader = register_run_leader(
            RunCoordinationRepository(db.engine),
            run_id=RUN_ID,
            worker_id=mint_worker_id(RUN_ID),
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        )
        # A lock of the test's own: the fence holds locks on the rows of the run.
        lock = text("SELECT pg_advisory_xact_lock(1)")
        with (
            db.engine.begin() as other,
            pytest.raises(LockStillHeld if fault == "lock held" else OperationalError),
            fenced_member_transaction(db.engine, member_token=leader.membership, verb="probe", one_try=True) as conn,
        ):
            if fault == "lock held":
                other.execute(lock)
            else:
                other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": conn.scalar(text("SELECT pg_backend_pid()"))})
            conn.execute(lock)
