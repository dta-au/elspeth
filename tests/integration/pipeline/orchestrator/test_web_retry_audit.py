"""Web request validation and terminal retry evidence reach the configured row route."""

import json
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.cli_helpers import instantiate_plugins_from_config
from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.config import RuntimeRateLimitConfig
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.canonical import stable_hash
from elspeth.core.config import ElspethSettings, RetrySettings, SinkSettings, SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, routing_events_table, transform_errors_table
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.unit.plugins.transforms.test_web_scrape_pagination import _IP, _dns


def _settings(tmp_path: Path) -> ElspethSettings:
    source = tmp_path / "input.csv"
    source.write_text("url\nhttps://example.com/page-1\n")
    return ElspethSettings(
        sources={
            "primary": SourceSettings(
                plugin="csv",
                on_success="rows",
                options={"path": str(source), "on_validation_failure": "discard", "schema": {"mode": "fixed", "fields": ["url: str"]}},
            )
        },
        transforms=[
            TransformSettings(
                name="fetch",
                plugin="web_scrape",
                input="rows",
                on_success="output",
                on_error="quarantine",
                options={
                    "schema": {"mode": "observed"},
                    "url_field": "url",
                    "content_field": "content",
                    "fingerprint_field": "fingerprint",
                    "format": "text",
                    "pagination": {"mode": "link_header", "max_pages": 3},
                    "http": {
                        "abuse_contact": "test@example.com",
                        "scraping_reason": "Pagination audit test",
                        "allowed_origins": ["https://example.com"],
                    },
                },
            )
        ],
        sinks={
            name: SinkSettings(
                plugin="json",
                on_write_failure="discard",
                options={"path": str(tmp_path / f"{name}.json"), "schema": {"mode": "observed"}},
            )
            for name in ("output", "quarantine")
        },
        retry=RetrySettings(max_attempts=2, initial_delay_seconds=0.01, max_delay_seconds=0.1),
    )


def _pipeline(settings: ElspethSettings) -> tuple[PipelineConfig, ExecutionGraph]:
    plugins = instantiate_plugins_from_config(settings)
    graph = ExecutionGraph.from_plugin_instances(
        sources=plugins.sources,
        source_settings_map=plugins.source_settings_map,
        transforms=plugins.transforms,
        sinks=plugins.sinks,
    )
    config = PipelineConfig(sources=plugins.sources, transforms=[item.plugin for item in plugins.transforms], sinks=plugins.sinks)
    return config, graph


def test_malformed_urls_preserve_input_and_correction_instructions_without_stopping_the_next_row(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "web-scrape-test-key")
    settings = _settings(tmp_path)
    bad_rows = ["https://example.com/private name", r"https://example.com/private\path"]
    corrected = "https://example.com/public%20name"
    (tmp_path / "input.csv").write_text("\n".join(["url", *bad_rows, corrected, ""]))
    config, graph = _pipeline(settings)
    with (
        respx.mock(assert_all_mocked=True) as router,
        patch("socket.getaddrinfo", side_effect=_dns) as dns,
        closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings.rate_limit))) as registry,
    ):
        good = router.get(f"https://{_IP}:443/public%20name").respond(200, headers={"content-type": "text/html"}, text="<p>ok</p>")
        run = Orchestrator(landscape_db, rate_limit_registry=registry).run(
            config, graph=graph, payload_store=payload_store, settings=settings
        )
        assert good.call_count == 1
        dns.assert_called_once()
    with landscape_db.engine.connect() as conn:
        failures = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == run.run_id)).all()
        calls = conn.execute(
            select(calls_table)
            .join(node_states_table)
            .where(node_states_table.c.run_id == run.run_id, calls_table.c.call_type == CallType.HTTP)
        ).all()
    assert [call.status for call in calls] == [CallStatus.SUCCESS]
    assert sorted(json.loads(row.row_data_json)["url"] for row in failures) == sorted(bad_rows)
    for row in failures:
        assert row.destination == "quarantine"
        reason = json.loads(row.error_details_json)
        assert (reason["reason"], reason["cause"]) == ("validation_failed", "malformed_url")
        assert "private" not in row.error_details_json
        assert "%20" in reason["error"] and "%5C" in reason["error"]
    assert corrected in (tmp_path / "output.json").read_text()


@pytest.mark.parametrize("failure", ["429", "transport", "wide-links"])
def test_paginated_get_exhaustion_routes_the_last_walk(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A failed GET with no response retains the prior page. A delivered 429 retains both pages."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "web-scrape-test-key")
    settings = _settings(tmp_path)
    config, graph = _pipeline(settings)
    links = ["</page-2>; rel=next"]
    if failure == "wide-links":
        links.extend(f"</earlier-{i}>; rel=prev" for i in range(512))

    def first_page(body: str) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html", "link": ", ".join(links)}, text=body)

    with (
        respx.mock(assert_all_mocked=True) as router,
        patch("socket.getaddrinfo", _dns),
        closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings.rate_limit))) as registry,
    ):
        first = router.get(f"https://{_IP}:443/page-1").mock(side_effect=[first_page("previous"), first_page("last")])
        second = router.get(f"https://{_IP}:443/page-2")
        if failure == "transport":
            second.mock(side_effect=httpx.ConnectError("transport error"))
        else:
            second.respond(429, headers={"content-type": "text/plain"}, text="busy")
        run = Orchestrator(landscape_db, rate_limit_registry=registry).run(
            config, graph=graph, payload_store=payload_store, settings=settings
        )
        assert first.call_count == second.call_count == 2
    with landscape_db.engine.connect() as conn:
        calls = conn.execute(
            select(calls_table, node_states_table.c.attempt)
            .join(node_states_table)
            .where(node_states_table.c.run_id == run.run_id, calls_table.c.call_type == CallType.HTTP)
            .order_by(node_states_table.c.attempt, calls_table.c.call_index)
        ).all()
        error = conn.execute(select(transform_errors_table).where(transform_errors_table.c.run_id == run.run_id)).one()
        route = conn.execute(select(routing_events_table).where(routing_events_table.c.run_id == run.run_id)).one()
    assert [call.attempt for call in calls] == [0, 0, 1, 1]
    assert [call.status for call in calls] == [CallStatus.SUCCESS, CallStatus.ERROR] * 2
    assert calls[0].response_ref != calls[2].response_ref
    assert route.state_id == calls[-1].state_id and route.mode == "divert"
    assert error.destination == "quarantine"
    assert json.loads(error.row_data_json) == {"url": "https://example.com/page-1"}
    details = json.loads(error.error_details_json)
    assert details["reason"] == "retry_exhausted" and details["attempts"] == 2
    assert route.reason_hash == stable_hash(details)
    assert route.reason_ref is not None
    assert json.loads(payload_store.retrieve(route.reason_ref)) == details
    pages = details["response"]["pagination_pages"]
    delivered = calls[2:3] if failure == "transport" else calls[2:]
    assert [page["request_ref"] for page in pages] == [call.request_ref for call in delivered]
    assert [page["response_ref"] for page in pages] == [call.response_ref for call in delivered]
    assert [page["stop"] for page in pages] == (["followed"] if failure == "transport" else ["followed", "unaccepted_status"])
    assert pages[0]["link_evidence"] == [{"value": link} for link in links]
