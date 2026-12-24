"""A row that neither an output nor its fallback can hold is discarded; the run and every other row go on.

``out`` is an ASCII file and names ``bad`` in ``on_write_failure``; ``bad`` is
a Latin-1 file and discards what it cannot write. So ``out`` holds the plain
names, ``bad`` those with an accent, and no output the Japanese ones. A JSON
file escapes what its encoding lacks, so as a fallback it holds every row.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import func, select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    routing_events_table,
    rows_table,
    runs_table,
    sink_effects_table,
    token_outcomes_table,
    tokens_table,
)
from elspeth.web.execution.accounting import load_run_accounting_from_db
from tests.fixtures.delivered_rows import assert_delivered_rows_are_in_the_files_once
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease

runner = CliRunner()

# The child dies hard at the ``nth`` time it reaches ``point``: a seam of a sink
# write, or the moment before a discarded row's end is recorded.
_CHILD = """
import os
import sys

point, nth, args = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator

seen = 0
record = DataFlowRepository.record_token_outcome_leader


def _reached(name):
    global seen
    if name == point:
        seen += 1
        if seen == nth:
            os._exit(137)


def _record(self, *positional, **named):
    _reached("before_discard_is_recorded")
    return record(self, *positional, **named)


DataFlowRepository.record_token_outcome_leader = _record
SinkEffectCoordinator._fault = lambda self, seam: _reached(seam.value)
from elspeth.cli import app

app(args)
"""

_PLAIN = "plain"
_ACCENT = "caf\u00e9"
_NOWHERE = "\u65e5\u672c"

_MIXED = (_PLAIN, _NOWHERE, _ACCENT, _PLAIN + "2", _NOWHERE + "2")
_ALL_NOWHERE = (_NOWHERE, _NOWHERE + "2")


def _settings(root: Path, names: tuple[str, ...], *, fallback: str | None = "csv") -> Path:
    root.mkdir()
    (root / "in.csv").write_text("id,name\n" + "".join(f"{index},{name}\n" for index, name in enumerate(names)), encoding="utf-8")
    sinks = f"""  out:
    plugin: csv
    on_write_failure: {"discard" if fallback is None else "bad"}
    options: {{path: {root / "out.csv"}, encoding: ascii, schema: {{mode: observed}}}}
"""
    if fallback is not None:
        sinks += f"""  bad:
    plugin: {fallback}
    on_write_failure: discard
    options: {{path: {root / f"bad.{fallback}"}, encoding: latin-1, schema: {{mode: observed}}}}
"""
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "name: str"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
sinks:
{sinks}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


def _names(path: Path, encoding: str) -> list[str]:
    # An output that accepted no row is not created.
    if not path.exists():
        return []
    with path.open(encoding=encoding, newline="") as stream:
        return [row["name"] for row in csv.DictReader(stream)]


def _status(root: Path) -> str:
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            return conn.execute(select(runs_table.c.status)).scalar_one()
    finally:
        db.close()


def _assert_recorded(root: Path, names: tuple[str, ...]) -> None:
    """Each row has one end, the audit names both refusals of a discarded one, and the totals add up."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            assert conn.scalar(select(func.count()).select_from(sink_effects_table).where(sink_effects_table.c.state != "finalized")) == 0
            ends = {
                names[index]: (outcome, path, sink_name, token_id)
                for index, outcome, path, sink_name, token_id in conn.execute(
                    select(
                        rows_table.c.row_index,
                        token_outcomes_table.c.outcome,
                        token_outcomes_table.c.path,
                        token_outcomes_table.c.sink_name,
                        tokens_table.c.token_id,
                    )
                    .join(tokens_table, tokens_table.c.row_id == rows_table.c.row_id)
                    .join(token_outcomes_table, token_outcomes_table.c.token_id == tokens_table.c.token_id)
                    .where(token_outcomes_table.c.completed == 1)
                )
            }
            assert conn.scalar(select(func.count()).select_from(token_outcomes_table)) == len(names)
            assert set(ends) == set(names)
            for name, (outcome, path, sink_name, token_id) in ends.items():
                if name.startswith(_PLAIN):
                    assert (outcome, path, sink_name) == ("success", "default_flow", "out")
                    continue
                if name.startswith(_ACCENT):
                    assert (outcome, path, sink_name) == ("transient", "sink_fallback_to_failsink", "bad")
                    continue
                assert (outcome, path, sink_name) == ("failure", "sink_discarded", "__discard__")
                states = conn.execute(
                    select(node_states_table.c.state_id, node_states_table.c.status, node_states_table.c.error_json)
                    .where(node_states_table.c.token_id == token_id, node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.step_index)
                ).all()
                errors = [json.loads(state.error_json) for state in states]
                assert [(state.status, error["type"]) for state, error in zip(states, errors, strict=True)] == [
                    ("failed", "SinkDiversion"),
                    ("failed", "SinkDiscard"),
                ]
                assert len({error["context"]["diversion_reason_hash"] for error in errors}) == 2
                # The row did go to the fallback: the route is recorded once, at the output that sent it there.
                routes = conn.execute(
                    select(routing_events_table.c.state_id).where(routing_events_table.c.state_id.in_([s.state_id for s in states]))
                )
                assert routes.scalars().all() == [states[0].state_id]
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
    finally:
        db.close()
    plain, accent, nowhere = (sum(name.startswith(prefix) for name in names) for prefix in (_PLAIN, _ACCENT, _NOWHERE))
    tokens = accounting.tokens
    assert accounting.source.rows_processed == tokens.emitted == tokens.terminal == len(names)
    assert (tokens.succeeded, tokens.structural, tokens.failed, tokens.pending) == (plain, accent, nowhere, 0)
    assert accounting.routing.discarded == nowhere
    assert accounting.integrity.closure == "closed"
    held = {"out": _names(root / "out.csv", "ascii")}
    if (root / "bad.json").exists():
        held["bad"] = [row["name"] for row in json.loads((root / "bad.json").read_text(encoding="utf-8"))]
    else:
        held["bad"] = _names(root / "bad.csv", "latin-1")
    assert_delivered_rows_are_in_the_files_once(root / "audit.db", row_names=names, held=held, undelivered=nowhere)


