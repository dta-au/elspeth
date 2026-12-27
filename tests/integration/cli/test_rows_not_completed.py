"""The CLI accounts for each failed result once, wherever it failed."""

from __future__ import annotations

import json
import signal
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from sqlalchemy import insert, select, update

from elspeth import cli
from elspeth.cli import app
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.transform_failures import CompletionSummary
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.completion_failures import read_completion_failures
from elspeth.core.landscape.schema import node_states_table, rows_table, tokens_table
from elspeth.engine.executors import sink
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.type_coerce import TypeCoerce
from tests.integration.cli.test_a_row_that_does_not_fit_its_output import _OBSERVED, _VALUE, _run, _settings, runner
from tests.integration.cli.test_a_row_that_failed_at_a_step_stays_failed import _event
from tests.integration.cli.test_a_row_that_failed_at_a_step_stays_failed import _settings as step_settings
from tests.integration.cli.test_a_signal_names_the_cause_of_the_stop import Pipeline
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _errors_by_end
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _settings as source_settings
from tests.integration.cli.test_rows_no_output_can_hold import _die
from tests.integration.cli.test_rows_no_output_can_hold import _settings as csv_settings


def _numbers(root: Path, *, fallback: bool = False) -> Path:
    """An observed source leaves n open. Only the output requires an integer."""
    rows: list[dict[str, object]] = [{"id": 1, "n": None}, {"id": 2, "n": _VALUE}, {"id": 3, "n": 7}]
    declares: dict[str, object] = {"mode": "flexible", "fields": ["id: int", "n: int?"]}
    settings = _settings(root, rows, declares, fallback=_OBSERVED if fallback else None)
    config = yaml.safe_load(settings.read_text())
    config["sinks"]["checked_numbers"] = config["sinks"].pop("out")
    config["sources"]["rows"]["on_success"] = "checked_numbers"
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    return settings


@pytest.mark.parametrize("collector", [False, True], ids=["batch", "collector"])
def test_replicate_omits_the_middle_member_after_source_acceptance(tmp_path: Path, collector: bool) -> None:
    rows: list[dict[str, object]] = [{"id": 1, "copies": 1}, {"id": 2, "copies": 0}, {"id": 3, "copies": 2}]
    if collector:
        rows = [{"id": 1, "pages": [1, 0, 2]}]
    settings = _settings(tmp_path / "run", rows, _OBSERVED)
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["on_success"] = "work"
    options = {"schema": _OBSERVED, "copies_field": "copies"}
    step = {"name": "rep", "plugin": "batch_replicate", "on_success": "out", "options": options}
    if collector:
        config["concurrency"] = {"max_workers": 1}
        config["transforms"] = [
            {
                "name": "explode",
                "plugin": "json_explode",
                "input": "work",
                "on_success": "pages",
                "on_error": "discard",
                "options": {"array_field": "pages", "output_field": "copies", "schema": _OBSERVED},
            }
        ]
        config["collectors"] = [{**step, "input": "pages"}]
        config["scopes"] = [{"name": "document_pages", "opener": "explode", "closer": "rep", "policy": "require_all"}]
    else:
        config["aggregations"] = [{**step, "input": "work", "trigger": {"count": 3}, "output_mode": "transform", "on_error": "discard"}]
    settings.write_text(yaml.safe_dump(config, sort_keys=False))

    result = _run(settings, "--format", "json")

    assert result.exit_code == 1, result.output
    event = _event(result, "execution_result")
    assert event["rows_failed"] == event["rows_not_completed_total"] == 1
    [row] = event["rows_not_completed"]
    assert row["source_row_index"] == (0 if collector else 1)
    assert row["node_id"].startswith("collector_rep_" if collector else "aggregation_rep_")
    assert row["reason"] == "step_omitted_row"
    assert event["rows_not_completed_by_reason"] == [{"node_id": row["node_id"], "reason": "step_omitted_row", "count": 1}]


