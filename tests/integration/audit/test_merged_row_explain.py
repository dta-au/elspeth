"""Explain the actual contributors to a merge, including partial arrivals."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape import LandscapeDB, explain
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.tui.screens.explain_screen import ExplainScreen, LoadingFailedState


def _fork(name: str, source: str, branches: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "input": source,
        "condition": "True",
        "routes": {"true": "fork", "false": "discard"},
        "on_error": "discard",
        "fork_to": branches,
    }


def _record(tmp_path: Path, policy: str) -> Path:
    source = tmp_path / "input.csv"
    source.write_text("id\n1\n")
    db = tmp_path / "audit.db"
    branches = ["left", "right", "third"] if policy == "quorum" else ["left", "right"]
    merge: dict[str, Any] = {"name": "merged", "branches": branches, "policy": policy, "merge": "union", "on_success": "out"}
    settings: dict[str, Any] = {
        "landscape": {"url": f"sqlite:///{db}"},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
        "sources": {
            "src": {
                "plugin": "csv",
                "on_success": "raw",
                "options": {
                    "path": str(source),
                    "schema": {"mode": "fixed", "fields": ["id: int"]},
                    "on_validation_failure": "discard",
                },
            }
        },
        "gates": [_fork("outer_fork", "raw", branches)],
        "coalesce": [merge],
        "sinks": {
            "out": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {
                    "path": str(tmp_path / "out.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                },
            }
        },
    }
    if policy == "quorum":
        merge["quorum_count"] = 2
    elif policy == "best_effort":
        merge.update(timeout_seconds=60, branches={"left": "processed", "right": "kept"})
        settings["transforms"] = [
            {
                "name": "lose_left",
                "plugin": "value_transform",
                "input": "left",
                "on_success": "processed",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "operations": [{"target": "bonus", "expression": "100 // (row['id'] - 1)"}]},
            },
            {
                "name": "keep_right",
                "plugin": "passthrough",
                "input": "right",
                "on_success": "kept",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
        ]
    elif policy == "nested":
        settings["gates"].append(_fork("inner_fork", "left", ["a", "b"]))
        settings["coalesce"].insert(0, {"name": "inner_merge", "branches": ["a", "b"], "policy": "require_all", "merge": "union"})
        merge.update(policy="require_all", branches={"left": "inner_merge", "right": "right"})
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(settings))
    result = CliRunner().invoke(app, ["--no-dotenv", "run", "--settings", str(path), "--execute"])
    # A partial run can still have a completed merge.
    assert result.exit_code in (0, 1), result.output
    assert (tmp_path / "out.jsonl").is_file(), result.output
    assert json.loads((tmp_path / "out.jsonl").read_text())["id"] == 1
    return db


@pytest.fixture(autouse=True)
def _fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "merged-row-explain")


@pytest.mark.parametrize("policy,counts", [("first", [1]), ("require_all", [2]), ("quorum", [2]), ("best_effort", [1]), ("nested", [2, 2])])
def test_explain_merge(tmp_path: Path, policy: str, counts: list[int]) -> None:
    path = _record(tmp_path, policy)
    with (
        closing(sqlite3.connect(path)) as conn,
        closing(LandscapeDB.from_url(f"sqlite:///{path}", read_only=True, create_tables=False)) as db,
    ):
        reader = RecorderFactory.read_only(db)
        effects = conn.execute(
            "SELECT run_id, result_token_id, effect_id FROM coalesce_effects WHERE status='completed' ORDER BY step_in_pipeline"
        )
        for (run, token, effect), count in zip(effects, counts, strict=True):
            members = conn.execute("SELECT parent_token_id FROM coalesce_effect_members WHERE effect_id=? ORDER BY ordinal", (effect,))
            expected = [parent for (parent,) in members]
            assert len(expected) == count
            result = explain(reader.query, reader.data_flow, run, token_id=token)
            assert result is not None
            assert [parent.token_id for parent in result.parent_tokens] == expected
            response = CliRunner().invoke(
                app, ["--no-dotenv", "explain", "--database", str(path), "--run", run, "--token", token, "--json"]
            )
            assert response.exit_code == 0, response.output
            assert [item["token_id"] for item in json.loads(response.stdout)["parent_tokens"]] == expected
            if policy == "best_effort":
                assert result.parent_tokens[0].lineage_path[-1].member_key == "right"


@pytest.mark.parametrize("damage", ["effect", "parent"])
def test_explain_reports_damaged_outer_merge(tmp_path: Path, damage: str) -> None:
    original = _record(tmp_path, "nested")
    path = tmp_path / "damaged.db"
    with closing(sqlite3.connect(original)) as src, closing(sqlite3.connect(path)) as conn, conn:
        src.backup(conn)
        conn.execute("PRAGMA foreign_keys=ON")
        ((run, token, effect),) = conn.execute(
            "SELECT run_id,result_token_id,effect_id FROM coalesce_effects JOIN token_outcomes "
            "USING (run_id) WHERE result_token_id=token_id AND sink_name='out'"
        )
        if damage == "effect":
            conn.execute("DELETE FROM coalesce_effect_members WHERE effect_id=?", (effect,))
            assert conn.execute("DELETE FROM coalesce_effects WHERE effect_id=?", (effect,)).rowcount == 1
        else:
            assert conn.execute("DELETE FROM token_parents WHERE token_id=? AND ordinal=1", (token,)).rowcount == 1
    with closing(LandscapeDB.from_url(f"sqlite:///{path}", read_only=True, create_tables=False)) as db:
        reader = RecorderFactory.read_only(db)
        with pytest.raises(AuditIntegrityError, match=r"token_parents.*coalesce_effects") as failure:
            explain(reader.query, reader.data_flow, run, token_id=token)
        message = str(failure.value)
        state = ExplainScreen(db, run, token_id=token).state
        assert isinstance(state, LoadingFailedState) and state.error == message
    args = ["--no-dotenv", "explain", "--database", str(path), "--run", run, "--token", token]
    text = CliRunner().invoke(app, [*args, "--no-tui"])
    assert text.exit_code == 1 and isinstance(text.exception, SystemExit)
    assert text.output.splitlines() == [f"Error: {message}"]
    data = CliRunner().invoke(app, [*args, "--json"])
    assert data.exit_code == 1 and isinstance(data.exception, SystemExit)
    assert json.loads(data.stdout) == {"error": message}


def test_cli_explains_first_merge(tmp_path: Path) -> None:
    path = _record(tmp_path, "first")
    with closing(sqlite3.connect(path)) as conn:
        ((run, token, row, parent),) = conn.execute(
            "SELECT run_id, result_token_id, row_id, parent_token_id FROM coalesce_effects JOIN coalesce_effect_members USING (run_id, effect_id)"
        )
    result = CliRunner().invoke(
        app, ["--no-dotenv", "explain", "--database", str(path), "--run", run, "--row", row, "--sink", "out", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["token"]["token_id"] == token
    assert [item["token_id"] for item in data["parent_tokens"]] == [parent]


@pytest.mark.parametrize("damage", ["lost", "only", "both_tables", "swapped", "missing_effect"])
def test_refuse_damaged_merge(tmp_path: Path, damage: str) -> None:
    path = _record(tmp_path, "first" if damage == "only" else "require_all")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        ((run, token, effect),) = conn.execute("SELECT run_id, result_token_id, effect_id FROM coalesce_effects")
        if damage == "missing_effect":
            conn.execute("DELETE FROM coalesce_effect_members WHERE effect_id=?", (effect,))
            assert conn.execute("DELETE FROM coalesce_effects WHERE effect_id=?", (effect,)).rowcount == 1
        elif damage == "swapped":
            for old, new in ((0, 2), (1, 0), (2, 1)):
                assert conn.execute("UPDATE token_parents SET ordinal=? WHERE token_id=? AND ordinal=?", (new, token, old)).rowcount == 1
        else:
            ordinal = 0 if damage == "only" else 1
            assert conn.execute("DELETE FROM token_parents WHERE token_id=? AND ordinal=?", (token, ordinal)).rowcount == 1
            if damage == "both_tables":
                assert conn.execute("DELETE FROM coalesce_effect_members WHERE effect_id=? AND ordinal=1", (effect,)).rowcount == 1
    with closing(LandscapeDB.from_url(f"sqlite:///{path}", read_only=True, create_tables=False)) as db:
        reader = RecorderFactory.read_only(db)
        with pytest.raises(AuditIntegrityError, match=r"token_parents.*coalesce_effects"):
            explain(reader.query, reader.data_flow, run, token_id=token)
