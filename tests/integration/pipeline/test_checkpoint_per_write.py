"""One output write makes at most one checkpoint, and a run that ends beside it resumes to the same rows.

A checkpoint after every row cost one synced commit per row. Its content does
not change between two rows of one write, and which rows are finished is in the
recorded write, not in the checkpoint. The PostgreSQL twin is
``tests/testcontainer/core/test_checkpoint_per_write_postgres.py``; the kill of
a real process is ``tests/e2e/recovery/test_checkpoint_process_death.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, event, select

from elspeth.contracts import CheckpointDraft
from elspeth.contracts.barrier_scalars import AggregationNodeScalars, BarrierScalars
from elspeth.contracts.enums import RunStatus
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import checkpoints_table
from elspeth.engine.processor import RowProcessor
from tests.integration.pipeline import test_barrier_hold_payload as shared

# More rows than one block of work items that the same callback closes (64).
_ROWS = 70

_ONE_OUTPUT = """
transforms:
  - name: times_ten
    plugin: value_transform
    input: buffered
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: n
          expression: "row['v'] * 10"
"""

_TWO_OUTPUTS = """
  other:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}.other
      format: jsonl
      schema: {{mode: observed}}
gates:
  - name: split
    input: buffered
    condition: "row['v'] < 3"
    on_error: discard
    routes: {{"true": other, "false": out}}
"""


class _Ended(RuntimeError):
    """The run ends here, as with any error of the checkpoint store."""


def _docs(count: int) -> list[dict[str, Any]]:
    return [{"id": index, "v": index} for index in range(count)]


def _record_drafts(monkeypatch: pytest.MonkeyPatch) -> list[CheckpointDraft]:
    drafts: list[CheckpointDraft] = []
    create = CheckpointManager.create_checkpoint

    def recording(self: CheckpointManager, *, draft: CheckpointDraft, coordination_token: Any) -> Any:
        drafts.append(draft)
        return create(self, draft=draft, coordination_token=coordination_token)

    monkeypatch.setattr(CheckpointManager, "create_checkpoint", recording)
    return drafts


def _ids(path: Path) -> list[int]:
    return sorted(json.loads(line)["id"] for line in path.read_text().splitlines())


def _stored_sequences(db: LandscapeDB) -> list[int]:
    with db.connection() as conn:
        return sorted(conn.execute(select(checkpoints_table.c.sequence_number)).scalars())


def end_beside_the_checkpoint(monkeypatch: pytest.MonkeyPatch, db: LandscapeDB, where: str) -> None:
    """End the run before, inside or after the transaction of the first checkpoint of an output write."""
    create = CheckpointManager.create_checkpoint

    def ending(self: CheckpointManager, *, draft: CheckpointDraft, coordination_token: Any) -> Any:
        if draft.sequence_number == 0:
            return create(self, draft=draft, coordination_token=coordination_token)
        if where == "before":
            raise _Ended(where)
        if where == "inside":

            def after_the_insert(conn: Connection, cursor: Any, statement: str, *rest: Any) -> None:
                if statement.startswith("INSERT INTO checkpoints"):
                    raise _Ended(where)

            event.listen(db.engine, "after_cursor_execute", after_the_insert)
            try:
                return create(self, draft=draft, coordination_token=coordination_token)
            finally:
                event.remove(db.engine, "after_cursor_execute", after_the_insert)
        create(self, draft=draft, coordination_token=coordination_token)
        raise _Ended(where)

    monkeypatch.setattr(CheckpointManager, "create_checkpoint", ending)


def check_a_run_that_ended_beside_its_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: LandscapeDB, where: str) -> None:
    env = shared.build_pipeline(tmp_path, _ONE_OUTPUT, _docs(_ROWS), db=db)
    with monkeypatch.context() as patched:
        end_beside_the_checkpoint(patched, db, where)
        with pytest.raises(Exception, match=where):
            shared.run_pipeline(env)
    # The write itself was durable before its checkpoint was due.
    assert _ids(env["output_path"]) == list(range(_ROWS))
    assert _stored_sequences(db) == ([0, 1] if where == "after" else [0])

    resumed = shared.resume_pipeline(env)

    assert resumed.status is RunStatus.COMPLETED
    assert _ids(env["output_path"]) == list(range(_ROWS))
    assert sum(count for _outcome, _path, count in shared.terminal_counts(db)) == _ROWS


def check_two_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: LandscapeDB) -> None:
    drafts = _record_drafts(monkeypatch)
    env = shared.build_pipeline(tmp_path, _TWO_OUTPUTS, _docs(8), db=db)

    assert shared.run_pipeline(env).status is RunStatus.COMPLETED

    other = env["output_path"].with_name(env["output_path"].name + ".other")
    assert (_ids(other), _ids(env["output_path"])) == ([0, 1, 2], [3, 4, 5, 6, 7])
    # Each output has its own write and its own checkpoint. The numbers go on counting the rows.
    start, first, second = [draft.sequence_number for draft in drafts]
    assert (start, first) == (0, 1)
    assert second - first in (3, 5)


@pytest.mark.parametrize("where", ["before", "inside", "after"])
def test_a_run_that_ended_beside_its_checkpoint_resumes_to_every_row_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        check_a_run_that_ended_beside_its_checkpoint(tmp_path, monkeypatch, db, where)
    finally:
        db.close()


def test_two_outputs_have_one_checkpoint_each(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        check_two_outputs(tmp_path, monkeypatch, db)
    finally:
        db.close()


def test_the_trigger_times_of_an_open_batch_are_stored_at_the_first_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run ends right after the first row's checkpoint, long before the last row of the write."""
    fired = BarrierScalars(
        aggregation={"summarise": AggregationNodeScalars(count_fire_offset=None, condition_fire_offset=12.5)}, coalesce={}
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        env = shared.build_pipeline(tmp_path, _ONE_OUTPUT, _docs(5), db=db)
        monkeypatch.setattr(RowProcessor, "get_barrier_scalars", lambda self: fired)
        end_beside_the_checkpoint(monkeypatch, db, "after")
        with pytest.raises(Exception, match="after"):
            shared.run_pipeline(env)

        with db.connection() as conn:
            newest = conn.execute(
                select(checkpoints_table.c.sequence_number, checkpoints_table.c.barrier_scalars_json)
                .order_by(checkpoints_table.c.sequence_number.desc())
                .limit(1)
            ).one()
        assert newest.sequence_number == 1
        assert "12.5" in newest.barrier_scalars_json
    finally:
        db.close()