@pytest.mark.parametrize("names", [_MIXED, _ALL_NOWHERE], ids=["among_good_rows", "all_rows"])
def test_a_row_no_output_can_hold_is_discarded_and_the_run_goes_on(tmp_path: Path, names: tuple[str, ...]) -> None:
    root = tmp_path / "run"
    settings = _settings(root, names)
    # The same rows with ``discard`` in place of the fallback: an ordinary discard.
    discarding = tmp_path / "discarding"
    expected = runner.invoke(app, ["run", "--settings", str(_settings(discarding, names, fallback=None)), "--execute"])

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert (result.exit_code, _status(root)) == (expected.exit_code, _status(discarding)), result.output
    nowhere = sum(name.startswith(_NOWHERE) for name in names)
    assert f"\u2717{nowhere} failed" in result.output
    assert _names(root / "out.csv", "ascii") == [name for name in names if name.startswith(_PLAIN)]
    assert _names(root / "bad.csv", "latin-1") == [name for name in names if name.startswith(_ACCENT)]
    _assert_recorded(root, names)


def test_a_json_fallback_holds_every_row(tmp_path: Path) -> None:
    root = tmp_path / "run"

    result = runner.invoke(app, ["run", "--settings", str(_settings(root, _MIXED, fallback="json")), "--execute"])

    assert (result.exit_code, _status(root)) == (0, "completed"), result.output
    held = [row["name"] for row in json.loads((root / "bad.json").read_text(encoding="latin-1"))]
    assert held == [name for name in _MIXED if not name.startswith(_PLAIN)]


def _die(root: Path, settings: Path, *, point: str, nth: int) -> str:
    """Run until ``point``, die there, and lapse what the dead worker held; return the run."""
    child = root / "child.py"
    child.write_text(_CHILD)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(elspeth.__file__).resolve().parents[1]), *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    died = subprocess.run(
        [sys.executable, str(child), point, str(nth), "run", "--settings", str(settings), "--execute"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert died.returncode == 137, f"the child did not reach {point} #{nth}:\n{died.stdout}\n{died.stderr}"
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            leased = (
                conn.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_owner.is_not(None))).scalars().all()
            )
        expire_leader_seat(db, run_id)
        for effect_id in leased:
            expire_sink_effect_lease(db.engine, effect_id, seconds_ago=1.0)
    finally:
        db.close()
    return run_id


def _without_start_time(path: Path) -> str | None:
    if not path.exists():
        return None
    return re.sub(r"\d{4}-\d\d-\d\dT[0-9:.]+\+00:00", "START", path.read_text(encoding="latin-1"))


def _cuts() -> list[object]:
    return [
        pytest.param(names, point, nth, id=f"{label}-{point}-{nth}")
        for label, names in (("among_good_rows", _MIXED), ("all_rows", _ALL_NOWHERE))
        # Write 1 is the one to ``out``, write 2 its fallback to ``bad``.
        for point, nth in (
            ("after_plan_cas", 1),
            ("after_finalize_before_response", 1),
            ("after_reservation", 2),
            ("after_plan_cas", 2),
            ("after_return_before_finalize", 2),
            ("after_finalize_before_response", 2),
            ("before_discard_is_recorded", 1),
            ("before_discard_is_recorded", 2),
        )
        # A write that accepts no row publishes nothing, so it does not reach this point.
        if (label, point) != ("all_rows", "after_return_before_finalize")
    ]


