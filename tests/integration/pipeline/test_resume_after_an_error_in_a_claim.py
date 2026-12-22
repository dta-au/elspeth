"""An error and a process death after the same commit of a claim resume to the uninterrupted result.

An error that ends a run differs from a process death: the live drain marks the
claimed work item FAILED before the worker exits. What the claim had committed
must be finished by a resume, once, and what it had only staged in memory must
not reach the record. The two ways to stop must therefore end alike.

The sweep stops a run after a commit that a claim makes, from its first
statement to the statement that follows its close, and resumes it with new
objects. It does so once for every distinct place in the engine that commits
inside a claim, and as the work of every claim returns, as an error and as the
death of a real process.

The shapes nest one bound group in another. A row union cannot stand inside a
collector's scope (the build refuses it), so its case is the collector in it.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from traceback import walk_stack
from typing import Any, NoReturn

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Connection

from elspeth.contracts import PipelineRow
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table, token_work_items_table
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.landscape import expire_leader_seat, expire_lease
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _SHAPES, _build, _record
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _resume, _run, _status, _undecided_tokens

_DIED = 137


class _InjectedError(RuntimeError):
    pass


def _raise_error() -> NoReturn:
    raise _InjectedError("error after a commit of the claim")


def _die() -> NoReturn:
    os._exit(_DIED)


@dataclass(frozen=True, slots=True)
class _Point:
    """A place to stop: after the n-th commit of the claims, or as the work of the n-th claim returns.

    After a claim's last commit the next statement is usually its close, where an error leaves the
    item leased. An error as the work returns, such as a heartbeat's, marks the item failed.
    """

    after: str
    number: int


class _StopAfterCommit:
    """Stop once, at the first statement after a commit that a claim makes on the engine's thread, or as its work returns."""

    def __init__(self, stop_at: _Point | None = None, stop: Callable[[], NoReturn] = _raise_error) -> None:
        self.commits = 0
        self.claims = 0
        # The engine functions active at a commit, with the last commit of their first unbroken series.
        self.places: dict[tuple[str, ...], int] = {}
        self.fired = False
        self._stop_at = stop_at
        self._stop = stop
        self._armed = False
        self._in_claim = False
        # Once a claim's work returns, its heartbeat and its close are the next two commits.
        self._commits_to_close: int | None = None
        self._thread = threading.current_thread()

    def claim(self, process: Callable[..., Any]) -> Callable[..., Any]:
        def process_claim(*args: Any, **kwargs: Any) -> Any:
            self._in_claim, self._commits_to_close = True, None
            try:
                result = process(*args, **kwargs)
            finally:
                self._commits_to_close = 2
            self.claims += 1
            if self._stop_at == _Point("work", self.claims):
                self._armed, self.fired = False, True
                self._stop()
            return result

        return process_claim

    def on_commit(self, _conn: Connection) -> None:
        if not self._in_claim or threading.current_thread() is not self._thread:
            return
        self.commits += 1
        place = tuple(
            frame.f_code.co_qualname for frame, _line in walk_stack(None) if frame.f_globals["__name__"].startswith("elspeth.engine.")
        )
        if self.places.setdefault(place, self.commits) == self.commits - 1:
            self.places[place] = self.commits
        self._armed = self._stop_at == _Point("commit", self.commits)
        if self._commits_to_close is not None:
            self._commits_to_close -= 1
            self._in_claim = self._commits_to_close > 0

    def on_statement(self, *_args: object) -> None:
        if self._armed and threading.current_thread() is self._thread:
            self._armed, self.fired = False, True
            self._stop()

    def points(self) -> list[_Point]:
        """One commit for every distinct place, and the return of every claim's work."""
        return [
            *(_Point("commit", number) for number in sorted(self.places.values())),
            *(_Point("work", number) for number in range(1, self.claims + 1)),
        ]

    @contextmanager
    def watch(self, env: dict[str, Any], patch: pytest.MonkeyPatch) -> Iterator[None]:
        engine = env["db"].engine
        event.listen(engine, "commit", self.on_commit)
        event.listen(engine, "before_cursor_execute", self.on_statement)
        try:
            with patch.context() as claims:
                claims.setattr(RowProcessor, "_process_single_token", self.claim(RowProcessor._process_single_token))
                yield
        finally:
            event.remove(engine, "commit", self.on_commit)
            event.remove(engine, "before_cursor_execute", self.on_statement)


