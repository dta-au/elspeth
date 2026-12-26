"""The numbers that a run closes with name every row once, however the row ended.

``out`` and ``rejects`` are ASCII files and name ``bad`` in
``on_write_failure``; ``bad`` is a Latin-1 file and discards what it cannot
hold. The source rejects a row whose ``id`` is no number.
"""

from __future__ import annotations

import json
import re
import signal
from pathlib import Path

import pytest
import yaml
from click.testing import Result
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.discard_summary import load_discard_summaries_from_db
from tests.integration.cli.test_a_signal_names_the_cause_of_the_stop import Pipeline

_ROWS = [
    ("1", "plain"),  # written
    ("2", "caf\u00e9"),  # refused by out, held by bad
    ("3", "\u65e5\u672c"),  # refused by both: discarded
    ("a", "plain"),  # rejected by the source, written to rejects
    ("b", "caf\u00e9"),  # rejected by the source, refused by rejects, held by bad
    ("c", "\u65e5\u672c"),  # rejected by the source, refused by both: discarded
]


def _run(root: Path, *arguments: str, rejected: str = "rejects") -> Result:
    def output(name: str, encoding: str, on_write_failure: str) -> dict[str, object]:
        options = {"path": str(root / f"{name}.csv"), "encoding": encoding, "schema": {"mode": "observed"}}
        return {"plugin": "csv", "on_write_failure": on_write_failure, "options": options}

    (root / "in.csv").write_text("id,name\n" + "".join(f"{row_id},{name}\n" for row_id, name in _ROWS), encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        yaml.safe_dump(
            {
                "sources": {
                    "rows": {
                        "plugin": "csv",
                        "on_success": "out",
                        "options": {
                            "path": str(root / "in.csv"),
                            "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]},
                            "on_validation_failure": rejected,
                        },
                    }
                },
                "sinks": {
                    "out": output("out", "ascii", "bad"),
                    **({} if rejected == "discard" else {rejected: output(rejected, "ascii", "bad")}),
                    "bad": output("bad", "latin-1", "discard"),
                },
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        ),
        encoding="utf-8",
    )
    return CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(settings), "--execute", *arguments])


def test_every_way_a_row_can_end_is_in_the_closing_line_once(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.exit_code == 1, result.output
    [line] = re.findall(r"Run PARTIAL: (.*) \| \S+ total", result.output)
    assert line == ("6 rows processed | ✓1 succeeded | ✗4 failed | ⚠3 quarantined (part of the failed) | ⤷1 sent to a fallback output")
    last_progress = [line for line in result.output.splitlines() if line.startswith("  Processing:")][-1]
    assert last_progress.endswith("✓1 ✗4 ⚠3 ↪0 ↯0 ⤷1")


def test_the_machine_report_adds_up_too(tmp_path: Path) -> None:
    result = _run(tmp_path, "--format", "json")

    events = [json.loads(line) for line in result.stdout.splitlines()]
    [closing] = [event for event in events if event["event"] == "run_completed"]
    assert closing["total_rows"] == closing["succeeded"] + closing["failed"] + closing["sent_to_fallback"]
    assert {name: closing[name] for name in ("total_rows", "succeeded", "failed", "quarantined", "sent_to_fallback")} == {
        "total_rows": 6,
        "succeeded": 1,
        "failed": 4,
        "quarantined": 3,
        "sent_to_fallback": 1,
    }
    assert closing["rows_split_or_combined"] is False


def test_the_rows_that_the_source_discards_are_named_beside_the_processed_ones(tmp_path: Path) -> None:
    result = _run(tmp_path, rejected="discard")

    [line] = re.findall(r"Run PARTIAL: (.*) \| \S+ total", result.output)
    assert line == (
        "3 rows processed | ✓1 succeeded | ✗1 failed | ⚠0 quarantined | ⤷1 sent to a fallback output | 3 discarded by the source"
    )


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (_ROWS[3:], "0 rows processed, no row was taken | 3 discarded by the source"),
        ([], "0 rows processed, the source gave none"),
    ],
    ids=["every_row_rejected", "no_row"],
)
def test_a_run_that_took_no_row_closes_with_the_word_of_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, str]], line: str
) -> None:
    monkeypatch.setattr(f"{__name__}._ROWS", rows)

    result = _run(tmp_path, rejected="discard")

    assert result.exit_code == 0, result.output
    assert re.findall(r"Run EMPTY: (.*) \| \S+ total", result.output) == [line]
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            assert conn.exec_driver_sql("SELECT status FROM runs").scalar_one() == RunStatus.EMPTY.value
    finally:
        db.close()


