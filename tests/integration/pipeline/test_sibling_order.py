"""Order of split rows across a count boundary, including a restarted worker."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from random import Random

import pytest
from sqlalchemy import select

from elspeth.contracts.scheduler import SchedulerEventType
from elspeth.core.landscape.schema import aggregation_result_members_table, scheduler_events_table, token_parents_table
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline


def _split(root: Path, items: list[int], *, database_url: str | None = None) -> PayloadPipeline:
    pipeline = PayloadPipeline.create(root, database_url=database_url)
    pipeline.source_rows({"items": items})
    pipeline.transform("split", "json_explode", source="rows", on_success="children", array_field="items", output_field="item")
    return pipeline


def _claims(pipeline: PayloadPipeline) -> list[int]:
    event, parent = scheduler_events_table.c, token_parents_table.c
    with closing(pipeline.database()) as db, db.read_only_connection() as conn:
        return list(
            conn.scalars(
                select(parent.ordinal)
                .join(scheduler_events_table, event.token_id == parent.token_id)
                .where(event.event_type == SchedulerEventType.CLAIM_READY.value)
                .order_by(event.seq)
            )
        )


def _batch_members(pipeline: PayloadPipeline) -> list[list[int]]:
    member, parent = aggregation_result_members_table.c, token_parents_table.c
    query = (
        select(member.batch_id, parent.ordinal)
        .join(token_parents_table, member.token_id == parent.token_id)
        .order_by(member.batch_id, member.ordinal)
    )
    batches: dict[str, list[int]] = {}
    with closing(pipeline.database()) as db, db.read_only_connection() as conn:
        for batch, child in conn.execute(query):
            batches.setdefault(batch, []).append(child)
    # Compare the groups independently of opaque batch IDs. Keep each group's recorded order.
    return sorted(batches.values())


def test_generated_splits_keep_count_batches_across_runs(tmp_path: Path) -> None:
    rng = Random(325)
    for width in range(3, 11):
        items = rng.sample(range(1, 1000), width)
        count = rng.randrange(2, width)
        positions = list(range(width))
        windows = [positions[start : start + count] for start in range(0, width, count)]
        expected = [sum(items[index] for index in window) for window in windows]
        results = []
        for run in range(2):
            pipeline = _split(tmp_path / str(width) / str(run), items)
            pipeline.config["aggregations"] = [
                {
                    "name": "statistics",
                    "plugin": "batch_stats",
                    "input": "children",
                    "on_success": "out",
                    "on_error": "discard",
                    "trigger": {"count": count},
                    "output_mode": "transform",
                    "options": {**OBSERVED, "value_field": "item"},
                }
            ]
            result = pipeline.run()
            assert result.exit_code == 0, (result.output, result.exception)
            results.append((_claims(pipeline), _batch_members(pipeline), [row["sum"] for row in pipeline.rows()]))
        assert results == [(positions, windows, expected)] * 2


def exercise_sibling_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, database_url: str | None = None) -> None:
    items = [90, 30, 10, 60, 40]
    pipeline = _split(tmp_path, items, database_url=database_url)
    pipeline.transform(
        "calc", "value_transform", source="children", on_success="out", operations=[{"target": "val", "expression": "row['item'] + 0"}]
    )
    result = pipeline.resume(pipeline.crash_in(monkeypatch, ValueTransform, on_call=2))
    assert result.exit_code == 0, (result.output, result.exception)
    assert _claims(pipeline) == [0, 1, 1, 2, 3, 4]
    assert [row["val"] for row in pipeline.rows()] == items


def test_resume_reclaims_the_interrupted_sibling_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exercise_sibling_resume(tmp_path, monkeypatch)
