"""Replay and verification of a quarantine with linked validation evidence."""

import json

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.plugins.sources.json_source import JSONSource
from tests.integration.pipeline import quarantine_resume_matrix as matrix


def _supply_native_value(monkeypatch, value):
    # JSON cannot express these native plugin values. Inject at the decoded
    # row boundary so the source still performs validation and records evidence.
    validate = JSONSource._validate_and_yield

    def validate_native(self, row, ctx, *, source_row_index, rest=None):
        if row["id"] == "invalid":
            row["n"] = value
        return (yield from validate(self, row, ctx, source_row_index=source_row_index, rest=rest))

    monkeypatch.setattr(JSONSource, "_validate_and_yield", validate_native)


def _run_and_check_quarantine(tmp_path, token, mode, original, *, snapshot=False, rejected_id="invalid"):
    data = '{"id":1,"n":0}\n{"id":' + json.dumps(rejected_id) + ',"n":' + token + '}\n{"id":2,"n":1}\n'
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    options = {"format": "jsonl", "schema": {"mode": "fixed", "fields": ["id: int", "n: int"]}, "snapshot_for_resume": snapshot}
    path = matrix.write_settings(tmp_path, matrix.QuarantineKind("input.jsonl", data, "json", options), url)
    settings = yaml.safe_load(path.read_text())
    settings["concurrency"] = {"max_workers": 1}
    path.write_text(yaml.safe_dump(settings))
    runner = CliRunner()
    args = ["--no-dotenv", "run", "-s", str(path), "--execute", "--format", "json"]
    live = runner.invoke(app, args)
    assert live.exit_code == 1, live.output
    summary = json.loads(live.output.splitlines()[-1])
    assert summary["status"] == "completed_with_failures"
    assert json.loads((tmp_path / "bad/bad.jsonl").read_text()) == {"id": rejected_id, "n": None}
    assert [json.loads(line) for line in (tmp_path / "out/out.jsonl").read_text().splitlines()] == [{"id": 1, "n": 0}, {"id": 2, "n": 1}]
    with LandscapeDB.from_url(url, create_tables=False) as db:
        (error,) = RecorderFactory.read_only(db).data_flow.get_validation_errors_for_run(summary["run_id"])
        assert error.row_id is not None
        assert original in json.loads(error.row_data_json)["__repr__"]
    settings.update(run_mode=mode, replay_from=summary["run_id"])
    path.write_text(yaml.safe_dump(settings))
    result = runner.invoke(app, args)
    assert result.exit_code == 4, result.output
    assert "payload hash mismatch or noncanonical evidence" in result.output


@pytest.mark.parametrize("snapshot", [False, True], ids=["stream", "snapshot"])
def test_json_numeric_overflow_quarantines_only_the_invalid_row(tmp_path, snapshot):
    _run_and_check_quarantine(tmp_path, "1e999", "replay", "inf", snapshot=snapshot, rejected_id=3)


@pytest.mark.parametrize("number,token", [(str(2**60), str(2**60)), ("nan", "null"), ("inf", "1e999")], ids=["bigint", "nan", "infinity"])
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_numeric_quarantine_validation_evidence(tmp_path, monkeypatch, number, token, mode):
    if number == "nan":
        _supply_native_value(monkeypatch, float("nan"))
    _run_and_check_quarantine(tmp_path, token, mode, number)


class _RejectedObject:
    pass


@pytest.mark.parametrize(
    "value,original",
    [({7}, "{7}"), ({3: "v"}, "{3: 'v'}"), (_RejectedObject(), "_RejectedObject"), ("\ud800", r"\ud800")],
    ids=["set", "integer-key", "custom-object", "surrogate"],
)
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_quarantine_with_unstorable_validation_evidence(tmp_path, monkeypatch, value, original, mode):
    _supply_native_value(monkeypatch, value)
    _run_and_check_quarantine(tmp_path, "null", mode, original)
