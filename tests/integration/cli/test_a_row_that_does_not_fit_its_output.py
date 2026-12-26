"""A row that does not fit what its output declares costs that row, not the run.

The source promises nothing (an observed schema), so what a row holds is known
only from the row. ``out`` declares ``id`` and ``n``. The odd row goes the way
that ``on_write_failure`` of ``out`` names: to ``fallback``, or it is discarded.

A fault that is not the row's still ends the run: a field that a plugin
promised or that the engine lost, and a setting in header spelling.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import TokenInfo
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import operations_table
from elspeth.engine.executors.sink import SinkExecutor
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _errors_by_end, _status
from tests.integration.cli.test_replay_of_rejected_rows_an_output_refused import _ends, _files, _repeat
from tests.integration.cli.test_rows_no_output_can_hold import _die, _without_start_time

runner = CliRunner()

_VALUE = "not-a-number"
_FIRST, _LAST = {"id": 1, "n": 5}, {"id": 3, "n": 7}
_NUMBERS = ("id: int", "n: int")
_OBSERVED: dict[str, object] = {"mode": "observed"}


def _case(
    name: str, odd: dict[str, object], reason: str, *, mode: str = "flexible", fields: tuple[str, ...] = _NUMBERS, **more: Any
) -> Any:
    return pytest.param([more.get("first", _FIRST), odd, _LAST], {"mode": mode, "fields": list(fields)}, reason, id=name)


# A null in the first row leaves the type of ``n`` open for the source.
_ODD_ROWS = [
    _case("null", {"id": 2, "n": None}, "n: [int_type]"),
    _case("wrong_type", {"id": 2, "n": _VALUE}, "n: [int_type]", fields=("id: int", "n: int?"), first={"id": 1, "n": None}),
    _case("extra_field", {"id": 2, "n": 6, "more": _VALUE}, "[undeclared]: [extra_forbidden]", mode="fixed"),
    _case("missing_field", {"id": 2}, "lacks the required field(s) n"),
]


def _settings(
    root: Path,
    rows: list[dict[str, object]],
    declares: dict[str, object],
    *,
    fallback: dict[str, object] | None = None,
    source: dict[str, object] | None = None,
    plugin: str = "json",
    **out_options: object,
) -> Path:
    root.mkdir()
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    suffix, file_format = ("csv", {}) if plugin == "csv" else ("jsonl", {"format": "jsonl"})
    sinks: dict[str, object] = {
        "out": {
            "plugin": plugin,
            "on_write_failure": "discard" if fallback is None else "fallback",
            "options": {"path": str(root / f"out.{suffix}"), "schema": declares, **file_format, **out_options},
        }
    }
    if fallback is not None:
        sinks["fallback"] = {
            "plugin": "csv",
            "on_write_failure": "discard",
            "options": {"path": str(root / "fallback.csv"), "schema": fallback},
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
                            "schema": source or _OBSERVED,
                            "on_validation_failure": "discard",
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


def _run(settings: Path, *extra: str) -> Result:
    return runner.invoke(app, ["run", "--settings", str(settings), "--execute", *extra])


def _ids(root: Path) -> list[int]:
    path = root / "out.jsonl"
    return [json.loads(line)["id"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _paths(root: Path) -> dict[str, int]:
    return {path: len(rows) for path, rows in _errors_by_end(root).items()}


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
@pytest.mark.parametrize(("rows", "declares", "reason"), _ODD_ROWS)
def test_only_the_row_that_does_not_fit_is_refused(
    tmp_path: Path, rows: list[dict[str, object]], declares: dict[str, object], reason: str, fallback: dict[str, object] | None
) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, rows, declares, fallback=fallback), "--format", "json")

    [summary] = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{"event": "run_completed"')]
    counts = (summary["total_rows"], summary["succeeded"], summary["failed"], summary["quarantined"], summary["sent_to_fallback"])
    assert _ids(root) == [1, 3]
    if fallback is None:
        end = "sink_discarded"
        assert (result.exit_code, _status(root), counts) == (1, "completed_with_failures", (3, 2, 1, 0, 0))
    else:
        end = "sink_fallback_to_failsink"
        assert (result.exit_code, _status(root), counts) == (0, "completed", (3, 2, 0, 0, 1))
        [_header, line] = (root / "fallback.csv").read_text(encoding="utf-8").splitlines()
        assert line.startswith("2,")
    assert _paths(root) == {"default_flow": 2, end: 1}
    [[refusal]] = _errors_by_end(root)[end]
    assert reason in str(refusal["exception"])
    assert "bug" not in str(refusal["exception"])
    assert _VALUE not in json.dumps(refusal) + result.output


def test_a_run_in_which_no_row_fits_fails_and_names_the_reason_of_each(tmp_path: Path) -> None:
    root = tmp_path / "run"

    result = _run(_settings(root, [{"id": 1}, {"id": 2}], {"mode": "flexible", "fields": list(_NUMBERS)}))

    assert (result.exit_code, _status(root)) == (2, "failed"), result.output
    assert not (root / "out.jsonl").exists()
    assert ["lacks the required field(s) n" in str(errors[0]["exception"]) for errors in _errors_by_end(root)["sink_discarded"]] == [
        True
    ] * 2


def test_a_fallback_takes_a_row_that_does_not_match_its_own_types(tmp_path: Path) -> None:
    """It exists to hold what did not fit; only a field that it requires can keep a row out."""
    root = tmp_path / "run"
    declares: dict[str, object] = {"mode": "fixed", "fields": list(_NUMBERS)}

    result = _run(_settings(root, [_FIRST, {"id": 2, "n": None}, _LAST], declares, fallback=declares))

    assert (result.exit_code, _status(root)) == (0, "completed"), result.output
    assert _paths(root) == {"default_flow": 2, "sink_fallback_to_failsink": 1}


def test_a_row_that_the_fallback_refuses_too_is_discarded_there(tmp_path: Path) -> None:
    """Both reasons are on record, and the row is not sent anywhere again."""
    root = tmp_path / "run"
    rows = [_FIRST, {"id": 2}, _LAST]
    settings = _settings(
        root, rows, {"mode": "flexible", "fields": list(_NUMBERS)}, fallback={"mode": "flexible", "fields": ["id: int", "n: int"]}
    )

    result = _run(settings)

    assert (result.exit_code, _status(root)) == (1, "completed_with_failures"), result.output
    assert _ids(root) == [1, 3]
    assert not (root / "fallback.csv").exists()
    [errors] = _errors_by_end(root)["sink_discarded"]
    assert [error["type"] for error in errors] == ["SinkDiversion", "SinkDiscard"]
    assert ["lacks the required field(s) n" in str(error["exception"]) for error in errors] == [True, True]


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
def test_a_row_routed_by_a_gate_is_refused_alone_too(tmp_path: Path, fallback: dict[str, object] | None) -> None:
    root = tmp_path / "run"
    settings = _settings(root, [_FIRST, {"id": 2, "n": None}, _LAST], {"mode": "flexible", "fields": list(_NUMBERS)}, fallback=fallback)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["on_success"] = "choice"
    config["gates"] = [
        {"name": "pick", "input": "choice", "condition": "row['id'] > 0", "on_error": "discard", "routes": {"true": "out", "false": "out"}}
    ]
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert _status(root).startswith("completed"), result.output
    assert _ids(root) == [1, 3]
    assert _paths(root) == {"gate_routed": 2, "sink_discarded" if fallback is None else "sink_fallback_to_failsink": 1}


@pytest.mark.parametrize("odd", [{"id": 2, "n": None}, {"id": 2}], ids=["null", "missing_field"])
def test_an_output_that_must_keep_every_row_still_ends_the_run(tmp_path: Path, odd: dict[str, object]) -> None:
    root = tmp_path / "run"
    settings = _settings(root, [_FIRST, odd, _LAST], {"mode": "flexible", "fields": list(_NUMBERS)}, plugin="csv", require_all_rows=True)

    result = _run(settings)

    assert _status(root) == "failed", result.output
    assert "require_all_rows=true" in result.output
    assert not (root / "out.csv").exists()
    assert "sink_discarded" not in _errors_by_end(root)


def _without_n(token: TokenInfo) -> TokenInfo:
    row = token.row_data.to_dict()
    del row["n"]
    return replace(token, row_data=PipelineRow(row, token.row_data.contract))


def _failed_writes(root: Path) -> list[str | None]:
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            return list(
                conn.execute(
                    select(operations_table.c.error_message).where(
                        operations_table.c.operation_type == "sink_write", operations_table.c.status == "failed"
                    )
                ).scalars()
            )
    finally:
        db.close()


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
def test_a_row_that_lost_a_promised_field_on_its_way_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: dict[str, object] | None
) -> None:
    """The source guarantees ``n``, so a row without it is a fault of our code and not of the data."""
    original: Callable[..., Any] = SinkExecutor.write

    def _lose_n(self: SinkExecutor, sink: Any, tokens: list[TokenInfo], *args: Any, **kwargs: Any) -> Any:
        return original(self, sink, [_without_n(token) if token.row_data["id"] == 2 else token for token in tokens], *args, **kwargs)

    monkeypatch.setattr(SinkExecutor, "write", _lose_n)
    root = tmp_path / "run"
    declares: dict[str, object] = {"mode": "flexible", "fields": list(_NUMBERS)}
    settings = _settings(root, [_FIRST, {"id": 2, "n": 6}, _LAST], declares, source=declares, fallback=fallback)

    result = _run(settings)

    assert (result.exit_code, _status(root)) == (4, "failed"), result.output
    assert "SinkRequiredFieldsViolation" in result.output
    assert _ids(root) == []
    assert _paths(root) == {"unrouted": 3}
    [message] = _failed_writes(root)
    assert "missing ['n']" in str(message)


def test_a_row_that_does_not_fit_has_an_end_too_if_a_later_row_lost_a_promised_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ends at the last row. The one refused before it must not be left without an end."""
    original: Callable[..., Any] = SinkExecutor.write

    def _lose_n(self: SinkExecutor, sink: Any, tokens: list[TokenInfo], *args: Any, **kwargs: Any) -> Any:
        return original(self, sink, [_without_n(token) if token.row_data["id"] == 3 else token for token in tokens], *args, **kwargs)

    monkeypatch.setattr(SinkExecutor, "write", _lose_n)
    root = tmp_path / "run"
    rows: list[dict[str, object]] = [{"id": 1, "n": 5, "m": None}, {"id": 2, "n": 6, "m": _VALUE}, {"id": 3, "n": 7, "m": 1}]
    source: dict[str, object] = {"mode": "flexible", "fields": list(_NUMBERS)}
    settings = _settings(root, rows, {"mode": "flexible", "fields": [*_NUMBERS, "m: int?"]}, source=source)

    result = _run(settings)

    assert (result.exit_code, _status(root)) == (4, "failed"), result.output
    assert "SinkRequiredFieldsViolation" in result.output
    assert _paths(root) == {"unrouted": 3}


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
def test_a_rejected_row_costs_only_itself_beside_accepted_rows_with_a_promise(tmp_path: Path, fallback: dict[str, object] | None) -> None:
    """``out`` takes both. The source guarantees ``n`` for the rows it accepts, and nothing for the one it rejects."""
    root = tmp_path / "run"
    declares: dict[str, object] = {"mode": "flexible", "fields": list(_NUMBERS)}
    settings = _settings(root, [_FIRST, {"id": 2}, _LAST], declares, source=declares, fallback=fallback)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["options"]["on_validation_failure"] = "out"
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert _status(root) == "completed_with_failures", result.output
    assert _ids(root) == [1, 3]
    assert _paths(root) == {"default_flow": 2, "sink_discarded" if fallback is None else "sink_fallback_to_failsink": 1}


