"""Replay and verify repeat a run in which the quarantine output refused rows that the source had rejected.

The end of such a row names the fallback, or the discard, and no longer the
quarantine output. The row's own records must agree on the way there.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _settings

runner = CliRunner()

_ENDS = {"fallback": "sink_fallback_to_failsink", "discard": "sink_discarded", "refused_there_too": "sink_discarded"}


def _live_run(root: Path, *, refusal: str, way: str) -> tuple[Path, str, int]:
    """Run once with two rejected rows that ``bad`` refuses and one that it writes."""
    fallback: dict[str, object] | None = None if way == "discard" else {"mode": "observed"}
    settings = _settings(root, "csv", fallback=fallback)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    if refusal == "encoding":
        rows = [{"id": 1, "name": "first"}, {"id": "a", "name": "\u0142"}, {"id": "b", "name": "held"}, {"id": "c", "name": "\u0142\u0142"}]
        (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        config["sinks"]["bad"]["options"].update(schema={"mode": "observed"}, encoding="ascii")
    if way == "refused_there_too":
        config["sinks"]["fallback"]["options"]["schema"] = {"mode": "observed", "required_fields": ["absent"]}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    live = runner.invoke(app, ["run", "--settings", str(settings), "--execute", "--format", "json"])
    assert live.exit_code == 1, live.output
    run_id = json.loads(live.output.strip().splitlines()[-1])["run_id"]
    return settings, run_id, live.exit_code


def _repeat(settings: Path, run_id: str, mode: str):
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config |= {"run_mode": mode, "replay_from": run_id, "concurrency": {"max_workers": 1}}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return runner.invoke(app, ["run", "--settings", str(settings), "--execute"])


def _files(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in root.iterdir() if path.suffix in (".csv", ".jsonl")}


def _ends(root: Path) -> dict[str, list[tuple[str, str, str | None]]]:
    """Per run, the recorded end of every row."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            ends: dict[str, list[tuple[str, str, str | None]]] = {run: [] for run in conn.execute(select(runs_table.c.run_id)).scalars()}
            outcomes = token_outcomes_table.c
            for run, path, sink, error_hash in conn.execute(
                select(outcomes.run_id, outcomes.path, outcomes.sink_name, outcomes.error_hash)
            ):
                ends[run].append((path, sink, error_hash))
    finally:
        db.close()
    return {run: sorted(rows, key=str) for run, rows in ends.items()}


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize(
    ("refusal", "way"),
    [("encoding", "fallback"), ("encoding", "discard"), ("encoding", "refused_there_too"), ("schema", "fallback"), ("schema", "discard")],
)
def test_the_repeated_run_gives_every_row_the_same_end_and_writes_nothing(tmp_path: Path, refusal: str, way: str, mode: str) -> None:
    root = tmp_path / "run"
    settings, run_id, exit_code = _live_run(root, refusal=refusal, way=way)
    written = _files(root)

    repeated = _repeat(settings, run_id, mode)

    assert repeated.exit_code == exit_code, repeated.output
    assert _files(root) == written
    ends = _ends(root)
    assert len(ends) == 2
    assert [path for path, _sink, _hash in ends[run_id]].count(_ENDS[way]) == 2
    assert len({json.dumps(rows) for rows in ends.values()}) == 1


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize(
    ("way", "change"), [("fallback", "end"), ("fallback", "refusal"), ("fallback", "written"), ("discard", "end"), ("discard", "refusal")]
)
def test_an_end_that_the_rows_own_states_contradict_is_refused(tmp_path: Path, way: str, change: str, mode: str) -> None:
    root = tmp_path / "run"
    settings, run_id, _exit_code = _live_run(root, refusal="encoding", way=way)
    outcomes, states = token_outcomes_table, node_states_table
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.write_connection() as conn:
            token_id = conn.execute(select(outcomes.c.token_id).where(outcomes.c.path == _ENDS[way])).scalars().first()
            if change == "end":
                other = (
                    {"outcome": "failure", "path": "sink_discarded", "sink_name": "__discard__"}
                    if way == "fallback"
                    else {"outcome": "transient", "path": "sink_fallback_to_failsink", "sink_name": "fallback"}
                )
                changed = conn.execute(update(outcomes).where(outcomes.c.token_id == token_id).values(**other))
            else:
                step = 1 if change == "refusal" else 2
                state = conn.execute(select(states).where(states.c.token_id == token_id, states.c.step_index == step)).mappings().one()
                error = json.dumps({"exception": "x", "phase": "write", "type": "SomethingElse"}, separators=(",", ":"))
                changed = conn.execute(
                    update(states).where(states.c.state_id == state["state_id"]).values(status="failed", error_json=error)
                )
            assert changed.rowcount == 1
    finally:
        db.close()

    refused = _repeat(settings, run_id, mode)

    assert refused.exit_code == 4, refused.output
    assert "the refusal by the quarantine output disagrees with the row's end" in refused.output