@dataclass(frozen=True, slots=True)
class _Case:
    shape: str
    # A discarded row's loss commits with its outcome. A row routed to a sink has no outcome
    # yet when its loss is staged: the loss commits with the claim's close.
    routed: bool
    # The parents whose claim the sweep must stop between their outcome and their close.
    parent_paths: frozenset[str]

    @property
    def name(self) -> str:
        return f"{self.shape}-{'routed' if self.routed else 'discarded'}"

    def install(self, patch: pytest.MonkeyPatch) -> None:
        settings, loses = _SHAPES[self.shape]
        if self.routed:
            settings = settings.replace("on_error: discard\n    options:\n      schema", "on_error: out\n    options:\n      schema")
        patch.setitem(_SHAPES, self.name, (settings, loses))
        patch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))


_FORKS = frozenset({"fork_parent"})
_SHAPE_PARENTS = {
    "coalesce-in-coalesce": _FORKS,
    "collector-in-coalesce": _FORKS | {"expand_parent"},
    "collector-in-row-union": _FORKS | {"expand_parent"},
}
_CASES = [
    *(_Case(shape, routed, parents) for shape, parents in _SHAPE_PARENTS.items() for routed in (False, True)),
    _Case("coalesce-depth-three", True, _FORKS),
]


def _run_until_death(root: str, case: _Case, stop_at: _Point) -> None:
    patch = pytest.MonkeyPatch()
    case.install(patch)
    env = _build(Path(root), case.name)
    with _StopAfterCommit(stop_at, _die).watch(env, patch):
        _run(env, threading.Event())


def _stop_by_death(root: Path, case: _Case, stop_at: _Point) -> str:
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([__name__])
    child = context.Process(target=_run_until_death, args=(str(root), case, stop_at))
    child.start()
    child.join(timeout=120)
    assert child.exitcode == _DIED, (stop_at, child.exitcode)
    return "a process death"


def _stop_by_error(root: Path, case: _Case, stop_at: _Point, patch: pytest.MonkeyPatch) -> str:
    env = _build(root, case.name)
    stop = _StopAfterCommit(stop_at)
    raised = "none"
    with stop.watch(env, patch):
        try:
            _run(env, threading.Event())
        except Exception as exc:
            raised = type(exc).__name__
    assert stop.fired and raised != "none", (stop_at, raised)
    assert _status(env) == "failed"
    env["db"].close()
    return raised


def _expire_dead_worker(env: dict[str, Any], *, died: bool) -> None:
    """Lapse the claims, and the seat, that a stopped worker still holds; a resume would wait for them."""
    items = token_work_items_table.c
    with env["db"].connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        leased = list(conn.execute(select(items.work_item_id).where(items.status == "leased")).scalars())
    if died:
        expire_leader_seat(env["db"], run_id)
    for work_item_id in leased:
        expire_lease(env["db"].engine, work_item_id)


def _executions_of_decided_tokens(env: dict[str, Any]) -> Counter[tuple[str, str]]:
    decided = select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)
    states = node_states_table.c
    with env["db"].connection() as conn:
        found = conn.execute(select(states.token_id, states.node_id).where(states.token_id.in_(decided))).all()
    return Counter((str(token_id), str(node_id)) for token_id, node_id in found)


def _open_parents(env: dict[str, Any], path: str) -> dict[str, str]:
    """Parents whose outcome is recorded and whose claim did not close, with the status of their work item."""
    parents = select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.path == path)
    items = token_work_items_table.c
    with env["db"].connection() as conn:
        found = conn.execute(
            select(items.token_id, items.status).where(items.status.in_(("leased", "failed")), items.token_id.in_(parents))
        ).all()
    return {str(token_id): str(status) for token_id, status in found}