def test_a_row_that_failed_with_its_group_is_reported_at_the_collector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    process = TypeCoerce.process
    attempts = 0

    def retry_first_page(self: TypeCoerce, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        nonlocal attempts
        if row["copies"] == 1:
            attempts += 1
            if attempts <= 2:
                raise ConnectionError("transient")
        return process(self, row, ctx)

    monkeypatch.setattr(TypeCoerce, "process", retry_first_page)
    settings = _settings(tmp_path / "run", [{"id": 1, "pages": [1, "x"]}], _OBSERVED)
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["on_success"] = "work"
    config["concurrency"] = {"max_workers": 1}
    config["retry"] = {"max_attempts": 4, "initial_delay_seconds": 0.01, "max_delay_seconds": 0.1}
    config["transforms"] = [
        {
            "name": "explode",
            "plugin": "json_explode",
            "input": "work",
            "on_success": "pages",
            "on_error": "discard",
            "options": {"array_field": "pages", "output_field": "copies", "schema": _OBSERVED},
        },
        {
            "name": "convert",
            "plugin": "type_coerce",
            "input": "pages",
            "on_success": "ready",
            "on_error": "discard",
            "options": {"schema": _OBSERVED, "conversions": [{"field": "copies", "to": "int"}]},
        },
    ]
    options = {"schema": _OBSERVED, "copies_field": "copies"}
    config["collectors"] = [{"name": "rep", "plugin": "batch_replicate", "input": "ready", "on_success": "out", "options": options}]
    config["scopes"] = [{"name": "document_pages", "opener": "explode", "closer": "rep", "policy": "require_all"}]
    settings.write_text(yaml.safe_dump(config, sort_keys=False))

    result = _run(settings, "--format", "json")

    assert result.exit_code == 1, result.output
    assert attempts == 3
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == 2
    [member] = [row for row in event["rows_not_completed"] if row["reason"] == "unrouted"]
    assert member["node_id"].startswith("collector_rep_")
    [discarded] = [row for row in event["rows_not_completed"] if row["reason"] == "type_mismatch"]
    assert discarded["node_id"].startswith("transform_convert_")


def test_a_step_that_failed_again_on_retry_is_still_reported(tmp_path: Path) -> None:
    root = tmp_path / "run"
    result = _run(_numbers(root), "--format", "json")
    assert result.exit_code == 1, result.output
    run_id = _event(result, "execution_result")["run_id"]
    states = node_states_table.c
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db, db.write_connection() as conn:
        first = conn.execute(select(node_states_table).where(states.status == "failed")).mappings().one()
        error = json.loads(first["error_json"])
        error["context"]["diversion_kind"] = "output_encoding_failed"
        conn.execute(
            insert(node_states_table).values(
                {**first, "state_id": "retry", "attempt": first["attempt"] + 1, "error_json": json.dumps(error)}
            )
        )
        report = read_completion_failures(conn, run_id)
    assert report.error is None
    assert report.counts == {(first["node_id"], "output_encoding_failed"): 1}


def test_gate_keeps_its_failure_when_the_error_output_refuses_the_row(tmp_path: Path) -> None:
    result = _run(step_settings(tmp_path / "run", way="discard", failed_at="gate"), "--format", "json")
    assert result.exit_code == 1, result.output
    [row] = _event(result, "execution_result")["rows_not_completed"]
    assert row["node_id"].startswith("config_gate_work_")
    assert row["reason"] == "gate_evaluation_failed"


def test_an_earlier_output_attempt_can_have_a_later_clock(tmp_path: Path) -> None:
    root = tmp_path / "run"
    result = _run(_numbers(root), "--format", "json")
    assert result.exit_code == 1, result.output
    run_id = _event(result, "execution_result")["run_id"]
    states = node_states_table.c
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db, db.write_connection() as conn:
        refused = conn.execute(select(node_states_table).where(states.status == "failed")).mappings().one()
        conn.execute(update(node_states_table).where(states.state_id == refused["state_id"]).values(attempt=1))
        conn.execute(
            insert(node_states_table).values(
                {
                    **refused,
                    "state_id": "earlier",
                    "attempt": 0,
                    "claim_first_attempt": 0,
                    "completed_at": datetime(2099, 1, 1, tzinfo=UTC),
                    "error_json": '{"type":"OSError","exception":"interrupted"}',
                }
            )
        )
        report = read_completion_failures(conn, run_id)
    assert report.error is None
    assert report.counts == {(refused["node_id"], "output_type_mismatch"): 1}


def test_the_deeper_output_wins_even_over_a_later_primary_attempt(tmp_path: Path) -> None:
    root = tmp_path / "run"
    result = _run(csv_settings(root, ("plain", "日本")), "--format", "json")
    assert result.exit_code == 1, result.output
    run_id = _event(result, "execution_result")["run_id"]
    states = node_states_table.c
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db, db.write_connection() as conn:
        primary, fallback = conn.execute(
            select(states.state_id, states.node_id, states.attempt).where(states.status == "failed").order_by(states.step_index)
        ).all()
        assert primary.node_id.startswith("sink_out_") and fallback.node_id.startswith("sink_bad_")
        conn.execute(
            update(node_states_table)
            .where(states.state_id == primary.state_id)
            .values(attempt=fallback.attempt + 1, completed_at=datetime(2099, 1, 1, tzinfo=UTC))
        )
        report = read_completion_failures(conn, run_id)
    assert report.error is None
    assert report.counts == {(fallback.node_id, "output_encoding_failed"): 1}


@pytest.mark.parametrize("mode", ["console", "json"])
def test_a_refusal_names_the_output_and_the_reason(tmp_path: Path, mode: str) -> None:
    result = _run(_numbers(tmp_path / "run"), "--format", mode)

    assert result.exit_code == 1, result.output
    assert _VALUE not in result.stdout and "int_type" not in result.stdout
    if mode == "console":
        assert "Rows not completed (showing 1 of 1)" in result.stdout
        assert "Source row index 1" in result.stdout
        assert "at output checked_numbers — A value had the wrong type." in result.stdout
        return
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == event["rows_failed"] == _event(result, "run_completed")["failed"] == 1
    [row] = event["rows_not_completed"]
    assert row["source_row_index"] == 1
    assert row["node_id"].startswith("sink_checked_numbers_")
    assert row["output_name"] == "checked_numbers"
    assert row["reason"] == "output_type_mismatch"
    assert row["reason_text"] == "A value had the wrong type."
    assert event["rows_not_completed_by_reason"] == [
        {key: row[key] for key in ("node_id", "output_name", "reason", "reason_text")} | {"count": 1}
    ]


@pytest.mark.parametrize("change", ["words", "missing", "unknown", "duplicate"])
def test_the_last_refusal_is_read_by_exact_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """Even outside the sample, prose cannot change a kind or supply a missing one."""
    rows: list[dict[str, object]] = [{"n": None}]
    rows.extend({"n": _VALUE} for _ in range(6))
    settings = _settings(tmp_path / "run", rows, {"mode": "flexible", "fields": ["n: int?"]})
    read_completion = cli._completion_failures

    def change_record(db: LandscapeDB, run_id: str, status: RunStatus) -> CompletionSummary:
        states, tokens, source = node_states_table.c, tokens_table.c, rows_table.c
        with db.write_connection() as conn:
            state_id, text = conn.execute(
                select(states.state_id, states.error_json)
                .join(tokens_table, tokens.token_id == states.token_id)
                .join(rows_table, source.row_id == tokens.row_id)
                .where(states.run_id == run_id, states.status == "failed", source.source_row_index == 6)
            ).one()
            error = json.loads(text)
            assert error["type"] == "SinkDiscard"
            assert error["context"]["diversion_kind"] == "output_type_mismatch"
            error["exception"] = "Constraint violation: private-message"
            if change == "missing":
                del error["context"]["diversion_kind"]
            elif change == "unknown":
                error["context"]["diversion_kind"] = "output_type_mismatch-private"
            encoded = json.dumps(error)
            if change == "duplicate":
                encoded = '{"type":"SinkDiscard",' + encoded[1:]
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=encoded))
        return read_completion(db, run_id, status)

    monkeypatch.setattr(cli, "_completion_failures", change_record)
    result = _run(settings, "--format", "json")

    event = _event(result, "execution_result")
    assert "private" not in result.stdout
    assert event["rows_not_completed_total"] == event["rows_failed"] == 6
    if change == "words":
        assert result.exit_code == 1, result.output
        [group] = event["rows_not_completed_by_reason"]
        assert (group["reason"], group["count"]) == ("output_type_mismatch", 6)
    else:
        assert result.exit_code == 4, result.output
        assert event["rows_not_completed"] == event["rows_not_completed_by_reason"] == []
        assert event["rows_not_completed_error"] == {
            "error_type": "AuditIntegrityError",
            "message": "Invalid output failure details in the audit record.",
        }


