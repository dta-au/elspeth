"""A user's cancel between tail_b and tail_b2 must remain visible after a real CLI resume.

On the command line every stop is the host's and cuts no row: Ctrl-C and a
termination signal pause the run. A row is cut by a user's cancel, which the
Web gives. These tests give the run's stop that cause and use the command line
to read what the cancel left.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.coordination import StopCause
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    rows_table,
    runs_table,
    token_lineage_frames_table,
    token_outcomes_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.engine.orchestrator import shutdown
from elspeth.plugins.transforms.type_coerce import TypeCoerce
from elspeth.plugins.transforms.value_transform import ValueTransform
from elspeth.web.execution.discard_summary import load_discard_summaries_from_db
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins
from tests.helpers.stop_reads import is_look_of_a_write

_REASON = "cancelled_after_partial_work"
_DOCS = [{"id": 1, "value": 10, "items": [1, 2], "more": [7, 8]}]


@pytest.fixture(autouse=True)
def _the_stop_is_a_users_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutdown, "_the_host_stops", lambda: StopCause.USER)


_SETTINGS = """
sources:
  docs:
    plugin: json
    on_success: buffered
    options:
      path: @INPUT@
      format: jsonl
      on_validation_failure: discard
      schema: {mode: observed}
concurrency:
  max_workers: 1
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: @OUTPUT@
      format: jsonl
      schema: {mode: observed}
aggregations:
  - name: eof_buffer
    plugin: test_passthrough_identity_batch
    input: buffered
    on_success: fork_input
    on_error: discard
    trigger: {count: 100}
    output_mode: passthrough
    options:
      schema: {mode: observed}
gates:
  - name: outer_fork
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [outer_a, outer_b]
  - name: inner_fork
    input: stitched
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [inner_a1, inner_a2]
transforms:
  - name: explode
    plugin: json_explode
    input: outer_a
    on_success: page_in
    on_error: discard
    options:
      array_field: items
      output_field: item
      schema: {mode: observed}
  - name: lift
    plugin: value_transform
    input: page_in
    on_success: pages
    on_error: discard
    options:
      schema: {mode: observed}
      operations:
        - target: n
          expression: "row['item'] * 10"
  - name: mark_a1
    plugin: value_transform
    input: inner_a1
    on_success: in_a1
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: mark_a1, expression: "'a1'"}]
  - name: mark_a2
    plugin: value_transform
    input: inner_a2
    on_success: in_a2
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: mark_a2, expression: "'a2'"}]
  - name: tail_b
    plugin: value_transform
    input: outer_b
    on_success: b_1
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: tail_b, expression: "'b'"}]
  - name: tail_b2
    plugin: value_transform
    input: b_1
    on_success: b_out
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: tail_b2, expression: "'b2'"}]
collectors:
  - name: stitch
    plugin: batch_stats
    input: pages
    on_success: stitched
    options:
      value_field: n
      schema: {mode: observed}
scopes:
  - name: document_pages
    opener: explode
    closer: stitch
    policy: require_all
coalesce:
  - name: merge_inner
    branches: {inner_a1: in_a1, inner_a2: in_a2}
    policy: require_all
    merge: nested
  - name: merge_outer
    branches: {outer_a: merge_inner, outer_b: b_out}
    policy: require_all
    merge: nested
    on_success: out
"""


class _Window:
    """Count reads of the CLI's actual shutdown signal from the first value transform."""

    def __init__(self, stop_at: int | None = None) -> None:
        self.stop_at = stop_at
        self.reads = 0
        self.signal: threading.Event | None = None
        self.tail_return: int | None = None
        self.next_call: int | None = None

    def observe(self, frame: FrameType, event: str, arg: object) -> None:
        if event not in ("call", "return"):
            return
        code = frame.f_code
        if code.co_name == "process" and code is ValueTransform.process.__code__:
            target = frame.f_locals["self"].config["operations"][0]["target"]
            if self.signal is None:
                self.signal = frame.f_locals["ctx"].shutdown_event
            if target == "tail_b" and event == "return":
                self.tail_return = self.reads
            if target == "tail_b2" and event == "call":
                self.next_call = self.reads
        elif (
            event == "call"
            and code is threading.Event.is_set.__code__
            and self.signal is not None
            and frame.f_locals["self"] is self.signal
            and not is_look_of_a_write(frame.f_back)
        ):
            self.reads += 1
            if self.reads == self.stop_at:
                self.signal.set()


