"""A row whose claim was lost takes another route when it is processed again, and meets a step it had reached before.

A claim of the row goes from the gate directly to the last step, and the
process is SIGKILLed inside that step: the step's state of that claim is on
record. The next claim gets another answer from the step before the gate, and
the gate sends the row through a batch that passes its rows on. The batch's
release gives the row a new work item, whose first claim reaches the last
step.

The run ends as a run does in which the row took the second route from the
start: completed, the row written once. At the last step the state that
stands carries the highest attempt, above everything the row had recorded.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from elspeth.contracts import NodeStateStatus, PipelineRow, RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, nodes_table, runs_table, token_outcomes_table
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_aggregation_release_process_death import _mark_killed_run_failed, _output_rows, _single_run_id
from tests.e2e.recovery.test_sink_effect_process_death_matrix import _PROCESS_TIMEOUT_SECONDS, _wait_until_run_is_resumable
from tests.integration.pipeline.test_barrier_hold_payload import build_pipeline, resume_pipeline, run_pipeline

if TYPE_CHECKING:
    from collections.abc import Callable

# Both batches flush at the end of the source, so every step below runs after
# the source is exhausted and a killed run can be resumed.
_PIPELINE = """
aggregations:
  - name: first_hold
    plugin: test_passthrough_identity_batch
    input: buffered
    on_success: asked
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
  - name: second_hold
    plugin: test_passthrough_identity_batch
    input: held
    on_success: merged
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
transforms:
  - name: answer
    plugin: value_transform
    input: asked
    on_success: answered
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: answer
          expression: "row['said']"
  - name: last_step
    plugin: passthrough
    input: merged
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
gates:
  - name: by_answer
    input: answered
    condition: "row['answer'] == 'direct'"
    on_error: discard
    routes:
      'true': merged
      'false': held
queues:
  merged: {{}}
