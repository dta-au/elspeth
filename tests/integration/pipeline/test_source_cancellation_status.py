"""A source that refuses to continue under a stop ends the run interrupted, not failed."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.core.landscape.schema import run_sources_table, runs_table
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.power_automate import PowerAutomateSourceCancelled
from tests.integration.pipeline.test_barrier_hold_payload import _COLLECTOR_ARM, build_pipeline


@pytest.mark.parametrize("rows_before_the_stop", [0, 1])
def test_source_cancellation_raised_during_capture_ends_the_run_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows_before_the_stop: int
) -> None:
    env = build_pipeline(tmp_path, _COLLECTOR_ARM, [{"id": 1, "items": [1]}, {"id": 2, "items": [2]}])
    event = threading.Event()
    original = JSONSource.load

    def cancelled_capture(source: JSONSource, ctx: Any):
        for index, row in enumerate(original(source, ctx)):
            if index == rows_before_the_stop:
                event.set()
                raise PowerAutomateSourceCancelled()
            yield row

    monkeypatch.setattr(JSONSource, "load", cancelled_capture)
    catalog_sha256, catalog_source = env["catalog"]
    with pytest.raises(GracefulShutdownError):
        env["orchestrator"].run(
            env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
            shutdown_event=event,
        )
    with env["db"].connection() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.INTERRUPTED.value
        assert conn.execute(select(run_sources_table.c.lifecycle_state)).scalar_one() == "interrupted"
