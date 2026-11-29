"""Observed abandonment causes survive preflight races and CLI rendering."""

from pathlib import Path

import pytest

from elspeth.contracts.checkpoint import ResumeRefusalCause
from tests.fixtures.abandon_refusal_diagnostics import (
    assert_abandon_cas_refusal_cause,
    assert_abandon_execution_refusal_cause,
    assert_abandon_preflight_cause,
)


@pytest.mark.parametrize(
    "expected_cause",
    [ResumeRefusalCause.RUN_NOT_FOUND, ResumeRefusalCause.RUN_NOT_RUNNING, ResumeRefusalCause.LEADER_LIVE],
)
def test_abandon_preflight_emits_observed_cause(tmp_path: Path, expected_cause: ResumeRefusalCause) -> None:
    assert_abandon_preflight_cause(tmp_path, expected_cause)


@pytest.mark.parametrize("race_cause", [ResumeRefusalCause.RUN_NOT_RUNNING, ResumeRefusalCause.LEADER_LIVE])
def test_abandon_execution_refusal_keeps_cause_after_database_changes(tmp_path: Path, race_cause: ResumeRefusalCause) -> None:
    assert_abandon_execution_refusal_cause(tmp_path, race_cause)


def test_abandon_cas_refusal_keeps_cause_after_database_changes(tmp_path: Path) -> None:
    assert_abandon_cas_refusal_cause(tmp_path)


@pytest.mark.parametrize("output_format", ["json", "console"])
def test_abandon_refuses_a_run_that_failed_after_its_preflight(tmp_path: Path, output_format: str) -> None:
    """The leader fails and releases its seat after both preflights saw the run running: abandon refuses, the failure stands."""
    import json
    from unittest.mock import patch

    from sqlalchemy import select
    from typer.testing import CliRunner

    from elspeth.cli import app
    from elspeth.contracts import RunStatus
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.schema import runs_table
    from elspeth.engine.orchestrator.abandon import LeaderlessRunPreflight, inspect_leaderless_run
    from tests.fixtures.landscape import leader_coordination_token
    from tests.unit.cli.test_abandon_command import RUN_ID, _abandoned_count, _seed_leaderless_run, _write_settings

    db_path = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{db_path}") as db:
        _seed_leaderless_run(db)
    settings_file = _write_settings(tmp_path, db_path)
    preflights: list[LeaderlessRunPreflight] = []
    abandoned_by_the_leader: list[int] = []

    def inspect_then_leader_fails(db: LandscapeDB, run_id: str) -> LeaderlessRunPreflight:
        preflight = inspect_leaderless_run(db, run_id)
        preflights.append(preflight)
        if len(preflights) == 2:
            # The lapsed leader wakes, fails and releases its seat through its own verbs.
            factory = RecorderFactory(db)
            owner = leader_coordination_token(factory, run_id)
            factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)
            abandoned_by_the_leader.append(_abandoned_count(db_path))
        return preflight

    with patch("elspeth.engine.orchestrator.abandon.inspect_leaderless_run", side_effect=inspect_then_leader_fails):
        result = CliRunner().invoke(app, ["abandon", RUN_ID, "--settings", str(settings_file), "--execute", "--format", output_format])

    assert [preflight.refusal for preflight in preflights] == [None, None]
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 1, result.output
    last_line = result.output.strip().splitlines()[-1]
    if output_format == "json":
        assert json.loads(last_line) == {
            "event": "abandon_refused",
            "run_id": RUN_ID,
            "reason": "run is no longer running (status 'failed')",
            "cause": ResumeRefusalCause.RUN_NOT_RUNNING.value,
        }
    else:
        assert last_line == f"Cannot abandon run {RUN_ID}: run is no longer running (status 'failed')"
    assert "Traceback" not in result.output
    with LandscapeDB.from_url(f"sqlite:///{db_path}", create_tables=False) as db, db.connection() as conn:
        assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == RUN_ID)).scalar_one() == RunStatus.FAILED.value
    # The refused abandon added nothing to what the leader's own failure recorded (ADR-038).
    assert _abandoned_count(db_path) == abandoned_by_the_leader[0]