"""
_ROW = {"id": 1, "said": "direct"}
_ANSWER_STEP, _LAST_STEP = "value_transform", "passthrough"


def _the_step_before_the_gate_answers(said: str) -> None:
    """What that step answers in this process (the patch is never undone: the process ends)."""
    real_process = ValueTransform.process

    def process(self: ValueTransform, row: Any, ctx: Any) -> Any:
        return real_process(self, PipelineRow({**row.to_dict(), "said": said}, row.contract), ctx)

    pytest.MonkeyPatch().setattr(ValueTransform, "process", process)


def _the_process_pauses_inside(step: type[ValueTransform] | type[PassThrough], pause: Callable[[], None]) -> None:
    def pause_inside(self: Any, row: Any, ctx: Any) -> Any:
        pause()
        raise AssertionError("the process was to be killed inside this step")

    pytest.MonkeyPatch().setattr(step, "process", pause_inside)


def _run_and_pause(db: LandscapeDB, pause: Callable[[], None], work_dir: str, pause_at: str) -> None:
    """Child: the first run. The row pauses inside the named step, to be SIGKILLed there."""
    env = build_pipeline(Path(work_dir), _PIPELINE, [_ROW], db=db)
    if pause_at == _ANSWER_STEP:
        _the_process_pauses_inside(ValueTransform, pause)
    else:
        _the_step_before_the_gate_answers("direct")
        _the_process_pauses_inside(PassThrough, pause)
    run_pipeline(env)


def _resume_and_pause_inside_the_last_step(db: LandscapeDB, pause: Callable[[], None], work_dir: str) -> None:
    """Child: a resume in which the row goes directly to the last step again and pauses inside it."""
    env = build_pipeline(Path(work_dir), _PIPELINE, [_ROW], db=db)
    _the_step_before_the_gate_answers("direct")
    _the_process_pauses_inside(PassThrough, pause)
    resume_pipeline(env)


def _resume_on_the_other_route(db: LandscapeDB, work_dir: str) -> None:
    """Fresh process: the step before the gate now answers so that the row is held in the second batch."""
    env = build_pipeline(Path(work_dir), _PIPELINE, [_ROW], db=db)
    _the_step_before_the_gate_answers("held")
    result = resume_pipeline(env)
    assert result.status is RunStatus.COMPLETED, result.status


def _states(db: LandscapeDB) -> list[tuple[str, int, str]]:
    """Every state of the row: (plugin, attempt, status)."""
    with db.connection() as conn:
        rows = conn.execute(
            select(nodes_table.c.plugin_name, node_states_table.c.attempt, node_states_table.c.status)
            .join(
                nodes_table, (nodes_table.c.node_id == node_states_table.c.node_id) & (nodes_table.c.run_id == node_states_table.c.run_id)
            )
            .order_by(node_states_table.c.step_index, node_states_table.c.attempt)
        ).all()
    return [(str(name), int(attempt), NodeStateStatus(status).value) for name, attempt, status in rows]


def _kill_inside_the_step(database_url: str, action: Callable[..., None], action_args: tuple[object, ...]) -> None:
    with spawn_database_process_with_pause(
        database_url=database_url,
        seam="inside-the-step",
        action=action,
        action_args=action_args,
    ) as child:
        ready = child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        assert ready.pid != os.getpid()
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(
    ("first_kill_at", "lost_at_the_last_step", "stands_at_the_last_step"),
    [
        # The first claim reached the last step: attempt 0 there. The next claim starts at 1,
        # and the claim behind the batch above that.
        pytest.param(_LAST_STEP, [(0, "open")], 2, id="the_first_claim_was_lost_inside_the_last_step"),
        # The first claim was lost before the gate, the second inside the last step: attempt 1
        # there and nothing at 0. The third claim starts at 2, the claim behind the batch above that.
        pytest.param(_ANSWER_STEP, [(1, "open")], 3, id="the_second_claim_was_lost_inside_the_last_step"),
    ],
)
def test_a_row_that_takes_another_route_after_its_claim_was_lost_completes(
    tmp_path: Path, first_kill_at: str, lost_at_the_last_step: list[tuple[int, str]], stands_at_the_last_step: int
) -> None:
    work_dir = tmp_path / "killed"
    work_dir.mkdir()
    database_url = f"sqlite:///{work_dir / 'audit.db'}"
    with LandscapeDB(database_url):
        pass

    _kill_inside_the_step(database_url, _run_and_pause, (str(work_dir), first_kill_at))
    with LandscapeDB.from_url(database_url, create_tables=False) as killed_db:
        run_id = _single_run_id(killed_db)
    _mark_killed_run_failed(database_url, run_id)
    _wait_until_run_is_resumable(database_url, run_id)
    if first_kill_at != _LAST_STEP:
        _kill_inside_the_step(database_url, _resume_and_pause_inside_the_last_step, (str(work_dir),))
        _mark_killed_run_failed(database_url, run_id)
        _wait_until_run_is_resumable(database_url, run_id)

    with LandscapeDB.from_url(database_url, create_tables=False) as killed_db:
        # Control: a lost claim reached the last step, and nothing was written.
        assert [(attempt, status) for name, attempt, status in _states(killed_db) if name == _LAST_STEP] == lost_at_the_last_step
        recorded_before = max(attempt for _name, attempt, _status in _states(killed_db))
    assert _output_rows(work_dir / "out.jsonl") == []

    with spawn_database_process_at_seam(
        database_url=database_url,
        seam="fresh-process-resume-on-the-other-route",
        action=_resume_on_the_other_route,
        action_args=(str(work_dir),),
    ) as recovery:
        recovery.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        recovery.release()
        assert recovery.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    with LandscapeDB.from_url(database_url, create_tables=False) as resumed:
        states = _states(resumed)
        with resumed.connection() as conn:
            status = conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == run_id)).scalar_one()
            finished = conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)
            ).all()
    assert RunStatus(status) is RunStatus.COMPLETED
    assert _output_rows(work_dir / "out.jsonl") == [{"id": 1, "said": "held", "answer": "held"}]
    assert [(str(outcome), str(path)) for outcome, path in finished] == [("success", "default_flow")]
    at_the_last_step = [(attempt, status) for name, attempt, status in states if name == _LAST_STEP]
    assert at_the_last_step == [*lost_at_the_last_step, (stands_at_the_last_step, "completed")]
    # The state that stands is above everything the row had recorded when its last claim was lost.
    assert stands_at_the_last_step > recorded_before