def _in_control_order(seen: tuple[Any, ...]) -> tuple[Any, ...]:
    """The record, with the failed outer group's cause as the control names it.

    A restart can bring the late sibling to its outer group before the replayed loss. The group then
    fails for the lost branch and holds the sibling, where the control turned the sibling away from
    a group that had already failed. The outcomes, losses and output are the same either way.
    """
    *record, causes = seen
    sibling_first, loss_first = ("branch_lost:outer_a", ("outer_b",)), ("scope_group_failed", ())
    tally: Counter[Any] = Counter()
    for cause, count in causes:
        tally[loss_first if cause == sibling_first else cause] += count
    return (*record, tuple(sorted(tally.items())))


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("case", _CASES, ids=lambda case: case.name)
def test_an_error_and_a_death_after_a_commit_resume_to_the_uninterrupted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _Case
) -> None:
    explode = JSONExplode.process
    exploded: list[str] = []

    def count_explode(self: JSONExplode, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        assert ctx.token is not None
        exploded.append(ctx.token.token_id)
        return explode(self, row, ctx)

    monkeypatch.setattr(JSONExplode, "process", count_explode)
    case.install(monkeypatch)
    counting = _StopAfterCommit()
    control_env = _build(tmp_path / "control", case.name)
    with counting.watch(control_env, monkeypatch):
        _run(control_env, threading.Event())
    control = _in_control_order(_record(control_env, tmp_path / "control", case.name))
    control_env["db"].close()

    classes: Counter[tuple[str, str]] = Counter()
    different: list[tuple[_Point, str, str]] = []
    stopped_after: Counter[tuple[str, str, str]] = Counter()
    points = counting.points()
    for stop_at in points:
        for stopped_by in ("error", "death"):
            root = tmp_path / f"{stopped_by}-{stop_at.after}-{stop_at.number}"
            died = stopped_by == "death"
            raised = _stop_by_death(root, case, stop_at) if died else _stop_by_error(root, case, stop_at, monkeypatch)
            exploded.clear()

            fresh = _build(root, case.name, purpose=SinkEffectExecutionPurpose.RESUME)
            open_parents = {path: _open_parents(fresh, path) for path in case.parent_paths}
            stopped_after.update((stopped_by, path, status) for path, parents in open_parents.items() for status in parents.values())
            _expire_dead_worker(fresh, died=died)
            decided = _executions_of_decided_tokens(fresh)
            try:
                refused = _resume(fresh)
                if refused is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED:
                    classes[stopped_by, "source-unread"] += 1
                    continue
                seen = _in_control_order(_record(fresh, root, case.name))
                undecided = _undecided_tokens(fresh)
                executions = _executions_of_decided_tokens(fresh)
            except Exception as exc:
                classes[stopped_by, "resume-raised"] += 1
                different.append((stop_at, stopped_by, f"after {raised} the resume raised {type(exc).__name__}: {exc}"))
                continue
            finally:
                fresh["db"].close()
            if refused is not None or undecided or seen != control:
                classes[stopped_by, "resumed-different"] += 1
                different.append((stop_at, stopped_by, f"refused {refused}; undecided {undecided}; saw {seen}; control {control}"))
            else:
                classes[stopped_by, "resumed-equal"] += 1
            # A gate is evaluated again and matched to the fork it committed. Nothing else that is decided runs.
            rerun = {token for (token, node), count in decided.items() if executions[token, node] != count}
            if rerun - open_parents["fork_parent"].keys():
                different.append((stop_at, stopped_by, f"decided tokens ran again: {sorted(rerun)}"))
            if open_parents.get("expand_parent", {}).keys() & set(exploded):
                different.append((stop_at, stopped_by, "a transform whose expansion was committed was called again"))

    print(
        f"stop sweep [{case.name}]: commits={counting.commits} claims={counting.claims} points={len(points)} classes={dict(sorted(classes.items()))} "
        f"stopped_after={dict(sorted(stopped_after.items()))}"
    )
    for line in different:
        print(*line)
    assert different == []
    assert classes["error", "source-unread"] == classes["death", "source-unread"]
    assert classes["error", "resumed-equal"] == classes["death", "resumed-equal"] > 0
    for path in case.parent_paths:
        assert stopped_after["error", path, "leased"] + stopped_after["error", path, "failed"] > 0, path
        assert stopped_after["death", path, "leased"] > 0, path
    assert stopped_after["error", "fork_parent", "failed"] > 0
