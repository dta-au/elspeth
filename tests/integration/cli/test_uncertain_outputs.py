"""A lost output answer holds only the write that still needs proof."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.audit import SinkEffectAttempt
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptState, SinkEffectTargetUnavailableError
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.sink_effect_diagnostics import recover_uncertain_writes
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from elspeth.mcp.analyzers.queries import get_sink_effect_history
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.integration.cli.test_an_earlier_file_never_blocks_a_replacement import _release_leases
from tests.integration.cli.test_dataverse_command_line_resume import (
    StoredTable,
    _assert_finished,
    _command,
    _dataverse_settings,
    _recorded,
    _sent,
)
from tests.integration.cli.test_resume_finishes_open_writes_first import (
    _effects,
    _fallback_pipeline,
    _names,
    _stop_and_die,
    _two_group_pipeline,
    _write,
)


def test_only_the_uncertain_middle_row_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _dataverse_settings(tmp_path)
    (tmp_path / "in.csv").write_text("email,name\na,A\nb,B\nc,C\n")
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")
    assert (code, _sent(tmp_path)) == (4, ["a", "b"]), output
    assert _recorded(tmp_path)[1] == "failed", output
    table = tmp_path / "table.json"
    saved = json.loads(table.read_text())
    saved["b"]["fullname"] = "another person's edit"
    table.write_text(json.dumps(saved))
    for checks in (2, 3):
        code, output = _command(monkeypatch, tmp_path, settings, resume=True)
        run_id, status, ends = _recorded(tmp_path)
        assert (code, status, ends, _sent(tmp_path)) == (4, "failed", [], ["a", "b", "c"]), output
        assert json.loads(table.read_text())["b"] == saved["b"]
        message = " ".join(output.split())
        assert "out" in message and "contacts" in message and "row 2" in message
        assert message.count("person must check") == 1 and "start a new run" not in message
        assert "another person's edit" not in output
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False) as db:
            effects = RecorderFactory(db).execution.sink_effects
            (effect,) = effects.get_open_pipeline_effects(run_id)
            assert [m.member_state.value for m in effects.get_members(effect.effect_id)] == ["finalized", "in_flight", "finalized"]
            reads = [a.member_ordinal for a in effects.get_attempts(effect.effect_id) if a.action.value == "reconcile"]
            assert [reads.count(i) for i in range(3)] == [1, checks, 1]
            assert any(
                f"attempt {a.attempt_id}" in message
                for a in effects.get_attempts(effect.effect_id)
                if a.member_ordinal == 1 and a.action.value == "commit"
            )

    saved = json.loads(table.read_text())
    saved["b"]["fullname"] = "B"
    table.write_text(json.dumps(saved))
    code, output = _command(monkeypatch, tmp_path, settings, resume=True)
    assert (code, _sent(tmp_path)) == (0, ["a", "b", "c"]), output
    assert _recorded(tmp_path)[1:] == ("completed", ["default_flow"] * 3)


def test_whole_file_waits_while_an_independent_output_finishes(tmp_path: Path) -> None:
    root = tmp_path / "two"
    settings = _fallback_pipeline(root, [("out", "first"), ("out", "second"), ("aux", "third")], order=("out", "aux"), mode="write")
    run_id, effect_id = _stop_and_die(root, settings, stop_after=0, seam=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, nth=1)
    target = root / "out.csv"
    original = target.read_bytes()
    target.write_bytes(b"other work\n")

    def resume() -> tuple[int, str]:
        result = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
        _release_leases(root)
        return result.exit_code, " ".join(result.output.split())

    for _ in range(2):
        code, message = resume()
        assert code == 4, message
        assert target.read_bytes() == b"other work\n"
        assert (root / "aux.csv").exists(), message
        assert _effects(root, "out", status="failed") == [(effect_id, "in_flight")]
        assert _names(root / "aux.csv") == ["third"]
        assert "out.csv" in message and "rows 1-2" in message and "person must check" in message
        # The file was published before the answer was lost. Both instructions apply here too.
        assert "Without proof, resuming cannot finish this write." in message
        assert "For a separate repair run, include only the rows you verified are missing." in message
        assert "start a new run" not in message

    target.write_bytes(original)
    code, message = resume()
    assert code == 0, message
    assert _effects(root, "out") == [(effect_id, "finalized")]
    assert _names(target) == ["first", "second"]
    assert _names(root / "aux.csv") == ["third"]


@pytest.fixture
def no_self_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_wait(*args: object, **kwargs: object) -> None:
        pytest.fail("this worker cannot wait for itself")

    monkeypatch.setattr(SinkEffectCoordinator, "_wait_until_predecessor_finalized", refuse_wait)


def test_successors_do_not_wait_for_or_overtake_an_uncertain_file(tmp_path: Path, no_self_wait: None) -> None:
    root = tmp_path / "ordered"
    settings = _two_group_pipeline(root, [("step", "first"), ("gate", "next"), ("step", "last")])
    run_id, effect_id = _stop_and_die(root, settings, stop_after=2, seam=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, nth=1)
    target = root / "out.csv"
    original = target.read_bytes()
    target.write_bytes(b"other work\n")

    args = ["resume", run_id, "--settings", str(settings), "--execute"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 4 and "row 1" in result.output, result.output
    assert target.read_bytes() == b"other work\n"
    assert _effects(root, "out", status="failed") == [(effect_id, "in_flight")]
    _release_leases(root)
    target.write_bytes(original)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert _names(target)[0] == "first"
    assert sorted(_names(target)) == ["first", "last", "next"]


def test_a_fallback_and_direct_writes_share_one_order(tmp_path: Path, no_self_wait: None) -> None:
    root = tmp_path / "fallback"
    rows = [("out", "plain"), ("out", "café"), ("aux", "direct"), ("out", "über"), ("out", "last")]
    settings = _fallback_pipeline(root, rows, order=("aux", "out"), mode="write")
    run_id, effect_id = _stop_and_die(root, settings, stop_after=2, seam=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, nth=2)
    target = root / "aux.csv"
    original = target.read_bytes()
    target.write_bytes(b"other work\n")
    args = ["resume", run_id, "--settings", str(settings), "--execute"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 4 and "row 2" in result.output and "aux.csv" in result.output, result.output
    assert target.read_bytes() == b"other work\n"
    assert _effects(root, "aux", status="failed") == [(effect_id, "in_flight")]
    assert _names(root / "out.csv") == ["plain", "last"]
    _release_leases(root)
    target.write_bytes(original)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert _names(target)[0] == "café"
    assert sorted(_names(target)) == ["café", "direct", "über"]
    assert _names(root / "out.csv") == ["plain", "last"]


def _shared(root: Path, rows: list[tuple[str, str]]) -> Path:
    return _write(
        root,
        rows,
        f"""gates:
  - name: split
    input: gate_in
    condition: "row['dest']"
    on_error: discard
    routes: {{'out': out, 'aux': aux, 'other': other, 'step': step}}