@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
def test_a_failed_row_costs_only_itself_beside_rows_with_the_new_field(tmp_path: Path, fallback: dict[str, object] | None) -> None:
    """``out`` takes both ends of a step. The step promises ``x`` for the rows it finished, and nothing for the one it failed."""
    root = tmp_path / "run"
    settings = _settings(root, [_FIRST, {"id": 2, "n": None}, _LAST], {"mode": "observed", "required_fields": ["x"]}, fallback=fallback)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sources"]["rows"]["on_success"] = "numbers"
    operations = [{"target": "x", "expression": "row['n'] * 2"}]
    step = {"name": "calc", "plugin": "value_transform", "input": "numbers", "on_success": "out", "on_error": "out"}
    config["transforms"] = [{**step, "options": {"schema": _OBSERVED, "operations": operations}}]
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = _run(settings)

    assert (result.exit_code, _status(root)) == (1, "completed_with_failures"), result.output
    assert _ids(root) == [1, 3]
    assert _paths(root) == {"default_flow": 2, "sink_discarded" if fallback is None else "sink_fallback_to_failsink": 1}


@pytest.mark.parametrize("first", [{"id": 1, "N": 5}, {"id": 1}], ids=["first_row_shows_it", "a_later_row_shows_it"])
def test_a_setting_in_header_spelling_still_ends_the_run(tmp_path: Path, first: dict[str, object]) -> None:
    """A row without the field shows nothing about the setting. It lacks a required field, and still gets the end of all."""
    root = tmp_path / "run"
    rows = [first, {"id": 2, "N": None}]

    result = _run(_settings(root, rows, {"mode": "flexible", "fields": ["id: int", "N: int"]}))

    assert (result.exit_code, _status(root)) == (4, "failed"), result.output
    assert "HeaderSpelledDeclarationViolation" in result.output
    assert _paths(root) == {"unrouted": 2}


