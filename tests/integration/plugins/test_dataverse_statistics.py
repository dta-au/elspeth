"""Dataverse source statistics and quarantine evidence through the real orchestrator."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from types import MappingProxyType
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.config.runtime import RuntimeTelemetryConfig
from elspeth.contracts.enums import BackpressureMode, RunStatus, TelemetryGranularity
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table, validation_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError, DataversePageResponse
from elspeth.plugins.sources.dataverse import DataverseSource
from elspeth.telemetry import TelemetryManager
from elspeth.telemetry.exporters.console import ConsoleExporter
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink


def _page(rows: list[dict[str, object]]) -> DataversePageResponse:
    return DataversePageResponse(
        status_code=200,
        rows=rows,
        latency_ms=2.0,
        headers={},
        request_headers={},
        request_url="https://test.crm.dynamics.com/api/data/v9.2/contacts",
        next_link=None,
        paging_cookie=None,
        more_records=False,
    )


@pytest.mark.parametrize(
    ("mode", "fields"),
    [
        ("odata_strip", {"name__formatted": "existing", "name@OData.Community.Display.V1.FormattedValue": "label"}),
        ("field_normalization", {"!!!": "invalid header"}),
        ("validation", {"count": "wrong type"}),
        ("observed", {"count": "violates inferred type"}),
    ],
)
def test_dataverse_quarantine_preserves_nested_page_content(
    landscape_db: LandscapeDB, payload_store: FilesystemPayloadStore, mode: str, fields: dict[str, object]
) -> None:
    source = DataverseSource(
        {
            "environment_url": "https://test.crm.dynamics.com",
            "auth": {"method": "managed_identity"},
            "entity": "contact",
            "include_formatted_values": True,
            "schema": {"mode": "observed"} if mode == "observed" else {"mode": "fixed", "fields": ["count: int"]},
            "on_validation_failure": "bad",
        }
    )
    source.on_success = "good"
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    rejected = {**fields, "details": {"tags": ["first", {"nested": [1, None, False]}]}}
    accepted: dict[str, object] = {"count": 1}
    if mode == "observed":
        accepted.update({"DisplayName": "Alice", "details": {"tags": [{"valid": True}, 2]}})
    page = _page([accepted, rejected])
    assert isinstance(page.rows[1], MappingProxyType)
    assert isinstance(page.rows[1]["details"], MappingProxyType)
    with (
        patch("azure.identity.ManagedIdentityCredential", autospec=True),
        patch("elspeth.plugins.sources.dataverse.DataverseClient", autospec=True) as client_class,
    ):
        client_class.return_value.get_page.return_value = _page([{"LogicalName": "contact", "EntitySetName": "contacts"}])
        client_class.return_value.paginate_odata.return_value = iter([page])
        run = Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)

    assert run.status is RunStatus.COMPLETED_WITH_FAILURES
    if mode == "observed":
        assert good.results == [{"count": 1, "displayname": "Alice", "details": {"tags": [{"valid": True}, 2]}}]
        assert isinstance(good.results[0]["details"]["tags"], list)
        assert isinstance(good.results[0]["details"]["tags"][0], dict)
    else:
        assert good.results == [{"count": 1}]
    with landscape_db.connection() as conn:
        error = conn.execute(select(validation_errors_table).where(validation_errors_table.c.run_id == run.run_id)).one()
        row = conn.execute(select(rows_table).where(rows_table.c.run_id == run.run_id, rows_table.c.source_row_index == 1)).one()
    assert (error.schema_mode, error.destination, error.row_id) == (mode, "bad", row.row_id)
    assert error.row_data_json == canonical_json(rejected)
    assert error.row_hash == stable_hash(rejected)
    assert payload_store.retrieve(row.source_data_ref) == canonical_json(rejected).encode("utf-8")
    assert row.source_data_hash == error.row_hash
    assert bad.results == [rejected]


@pytest.mark.parametrize("outcome", ["exhausted", "failed", "partial"])
def test_dataverse_statistics_through_orchestrator_and_console(
    landscape_db: LandscapeDB,
    payload_store: FilesystemPayloadStore,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    shutdown_event = threading.Event()
    source = DataverseSource(
        {
            "environment_url": "https://test.crm.dynamics.com",
            "auth": {"method": "managed_identity"},
            "entity": "contact",
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }
    )
    source.on_success = "output"
    sink = CollectSink()
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"output": as_sink(sink)})
    graph = build_production_graph(config)
    exporter = ConsoleExporter()
    exporter.configure({"format": "json"})
    manager = TelemetryManager(
        RuntimeTelemetryConfig(
            enabled=True,
            granularity=TelemetryGranularity.LIFECYCLE,
            backpressure_mode=BackpressureMode.BLOCK,
            fail_on_total_exporter_failure=True,
            max_consecutive_failures=1,
            exporter_configs=(),
        ),
        exporters=[exporter],
    )

    def pages() -> Iterator[DataversePageResponse]:
        # The second row violates the locked inferred type; discard still counts.
        yield _page([{"count": 1}, {"count": "bad"}, {"count": 2}])
        if outcome == "failed":
            raise DataverseClientError(
                "second page failed",
                retryable=False,
                status_code=503,
                request_url="https://test.crm.dynamics.com/api/data/v9.2/contacts",
            )
        yield _page([{"count": 3}])

    def interrupt_after_processed_row() -> None:
        # Exercise the engine's public cooperative-shutdown boundary after
        # downstream processing, with the source generator still suspended.
        if source._rows_yielded:
            shutdown_event.set()

    try:
        with (
            patch("azure.identity.ManagedIdentityCredential", autospec=True),
            patch("elspeth.plugins.sources.dataverse.DataverseClient", autospec=True) as client_class,
        ):
            client_class.return_value.get_page.return_value = _page([{"LogicalName": "contact", "EntitySetName": "contacts"}])
            client_class.return_value.paginate_odata.return_value = pages()
            orchestrator = Orchestrator(landscape_db, telemetry_manager=manager)
            if outcome == "failed":
                with pytest.raises(DataverseClientError, match="second page failed"):
                    orchestrator.run(config, graph=graph, payload_store=payload_store)
            elif outcome == "partial":
                with pytest.raises(GracefulShutdownError, match="interrupted after 1 rows"):
                    orchestrator.run(
                        config,
                        graph=graph,
                        payload_store=payload_store,
                        shutdown_event=shutdown_event,
                        check_coordination_latch=interrupt_after_processed_row,
                    )
            else:
                result = orchestrator.run(config, graph=graph, payload_store=payload_store)
                assert result.status == RunStatus.COMPLETED
                assert result.rows_succeeded == 3
        manager.flush()
    finally:
        manager.close()

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    statistics = [event for event in events if event["event_type"] == "DataverseLoadStatistics"]
    assert len(statistics) == 1
    event = statistics[0]
    assert event["plugin_name"] == "dataverse"
    assert event["node_id"] == source.node_id
    assert event["run_id"]
    assert event["pages_fetched"] == (2 if outcome == "exhausted" else 1)
    assert event["rows_yielded"] == {"exhausted": 3, "failed": 2, "partial": 1}[outcome]
    assert event["rows_rejected"] == (0 if outcome == "partial" else 1)
    assert event["load_state"] == outcome
