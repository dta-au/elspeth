"""The drain's loop guard ends a loop that does not advance, and never legal work, whatever its size.

The guard's interval is patched small, so a few items stand for more than
100,000. Processor, scheduler and database are the real ones.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from elspeth.contracts import TokenWorkItem
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import token_work_items_table
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.stop_reads import asked_by_a_write
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _SHAPES, _build, _mark, _ProcessFault, _record
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _resume, _run, _status

_LIMIT = "elspeth.engine.scheduler_drain.MAX_WORK_QUEUE_ITERATIONS"
_ITEMS = 12
_SMALL = 4
_FLAT = "one-row-expands-to-the-sink"
_FLAT_SETTINGS = (
    # The buffer releases its row at the end of the source, so a fault later leaves a run that can resume.
    _HEAD.partition("gates:")[0]
    + """transforms:
  - name: explode
    plugin: json_explode
    input: fork_input
    on_success: item_in
    on_error: discard
    options:
      array_field: items
      output_field: item
      schema: {{mode: observed}}
  - name: lift
    plugin: value_transform
    input: item_in
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: n, expression: "row['item'] * 10"}}]
"""
)
# Both arrivals and their merged token have the step of the coalesce itself.
_IDENTITY = "identity-branches-merge-and-continue"
_IDENTITY_SETTINGS = (
    _HEAD.rstrip("\n")
    + """
transforms:"""
    + _mark("tail", "merge", "out", "done")
    + """
coalesce:
  - name: merge
    branches: {{outer_a: outer_a, outer_b: outer_b}}
    policy: require_all
    merge: nested
"""
)
_ONE_WIDE_ROW = [{"id": 1, "items": list(range(_ITEMS))}]


@pytest.fixture(autouse=True)
def _own_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(_SHAPES, _IDENTITY, (_IDENTITY_SETTINGS, lambda _transform, _row: False))
    monkeypatch.setitem(_SHAPES, _FLAT, (_FLAT_SETTINGS, lambda _transform, _row: False))


def _count(env: dict[str, Any], status: TokenWorkStatus) -> int:
    with env["db"].connection() as conn:
        return int(
            conn.execute(
                select(func.count()).select_from(token_work_items_table).where(token_work_items_table.c.status == status.value)
            ).scalar_one()
        )


class _DieWhenWaiting(threading.Event):
    """A stop signal that is never set. Its read raises once enough items wait in one status."""

    def __init__(self, env: dict[str, Any], status: TokenWorkStatus, at_least: int) -> None:
        super().__init__()
        self._waiting: Callable[[], bool] = lambda: _count(env, status) >= at_least

    def is_set(self) -> bool:
        if asked_by_a_write():
            return super().is_set()
        if self._waiting():
            raise _ProcessFault("fault with work waiting")
        return super().is_set()


def _die_with_work_waiting(root: Path, status: TokenWorkStatus, *, database_url: str | None = None) -> None:
    env = _build(root, _FLAT, docs=_ONE_WIDE_ROW, database_url=database_url)
    try:
        with pytest.raises(_ProcessFault):
            _run(env, _DieWhenWaiting(env, status, _ITEMS))
        assert _count(env, status) == _ITEMS
    finally:
        env["db"].close()


def _output_lines(root: Path) -> list[str]:
    return sorted((root / "out.jsonl").read_text().splitlines())


@pytest.mark.parametrize("shape", [*sorted(_SHAPES), _FLAT, _IDENTITY])
def test_every_step_of_a_legal_run_is_progress(shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the interval at one, the guard checks each step of forks, expansions, holds, merges and releases.

    A drain claims what a barrier released in the same step, so the release is
    also measured by itself: another worker, or a second group, can leave it waiting.
    """
    complete = TokenSchedulerRepository.complete_barrier

    def measured_complete(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        run_id = kwargs["coordination_token"].run_id
        before = self.reads.remaining_work(run_id=run_id, caller_owner="")
        completed = complete(self, **kwargs)
        assert self.reads.remaining_work(run_id=run_id, caller_owner="").advanced_since(before)
        return completed

    monkeypatch.setattr(TokenSchedulerRepository, "complete_barrier", measured_complete)
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    records = []
    for name, limit in (("control", 100_000), ("checked", 1)):
        monkeypatch.setattr(_LIMIT, limit)
        env = _build(tmp_path / name, shape)
        try:
            _run(env, threading.Event())
            records.append(_record(env, tmp_path / name, shape))
        finally:
            env["db"].close()
    assert records[0] == records[1]


def test_one_row_may_expand_past_the_guard_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_LIMIT, _SMALL)
    env = _build(tmp_path, _FLAT, docs=_ONE_WIDE_ROW)
    try:
        _run(env, threading.Event())
        assert _status(env) == RunStatus.COMPLETED
    finally:
        env["db"].close()
    assert len(_output_lines(tmp_path)) == _ITEMS


def _resume_with_more_work_than_the_interval(
    root: Path, status: TokenWorkStatus, monkeypatch: pytest.MonkeyPatch, *, database_url: str | None = None
) -> None:
    _die_with_work_waiting(root, status, database_url=database_url)
    monkeypatch.setattr(_LIMIT, _SMALL)
    fresh = _build(root, _FLAT, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        assert _resume(fresh) is None
        assert _status(fresh) == RunStatus.COMPLETED
    finally:
        fresh["db"].close()
    lines = _output_lines(root)
    assert len(lines) == len(set(lines)) == _ITEMS


_WAITING = pytest.mark.parametrize("status", [TokenWorkStatus.READY, TokenWorkStatus.PENDING_SINK], ids=["ready", "pending-sink"])


@_WAITING
def test_resume_may_find_more_work_than_the_guard_interval(
    status: TokenWorkStatus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resume_with_more_work_than_the_interval(tmp_path, status, monkeypatch)


@pytest.mark.testcontainer
@_WAITING
def test_postgres_resume_may_find_more_work_than_the_guard_interval(
    status: TokenWorkStatus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _resume_with_more_work_than_the_interval(tmp_path, status, monkeypatch, database_url=url)


def test_pending_sinks_that_keep_reappearing_end_the_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _die_with_work_waiting(tmp_path, TokenWorkStatus.PENDING_SINK)
    monkeypatch.setattr(_LIMIT, _SMALL)
    fresh = _build(tmp_path, _FLAT, purpose=SinkEffectExecutionPurpose.RESUME)
    items = token_work_items_table
    claim = TokenSchedulerRepository.claim_pending_sink
    claims = 0

    def claim_and_put_back(self: TokenSchedulerRepository, **kwargs: Any) -> TokenWorkItem | None:
        nonlocal claims
        claims += 1
        if claims > 10 * _ITEMS:
            pytest.fail("the guard did not end a pending-sink recovery that never advances")
        claimed = claim(self, **kwargs)
        assert claimed is not None
        with fresh["db"].engine.begin() as conn:
            conn.execute(
                update(items)
                .where(items.c.work_item_id == claimed.work_item_id)
                .values(status=TokenWorkStatus.PENDING_SINK.value, lease_owner=None, lease_expires_at=None)
            )
        return claimed

    monkeypatch.setattr(TokenSchedulerRepository, "claim_pending_sink", claim_and_put_back)
    try:
        with pytest.raises(RuntimeError, match=r"Pending-sink recovery exceeded 4 iterations"):
            _resume(fresh)
    finally:
        fresh["db"].close()
    assert claims == _SMALL
