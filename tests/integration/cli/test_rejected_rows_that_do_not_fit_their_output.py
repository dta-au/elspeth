"""A row its source rejected may not fit what its output declares; that is no fault of the run.

``bad`` takes the rejected rows and declares ``id: int``. The one with a text
as ``id`` and the one without ``id`` go the way that ``on_write_failure`` of
``bad`` names: to ``fallback``, or they are discarded. The third fits and is
written. An accepted row that does not fit goes the same way
(``test_a_row_that_does_not_fit_its_output.py``).
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import Column, Integer, MetaData, Table, Text, create_engine, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import artifacts_table, node_states_table, nodes_table, token_outcomes_table
from elspeth.plugins.sinks.database_sink import database_effect_ledger_table
from tests.integration.cli.test_rows_no_output_can_hold import _die, _names, _status, _without_start_time

runner = CliRunner()

_VALUE = "not-a-number"
_WRONG_TYPE = {"id": _VALUE, "name": "typed"}
_NO_ID = {"name": "bare"}
_FITS = {"id": 5, "name": "held", "more": "x"}
_REJECTED = (_WRONG_TYPE, _FITS, _NO_ID)
_TYPED = {"mode": "flexible", "fields": ["id: int"]}
_OUTPUTS = ["csv", "json", "database"]


def _output(root: Path, kind: str) -> dict[str, object]:
    if kind == "database":
        return {
            "url": f"sqlite:///{root / 'target.db'}",
            "table": "bad",
            "if_exists": "append",
            "schema": _TYPED,
            "effect_ledger": {"table": "_elspeth_effects", "schema_version": 1, "permissions": ["select", "insert"]},
        }
    options: dict[str, object] = {"path": str(root / f"bad.{kind}"), "schema": _TYPED}
    return options | ({"format": "jsonl"} if kind == "json" else {})


def _settings(root: Path, kind: str, *, fallback: dict[str, object] | None, rejected: tuple[dict[str, object], ...] = _REJECTED) -> Path:
    root.mkdir()
    rows = [{"id": 1, "name": "first"}, *rejected, {"id": 9, "name": "last"}]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    if kind == "database":
        metadata = MetaData()
        Table("bad", metadata, Column("id", Integer), Column("name", Text), Column("more", Text))
        database_effect_ledger_table(metadata, "_elspeth_effects")
        engine = create_engine(f"sqlite:///{root / 'target.db'}")
        metadata.create_all(engine)
        engine.dispose()
    sinks: dict[str, object] = {
        "out": {
            "plugin": "csv",
            "on_write_failure": "discard",
            "options": {"path": str(root / "out.csv"), "schema": {"mode": "observed"}},
        },
        "bad": {"plugin": kind, "on_write_failure": "discard" if fallback is None else "fallback", "options": _output(root, kind)},
    }
    if fallback is not None:
        sinks["fallback"] = {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {"path": str(root / "fallback.jsonl"), "format": "jsonl", "schema": fallback},
        }
    settings = root / "settings.yaml"
    settings.write_text(
        yaml.safe_dump(
            {
                "sources": {
                    "rows": {
                        "plugin": "json",
                        "on_success": "out",
                        "options": {
                            "path": str(root / "in.jsonl"),
                            "format": "jsonl",
                            "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]},
                            "on_validation_failure": "bad",
                            "snapshot_for_resume": True,
                        },
                    }
                },
                "sinks": sinks,
                "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
                "payload_store": {"base_path": str(root / "payloads")},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return settings


def _held(root: Path, kind: str) -> list[tuple[int, str, str]]:
    """What ``bad`` holds, as (id, name, more)."""
    if kind == "database":
        engine = create_engine(f"sqlite:///{root / 'target.db'}")
        with engine.connect() as conn:
            rows = [tuple(row) for row in conn.exec_driver_sql("SELECT id, name, more FROM bad")]
        engine.dispose()
        return rows
    path = root / f"bad.{kind}"
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        records = list(csv.DictReader(stream)) if kind == "csv" else [json.loads(line) for line in stream]
    return [(int(record["id"]), record["name"], record["more"]) for record in records]


def _fallback_rows(root: Path) -> list[dict[str, object]]:
    path = root / "fallback.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _errors_by_end(root: Path) -> dict[str, list[list[dict[str, object]]]]:
    """Per recorded end of a row, the errors on the way of each row that ended so."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    ends: dict[str, list[list[dict[str, object]]]] = {}
    try:
        with db.connection() as conn:
            for token_id, path in conn.execute(select(token_outcomes_table.c.token_id, token_outcomes_table.c.path)).all():
                errors = conn.execute(
                    select(node_states_table.c.error_json)
                    .where(node_states_table.c.token_id == token_id, node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.step_index)
                ).scalars()
                ends.setdefault(path, []).append([json.loads(text) for text in errors])
    finally:
        db.close()
    return ends