def _invoke(args: list[str], window: _Window, expected_exit: int) -> str:
    old_profile, old_threads = sys.getprofile(), threading.getprofile()
    try:
        threading.setprofile(window.observe)
        sys.setprofile(window.observe)
        result = CliRunner().invoke(app, args)
    finally:
        sys.setprofile(old_profile)
        threading.setprofile(old_threads)
    assert result.exit_code == expected_exit, (result.output, result.exception)
    if expected_exit == 4:
        assert "Traceback" not in result.output and "private-value" not in result.output
    return result.stdout


def _settings(root: Path, template: str = _SETTINGS, docs: Sequence[Mapping[str, object]] = _DOCS) -> tuple[str, list[str]]:
    root.mkdir()
    source = root / "docs.jsonl"
    source.write_text("".join(json.dumps(doc) + "\n" for doc in docs))
    url = f"sqlite:///{root / 'audit.db'}"
    settings = root / "settings.yaml"
    config = yaml.safe_load(template.replace("@INPUT@", str(source)).replace("@OUTPUT@", str(root / "out.jsonl")))
    config["landscape"] = {"url": url}
    config["checkpoint"] = {"enabled": True, "frequency": "every_row"}
    config["payload_store"] = {"backend": "filesystem", "base_path": str(root / "payloads")}
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    return url, ["--settings", str(settings)]


