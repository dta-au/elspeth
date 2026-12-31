"""Slow, killed and vanished holders of a row at end of input, each in a process of its own.

A lease lasts 3 seconds here instead of 300, the default stall budget 6 instead
of 600, and a slow call 10 instead of 1,000. In the tests of slow calls the
transforms state that length, as a transform that calls a provider does.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

import elspeth.engine.item_stall as item_stall
import elspeth.engine.processor as processor_module
from elspeth.contracts import PipelineRow
from elspeth.contracts.batch_runtime import TimeBoundedCall
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.schema import token_work_items_table
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.orchestrator.processor_factory import build_row_processor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.fixtures.landscape import expire_leader_seat, expire_worker
from tests.helpers.count_group_followers import at_source_end
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _SHAPES, _build, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status

_LEASE_SECONDS = 3
_STALL_SECONDS = 6.0
_SLOW_SECONDS = 10.0
_NODE_SECONDS = 1.05
_REAL_LONG_CALL_SECONDS = 3600.0

_BUFFERED = at_source_end(_HEAD).partition("gates:")[0].replace("on_success: fork_input", "on_success: s0") + "transforms:"


def _chain(nodes: int) -> str:
    return _BUFFERED + "".join(_mark(f"m{i}", f"s{i}", "out" if i == nodes - 1 else f"s{i + 1}", f"n{i}") for i in range(nodes))


class _Stated(TimeBoundedCall):
    def __init__(self, seconds: float) -> None:
        self._seconds = seconds

    @property
    def longest_call_seconds(self) -> float:
        return self._seconds


@contextmanager
def _limits(stated_seconds: float, stall_seconds: float) -> Iterator[None]:
    """Shorten the lease and the stall budget, and let the transforms state this call length."""
    derive = item_stall.item_stall_seconds
    leader, follower = build_row_processor.__kwdefaults__, build_follower_processor.__kwdefaults__
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(item_stall, "DEFAULT_ITEM_STALL_BUDGET_SECONDS", stall_seconds)
        patch.setattr(processor_module, "item_stall_seconds", lambda plugins: derive([*plugins, _Stated(stated_seconds)]))
        patch.setitem(leader, "scheduler_lease_seconds", _LEASE_SECONDS)
        patch.setitem(leader, "scheduler_heartbeat_seconds", 1)
        patch.setitem(follower, "scheduler_lease_seconds", _LEASE_SECONDS)
        yield


def _pipeline(root: Path, nodes: int, rows: int, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(_SHAPES, "slow", (_chain(nodes), lambda *_: False))
        return _build(root, "slow", docs=[{"id": i + 1, "value": 1} for i in range(rows)], purpose=purpose)


def _node(transform: ValueTransform) -> int:
    return int(transform._operations[0].expression.strip("'").removeprefix("n"))


def _calls(root: Path) -> Counter[tuple[int, int]]:
    """How often each node was called for each row."""
    log = root / "calls"
    return Counter((row, node) for row, node in map(json.loads, log.read_text().splitlines())) if log.exists() else Counter()


@contextmanager
def _logged_calls(root: Path, seconds: Callable[[int, int], float]) -> Iterator[None]:
    original = ValueTransform.process

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        with (root / "calls").open("a") as log:
            log.write(json.dumps([row["id"], _node(self)]) + "\n")
        time.sleep(seconds(row["id"], _node(self)))
        return original(self, row, ctx)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ValueTransform, "process", process)
        yield


def _follower(root: Path, nodes: int, rows: int, pipe: Connection, slow_seconds: float) -> None:
    """Work on rows as ``elspeth join`` does; the last node of every row is slow."""
    env = _pipeline(root, nodes, rows)
    pipe.send("ready")
    with _limits(0.0, _STALL_SECONDS), _logged_calls(root, lambda _, node: slow_seconds if node == nodes - 1 else _NODE_SECONDS):
        processor, ctx = join_as_follower(env, pipe.recv(), item_heartbeat_seconds=1)
        processor._idle_poll_seconds = 0.05
        assert ctx.member_token is not None
        pipe.send(ctx.member_token.worker_id)
        assert pipe.recv() == "go"
        processor.run(ctx)
    env["db"].close()


@contextmanager
def _followers(root: Path, nodes: int, rows: int, count: int, slow_seconds: float) -> Iterator[list[tuple[BaseProcess, Connection]]]:
    spawn = multiprocessing.get_context("spawn")
    children = []
    for _ in range(count):
        here, there = spawn.Pipe()
        child = spawn.Process(target=_follower, args=(root, nodes, rows, there, slow_seconds))
        child.start()
        there.close()
        children.append((child, here))
    try:
        for _, pipe in children:
            assert pipe.poll(120) and pipe.recv() == "ready"
        yield children
    finally:
        for child, pipe in children:
            pipe.close()
            if child.is_alive():
                child.terminate()
                child.join(30)


def _run_while_the_leader_has_a_row(
    env: dict[str, Any], children: list[tuple[BaseProcess, Connection]], let_the_others_work: Callable[[list[str]], None]
) -> None:
    """Run with a leader that keeps the first row until the followers hold theirs."""
    original = ValueTransform.process
    own: list[int] = []

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if not own:
            own.append(row["id"])
            for _, pipe in children:
                pipe.send(ctx.run_id)
            let_the_others_work([pipe.recv() for _, pipe in children])
        if row["id"] != own[0]:
            with (Path(env["root"]) / "calls").open("a") as log:
                log.write(json.dumps([row["id"], _node(self)]) + "\n")
        return original(self, row, ctx)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ValueTransform, "process", process)
        _run(env, threading.Event())


def _wait_until(condition: Callable[[], bool], seconds: float = 60.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def _written(root: Path) -> list[int]:
    return sorted(json.loads(line)["id"] for line in (root / "out.jsonl").read_text().splitlines())


@pytest.mark.timing_sensitive
@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    ("followers", "slow_rows", "nodes", "stagger"),
    [(1, 1, 1, 0.0), (2, 2, 1, 4.0), (3, 2, 1, 4.0), (3, 3, 11, 6.5)],
    ids=["one-slow-row", "two-rows-overlap", "a-third-worker-is-free", "many-nodes-before-the-slow-one"],
)
def test_a_row_keeps_its_worker_for_as_long_as_its_transforms_state(
    tmp_path: Path, followers: int, slow_rows: int, nodes: int, stagger: float
) -> None:
    """Every slow row is called once and the run completes, however the calls overlap."""
    env = _pipeline(tmp_path, nodes, slow_rows + 1) | {"root": tmp_path}
    with _followers(tmp_path, nodes, slow_rows + 1, followers, _SLOW_SECONDS) as children, _limits(_SLOW_SECONDS, _STALL_SECONDS):

        def start_in_turn(_workers: list[str]) -> None:
            for index, (_, pipe) in enumerate(children):
                pipe.send("go")
                _wait_until(lambda index=index: len({row for row, _ in _calls(tmp_path)}) >= min(index + 1, slow_rows))
                if index + 1 < followers:
                    time.sleep(stagger)

        _run_while_the_leader_has_a_row(env, children, start_in_turn)
        for child, _ in children:
            child.join(60)
            assert child.exitcode == 0
    assert _status(env) == "completed"
    env["db"].close()
    calls = _calls(tmp_path)
    assert len(calls) == slow_rows * nodes
    assert set(calls.values()) == {1}
    assert _written(tmp_path) == list(range(1, slow_rows + 2))


@pytest.mark.timing_sensitive
@pytest.mark.timeout(120)
def test_a_killed_worker_loses_its_row_by_its_heartbeat_not_by_the_stated_call(tmp_path: Path) -> None:
    env = _pipeline(tmp_path, 1, 2) | {"root": tmp_path}
    killed_at = 0.0
    with _followers(tmp_path, 1, 2, 1, 600.0) as children, _limits(_REAL_LONG_CALL_SECONDS, 600.0):

        def kill_during_the_call(workers: list[str]) -> None:
            nonlocal killed_at
            [(child, pipe)] = children
            pipe.send("go")
            _wait_until(lambda: bool(_calls(tmp_path)))
            assert child.pid is not None
            os.kill(child.pid, signal.SIGKILL)
            child.join(30)
            # In place of the 160 seconds after which a silent worker counts as dead.
            expire_worker(env["db"].engine, workers[0], seconds_ago=10_000)
            killed_at = time.monotonic()

        _run_while_the_leader_has_a_row(env, children, kill_during_the_call)
    assert time.monotonic() - killed_at < 30
    assert _status(env) == "completed"
    env["db"].close()
    assert set(_calls(tmp_path).values()) == {2}
    assert _written(tmp_path) == [1, 2]


def _leader(root: Path) -> None:
    env = _pipeline(root, 1, 2)
    with _limits(_REAL_LONG_CALL_SECONDS, 600.0), _logged_calls(root, lambda *_: 600.0):
        _run(env, threading.Event())


@pytest.mark.timing_sensitive
@pytest.mark.timeout(120)
def test_a_successor_gets_the_row_of_a_leader_that_is_gone_by_its_heartbeat(tmp_path: Path) -> None:
    child = multiprocessing.get_context("spawn").Process(target=_leader, args=(tmp_path,))
    child.start()
    try:
        _wait_until(lambda: bool(_calls(tmp_path)))
        assert child.pid is not None
        os.kill(child.pid, signal.SIGKILL)
    finally:
        child.kill()
        child.join(30)
    env = _pipeline(tmp_path, 1, 2, SinkEffectExecutionPurpose.RESUME)
    items = token_work_items_table.c
    with env["db"].connection() as conn:
        [(run_id, owner)] = conn.execute(select(items.run_id, items.lease_owner).where(items.status == "leased")).tuples().all()
    # In place of the time after which a silent leader counts as dead.
    expire_leader_seat(env["db"], run_id)
    assert owner is not None
    expire_worker(env["db"].engine, owner, seconds_ago=10_000)
    started = time.monotonic()
    with _limits(_REAL_LONG_CALL_SECONDS, 600.0), _logged_calls(tmp_path, lambda *_: 0.0):
        assert _resume(env) is None
    assert time.monotonic() - started < 30
    assert _status(env) == "completed"
    env["db"].close()
    assert sorted(_calls(tmp_path).values()) == [1, 2]
    assert _written(tmp_path) == [1, 2]