def test_the_machine_report_and_the_web_name_the_same_discarded_rows(tmp_path: Path) -> None:
    result = _run(tmp_path, "--format", "json", rejected="discard")

    [closing] = [event for event in map(json.loads, result.stdout.splitlines()) if event["event"] == "run_completed"]
    run_id = closing["run_id"]
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False) as db:
        page = load_discard_summaries_from_db(db, (run_id,))[run_id]
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
    assert closing["discarded_by_source"] == page.validation_errors == accounting.source.rows_rejected == 3


@pytest.mark.parametrize("output_format", ["console", "json"])
def test_a_resume_names_the_rows_that_the_source_discarded_before_and_after_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_format: str
) -> None:
    pipeline = Pipeline(tmp_path, monkeypatch)
    (tmp_path / "input.csv").write_text("id,amount\nzero,5\n1,10\n2,20\n3,30\nfour,40\n")
    pipeline.signal = signal.SIGTERM

    stopped = pipeline.command("run", "--execute")
    finished = pipeline.command("resume", pipeline.run_id(), "--execute", "--format", output_format)

    assert stopped.status is RunStatus.INTERRUPTED
    assert finished.status is RunStatus.COMPLETED, finished.stdout
    [stopped_line] = [line for line in stopped.stdout.splitlines() if "INTERRUPTED:" in line]
    recorded_at_the_stop = int(re.findall(r"(\d+) discarded by the source", stopped_line)[0])
    assert recorded_at_the_stop in (1, 2)
    if output_format == "console":
        assert " | 2 discarded by the source | " in finished.stdout
        assert "  Rows processed: 3\n" in finished.stdout
        assert "  Records discarded by the source (not processed): 2\n" in finished.stdout
    else:
        [closing] = [json.loads(line) for line in finished.stdout.splitlines() if '"run_completed"' in line]
        report = json.loads(finished.stdout[finished.stdout.rindex("\n{\n") :])["result"]
        assert closing["discarded_by_source"] == report["rows_discarded_by_source"] == 2


def test_a_resume_takes_a_row_without_a_guaranteed_column_as_the_run_did(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = Pipeline(tmp_path, monkeypatch)
    settings = yaml.safe_load(pipeline.settings.read_text())
    settings["sources"]["primary"] |= {"plugin": "json"}
    settings["sources"]["primary"]["options"] |= {
        "path": str(tmp_path / "input.jsonl"),
        "format": "jsonl",
        "schema": {"mode": "observed", "guaranteed_fields": ["amount"]},
    }
    pipeline.settings.write_text(yaml.dump(settings))
    rows = [{"id": 0}, {"id": 1, "amount": 10}, {"id": 2, "amount": 20}, {"id": 3, "amount": 30}, {"id": 4}]
    (tmp_path / "input.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    pipeline.signal = signal.SIGTERM

    stopped = pipeline.command("run", "--execute")
    finished = pipeline.command("resume", pipeline.run_id(), "--execute")

    assert (stopped.status, finished.status) == (RunStatus.INTERRUPTED, RunStatus.COMPLETED), finished.stdout
    assert finished.written == [1, 2, 3]
    assert " | 2 discarded by the source | " in finished.stdout


@pytest.mark.parametrize("output_format", ["console", "json"])
def test_a_resume_names_the_quarantined_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_format: str) -> None:
    pipeline = Pipeline(tmp_path, monkeypatch)
    (tmp_path / "input.csv").write_text("id,amount\n1,10\n2,20\n3,30\nfour,40\n")
    # A row that its source discards never enters the pipeline; one that it sends to an output is quarantined there.
    settings = yaml.safe_load(pipeline.settings.read_text())
    settings["sources"]["primary"]["options"]["on_validation_failure"] = "rejects"
    settings["sinks"]["rejects"] = settings["sinks"]["output"] | {
        "options": settings["sinks"]["output"]["options"] | {"path": str(tmp_path / "rejects.jsonl")}
    }
    pipeline.settings.write_text(yaml.dump(settings))
    pipeline.signal = signal.SIGTERM
    assert pipeline.command("run", "--execute").status is RunStatus.INTERRUPTED

    finished = pipeline.command("resume", pipeline.run_id(), "--execute", "--format", output_format)

    assert finished.status is RunStatus.COMPLETED_WITH_FAILURES, finished.stdout
    if output_format == "console":
        closing = finished.stdout.split("Resume complete:")[1]
        assert "  Rows processed: 4\n  Rows succeeded: 3\n  Rows failed: 1\n" in closing
        assert "  Rows quarantined (part of the failed): 1\n  Rows sent to a fallback output: 0\n" in closing
    else:
        result = json.loads(finished.stdout[finished.stdout.rindex("\n{\n") :])["result"]
        assert (result["rows_failed"], result["rows_quarantined"], result["rows_sent_to_fallback"]) == (1, 1, 0)
