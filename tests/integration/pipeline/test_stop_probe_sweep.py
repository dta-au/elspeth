"""A stop at every point the engine reads the stop signal, compared with an uninterrupted run.

The stop signal is read through one object. A signal that counts its reads and
sets itself at the n-th read places a stop at each read point in turn, in the
same order every time at one worker. Each such run must be one of:

- equal to the uninterrupted control;
- interrupted or failed, and equal to the control after one resume;
- interrupted with source rows unread, where the resume check says so and
  asks for a fresh run (a source without a resume snapshot);
- different, with the difference declared: a row the stop cut is recorded as
  failed with a cancellation reason.

Anything else is a silent difference.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    node_states_table,
    runs_table,
    token_outcomes_table,
)
from elspeth.engine.admission import WorkPrevented
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline.test_barrier_hold_payload import _COLLECTOR_ARM, build_pipeline
from tests.integration.pipeline.test_stop_after_all_work import _PIPELINE, _ROWS
from tests.integration.pipeline.test_terminal_coalesce_in_unbound_fork import _build as build_fork_pipeline

_CANCELLATION_REASONS = ("cancelled_after_partial_work", "shutdown_requested")


class _StopAtRead(threading.Event):
    """A stop signal that sets itself at its n-th read; with no n it only counts."""

    def __init__(self, stop_at: int | None = None) -> None:
        super().__init__()
        self.reads = 0
        self._stop_at = stop_at

    def is_set(self) -> bool:
        self.reads += 1
        if self._stop_at is not None and self.reads >= self._stop_at:
            self.set()
        return super().is_set()


def _run(env: dict[str, Any], event: threading.Event) -> None:
    catalog_sha256, catalog_source = read_openrouter_catalog_snapshot_id()
    env["orchestrator"].run(
        env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
        openrouter_catalog_sha256=catalog_sha256,
        openrouter_catalog_source=catalog_source,
    )


def _resume(env: dict[str, Any]) -> bool:
    """Resume the run. False when the resume is refused because the source was not read to its end."""
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    check = recovery.can_resume(run_id, env["graph"])
    if not check.can_resume and check.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED:
        return False
    assert check.can_resume, check.reason
    env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
    )
    return True


def _status(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(runs_table.c.status)).scalar_one())


def _signature(env: dict[str, Any], root: Path) -> tuple[Any, ...]:
    """What a reader of the finished run sees: status, terminal outcomes, group verdicts, sink rows."""
    with env["db"].connection() as conn:
        outcomes = sorted(
            Counter(
                (str(outcome), str(path))
                for outcome, path in conn.execute(
                    select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)
                ).all()
            ).items()
        )
        verdicts = sorted(str(reason) for (reason,) in conn.execute(select(collector_group_failures_table.c.failure_reason)).all())
    sinks = {
        path.name: sorted(path.read_text().splitlines())
        for path in sorted(root.glob("*.jsonl"))
        if path.name not in {"docs.jsonl", "input.jsonl"}
    }
    return _status(env), tuple(outcomes), tuple(verdicts), tuple(sorted(sinks.items()))


def _declares_a_cancelled_row(env: dict[str, Any]) -> bool:
    with env["db"].connection() as conn:
        texts = [text for (text,) in conn.execute(select(node_states_table.c.error_json)).all() if text]
        texts += [text for (text,) in conn.execute(select(token_outcomes_table.c.context_json)).all() if text]
    return any(reason in text for text in texts for reason in _CANCELLATION_REASONS)


def _lose_item(lost: int, original: Callable[..., TransformResult]) -> Callable[..., TransformResult]:
    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if row["item"] == lost:
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return original(self, row, ctx)

    return process


def _expansion(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _PIPELINE, _ROWS)


def _collector(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _COLLECTOR_ARM, [{"id": 1, "items": [1, 2, 3]}, {"id": 2, "items": [4, 5]}])


def _fork(root: Path) -> dict[str, Any]:
    return build_fork_pipeline(root, "flat")


def _one_group(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _COLLECTOR_ARM, [{"id": 1, "items": [1]}])


_FIXTURES: dict[str, tuple[Callable[[Path], dict[str, Any]], int | None]] = {
    # claimable rows and expansion children
    "expansion": (_expansion, None),
    # an aggregation buffer, barrier holds and a collector verdict
    "collector": (_collector, None),
    # the same with one member lost: a group loss the collector must answer
    "collector-with-a-lost-member": (_collector, 2),
    # the group's only member is lost: a stop right after it leaves the
    # group's loss as the only thing the run still owes (no held sibling)
    "collector-losing-its-only-member": (_one_group, 1),
    # an aggregation buffer feeding a fork and a coalesce
    "fork-and-coalesce": (_fork, None),
}


def _sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str) -> tuple[int, Counter[str], list[tuple[int, str]]]:
    """Stop at each read in turn. Returns (reads in the control, class counts, silent differences)."""
    build, lost_item = _FIXTURES[fixture]
    if lost_item is not None:
        monkeypatch.setattr(ValueTransform, "process", _lose_item(lost_item, ValueTransform.process))

    control_root = tmp_path / "control"
    control_env = build(control_root)
    counting = _StopAtRead()
    _run(control_env, counting)
    assert not counting.is_set()
    reads = counting.reads - 1
    control = _signature(control_env, control_root)

    classes: Counter[str] = Counter()
    silent: list[tuple[int, str]] = []
    for stop_at in range(1, reads + 1):
        root = tmp_path / f"stop-{stop_at}"
        env = build(root)
        raised = "none"
        try:
            _run(env, _StopAtRead(stop_at))
        except Exception as exc:
            raised = type(exc).__name__
        first_status = _status(env)
        resumed = first_status in {"interrupted", "failed"}
        if resumed:
            try:
                if not _resume(env):
                    # Declared: the run is recorded interrupted and the resume
                    # says a fresh run is needed, because rows were left unread.
                    assert first_status == "interrupted"
                    classes["interrupted-source-unread"] += 1
                    continue
            except Exception as exc:
                silent.append((stop_at, f"{first_status} after {raised}; the resume raised {type(exc).__name__}: {exc}"))
                classes["resume-raised"] += 1
                continue
        seen = _signature(env, root)
        if seen == control:
            classes["resumed-equal" if resumed else "equal"] += 1
        elif _declares_a_cancelled_row(env):
            classes["declared-cancelled-row"] += 1
        else:
            classes["silent"] += 1
            silent.append((stop_at, f"first status {first_status} after {raised}; saw {seen}; control {control}"))
    return reads, classes, silent


@pytest.mark.parametrize("fixture", sorted(_FIXTURES))
def test_a_stop_at_any_read_is_equal_resumable_or_declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str) -> None:
    reads, classes, silent = _sweep(tmp_path, monkeypatch, fixture)

    print(f"stop-read sweep [{fixture}]: reads={reads} classes={dict(sorted(classes.items()))}")
    assert reads > 0
    assert sum(classes.values()) == reads
    assert silent == []
    # The sweep must reach a stop that interrupts and a stop that changes nothing.
    assert classes["resumed-equal"] > 0
    assert classes["equal"] + classes["resumed-equal"] + classes["declared-cancelled-row"] + classes["interrupted-source-unread"] == reads


def test_the_sweep_sees_a_stop_that_is_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control for the sweep itself: with the prevented-work record disabled, a stop leaves work undone
    and the run still ends as if complete. The sweep must report that as a silent difference."""
    monkeypatch.setattr(WorkPrevented, "record", lambda self: None)

    _reads, classes, silent = _sweep(tmp_path, monkeypatch, "expansion")

    assert classes["silent"] + classes["resume-raised"] > 0
    assert silent
