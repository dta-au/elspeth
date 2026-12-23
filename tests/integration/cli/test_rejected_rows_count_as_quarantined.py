"""A row its source rejected counts as failed and quarantined once, wherever it went.

``bad`` takes the rejected rows. What it refuses goes to ``fallback`` or is
discarded. The stored outcome of such a row names that end; the counts of the
run, of the web accounting and of the MCP diagnosis still say that its source
rejected it. A discarded row is in the count of discarded rows as well: that is
another question about the same row, and no total adds the two.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import Result
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table
from elspeth.mcp.analyzers.diagnostics import diagnose
from elspeth.web.execution.accounting import load_run_accounting_from_db
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _errors_by_end, _fallback_rows, _settings, _status
from tests.integration.cli.test_rows_no_output_can_hold import _die

runner = CliRunner()

_OBSERVED: dict[str, object] = {"mode": "observed"}


def _end(result: Result) -> tuple[int, int, int, int, int]:
    """Exit code, and the rows processed, succeeded, failed and quarantined that the command reports."""
    # A resume prints its own report after this event.
    [summary] = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{"event": "run_completed"')]
    return (result.exit_code, summary["total_rows"], summary["succeeded"], summary["failed"], summary["quarantined"])


def _assert_readers(root: Path, *, failed: int, quarantined: int, discarded: int = 0) -> None:
    """The web accounting and the MCP diagnosis read the same counts from the audit."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
        tokens = accounting.tokens
        assert (tokens.succeeded, tokens.failed, tokens.structural, tokens.pending) == (2, failed, 0, 0)
        # Each row is one token, also a row that is both quarantined and discarded.
        assert tokens.terminal == tokens.emitted == 2 + failed
        assert (accounting.routing.quarantined, accounting.routing.discarded) == (quarantined, discarded)
        assert accounting.integrity.closure == "closed"
        problems = diagnose(db, RecorderFactory.read_only(db))["problems"]
        assert [problem["count"] for problem in problems if problem["type"] == "quarantined_rows"] == [quarantined]
    finally:
        db.close()


def _run(settings: Path) -> Result:
    return runner.invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])


def _edit_bad(settings: Path, **options: object) -> None:
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sinks"]["bad"]["options"] |= options
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def test_rejected_rows_that_their_output_takes(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "json", fallback=_OBSERVED)
    _edit_bad(settings, schema=_OBSERVED)

    result = _run(settings)

    assert (_end(result), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    assert _fallback_rows(root) == []
    _assert_readers(root, failed=3, quarantined=3)


@pytest.mark.parametrize("refused_for", ["schema", "encoding"])
def test_rejected_rows_that_the_fallback_takes(tmp_path: Path, refused_for: str) -> None:
    root = tmp_path / "run"
    if refused_for == "schema":
        settings = _settings(root, "csv", fallback=_OBSERVED)
    else:
        names = ("\u65e5", "plain", "\u672c")
        settings = _settings(root, "csv", fallback=_OBSERVED, rejected=tuple({"id": "x", "name": name} for name in names))
        _edit_bad(settings, schema=_OBSERVED, encoding="ascii")

    result = _run(settings)

    assert (_end(result), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    assert len(_fallback_rows(root)) == 2
    # The stored outcome still names the delivery.
    assert {path: len(rows) for path, rows in _errors_by_end(root).items()} == {
        "default_flow": 2,
        "quarantined_at_source": 1,
        "sink_fallback_to_failsink": 2,
    }
    _assert_readers(root, failed=3, quarantined=3)


def test_rejected_rows_that_are_discarded_after_a_refusal(tmp_path: Path) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, "csv", fallback=None))

    assert (_end(result), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    assert {path: len(rows) for path, rows in _errors_by_end(root).items()} == {
        "default_flow": 2,
        "quarantined_at_source": 1,
        "sink_discarded": 2,
    }
    _assert_readers(root, failed=3, quarantined=3, discarded=2)


def test_a_rejected_row_that_the_fallback_refuses_too_is_a_discarded_one(tmp_path: Path) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, "csv", fallback={"mode": "observed", "required_fields": ["id"]}))

    assert (_end(result), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    _assert_readers(root, failed=3, quarantined=3, discarded=1)


def test_an_accepted_row_on_the_fallback_is_no_failure(tmp_path: Path) -> None:
    """The contrast: its source took this row, and only its output did not."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=_OBSERVED, rejected=({"id": 5, "name": "\u65e5"},))
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sinks"]["out"] |= {"on_write_failure": "fallback"}
    config["sinks"]["out"]["options"]["encoding"] = "ascii"
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert (_end(result), _status(root)) == ((0, 3, 2, 0, 0), "completed")
    assert len(_fallback_rows(root)) == 1


@pytest.mark.parametrize(
    ("point", "nth"),
    # Writes: out, bad, the refusals of bad, fallback.
    [("after_reservation", 3), ("after_plan_cas", 4), ("after_finalize_before_response", 1)],
)
def test_a_resumed_run_counts_like_the_uncut_one(tmp_path: Path, point: str, nth: int) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=_OBSERVED)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])

    assert (_end(resumed), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    assert len(_fallback_rows(root)) == 2
    _assert_readers(root, failed=3, quarantined=3)


@pytest.mark.parametrize(("point", "nth"), [("after_reservation", 2), ("after_plan_cas", 2), ("after_finalize_before_response", 2)])
def test_a_resumed_run_counts_its_discarded_rows_like_the_uncut_one(tmp_path: Path, point: str, nth: int) -> None:
    """``bad`` is the second write: cut before it, in it, and after it but before its discards are recorded."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=None)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])

    assert (_end(resumed), _status(root)) == ((1, 5, 2, 3, 3), "completed_with_failures")
    _assert_readers(root, failed=3, quarantined=3, discarded=2)


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discarded", "taken_by_the_fallback"])
def test_a_run_of_refused_rejected_rows_only_ends_like_one_of_quarantined_rows(tmp_path: Path, fallback: dict[str, object] | None) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=fallback)
    lines = (root / "in.jsonl").read_text(encoding="utf-8").splitlines()
    # Without the two rows that the source takes and the one that ``bad`` takes.
    (root / "in.jsonl").write_text(f"{lines[1]}\n{lines[3]}\n", encoding="utf-8")

    result = _run(settings)

    assert (_end(result), _status(root)) == ((1, 2, 0, 2, 2), "completed_with_failures")


def test_rejected_rows_that_their_source_discards_never_enter_the_run(tmp_path: Path) -> None:
    """The contrast: such a row has no token, so it is no end of one; the web counts it among the rows read."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=None)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["options"]["on_validation_failure"] = "discard"
    # No row goes there any more, and an output that nothing reaches is refused.
    del config["sinks"]["bad"]
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert (_end(result), _status(root)) == ((0, 2, 2, 0, 0), "completed")
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
    finally:
        db.close()
    assert (accounting.source.rows_read, accounting.source.rows_processed, accounting.source.rows_rejected) == (5, 2, 3)
    assert (accounting.tokens.emitted, accounting.routing.quarantined, accounting.routing.discarded) == (2, 0, 0)
