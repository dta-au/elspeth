"""One row's error text never ends a run that keeps readable error reasons in a CSV file."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import inspect, select, text
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus, TerminalPath
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table, sink_effects_table, token_outcomes_table, token_work_items_table, tokens_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.transforms.passthrough import PassThrough
from tests.fixtures.base_classes import as_sink, as_source, as_transform, inject_write_failure
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline import quarantine_resume_matrix as matrix
from tests.integration.pipeline.orchestrator.test_quarantine_routing import QuarantineSource

_VALUE = "q7Zx9Lm2Vb4Nc6Kd8Rf1Tg3Yh5Uj0Wp"
_HOST = "files.example.test/report"
_CREDENTIAL_TEXTS = {
    "bearer": f"Upstream refused Authorization: Bearer {_VALUE}",
    "signature": f"GET https://{_HOST}?sig={_VALUE} answered 403",
    "userinfo": f"GET https://reader:{_VALUE}@{_HOST} answered 403",
    "query": f"GET https://{_HOST}?token={_VALUE} answered 403",
}
_UNREADABLE_ADDRESS = "GET http://[bad/x could not be parsed"
_ERROR_TEXTS = {**_CREDENTIAL_TEXTS, "unreadable-address": _UNREADABLE_ADDRESS}
_ORDINARY = "The upstream service answered 503."
_ORDINARY_COVERAGE_VALUE = "textCharacters"
_ORDINARY_ERROR_TOKEN = "ordinary-transform-token"
_MODES = [("include_error_reason", "error_reason"), ("include_disposition_reason", "disposition_reason")]


def _retention(target: Path, option: str) -> CSVSink:
    return inject_write_failure(
        CSVSink(
            {
                "path": str(target),
                "schema": {"mode": "observed"},
                "require_all_rows": True,
                "include_audit_context": True,
                option: True,
            }
        ),
        "discard",
    )


def _reject_rows(monkeypatch: pytest.MonkeyPatch, errors: dict[str, str | dict[str, Any]]) -> None:
    """Let the real passthrough step fail the named rows with the text a provider or driver gave it."""
    accept = PassThrough.process

    def process(self: PassThrough, row: Any, ctx: Any) -> TransformResult:
        name = row["id"]
        if name in errors:
            error = errors[name]
            return TransformResult.error(error if isinstance(error, dict) else {"reason": "api_error", "error": error})
        return accept(self, row, ctx)

    monkeypatch.setattr(PassThrough, "process", process)


def _run(source: QuarantineSource, sink: CSVSink, db: LandscapeDB, payloads: Path, *, on_error: str = "failed") -> tuple[Any, CollectSink]:
    step = PassThrough({"schema": {"mode": "observed"}})
    step.on_error = on_error
    delivered = CollectSink("default")
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(step)],
        sinks={"default": as_sink(delivered), "failed": as_sink(sink)},
    )
    result = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(payloads))
    return result, delivered


def _source(valid: list[str], rejected: list[tuple[str, str]]) -> QuarantineSource:
    return QuarantineSource(
        valid_rows=[{"id": name} for name in valid],
        quarantine_rows=[({"id": name}, reason) for name, reason in rejected],
        quarantine_destination="failed",
        on_validation_failure="failed",
    )


def _records(path: Path) -> dict[str, dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        records = list(csv.DictReader(stream))
    by_id = {json.loads(record["row_json"])["id"]: record for record in records}
    assert len(by_id) == len(records)
    return by_id


def _restored_reasons(db: LandscapeDB, payloads: Path, run_id: str, option: str) -> dict[str, str]:
    """The reasons recovery reads back from the store, checked against each write's recorded membership."""
    factory = RecorderFactory(db, payload_store=FilesystemPayloadStore(payloads))
    leader = CoordinationToken(run_id=run_id, worker_id="reader", leader_epoch=1)
    coordinator = SinkEffectCoordinator(factory=factory, worker_id=leader.worker_id, coordination_token=leader)
    reasons = {}
    for effect in factory.execution.sink_effects.get_effects_for_run(run_id):
        members = factory.execution.sink_effects.get_members(effect.effect_id)
        outcomes = factory.query.get_token_outcomes_for_tokens(run_id, tuple(member.token_id for member in members))
        if {outcome.path for outcome in outcomes} == {TerminalPath.DEFAULT_FLOW}:
            continue
        for member in coordinator._restore_routing_context_members(effect, members, **{option: True}):
            assert member.routing_context is not None
            reason = member.routing_context.error_reason or member.routing_context.disposition_reason
            assert reason is not None
            reasons[str(member.row["id"])] = reason.text
    return reasons


