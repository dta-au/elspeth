"""A source that stops before the end of its input says so, and the run does not end as completed.

The rows that were read are written. The closing line, the JSON events and the
exit code say that the rest is missing, also if the source discards what it
refuses. Everything runs through the command line and is read back from the
audit database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from click.testing import Result
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.sink_effects import RestrictedSinkEffectContext, SinkEffectCommitResult, SinkEffectPlan
from elspeth.contracts.source_end import SourceReading
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.landscape.database import LandscapeDB
from elspeth.engine.orchestrator import source_replay
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sources.llm import LLMSource
from elspeth.plugins.transforms.llm.provider import FinishReason, LLMQueryResult
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.schemas import _check_status_accounting_invariant
from tests.fixtures.landscape import expire_lease, expire_sink_effect_lease
from tests.unit.plugins.sources.llm.conftest import FakeProvider

_ROWS = [f"{number},name{number},x\n" for number in range(1, 41)]
_CSV = "id,name,v\n" + "".join(_ROWS)
_REST = "Reading stopped there; the rest was not read."


def _csv_with(row_11: str) -> bytes:
    return ("id,name,v\n" + "".join([*_ROWS[:10], row_11, *_ROWS[11:]])).encode()


def _shifted(content: str, before: str) -> bytes:
    """One stray byte in a UTF-16 file: every character after it is misread."""
    encoded, marker = content.encode("utf-16-le"), before.encode("utf-16-le")
    position = encoded.index(marker)
    return encoded[:position] + b"Z" + encoded[position:]


_ITEMS = [{"id": number} for number in range(1, 41)]
_LINES = "".join(json.dumps(item) + "\n" for item in _ITEMS)
_TEXT = "".join(f"line {number}\n" for number in range(1, 41))

# name: (plugin, content, options, rows that are written, what the reason names)
_CASES: dict[str, tuple[str, bytes, dict[str, Any], int, str]] = {
    "a quote that is never closed": ("csv", _csv_with('11,"open,x\n'), {}, 10, "starts at line 12"),
    "text after a closing quote": ("csv", _csv_with('11,"He" said,x\n'), {}, 10, "line 12"),
    "an open quote in the skipped lines": ("csv", b'"open\n' + _CSV.encode(), {"skip_rows": 1}, 0, "starts at line 1"),
    "an open quote in the header": ("csv", b'"id,name\n1,a\n', {}, 0, "starts at line 1"),
    "a bad byte in the header": ("csv", _CSV.encode().replace(b"id,name", b"id,na\xffme"), {}, 0, "line 1"),
    "two headers with one name": ("csv", _CSV.replace("id,name,v", "id,id,v").encode(), {}, 0, "header"),
    "csv with a stray byte in UTF-16": ("csv", _shifted(_CSV, "11,name11,"), {"encoding": "utf-16-le"}, 10, "line 12"),
    "csv in UTF-16 without a byte-order mark": ("csv", _CSV.encode("utf-16-le"), {"encoding": "utf-16"}, 0, "utf-16"),
    "csv with a missing HZ closing mark": ("csv", "v\na\n中\nc\n".encode("hz").replace(b"~}", b""), {"encoding": "hz"}, 1, "line 3"),
    "a JSON document that is cut off": ("json", json.dumps(_ITEMS).encode()[:-20], {}, 0, "JSON"),
    "a bad byte in a JSON document": ("json", json.dumps(_ITEMS).encode().replace(b'{"id": 11}', b'{"id": "\xff"}'), {}, 0, "utf-8"),
    "a JSON document without the data key": ("json", json.dumps({"other": _ITEMS}).encode(), {"data_key": "rows"}, 0, "data_key"),
    "JSON lines with a stray byte in UTF-16": (
        "json",
        _shifted(_LINES, '{"id": 11}'),
        {"format": "jsonl", "encoding": "utf-16-le"},
        10,
        "line 11",
    ),
    "csv in UTF-16 with the other byte order": ("csv", _CSV.encode("utf-16-le"), {"encoding": "utf-16-be"}, 0, "no line end was found"),
    "csv with a last part in the other byte order": (
        "csv",
        ("id,name,v\n" + "".join(_ROWS[:10])).encode("utf-16-le") + "".join(_ROWS[10:]).encode("utf-16-be"),
        {"encoding": "utf-16-le"},
        10,
        "from line 12 to the end",
    ),
    "text with a stray byte in UTF-16": ("text", _shifted(_TEXT, "line 11\n"), {"encoding": "utf-16-le", "column": "line"}, 10, "line 11"),
    "text in UTF-16 without a byte-order mark": (
        "text",
        _TEXT.encode("utf-16-le"),
        {"encoding": "utf-16", "column": "line"},
        0,
        "utf-16",
    ),
}


def _source(root: Path, name: str, plugin: str, content: bytes, options: dict[str, Any], rejects: str = "discard") -> dict[str, Any]:
    path = root / f"{name}.{plugin}"
    path.write_bytes(content)
    common = {"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": rejects}
    return {"plugin": plugin, "on_success": "out", "options": common | options}


def _settings(root: Path, sources: dict[str, Any], **extra: Any) -> Path:
    def output(name: str) -> dict[str, Any]:
        options = {"path": str(root / f"{name}.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}}
        return {"plugin": "json", "on_write_failure": "discard", "options": options}

    names = {"out"} | {source["options"]["on_validation_failure"] for source in sources.values()} - {"discard"}
    settings = root / "settings.yaml"
    document = {
        "sources": sources,
        "sinks": {name: output(name) for name in sorted(names)},
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
    }
    settings.write_text(yaml.safe_dump(document | extra, sort_keys=False), encoding="utf-8")
    return settings


def _run(settings: Path, *arguments: str) -> Result:
    return CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(settings), "--execute", *arguments])


def _rows(root: Path, name: str = "out") -> list[dict[str, Any]]:
    path = root / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _query(root: Path, sql: str) -> list[tuple[Any, ...]]:
    engine = create_engine(f"sqlite:///{root / 'audit.db'}")
    try:
        with engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(sql))]
    finally:
        engine.dispose()


def _closing_lines(result: Result) -> str:
    return result.output[result.output.index(" Run ") :]


@pytest.mark.parametrize(
    ("case", "copied"),
    # The text source has no stored copy.
    [(case, copied) for case in _CASES for copied in (False, True) if not (copied and _CASES[case][0] == "text")],
)
def test_the_run_says_that_the_rest_was_not_read(tmp_path: Path, case: str, copied: bool) -> None:
    plugin, content, options, written, named = _CASES[case]
    if copied:
        options = options | {"snapshot_for_resume": True}

    result = _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", plugin, content, options)}))

    status, exit_code, stored = ("PARTIAL", 1, "completed_with_failures") if written else ("FAILED", 2, "failed")
    assert result.exit_code == exit_code, result.output
    assert len(_rows(tmp_path)) == written
    closing = _closing_lines(result)
    assert f"Run {status}: {written} rows processed" in closing
    assert "source 'primary' was not read to its end: " in closing
    assert named in closing
    assert _REST in closing
    ((state, reason),) = _query(
        tmp_path, "SELECT s.lifecycle_state, e.error FROM run_sources s JOIN validation_errors e ON e.error_id = s.cut_short_error_id"
    )
    assert state == "cut_short"
    assert reason in closing
    assert _query(tmp_path, "SELECT status FROM runs") == [(stored,)]


def test_the_sentence_holds_nothing_from_the_file(tmp_path: Path) -> None:
    content = _CSV.replace("id,name,v", "secret_column,secret_column,v").encode()

    result = _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", "csv", content, {})}))

    assert result.exit_code == 2, result.output
    assert "secret_column" not in result.output
    assert "secret_column" in _query(tmp_path, "SELECT row_data_json FROM validation_errors")[0][0]


def test_the_refused_record_still_goes_to_its_output(tmp_path: Path) -> None:
    source = _source(tmp_path, "in", "csv", _csv_with('11,"open,x\n'), {}, rejects="rejects")

    result = _run(_settings(tmp_path, {"primary": source}))

    assert result.exit_code == 1, result.output
    assert (len(_rows(tmp_path)), len(_rows(tmp_path, "rejects"))) == (10, 1)
    assert _REST in _closing_lines(result)


def test_no_good_row_is_a_failed_run_although_an_output_took_the_refusal(tmp_path: Path) -> None:
    source = _source(tmp_path, "in", "csv", b'"id,name\n1,a\n', {}, rejects="rejects")

    result = _run(_settings(tmp_path, {"primary": source}))

    assert result.exit_code == 2, result.output
    assert len(_rows(tmp_path, "rejects")) == 1


@pytest.mark.parametrize("order", [("cut", "whole"), ("whole", "cut")])
def test_the_other_source_is_read_and_the_run_is_partial(tmp_path: Path, order: tuple[str, str]) -> None:
    sources = {
        "cut": _source(tmp_path, "cut", "csv", _csv_with('11,"open,x\n'), {}),
        "whole": _source(tmp_path, "whole", "csv", _CSV.encode(), {}),
    }

    result = _run(_settings(tmp_path, {name: sources[name] for name in order}))

    assert result.exit_code == 1, result.output
    assert len(_rows(tmp_path)) == 50
    assert "source 'cut' was not read to its end: " in _closing_lines(result)
    assert "source 'whole'" not in _closing_lines(result)
    # The rows show that the sources were read in the order of the case.
    assert _query(
        tmp_path,
        "SELECT s.source_name FROM rows r JOIN run_sources s USING (source_node_id) WHERE ingest_sequence IN (0, 49) ORDER BY ingest_sequence",
    ) == [(name,) for name in order]
    assert dict(_query(tmp_path, "SELECT source_name, lifecycle_state FROM run_sources")) == {"cut": "cut_short", "whole": "exhausted"}


def _resume_settings(tmp_path: Path, name: str, first: dict[str, Any]) -> Path:
    sources = {
        name: first,
        "whole": _source(tmp_path, "whole", "csv", b"id\n1\n2\n3\n", {}) | {"on_success": "step"},
    }
    step = {
        "name": "copy",
        "plugin": "passthrough",
        "input": "step",
        "on_success": "out",
        "on_error": "discard",
        "options": {"schema": {"mode": "observed"}},
    }
    return _settings(tmp_path, sources, transforms=[step])


def _expire_failed_write_leases(tmp_path: Path) -> None:
    """Resume after the failed writer's leases lapse without waiting on the clock."""
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False) as db:
        for (effect_id,) in _query(tmp_path, "SELECT effect_id FROM sink_effects WHERE lease_owner IS NOT NULL"):
            expire_sink_effect_lease(db.engine, effect_id)
        for (item_id,) in _query(tmp_path, "SELECT work_item_id FROM token_work_items WHERE status = 'leased'"):
            expire_lease(db.engine, item_id)


