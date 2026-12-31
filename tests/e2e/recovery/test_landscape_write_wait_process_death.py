"""A process that dies while a Landscape write waits for the SQLite write lock leaves a run that a resume finishes.

A write that finds the lock held asks again for up to the run liveness window.
A serving process that is asked to stop during a longer stall is ended hard.
Each case holds the write lock for good from a chosen point of the sink's work,
kills the real process once its next write has been refused and is about to
ask again, and resumes the run in a fresh process.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB, database
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from elspeth.engine.orchestrator import Orchestrator
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_payload_wait_process_death import _EXPECTED_LINES, _ROWS, _resume_and_record
from tests.e2e.recovery.test_sink_effect_process_death_matrix import (
    _build_pipeline,
    _install_short_sink_lease,
    _wait_until_run_is_resumable,
)
from tests.fixtures.landscape import expire_leader_seat

_PROCESS_TIMEOUT_SECONDS = 60.0

# The point of the sink's work from which the lock is held: the next write is the one that waits.
_POINTS = {
    "the-reservation-waits": SinkEffectExecutionSeam.BEFORE_RESERVATION,
    "the-record-of-a-made-effect-waits": SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN,
    "the-finalization-waits": SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE,
}


def _run_into_a_held_write_lock(db: LandscapeDB, pause: object, run_id: str, output_path: str, payload_path: str, point: str) -> None:
    assert callable(pause)
    _install_short_sink_lease()
    held: list[sqlite3.Connection] = []
    fault = SinkEffectCoordinator._fault

    def hold_the_lock(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if not held and seam is _POINTS[point]:
            # Another connection takes the write lock and keeps it, as a commit that never completes does.
            # A heartbeat of the run can be writing at this moment, so it waits its turn.
            holder = sqlite3.connect(str(db.engine.url.database), timeout=30, isolation_level=None, check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")
            held.append(holder)
        fault(self, seam)

    patch.object(SinkEffectCoordinator, "_fault", hold_the_lock).start()
    busy = database._sqlite_write_lock_busy

    def die_before_asking_again(exc: Exception) -> bool:
        refused = busy(exc)
        if refused and held:
            # The parent kills the process here: a write was refused the lock and is about to ask again.
            pause()
        return refused

    # The process is killed with these in place. Nothing is restored.
    patch.object(database, "_sqlite_write_lock_busy", die_before_asking_again).start()
    config, graph = _build_pipeline(Path(output_path), rows=_ROWS)
    Orchestrator(
        db,
        checkpoint_manager=CheckpointManager(db),
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    ).run(
        config,
        graph=graph,
        payload_store=FilesystemPayloadStore(Path(payload_path)),
        run_id=run_id,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL exit-code oracle is POSIX-specific")
@pytest.mark.parametrize("point", list(_POINTS))
@pytest.mark.timing_sensitive
def test_a_kill_during_a_wait_for_the_write_lock_leaves_a_run_that_a_resume_finishes(tmp_path: Path, point: str) -> None:
    database_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payload_path = tmp_path / "payloads"
    output_path = tmp_path / "output.jsonl"
    run_id = f"run-write-wait-{point}"
    with LandscapeDB(database_url):
        pass

    with spawn_database_process_with_pause(
        database_url=database_url,
        seam=point,
        action=_run_into_a_held_write_lock,
        action_args=(run_id, str(output_path), str(payload_path), point),
    ) as child:
        # The refused request first waits the connection's standing timeout.
        ready = child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        assert ready.pid != os.getpid()
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed

    with LandscapeDB.from_url(database_url, create_tables=False) as killed_db:
        expire_leader_seat(killed_db, run_id)
    _wait_until_run_is_resumable(database_url, run_id)
    with spawn_database_process_at_seam(
        database_url=database_url,
        seam="resume-completed",
        action=_resume_and_record,
        action_args=(run_id, str(output_path), str(payload_path)),
    ) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.release()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    # Every row reached the sink once, and the run's totals say so.
    assert sorted(output_path.read_text().splitlines()) == _EXPECTED_LINES
    assert json.loads(output_path.with_suffix(".result.json").read_text()) == {"status": "completed", "succeeded": len(_ROWS), "failed": 0}
