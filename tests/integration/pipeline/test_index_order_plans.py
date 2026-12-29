"""The statements of a run keep their narrow key whatever order the indexes were created in."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import Determinism
from elspeth.core.landscape import LandscapeDB, step_verification
from elspeth.core.landscape._database_ops import ReadOnlyDatabaseOps
from elspeth.core.landscape.schema import metadata
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.plugins import CallRecordingTransform
from tests.helpers.index_order_plans import LostKey, Statement, lost_keys, recorded_statements
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline, install_transform
from tests.integration.pipeline.test_verify_branch_results import check_branch_results

_ROWS = 6
_FAILED_ROW = 3


def test_verify_expansion_uses_child_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    with LandscapeDB.in_memory() as db:
        with recorded_statements() as statements:
            check_branch_results(db, monkeypatch)
        (query,) = [item for item in statements.values() if item.sql.startswith("WITH RECURSIVE token_paths")]
        with db.engine.connect() as conn:
            plan = [step[3] for step in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query.sql, query.parameters)]
        assert any("SEARCH tokens" in step and "token_id=?" in step for step in plan), plan
        assert not any("SEARCH tokens" in step and "row_id=?" in step for step in plan), plan
        assert not (lost := lost_keys(metadata, [query])), _described(lost)
        # After a payload page interrupts the stream, both the recursive
        # roots and the state search must start within the new window.
        runs = ("original", "same")
        with recorded_statements() as statements, ReadOnlyDatabaseOps(db).read_snapshot() as snapshot:
            bounds = step_verification._window(snapshot, runs, 0)
            assert bounds is not None
            assert snapshot.select_all(step_verification._results(snapshot, runs, bounds[0]))
        (windowed,) = [item for item in statements.values() if item.sql.startswith("WITH RECURSIVE")]
        with db.engine.connect() as conn:
            plan = [step[3] for step in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + windowed.sql, windowed.parameters)]
        for table, key in (("rows", "ingest_sequence>"), ("node_states", "token_id=?"), ("coalesce_effect_members", "effect_id=?")):
            assert any(step.startswith(f"SEARCH {table} ") and key in step for step in plan), plan
        assert not (lost := lost_keys(metadata, [windowed])), _described(lost)


class CallOrFail(CallRecordingTransform):
    """Record one external call for each row, and refuse one row."""

    name = "call_or_fail"
    determinism = Determinism.NON_DETERMINISTIC
    plugin_version = "1.0.0"

    def __init__(self, config: dict[str, Any]) -> None:
        BaseTransform.__init__(self, {"schema": config["schema"]})

    def process(self, row: Any, ctx: Any) -> TransformResult:
        result = super().process(row, ctx)
        if row["value"] == _FAILED_ROW:
            return TransformResult.error({"reason": "simulated_failure", "error": "refused"}, retryable=False)
        return result


def _rows(root: Path) -> PayloadPipeline:
    """Calls, an error sink, a discard and a gate."""
    pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
    pipeline.source_rows(*({"value": value} for value in range(_ROWS)))
    pipeline.transform("first", "call_or_fail", source="rows", on_success="called", on_error="failed")
    pipeline.config["gates"] = [
        {
            "name": "split",
            "input": "called",
            "condition": "row['value'] % 2 == 0",
            "on_error": "discard",
            "routes": {"true": "even", "false": "out"},
        }
    ]
    pipeline.transform("second", "call_or_fail", source="even", on_success="out")
    return pipeline


def _groups(root: Path) -> PayloadPipeline:
    """An expansion with a lost member, its collector, a fork and its coalesce."""
    pipeline = PayloadPipeline.create(root)
    pipeline.source_rows(*({"value": value, "items": [1, 2]} for value in range(_ROWS)))
    pipeline.transform("explode", "json_explode", source="rows", on_success="items", array_field="items", output_field="item")
    pipeline.transform("call", "call_or_fail", source="items", on_success="called")
    pipeline.config["collectors"] = [
        {
            "name": "gather",
            "plugin": "batch_replicate",
            "input": "called",
            "on_success": "gathered",
            "options": {**OBSERVED, "include_copy_index": False},
        }
    ]
    pipeline.config["scopes"] = [{"name": "group", "opener": "explode", "closer": "gather", "policy": "best_effort"}]
    pipeline.config["gates"] = [
        {
            "name": "spread",
            "input": "gathered",
            "condition": "True",
            "on_error": "discard",
            "routes": {"true": "fork", "false": "out"},
            "fork_to": ["left", "right"],
        }
    ]
    pipeline.config["coalesce"] = [
        {"name": "merge", "branches": ["left", "right"], "policy": "require_all", "merge": "nested", "on_success": "out"}
    ]
    return pipeline


def _batches(root: Path) -> PayloadPipeline:
    pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
    pipeline.source_rows(*({"value": value} for value in range(_ROWS)))
    pipeline.transform("call", "call_or_fail", source="rows", on_success="called", on_error="failed")
    pipeline.config["aggregations"] = [
        {
            "name": "statistics",
            "plugin": "batch_stats",
            "input": "called",
            "on_success": "out",
            "on_error": "discard",
            "trigger": {"count": 2},
            "output_mode": "transform",
            "options": {**OBSERVED, "value_field": "value"},
        }
    ]
    return pipeline


def _described(lost: list[LostKey]) -> str:
    return "\n\n".join(f"{key.site}\n{key.sql}\n  narrow {key.narrow}\n  wide   {key.wide}\n  order  {key.order}" for key in lost)


@pytest.mark.parametrize("build", [_rows, _groups, _batches], ids=["rows", "groups", "batches"])
def test_a_run_and_its_resume_look_up_rows_by_the_narrow_key_in_every_index_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    install_transform(monkeypatch, CallOrFail)
    with recorded_statements() as statements:
        pipeline = build(tmp_path)
        run_id = pipeline.crash_in(monkeypatch, CallOrFail, on_call=_ROWS - 1)
        result = pipeline.resume(run_id)
        assert pipeline.status() == "completed_with_failures", (result.output, result.exception)

    assert len(statements) > 200, "the run was not recorded"
    lost = lost_keys(metadata, statements.values())
    assert not lost, _described(lost)


@pytest.mark.parametrize(
    ("sql", "parameters", "found"),
    [
        ("SELECT state_id FROM node_states WHERE token_id = ? AND run_id = ?", ("token", "run"), True),
        ("SELECT state_id FROM node_states WHERE token_id = ? AND (run_id = ?) IS 1", ("token", "run"), False),
        ("SELECT node_id FROM token_work_items WHERE run_id = ? AND work_item_id IN (?)", ("run", "item"), True),
        ("SELECT node_id FROM token_work_items WHERE run_id = ?", ("run",), False),
    ],
    ids=["tie", "tie-steered", "long-list", "whole-run-in-every-order"],
)
def test_the_check_reports_a_statement_that_can_lose_its_key(sql: str, parameters: tuple[str, ...], found: bool) -> None:
    assert [key.sql for key in lost_keys(metadata, [Statement(sql, parameters, "here")])] == [sql] * found
