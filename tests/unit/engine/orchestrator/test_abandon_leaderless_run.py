# tests/unit/engine/orchestrator/test_abandon_leaderless_run.py
"""Operator finalization of a leaderless RUNNING run (elspeth-5dd23f4df9).

A leader that dies mid-run leaves the run RUNNING with an expired seat. Its
sources are still ``loading`` (the ingest loop records EXHAUSTED only after
the last row's traversal returns), so ``elspeth resume`` refuses with
``IncompleteSourceResumeError`` — correctly — and before this module no verb
could finalize the run. ``abandon_leaderless_run`` takes the dead seat through
the same takeover CAS resume uses, finalizes INTERRUPTED under that token (so
the ADR-038 sweep records ``(NULL, ABANDONED)`` for every undecided token
exactly when resume would refuse), departs the followers, and vacates the
seat.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from elspeth.contracts import RunStatus
from elspeth.contracts.checkpoint import CheckpointDraft, ResumeRefusalCause
from elspeth.contracts.enums import NodeType, RunMode, TerminalPath
from elspeth.contracts.errors import AbandonRefusedError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    RunSourceLifecycleState,
    run_coordination_events_table,
    run_workers_table,
    runs_table,
    token_outcomes_table,
)
from elspeth.engine.orchestrator import abandon as abandon_module
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run, inspect_leaderless_run
from tests.fixtures.landscape import (
    RecorderSetup,
    expire_leader_seat,
    leader_coordination_token,
    make_recorder_with_run,
    register_test_node,
    register_test_worker,
)

_TOPOLOGY_HASH = "a" * 64
_LEADER_WORKER_ID = "worker:run-leaderless:dead-leader"
_FOLLOWER_WORKER_ID = "worker:run-leaderless:follower"


def _leaderless_run(
    *,
    lifecycle_state: RunSourceLifecycleState = RunSourceLifecycleState.LOADING,
    with_checkpoint: bool = True,
    token_count: int = 3,
    expire_seat: bool = True,
    mode: RunMode = RunMode.LIVE,
) -> tuple[RecorderSetup, list[str]]:
    """RUNNING run + ``loading`` source + undecided tokens + active follower, leader seat lapsed."""
    if mode is RunMode.LIVE:
        setup = make_recorder_with_run(run_id="run-leaderless", canonical_version=CANONICAL_VERSION, leader_worker_id=_LEADER_WORKER_ID)
    else:
        source = make_recorder_with_run(run_id="source-run")
        run = source.factory.run_lifecycle.begin_run(
            config={},
            canonical_version=CANONICAL_VERSION,
            run_id="run-leaderless",
            leader_worker_id=_LEADER_WORKER_ID,
            run_mode=mode,
            replay_from_run_id=source.run_id,
        )
        node = register_test_node(source.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        setup = RecorderSetup(
            db=source.db,
            factory=source.factory,
            run_id=run.run_id,
            source_node_id=node,
            coordination_token=leader_coordination_token(source.factory, run.run_id),
        )
    setup.factory.run_lifecycle.record_run_source(
        source_node_id=setup.source_node_id,
        source_name="primary",
        plugin_name="source",
        config_hash="c" * 64,
        lifecycle_state=lifecycle_state,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    if with_checkpoint:
        CheckpointManager(setup.db).create_checkpoint(
            draft=CheckpointDraft(run_id=setup.run_id, sequence_number=0, upstream_topology_hash=_TOPOLOGY_HASH),
            coordination_token=setup.coordination_token,
        )
    token_ids: list[str] = []
    for index in range(token_count):
        _row, token = setup.factory.data_flow.create_row_with_token(
            setup.source_node_id,
            index,
            {"value": index},
            source_row_index=index,
            ingest_sequence=index,
            coordination_token=setup.coordination_token,
        )
        token_ids.append(token.token_id)
    register_test_worker(setup.db, run_id=setup.run_id, worker_id=_FOLLOWER_WORKER_ID)
    if expire_seat:
        expire_leader_seat(setup.db, setup.run_id)
    return setup, token_ids


def _run_status(setup: RecorderSetup) -> RunStatus:
    run = setup.factory.run_lifecycle.get_run(setup.run_id)
    assert run is not None
    return run.status


def _abandoned_token_ids(setup: RecorderSetup) -> list[str]:
    with setup.db.connection() as conn:
        return list(
            conn.execute(
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == setup.run_id)
                .where(token_outcomes_table.c.path == TerminalPath.ABANDONED.value)
                .order_by(token_outcomes_table.c.token_id)
            )
            .scalars()
            .all()
        )


def _worker_statuses(setup: RecorderSetup) -> dict[str, str]:
    with setup.db.connection() as conn:
        rows = conn.execute(
            select(run_workers_table.c.worker_id, run_workers_table.c.status).where(run_workers_table.c.run_id == setup.run_id)
        ).fetchall()
    return {str(row.worker_id): str(row.status) for row in rows}


class TestInspectLeaderlessRun:
    def test_dead_seat_loading_source_is_admissible_and_not_resumable(self) -> None:
        setup, token_ids = _leaderless_run()

        with patch.object(
            abandon_module, "check_source_lifecycle_resumable", wraps=abandon_module.check_source_lifecycle_resumable
        ) as lifecycle:
            preflight = inspect_leaderless_run(setup.db, setup.run_id)
        lifecycle.assert_called_once_with(setup.db, setup.run_id)

        assert preflight.admissible
        assert preflight.refusal is None
        assert preflight.run_status is RunStatus.RUNNING
        assert preflight.leader_worker_id == _LEADER_WORKER_ID
        assert preflight.seat_live is False
        assert dict(preflight.source_lifecycle) == {"primary": "loading"}
        assert preflight.resume_check.can_resume is False
        assert preflight.resume_check.reason is not None
        assert "primary=loading" in preflight.resume_check.reason
        assert preflight.undecided_tokens == len(token_ids)
        # Inspection is read-only: nothing moved.
        assert _run_status(setup) is RunStatus.RUNNING
        assert _abandoned_token_ids(setup) == []
        assert _worker_statuses(setup) == {_LEADER_WORKER_ID: "active", _FOLLOWER_WORKER_ID: "active"}

    def test_dead_seat_exhausted_source_is_admissible_and_resumable(self) -> None:
        setup, _token_ids = _leaderless_run(lifecycle_state=RunSourceLifecycleState.EXHAUSTED)

        preflight = inspect_leaderless_run(setup.db, setup.run_id)

        assert preflight.admissible
        assert preflight.resume_check.can_resume is True

    def test_missing_run_is_refused(self) -> None:
        setup, _token_ids = _leaderless_run()

        preflight = inspect_leaderless_run(setup.db, "run-does-not-exist")

        assert not preflight.admissible
        assert preflight.run_status is None
        assert preflight.refusal is not None
        assert "not found" in preflight.refusal
        assert preflight.refusal_cause is ResumeRefusalCause.RUN_NOT_FOUND

    def test_live_seat_is_refused_and_names_the_leader(self) -> None:
        setup, _token_ids = _leaderless_run(expire_seat=False)

        preflight = inspect_leaderless_run(setup.db, setup.run_id)

        assert not preflight.admissible
        assert preflight.seat_live is True
        assert preflight.refusal is not None
        assert _LEADER_WORKER_ID in preflight.refusal
        assert "elspeth join" in preflight.refusal
        assert preflight.refusal_cause is ResumeRefusalCause.LEADER_LIVE

    @pytest.mark.parametrize("terminal", [RunStatus.INTERRUPTED, RunStatus.FAILED, RunStatus.COMPLETED])
    def test_terminal_run_is_refused(self, terminal: RunStatus) -> None:
        setup, _token_ids = _leaderless_run()
        with setup.db.engine.begin() as conn:
            conn.execute(
                update(runs_table).where(runs_table.c.run_id == setup.run_id).values(status=terminal.value, completed_at=datetime.now(UTC))
            )

        preflight = inspect_leaderless_run(setup.db, setup.run_id)

        assert not preflight.admissible
        assert preflight.run_status is terminal
        assert preflight.refusal is not None
        assert terminal.value in preflight.refusal
        assert preflight.refusal_cause is ResumeRefusalCause.RUN_NOT_RUNNING


class TestAbandonLeaderlessRun:
    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    @pytest.mark.parametrize("terminal", [RunStatus.FAILED, RunStatus.INTERRUPTED])
    def test_exhausted_nonlive_run_refuses_resume_and_closes_tokens(self, mode: RunMode, terminal: RunStatus) -> None:
        setup, token_ids = _leaderless_run(lifecycle_state=RunSourceLifecycleState.EXHAUSTED, expire_seat=False, mode=mode)

        setup.factory.run_lifecycle.complete_run(terminal, coordination_token=setup.coordination_token)
        assert _abandoned_token_ids(setup) == sorted(token_ids)
        for verdict in (
            RecoveryManager(setup.db, CheckpointManager(setup.db)).can_resume(setup.run_id, ExecutionGraph()),
            inspect_leaderless_run(setup.db, setup.run_id).resume_check,
        ):
            assert not verdict.can_resume
            assert verdict.cause is not None and verdict.cause.value == "non_live_run"
            assert verdict.reason is not None and mode.value in verdict.reason

    @pytest.mark.parametrize(
        "error", [SQLAlchemyError("seat release unavailable"), OperationalError("release", None, RuntimeError("busy"))]
    )
    def test_seat_release_error_surfaces_after_interruption(self, error: SQLAlchemyError) -> None:
        setup, _ = _leaderless_run()
        with (
            patch.object(RunCoordinationRepository, "release_seat", autospec=True, side_effect=error),
            pytest.raises(SQLAlchemyError) as raised,
        ):
            abandon_leaderless_run(setup.db, setup.run_id)

        assert raised.value is error
        assert _run_status(setup) is RunStatus.INTERRUPTED
        seat = setup.factory.run_coordination.seat_holder(run_id=setup.run_id)
        assert seat is not None and seat.leader_epoch == 2
        assert _worker_statuses(setup)[seat.leader_worker_id] == "active"

    def test_count_read_failure_reports_interruption_and_releases_seat(self, caplog: pytest.LogCaptureFixture) -> None:
        setup, _ = _leaderless_run()

        # The preflight forecast also reads token_outcomes, but only as a
        # nested subquery. Fail the direct count after the durable stamp.
        def refuse_count(conn, cursor, statement, parameters, context, executemany):
            projection, _, source = statement.partition("FROM ")
            if projection.startswith("SELECT count(*)") and source.startswith("token_outcomes ") and "token_outcomes.path =" in source:
                raise SQLAlchemyError("count unavailable")

        event.listen(setup.db.engine, "before_cursor_execute", refuse_count)
        try:
            outcome = abandon_leaderless_run(setup.db, setup.run_id)
        finally:
            event.remove(setup.db.engine, "before_cursor_execute", refuse_count)
        assert outcome.run_status is RunStatus.INTERRUPTED
        assert outcome.abandoned_tokens is None
        assert "abandoned token count" in caplog.text
        assert setup.run_id in caplog.text
        assert setup.factory.run_coordination.seat_holder(run_id=setup.run_id) is None

    def test_different_canonical_version_can_be_abandoned(self) -> None:
        setup, token_ids = _leaderless_run()
        with setup.db.engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.run_id == setup.run_id).values(canonical_version="sha256-rfc8785-previous"))

        outcome = abandon_leaderless_run(setup.db, setup.run_id)

        assert outcome.run_status is RunStatus.INTERRUPTED
        assert _abandoned_token_ids(setup) == sorted(token_ids)

    def test_finalizes_interrupted_abandons_undecided_tokens_and_vacates_the_seat(self) -> None:
        setup, token_ids = _leaderless_run()

        outcome = abandon_leaderless_run(setup.db, setup.run_id)

        assert outcome.run_id == setup.run_id
        assert outcome.run_status is RunStatus.INTERRUPTED
        assert outcome.leader_epoch == 2
        assert outcome.abandoned_tokens == len(token_ids)
        assert _run_status(setup) is RunStatus.INTERRUPTED
        assert _abandoned_token_ids(setup) == sorted(token_ids)
        # The dead leader is identity-evicted by the takeover CAS; the follower
        # is departed by the fenced finalize; the abandoning worker departs
        # with the seat release. Nobody is left ``active`` on a terminal run.
        statuses = _worker_statuses(setup)
        assert statuses[_LEADER_WORKER_ID] == "evicted"
        assert statuses[_FOLLOWER_WORKER_ID] == "departed"
        assert statuses[outcome.worker_id] == "departed"
        assert RunCoordinationRepository(setup.db.engine).seat_holder(run_id=setup.run_id) is None
        with setup.db.connection() as conn:
            event_types = list(
                conn.execute(
                    select(run_coordination_events_table.c.event_type)
                    .where(run_coordination_events_table.c.run_id == setup.run_id)
                    .order_by(run_coordination_events_table.c.seq)
                )
                .scalars()
                .all()
            )
        assert "leader_acquire" in event_types
        assert "finalize" in event_types

    def test_resumable_run_is_finalized_without_abandoning_tokens(self) -> None:
        """Sources complete + checkpoint present: resume could still deliver, so
        ADR-038 keeps the tokens honestly pending under INTERRUPTED."""
        setup, _token_ids = _leaderless_run(lifecycle_state=RunSourceLifecycleState.EXHAUSTED)

        outcome = abandon_leaderless_run(setup.db, setup.run_id)

        assert outcome.run_status is RunStatus.INTERRUPTED
        assert outcome.abandoned_tokens == 0
        assert _abandoned_token_ids(setup) == []
        refusal = inspect_leaderless_run(setup.db, setup.run_id).refusal
        assert refusal is not None and f"elspeth resume {setup.run_id} --settings <settings_file>" in refusal

    def test_refusal_mutates_nothing(self) -> None:
        setup, _token_ids = _leaderless_run(expire_seat=False)

        with pytest.raises(AbandonRefusedError) as exc_info:
            abandon_leaderless_run(setup.db, setup.run_id)

        assert exc_info.value.run_id == setup.run_id
        assert exc_info.value.cause is ResumeRefusalCause.LEADER_LIVE
        assert _LEADER_WORKER_ID in exc_info.value.reason
        assert _run_status(setup) is RunStatus.RUNNING
        assert _abandoned_token_ids(setup) == []
        assert _worker_statuses(setup) == {_LEADER_WORKER_ID: "active", _FOLLOWER_WORKER_ID: "active"}

    def test_seat_revived_between_preflight_and_cas_surfaces_the_cas_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The preflight is advisory; the takeover CAS is the arbiter."""
        setup, _token_ids = _leaderless_run()
        real_inspect = inspect_leaderless_run

        def inspect_then_revive(db: object, run_id: str) -> object:
            preflight = real_inspect(db, run_id)  # type: ignore[arg-type]
            with setup.db.engine.begin() as conn:
                from elspeth.core.landscape.database_clock import read_landscape_transaction_time
                from elspeth.core.landscape.schema import run_coordination_table

                revived = read_landscape_transaction_time(conn).replace(year=2999)
                conn.execute(
                    update(run_coordination_table)
                    .where(run_coordination_table.c.run_id == run_id)
                    .values(leader_heartbeat_expires_at=revived)
                )
            return preflight

        monkeypatch.setattr("elspeth.engine.orchestrator.abandon.inspect_leaderless_run", inspect_then_revive)

        with pytest.raises(NonResumableRunError) as exc_info:
            abandon_leaderless_run(setup.db, setup.run_id)

        assert exc_info.value.cause is ResumeRefusalCause.LEADER_LIVE
        assert _run_status(setup) is RunStatus.RUNNING
        assert _abandoned_token_ids(setup) == []

    def test_leader_failure_between_preflight_and_cas_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A lapsed leader that fails and releases its seat after the preflight keeps its FAILED; nothing is abandoned."""
        setup, _token_ids = _leaderless_run()
        owner = leader_coordination_token(setup.factory, setup.run_id)
        real_inspect = inspect_leaderless_run
        after_owner_failure: list[list[str]] = []

        def inspect_then_leader_fails(db: object, run_id: str) -> object:
            preflight = real_inspect(setup.db, run_id)
            setup.factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            setup.factory.run_coordination.release_seat(token=owner)
            # The owner's own FAILED finalize records its undecided tokens (ADR-038).
            after_owner_failure.append(_abandoned_token_ids(setup))
            return preflight

        monkeypatch.setattr("elspeth.engine.orchestrator.abandon.inspect_leaderless_run", inspect_then_leader_fails)

        with pytest.raises(NonResumableRunError) as exc_info:
            abandon_leaderless_run(setup.db, setup.run_id)

        assert exc_info.value.cause is ResumeRefusalCause.RUN_NOT_RUNNING
        assert _run_status(setup) is RunStatus.FAILED
        # The refused abandon added nothing to what the owner's failure recorded.
        assert _abandoned_token_ids(setup) == after_owner_failure[0]
        assert setup.factory.run_coordination.seat_holder(run_id=setup.run_id) is None