@pytest.mark.parametrize(("names", "point", "nth"), _cuts())
def test_a_resumed_run_ends_like_the_uncut_one(tmp_path: Path, names: tuple[str, ...], point: str, nth: int) -> None:
    uncut = tmp_path / "uncut"
    expected = runner.invoke(app, ["run", "--settings", str(_settings(uncut, names)), "--execute"])
    root = tmp_path / "cut"
    settings = _settings(root, names)
    run_id = _die(root, settings, point=point, nth=nth)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert (resumed.exit_code, _status(root)) == (expected.exit_code, _status(uncut)), resumed.output
    for name in ("out.csv", "bad.csv"):
        assert _without_start_time(root / name) == _without_start_time(uncut / name)
    _assert_recorded(root, names)


def test_a_run_cut_between_two_discards_can_be_resumed(tmp_path: Path) -> None:
    """The write is finished and one of its refused rows has its end on record, the other not yet."""
    root = tmp_path / "run"
    settings = _settings(root, _MIXED, fallback=None)
    run_id = _die(root, settings, point="before_discard_is_recorded", nth=2)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert _status(root) == "completed_with_failures", resumed.output
    assert _names(root / "out.csv", "ascii") == [_PLAIN, _PLAIN + "2"]
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            paths = conn.execute(select(token_outcomes_table.c.path)).scalars().all()
    finally:
        db.close()
    assert sorted(paths) == ["default_flow"] * 2 + ["sink_discarded"] * 3


def _settings_with_a_required_field(root: Path, *, fallback: str) -> Path:
    """``bad`` requires ``more``; of the two rows that ``out`` refuses, only one has it."""
    root.mkdir()
    rows = [{"name": _PLAIN, "more": "x"}, {"name": _ACCENT, "more": "y"}, {"name": _NOWHERE}, {"name": _PLAIN + "2", "more": "z"}]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: json
    on_success: out
    options:
      path: {root / "in.jsonl"}
      format: jsonl
      schema: {{mode: observed}}
      on_validation_failure: discard
      snapshot_for_resume: true
sinks:
  out:
    plugin: csv
    on_write_failure: bad
    options: {{path: {root / "out.csv"}, encoding: ascii, schema: {{mode: observed}}}}
  bad:
    plugin: {fallback}
    on_write_failure: discard
    options: {{path: {root / f"bad.{fallback}"}, encoding: latin-1, schema: {{mode: flexible, fields: ["more: str"]}}}}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


@pytest.mark.parametrize(
    ("fallback", "cut"),
    [
        ("csv", None),
        ("json", None),
        ("csv", ("after_finalize_before_response", 2)),
        ("csv", ("before_discard_is_recorded", 1)),
    ],
    ids=["csv-uncut", "json-uncut", "csv-written", "csv-failed"],
)
def test_a_refused_row_without_a_field_the_fallback_requires_is_discarded_there(
    tmp_path: Path, fallback: str, cut: tuple[str, int] | None
) -> None:
    root = tmp_path / "run"
    settings = _settings_with_a_required_field(root, fallback=fallback)
    if cut is None:
        result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
    else:
        run_id = _die(root, settings, point=cut[0], nth=cut[1])
        result = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert _status(root) == "completed_with_failures", result.output
    assert _names(root / "out.csv", "ascii") == [_PLAIN, _PLAIN + "2"]
    held = root / f"bad.{fallback}"
    names = _names(held, "latin-1") if fallback == "csv" else [row["name"] for row in json.loads(held.read_text(encoding="utf-8"))]
    assert names == [_ACCENT]
    _assert_recorded(root, (_PLAIN, _ACCENT, _NOWHERE, _PLAIN + "2"))
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            errors = [
                json.loads(text)
                for text in conn.execute(
                    select(node_states_table.c.error_json).where(node_states_table.c.error_json.is_not(None))
                ).scalars()
            ]
    finally:
        db.close()
    [discard] = [error for error in errors if error["type"] == "SinkDiscard"]
    assert discard["context"]["exception_type"] == "SinkRequiredFieldsViolation"
    assert discard["context"]["payload"]["missing"] == ["more"]


