"""The output that refuses a row records why, before the fallback writes the row.

Two rows cannot be written by ``bad`` and go to ``fallback``. The run dies
around the fallback's write. After a resume each row is in one file once, and
its state at ``bad`` is closed once, with one route.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.contracts.hashing import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    artifacts_table,
    edges_table,
    node_states_table,
    routing_events_table,
    runs_table,
    sink_effects_table,
    token_outcomes_table,
)
from elspeth.mcp.analyzers.queries import explain_token
from elspeth.web.execution.accounting import load_run_accounting_from_db
from elspeth.web.execution.diagnostics import load_run_diagnostics_from_db
from tests.fixtures.landscape import expire_leader_seat, expire_sink_effect_lease
from tests.integration.cli.test_rejected_rows_that_do_not_fit_their_output import _settings
from tests.integration.cli.test_rows_no_output_can_hold import _status, _without_start_time

runner = CliRunner()

# The child dies hard at the ``nth`` time it reaches ``point``: a seam of a sink
# write, or the moment before one of the two records of a refusal: the route to
# the fallback, then the closed state. They are two transactions.
_CHILD = """
import os
import sys

point, nth, args = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator

seen = 0
complete = ExecutionRepository.complete_node_state
route = ExecutionRepository.record_routing_event


def _reached(name):
    global seen
    if name == point:
        seen += 1
        if seen == nth:
            os._exit(137)


def _complete(self, *positional, **named):
    if "diverted_to" in (named.get("output_data") or {}):
        _reached("before_refusal_is_closed")
    return complete(self, *positional, **named)


def _route(self, *positional, **named):
    if "diversion_reason" in (named.get("reason") or {}):
        _reached("before_route_is_recorded")
    return route(self, *positional, **named)


ExecutionRepository.complete_node_state = _complete
ExecutionRepository.record_routing_event = _route
SinkEffectCoordinator._fault = lambda self, seam: _reached(seam.value)
from elspeth.cli import app

app(args)
"""

# The write to ``fallback`` is the last one: ``out``, ``bad``, ``fallback``.
_FALLBACK_WRITE = {"rejected": 3, "accepted": 2}
# A closed state with the refusal, and exactly one route, the one to the fallback.
_CLOSED_ONCE = ("failed", "SinkDiversion", [("divert", "__failsink__")])


def _prepare(root: Path, kind: str) -> Path:
    """``bad`` is an ASCII file that gets the rejected rows, or every row.

    One row has a letter outside ASCII. Another needs an extra column
    for an ordinary row, or two fields that both need the same heading
    for a rejected row.
    """
    settings = _settings(root, "csv", fallback={"mode": "observed"})
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["sinks"]["bad"]["options"].update(schema={"mode": "observed"}, encoding="ascii")
    if kind == "rejected":
        rows = [
            {"id": 1, "name": "first"},
            {"id": "a", "name": "\u0142"},
            {"id": "b", "name": "held", "note": "kept"},
            {"id": "c", "name": "long", "note": "new", "other": "other"},
        ]
        config["sources"]["rows"]["options"]["field_mapping"] = {"other": "note__fallback"}
        config["sinks"]["bad"]["options"]["headers"] = {"id": "id", "name": "note"}
    else:
        rows = [{"id": 1, "name": "held"}, {"id": 2, "name": "\u0142"}, {"id": 3, "name": "long", "note": "new"}]
        config["sources"]["rows"]["on_success"] = "bad"
        config["sources"]["rows"]["options"].update(schema={"mode": "observed"}, on_validation_failure="discard")
        del config["sinks"]["out"]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return settings


def _die(root: Path, settings: Path, *, point: str, nth: int) -> str:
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
            leased = list(
                conn.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_owner.is_not(None))).scalars()
            )
        expire_leader_seat(db, run_id)
        for effect_id in leased:
            expire_sink_effect_lease(db.engine, effect_id, seconds_ago=1.0)
    finally:
        db.close()
    return run_id


def _refusals(root: Path, run_id: str) -> list[tuple[str, dict[str, object], list[tuple[str, str]]]]:
    """Every state at ``bad`` of a row it refused: status, recorded error, and each route as (mode, edge)."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    states, events, edges = node_states_table.c, routing_events_table.c, edges_table.c
    try:
        with db.connection() as conn:
            found = conn.execute(
                select(states.state_id, states.status, states.error_json)
                .where(states.run_id == run_id, states.node_id.like("sink_bad_%"), states.status != "completed")
                .order_by(states.started_at)
            ).all()
            refusals = []
            for state_id, status, error in found:
                routes = conn.execute(
                    select(events.mode, edges.label)
                    .join_from(routing_events_table, edges_table, events.edge_id == edges.edge_id)
                    .where(events.state_id == state_id)
                ).all()
                refusals.append((status, {} if error is None else json.loads(error), [(mode, label) for mode, label in routes]))
            return refusals
    finally:
        db.close()


