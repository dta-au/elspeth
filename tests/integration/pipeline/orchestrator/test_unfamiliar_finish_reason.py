"""A finish reason that is not known costs its own row, never the run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import transform_errors_table
from elspeth.core.landscape.transform_failure_summary import TRANSFORM_REASON_TEXT
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.generation import completion, generation_pipeline, generation_settings


@pytest.mark.parametrize(("queries", "pool_size"), [(0, 1), (2, 1), (2, 2)], ids=["one-prompt", "in-turn", "in-parallel"])
@pytest.mark.parametrize(
    ("finish", "reason"),
    [
        ("error", "unexpected_finish_reason"),
        ("SAFETY", "unexpected_finish_reason"),
        ("function_call", "unexpected_finish_reason"),
        ("content_filter", "content_filtered"),
    ],
)
def test_the_other_rows_are_processed(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, finish: str, reason: str, queries: int, pool_size: int
) -> None:
    settings = generation_settings(tmp_path, queries=queries, pool_size=pool_size)
    source = tmp_path / "input.csv"
    header, row = source.read_text().splitlines()
    source.write_text("\n".join([header, row, row, row]) + "\n")
    graph, config = generation_pipeline(settings)
    answers = [completion("ready"), completion("partial", finish_reason=finish)]
    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=lambda request: answers.pop(0) if answers else completion('{"score":7}')
        )
        result = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings)

    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert (result.rows_processed, result.rows_succeeded, result.rows_failed) == (3, 2, 1)
    with landscape_db.engine.connect() as connection:
        details = connection.scalars(select(transform_errors_table.c.error_details_json)).all()
    [recorded] = [json.loads(text) for text in details]
    assert (recorded["reason"], recorded["finish_reason"]) == (reason, finish)
    assert reason in TRANSFORM_REASON_TEXT
