"""A process killed beside the one checkpoint of an output write leaves a run that a resume finishes.

An output write makes one checkpoint, at its first row. Each case kills a real
process before, inside or after that checkpoint, or later in the same write,
and resumes the run in a fresh process. Every row must be in the output once.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, event, select

from elspeth.contracts import CheckpointDraft
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import checkpoints_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.processor import RowProcessor
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_sink_effect_process_death_matrix import (
    _build_pipeline,
    _install_short_sink_lease,
    _wait_until_run_is_resumable,
)
from tests.fixtures.landscape import expire_leader_seat

_PROCESS_TIMEOUT_SECONDS = 60.0
# More rows than one block of work items (64), so that a kill can fall between two blocks of the same write.
_ROWS = [{"id": index, "value": index * 10} for index in range(70)]

# Where the process dies, with the checkpoints and the closed work items it leaves.
_DEATHS: dict[str, tuple[list[int], int]] = {
    "before-the-checkpoint": ([0], 0),
    "inside-the-checkpoint": ([0], 0),
    "after-the-checkpoint": ([0, 1], 0),
    "after-the-first-block-of-work-items": ([0, 1], 64),
}


def _orchestrator(db: LandscapeDB) -> Orchestrator:
    return Orchestrator(
        db,
        checkpoint_manager=CheckpointManager(db),
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )


def _die_beside_the_checkpoint(db: LandscapeDB, pause: Callable[[], None], death: str) -> None:
    create = CheckpointManager.create_checkpoint
    close = RowProcessor.mark_sink_bound_scheduler_terminal_many

    def creating(self: CheckpointManager, *, draft: CheckpointDraft, coordination_token: Any) -> Any:
        of_a_write = draft.sequence_number > 0
        if of_a_write and death == "before-the-checkpoint":
            pause()
        if of_a_write and death == "inside-the-checkpoint":

            def after_the_insert(conn: Connection, cursor: Any, statement: str, *rest: Any) -> None:
                if statement.startswith("INSERT INTO checkpoints"):
                    pause()

            event.listen(db.engine, "after_cursor_execute", after_the_insert)
        created = create(self, draft=draft, coordination_token=coordination_token)
        if of_a_write and death == "after-the-checkpoint":
            pause()
        return created

    def closing(self: RowProcessor, token_ids: tuple[str, ...]) -> Any:
        closed = close(self, token_ids)
        if death == "after-the-first-block-of-work-items":
            pause()
        return closed

    # The process is killed with these in place. Nothing is restored.
    patch.object(CheckpointManager, "create_checkpoint", creating).start()
    patch.object(RowProcessor, "mark_sink_bound_scheduler_terminal_many", closing).start()


def _run_to_the_checkpoint(db: LandscapeDB, pause: object, run_id: str, output_path: str, payload_path: str, death: str) -> None:
    assert callable(pause)
    _install_short_sink_lease()
    _die_beside_the_checkpoint(db, pause, death)
    config, graph = _build_pipeline(Path(output_path), rows=_ROWS)
    _orchestrator(db).run(
        config,
        graph=graph,
        payload_store=FilesystemPayloadStore(Path(payload_path)),
        run_id=run_id,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )


def _resume_and_record(db: LandscapeDB, run_id: str, output_path: str, payload_path: str) -> None:
    _install_short_sink_lease()
    config, graph = _build_pipeline(Path(output_path), rows=_ROWS)
    resume_point = RecoveryManager(db, CheckpointManager(db)).get_resume_point(run_id, graph)
    assert resume_point is not None
    result = _orchestrator(db).resume(resume_point, config, graph, payload_store=FilesystemPayloadStore(Path(payload_path)))
    Path(output_path).with_suffix(".result.json").write_text(
        json.dumps({"status": result.status.value, "succeeded": result.rows_succeeded, "failed": result.rows_failed})
    )


def _left_by_the_dead_process(database_url: str) -> tuple[list[int], int]:
    with LandscapeDB.from_url(database_url, create_tables=False) as db, db.connection() as conn:
        sequences = sorted(conn.execute(select(checkpoints_table.c.sequence_number)).scalars())
        statuses = list(conn.execute(select(token_work_items_table.c.status)).scalars())
    return sequences, statuses.count(TokenWorkStatus.TERMINAL.value)


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL exit-code oracle is POSIX-specific")
@pytest.mark.parametrize("death", list(_DEATHS))
@pytest.mark.timing_sensitive
def test_a_kill_beside_the_checkpoint_leaves_a_run_that_a_resume_finishes(tmp_path: Path, death: str) -> None:
    database_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payload_path = tmp_path / "payloads"
    output_path = tmp_path / "output.jsonl"
    run_id = f"run-{death}"
    with LandscapeDB(database_url):
        pass

    with spawn_database_process_with_pause(
        database_url=database_url,
        seam=death,
        action=_run_to_the_checkpoint,
        action_args=(run_id, str(output_path), str(payload_path), death),
    ) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed
    assert _left_by_the_dead_process(database_url) == _DEATHS[death]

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

    assert sorted((json.loads(line) for line in output_path.read_text().splitlines()), key=lambda row: row["id"]) == _ROWS
    assert json.loads(output_path.with_suffix(".result.json").read_text()) == {"status": "completed", "succeeded": len(_ROWS), "failed": 0}
