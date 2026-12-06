"""Source quarantine behaviour at the file and row boundaries."""

import json

import pytest
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.enums import RoutingMode
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    routing_events_table,
    rows_table,
    runs_table,
    tokens_table,
    validation_errors_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.field_normalization import ExternalHeaderError
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.orchestrator.test_quarantine_routing import QuarantineSource


def _pipeline(source):
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    return config, good, bad


class _CustomValue:
    pass


@pytest.mark.parametrize(
    ("value", "type_name", "description"),
    [
        ({1, 2}, "builtins.set", "<builtins.set object>"),
        ({7: "x"}, "builtins.dict", "invalid keys: #1 7"),
        (_CustomValue(), f"{__name__}._CustomValue", f"<{__name__}._CustomValue object>"),
    ],
    ids=["set", "integer-key", "custom-object"],
)
def test_rejected_value_recorded_at_source_diversion(tmp_path, value, type_name, description):
    source = QuarantineSource(
        [],
        [({"n": value}, "invalid value"), ({"n": "later"}, "ordinary rejection")],
        quarantine_destination="bad",
        on_validation_failure="bad",
    )
    config, _, bad = _pipeline(source)
    store = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=store)
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        assert run.rows_quarantined == 2
        assert bad.results == [{"n": None}, {"n": "later"}]
        with db.connection() as conn:
            reason_ref = conn.execute(
                select(routing_events_table.c.reason_ref)
                .join(node_states_table, node_states_table.c.state_id == routing_events_table.c.state_id)
                .join(tokens_table, tokens_table.c.token_id == node_states_table.c.token_id)
                .join(rows_table, rows_table.c.row_id == tokens_table.c.row_id)
                .where(
                    rows_table.c.run_id == run.run_id,
                    rows_table.c.source_row_index == 0,
                    node_states_table.c.step_index == 0,
                    routing_events_table.c.mode == RoutingMode.DIVERT.value,
                )
            ).scalar_one()
        assert json.loads(store.retrieve(reason_ref)) == {
            "quarantine_error": "invalid value",
            "substitutions": [{"path": "/n", "type": type_name, "repr": description}],
        }


@pytest.mark.parametrize("file_format", ["json", "jsonl"])
@pytest.mark.parametrize(
    ("invalid", "stored", "diagnostic"),
    [
        ({"col\ud800umn": "bad"}, {"_raw": None}, "Header is not valid UTF-8"),
        ({"line": "\ud800"}, {"line": None}, "[string_unicode]"),
        ({"\x00": 0, "line": "\ud800"}, {"\x00": 0, "line": None}, r"Header '\x00' normalizes to empty string"),
    ],
    ids=["key", "value", "escaped-diagnostic"],
)
def test_json_quarantines_lone_surrogate_and_continues(tmp_path, file_format, invalid, stored, diagnostic):
    path = tmp_path / f"rows.{file_format}"
    before, after = {"line": "before"}, {"line": "after"}
    rows = [before, invalid, after]
    path.write_text(json.dumps(rows) if file_format == "json" else "\n".join(map(json.dumps, rows)), encoding="ascii")
    source = JSONSource(
        {"path": str(path), "format": file_format, "schema": {"mode": "fixed", "fields": ["line: str"]}, "on_validation_failure": "bad"}
    )
    config, good, bad = _pipeline(source)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(
            config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads")
        )
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        assert run.rows_quarantined == 1
        assert good.results == [before, after]
        assert bad.results == [stored]
        with db.connection() as conn:
            ordinal, error, evidence = conn.execute(
                select(rows_table.c.source_row_index, validation_errors_table.c.error, validation_errors_table.c.row_data_json)
                .join(rows_table, rows_table.c.row_id == validation_errors_table.c.row_id)
                .where(validation_errors_table.c.run_id == run.run_id, validation_errors_table.c.destination == "bad")
            ).one()
        assert ordinal == 1
        assert diagnostic in error
        assert r"\ud800" in json.loads(evidence)["__repr__"]


@pytest.mark.parametrize("destination", ["discard", "bad"])
def test_csv_refuses_unencodable_header_before_any_rows(tmp_path, destination):
    path = tmp_path / "rows.csv"
    path.write_bytes(b"col\\ud800umn\nfirst\nsecond\n")
    source = CSVSource(
        {"path": str(path), "encoding": "unicode_escape", "schema": {"mode": "observed"}, "on_validation_failure": destination}
    )
    config, good, bad = _pipeline(source)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        with pytest.raises(ExternalHeaderError, match="Header is not valid UTF-8"):
            Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            assert conn.execute(select(rows_table.c.row_id).where(rows_table.c.run_id == run_id)).all() == []
        assert good.results == []
        assert bad.results == []
