"""A process dies just before, or just after, an inner join releases its merged row.

A step stands between the inner join and the outer one, and the inner branches
go straight into the inner join. A fresh process resumes the run. It must end
as an uncut run ends, with the same tokens and the same parents.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import runs_table
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_aggregation_release_process_death import _mark_killed_run_failed
from tests.e2e.recovery.test_sink_effect_process_death_matrix import _wait_until_run_is_resumable
from tests.integration.pipeline.test_steps_behind_an_inner_join import _assert_one_outcome_each, _build, _family
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _signature, _status

_SHAPE = "both-inner-branches-direct"
# A bound for a child that hangs. The child imports the provider packages before its run starts.
_PROCESS_TIMEOUT_SECONDS = 60.0


def _run_until_the_inner_release(_db: LandscapeDB, pause: Callable[[], None], cut: str, root: str) -> None:
    # The process is killed, so no patch is undone.
    patch = pytest.MonkeyPatch()
    env = _build(patch, Path(root), _SHAPE)
    complete = TokenSchedulerRepository.complete_barrier

    def pause_at_the_release(self: TokenSchedulerRepository, **arguments: Any) -> int:
        inner = arguments["barrier_key"].startswith("inner")
        if inner and cut == "before":
            pause()
        released = complete(self, **arguments)
        if inner:
            pause()
        return released

    patch.setattr(TokenSchedulerRepository, "complete_barrier", pause_at_the_release)
    _run(env, threading.Event())


def _resume_the_run(_db: LandscapeDB, root: str) -> None:
    refused = _resume(_build(pytest.MonkeyPatch(), Path(root), _SHAPE, SinkEffectExecutionPurpose.RESUME))
    if refused is not None:
        raise AssertionError(f"the resume was refused: {refused}")


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_run_killed_at_an_inner_join_ends_as_an_uncut_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    control = _build(monkeypatch, tmp_path / "control", _SHAPE)
    _run(control, threading.Event())
    assert _status(control) == "completed"
    root = tmp_path / "killed"
    root.mkdir()
    url = f"sqlite:///{root / 'audit.db'}"
    with LandscapeDB(url):
        pass
    with spawn_database_process_with_pause(
        database_url=url, seam=f"{cut}-the-inner-release", action=_run_until_the_inner_release, action_args=(cut, str(root))
    ) as child:
        assert child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS).pid != os.getpid()
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed
    assert not (root / "out.jsonl").exists()
    with LandscapeDB.from_url(url, create_tables=False) as db, db.connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
    _mark_killed_run_failed(url, run_id)
    _wait_until_run_is_resumable(url, run_id)

    with spawn_database_process_at_seam(database_url=url, seam="resumed", action=_resume_the_run, action_args=(str(root),)) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.release()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    resumed = _build(monkeypatch, root, _SHAPE, SinkEffectExecutionPurpose.RESUME)
    assert _signature(resumed, root) == _signature(control, tmp_path / "control")
    assert _family(resumed) == _family(control)
    _assert_one_outcome_each(resumed)