@pytest.mark.parametrize("kind", ["rejected", "accepted"])
@pytest.mark.parametrize(
    ("point", "nth", "with_words"),
    [
        ("before_route_is_recorded", 1, 0),
        ("before_route_is_recorded", 2, 1),
        ("before_refusal_is_closed", 1, 0),
        ("before_refusal_is_closed", 2, 1),
        ("before_reservation", None, 2),
        ("after_plan_cas", None, 2),
        ("after_return_before_finalize", None, 2),
        ("after_finalize_before_response", None, 2),
    ],
)
def test_each_refusal_is_recorded_once_and_the_resumed_run_can_be_repeated(
    tmp_path: Path, kind: str, point: str, nth: int | None, with_words: int
) -> None:
    uncut = tmp_path / "uncut"
    settings_of_uncut = _prepare(uncut, kind)
    expected = runner.invoke(app, ["run", "--settings", str(settings_of_uncut), "--execute", "--format", "json"])
    uncut_id = json.loads(expected.output.strip().splitlines()[-1])["run_id"]
    live = _refusals(uncut, uncut_id)
    words = {str(error["exception"]) for _status_, error, _routes in live}
    kinds: dict[str, str] = {}
    for _, error, _ in live:
        context = error["context"]
        assert isinstance(context, dict)
        kinds[context["diversion_reason_hash"]] = context["diversion_kind"]
    assert set(kinds.values()) == {"output_encoding_failed", "output_schema_mismatch"}
    assert len(words) == 2
    if kind == "rejected":
        assert (uncut / "bad.csv").read_text().splitlines() == ["id,note,note__fallback", "b,held,kept"]
    root = tmp_path / "cut"
    settings = _prepare(root, kind)
    run_id = _die(root, settings, point=point, nth=_FALLBACK_WRITE[kind] if nth is None else nth)
    closed: set[str] = set()
    for status, error, _ in _refusals(root, run_id):
        if status == "failed":
            context = error["context"]
            assert isinstance(context, dict)
            closed.add(context["diversion_reason_hash"])
    assert len(closed) == with_words

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert (resumed.exit_code, _status(root)) == (expected.exit_code, _status(uncut)), resumed.output
    for name in ("out.csv", "bad.csv", "fallback.jsonl"):
        assert _without_start_time(root / name) == _without_start_time(uncut / name)
    refusals = _refusals(root, run_id)
    assert [(status, error.get("type"), routes) for status, error, routes in refusals] == [_CLOSED_ONCE] * 2
    recorded = [str(error["exception"]) for _status_, error, _routes in refusals]
    # What the dead process had not recorded yet is known by its hash alone.
    assert sum(text in words for text in recorded) == with_words
    hashes = {stable_hash({"diversion_reason": text}) for text in words}
    assert set(kinds) == hashes
    assert set(recorded) <= words | {f"effect-diversion:{digest}" for digest in hashes}
    resumed_kinds: dict[str, str] = {}
    for _, error, _ in refusals:
        context = error["context"]
        assert isinstance(context, dict)
        resumed_kinds[context["diversion_reason_hash"]] = context["diversion_kind"]
    assert resumed_kinds == {digest: kinds[digest] if digest in closed else "output_rejected" for digest in hashes}

    written = {path.name: path.read_bytes() for path in root.iterdir() if path.suffix in (".csv", ".jsonl")}
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    for mode in ("replay", "verify"):
        repeat = root / f"{mode}.yaml"
        repeat.write_text(
            yaml.safe_dump(config | {"run_mode": mode, "replay_from": run_id, "concurrency": {"max_workers": 1}}, sort_keys=False),
            encoding="utf-8",
        )
        repeated = runner.invoke(app, ["run", "--settings", str(repeat), "--execute"])
        assert repeated.exit_code == expected.exit_code, repeated.output
    assert {path.name: path.read_bytes() for path in root.iterdir() if path.suffix in (".csv", ".jsonl")} == written