@pytest.mark.parametrize("fallback", [False, True])
def test_only_mistyped_fields_leave_evidence(tmp_path: Path, fallback: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sink, "safe_validation_error_text", lambda exc, schema: "1 validation error: id: [missing]")
    root = tmp_path / "run"
    result = _run(_numbers(root, fallback=fallback), "--format", "json")
    assert result.exit_code == (0 if fallback else 1), result.output
    ends = _errors_by_end(root)
    assert ends["default_flow"] == [[], []]
    [[error]] = ends["sink_fallback_to_failsink" if fallback else "sink_discarded"]
    assert error["type"] == ("SinkDiversion" if fallback else "SinkDiscard")
    context = error["context"]
    assert isinstance(context, dict)
    assert context["diversion_kind"] == "output_type_mismatch"
    assert context["type_errors"] == [{"field": "n", "declared_by": None}]
    assert _VALUE not in json.dumps(context)


def test_accepted_rows_do_no_refusal_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("An accepted row entered refusal reporting")

    monkeypatch.setattr(sink, "schema_refusal", unexpected)
    monkeypatch.setattr(sink, "refusal_context", unexpected)
    root = tmp_path / "run"
    settings = _settings(root, [{"n": 1}], {"mode": "flexible", "fields": ["n: int"]})
    result = _run(settings, "--format", "json")
    assert result.exit_code == 0, result.output
    assert _errors_by_end(root) == {"default_flow": [[]]}