def _artifacts_of_bad(root: Path) -> list[tuple[str, str, str, int, bool]]:
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            return [
                tuple(row)
                for row in conn.execute(
                    select(
                        artifacts_table.c.artifact_type,
                        artifacts_table.c.path_or_uri,
                        artifacts_table.c.content_hash,
                        artifacts_table.c.size_bytes,
                        artifacts_table.c.publication_performed,
                    )
                    .join(nodes_table, nodes_table.c.node_id == artifacts_table.c.sink_node_id)
                    .where(nodes_table.c.node_id.startswith("sink_bad_", autoescape=True))
                    .order_by(artifacts_table.c.publication_performed.desc())
                )
            ]
    finally:
        db.close()


def _assert_refusals(errors: list[list[dict[str, object]]], *, kind: str) -> None:
    """Both reasons of each refused row: its source's, and the output's with field and type but not the value."""
    assert [(row[0]["type"], row[1]["type"]) for row in errors] == [("ValidationError", kind)] * 2
    reasons = {str(row[1]["exception"]) for row in errors}
    [wrong_type] = [reason for reason in reasons if "id: [int_" in reason]
    [no_id] = reasons - {wrong_type}
    assert no_id.endswith("lacks the required field(s) id")
    assert not any(_VALUE in reason or "bug" in reason for reason in reasons)