def _settings_with_rejected_rows(root: Path, *, output: str, rejected: tuple[object, ...]) -> Path:
    """Valid rows before and after the rejected ones; the output of the rejected rows requires ``name``."""
    root.mkdir()
    rows = [{"id": 1, "name": "first"}, *rejected, {"id": 9, "name": "last"}]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    options = {"text": "field: name, schema: {mode: observed}", "csv": "schema: {mode: observed, required_fields: [name]}"}[output]
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: json
    on_success: out
    options:
      path: {root / "in.jsonl"}
      format: jsonl
      schema: {{mode: fixed, fields: ["id: int", "name: str"]}}
      on_validation_failure: bad
      snapshot_for_resume: true
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "out.csv"}, schema: {{mode: observed}}}}
  bad:
    plugin: {output}
    on_write_failure: discard
    options: {{path: {root / "bad"}, {options}}}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


@pytest.mark.parametrize("cut", [None, ("before_discard_is_recorded", 2)], ids=["uncut", "cut"])
@pytest.mark.parametrize("output", ["text", "csv"])
@pytest.mark.parametrize("beside", [True, False], ids=["beside_a_written_one", "alone"])
def test_a_rejected_source_row_without_a_field_its_output_requires_is_discarded(
    tmp_path: Path, output: str, beside: bool, cut: tuple[str, int] | None
) -> None:
    """A row that is no object at all (bare text, a number) has no field either."""
    root = tmp_path / "run"
    refused = ({"id": 2}, "bare text", 7)
    rejected = (*refused, *([{"id": "x", "name": "held"}] if beside else []))
    settings = _settings_with_rejected_rows(root, output=output, rejected=rejected)
    if cut is None:
        result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])
    else:
        run_id = _die(root, settings, point=cut[0], nth=cut[1])
        result = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert _status(root) == "completed_with_failures", result.output
    assert _names(root / "out.csv", "utf-8") == ["first", "last"]
    if not beside:
        assert not (root / "bad").exists()
    elif output == "text":
        assert (root / "bad").read_text(encoding="utf-8") == "held\n"
    else:
        assert _names(root / "bad", "utf-8") == ["held"]
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            discarded = conn.execute(
                select(token_outcomes_table.c.token_id, token_outcomes_table.c.sink_name).where(
                    token_outcomes_table.c.path == "sink_discarded"
                )
            ).all()
            errors = [
                [
                    json.loads(text)
                    for text in conn.execute(
                        select(node_states_table.c.error_json)
                        .where(node_states_table.c.token_id == token_id)
                        .order_by(node_states_table.c.step_index)
                    ).scalars()
                ]
                for token_id, _sink_name in discarded
            ]
            paths = conn.execute(select(token_outcomes_table.c.path)).scalars().all()
    finally:
        db.close()
    assert [sink_name for _token_id, sink_name in discarded] == ["__discard__"] * len(refused)
    assert sorted(paths) == ["default_flow"] * 2 + ["quarantined_at_source"] * beside + ["sink_discarded"] * len(refused)
    # Both reasons of each row, each once: why the source rejected it, and what the output needs.
    for rejection, discard in errors:
        assert (rejection["type"], discard["type"]) == ("ValidationError", "SinkDiscard")
        assert discard["context"]["exception_type"] == "SinkRequiredFieldsViolation"
        assert discard["context"]["payload"]["missing"] == ["name"]


def test_an_accepted_row_without_a_field_its_output_requires_still_ends_the_run(tmp_path: Path) -> None:
    """Its schema promised the field, or the settings are wrong: either way it is no fault of one row (ADR-017)."""
    root = tmp_path / "run"
    settings = _settings_with_rejected_rows(root, output="csv", rejected=({"id": 2},))
    text = settings.read_text()
    for old, new in (
        ("on_success: out", "on_success: bad"),
        ("on_validation_failure: bad", "on_validation_failure: out"),
        ('mode: fixed, fields: ["id: int", "name: str"]', "mode: observed"),
    ):
        assert text.count(old) == 1
        text = text.replace(old, new)
    settings.write_text(text)

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert _status(root) == "failed", result.output
    assert "SinkRequiredFieldsViolation" in result.output


def test_a_required_field_in_header_spelling_is_a_wrong_setting_and_no_missing_field(tmp_path: Path) -> None:
    """The row carries ``more``, the setting asks for ``More``: discarding every such row would hide the mistake."""
    root = tmp_path / "run"
    settings = _settings_with_a_required_field(root, fallback="csv")
    (root / "in.csv").write_text(f"name,More\n{_ACCENT},x\n", encoding="utf-8")
    text = settings.read_text()
    for old, new in (
        ("plugin: json\n    on_success", "plugin: csv\n    on_success"),
        (f"path: {root / 'in.jsonl'}\n      format: jsonl", f"path: {root / 'in.csv'}"),
        ('"more: str"', '"More: str"'),
    ):
        assert text.count(old) == 1
        text = text.replace(old, new)
    settings.write_text(text)

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert _status(root) == "failed", result.output
    assert "HeaderSpelledDeclarationViolation" in result.output
