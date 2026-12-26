"""The CLI accounts for each failed result once, wherever it failed."""

from __future__ import annotations

import json
import signal
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update

from elspeth import cli
from elspeth.cli import app
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.transform_failures import CompletionSummary
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, rows_table, tokens_table
from elspeth.engine.executors import sink
from tests.integration.cli.test_a_row_that_does_not_fit_its_output import _OBSERVED, _VALUE, _run, _settings, runner
from tests.integration.cli.test_a_row_that_failed_at_a_step_stays_failed import _event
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


@pytest.mark.parametrize("change", ["words", "missing", "unknown"])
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
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=json.dumps(error)))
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
