"""One mixed CLI run has the same completion report on both databases."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_a_row_that_does_not_fit_its_output import _OBSERVED, _run, _settings
from tests.integration.cli.test_a_row_that_failed_at_a_step_stays_failed import _event

from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.completion_failures import read_completion_failures
from elspeth.core.landscape.schema import node_states_table, rows_table, tokens_table, transform_errors_table

pytestmark = pytest.mark.testcontainer


def _mixed_run(root: Path, postgres: str | None = None) -> tuple[Counter[str], list[tuple[int, str]]]:
    rows: list[dict[str, object]] = [
        {"id": i, "n": None if i == 1 else "wrong" if i == 2 else i, "score": None if i in (1, 7, 8) else 2, "copies": 0 if i == 5 else 1}
        for i in range(1, 9)
    ]
    settings = _settings(root, rows, {"mode": "flexible", "fields": ["n: int?"]})
    config = yaml.safe_load(settings.read_text())
    if postgres is not None:
        config["landscape"] = {"url": postgres, "backend": "postgresql"}
    config["sources"]["rows"]["on_success"] = "scores"
    config["transforms"] = [
        {
            "name": "convert",
            "plugin": "type_coerce",
            "input": "scores",
            "on_success": "checked",
            "on_error": "discard",
            "options": {"schema": _OBSERVED, "conversions": [{"field": "score", "to": "int"}]},
        }
    ]
    config["gates"] = [
        {
            "name": "split",
            "input": "checked",
            "condition": "row['id'] % (row['id'] - 3) >= 0 and row['id'] >= 4",
            "routes": {"true": "copies_in", "false": "out"},
            "on_error": "discard",
        }
    ]
    config["aggregations"] = [
        {
            "name": "rep",
            "plugin": "batch_replicate",
            "input": "copies_in",
            "on_success": "out",
            "on_error": "discard",
            "trigger": {"count": 3},
            "output_mode": "transform",
            "options": {"schema": _OBSERVED, "copies_field": "copies"},
        }
    ]
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    result = _run(settings, "--format", "json")
    assert result.exit_code == 1, result.output
    event = _event(result, "execution_result")
    assert event["rows_failed"] == event["rows_not_completed_total"] == 6
    run_id = event["run_id"]
    with LandscapeDB.from_url(config["landscape"]["url"], create_tables=False) as db:
        with db.read_only_connection() as conn:
            original = read_completion_failures(conn, run_id)
        assert original.error is None and original.total == 6
        expected_nodes = {
            "type_mismatch": "transform_convert_",
            "output_type_mismatch": "sink_out_",
            "gate_evaluation_failed": "config_gate_split_",
            "step_omitted_row": "aggregation_rep_",
        }
        assert len(original.counts) == len(expected_nodes)
        for node, reason in original.counts:
            assert node.startswith(expected_nodes[reason])
        assert [(r.source_row_index, r.reason) for r in original.rows] == [
            (0, "type_mismatch"),
            (1, "output_type_mismatch"),
            (2, "gate_evaluation_failed"),
            (4, "step_omitted_row"),
            (6, "type_mismatch"),
        ]
        # Exercise the sample and a verdict beyond it, alongside an ordinary verdict of the same kind.
        errors, states = transform_errors_table.c, node_states_table.c
        with db.write_connection() as conn:
            verdicts = conn.execute(
                select(errors.error_id, errors.error_details_json)
                .join(tokens_table, tokens_table.c.token_id == errors.token_id)
                .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
                .where(errors.run_id == run_id, rows_table.c.source_row_index.in_((0, 7)))
                .order_by(rows_table.c.source_row_index)
            ).all()
            assert len(verdicts) == 2
            for error_id, text in verdicts:
                details = json.loads(text)
                details["error"] = "before\0after"
                conn.execute(
                    update(transform_errors_table).where(errors.error_id == error_id).values(error_details_json=json.dumps(details))
                )
            state_id, output_text = conn.execute(
                select(states.state_id, states.error_json).where(
                    states.run_id == run_id, states.node_id.startswith("sink_out_"), states.status == "failed"
                )
            ).one()
            error = json.loads(output_text)
            error["exception"] = "before\0after"
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=json.dumps(error)))
        with db.read_only_connection() as conn:
            assert read_completion_failures(conn, run_id) == original
        with db.write_connection() as conn:
            duplicate = '{"type":"SinkDiscard",' + output_text[1:]
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=duplicate))
        with db.read_only_connection() as conn:
            damaged = read_completion_failures(conn, run_id)
        assert damaged.error is not None and damaged.error.message == "Invalid output failure details in the audit record."
        with db.write_connection() as conn:
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=output_text))
            conn.execute(
                update(transform_errors_table).where(errors.error_id == verdicts[-1].error_id).values(error_details_json='{"reason":')
            )
        with db.read_only_connection() as conn:
            damaged = read_completion_failures(conn, run_id)
        assert damaged.error is not None and damaged.error.message == "Invalid transform failure details in the audit record."
        assert damaged.total == 6 and not damaged.rows and not damaged.counts
    counts: Counter[str] = Counter()
    for (_, reason), count in original.counts.items():
        counts[reason] += count
    return counts, [(r.source_row_index, r.reason) for r in original.rows]


def test_mixed_completion_report_matches_sqlite(tmp_path: Path) -> None:
    expected = _mixed_run(tmp_path / "sqlite")
    with postgres_test_target(driver="psycopg") as url:
        assert _mixed_run(tmp_path / "postgres", url) == expected
