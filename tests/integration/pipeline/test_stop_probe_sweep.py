"""A stop at every point the engine reads the stop signal, compared with an uninterrupted run.

The stop signal is read through one object. A signal that counts its reads and
sets itself at the n-th read places a stop at each read point in turn, in the
same order every time at one worker. Each such run must be one of:

- equal to the uninterrupted control;
- interrupted or failed, and equal to the control after one resume;
- interrupted with source rows unread, where the resume check says so and
  asks for a fresh run (a source without a resume snapshot); every row that
  did enter the run is then decided or recorded as abandoned, and nothing
  reached a sink that the control did not write;
- different, with the difference declared: a row the stop cut is recorded as
  failed with a cancellation reason.

Anything else is a silent difference.

A second question is asked at each stop: did the run end interrupted with
nothing left to do? This requires the control's outcomes, verdicts, sink rows,
and loss facts, including adoption.

Every run here has one worker.
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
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
    group_losses_table,
    node_states_table,
    runs_table,
    token_outcomes_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.engine.admission import WorkPrevented
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.group_loss_facts import group_loss_facts
from tests.helpers.stop_reads import asked_by_a_write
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
        if asked_by_a_write():
            return super().is_set()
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


# Refusals the resume check states with a typed cause: rows were left unread, or a group
# member can never settle.
_DECLARED_REFUSALS = (ResumeRefusalCause.SOURCE_NOT_EXHAUSTED, ResumeRefusalCause.GROUP_UNSATISFIABLE)


def _resume(env: dict[str, Any]) -> ResumeRefusalCause | None:
    """Resume the run. Returns the cause when the resume check refuses with a declared cause."""
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    check = recovery.can_resume(run_id, env["graph"])
    if not check.can_resume and check.cause in _DECLARED_REFUSALS:
        return check.cause
    assert check.can_resume, check.reason
    env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
    )
    return None


def _status(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(runs_table.c.status)).scalar_one())


def _signature(env: dict[str, Any], root: Path) -> tuple[Any, ...]:
    """Compare run status, terminal outcomes, group verdicts, sink rows and group losses."""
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
        losses = group_loss_facts(conn)
    sinks = {
        path.name: sorted(path.read_text().splitlines())
        for path in sorted(root.glob("*.jsonl"))
        if path.name not in {"docs.jsonl", "input.jsonl"}
    }
    return _status(env), tuple(outcomes), tuple(verdicts), tuple(sorted(sinks.items())), losses


def _cancellation_reasons(env: dict[str, Any]) -> Counter[str]:
    """The cancellation reasons the run recorded against rows a stop cut."""
    with env["db"].connection() as conn:
        texts = [text for (text,) in conn.execute(select(node_states_table.c.error_json)).all() if text]
        texts += [text for (text,) in conn.execute(select(token_outcomes_table.c.context_json)).all() if text]
        # A row cut between two operations of one claim fails through the transform's error route.
        routed = [json.loads(details)["reason"] for (details,) in conn.execute(select(transform_errors_table.c.error_details_json)).all()]
    found = Counter(reason for reason in routed if reason in _CANCELLATION_REASONS)
    found.update(reason for text in texts for reason in _CANCELLATION_REASONS if reason in text)
    return found


def _undecided_tokens(env: dict[str, Any]) -> list[str]:
    """Tokens with neither a terminal outcome nor an abandonment record."""
    with env["db"].connection() as conn:
        minted = set(conn.execute(select(tokens_table.c.token_id)).scalars().all())
        settled = set(
            conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    (token_outcomes_table.c.completed == 1) | (token_outcomes_table.c.path == "abandoned")
                )
            )
            .scalars()
            .all()
        )
    return sorted(minted - settled)


def group_loss_reasons(env: dict[str, Any]) -> tuple[str, ...]:
    with env["db"].connection() as conn:
        return tuple(sorted(str(reason) for (reason,) in conn.execute(select(group_losses_table.c.reason)).all()))


def _wrote_only_control_rows(seen: tuple[Any, ...], control: tuple[Any, ...]) -> bool:
    control_sinks = {name: Counter(lines) for name, lines in control[3]}
    return all(not (Counter(lines) - control_sinks.get(name, Counter())) for name, lines in seen[3])


Loses = Callable[[ValueTransform, PipelineRow], bool]


def _lose(loses: Loses, original: Callable[..., TransformResult]) -> Callable[..., TransformResult]:
    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if loses(self, row):
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return original(self, row, ctx)

    return process


def _item(lost: int) -> Loses:
    return lambda _transform, row: row["item"] == lost


def _writes(value: str) -> Loses:
    """The transform whose first operation writes this literal."""
    return lambda transform, _row: transform._operations[0].expression == repr(value)


def _expansion(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _PIPELINE, _ROWS)


def _collector(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _COLLECTOR_ARM, [{"id": 1, "items": [1, 2, 3]}, {"id": 2, "items": [4, 5]}])


def _fork(root: Path) -> dict[str, Any]:
    return build_fork_pipeline(root, "flat")


def _fork_continuing(root: Path) -> dict[str, Any]:
    """The same fork, with a transform between the coalesce and its sink."""
    return build_fork_pipeline(root, "flat-continuing")


def _one_group(root: Path) -> dict[str, Any]:
    return build_pipeline(root, _COLLECTOR_ARM, [{"id": 1, "items": [1]}])


_FIXTURES: dict[str, tuple[Callable[[Path], dict[str, Any]], Loses | None]] = {
    # claimable rows and expansion children
    "expansion": (_expansion, None),
    # an aggregation buffer, barrier holds and a collector verdict
    "collector": (_collector, None),
    # the same with one member lost: a group loss the collector must answer
    "collector-with-a-lost-member": (_collector, _item(2)),
    # the group's only member is lost: a stop right after it leaves the
    # group's loss as the only thing the run still owes (no held sibling)
    "collector-losing-its-only-member": (_one_group, _item(1)),
    # an aggregation buffer feeding a fork and a coalesce
    "fork-and-coalesce": (_fork, None),
    # a fork losing one branch into a coalesce that continues: a group loss outside any collector
    "fork-losing-a-branch": (_fork_continuing, _writes("a2")),
}

# Fixtures whose control run must record at least one group loss.
_LOSING = frozenset(name for name, (_build, loses) in _FIXTURES.items() if loses is not None)


@dataclass
class Sweep:
    reads: int = 0
    control_loss_reasons: tuple[str, ...] = ()
    classes: Counter[str] = field(default_factory=Counter)
    silent: list[tuple[int, str]] = field(default_factory=list)
    # Stops that ended interrupted although the run already matched the control.
    nothing_left: list[tuple[int, str]] = field(default_factory=list)
    # Refused resumes that left a token undecided or a sink row the control lacks.
    refused_unsettled: list[tuple[int, str]] = field(default_factory=list)
    # Per stop that differs from the control with a declared cancellation: the reasons recorded.
    declared_reasons: list[tuple[int, tuple[str, ...]]] = field(default_factory=list)


def _sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str) -> Sweep:
    build, loses = _FIXTURES[fixture]
    return sweep_stops(tmp_path, monkeypatch, build, loses)


def sweep_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[Path], dict[str, Any]], loses: Loses | None) -> Sweep:
    """Stop at each read of the stop signal in turn and classify each run against the control."""
    if loses is not None:
        monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))

    control_root = tmp_path / "control"
    control_env = build(control_root)
    counting = _StopAtRead()
    _run(control_env, counting)
    assert not counting.is_set()
    control = _signature(control_env, control_root)
    result = Sweep(reads=counting.reads - 1, control_loss_reasons=group_loss_reasons(control_env))
    classes, silent = result.classes, result.silent
    for stop_at in range(1, result.reads + 1):
        root = tmp_path / f"stop-{stop_at}"
        env = build(root)
        raised = "none"
        try:
            _run(env, _StopAtRead(stop_at))
        except Exception as exc:
            raised = type(exc).__name__
        first_status = _status(env)
        before = _signature(env, root)
        if first_status == "interrupted" and before[1:] == control[1:]:
            result.nothing_left.append((stop_at, raised))
        resumed = first_status in {"interrupted", "failed"}
        if resumed:
            try:
                refused = _resume(env)
                if refused is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED:
                    # Declared: the run is recorded interrupted and the resume
                    # says a fresh run is needed, because rows were left unread.
                    assert first_status == "interrupted"
                    classes["interrupted-source-unread"] += 1
                    undecided = _undecided_tokens(env)
                    if undecided or not _wrote_only_control_rows(before, control):
                        result.refused_unsettled.append((stop_at, f"undecided tokens {undecided}; sinks {before[3]}"))
                    continue
                if refused is not None:
                    # Declared and loud: the resume check names a member that can never settle.
                    classes["refused-member-cannot-settle"] += 1
                    continue
            except Exception as exc:
                silent.append((stop_at, f"{first_status} after {raised}; the resume raised {type(exc).__name__}: {exc}"))
                classes["resume-raised"] += 1
                continue
        seen = _signature(env, root)
        if seen == control:
            classes["resumed-equal" if resumed else "equal"] += 1
        elif reasons := _cancellation_reasons(env):
            classes["declared-cancelled-row"] += 1
            result.declared_reasons.append((stop_at, tuple(sorted(reasons))))
        else:
            classes["silent"] += 1
            silent.append((stop_at, f"first status {first_status} after {raised}; saw {seen}; control {control}"))
    return result


def tally(name: str, result: Sweep) -> str:
    return (
        f"stop-read sweep [{name}]: reads={result.reads} classes={dict(sorted(result.classes.items()))} "
        f"control_group_losses={len(result.control_loss_reasons)} interrupted_with_nothing_left={len(result.nothing_left)} "
        f"refused_unsettled={len(result.refused_unsettled)} declared={result.declared_reasons}"
    )


@pytest.mark.parametrize("fixture", sorted(_FIXTURES))
def test_a_stop_at_any_read_is_equal_resumable_or_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], fixture: str
) -> None:
    result = _sweep(tmp_path, monkeypatch, fixture)
    reads, classes, silent = result.reads, result.classes, result.silent

    print(tally(fixture, result))
    record_property("tally", tally(fixture, result))
    assert reads > 0
    assert sum(classes.values()) == reads
    assert silent == []
    assert result.refused_unsettled == []
    assert bool(result.control_loss_reasons) == (fixture in _LOSING)
    # The sweep must reach a stop that interrupts and a stop that changes nothing.
    assert classes["resumed-equal"] > 0
    assert classes["equal"] + classes["resumed-equal"] + classes["declared-cancelled-row"] + classes["interrupted-source-unread"] == reads


def test_the_sweep_sees_a_stop_that_is_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control for the sweep itself: with the prevented-work record disabled, a stop leaves work undone
    and the run still ends as if complete. The sweep must report that as a silent difference."""
    monkeypatch.setattr(WorkPrevented, "record", lambda self: None)

    result = _sweep(tmp_path, monkeypatch, "expansion")

    assert result.classes["silent"] + result.classes["resume-raised"] > 0
    assert result.silent