@pytest.mark.parametrize("kind", ["rejected", "accepted"])
def test_an_abandoned_run_never_says_that_the_fallback_has_the_rows(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "cut"
    settings = _prepare(root, kind)
    run_id = _die(root, settings, point="before_reservation", nth=_FALLBACK_WRITE[kind])

    # The run could still be resumed, so its undecided rows get no end.
    abandoned = runner.invoke(app, ["abandon", run_id, "--settings", str(settings), "--execute"])

    assert (abandoned.exit_code, _status(root)) == (0, "interrupted"), abandoned.output
    assert not (root / "fallback.jsonl").exists()
    assert [(status, error.get("type"), routes) for status, error, routes in _refusals(root, run_id)] == [_CLOSED_ONCE] * 2
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            refused = list(
                conn.execute(
                    select(node_states_table.c.token_id).where(
                        node_states_table.c.node_id.like("sink_bad_%"), node_states_table.c.status == "failed"
                    )
                ).scalars()
            )
            assert conn.execute(select(token_outcomes_table.c.path).where(token_outcomes_table.c.token_id.in_(refused))).all() == []
            assert (
                conn.execute(select(artifacts_table.c.artifact_id).where(artifacts_table.c.sink_node_id.like("sink_fallback_%"))).all()
                == []
            )
        accounting = load_run_accounting_from_db(db, landscape_run_id=run_id)
        assert (accounting.tokens.structural, accounting.tokens.pending) == (0, 2)
        diagnostics = load_run_diagnostics_from_db(db, run_id=run_id, landscape_run_id=run_id, run_status="cancelled")
        assert [token.terminal_outcome for token in diagnostics.tokens if token.token_id in refused] == [None, None]
        assert not [artifact for artifact in diagnostics.artifacts if "fallback" in artifact.sink_node_id]
        reader = RecorderFactory(db)
        for token_id in refused:
            told = explain_token(db, reader, run_id, token_id=token_id)
            assert told is not None
            assert told["outcome"] is None
            assert not [
                state for state in told["node_states"] if state["node_id"].startswith("sink_fallback_") and state["status"] == "completed"
            ]
    finally:
        db.close()


def test_a_recorded_reason_that_contradicts_the_write_is_refused_on_resume(tmp_path: Path) -> None:
    root = tmp_path / "cut"
    settings = _prepare(root, "accepted")
    run_id = _die(root, settings, point="before_reservation", nth=_FALLBACK_WRITE["accepted"])
    states = node_states_table.c
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.write_connection() as conn:
            state_id, text = conn.execute(
                select(states.state_id, states.error_json).where(states.node_id.like("sink_bad_%"), states.status == "failed").limit(1)
            ).one()
            error = json.loads(text)
            error["context"]["diversion_reason_hash"] = "0" * 64
            conn.execute(update(node_states_table).where(states.state_id == state_id).values(error_json=json.dumps(error)))
    finally:
        db.close()

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 4, resumed.output
    assert "recorded reason disagrees with the output's write result" in resumed.output
    assert not (root / "fallback.jsonl").exists()