# Two writes with ``discard``: none for the refused rows. With a fallback three: out, the refusals of out, fallback.
@pytest.mark.parametrize(
    ("with_fallback", "point", "nth"),
    [
        *(
            (True, point, nth)
            for point in ("before_reservation", "after_reservation", "after_plan_cas", "after_finalize_before_response")
            for nth in (1, 2, 3)
        ),
        (True, "after_effect_before_return", 1),
        (True, "after_effect_before_return", 2),
        (False, "before_reservation", 1),
        (False, "after_effect_before_return", 1),
        (False, "after_finalize_before_response", 1),
        (False, "before_discard_is_recorded", 1),
        (False, "before_discard_is_recorded", 2),
    ],
)
def test_a_resumed_run_ends_like_the_uncut_one(tmp_path: Path, with_fallback: bool, point: str, nth: int) -> None:
    """``before_reservation`` is the moment between the check and the write."""
    rows: list[dict[str, object]] = [_FIRST, {"id": 2}, {"id": 4, "n": None}, _LAST]
    declares: dict[str, object] = {"mode": "flexible", "fields": list(_NUMBERS)}
    fallback = _OBSERVED if with_fallback else None

    def _csv(root: Path) -> Path:
        return _settings(root, rows, declares, fallback=fallback, plugin="csv")

    uncut, root = tmp_path / "uncut", tmp_path / "cut"
    expected = _run(_csv(uncut))
    settings = _csv(root)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert (resumed.exit_code, _status(root)) == (expected.exit_code, _status(uncut)), resumed.output
    assert _status(root) == ("completed" if with_fallback else "completed_with_failures")
    for name in ("out.csv", "fallback.csv"):
        assert _without_start_time(root / name) == _without_start_time(uncut / name)
    end = "sink_fallback_to_failsink" if with_fallback else "sink_discarded"
    assert _paths(root) == _paths(uncut) == {"default_flow": 2, end: 2}
    reasons = sorted(str(errors[0]["exception"]) for errors in _errors_by_end(root)[end])
    assert reasons == sorted(str(errors[0]["exception"]) for errors in _errors_by_end(uncut)[end])


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize("fallback", [None, _OBSERVED], ids=["discard", "fallback"])
def test_a_repeated_run_gives_every_row_the_same_end_and_writes_nothing(
    tmp_path: Path, fallback: dict[str, object] | None, mode: str
) -> None:
    root = tmp_path / "run"
    rows = [_FIRST, {"id": 2, "n": None}, {"id": 4}, _LAST]
    settings = _settings(root, rows, {"mode": "flexible", "fields": list(_NUMBERS)}, fallback=fallback)
    live = _run(settings)
    [run_id] = _ends(root)
    written = _files(root)

    repeated = _repeat(settings, run_id, mode)

    assert repeated.exit_code == live.exit_code, repeated.output
    assert _files(root) == written
    ends = _ends(root)
    assert [path for path, _sink, _hash in ends[run_id]].count("sink_discarded" if fallback is None else "sink_fallback_to_failsink") == 2
    assert [rows == ends[run_id] for rows in ends.values()] == [True, True]
