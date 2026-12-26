"""PostgreSQL proof: rows that their output refuses end once and with their reason after a kill and a resume.

The worker dies between the check of the rows and the first write, and again
in another run with the write of the good rows done and the refusals open.
The SQLite matrix in ``test_a_row_that_does_not_fit_its_output.py`` holds the
other points.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_a_row_that_does_not_fit_its_output import _FIRST, _LAST, _NUMBERS, _OBSERVED, _ids, _settings
from tests.integration.cli.test_rows_no_output_can_hold import _die
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        # The schema owner initializes the Landscape; the CLI runtime is DML-only.
        LandscapeDB.from_url(url).close()
        yield url


def _recorded(url: str) -> tuple[str, dict[str, int], list[str]]:
    """The status of the run, the rows per end, and the reasons of the refused rows at their output."""
    db = LandscapeDB.from_url(url, create_tables=False)
    try:
        with db.connection() as conn:
            assert db.engine.dialect.name == "postgresql"
            status = conn.execute(select(runs_table.c.status)).scalar_one()
            ends: dict[str, int] = {}
            reasons = []
            for token_id, path in conn.execute(select(token_outcomes_table.c.token_id, token_outcomes_table.c.path)).all():
                ends[path] = ends.get(path, 0) + 1
                errors = conn.execute(
                    select(node_states_table.c.error_json)
                    .where(node_states_table.c.token_id == token_id, node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.step_index)
                ).scalars()
                reasons += [json.loads(error)["exception"] for error in errors]
    finally:
        db.close()
    return status, ends, sorted(reasons)


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
@pytest.mark.parametrize("point", ["before_reservation", "after_finalize_before_response"])
def test_a_refused_row_ends_once_after_a_kill_on_postgres(
    tmp_path: Path, postgres_url: str, point: str, fallback: dict[str, object] | None
) -> None:
    root = tmp_path / "run"
    rows: list[dict[str, object]] = [_FIRST, {"id": 2}, {"id": 4, "n": None}, _LAST]
    settings = _settings(root, rows, {"mode": "flexible", "fields": list(_NUMBERS)}, fallback=fallback)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["landscape"] = {"url": postgres_url, "backend": "postgresql"}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    run_id = _die(root, settings, point=point, nth=1, db_url=postgres_url)

    resumed = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == (1 if fallback is None else 0), resumed.output
    assert _recorded(postgres_url) == (
        "completed_with_failures" if fallback is None else "completed",
        {"default_flow": 2, "sink_discarded" if fallback is None else "sink_fallback_to_failsink": 2},
        [
            "Output 'out' does not take this row: 1 validation error: n: [int_type]",
            "Output 'out' does not take this row: it lacks the required field(s) n",
        ],
    )
    assert _ids(root) == [1, 3]
    if fallback is not None:
        assert (root / "fallback.csv").read_text(encoding="utf-8").count("\n") == 3