@pytest.mark.parametrize(
    ("mode", "corrupt"),
    [("console", False), ("json", False), ("console", True), ("json", True)],
    ids=["console", "json", "corrupt-console", "corrupt-json"],
)
def test_stop_cancelled_row_is_visible_after_resume(tmp_path: Path, mode: str, corrupt: bool, caplog: pytest.LogCaptureFixture) -> None:
    with passthrough_batch_plugins():
        # Calibrate the final shutdown read before the second transform starts.
        _, control_args = _settings(tmp_path / "control")
        control = _Window()
        _invoke(["run", *control_args, "--execute"], control, 0)
        assert len((tmp_path / "control" / "out.jsonl").read_text().splitlines()) == 1
        assert control.tail_return is not None and control.next_call is not None and control.tail_return < control.next_call

        url, args = _settings(tmp_path / "cut")
        args.extend(["--format", mode, "--execute"])
        cut = _Window(control.next_call)
        _invoke(["run", *args], cut, 3)
        assert cut.tail_return is not None and cut.tail_return < control.next_call <= cut.reads
        assert cut.next_call is None
        with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as conn:
            run_id, status = conn.execute(select(runs_table.c.run_id, runs_table.c.status)).one()
            assert status == "interrupted"
            row_id, position = conn.execute(
                select(rows_table.c.row_id, rows_table.c.source_row_index).where(rows_table.c.run_id == run_id)
            ).one()
            # Identify the cut token by its lineage and outcome independently of the error.
            token_id = conn.execute(
                select(tokens_table.c.token_id).where(
                    tokens_table.c.run_id == run_id,
                    tokens_table.c.row_id == row_id,
                    token_lineage_frames_table.c.run_id == run_id,
                    token_lineage_frames_table.c.token_id == tokens_table.c.token_id,
                    token_lineage_frames_table.c.member_key == "outer_b",
                    token_outcomes_table.c.run_id == run_id,
                    token_outcomes_table.c.token_id == tokens_table.c.token_id,
                    token_outcomes_table.c.completed == 1,
                    token_outcomes_table.c.outcome == "failure",
                    token_outcomes_table.c.path == "quarantined_at_source",
                )
            ).scalar_one()
            node_id, details = conn.execute(
                select(transform_errors_table.c.transform_id, transform_errors_table.c.error_details_json).where(
                    transform_errors_table.c.run_id == run_id, transform_errors_table.c.token_id == token_id
                )
            ).one()
            assert json.loads(details)["reason"] == _REASON

        if corrupt:
            with LandscapeDB.from_url(url, create_tables=False) as db, db.write_connection() as conn:
                conn.execute(
                    transform_errors_table.update()
                    .where(transform_errors_table.c.token_id == token_id)
                    .values(error_details_json='{"error":"private-value"}')
                )
            caplog.clear()
        resumed = _Window()
        stdout = _invoke(["resume", run_id, *args], resumed, 4 if corrupt else 1)
        assert resumed.tail_return is None and resumed.next_call is None
        output = tmp_path / "cut" / "out.jsonl"
        assert not output.exists() or not output.read_text().strip()

    with LandscapeDB.from_url(url, create_tables=False) as db:
        with db.read_only_connection() as conn:
            assert conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == run_id)).scalar_one() == "completed_with_failures"
        if corrupt:
            message = "Invalid transform failure details in the audit record."
            assert any(r.levelno == logging.ERROR and run_id in r.getMessage() and message in r.getMessage() for r in caplog.records)
            for forbidden in ("private-value", "Traceback", "Source row index"):
                assert forbidden not in stdout and forbidden not in caplog.text
            if mode == "console":
                block = stdout.split("Resume complete:")[1]
                assert block.index("Status: completed_with_failures") < block.index(f"Rows not completed: cannot be listed — {message}")
            else:
                lines = stdout.splitlines()
                result = json.loads("\n".join(lines[lines.index("{") :]))["result"]
                assert result["status"] == "completed_with_failures" and result["rows_failed"] == 2
                assert result["exit_code"] == 4
                assert result["rows_not_completed_total"] == result["rows_failed"] == 2 and result["rows_not_completed"] == []
                assert result["rows_not_completed_error"] == {"error_type": "AuditIntegrityError", "message": message}
            return
        summary = load_discard_summaries_from_db(db, [run_id])[run_id]

    assert "shutdown requested before transform admission" not in stdout
    if mode == "console":
        block = stdout.split("Resume complete:")[1]
        assert "Rows not completed" in block
        assert f"Source row index {position} ({row_id}) at {node_id}" in block
        assert "Stopped during shutdown after an earlier step ran" in block
        assert "not retried" in block
    else:
        # Progress events are single lines before the indented completion object.
        lines = stdout.splitlines()
        result = json.loads("\n".join(lines[lines.index("{") :]))["result"]
        assert result["rows_not_completed_total"] == result["rows_failed"] == 2
        # The cancelled token and its sibling at the failed outer coalesce share a source position.
        rows = result["rows_not_completed"]
        assert len(rows) == 2 and {row["reason"] for row in rows} == {_REASON, "unrouted"}
        assert {"row_id": row_id, "source_row_index": position, "token_id": token_id, "node_id": node_id, "reason": _REASON} in rows
        assert len({row["token_id"] for row in rows}) == 2

    assert summary.transform_errors == 1
    [stage] = summary.model_dump(mode="json")["stages"]
    assert stage["node_id"] == node_id
    assert stage["reason"] == _REASON
    assert "Stopped during shutdown after an earlier step ran" in stage["reason_text"]
    assert stage["rows"] == [{"row_id": row_id, "source_row_index": position, "token_id": token_id}]
    assert "shutdown requested before transform admission" not in summary.model_dump_json()


