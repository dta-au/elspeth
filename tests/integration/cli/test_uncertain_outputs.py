"""A lost output answer holds only the write that still needs proof."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam
from tests.integration.cli.test_an_earlier_file_never_blocks_a_replacement import _release_leases
from tests.integration.cli.test_dataverse_command_line_resume import _command, _dataverse_settings, _recorded, _sent
from tests.integration.cli.test_resume_finishes_open_writes_first import (
    _effects,
    _fallback_pipeline,
    _names,
    _stop_and_die,
    _two_group_pipeline,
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
