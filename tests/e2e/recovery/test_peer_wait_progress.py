"""The leader's wait for its peers at end of input, with a run and a join in two processes."""

from __future__ import annotations

import json
import multiprocessing
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.schema import token_work_items_table
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery.test_follower_eof_convergence import join_as_follower
from tests.fixtures.landscape import expire_lease, expire_worker
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _SHAPES, _TWO_DOCS, _build, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status

_STAGES = 3
_BUDGET_SECONDS = 4.0
_HOLD_SECONDS = 2.5


def _buffer(name: str, source: str, target: str) -> str:
    return f"""
  - name: {name}
    plugin: test_passthrough_identity_batch
    input: {source}
    on_success: {target}
    on_error: discard
    trigger: {{{{count: 100}}}}
    output_mode: passthrough
    options:
      schema: {{{{mode: observed}}}}"""


# Each buffer releases its two rows at end of input only, after the one before
# it, so the end of input needs one wait for the peer in every stage.
_SERIAL_STAGES = (
    _HEAD.partition("gates:")[0].replace("on_success: fork_input", "on_success: released_0")
    + "".join(_buffer(f"buffer_{stage}", f"marked_{stage - 1}", f"released_{stage}") for stage in range(1, _STAGES)).lstrip("\n")
    + "\ntransforms:"
    + "".join(_mark(f"mark_{stage}", f"released_{stage}", f"marked_{stage}", "b") for stage in range(_STAGES - 1))
    + _mark(f"mark_{_STAGES - 1}", f"released_{_STAGES - 1}", "out", "b")
)


# The same transforms in one chain, so that one claim passes all of them.
_CHAIN = (
    _HEAD.partition("gates:")[0].replace("on_success: fork_input", "on_success: released")
    + "transforms:"
    + "".join(
        _mark(
            f"mark_{stage}", "released" if stage == 0 else f"marked_{stage - 1}", "out" if stage == _STAGES - 1 else f"marked_{stage}", "b"
        )
        for stage in range(_STAGES)
    )
)


def _pipeline(root: Path, shape: str, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(_SHAPES, "peer-wait", (shape, lambda *_: False))
        return _build(root, "peer-wait", docs=_TWO_DOCS, purpose=purpose)


def _follower(root: Path, shape: str, pipe: Connection, hold_seconds: float) -> None:
    """Take one row at a time and work on it for this long in every node."""
    env = _pipeline(root, shape)
    pipe.send("ready")
    assert pipe.poll(60)
    processor, ctx = join_as_follower(env, pipe.recv(), item_heartbeat_seconds=1)
    assert ctx.member_token is not None
    worker_id = ctx.member_token.worker_id
    original = ValueTransform.process
    items = token_work_items_table.c
    renewed_inside_a_node: list[bool] = []

    def lease_deadline() -> datetime:
        with env["db"].connection() as conn:
            deadline = conn.execute(
                select(items.lease_expires_at).where(items.status == "leased", items.lease_owner == worker_id)
            ).scalar_one()
        assert deadline is not None
        return deadline

    def slowly(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        before = lease_deadline()
        pipe.send("claimed")
        time.sleep(hold_seconds)
        renewed_inside_a_node.append(lease_deadline() != before)
        return original(self, row, ctx)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ValueTransform, "process", slowly)
        # Beat several times inside each node.
        patch.setattr(processor, "_heartbeat_seconds", 0.5)
        processor.run(ctx)
    env["db"].close()
    assert renewed_inside_a_node == [False] * _STAGES


@contextmanager
def _run_with_peer(
    root: Path, shape: str, monkeypatch: pytest.MonkeyPatch, hold_seconds: float
) -> Iterator[tuple[dict[str, Any], BaseProcess, list[str]]]:
    """A run whose leader works on its row of a stage only when the peer has the other one."""
    env = _pipeline(root, shape)
    spawn = multiprocessing.get_context("spawn")
    leader, follower = spawn.Pipe()
    child = spawn.Process(target=_follower, args=(root, shape, follower, hold_seconds))
    original = ValueTransform.process
    claims: list[str] = []

    def after_the_peer_claimed(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if not claims:
            leader.send(ctx.run_id)
        if not claims or shape == _SERIAL_STAGES:
            assert leader.poll(60)
            claims.append(leader.recv())
        return original(self, row, ctx)

    with monkeypatch.context() as patch:
        patch.setattr(ValueTransform, "process", after_the_peer_claimed)
        patch.setattr(RowProcessor, "peer_lease_wait_budget_seconds", lambda self: _BUDGET_SECONDS)
        child.start()
        follower.close()
        try:
            assert leader.poll(60) and leader.recv() == "ready"
            yield env, child, claims
        finally:
            leader.close()
            if child.is_alive():
                child.terminate()
                child.join(30)
            env["db"].close()


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(("shape", "waits"), [(_SERIAL_STAGES, _STAGES), (_CHAIN, 1)], ids=["a row in each stage", "one row in all nodes"])
def test_a_peer_that_advances_never_exhausts_the_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, waits: int) -> None:
    """The peer's work in one node stays under the budget; all of its work together does not."""
    assert _HOLD_SECONDS < _BUDGET_SECONDS < _HOLD_SECONDS * _STAGES
    with _run_with_peer(tmp_path, shape, monkeypatch, _HOLD_SECONDS) as (env, child, claims):
        _run(env, threading.Event())
        child.join(30)
        assert child.exitcode == 0
        assert claims == ["claimed"] * waits
        assert _status(env) == "completed"


@pytest.mark.timing_sensitive
def test_a_peer_that_hangs_ends_the_wait_and_the_run_can_be_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _run_with_peer(tmp_path, _SERIAL_STAGES, monkeypatch, 600.0) as (env, child, claims):
        with pytest.raises(OrchestrationInvariantError, match="in 4 seconds no worker finished a node or an item"):
            _run(env, threading.Event())
        assert claims == ["claimed"]
        assert _status(env) == "failed"
        child.terminate()
        child.join(30)
        items = token_work_items_table.c
        with env["db"].connection() as conn:
            [(item, owner)] = conn.execute(select(items.work_item_id, items.lease_owner).where(items.status == "leased")).all()
        # The dead worker's lease and heartbeat run out.
        expire_worker(env["db"].engine, owner, seconds_ago=10_000)
        expire_lease(env["db"].engine, item, seconds_ago=10_000)

    resumed = _pipeline(tmp_path, _SERIAL_STAGES, SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(resumed) is None
        assert _status(resumed) == "completed"
        assert sorted(json.loads(line)["id"] for line in (tmp_path / "out.jsonl").read_text().splitlines()) == [1, 2]
    finally:
        resumed["db"].close()