def _stored_texts(db: LandscapeDB, *, prefix: str = "") -> list[str]:
    """Every value of the audit database's tables, as text."""
    with db.connection() as conn:
        tables = [name for name in inspect(conn).get_table_names() if name.startswith(prefix)]
        assert tables
        return [str(value) for name in tables for row in conn.execute(text(f'SELECT * FROM "{name}"')) for value in row]


@pytest.mark.parametrize(("option", "column"), _MODES)
@pytest.mark.parametrize("reason", _ERROR_TEXTS.values(), ids=_ERROR_TEXTS)
def test_source_and_step_errors_hide_credentials_and_keep_ordinary_addresses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, option: str, column: str
) -> None:
    _reject_rows(monkeypatch, {"failed-step": reason})
    target = tmp_path / "failed.csv"
    source = _source(["good", "failed-step"], [("before", _ORDINARY), ("hidden", reason), ("after", _ORDINARY)])
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result, delivered = _run(source, _retention(target, option), db, tmp_path / "payloads")
        ledger = _stored_texts(db, prefix="sink_effect")
        restored = _restored_reasons(db, tmp_path / "payloads", result.run_id, option)
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert delivered.results == [{"id": "good"}]
    records = _records(target)
    assert set(records) == {"failed-step", "before", "hidden", "after"}
    assert records["before"][column] == records["after"][column] == _ORDINARY
    expected = reason if reason == _UNREADABLE_ADDRESS else REDACTED_SECRET_TEXT
    assert records["hidden"][column] == expected
    assert (records["hidden"]["outcome"], records["hidden"]["path"]) == ("failure", "quarantined_at_source")
    assert records["hidden"]["error_hash"] == compute_error_hash(reason)
    assert json.loads(records["failed-step"][column]) == {"error": expected, "reason": "api_error"}
    assert restored == {name: record[column] for name, record in records.items()}
    assert _VALUE.encode() not in target.read_bytes()
    assert ledger and not [value for value in ledger if _VALUE in value]
    if reason != _UNREADABLE_ADDRESS:
        assert reason.encode() not in target.read_bytes()
        assert not [value for value in ledger if reason in value]


@pytest.mark.parametrize("name", _CREDENTIAL_TEXTS)
def test_a_credential_in_a_step_error_is_in_neither_the_output_nor_the_audit_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _reject_rows(monkeypatch, {"hidden": _CREDENTIAL_TEXTS[name], "ordinary": _ORDINARY})
    target = tmp_path / "failed.csv"
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result, delivered = _run(
            _source(["first", "hidden", "ordinary", "last"], []), _retention(target, "include_error_reason"), db, tmp_path / "payloads"
        )
        stored = _stored_texts(db)
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert delivered.results == [{"id": "first"}, {"id": "last"}]
    records = _records(target)
    assert {row: json.loads(record["error_reason"]) for row, record in records.items()} == {
        "hidden": {"error": REDACTED_SECRET_TEXT, "reason": "api_error"},
        "ordinary": {"error": _ORDINARY, "reason": "api_error"},
    }
    # The ordinary text is the control: this scan finds what the store holds.
    assert [value for value in stored if _ORDINARY in value]
    assert not [value for value in stored if _VALUE in value]
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert target in files and tmp_path / "audit.db" in files
    assert not [path for path in files if _VALUE.encode() in path.read_bytes()]


def test_step_error_keeps_ordinary_values_under_secret_like_field_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reason = {
        "reason": "guardrail_partial_coverage",
        "coverage_key": _ORDINARY_COVERAGE_VALUE,
        "token": _ORDINARY_ERROR_TOKEN,
    }
    _reject_rows(monkeypatch, {"failed-step": reason})
    target = tmp_path / "rows.csv"
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result, delivered = _run(
            _source(["kept", "failed-step"], []), _retention(target, "include_error_reason"), db, tmp_path / "payloads"
        )
        stored = "\n".join(_stored_texts(db))
    recorded = json.loads(_records(target)["failed-step"]["error_reason"])
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert delivered.results == [{"id": "kept"}]
    for field, value in (("coverage_key", _ORDINARY_COVERAGE_VALUE), ("token", _ORDINARY_ERROR_TOKEN)):
        assert recorded[field] == value
        assert value in stored


@pytest.mark.parametrize("recorded", [REDACTED_SECRET_TEXT, "{'_redaction_status': 'credential_scrub_failure'}"])
def test_a_reason_recorded_as_redacted_is_written_as_recorded(tmp_path: Path, recorded: str) -> None:
    target = tmp_path / "failed.csv"
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result, delivered = _run(
            _source(["good"], [("bad", recorded)]), _retention(target, "include_error_reason"), db, tmp_path / "payloads"
        )
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert delivered.results == [{"id": "good"}]
    assert _records(target)["bad"]["error_reason"] == recorded


