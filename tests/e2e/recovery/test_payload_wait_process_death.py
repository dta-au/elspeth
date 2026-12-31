"""A process that dies while a payload ledger step waits leaves a run that a resume finishes.

A ledger step that meets a lock wait pauses and is repeated. The pause may be
long, and a serving process that is asked to stop during a longer stall is
ended hard. Each case kills a real process inside such a pause and resumes
the run in a fresh one.

A standalone write at the sink boundary exercises registration before commit
and the independent confirmation after commit.
"""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table, run_coordination_table
from elspeth.core.payload_ledger import arbitration, uses
from elspeth.core.payload_ledger import store as ledger_store
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.runtime import RunPayloadStore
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


_PROBE = b"registration at the sink"
_KEY = sha256(_PROBE).hexdigest()
_WAITS = ("in-transaction", "settle", "confirmation")


def _install_wait(phase: str, pause: object = None) -> None:
    _install_short_sink_lease()
    fault = SinkEffectCoordinator._fault

    def register(self: SinkEffectCoordinator, seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_RESERVATION:
            store = self._factory.payload_store
            assert isinstance(store, RunPayloadStore)
            name = "write_uses_on" if phase != "confirmation" else "recorded_on"
            original = uses.write_uses_on if phase != "confirmation" else uses.recorded_on

            def wait(conn: Connection, facts: Any) -> None:
                original(conn, facts)
                assert conn.in_transaction()
                if phase == "in-transaction" and callable(pause):
                    pause()
                assert {f.digest for f in facts} == {_KEY}
                raise PayloadContentionError("injected lock wait")

            with patch.object(ledger_store, name, wait), patch.object(RunPayloadPolicy, "deadline", lambda self, **kw: monotonic() + 0.5):
                store.store(_PROBE)
        fault(self, seam)

    patch.object(SinkEffectCoordinator, "_fault", register).start()
    absorb = arbitration.PhaseWaits.absorb

    def stop(self: arbitration.PhaseWaits, exc: PayloadDeadlineError | PayloadContentionError | DBAPIError) -> None:
        if callable(pause) and self.phase == phase and str(exc) == "injected lock wait":
            pause()
        absorb(self, exc)

    patch.object(arbitration.PhaseWaits, "absorb", stop).start()


def _run_into_a_ledger_wait(db: LandscapeDB, pause: object, run_id: str, output_path: str, payload_path: str, wait: str) -> None:
    _install_wait(wait, pause)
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


def _evidence(url: str, run_id: str, committed: bool, epoch: int) -> None:
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as conn:
        u = payload_uses_table.c
        assert conn.execute(select(u.owner_kind, u.owner_id, u.purpose, u.site).where(u.digest == _KEY)).tuples().all() == (
            [("RUN", run_id, "CONTENT", "")] if committed else []
        )
        assert conn.execute(select(run_coordination_table.c.leader_epoch)).scalar_one() == epoch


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

    assert (payload_path / _KEY[:2] / _KEY).read_bytes() == _PROBE
    _evidence(database_url, run_id, wait == "confirmation", 1)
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

    _evidence(database_url, run_id, wait == "confirmation", 2)
    # Every row reached the sink once, and the run's totals say so.
    assert sorted(output_path.read_text().splitlines()) == _EXPECTED_LINES
    assert json.loads(output_path.with_suffix(".result.json").read_text()) == {"status": "completed", "succeeded": len(_ROWS), "failed": 0}


def _run_until_registration_runs_out_of_budget(db: LandscapeDB, run_id: str, output_path: str, payload_path: str) -> None:
    _install_wait("settle")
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
def test_registration_that_ran_out_of_budget_leaves_a_run_that_a_resume_finishes(tmp_path: Path) -> None:
    database_url = f"sqlite:///{tmp_path / 'landscape.db'}"
    payload_path = tmp_path / "payloads"
    output_path = tmp_path / "output.jsonl"
    run_id = "run-ledger-registration-without-time"
    with LandscapeDB(database_url):
        pass

    with spawn_database_process_at_seam(
        database_url=database_url,
        seam="run-ended-with-the-error",
        action=_run_until_registration_runs_out_of_budget,
        action_args=(run_id, str(output_path), str(payload_path)),
    ) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.release()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    failure = json.loads(output_path.with_suffix(".failure.json").read_text())
    assert failure["error"] in {"PayloadContentionError", "PayloadDeadlineError"}
    (note,) = failure["notes"]
    assert "settle step" in note and "This step saved nothing" in note
    _evidence(database_url, run_id, False, 1)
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