@pytest.mark.parametrize("kind", _OUTPUTS)
def test_with_discard_only_the_rows_that_do_not_fit_are_dropped(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "run"

    result = runner.invoke(app, ["run", "--settings", str(_settings(root, kind, fallback=None)), "--execute"])

    assert _status(root) == "completed_with_failures", result.output
    assert _names(root / "out.csv", "utf-8") == ["first", "last"]
    assert _held(root, kind) == [(5, "held", "x")]
    ends = _errors_by_end(root)
    assert {path: len(rows) for path, rows in ends.items()} == {"default_flow": 2, "quarantined_at_source": 1, "sink_discarded": 2}
    _assert_refusals(ends["sink_discarded"], kind="SinkDiscard")
    assert _VALUE not in result.output


@pytest.mark.parametrize("kind", _OUTPUTS)
def test_with_a_fallback_the_rows_that_do_not_fit_go_there(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "run"

    result = runner.invoke(app, ["run", "--settings", str(_settings(root, kind, fallback={"mode": "observed"})), "--execute"])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert _status(root).startswith("completed"), result.output
    assert _names(root / "out.csv", "utf-8") == ["first", "last"]
    assert _held(root, kind) == [(5, "held", "x")]
    fallback = _fallback_rows(root)
    assert [{key: value for key, value in row.items() if not key.startswith("__")} for row in fallback] == [_WRONG_TYPE, _NO_ID]
    assert {row["__diverted_from"] for row in fallback} == {"bad"}
    ends = _errors_by_end(root)
    assert {path: len(rows) for path, rows in ends.items()} == {
        "default_flow": 2,
        "quarantined_at_source": 1,
        "sink_fallback_to_failsink": 2,
    }
    _assert_refusals(ends["sink_fallback_to_failsink"], kind="SinkDiversion")
    # The record of the refusals names what the output already held, and no publication of its own.
    [written, refused] = _artifacts_of_bad(root)
    assert (written[-1], refused[-1]) == (True, False)
    assert refused[:-1] == written[:-1]


@pytest.mark.parametrize("rejected", [(_WRONG_TYPE, _NO_ID), (_WRONG_TYPE,)], ids=["two", "one"])
def test_when_no_rejected_row_fits_the_output_is_not_created(tmp_path: Path, rejected: tuple[dict[str, object], ...]) -> None:
    root = tmp_path / "run"

    result = runner.invoke(
        app, ["run", "--settings", str(_settings(root, "csv", fallback={"mode": "observed"}, rejected=rejected)), "--execute"]
    )

    assert _status(root).startswith("completed"), result.output
    assert _names(root / "out.csv", "utf-8") == ["first", "last"]
    assert not (root / "bad.csv").exists()
    assert [row["name"] for row in _fallback_rows(root)] == [row["name"] for row in rejected]


def test_a_row_that_does_not_fit_the_fallback_either_is_discarded_there(tmp_path: Path) -> None:
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback={"mode": "observed", "required_fields": ["id"]})

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert _status(root) == "completed_with_failures", result.output
    assert _held(root, "csv") == [(5, "held", "x")]
    assert [row["name"] for row in _fallback_rows(root)] == ["typed"]
    [discarded] = _errors_by_end(root)["sink_discarded"]
    assert [error["type"] for error in discarded] == ["ValidationError", "SinkDiversion", "SinkDiscard"]


# With a fallback there are four writes: out, bad, the refusals of bad, fallback.
@pytest.mark.parametrize(
    ("fallback", "point", "nth"),
    [
        *(
            (True, point, nth)
            for point in ("after_reservation", "after_plan_cas", "after_finalize_before_response")
            for nth in (1, 2, 3, 4)
            # The state of a refused row at the output that refused it is closed after write 4, for every kind of refusal.
            if (point, nth) != ("after_finalize_before_response", 4)
        ),
        (False, "after_finalize_before_response", 2),
        (False, "before_discard_is_recorded", 1),
        (False, "before_discard_is_recorded", 2),
    ],
)
def test_a_resumed_run_ends_like_the_uncut_one(tmp_path: Path, fallback: bool, point: str, nth: int) -> None:
    schema: dict[str, object] | None = {"mode": "observed"} if fallback else None
    uncut = tmp_path / "uncut"
    expected = runner.invoke(app, ["run", "--settings", str(_settings(uncut, "csv", fallback=schema)), "--execute"])
    root = tmp_path / "cut"
    settings = _settings(root, "csv", fallback=schema)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert (resumed.exit_code, _status(root)) == (expected.exit_code, _status(uncut)), resumed.output
    assert _status(root).startswith("completed")
    for name in ("out.csv", "bad.csv", "fallback.jsonl"):
        assert _without_start_time(root / name) == _without_start_time(uncut / name)
    assert {path: len(rows) for path, rows in _errors_by_end(root).items()} == {
        path: len(rows) for path, rows in _errors_by_end(uncut).items()
    }
    end = "sink_fallback_to_failsink" if fallback else "sink_discarded"
    _assert_refusals(_errors_by_end(root)[end], kind="SinkDiversion" if fallback else "SinkDiscard")


@pytest.mark.parametrize(
    ("place", "rejected"),
    [("output", _WRONG_TYPE), ("output", _NO_ID), ("fallback", _NO_ID)],
    ids=["output-wrong_type", "output-missing_field", "fallback-missing_field"],
)
def test_an_output_that_must_keep_every_row_ends_the_run_and_drops_none(tmp_path: Path, place: str, rejected: dict[str, object]) -> None:
    """``require_all_rows`` never lets a row go, whatever the reason is that it does not fit."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=None if place == "output" else {"mode": "observed"}, rejected=(rejected,))
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    if place == "output":
        config["sinks"]["bad"]["options"]["require_all_rows"] = True
    else:
        config["sinks"]["fallback"] = {
            "plugin": "csv",
            "on_write_failure": "discard",
            "options": {
                "path": str(root / "fallback.csv"),
                "require_all_rows": True,
                "schema": {"mode": "observed", "required_fields": ["id"]},
            },
        }
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert _status(root) == "failed", result.output
    assert "require_all_rows=true" in result.output
    assert "sink_discarded" not in _errors_by_end(root)


def test_a_later_output_that_ends_the_run_is_named_after_an_earlier_one_discarded_a_row(tmp_path: Path) -> None:
    """``bad`` discards the rejected row, then ``out`` refuses a row it must keep: the report names that and counts both rows."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=None)
    (root / "in.jsonl").write_text('{"name": "no id"}\n{"id": null, "name": "accepted"}\n', encoding="utf-8")
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["options"]["schema"] = {"mode": "observed", "guaranteed_fields": ["id"]}
    config["sinks"]["out"]["options"] |= {"require_all_rows": True, "schema": _TYPED}
    # The outputs are written in the order of the settings.
    config["sinks"] = {name: config["sinks"][name] for name in ("bad", "out")}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])

    assert (result.exit_code, _status(root)) == (4, "failed"), result.output
    assert "require_all_rows=true" in result.output
    completed = [json.loads(line) for line in result.output.splitlines() if line.startswith("{") and "run_completed" in line]
    assert [(event["total_rows"], event["failed"], event["quarantined"]) for event in completed] == [(2, 1, 1)]


def test_a_field_in_header_spelling_is_a_wrong_setting_and_no_misfit(tmp_path: Path) -> None:
    """The rejected row carries ``id``, ``bad`` asks for ``Id``: dropping every such row would hide the mistake."""
    root = tmp_path / "run"
    settings = _settings(root, "csv", fallback=None)
    rows = [{"Id": 1, "name": "first"}, {"Id": _VALUE, "name": "typed"}]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["options"]["schema"] = {"mode": "observed"}
    config["sinks"]["bad"]["options"]["schema"] = {"mode": "flexible", "fields": ["Id: int"]}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert _status(root) == "failed", result.output
    assert "HeaderSpelledDeclarationViolation" in result.output
