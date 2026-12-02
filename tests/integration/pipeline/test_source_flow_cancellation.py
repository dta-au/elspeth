"""A source's cooperative stop preserves incomplete input through public run."""

from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.contexts import SourceContext
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import operations_table, run_sources_table, runs_table
from elspeth.plugins.sources.power_automate import PowerAutomateSource
from tests.fixtures.power_automate import READ_URL, WRITE_URL, DurablePowerAutomateFlow, pipeline_settings
from tests.integration.plugins.test_power_automate_pipeline import invoke


def test_source_cancel_during_capture_is_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "power-automate-integration-key")
    monkeypatch.setenv("POWER_AUTOMATE_READ_TRIGGER_URL", READ_URL)
    monkeypatch.setenv("POWER_AUTOMATE_WRITE_TRIGGER_URL", WRITE_URL)
    flow = DurablePowerAutomateFlow(tmp_path / "target.db", pages=[[{"record_id": "A", "result": "ok"}]])
    original = PowerAutomateSource._check_shutdown
    checks = 0

    def stop(source: PowerAutomateSource, ctx: SourceContext) -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            assert ctx.shutdown_event is not None
            ctx.shutdown_event.set()
        original(source, ctx)

    monkeypatch.setattr(PowerAutomateSource, "_check_shutdown", stop)
    with flow.transport():
        result = invoke(tmp_path, pipeline_settings(tmp_path))
    assert result.exit_code != 0
    assert checks == 2
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.connection() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == "interrupted"
        assert conn.execute(select(run_sources_table.c.lifecycle_state)).scalar_one() == "interrupted"
        loads = conn.execute(
            select(operations_table.c.status, operations_table.c.output_data_ref).where(operations_table.c.operation_type == "source_load")
        ).all()
    assert loads == [("failed", None)]
    assert flow.requests("read") == []
