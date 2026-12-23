"""Explain and export for tokens that two aggregations held one after the other.

Such a token carries one non-completed BUFFERED outcome per hold beside its
completed outcome. Explain must still resolve the row and report the
completed outcome, and the export must carry every outcome once. Explain is
also asked of a run stopped while the second aggregation holds some of the
rows; the export refuses a run that has not finished.
"""

from __future__ import annotations

import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.errors import GracefulShutdownError
from elspeth.core.landscape.exporter import LandscapeExporter
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.core.landscape.schema import rows_table, runs_table, token_outcomes_table, tokens_table
from tests.integration.pipeline.test_sequential_holds_resume import DOCS, TWO_PASSTHROUGH, CutAtRead, build, pipeline_body, run, step_names

# The end-of-source buffer and the two steps each hold every row once.
_HOLDS = 3


def _ids(env: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """The run id and the token of each row (these pipelines never fork: one token per row)."""
    with env["db"].connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        token_of_row = {
            str(row_id): str(token_id) for token_id, row_id in conn.execute(select(tokens_table.c.token_id, tokens_table.c.row_id))
        }
        assert len(token_of_row) == len(conn.execute(select(rows_table.c.row_id)).all()) == len(DOCS)
    return run_id, token_of_row


def _exported_outcomes(env: dict[str, Any], run_id: str) -> dict[str, list[dict[str, Any]]]:
    by_token: dict[str, list[dict[str, Any]]] = {}
    for record in LandscapeExporter(env["db"], compartment_id="sequential-holds").export_run(run_id):
        if record["record_type"] == "token_outcome":
            by_token.setdefault(str(record["token_id"]), []).append(dict(record))
    return by_token


def _stored_outcome_ids(env: dict[str, Any]) -> Counter[str]:
    with env["db"].connection() as conn:
        return Counter(str(outcome_id) for (outcome_id,) in conn.execute(select(token_outcomes_table.c.outcome_id)))


def test_a_finished_run_explains_and_exports_rows_that_were_held_twice(tmp_path: Path) -> None:
    env = build(tmp_path, pipeline_body(TWO_PASSTHROUGH))
    try:
        run(env, threading.Event())
        run_id, token_of_row = _ids(env)
        factory = RecorderFactory(env["db"])
        for row_id, token_id in token_of_row.items():
            for asked in ({"row_id": row_id}, {"token_id": token_id}, {"row_id": row_id, "sink": "out"}):
                lineage = explain(factory.query, factory.data_flow, run_id, **asked)
                assert lineage is not None, asked
                assert lineage.token.token_id == token_id
                assert lineage.outcome is not None and lineage.outcome.completed
                assert lineage.outcome.sink_name == "out"
        exported = _exported_outcomes(env, run_id)
        assert sorted(exported) == sorted(token_of_row.values())
        for records in exported.values():
            held = [record for record in records if not record["completed"]]
            assert [record["path"] for record in held] == ["buffered"] * _HOLDS
            assert len({record["batch_id"] for record in held}) == _HOLDS
            assert [record["sink_name"] for record in records if record["completed"]] == ["out"]
        assert Counter(record["outcome_id"] for records in exported.values() for record in records) == _stored_outcome_ids(env)
    finally:
        env["db"].close()


def test_a_stopped_run_explains_and_exports_rows_held_for_the_second_time(tmp_path: Path) -> None:
    names = step_names(TWO_PASSTHROUGH)
    env = build(tmp_path, pipeline_body(TWO_PASSTHROUGH))
    try:
        # Two rows wait at the second step and the first step holds another.
        signal = CutAtRead(env, names, cut_when=lambda held: held[1][1] >= 2 and held[0][1] >= 1)
        with pytest.raises(GracefulShutdownError):
            run(env, signal)
        run_id, token_of_row = _ids(env)
        factory = RecorderFactory(env["db"])
        # The export takes finished runs only; a stopped run is refused, not exported in part.
        with pytest.raises(ValueError, match="immutable export-terminal run"):
            _exported_outcomes(env, run_id)
        with env["db"].connection() as conn:
            stored = conn.execute(
                select(token_outcomes_table.c.token_id, token_outcomes_table.c.completed, token_outcomes_table.c.batch_id)
            ).all()
        assert not any(completed for _token_id, completed, _batch_id in stored)
        holds = Counter(Counter(str(token_id) for token_id, _completed, _batch_id in stored).values())
        # No row has finished; some carry the second step's hold and some do not yet.
        assert holds[_HOLDS] >= 2 and sum(holds.values()) - holds[_HOLDS] >= 1 and sum(holds.values()) == len(DOCS)
        for row_id, token_id in token_of_row.items():
            # A row without a completed outcome has no lineage by row yet.
            assert explain(factory.query, factory.data_flow, run_id, row_id=row_id) is None
            lineage = explain(factory.query, factory.data_flow, run_id, token_id=token_id)
            assert lineage is not None and lineage.token.token_id == token_id
            assert lineage.outcome is not None and not lineage.outcome.completed
            assert lineage.outcome.batch_id in {batch_id for held_token, _completed, batch_id in stored if held_token == token_id}
    finally:
        env["db"].close()
