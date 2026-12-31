"""A process dies after a batch result is committed and before its rows are released.

The aggregation stands behind a join or a row union that its rows have left. A
fresh process resumes the run. The rows must go where an uncut run sends them,
and the batch must not run a second time.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.contracts.types import CoalesceName
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import batches_table, runs_table, token_outcomes_table, token_work_items_table
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_stats import BatchStats
from tests.e2e.recovery.harness import spawn_database_process_at_seam, spawn_database_process_with_pause
from tests.e2e.recovery.test_aggregation_release_process_death import _mark_killed_run_failed
from tests.e2e.recovery.test_sink_effect_process_death_matrix import _wait_until_run_is_resumable
from tests.integration.pipeline import test_nested_loss_stop_and_crash as harness
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _signature, _status

_DOCS = [{"id": 1, "value": 10}, {"id": 2, "value": 20}]
# A bound for a child that hangs. The child imports the provider packages before its run starts.
_PROCESS_TIMEOUT_SECONDS = 60.0
_SOURCE = _HEAD.partition("gates:")[0].rstrip("\n")


def _batch(reads: str, writes: str) -> str:
    """The aggregation goes into the section that the source's own buffer opened."""
    return f"""
  - name: total
    plugin: batch_stats
    input: {reads}
    on_success: {writes}
    on_error: discard
    trigger: {{{{}}}}
    options:
      value_field: value
      schema: {{{{mode: observed}}}}
gates:"""


def _fork(name: str, reads: str, first: str, second: str) -> str:
    return f"""
  - name: {name}
    input: {reads}
    condition: "True"
    on_error: discard
    routes: {{{{"true": fork, "false": discard}}}}
    fork_to: [{first}, {second}]"""


def _join(name: str, branches: str, *, merge: str = "union", on_success: str | None = None) -> str:
    target = "" if on_success is None else f"\n    on_success: {on_success}"
    return f"""
  - name: {name}
    branches: {{{{{branches}}}}}
    policy: require_all
    merge: {merge}{target}"""


def _row_union(branches: str) -> str:
    return f"""
row_unions:
  - name: both
    branches: {{{{{branches}}}}}
    on_success: released"""


_SPLIT = _fork("split", "fork_input", "a", "b")
_SPLIT_AGAIN = _fork("split_again", "a", "a1", "a2")
_A = _mark("mark_a", "a", "a_done", "done")
_A1 = _mark("mark_a1", "a1", "a1_done", "done")
_END = _mark("end", "totalled", "out", "done")
_JOINED = _join("joined", "a: a_done, b: b")
_SHAPES = {
    # The rows have left their join.
    "behind-a-join-then-a-step": _SOURCE + _batch("joined", "totalled") + _SPLIT + "\ntransforms:" + _A + _END + "\ncoalesce:" + _JOINED,
    "behind-a-join-then-an-output": _SOURCE + _batch("joined", "out") + _SPLIT + "\ntransforms:" + _A + "\ncoalesce:" + _JOINED,
    # The rows still owe a join. The build refuses such a pipeline, and the engine routes its rows all the same.
    "in-a-branch-before-its-join": (
        _SOURCE
        + _batch("a", "totalled")
        + _SPLIT
        + "\ntransforms:"
        + _mark("end", "totalled", "a_done", "done")
        + "\ncoalesce:"
        + _join("joined", "a: a_done, b: b", merge="nested", on_success="out")
    ),
    "directly-before-its-join": (
        _SOURCE + _batch("a", "a_done") + _SPLIT + "\ncoalesce:" + _join("joined", "a: a_done, b: b", merge="nested", on_success="out")
    ),
    "between-an-inner-and-an-outer-join": (
        _SOURCE
        + _batch("inner", "a_done")
        + _SPLIT
        + _SPLIT_AGAIN
        + "\ntransforms:"
        + _A1
        + "\ncoalesce:"
        + _join("inner", "a1: a1_done, a2: a2")
        + _join("joined", "a: a_done, b: b", merge="nested", on_success="out")
    ),
    # The rows have left their row union.
    "behind-a-row-union": _SOURCE + _batch("released", "totalled") + _SPLIT + "\ntransforms:" + _A + _END + _row_union("a: a_done, b: b"),
}


_OWES_A_JOIN = {"in-a-branch-before-its-join", "directly-before-its-join", "between-an-inner-and-an-outer-join"}


def _docs(shape: str) -> list[dict[str, Any]]:
    """A batch in a branch is the only arrival of its row there, so such a shape gets one row."""
    return _DOCS[:1] if shape in _OWES_A_JOIN else _DOCS


