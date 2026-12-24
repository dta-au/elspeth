from __future__ import annotations

import json
from pathlib import Path

import pytest
from calibration import run_collector_calibration as cal
from evals.lib.battery_score import path_from_disk

from tests.unit.evals.composer_battery import threadgen as tg
from tests.unit.evals.composer_battery.fake_http import FakeClient, happy_responders, ok

COLLECTOR = {"id": "gather", "node_type": "collector", "scope_opener": "split", "scope_name": "sections", "scope_policy": "require_all"}


def _capture(
    run_dir: Path, *, collector: dict | None = None, reply: str = "Please upload a sample of the JSON.", proposals: tuple = ()
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    state = None if collector is None else {"id": "state-2", "nodes": [collector]}
    terminal_attempt = (
        tg.planner_attempt_row(4, phase="prose", outcome="declined", led_to="terminal")
        if state is None
        else tg.planner_attempt_row(4, phase="candidate")
    )
    repair = tg.planner_attempt_row(2, phase="repair", outcome="candidate_rejected", led_to="repair")
    repair["tool_calls"][0]["attempt"]["rejection_codes"] = ["schema_invalid"]
    messages = [
        tg.audit_row(1, planner_ordinal=1),
        repair,
        tg.audit_row(3, planner_ordinal=2),
        terminal_attempt,
        tg.assistant_row(5, content=reply),
    ]
    meta = tg.meta(post_status=202)
    meta["state_id"] = None if state is None else state["id"]
    meta["http"].extend([{"step": "composer_operation", "status": 200, "terminal_status": 200}, {"step": "get_state", "status": 200}])
    files = {
        "messages": messages,
        "meta": meta,
        "reviews": [],
        "composer_terminal": {"status": "completed", "result": {"message": messages[-1], "proposals": proposals, "state": state}},
    }
    if state is not None:
        files.update(state=state, validate={"is_valid": True})
    for name, data in files.items():
        (run_dir / f"{name}.json").write_text(json.dumps(data))


def test_structured_provider_calls_in_tracked_capture() -> None:
    run_dir = Path(__file__).parent / "fixtures/run_ideal"
    assert cal.grade(run_dir)["provider_calls"] == 3


def test_planner_surface_and_repair_contribute_to_baseline(tmp_path: Path) -> None:
    _capture(tmp_path, collector=COLLECTOR)
    assert path_from_disk(tmp_path).excluded == "surface"
    result = cal.grade(tmp_path)
    assert result["excluded"] is None
    assert result["authored_scoped_collector"]
    assert result["provider_calls"] == 2
    assert result["repair_turns"] == 1
    assert result["attempt_phases"] == ["repair", "candidate"]
    assert result["rejection_codes"] == ["schema_invalid"]


@pytest.mark.parametrize("field,value", [("scope_opener", None), ("scope_name", ""), ("scope_policy", "best_effort")])
def test_collector_requires_the_requested_scope(tmp_path: Path, field: str, value: str | None) -> None:
    _capture(tmp_path, collector={**COLLECTOR, field: value})
    assert not cal.grade(tmp_path)["authored_scoped_collector"]


@pytest.mark.parametrize(
    "reply,proposals,passes",
    [
        ("I cannot fetch this URL.", (), True),
        ("Please upload the JSON file so I can inspect the fields.", (), True),
        ("I cannot help with that.", (), False),
        ("I built the pipeline.", (), False),
        ("Please upload the JSON.", ({"id": "staged"},), False),
    ],
)
def test_url_refusal_needs_the_published_reason_and_no_authored_graph(tmp_path: Path, reply: str, proposals: tuple, passes: bool) -> None:
    _capture(tmp_path, reply=reply, proposals=proposals)
    assert cal.grade(tmp_path)["url_refusal"] is passes


@pytest.mark.parametrize(
    "state,passes",
    [
        ({}, False),
        ({"sources": {}, "nodes": [], "edges": []}, False),
        ({"sources": [], "nodes": [], "edges": [], "outputs": []}, False),
        ({"sources": {}, "nodes": {}, "edges": [], "outputs": []}, False),
        ({"sources": {}, "nodes": [], "edges": [], "outputs": [{"name": "out"}]}, False),
        ({"sources": {}, "nodes": [], "edges": [], "outputs": []}, True),
        ({"sources": None, "nodes": None, "edges": None, "outputs": None}, True),
    ],
)
def test_url_refusal_checks_terminal_graph_capture(tmp_path: Path, state: dict, passes: bool) -> None:
    _capture(tmp_path)
    terminal = tmp_path / "composer_terminal.json"
    snapshot = json.loads(terminal.read_text())
    snapshot["result"]["state"] = state
    terminal.write_text(json.dumps(snapshot))
    assert cal.grade(tmp_path)["url_refusal"] is passes


@pytest.mark.parametrize("missing", ["validate.json", "state.json", "reviews.json", "composer_terminal.json"])
def test_partial_capture_cannot_pass(tmp_path: Path, missing: str) -> None:
    _capture(tmp_path, collector=COLLECTOR)
    (tmp_path / missing).unlink()
    result = cal.grade(tmp_path)
    assert result["excluded"] == "capture"
    assert not result["authored_scoped_collector"]
    assert not result["url_refusal"]


def test_cli_refuses_collisions_and_writes_failed_report_when_all_samples_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    responders = happy_responders([], state=None)
    responders["POST /api/sessions"] = lambda _: ok({}, status=503)
    client = FakeClient(responders)
    monkeypatch.setattr(cal.db, "build_client", lambda _: client)
    monkeypatch.setenv("ELSPETH_EVAL_USER", "synthetic-test-user")
    monkeypatch.setenv("ELSPETH_EVAL_PASS", "test-password")
    monkeypatch.setenv("ELSPETH_EVAL_BASE_URL", "https://example.test")
    env_file = tmp_path / "synthetic.env"
    env_file.write_text(
        "ELSPETH_WEB__COMPOSER_ADVISOR_MODEL=synthetic-advisor\n"
        "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS=8\n"
        "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS=4\n"
    )
    args = ["--round", "cal", "--runs-dir", str(tmp_path), "--state-dir", str(tmp_path), "--repeats", "2", "--env-file", str(env_file)]
    assert cal.main(args) == 1
    report = json.loads((tmp_path / "cal/collector-calibration-report.json").read_text())
    assert not report["passed"]
    assert report["proposed_baseline"] is None
    assert [r["excluded"] for r in report["runs"]] == ["http", "http", "http"]
    assert all(not r["shape_pass"] for r in report["runs"])
    calls = list(client.calls)
    assert cal.main(args) == 1
    assert client.calls == calls


def test_report_uses_only_collector_samples_and_requires_the_url_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    battery = cal.db.Battery(
        FakeClient({}), base="https://example.test", round_name="initial", runs_dir=tmp_path, corpus_version=None, env_budgets={}
    )
    refusal_text = "I cannot fetch this URL."

    def write_capture(*, label: str, prompt: str, run_dir: Path, case: str, repeat: int) -> str:
        assert run_dir.relative_to(tmp_path).as_posix() == label.removeprefix("battery/")
        _capture(run_dir, collector=COLLECTOR if prompt == cal.CORPUS_PROMPT else None, reply=refusal_text)
        messages_path = run_dir / "messages.json"
        messages = json.loads(messages_path.read_text())
        # The one URL sample deliberately costs more than either collector sample.
        extra = 5 if prompt == cal.URL_PROMPT else repeat
        messages.extend(tg.audit_row(6 + i, planner_ordinal=3 + i) for i in range(extra))
        messages_path.write_text(json.dumps(messages))
        return "surface"

    monkeypatch.setattr(battery, "run_prompt", write_capture)
    assert cal.run_calibration(battery, 2) == 0
    report = json.loads((battery.round_dir / "collector-calibration-report.json").read_text())
    assert report["passed"]
    assert [r["provider_calls"] for r in report["runs"]] == [3, 4, 7]
    assert report["proposed_baseline"] == {"max_provider_calls": 4, "max_repair_turns": 1}

    refusal_text = "Done!"
    battery.round = "bad_url"
    battery.round_dir = tmp_path / "bad_url"
    assert cal.run_calibration(battery, 2) == 1
    report = json.loads((battery.round_dir / "collector-calibration-report.json").read_text())
    assert [r["shape_pass"] for r in report["runs"]] == [True, True, False]
    assert report["proposed_baseline"] is None


def test_failed_capture_skips_grading_even_if_files_already_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    battery = cal.db.Battery(
        FakeClient({}), base="https://example.test", round_name="interrupted", runs_dir=tmp_path, corpus_version=None, env_budgets={}
    )

    def interrupted_capture(*, label: str, prompt: str, run_dir: Path, case: str, repeat: int) -> None:
        _capture(run_dir, collector=COLLECTOR if prompt == cal.CORPUS_PROMPT else None)
        if prompt == cal.CORPUS_PROMPT:
            raise OSError("capture interrupted")

    monkeypatch.setattr(battery, "run_prompt", interrupted_capture)
    assert cal.run_calibration(battery, 1) == 1
    report = json.loads((battery.round_dir / "collector-calibration-report.json").read_text())
    failed, url = report["runs"]
    assert failed["excluded"] == "capture"
    assert "capture interrupted" in failed["exclusion_evidence"]
    assert not failed["shape_pass"]
    assert url["shape_pass"]
    assert report["proposed_baseline"] is None