@pytest.mark.parametrize("step", ["transform", "gate"])
def test_the_step_and_output_share_one_list(tmp_path: Path, step: str) -> None:
    root = tmp_path / "run"
    settings = _numbers(root)
    config = yaml.safe_load(settings.read_text())
    config["sources"]["rows"]["on_success"] = "numbers"
    common = {"name": "work", "input": "numbers", "on_error": "discard"}
    if step == "transform":
        options = {"schema": _OBSERVED, "conversions": [{"field": "score", "to": "int"}]}
        config["transforms"] = [{**common, "plugin": "type_coerce", "on_success": "checked_numbers", "options": options}]
    else:
        routes = {"true": "checked_numbers", "false": "checked_numbers"}
        config["gates"] = [{**common, "condition": "row['score'] * 2 > 0", "routes": routes}]
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    rows = [{"id": 1, "n": None, "score": None}, {"id": 2, "n": _VALUE, "score": 2}, {"id": 3, "n": 7, "score": 3}]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    result = _run(settings, "--format", "json")

    assert result.exit_code == 1, result.output
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == event["rows_failed"] == 2
    first, second = event["rows_not_completed"]
    prefix, reason = ("transform_work_", "type_mismatch") if step == "transform" else ("config_gate_work_", "gate_evaluation_failed")
    assert first["source_row_index"] == 0 and first["node_id"].startswith(prefix) and first["reason"] == reason
    assert (second["source_row_index"], second["output_name"], second["reason"]) == (1, "checked_numbers", "output_type_mismatch")
    assert sorted((r["reason"], r["count"]) for r in event["rows_not_completed_by_reason"]) == sorted(
        [(first["reason"], 1), ("output_type_mismatch", 1)]
    )


def test_resume_counts_the_retried_discard_once(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _numbers(root)
    run_id = _die(root, settings, point="before_discard_is_recorded", nth=1)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])

    assert resumed.exit_code == 1, resumed.output
    lines = resumed.stdout.splitlines()
    result = json.loads("\n".join(lines[lines.index("{") :]))["result"]
    assert result["rows_not_completed_total"] == result["rows_failed"] == 1
    [row] = result["rows_not_completed"]
    [group] = result["rows_not_completed_by_reason"]
    assert (row["source_row_index"], row["output_name"], row["reason"], group["count"]) == (1, "checked_numbers", "output_type_mismatch", 1)


