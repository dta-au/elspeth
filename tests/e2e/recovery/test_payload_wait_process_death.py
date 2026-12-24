"""A process that dies while a payload ledger step waits leaves a run that a resume finishes.

A ledger step that meets a lock wait pauses and is repeated. The pause may be
long, and a serving process that is asked to stop during a longer stall is
ended hard. Each case kills a real process inside such a pause and resumes
the run in a fresh one.

The steps are those of the two-phase acquisition (claim, then seal). An
executing run registers most payloads inside its own Landscape write
instead, whose waits ``test_landscape_write_wait_process_death.py`` covers,
so each case sends the sink's part of the run through the two-phase
acquisition, as a writer takes it whenever staging declines.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import PayloadAttemptState, payload_attempts_table
from elspeth.core.payload_ledger import arbitration, inline
from elspeth.core.payload_ledger import store as ledger_store
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from elspeth.engine.orchestrator import Orchestrator
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_sink_effect_process_death_matrix import (
    _build_pipeline,
    _install_short_sink_lease,
    _wait_until_run_is_resumable,
)
from tests.fixtures.landscape import expire_leader_seat

_PROCESS_TIMEOUT_SECONDS = 30.0
_ROWS = [{"id": 1, "value": 10}, {"id": 2, "value": 20}, {"id": 3, "value": 30}]
_EXPECTED_LINES = sorted(json.dumps(row) for row in _ROWS)


def _take_the_two_phase_acquisition(armed: list[bool]) -> None:
    """Once ``armed``, staging declines every acquisition, so each one claims and seals."""
    can_stage = inline._can_stage

    def declines_once_armed(store: ledger_store.LedgerStore) -> bool:
        return not armed and can_stage(store)

    patch.object(inline, "_can_stage", declines_once_armed).start()


# Where the wait falls, as (step that waits, ledger call that meets the lock wait, which call of it).
_WAITS: dict[str, tuple[str, str, int]] = {
    # Nothing of the acquisition is committed: the claim is waiting to begin again.
    "before-the-claim-begins-again": ("claim", "claim", 1),
    # The claim is committed and its file is in place. The seal is waiting.
    "between-claim-and-seal": ("seal", "seal", 1),
    # The claim's COMMIT was sent. The read that confirms it is waiting.
    "during-the-confirmation-of-the-claim": ("confirmation", "matches", 1),
    # The seal's COMMIT was sent. The read that confirms it is waiting.
    "during-the-confirmation-of-the-seal": ("confirmation", "matches", 2),
}


def _run_into_a_ledger_wait(db: LandscapeDB, pause: object, run_id: str, output_path: str, payload_path: str, wait: str) -> None:
    assert callable(pause)
    _install_short_sink_lease()
    step, call, nth = _WAITS[wait]
    armed: list[bool] = []
    met: list[bool] = []
    fault = SinkEffectCoordinator._fault

    def arm_once_the_source_is_read(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        # A run whose source was not read to its end cannot be resumed at all,
        # so the wait falls in the sink's part of the run.
        armed.append(True)
        fault(self, seam)

    patch.object(SinkEffectCoordinator, "_fault", arm_once_the_source_is_read).start()
    _take_the_two_phase_acquisition(armed)

    def meets_a_lock_wait(original: Any) -> Any:
        def run(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            result = original(conn, *args, **kwargs)
            if armed:
                met.append(True)
                if len(met) == nth:
                    raise PayloadContentionError("injected lock wait")
            return result

        return run

    # The process is killed with these in place. Nothing is restored.
    if call == "claim":
        patch.object(ledger_store, "claim_on", meets_a_lock_wait(ledger_store.claim_on)).start()
    elif call == "seal":
        patch.object(ledger_store, "seal_on", meets_a_lock_wait(ledger_store.seal_on)).start()
    else:
        patch.object(ledger_store, "matches_attempt_on", meets_a_lock_wait(ledger_store.matches_attempt_on)).start()
    absorb = arbitration.PhaseWaits.absorb

    def die_in_the_wait(self: arbitration.PhaseWaits, exc: PayloadDeadlineError | PayloadContentionError | DBAPIError) -> None:
        if len(met) == nth and self.phase == step:
            # The parent kills the process here: the step has failed before its COMMIT and is about to pause.
            pause()
        absorb(self, exc)

    patch.object(arbitration.PhaseWaits, "absorb", die_in_the_wait).start()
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


def _resume_and_record(db: LandscapeDB, run_id: str, output_path: str, payload_path: str) -> None:
    _install_short_sink_lease()
    config, graph = _build_pipeline(Path(output_path), rows=_ROWS)
    checkpoint_manager = CheckpointManager(db)
    resume_point = RecoveryManager(db, checkpoint_manager).get_resume_point(run_id, graph)
    assert resume_point is not None
    result = Orchestrator(
        db,
        checkpoint_manager=checkpoint_manager,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    ).resume(resume_point, config, graph, payload_store=FilesystemPayloadStore(Path(payload_path)))
    Path(output_path).with_suffix(".result.json").write_text(
        json.dumps({"status": result.status.value, "succeeded": result.rows_succeeded, "failed": result.rows_failed})
    )


def _attempt_states(database_url: str) -> list[str]:
    with LandscapeDB.from_url(database_url, create_tables=False) as db, db.connection() as conn:
        return sorted(str(state) for state in conn.execute(select(payload_attempts_table.c.state)).scalars())


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL exit-code oracle is POSIX-specific")
@pytest.mark.parametrize("wait", list(_WAITS))
@pytest.mark.timing_sensitive
def test_a_kill_during_a_ledger_wait_leaves_a_run_that_a_resume_finishes(tmp_path: Path, wait: str) -> None:
    database_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payload_path = tmp_path / "payloads"
    output_path = tmp_path / "output.jsonl"
    run_id = f"run-ledger-wait-{wait}"
    with LandscapeDB(database_url):
        pass

    with spawn_database_process_with_pause(
        database_url=database_url,
        seam=wait,
        action=_run_into_a_ledger_wait,
        action_args=(run_id, str(output_path), str(payload_path), wait),
    ) as child:
        ready = child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        assert ready.pid != os.getpid()
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed

    # What the dead process left of the acquisition it was in.
    pending = _attempt_states(database_url).count(PayloadAttemptState.PENDING)
    assert pending == (0 if wait in {"before-the-claim-begins-again", "during-the-confirmation-of-the-seal"} else 1)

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


def _run_until_a_seal_runs_out_of_budget(db: LandscapeDB, run_id: str, output_path: str, payload_path: str) -> None:
    """A seal that waits for the whole of its budget ends the run with its error. Nothing is killed."""
    _install_short_sink_lease()
    armed: list[bool] = []
    fault = SinkEffectCoordinator._fault

    def arm_once_the_source_is_read(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        armed.append(True)
        fault(self, seam)

    patch.object(SinkEffectCoordinator, "_fault", arm_once_the_source_is_read).start()
    _take_the_two_phase_acquisition(armed)
    seal = ledger_store.seal_on

    def always_waits(conn: Connection, *args: Any, **kwargs: Any) -> Any:
        sealed = seal(conn, *args, **kwargs)
        if armed:
            raise PayloadContentionError("injected lock wait")
        return sealed

    patch.object(ledger_store, "seal_on", always_waits).start()
    # The seal's own budget, shortened so that the test does not wait the shipped five seconds.
    patch.object(arbitration.ArbitrationScope, "completion_deadline", lambda self: arbitration.monotonic() + 0.5).start()
    config, graph = _build_pipeline(Path(output_path), rows=_ROWS)
    record = Path(output_path).with_suffix(".failure.json")
    try:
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
    except (PayloadContentionError, PayloadDeadlineError) as failure:
        record.write_text(json.dumps({"error": type(failure).__name__, "notes": list(failure.__notes__)}))
        return
    record.write_text(json.dumps({"error": None, "notes": []}))


@pytest.mark.skipif(os.name != "posix", reason="uses the process harness of the kill tests")
@pytest.mark.timing_sensitive
def test_a_seal_that_ran_out_of_budget_leaves_a_run_that_a_resume_finishes(tmp_path: Path) -> None:
    database_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payload_path = tmp_path / "payloads"
    output_path = tmp_path / "output.jsonl"
    run_id = "run-ledger-seal-without-time"
    with LandscapeDB(database_url):
        pass

    with spawn_database_process_at_seam(
        database_url=database_url,
        seam="run-ended-with-the-error",
        action=_run_until_a_seal_runs_out_of_budget,
        action_args=(run_id, str(output_path), str(payload_path)),
    ) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.release()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    # The run ended with the ledger's error, which says that the claim is saved and its attempt pending.
    failure = json.loads(output_path.with_suffix(".failure.json").read_text())
    assert failure["error"] in {"PayloadContentionError", "PayloadDeadlineError"}
    (note,) = failure["notes"]
    assert "seal step" in note and "The claim before it is saved" in note
    assert _attempt_states(database_url).count(PayloadAttemptState.PENDING) == 1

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

    assert sorted(output_path.read_text().splitlines()) == _EXPECTED_LINES
    assert json.loads(output_path.with_suffix(".result.json").read_text()) == {"status": "completed", "succeeded": len(_ROWS), "failed": 0}