transforms:
  - name: pass
    plugin: passthrough
    input: step
    on_success: out
    on_error: discard
    options: {{schema: {{mode: observed}}}}
sinks:
  out:
    plugin: csv
    on_write_failure: aux
    options: {{path: {root / "out.csv"}, encoding: ascii, schema: {{mode: observed}}}}
  aux:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "aux.csv"}, schema: {{mode: observed}}}}
  other:
    plugin: csv
    on_write_failure: aux
    options: {{path: {root / "other.csv"}, encoding: ascii, schema: {{mode: observed}}}}
""",
    )


@pytest.mark.parametrize("primary_first", [True, False])
def test_both_open_outputs_are_checked_in_either_stream_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_self_wait: None, primary_first: bool
) -> None:
    root = tmp_path / "both"
    settings = _shared(root, [("out", "first"), ("out", "café"), ("out", "second"), ("aux", "direct"), ("other", "free")])
    seam = SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN
    run_id, _ = _stop_and_die(root, settings, stop_after=2, seam=seam, nth=2)
    args = ["resume", run_id, "--settings", str(settings), "--execute"]
    aux, out = root / "aux.csv", root / "out.csv"
    saved_aux = aux.read_bytes()
    aux.write_bytes(b"changed\n")
    cut = subprocess.run(
        [sys.executable, str(root / "child.py"), "0", seam.value, "1", *args],
        cwd=root,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert cut.returncode == 137, cut.stderr
    _release_leases(root)
    assert _names(out) == ["first", "second"]
    saved_out = out.read_bytes()
    out.write_bytes(b"changed\n")
    original = SinkEffectRepository.get_open_pipeline_effects
    orders = []

    def ordered(self, run_id):
        effects = original(self, run_id)
        ordered_effects = tuple(sorted(effects, key=lambda e: e.role.value == "primary", reverse=primary_first))
        orders.append([e.role.value for e in ordered_effects])
        return ordered_effects

    monkeypatch.setattr(SinkEffectRepository, "get_open_pipeline_effects", ordered)
    for _ in range(2):
        result = CliRunner().invoke(app, args)
        _release_leases(root)
        assert result.exit_code == 4, result.output
        assert orders[-1] == (["primary", "failsink"] if primary_first else ["failsink", "primary"])
        assert "aux.csv', row 2" in result.output and "out.csv', row 3" in result.output
        assert "Waiting for output 'aux' (1 row): row 4" in result.output
        assert _names(root / "other.csv") == ["free"]
        assert aux.read_bytes() == out.read_bytes() == b"changed\n"
    aux.write_bytes(saved_aux)
    out.write_bytes(saved_out)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert _names(out) == ["first", "second"]
    assert _names(aux) == ["café", "direct"]
    assert _names(root / "other.csv") == ["free"]


def test_two_primaries_keep_writing_later_groups_while_the_shared_fallback_is_held(tmp_path: Path, no_self_wait: None) -> None:
    root = tmp_path / "two_primaries"
    settings = _shared(
        root,
        [
            ("step", "first"),
            ("step", "café"),
            ("step", "über"),
            ("out", "g1"),
            ("step", "s1"),
            ("out", "g2"),
            ("other", "olé"),
            ("other", "free"),
        ],
    )
    run_id, _ = _stop_and_die(root, settings, stop_after=2, seam=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, nth=2)
    aux = root / "aux.csv"
    saved = aux.read_bytes()
    aux.write_bytes(b"changed\n")
    args = ["resume", run_id, "--settings", str(settings), "--execute"]
    for _ in range(2):
        result = CliRunner().invoke(app, args)
        _release_leases(root)
        assert result.exit_code == 4, result.output
        assert "aux.csv', row 2" in result.output
        assert "Waiting for output 'aux' (2 rows): rows 3, 7" in result.output
        assert _names(root / "out.csv") == ["first", "s1", "g1", "g2"]
        assert _names(root / "other.csv") == ["free"]
        assert aux.read_bytes() == b"changed\n"
    aux.write_bytes(saved)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert sorted(_names(aux)) == sorted(["café", "über", "olé"])
    assert _names(root / "out.csv") == ["first", "s1", "g1", "g2"]
    assert _names(root / "other.csv") == ["free"]


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("output_format", ["console", "json"])
def test_later_error_or_stop_keeps_its_exit_and_reports_the_open_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool, output_format: str
) -> None:
    root = tmp_path / "later"
    settings = _fallback_pipeline(root, [("out", "first"), ("aux", "next")], order=("out", "aux"), mode="write")
    run_id, _ = _stop_and_die(root, settings, stop_after=0, seam=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, nth=1)
    (root / "out.csv").write_bytes(b"changed\n")
    real = CSVSink.reconcile_effect

    def reconcile(self, plan, ctx):
        if plan.target.endswith("aux.csv"):
            if stop:
                raise GracefulShutdownError(rows_processed=2, run_id=run_id)
            raise SinkEffectTargetUnavailableError("csv", OSError("unreachable"))
        return real(self, plan, ctx)

    monkeypatch.setattr(CSVSink, "reconcile_effect", reconcile)
    result = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute", "--format", output_format])
    assert result.exit_code == (3 if stop else 1), result.output
    assert "out.csv" in result.output and "row 1" in result.output and "person must check" in result.output
    assert ("interrupted" if stop else "could not be reached") in result.output
    assert "Independent writes finished" not in result.output
    if output_format == "json":
        if stop:
            summary, event = [json.loads(line) for line in result.stdout.splitlines()]
            assert (summary["event"], summary["status"], summary["run_id"], summary["exit_code"]) == (
                "run_completed",
                "interrupted",
                run_id,
                3,
            )
            assert event["event"] == "interrupted"
            assert event["rows_waiting_for_resume"] == 2
        else:
            (event,) = [record for record in map(json.loads, result.stderr.splitlines()) if record.get("event") == "output_unavailable"]
            assert event["event"] == "output_unavailable"
        assert event["run_id"] == run_id
        assert event["message"].count("out.csv") == 1 and "row 1" in event["message"]
        assert "aux.csv" not in event["message"]
        assert event["resume_notice"] == json.loads(result.stderr.splitlines()[0])["resume_notice"]


def test_a_lookup_with_no_answer_is_not_a_second_contradiction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _dataverse_settings(tmp_path)
    code, _ = _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")
    assert code == 4
    path = tmp_path / "table.json"
    table = json.loads(path.read_text())
    table["b"]["fullname"] = "changed"
    path.write_text(json.dumps(table))
    code, output = _command(monkeypatch, tmp_path, settings, resume=True, look_up_fails_at="c")
    assert code == 1, output
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False) as db:
        effects = RecorderFactory(db).execution.sink_effects.get_open_pipeline_effects(_recorded(tmp_path)[0])
        rebuilt = recover_uncertain_writes(db, effects)
        history = get_sink_effect_history(db, RecorderFactory(db), effects[0].effect_id)
        assert history and history["uncertain_member_ordinals"] == [1]
        assert [m["ingest_sequence"] + 1 for m in history["members"] if m["ordinal"] in history["uncertain_member_ordinals"]] == [2]
    for message in (output, rebuilt):
        assert message and "Output 'out'" in message and "row 2" in message
        assert "row 3" not in message and "rows 2" not in message and "sink_out_" not in message


def _commits(root: Path, effect_id: str) -> list[SinkEffectAttempt]:
    with LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False) as db:
        attempts = RecorderFactory(db).execution.sink_effects.get_attempts(effect_id)
        return [a for a in attempts if a.action is SinkEffectAttemptAction.COMMIT]


@pytest.mark.parametrize("missing", [False, True], ids=["exact", "absent"])
def test_dataverse_advice_after_two_matches_at_the_first_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool) -> None:
    settings = _dataverse_settings(tmp_path)
    path = tmp_path / "table.json"
    path.write_text(json.dumps({"b": {"emailaddress1": "b", "fullname": "other"}}))
    original = StoredTable.get_page

    def duplicate(self, url, **kwargs):
        page = original(self, url, **kwargs)
        return replace(page, rows=page.rows * 2) if self._key(url) == "b" else page

    with monkeypatch.context() as first:
        first.setattr(StoredTable, "get_page", duplicate)
        code, output = _command(first, tmp_path, settings, resume=False)
    assert code == 4 and _sent(tmp_path) == ["a", "c", "d"], output
    check = output.split("first check ")[1].split(")")[0]
    assert "In Dataverse, verify the changes with the record owner and leave exactly one record with the planned key and values." in output
    code, output = _command(monkeypatch, tmp_path, settings, resume=True)
    assert code == 4 and "row 2" in output and _sent(tmp_path) == ["a", "c", "d"]
    assert check and f"first check {check})" in output
    [(effect_id, state)] = _effects(tmp_path, "out", status="failed")
    assert state == "in_flight"
    assert [a.member_ordinal for a in _commits(tmp_path, effect_id)] == [0, 2, 3]
    table = json.loads(path.read_text())
    assert table["b"] == {"emailaddress1": "b", "fullname": "other"}
    if missing:
        # Neither lookup began delivery for b. Absence now permits its first PATCH.
        table.pop("b")
    else:
        # An exact record supplied by the owner still finishes without a PATCH.
        table["b"] = {"emailaddress1": "b", "fullname": "B"}
    path.write_text(json.dumps(table))
    code, output = _command(monkeypatch, tmp_path, settings, resume=True)
    assert code == 0, output
    assert _sent(tmp_path) == (["a", "c", "d", "b"] if missing else ["a", "c", "d"])
    assert [a.member_ordinal for a in _commits(tmp_path, effect_id)] == ([0, 2, 3, 1] if missing else [0, 2, 3])
    _assert_finished(tmp_path)


@pytest.mark.parametrize("unknown_first", [False, True], ids=["no-verdict-yet", "after-unknown"])
def test_a_record_deleted_after_its_answer_was_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown_first: bool) -> None:
    settings = _dataverse_settings(tmp_path)
    code, output = _command(monkeypatch, tmp_path, settings, resume=False, answer_lost_at="b")
    assert (code, _sent(tmp_path)) == (4, ["a", "b"]), output
    path = tmp_path / "table.json"
    table = json.loads(path.read_text())
    if unknown_first:
        table["b"]["fullname"] = "another person's edit"
        path.write_text(json.dumps(table))
        assert _command(monkeypatch, tmp_path, settings, resume=True)[0] == 4
        table = json.loads(path.read_text())
    table.pop("b")
    path.write_text(json.dumps(table))
    if not unknown_first:
        # The write is an update by key, so sending it again cannot make a second record.
        code, output = _command(monkeypatch, tmp_path, settings, resume=True)
        assert (code, _sent(tmp_path)) == (0, ["a", "b", "b", "c", "d"]), output
        _assert_finished(tmp_path)
        return
    # After a recorded attempt and an UNKNOWN answer, a missing record proves nothing.
    for _ in range(2):
        code, output = _command(monkeypatch, tmp_path, settings, resume=True)
        [(effect_id, state)] = _effects(tmp_path, "out", status="failed")
        assert (code, state) == (4, "in_flight"), output
        assert _sent(tmp_path) == ["a", "b", "c", "d"]
        assert [a.member_ordinal for a in _commits(tmp_path, effect_id)] == [0, 1, 2, 3]
        assert "row 2" in " ".join(output.split())
        assert "b" not in json.loads(path.read_text())


def _append_settings(root: Path, rows: list[tuple[str, str]]) -> Path:
    settings = _fallback_pipeline(root, rows, order=("out", "aux"), mode="write")
    settings.write_text(settings.read_text().replace("encoding: ascii", "mode: append, collision_policy: append_or_create"))
    return settings


def test_an_unattempted_append_waits_for_the_original_file_then_finishes(tmp_path: Path) -> None:
    root = tmp_path / "cut"
    settings = _append_settings(root, [("out", "missing"), ("aux", "finished")])
    target = root / "out.csv"
    target.write_text("id,dest,name\n0,out,old\n")
    run_id, effect_id = _stop_and_die(root, settings, stop_after=0, seam=SinkEffectExecutionSeam.AFTER_PLAN_CAS, nth=1)
    assert _commits(root, effect_id) == []
    aside = root / "aside.csv"
    target.rename(aside)
    args = ["resume", run_id, "--settings", str(settings), "--execute"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 4, result.output
    assert "first check " in result.output
    assert "Without proof, resuming cannot finish this write" in result.output
    assert "For a separate repair run, include only the rows you verified are missing." in result.output
    assert not target.exists() and _names(aside) == ["old"]
    assert _commits(root, effect_id) == []
    assert _names(root / "aux.csv") == ["finished"]

    # With no commit attempt, the restored file lets the run use the original append plan.
    _release_leases(root)
    aside.rename(target)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert _effects(root, "out") == [(effect_id, "finalized")]
    assert [a.state for a in _commits(root, effect_id)] == [SinkEffectAttemptState.RETURNED]
    assert _names(target) == ["old", "missing"]
    assert _names(root / "aux.csv") == ["finished"]


def test_only_missing_rows_go_to_a_separate_run_when_proof_is_impossible(tmp_path: Path) -> None:
    root = tmp_path / "cut"
    rows = [("out", "missing"), ("aux", "finished")]
    settings = _append_settings(root, rows)
    target = root / "out.csv"
    target.write_text("id,dest,name\n0,out,old\n")
    # A durable commit intent leaves delivery uncertain even after the original file returns.
    run_id, effect_id = _stop_and_die(root, settings, stop_after=0, seam=SinkEffectExecutionSeam.BEFORE_EFFECT, nth=1)
    (attempt,) = _commits(root, effect_id)
    assert attempt.state is SinkEffectAttemptState.INTENT
    assert _names(target) == ["old"]
    aside = root / "aside.csv"
    target.rename(aside)
    for _ in range(2):
        result = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
        _release_leases(root)
        assert result.exit_code == 4, result.output
        assert "Without proof, resuming cannot finish this write" in result.output
        assert "For a separate repair run, include only the rows you verified are missing." in result.output
        # The advice now identifies the lost write itself instead of the first inconclusive check.
        assert f"affected write attempt {attempt.attempt_id}" in result.output
        (lost,) = _commits(root, effect_id)
        assert (lost.attempt_id, lost.state) == (attempt.attempt_id, SinkEffectAttemptState.RESPONSE_LOST)
        assert _names(root / "aux.csv") == ["finished"]
        if aside.exists():
            assert not target.exists()
            aside.rename(target)
    assert _names(target) == ["old"]
    repair = tmp_path / "repair"
    one = _write(
        repair,
        rows[:1],
        f"""sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {target}, mode: append, collision_policy: append_or_create, schema: {{mode: observed}}}}
""",
    )
    one.write_text(one.read_text().replace("on_success: gate_in", "on_success: out"))
    result = CliRunner().invoke(app, ["run", "--settings", str(one), "--execute"])
    assert result.exit_code == 0, result.output
    assert _names(target) == ["old", "missing"]
    assert _names(root / "aux.csv") == ["finished"]
