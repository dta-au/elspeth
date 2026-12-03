"""Exercise the standalone planner tripwires through the public CLI."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import drive_battery as db
import pytest
from evals.lib import battery_planner as bp

from elspeth.web.composer.protocol import PIPELINE_STAGED_AUTO_COMMIT_MESSAGE
from tests.unit.evals.composer_battery import threadgen as tg
from tests.unit.evals.composer_battery.fake_http import FakeClient, happy_responders, ok


def _write_planner_capture(run_dir: Path, fixture: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    state = {"id": "s", "version": 2, **bp.load_fixture(fixture)["canonical_arguments"]}
    messages = [
        tg.user_row(1),
        tg.audit_row(2, planner_ordinal=1),
        tg.planner_attempt_row(3, ordinal=1, outcome="accepted", led_to="done", new_information=("plugin.schema",)),
        tg.assistant_row(4, content=PIPELINE_STAGED_AUTO_COMMIT_MESSAGE),
    ]
    (run_dir / "messages.json").write_text(json.dumps(messages))
    (run_dir / "state.json").write_text(json.dumps(state))
    (run_dir / "reviews.json").write_text("[]")
    meta = tg.meta(case="_tripwire")
    meta["identity"]["binding"]["substrate"] = "https://example.invalid"
    meta["prompt_sha256"] = hashlib.sha256(bp.load_fixture(fixture)["intent"].encode()).hexdigest()
    (run_dir / "meta.json").write_text(json.dumps(meta))


@pytest.mark.parametrize("outcome", ["pass", "mismatched_topology", "capture_exception", "resume"])
def test_tripwire_cli_scores_each_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    client = FakeClient(happy_responders([], state=None))
    monkeypatch.setattr(db, "build_client", lambda base: client)
    monkeypatch.setattr(db, "_load_credentials", lambda path: ("operator", "pw"))
    monkeypatch.setattr(db, "read_env_budgets", lambda path: {"advisor_model": tg.ADVISOR, "composition_turns": 30, "discovery_turns": 10})
    captured = []
    first, *remaining = bp.TRIPWIRE_FIXTURES

    def capture(self, *, label, prompt, run_dir, case, repeat, capture_proposals):
        fixture = run_dir.parent.name
        captured.append(fixture)
        assert label == f"battery/r1/_tripwire/{fixture}/1"
        assert prompt == bp.load_fixture(fixture)["intent"]
        assert case == "_tripwire" and repeat == 1 and capture_proposals
        if outcome == "capture_exception" and fixture == first:
            raise OSError("capture interrupted")
        _write_planner_capture(run_dir, remaining[0] if outcome == "mismatched_topology" and fixture == first else fixture)

    monkeypatch.setattr(db.Battery, "run_prompt", capture)
    flags = ["--tripwire", "--round", "r1", "--base", "https://example.invalid", "--runs-dir", str(tmp_path)]
    tripwire_dir = tmp_path / "r1" / "_tripwire"
    if outcome == "resume":
        retained = tripwire_dir / first / "1"
        _write_planner_capture(retained, first)
        # Completed operations have authoritative final metadata, including
        # captures produced before request receipts included the configuration.
        (retained / "composer_request.json").write_text(
            json.dumps({"base": "https://example.invalid", "request": {"content": bp.load_fixture(first)["intent"]}})
        )
        (retained / "composer_terminal.json").write_text(json.dumps({"status": "completed"}))
        flags.append("--resume")
    exit_code = db.main(flags)
    assert captured == (remaining if outcome == "resume" else list(bp.TRIPWIRE_FIXTURES))
    assert client.steps() == ["POST /api/auth/login", "GET /api/system/status"]
    table = json.loads((tripwire_dir / "tripwire.json").read_text())
    assert [row["fixture"] for row in table] == list(bp.TRIPWIRE_FIXTURES)
    assert all(row["pass"] for row in table[1:])
    if outcome in ("pass", "resume"):
        assert exit_code == 0 and table[0]["pass"] is True
    else:
        assert exit_code == 1 and table[0]["pass"] is False
        if outcome == "capture_exception":
            assert table[0]["excluded"] == "capture" and "capture interrupted" in table[0]["reason"]
        else:
            assert "topology" in table[0]["reason"]


@pytest.mark.parametrize("mode", ["fresh", "different_base", "different_prompt", "partial_request", "unbound_request", "missing_identity"])
def test_cli_refuses_conflicting_evidence_before_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    directory = tmp_path / "r1" / "_tripwire"
    fixture = bp.TRIPWIRE_FIXTURES[-1]
    run_dir = directory / fixture / "1"
    _write_planner_capture(run_dir, fixture)
    (directory / "tripwire.json").write_text("existing report")
    flags = ["--tripwire", "--round", "r1", "--base", "https://example.invalid", "--runs-dir", str(tmp_path)]
    if mode != "fresh":
        flags.append("--resume")
    if mode == "different_base":
        flags[flags.index("--base") + 1] = "https://other.invalid"
    elif mode == "different_prompt":
        meta_path = run_dir / "meta.json"
        meta = json.loads(meta_path.read_text())
        meta["prompt_sha256"] = "0" * 64
        meta_path.write_text(json.dumps(meta))
    elif mode in ("partial_request", "unbound_request", "missing_identity"):
        (run_dir / "meta.json").unlink()
        if mode == "partial_request":
            (run_dir / "composer_request.json").write_text(json.dumps({"base": "https://other.invalid", "request": {"content": "old"}}))
        if mode == "unbound_request":
            (run_dir / "composer_request.json").write_text(
                json.dumps({"base": "https://example.invalid", "request": {"content": bp.load_fixture(fixture)["intent"]}})
            )
    before = {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    def unexpected(*args):
        pytest.fail("conflicting captures must be rejected before credentials, config or transport")

    monkeypatch.setattr(db, "_load_credentials", unexpected)
    monkeypatch.setattr(db, "build_client", unexpected)
    monkeypatch.setattr(db, "read_env_budgets", unexpected)
    assert db.main(flags) == 64
    assert {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("artifact", ["completed", "request_only"])
@pytest.mark.parametrize("changed", ["composer_model", "composer_timeout_seconds", "advisor_model", "composition_turns", "discovery_turns"])
def test_resume_checks_every_fixture_against_the_current_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], artifact: str, changed: str
) -> None:
    directory = tmp_path / "r1" / "_tripwire"
    fixture = bp.TRIPWIRE_FIXTURES[-1]
    run_dir = directory / fixture / "1"
    _write_planner_capture(run_dir, fixture)
    if artifact == "request_only":
        binding = json.loads((run_dir / "meta.json").read_text())["identity"]["binding"]
        for path in run_dir.iterdir():
            path.unlink()
        (run_dir / "composer_request.json").write_text(
            json.dumps(
                {
                    "base": binding["substrate"],
                    "binding": binding,
                    "session_id": "s1",
                    "request": {"content": bp.load_fixture(fixture)["intent"]},
                }
            )
        )
    (directory / "tripwire.json").write_text("previous scores")
    status = {"composer_model": tg.COMPOSER, "composer_timeout_seconds": 600.0}
    budgets = {"advisor_model": tg.ADVISOR, "composition_turns": 30, "discovery_turns": 10}
    config = status if changed in status else budgets
    config[changed] = "another-model" if changed.endswith("_model") else 101
    client = FakeClient({"POST /api/auth/login": lambda c: ok({"access_token": "test"}), "GET /api/system/status": lambda c: ok(status)})
    monkeypatch.setattr(db, "build_client", lambda base: client)
    monkeypatch.setattr(db, "_load_credentials", lambda path: ("operator", "pw"))
    monkeypatch.setattr(db, "read_env_budgets", lambda path: budgets)
    before = {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}
    assert db.main(["--tripwire", "--resume", "--round", "r1", "--base", "https://example.invalid", "--runs-dir", str(tmp_path)]) == 64
    assert "new --round" in capsys.readouterr().err
    assert {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()} == before
    assert client.steps() == ["POST /api/auth/login", "GET /api/system/status"]
