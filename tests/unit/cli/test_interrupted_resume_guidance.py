"""Unit tests for the interrupted-run resume guidance emitters.

elspeth-1f5b83cd28 / observation elspeth-obs-d8958eb450: after a graceful
shutdown the CLI must suggest ``elspeth resume ... --execute`` only when the
shared source-lifecycle gate and the resume baseline say the resume can
succeed; otherwise it prints the refuse reason. Guidance must never raise —
the interrupted exit contract (exit 3) survives any check failure.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from sqlalchemy import Connection, update

from elspeth.cli import _emit_interrupted, _emit_interrupted_from_url, _emit_interrupted_resume_guidance
from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import EmptyResumeStateError, GracefulShutdownError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import nodes_table, run_coordination_table, run_sources_table, runs_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import insert_crashed_leader_seat, leader_token_for, make_landscape_db
from tests.helpers.checkpoint import checkpoint_draft, current_run_manifest_json, remove_recorded_engine_version


@pytest.fixture
def db() -> LandscapeDB:
    return make_landscape_db()


def _insert_interrupted_run(conn: Connection, run_id: str, *, lifecycle_state: str | None) -> None:
    conn.execute(
        runs_table.insert().values(
            run_id=run_id,
            started_at=datetime.now(UTC),
            config_hash=fake_sha256("cfg"),
            settings_json="{}",
            payload_mode=PayloadRunMode.AUDIT_ONLY,
            rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
            canonical_version=CANONICAL_VERSION,
            runtime_val_manifest_json=current_run_manifest_json(),
            status=RunStatus.INTERRUPTED,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
    )
    # A run written by raw SQL has no seat; the checkpoint below is written
    # under the lapsed seat the interrupted leader left (ADR-048 §5 read-back).
    insert_crashed_leader_seat(conn, run_id=run_id)
    if lifecycle_state is None:
        return  # Interrupted before graph registration.
    for node_id, node_type in (("source-node", NodeType.SOURCE), ("checkpoint-node", NodeType.TRANSFORM)):
        conn.execute(
            nodes_table.insert().values(
                node_id=node_id,
                run_id=run_id,
                plugin_name="test",
                node_type=node_type,
                plugin_version="1.0.0",
                determinism=Determinism.DETERMINISTIC,
                config_hash=fake_sha256("node_cfg"),
                config_json="{}",
                registered_at=datetime.now(UTC),
            )
        )
    conn.execute(
        run_sources_table.insert().values(
            run_id=run_id,
            source_node_id="source-node",
            source_name="primary",
            plugin_name="test_source",
            lifecycle_state=lifecycle_state,
            config_hash=fake_sha256("src_cfg"),
            schema_json="{}",
            schema_contract_json=None,
            schema_contract_hash=None,
            field_resolution_json=None,
            recorded_at=datetime.now(UTC),
        )
    )


def _create_checkpoint(db: LandscapeDB, run_id: str, *, sequence_number: int = 1) -> None:
    graph = ExecutionGraph()
    graph.add_node("checkpoint-node", node_type=NodeType.TRANSFORM, plugin_name="test", config={})
    CheckpointManager(db).create_checkpoint(
        draft=checkpoint_draft(run_id=run_id, sequence_number=sequence_number, graph=graph),
        coordination_token=leader_token_for(db, run_id),
    )


def test_baseline_without_recorded_sources_prints_refusal(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-no-sources"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state=None)
    _create_checkpoint(db, run_id, sequence_number=0)

    _emit_interrupted_resume_guidance(db, run_id)

    out = capsys.readouterr().out
    assert "--execute" not in out
    assert f"This run cannot be resumed: {EmptyResumeStateError(run_id=run_id)}" in out


@pytest.mark.parametrize("lifecycle_state", ["exhausted", "interrupted"])
def test_a_run_whose_end_was_not_recorded_says_when_its_resume_is_accepted(
    db: LandscapeDB, capsys: pytest.CaptureFixture[str], lifecycle_state: str
) -> None:
    """The leader that still counts as live is the process that prints this. What rules out a resume for good is still said."""
    run_id = "run-guidance-end-not-recorded"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state=lifecycle_state)
    _create_checkpoint(db, run_id)
    with db.write_connection() as conn:
        conn.execute(update(runs_table).values(status=RunStatus.RUNNING))
        conn.execute(update(run_coordination_table).values(leader_heartbeat_expires_at=datetime.now(UTC) + timedelta(seconds=60)))

    _emit_interrupted_resume_guidance(db, run_id, rows_in_work=2)

    out = capsys.readouterr().out
    assert "live leader" not in out and "elspeth join" not in out
    if lifecycle_state == "interrupted":
        assert "This run cannot be resumed:" in out and "--execute" not in out
        return
    assert "cannot be resumed" not in out
    assert "Rows in work, waiting for resume: 2" in out
    assert (
        "The end of this run could not be recorded. A resume is refused until this process no longer counts as working on the run, "
        f"at most 80 seconds from now. Then resume with: elspeth resume {run_id} --execute"
    ) in out


def test_incomplete_source_prints_refusal_not_execute_suggestion(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-interrupted"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state="interrupted")
    _create_checkpoint(db, run_id)

    _emit_interrupted_resume_guidance(db, run_id)

    out = capsys.readouterr().out
    assert "This run cannot be resumed:" in out
    assert "primary=interrupted" in out
    assert "--execute" not in out


def test_complete_source_with_baseline_suggests_execute(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-resumable"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state="exhausted")
    _create_checkpoint(db, run_id)

    _emit_interrupted_resume_guidance(db, run_id)

    assert f"Resume with: elspeth resume {run_id} --execute" in capsys.readouterr().out


def test_canonical_version_change_prints_refusal_instead_of_execute(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-canonical"
    previous_version = "sha256-rfc8785-previous"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state="exhausted")
        conn.execute(runs_table.update().where(runs_table.c.run_id == run_id).values(canonical_version=previous_version))
    _create_checkpoint(db, run_id)

    _emit_interrupted_resume_guidance(db, run_id)

    out = capsys.readouterr().out
    assert "--execute" not in out
    assert f"This run cannot be resumed: canonical version changed from {previous_version!r} to {CANONICAL_VERSION!r}" in out


def test_earlier_release_prints_restart_instead_of_execute(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-earlier"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state="exhausted")
    _create_checkpoint(db, run_id)
    remove_recorded_engine_version(db, run_id)

    _emit_interrupted_resume_guidance(db, run_id)

    out = capsys.readouterr().out
    assert "This run cannot be resumed:" in out
    assert "an earlier release" in out
    assert "Restart the pipeline from the beginning." in out
    assert "--execute" not in out


def test_missing_baseline_prints_refusal(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    run_id = "run-guidance-no-baseline"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state="exhausted")

    _emit_interrupted_resume_guidance(db, run_id)

    out = capsys.readouterr().out
    assert "no resume baseline exists" in out
    assert "--execute" not in out


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_nonlive_run_with_complete_source_never_suggests_execute(
    db: LandscapeDB, capsys: pytest.CaptureFixture[str], mode: RunMode
) -> None:
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, "original", lifecycle_state="exhausted")
        _insert_interrupted_run(conn, "attempt", lifecycle_state="exhausted")
        conn.execute(runs_table.update().where(runs_table.c.run_id == "attempt").values(run_mode=mode.value, replay_from_run_id="original"))
    _create_checkpoint(db, "attempt")

    _emit_interrupted_resume_guidance(db, "attempt")
    out = capsys.readouterr().out
    assert f"Cannot resume {mode.value} run" in out
    assert "--execute" not in out


def test_nonlive_run_refusal_precedes_incomplete_source(db: LandscapeDB, capsys: pytest.CaptureFixture[str]) -> None:
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, "original", lifecycle_state="exhausted")
        _insert_interrupted_run(conn, "attempt", lifecycle_state="interrupted")
        conn.execute(
            runs_table.update().where(runs_table.c.run_id == "attempt").values(run_mode=RunMode.REPLAY.value, replay_from_run_id="original")
        )
    _create_checkpoint(db, "attempt")

    _emit_interrupted_resume_guidance(db, "attempt")

    out = capsys.readouterr().out
    assert "Cannot resume replay run" in out
    assert "primary=interrupted" not in out
    assert "--execute" not in out


def test_gate_failure_degrades_to_probe_suggestion(
    db: LandscapeDB, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import elspeth.core.checkpoint.recovery as recovery_module

    def _boom(_db: LandscapeDB, _run_id: str) -> None:
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(recovery_module, "check_source_lifecycle_resumable", _boom)

    _emit_interrupted_resume_guidance(db, "run-guidance-degraded")

    out = capsys.readouterr().out
    assert "Resumability check failed" in out
    assert "gate exploded" in out
    assert "probe with: elspeth resume run-guidance-degraded" in out
    assert "--execute" not in out


@pytest.mark.parametrize("output_format", ["console", "json"])
def test_interrupted_report_survives_an_unopenable_audit_database(
    capsys: pytest.CaptureFixture[str], output_format: Literal["console", "json"]
) -> None:
    stopped = GracefulShutdownError(rows_processed=3, run_id="run-guidance-bad-url")
    _emit_interrupted_from_url("not-a-valid-url", None, stopped, output_format)

    out = capsys.readouterr().out
    unreadable = "The failure report could not be read from the audit database."
    if output_format == "json":
        event = json.loads(out)
        assert (event["event"], event["run_id"], event["rows_processed"]) == ("interrupted", stopped.run_id, 3)
        assert event["rows_not_completed_error"]["message"] == unreadable
        assert "rows_not_completed_total" not in event
        return
    assert "Pipeline interrupted after 3 rows." in out
    assert unreadable in out
    assert "Resumability check failed" in out
    assert "probe with: elspeth resume run-guidance-bad-url" in out
    assert "--execute" not in out


@pytest.mark.parametrize("unreadable", ["the_count", "the_failure_list"])
def test_one_part_of_the_interrupted_report_that_cannot_be_read_does_not_take_the_other_with_it(
    db: LandscapeDB, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    import elspeth.cli as cli_module
    from elspeth.core.landscape.scheduler import SchedulerReadModel

    with db.write_connection() as conn:
        _insert_interrupted_run(conn, "run-report-parts", lifecycle_state="exhausted")

    def no_answer(*_arguments: object, **_named: object) -> None:
        raise RuntimeError("the store gave no answer")

    if unreadable == "the_count":
        monkeypatch.setattr(SchedulerReadModel, "count_work_awaiting_resume", no_answer)
    else:
        monkeypatch.setattr(cli_module, "_completion_failures", no_answer)

    _emit_interrupted(db, GracefulShutdownError(rows_processed=3, run_id="run-report-parts"), "json", command="Pipeline")

    event = json.loads(capsys.readouterr().out)
    assert (event["event"], event["rows_processed"]) == ("interrupted", 3)
    if unreadable == "the_count":
        assert "rows_waiting_for_resume" not in event
        assert (event["rows_not_completed_total"], "rows_not_completed_error" in event) == (0, False)
    else:
        assert event["rows_waiting_for_resume"] == 0
        assert event["rows_not_completed_error"]["error_type"] == "RuntimeError"


@pytest.mark.parametrize(
    ("lifecycle_state", "the_count_line", "the_next_line"),
    [
        pytest.param("exhausted", "Rows in work, waiting for resume: 1", "Resume with: elspeth resume", id="a_run_that_can_be_resumed"),
        pytest.param(
            "interrupted", "Rows in work when the run stopped: 1", "This run cannot be resumed:", id="a_run_that_cannot_be_resumed"
        ),
    ],
)
def test_the_report_says_rows_wait_for_a_resume_only_when_the_run_can_be_resumed(
    db: LandscapeDB,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    lifecycle_state: str,
    the_count_line: str,
    the_next_line: str,
) -> None:
    from elspeth.core.landscape.scheduler import SchedulerReadModel

    run_id = f"run-report-{lifecycle_state}"
    with db.write_connection() as conn:
        _insert_interrupted_run(conn, run_id, lifecycle_state=lifecycle_state)
    _create_checkpoint(db, run_id)
    monkeypatch.setattr(SchedulerReadModel, "count_work_awaiting_resume", lambda _self, *, run_id: (1, 1))

    _emit_interrupted(db, GracefulShutdownError(rows_processed=3, run_id=run_id), "console", command="Pipeline")

    lines = capsys.readouterr().out.splitlines()
    (count_at,) = [index for index, line in enumerate(lines) if line.startswith("Rows in work")]
    assert lines[count_at] == the_count_line
    assert lines[count_at + 1].startswith(the_next_line)
    assert ("waiting for resume" in lines[count_at]) == (lifecycle_state == "exhausted")


def test_the_machine_report_keeps_its_count_of_rows_in_work_whatever_the_resume_check_says(
    db: LandscapeDB, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from elspeth.core.landscape.scheduler import SchedulerReadModel

    with db.write_connection() as conn:
        _insert_interrupted_run(conn, "run-report-machine", lifecycle_state="interrupted")
    _create_checkpoint(db, "run-report-machine")
    monkeypatch.setattr(SchedulerReadModel, "count_work_awaiting_resume", lambda _self, *, run_id: (1, 1))

    _emit_interrupted(db, GracefulShutdownError(rows_processed=3, run_id="run-report-machine"), "json", command="Pipeline")

    assert json.loads(capsys.readouterr().out)["rows_waiting_for_resume"] == 1
