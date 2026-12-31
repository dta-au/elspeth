"""A joined process reads row references exactly as the leader does.

The leader publishes the rows, so the follower holds no receipt for the
payloads that they name. ``elspeth run`` and ``elspeth join`` are both the real
commands, in two processes on one audit database.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import RowResult
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape.schema import run_workers_table, scheduler_events_table, token_work_items_table
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from tests.helpers.cli_joiner import start_cli_joiner
from tests.integration.pipeline.payload_reference_harness import PayloadPipeline

_LATE = b"registered later\n"


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("registered_later", [False, True])
def test_follower_gives_each_row_the_result_that_the_leader_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_later: bool
) -> None:
    def build(root: Path) -> PayloadPipeline:
        pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
        pipeline.config["landscape"]["url"] = f"sqlite:///{root / 'audit.db'}"
        pipeline.config["concurrency"] = {"max_workers": 2}
        pipeline.source_rows({"refs": [pipeline.register(b"usable text\n"), absent, "n/a"]})
        pipeline.transform("explode", "json_explode", source="rows", on_success="items", array_field="refs", output_field="blob_ref")
        pipeline.transform("expand", "blob_text_expand", source="items", on_success="out", on_error="failed", include_index=False)
        return pipeline

    # The reference of bytes that nobody has stored in the pipeline's own payload folder.
    absent = PayloadPipeline.create(tmp_path / "elsewhere").register(_LATE)
    alone = build(tmp_path / "alone")
    assert alone.run().exit_code == 1

    joined = build(tmp_path / "joined")
    child: subprocess.Popen[bytes] | None = None
    offered: set[str] = set()
    intake = RowProcessor._run_barrier_intake_pass
    items, events, workers = token_work_items_table.c, scheduler_events_table.c, run_workers_table.c

    def leave_rows_to_the_follower(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal child
        with db.read_only_connection() as conn:
            ready = set(conn.scalars(select(items.work_item_id).where(items.run_id == ctx.run_id, items.status == "ready")))
        if child is None and len(ready) == 3:
            offered.update(ready)
            if registered_later:
                assert joined.register(_LATE) == absent
            child = start_cli_joiner(joined.root, ctx.run_id)
            deadline = time.monotonic() + 60
            while True:
                with db.read_only_connection() as conn:
                    left = conn.scalars(
                        select(items.work_item_id).where(items.work_item_id.in_(offered), items.status.in_(("ready", "leased")))
                    ).all()
                if not left:
                    break
                assert child.poll() is None and time.monotonic() < deadline, (left, (joined.root / "join.log").read_text())
                time.sleep(0.02)
        return intake(processor, ctx)

    db = joined.database()
    monkeypatch.setattr(RowProcessor, "_run_barrier_intake_pass", leave_rows_to_the_follower)
    try:
        result = joined.run()
        assert child is not None, (result.output, result.exception)
        assert (child.wait(30), result.exit_code) == (0, 1), (result.output, (joined.root / "join.log").read_text())
        with db.read_only_connection() as conn:
            claims = conn.execute(
                select(events.work_item_id, workers.role)
                .join_from(scheduler_events_table, run_workers_table, events.to_lease_owner == workers.worker_id)
                .where(events.event_type == "claim_ready", events.work_item_id.in_(offered))
            ).all()
        assert sorted(claims) == sorted((item, "follower") for item in offered)
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(30)
        db.close()

    assert joined.status() == alone.status() == "completed_with_failures"
    assert [row["line"] for row in joined.rows()] == [row["line"] for row in alone.rows()] == ["usable text"]
    assert sorted(row["blob_ref"] for row in joined.rows("failed")) == sorted([absent, "n/a"])
    assert sorted(error["reason"] for error in joined.errors()) == sorted(error["reason"] for error in alone.errors())
    assert joined.outcomes() == alone.outcomes()