@pytest.mark.parametrize(
    ("point", "reason"),
    [("after_finalize_before_response", "output_rejected"), ("before_discard_is_recorded", "output_encoding_failed")],
)
def test_a_discard_cut_preserves_only_the_kind_already_recorded(tmp_path: Path, point: str, reason: str) -> None:
    root = tmp_path / "run"
    settings = csv_settings(root, ("plain", "Łódź"), fallback=None)
    run_id = _die(root, settings, point=point, nth=1)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", "json"])

    assert resumed.exit_code == 1, resumed.output
    lines = resumed.stdout.splitlines()
    result = json.loads("\n".join(lines[lines.index("{") :]))["result"]
    assert result["rows_not_completed_total"] == result["rows_failed"] == 1
    [row] = result["rows_not_completed"]
    assert (row["source_row_index"], row["output_name"], row["reason"]) == (1, "out", reason)
    [[error]] = _errors_by_end(root)["sink_discarded"]
    context = error["context"]
    assert isinstance(context, dict)
    assert context["diversion_kind"] == reason
    assert "type_errors" not in context


def test_interruption_lists_the_discard_but_not_the_waiting_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = Pipeline(tmp_path, monkeypatch)
    config = yaml.safe_load(pipeline.settings.read_text())
    source = tmp_path / "input.jsonl"
    source.write_text('{"id":1,"amount":"bad"}\n{"id":2,"amount":"two"}\n{"id":3,"amount":"three"}\n')
    config["sources"]["primary"]["plugin"] = "json"
    config["sources"]["primary"]["options"].update(path=str(source), format="jsonl", schema=_OBSERVED)
    config["sinks"]["output"]["options"]["schema"] = {"mode": "flexible", "fields": ["amount: int"]}
    pipeline.settings.write_text(yaml.safe_dump(config))
    pipeline.signal = signal.SIGINT

    stopped = pipeline.command("run", "--execute", "--format", "json")

    assert stopped.exit_code == 3, stopped.stdout
    event = json.loads(stopped.stdout.splitlines()[-1])
    assert event["event"] == "interrupted" and event["rows_waiting_for_resume"] == 1
    assert event["rows_not_completed_total"] == event["rows_failed"] == 1
    [row] = event["rows_not_completed"]
    assert (row["source_row_index"], row["output_name"], row["reason"]) == (0, "output", "output_type_mismatch")


def test_an_accepted_fallback_is_absent_even_beside_failures(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _numbers(root, fallback=True)
    config = yaml.safe_load(settings.read_text())
    config["sinks"]["fallback"]["options"]["schema"] = {"mode": "observed", "required_fields": ["id"]}
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    with (root / "in.jsonl").open("a") as stream:
        stream.write('{"n": 4}\n')

    result = _run(settings, "--format", "json")

    assert result.exit_code == 1, result.output
    assert _event(result, "run_completed")["sent_to_fallback"] == 1
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == event["rows_failed"] == 1
    [row] = event["rows_not_completed"]
    assert (row["source_row_index"], row["output_name"], row["reason"]) == (3, "fallback", "output_missing_field")


def test_source_quarantines_still_count_on_a_fallback(tmp_path: Path) -> None:
    result = _run(source_settings(tmp_path / "run", "json", fallback=_OBSERVED), "--format", "json")

    assert result.exit_code == 1, result.output
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == event["rows_failed"] == _event(result, "run_completed")["quarantined"] == 3
    assert [row["source_row_index"] for row in event["rows_not_completed"]] == [1, 2, 3]
    [group] = event["rows_not_completed_by_reason"]
    assert (group["reason"], group["count"]) == ("source_validation_failed", 3)


def test_counts_include_refusals_beyond_the_first_five(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [{"id": 0, "name": "plain"}]
    rows.extend({"id": i, "name": "Łódź"} for i in range(1, 7))
    rows.append({"name": "missing"})
    schema: dict[str, object] = {"mode": "observed", "required_fields": ["id"]}
    settings = _settings(tmp_path / "run", rows, schema, plugin="csv", encoding="ascii")

    result = _run(settings, "--format", "json")

    assert result.exit_code == 1, result.output
    event = _event(result, "execution_result")
    assert event["rows_not_completed_total"] == event["rows_failed"] == 7
    assert [row["source_row_index"] for row in event["rows_not_completed"]] == [1, 2, 3, 4, 5]
    assert [(group["reason"], group["count"]) for group in event["rows_not_completed_by_reason"]] == [
        ("output_encoding_failed", 6),
        ("output_missing_field", 1),
    ]
    assert "Łódź" not in json.dumps(event, ensure_ascii=False) and "UnicodeEncodeError" not in result.stdout
