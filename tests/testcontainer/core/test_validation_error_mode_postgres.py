"""A refused source row leaves the rest of the run intact on PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.fixtures.base_classes import _TestSchema, _TestSourceBase, as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts import RunStatus, SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import validation_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.testing import make_source_row, make_source_row_quarantined

pytestmark = pytest.mark.testcontainer


class _TwoRowSource(_TestSourceBase):
    name = "two_rows"
    output_schema = _TestSchema
    _on_validation_failure = "quarantine"

    def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
        row = {"Order ID": 1, "order_id": 2}
        error = "Two fields normalize to order_id"
        ctx.record_validation_error(row=row, error=error, schema_mode="field_normalization", destination=self._on_validation_failure)
        yield make_source_row_quarantined(row, error=error, destination=self._on_validation_failure, source_row_index=0)
        yield make_source_row({"order_id": 3}, source_row_index=1)


def test_field_normalization_quarantines_only_the_refused_row(tmp_path: Path) -> None:
    output = CollectSink("output")
    quarantine = CollectSink("quarantine")
    config = PipelineConfig(
        sources={"primary": as_source(_TwoRowSource())},
        transforms=[],
        sinks={"output": as_sink(output), "quarantine": as_sink(quarantine)},
    )
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        assert db.engine.dialect.name == "postgresql"
        result = Orchestrator(db).run(
            config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads")
        )
        assert result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert result.rows_processed == 2
        assert result.rows_quarantined == 1
        assert result.rows_succeeded == 1
        assert len(quarantine.results) == 1
        assert output.results == [{"order_id": 3}]
        with db.connection() as conn:
            modes = select(validation_errors_table.c.schema_mode).where(validation_errors_table.c.run_id == result.run_id)
            assert conn.execute(modes).scalar_one() == "field_normalization"