@pytest.mark.parametrize(
    ("content", "state", "exit_code"),
    [(b"", "exhausted", 0), (b"id,na\xffme\n1,a\n", "cut_short", 1), (b"id,id\n1,a\n", "cut_short", 1)],
    ids=["empty", "damaged header", "duplicate header"],
)
def test_resume_after_a_failed_write_keeps_rows_from_the_other_source(tmp_path: Path, content: bytes, state: str, exit_code: int) -> None:
    settings = _resume_settings(tmp_path, "empty_or_cut", _source(tmp_path, "empty_or_cut", "csv", content, {}))
    with patch.object(JSONSink, "commit_effect", side_effect=OSError("output unavailable")) as write:
        failed = _run(settings)

    assert write.called and failed.exit_code != 0, failed.output
    assert _rows(tmp_path) == []
    assert dict(_query(tmp_path, "SELECT source_name, lifecycle_state FROM run_sources")) == {"empty_or_cut": state, "whole": "exhausted"}
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")
    _expire_failed_write_leases(tmp_path)
    resumed = CliRunner().invoke(app, ["--no-dotenv", "resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == exit_code, resumed.output
    assert sorted(row["id"] for row in _rows(tmp_path)) == ["1", "2", "3"]
    assert _query(tmp_path, "SELECT status FROM runs") == [("completed_with_failures" if exit_code else "completed",)]


@pytest.mark.parametrize(("rejects", "exit_code"), [("discard", 0), ("quarantine", 1)])
def test_resume_after_a_failed_write_keeps_csv_rows_when_the_llm_answer_was_refused(tmp_path: Path, rejects: str, exit_code: int) -> None:
    options = LLMSource.probe_config() | {
        "prompt_template": "Return a score.",
        "output_fields": [{"suffix": "score", "type": "integer"}],
        "on_validation_failure": rejects,
    }
    settings = _resume_settings(tmp_path, "candidate", {"plugin": "llm", "on_success": "out", "options": options})
    provider = FakeProvider(
        LLMQueryResult(
            content='{"score": "bad"}',
            usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
            model="served-model",
            finish_reason=FinishReason.STOP,
        )
    )
    commit = JSONSink.commit_effect
    attempts = 0

    def fail_output(sink: JSONSink, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        nonlocal attempts
        if plan.target == (tmp_path / "out.jsonl").as_uri():
            attempts += 1
            raise OSError("output unavailable")
        return commit(sink, plan, ctx)

    with patch.object(LLMSource, "_create_provider", return_value=provider):
        with patch.object(JSONSink, "commit_effect", fail_output):
            failed = _run(settings)

        assert attempts == 1 and failed.exit_code != 0, failed.output
        assert provider.calls == 1
        assert _rows(tmp_path) == []
        ((run_id, status),) = _query(tmp_path, "SELECT run_id, status FROM runs")
        assert status == "failed"
        assert dict(_query(tmp_path, "SELECT source_name, lifecycle_state FROM run_sources")) == {
            "candidate": "exhausted",
            "whole": "exhausted",
        }
        _expire_failed_write_leases(tmp_path)
        resumed = CliRunner().invoke(app, ["--no-dotenv", "resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == exit_code, resumed.output
    assert provider.calls == 1
    assert sorted(_rows(tmp_path), key=lambda row: row["id"]) == [{"id": "1"}, {"id": "2"}, {"id": "3"}]
    assert len(_rows(tmp_path, "quarantine")) == (1 if rejects == "quarantine" else 0)
    assert _query(tmp_path, "SELECT status FROM runs") == [("completed_with_failures" if exit_code else "completed",)]


def test_a_batch_that_waits_for_the_end_is_still_written(tmp_path: Path) -> None:
    typed = {"schema": {"mode": "flexible", "fields": ["id: int"]}}
    source = _source(tmp_path, "in", "csv", _csv_with('11,"open,x\n'), typed) | {"on_success": "stats"}
    batch = {
        "name": "count",
        "plugin": "batch_stats",
        "input": "stats",
        "on_success": "out",
        "on_error": "discard",
        "trigger": {"count": 1_000},
        "output_mode": "transform",
        "options": {"schema": {"mode": "observed"}, "value_field": "id", "compute_mean": False},
    }

    result = _run(_settings(tmp_path, {"primary": source}, aggregations=[batch]))

    assert result.exit_code == 1, result.output
    assert [row["count"] for row in _rows(tmp_path)] == [10]
    assert _REST in _closing_lines(result)


def test_the_json_events_name_the_source_and_the_reason(tmp_path: Path) -> None:
    settings = _settings(tmp_path, {"primary": _source(tmp_path, "in", "csv", _csv_with('11,"open,x\n'), {})})

    result = _run(settings, "--format", "json")

    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    (summary,) = [event for event in events if event.get("event") == "run_completed"]
    assert (summary["status"], summary["exit_code"]) == ("partial", 1)
    (stopped,) = summary["sources_cut_short"]
    assert stopped["source_name"] == "primary"
    assert "starts at line 12" in stopped["reason"]
    # The last event is what a caller keeps.
    assert events[-1]["event"] == "execution_result"
    assert events[-1]["sources_cut_short"] == [stopped]


_EXPORT = {
    "enabled": True,
    "sink": "trail",
    "format": "json",
    "compartment_id": "cut-short",
    "signing_mode": "unsigned",
    "signer_key_id": "UNSIGNED",
    "total_record_limit": 10_000,
    "total_byte_limit": 10_000_000,
    "chunk_limit": 100,
    "per_chunk_record_limit": 1_000,
    "per_chunk_byte_limit": 1_000_000,
    "spool_root": ".elspeth/audit-export-spool/cut-short",
    "content_store": {
        "content_store_id": "cut-short-v1",
        "namespace": "cut-short",
        "root": ".elspeth/audit-export-content-store/cut-short",
        "policy_version": "v1",
        "retention_days": 1,
        "durability": "fsync",
    },
}


@pytest.mark.parametrize(("case", "exit_code"), [("a quote that is never closed", 1), ("a bad byte in the header", 2)])
def test_the_audit_export_of_the_run_does_not_change_how_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, exit_code: int
) -> None:
    """Only a run that ended for good is exported; a failed one can still be resumed."""
    monkeypatch.chdir(tmp_path)
    plugin, content, options, _, named = _CASES[case]
    trail = {"path": "trail.json", "format": "json", "mode": "write", "schema": {"mode": "observed"}}
    settings = _settings(tmp_path, {"primary": _source(tmp_path, "in", plugin, content, options)})
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["sinks"]["trail"] = {"plugin": "json", "on_write_failure": "discard", "options": trail}
    document["landscape"]["export"] = _EXPORT
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")

    result = _run(settings)

    assert result.exit_code == exit_code, result.output
    assert named in _closing_lines(result)
    assert (tmp_path / "trail.json").exists() is (exit_code == 1)


@pytest.mark.parametrize(
    ("case", "status"), [("a quote that is never closed", "completed_with_failures"), ("a bad byte in the header", "failed")]
)
def test_the_run_page_accounting_carries_the_same_sentence(tmp_path: Path, case: str, status: str) -> None:
    """No token failed, so only the sentence explains the status; a run that was read whole may not have it."""
    plugin, content, options, _, named = _CASES[case]
    result = _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", plugin, content, options)}))
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False, read_only=True) as db:
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)

    (sentence,) = accounting.sources_cut_short
    assert named in sentence
    assert sentence in _closing_lines(result)
    assert accounting.tokens.failed == 0
    _check_status_accounting_invariant(status, accounting)
    for refused in ("completed", "empty"):
        with pytest.raises(ValueError, match=f"status='{refused}' requires"):
            _check_status_accounting_invariant(refused, accounting)


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize("rejects", ["discard", "rejects"])
def test_a_repeated_run_stops_at_the_same_place(tmp_path: Path, mode: str, rejects: str) -> None:
    sources = {"primary": _source(tmp_path, "in", "csv", _csv_with('11,"open,x\n'), {}, rejects=rejects)}
    first = _run(_settings(tmp_path, sources))
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")

    repeated = _run(_settings(tmp_path, sources, run_mode=mode, replay_from=run_id, concurrency={"max_workers": 1}))

    assert (first.exit_code, repeated.exit_code) == (1, 1), repeated.output
    sentence = _closing_lines(first).split("  source ")[1].splitlines()[0]
    assert sentence in _closing_lines(repeated)
    assert _query(tmp_path, "SELECT lifecycle_state FROM run_sources") == [("cut_short",)] * 2


def test_verify_gives_the_refused_record_together_with_the_end(tmp_path: Path) -> None:
    """They belong together by the identity of the refusal in the new run, not of the one it is compared with."""
    sources = {"primary": _source(tmp_path, "in", "csv", _csv_with('11,"open,x\n'), {}, rejects="rejects")}
    _run(_settings(tmp_path, sources))
    ((run_id, first_error),) = _query(tmp_path, "SELECT run_id, cut_short_error_id FROM run_sources")
    settings = _settings(tmp_path, sources, run_mode="verify", replay_from=run_id, concurrency={"max_workers": 1})

    readings: list[SourceReading] = []
    read = source_replay._verified_reading

    def keep(*args: Any) -> SourceReading:
        readings.append(read(*args))
        return readings[-1]

    with patch.object(source_replay, "_verified_reading", keep):
        assert _run(settings).exit_code == 1

    ((new_error,),) = _query(tmp_path, f"SELECT cut_short_error_id FROM run_sources WHERE run_id != '{run_id}'")
    assert new_error != first_error
    (reading,) = readings
    assert reading.stop is not None
    assert reading.rows[-1].validation_error_id == reading.stop.error_id == new_error


def test_the_reason_is_the_recorded_one_also_if_the_clock_stepped_back(tmp_path: Path) -> None:
    """The run names the refusal that ended the source. Its time decides nothing."""
    content = _CSV.replace("5,name5,x", "5,too,many,x").replace("11,name11,", '11,"open,').encode()
    sources = {"primary": _source(tmp_path, "in", "csv", content, {})}
    first = _run(_settings(tmp_path, sources))
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    with engine.begin() as connection:
        moved = connection.execute(
            text("UPDATE validation_errors SET created_at = '2020-01-01 00:00:00.000000' WHERE error LIKE '%never closed'")
        )
        assert moved.rowcount == 1
    engine.dispose()

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False, read_only=True) as db:
        (sentence,) = load_run_accounting_from_db(db, landscape_run_id=run_id).sources_cut_short
    repeated = _run(_settings(tmp_path, sources, run_mode="replay", replay_from=run_id, concurrency={"max_workers": 1}))

    assert "starts at line 12 is never closed" in sentence
    assert sentence in _closing_lines(first)
    assert sentence in _closing_lines(repeated)


def test_verify_refuses_a_file_that_now_stops_for_another_reason(tmp_path: Path) -> None:
    before, after = ('11,"open,x\n', '11,"He" said,x\n')
    _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", "csv", _csv_with(before), {})}))
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")
    changed = {"primary": _source(tmp_path, "in", "csv", _csv_with(after), {})}

    verified = _run(_settings(tmp_path, changed, run_mode="verify", replay_from=run_id, concurrency={"max_workers": 1}))

    assert verified.exit_code == 2, verified.output
    assert "the two runs stopped for different reasons" in verified.output


def test_verify_refuses_a_file_that_now_can_be_read_to_its_end(tmp_path: Path) -> None:
    broken = {"primary": _source(tmp_path, "in", "csv", "".join(["id,name,v\n", *_ROWS[:10], '11,"open,x\n']).encode(), {})}
    _run(_settings(tmp_path, broken))
    ((run_id,),) = _query(tmp_path, "SELECT run_id FROM runs")
    whole = {"primary": _source(tmp_path, "in", "csv", "".join(["id,name,v\n", *_ROWS[:10]]).encode(), {})}

    verified = _run(_settings(tmp_path, whole, run_mode="verify", replay_from=run_id, concurrency={"max_workers": 1}))

    assert verified.exit_code == 2, verified.output
    assert "only one of the two runs read the input to its end" in verified.output


def test_a_whole_file_with_a_discarded_row_stays_completed(tmp_path: Path) -> None:
    """The contrast: a refused row is not an early stop."""
    result = _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", "csv", _csv_with("11,too,many,fields\n"), {})}))

    assert result.exit_code == 0, result.output
    assert len(_rows(tmp_path)) == 39
    assert "was not read to its end" not in result.output
    assert _query(tmp_path, "SELECT lifecycle_state FROM run_sources") == [("exhausted",)]


@pytest.mark.parametrize(
    ("content", "options"),
    [(b"", {}), (_CSV.encode(), {"skip_rows": 500})],
    ids=["an empty file", "more skipped lines than the file has"],
)
def test_a_file_without_rows_that_was_read_to_its_end_stays_empty(tmp_path: Path, content: bytes, options: dict[str, Any]) -> None:
    result = _run(_settings(tmp_path, {"primary": _source(tmp_path, "in", "csv", content, options)}))

    assert result.exit_code == 0, result.output
    assert "Run EMPTY" in result.output
    assert _query(tmp_path, "SELECT lifecycle_state FROM run_sources") == [("exhausted",)]