@pytest.mark.parametrize("cut_in_address", [True, False], ids=["cut-in-address", "cut-in-words"])
def test_a_cut_of_a_long_reason_never_ends_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut_in_address: bool) -> None:
    """The display limit can cut an address where the URL parser rejects the rest."""
    address = "https://[2001:db8::1]/a"
    prefix = '{"error":"'
    reason = "x" * (2036 - len(prefix) - 14) + " " + address + " " + "y" * 200 if cut_in_address else "x " * 1500
    _reject_rows(monkeypatch, {"bad": reason})
    target = tmp_path / "failed.csv"
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result, delivered = _run(_source(["bad", "good"], []), _retention(target, "include_error_reason"), db, tmp_path / "payloads")
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert delivered.results == [{"id": "good"}]
    shown = _records(target)["bad"]["error_reason"]
    assert shown == (prefix + reason)[:2036] + " [truncated]"


def _write_settings(tmp_path: Path, db_url: str) -> Path:
    tmp_path.mkdir()
    rows = [
        {"id": "first", "n": 1},
        {"id": "hidden", "n": 2},
        {"id": "rejected", "n": "x"},
        {"id": "address", "n": 3},
        {"id": "last", "n": 4},
    ]
    kind = matrix.QuarantineKind(
        "input.jsonl",
        "".join(json.dumps(row) + "\n" for row in rows),
        "json",
        {"format": "jsonl", "schema": {"mode": "fixed", "fields": ["id: str", "n: int"]}},
    )
    path = matrix.write_settings(tmp_path, kind, db_url)
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    settings["sources"]["src"]["on_success"] = "read"
    settings["transforms"] = [
        {
            "name": "step",
            "plugin": "passthrough",
            "input": "read",
            "on_success": "out",
            "on_error": "bad",
            "options": {"schema": {"mode": "observed"}},
        }
    ]
    settings["sinks"]["bad"] = {
        "plugin": "csv",
        "on_write_failure": "discard",
        "options": {
            "path": str(tmp_path / "bad" / "bad.csv"),
            "schema": {"mode": "observed"},
            "require_all_rows": True,
            "include_audit_context": True,
            "include_error_reason": True,
        },
    }
    settings["concurrency"] = {"max_workers": 1}
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    return path


def _outputs(root: Path) -> tuple[list[dict[str, str]], str]:
    """Both files, without the identities each run mints for itself."""
    records = [
        {key: value for key, value in record.items() if key not in ("run_id", "row_id", "token_id")}
        for record in _records(root / "bad" / "bad.csv").values()
    ]
    return records, (root / "out" / "out.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("window", matrix.WINDOWS)
def test_a_resumed_run_and_its_replay_agree_with_an_uninterrupted_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: str) -> None:
    _reject_rows(monkeypatch, {"hidden": _CREDENTIAL_TEXTS["bearer"], "address": _UNREADABLE_ADDRESS})
    whole, cut = tmp_path / "whole", tmp_path / "cut"
    settings = _write_settings(whole, f"sqlite:///{whole / 'audit.db'}")
    uninterrupted = CliRunner().invoke(app, ["run", "-s", str(settings), "--execute"])
    assert uninterrupted.exit_code == 1, uninterrupted.output  # completed with failures
    records, delivered = _outputs(whole)
    assert [json.loads(line)["id"] for line in delivered.splitlines()] == ["first", "last"]
    assert {json.loads(record["row_json"])["id"] for record in records} == {"hidden", "rejected", "address"}

    url = f"sqlite:///{cut / 'audit.db'}"
    settings = _write_settings(cut, url)
    matrix.crash_run(settings, url, matrix.WINDOWS[window], process_death=False, monkeypatch=monkeypatch)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        run_id = matrix.run_id_of(db)
        matrix.lapse_crashed_leases(db, run_id, seat=False)
        resumed = matrix.resume(settings, run_id)
        assert "Traceback" not in resumed.output, resumed.output
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.COMPLETED_WITH_FAILURES.value, resumed.output
            tokens = conn.execute(select(tokens_table.c.token_id)).scalars().all()
            outcomes = conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars().all()
            assert sorted(outcomes) == sorted(tokens)
            assert set(conn.execute(select(token_work_items_table.c.status)).scalars()) == {TokenWorkStatus.TERMINAL.value}
            assert set(conn.execute(select(sink_effects_table.c.state)).scalars()) == {"finalized"}
    assert _outputs(cut) == (records, delivered)

    published = (cut / "bad" / "bad.csv").read_bytes()
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config.update(run_mode="replay", replay_from=run_id)
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    replayed = CliRunner().invoke(app, ["run", "-s", str(settings), "--execute", "--format", "json"])
    assert json.loads(replayed.output.strip().splitlines()[-1])["status"] == RunStatus.COMPLETED_WITH_FAILURES.value, replayed.output
    assert (cut / "bad" / "bad.csv").read_bytes() == published
