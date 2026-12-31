"""Abandon a leaderless run without disturbing the committed source."""

import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import NodeType, RunStatus, TerminalPath
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    RunSourceLifecycleState,
    run_coordination_table,
    runs_table,
    token_outcomes_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from tests.fixtures.landscape import expire_leader_seat, leader_token_for, make_factory, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import expected_sites, owner_uses
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_cli import _make_jsonl_settings
from tests.unit.core.payload_ledger.test_seat import _image

_RUN = "loading-run"


def _interrupt(db: LandscapeDB, root: Path) -> tuple[RunPayloadStore, set[tuple[str, str, str, str, str, str]]]:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv")
    store = active_run_payload(db, root, _RUN, dependencies=PayloadDependencyPlan.from_graph(graph))
    leader = leader_token_for(db, _RUN)
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, _RUN, "source", node_type=NodeType.SOURCE, plugin_name="csv")
    factory.run_lifecycle.record_run_source(
        source_node_id="source",
        source_name="primary",
        plugin_name="csv",
        config_hash="c" * 64,
        lifecycle_state=RunSourceLifecycleState.LOADING,
        coordination_token=leader,
    )
    row, _ = factory.data_flow.create_row_with_token(
        "source", 0, {"id": 1}, source_row_index=0, ingest_sequence=0, token_id="unfinished", coordination_token=leader
    )
    evidence = expected_sites(store, "rows", row.row_id, [PayloadAssociation("source_data_ref", stable_hash({"id": 1}), True)])
    assert owner_uses(db, "RUN", _RUN) == evidence
    expire_leader_seat(db, _RUN)
    return store, evidence


def _assert_interrupted(db: LandscapeDB, store: RunPayloadStore, evidence: set[tuple[str, str, str, str, str, str]]) -> None:
    with pytest.raises(PayloadAuthorityError):
        store.store(b"late")
    assert owner_uses(db, "RUN", _RUN) == evidence
    with db.read_only_connection() as conn:
        assert conn.scalar(select(runs_table.c.status)) == RunStatus.INTERRUPTED
        seat = run_coordination_table.c
        assert conn.execute(select(seat.leader_epoch, seat.leader_worker_id)).one() == (2, None)
        outcomes = token_outcomes_table.c
        assert conn.execute(select(outcomes.token_id, outcomes.path)).one() == ("unfinished", TerminalPath.ABANDONED)


def _snapshot(db: LandscapeDB) -> tuple[list[list[tuple[object, ...]]], list[str]]:
    with db.read_only_connection() as conn:
        outcomes = list(conn.scalars(select(token_outcomes_table.c.outcome_id)))
    return _image(db), outcomes


@pytest.mark.parametrize("configured", ["registered", "other-store", "unprovisioned"])
def test_cli_abandon_leaderless_payload(tmp_path: Path, configured: str) -> None:
    settings = _make_jsonl_settings(tmp_path)
    configured_root = tmp_path / "payloads"
    if configured == "other-store":
        # Settings point at a real root belonging to a different Landscape.
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'other.db'}") as other:
            provision_payload_root(other, configured_root)
    root = configured_root if configured == "registered" else tmp_path / "registered"
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        store, evidence = _interrupt(db, root)
        before = _snapshot(db)
        runner = CliRunner()
        args = ["--no-dotenv", "abandon", _RUN, "--settings", str(settings), "--format", "json"]
        preview = runner.invoke(app, args)
        assert preview.exit_code == 0, (preview.output, preview.exception)
        facts = json.loads(preview.stdout)
        assert facts["admissible"] and not facts["resumable"] and facts["undecided_tokens"] == 1
        assert _snapshot(db) == before

        result = runner.invoke(app, [*args, "--execute"])
        if configured != "registered":
            assert _snapshot(db) == before
            assert result.exit_code == 1, (result.output, result.exception)
            error = json.loads(result.stderr.strip().splitlines()[-1])
            assert error["event"] == "payload_error" and error["error_type"] == "PayloadBindingError"
            if configured == "other-store":
                assert "payload root identity" in error["error"]
            else:
                assert not list(configured_root.iterdir())
            return
        assert result.exit_code == 0, (result.output, result.exception)
        outcome = json.loads(result.stdout)
        assert outcome["event"] == "abandoned" and outcome["abandoned_tokens"] == 1
        _assert_interrupted(db, store, evidence)


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.testcontainer)])
def test_engine_abandon_leaderless_payload(tmp_path: Path, backend: str) -> None:
    target = nullcontext(f"sqlite:///{tmp_path / 'audit.db'}") if backend == "sqlite" else postgres_test_target(driver="psycopg")
    with target as url, LandscapeDB.from_url(url) as db:
        store, evidence = _interrupt(db, tmp_path / "payloads")
        outcome = abandon_leaderless_run(db, _RUN, payload_binding=store.binding)
        assert outcome.leader_epoch == 2 and outcome.abandoned_tokens == 1
        _assert_interrupted(db, store, evidence)
