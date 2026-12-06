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
    tokens_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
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
