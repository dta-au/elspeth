"""A real JSONL source quarantines one rejected row and delivers its neighbours."""

import json
from pathlib import Path

from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink

_GOOD = [{"id": 1, "line": "a"}, {"id": 2, "line": "b"}]
_FIXED = {"mode": "fixed", "fields": ["id: int", "line: str"]}


def _lines(rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


def test_quarantined_row(tmp_path: Path):
    raw = {"id": "\ud800", "line": "x"}
    input_path = tmp_path / "rows.jsonl"
    input_path.write_text(_lines([_GOOD[0], raw, _GOOD[1]]), encoding="utf-8")
    source = JSONSource({"path": str(input_path), "format": "jsonl", "schema": _FIXED, "on_validation_failure": "bad"})
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    payloads = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=payloads)
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        assert good.results == _GOOD
        expected = {"id": None, "line": "x"}
        assert bad.results == [expected]
        with db.connection() as conn:
            ref = conn.execute(select(rows_table.c.source_data_ref).where(rows_table.c.source_row_index == 1)).scalar_one()
            statuses = list(conn.execute(select(token_work_items_table.c.status)).scalars())
        assert json.loads(payloads.retrieve(ref)) == expected
        assert statuses and set(statuses) == {TokenWorkStatus.TERMINAL.value}