_COERCE_SETTINGS = """
sources:
  docs:
    plugin: json
    on_success: batch_in
    options: {path: @INPUT@, format: jsonl, schema: {mode: observed}, on_validation_failure: discard}
aggregations:
  - name: exhaust_source
    plugin: test_passthrough_identity_batch
    input: batch_in
    on_success: coerce_in
    on_error: discard
    trigger: {count: 100}
    output_mode: passthrough
    options:
      schema: {mode: observed}
transforms:
  - name: coerce
    plugin: type_coerce
    input: coerce_in
    on_success: mark_in
    on_error: discard
    options:
      schema: {mode: observed}
      conversions: [{field: score, to: int}]
  - name: mark
    plugin: value_transform
    input: mark_in
    on_success: out
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: marked, expression: "row['score'] + 1"}]
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options: {path: @OUTPUT@, format: jsonl, schema: {mode: observed}}
"""


@pytest.mark.parametrize("mode", ["console", "json"])
def test_a_row_cut_after_the_listed_rows_is_counted_by_its_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Five earlier failures fill the list; the counts still name the rows a stop cut, in every ending."""
    stop_after = {5, 6}
    process = TypeCoerce.process

    def stopping_process(self: TypeCoerce, row: Any, ctx: Any) -> Any:
        result = process(self, row, ctx)
        if row["id"] in stop_after:
            stop_after.remove(row["id"])
            ctx.shutdown_event.set()
        return result

    monkeypatch.setattr(TypeCoerce, "process", stopping_process)
    url, args = _settings(tmp_path / "run", _COERCE_SETTINGS, [{"id": i, "score": "bad" if i < 5 else "1"} for i in range(8)])
    args.extend(["--format", mode, "--execute"])

    def report(command: list[str], exit_code: int) -> tuple[str, dict[str, Any]]:
        result = CliRunner().invoke(app, command)
        assert result.exit_code == exit_code, (result.output, result.exception)
        if mode == "console":
            return result.stdout, {}
        lines = result.stdout.splitlines()
        if exit_code == 3:
            event = json.loads(lines[-1])
            assert event["event"] == "interrupted"
            return result.stdout, event
        return result.stdout, json.loads("\n".join(lines[lines.index("{") :]))["result"]

    def assert_counts(ending: str, stdout: str, fields: dict[str, Any], cut_rows: int) -> None:
        with LandscapeDB.from_url(url, create_tables=False) as db:
            [summary] = load_discard_summaries_from_db(db, [run_id_in(db)]).values()
        stages = [stage for stage in summary.model_dump(mode="json")["stages"] if stage["stage"] == "transform_validation"]
        assert sorted((stage["reason"], stage["count"]) for stage in stages) == [(_REASON, cut_rows), ("type_mismatch", 5)]
        if mode == "json":
            assert fields["rows_not_completed_total"] == 5 + cut_rows
            assert [row["source_row_index"] for row in fields["rows_not_completed"]] == [0, 1, 2, 3, 4]
            assert fields["rows_not_completed_by_reason"] == [
                {"node_id": stage["node_id"], "reason": stage["reason"], "count": stage["count"]} for stage in stages
            ]
            return
        block = stdout.split(ending)[1]
        assert f"showing 5 of {5 + cut_rows} transform failures" in block
        for stage in stages:
            assert f"  {stage['count']} at {stage['node_id']} — {stage['reason_text']}\n" in block

    def run_id_in(db: LandscapeDB) -> str:
        with db.read_only_connection() as conn:
            return str(conn.execute(select(runs_table.c.run_id)).scalar_one())

    with passthrough_batch_plugins():
        assert_counts("Pipeline interrupted after", *report(["run", *args], 3), cut_rows=1)
        with LandscapeDB.from_url(url, create_tables=False) as db:
            run_id = run_id_in(db)
        assert_counts("Resume interrupted after", *report(["resume", run_id, *args], 3), cut_rows=2)
        assert_counts("Resume complete:", *report(["resume", run_id, *args], 1), cut_rows=2)
    assert len((tmp_path / "run" / "out.jsonl").read_text().splitlines()) == 1