def _build(root: Path, shape: str, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(harness._SHAPES, shape, (_SHAPES[shape], lambda *_: False))
        if shape in _OWES_A_JOIN:
            patch.setattr("elspeth.core.dag.builder.validate_no_aggregations_in_regions", lambda *_args, **_arguments: None)
        return harness._build(root, shape, purpose=purpose, docs=_docs(shape))


def _count_batches(root: Path) -> None:
    """Note every batch that this process runs. The process ends afterwards, so nothing is undone."""
    process = BatchStats.process

    def noted(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        with (root / "batches.txt").open("a") as note:
            note.write(f"{len(rows)}\n")
        return process(self, rows, ctx)

    pytest.MonkeyPatch().setattr(BatchStats, "process", noted)


def _run_until_the_release(_db: LandscapeDB, pause: Callable[[], None], shape: str, root: str) -> None:
    env = _build(Path(root), shape)
    _count_batches(Path(root))
    complete = RowProcessor._complete_aggregation_flush

    def pause_before_the_release(self: RowProcessor, node_id: Any, *args: Any, **arguments: Any) -> Any:
        if str(node_id).startswith("aggregation_total_"):
            pause()
        return complete(self, node_id, *args, **arguments)

    pytest.MonkeyPatch().setattr(RowProcessor, "_complete_aggregation_flush", pause_before_the_release)
    _run(env, threading.Event())


def _resume_the_run(_db: LandscapeDB, shape: str, root: str) -> None:
    env = _build(Path(root), shape, SinkEffectExecutionPurpose.RESUME)
    _count_batches(Path(root))
    refused = _resume(env)
    if refused is not None:
        raise AssertionError(f"the resume was refused: {refused}")


def _run_killed_before_the_release(root: Path, shape: str) -> str:
    """Run to the committed batch result, kill the process, and leave the run for a resume. Returns the database URL."""
    root.mkdir()
    url = f"sqlite:///{root / 'audit.db'}"
    with LandscapeDB(url):
        pass
    with spawn_database_process_with_pause(
        database_url=url, seam="before-the-release", action=_run_until_the_release, action_args=(shape, str(root))
    ) as child:
        assert child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS).pid != os.getpid()
        child.kill()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).was_killed
    with LandscapeDB.from_url(url, create_tables=False) as db, db.connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        released = conn.execute(
            select(func.count())
            .select_from(token_work_items_table)
            .where(token_work_items_table.c.barrier_key.like("aggregation_total_%"), token_work_items_table.c.status != "blocked")
        ).scalar_one()
    assert released == 0, "the kill came after the release"
    _mark_killed_run_failed(url, run_id)
    _wait_until_run_is_resumable(url, run_id)
    return url


def _batches_of_the_aggregation(env: dict[str, Any]) -> list[str]:
    batches = batches_table.c
    with env["db"].connection() as conn:
        return list(conn.execute(select(batches.status).where(batches.aggregation_node_id.like("aggregation_total_%"))).scalars())


def _tokens_with_two_terminal_outcomes(env: dict[str, Any]) -> list[str]:
    outcomes = token_outcomes_table.c
    with env["db"].connection() as conn:
        return list(
            conn.execute(
                select(outcomes.token_id).where(outcomes.completed == 1).group_by(outcomes.token_id).having(func.count() > 1)
            ).scalars()
        )


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("shape", [shape for shape in _SHAPES if shape not in _OWES_A_JOIN])
def test_rows_of_a_committed_batch_go_where_an_uncut_run_sends_them(tmp_path: Path, shape: str) -> None:
    control = _build(tmp_path / "control", shape)
    _run(control, threading.Event())
    assert _status(control) == "completed"
    root = tmp_path / "killed"
    url = _run_killed_before_the_release(root, shape)
    assert not (root / "out.jsonl").exists()

    with spawn_database_process_at_seam(database_url=url, seam="resumed", action=_resume_the_run, action_args=(shape, str(root))) as child:
        child.wait_until_ready(timeout=_PROCESS_TIMEOUT_SECONDS)
        child.release()
        assert child.wait_for_exit(timeout=_PROCESS_TIMEOUT_SECONDS).exitcode == 0

    resumed = _build(root, shape, SinkEffectExecutionPurpose.RESUME)
    assert _signature(resumed, root)[:3] == _signature(control, tmp_path / "control")[:3]
    assert (root / "out.jsonl").read_text() == (tmp_path / "control" / "out.jsonl").read_text()
    assert (root / "batches.txt").read_text().split() == [str(len(_docs(shape)) * (2 if shape == "behind-a-row-union" else 1))]
    assert _batches_of_the_aggregation(resumed) == ["completed"]
    assert _tokens_with_two_terminal_outcomes(resumed) == []


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("shape", sorted(_OWES_A_JOIN))
def test_rows_that_still_owe_a_join_are_sent_to_it(tmp_path: Path, shape: str) -> None:
    """An uncut run and a resumed one both bring the batch's row to the join, which cannot take a row made by a batch."""
    control = _build(tmp_path / "control", shape)
    with pytest.raises(OrchestrationInvariantError, match=r"coalesce_tokens: parent token .* has no innermost FORK frame"):
        _run(control, threading.Event())
    root = tmp_path / "killed"
    _run_killed_before_the_release(root, shape)

    with pytest.raises(OrchestrationInvariantError, match=r"coalesce_tokens: parent token .* has no innermost FORK frame"):
        _resume(_build(root, shape, SinkEffectExecutionPurpose.RESUME))


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(
    ("shape", "refusal"),
    [
        ("behind-a-join-then-a-step", "is downstream of coalesce 'joined'"),
        ("behind-a-join-then-an-output", "without explicit terminal sink context"),
    ],
)
def test_a_stored_row_that_names_a_finished_join_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, refusal: str
) -> None:
    """Such a row is not read in another way: its run is refused again, without output and without a second batch."""
    root = tmp_path / "killed"
    _run_killed_before_the_release(root, shape)
    with monkeypatch.context() as patch:
        patch.setattr(RowProcessor, "_derive_coalesce_from_tokens", lambda *_: (None, CoalesceName("joined")))
        with pytest.raises(OrchestrationInvariantError, match=refusal):
            _resume(_build(root, shape, SinkEffectExecutionPurpose.RESUME))

    again = _build(root, shape, SinkEffectExecutionPurpose.RESUME)
    with pytest.raises(OrchestrationInvariantError, match=refusal):
        _resume(again)

    assert _status(again) == "failed"
    assert not (root / "out.jsonl").exists()
    assert _batches_of_the_aggregation(again) == ["completed"]
