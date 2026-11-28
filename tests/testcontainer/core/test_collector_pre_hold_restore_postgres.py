"""Collector pre-hold recovery through the real recovery coordinator, on PostgreSQL.

A collector arrival commits its adoption before ``accept`` opens the member's
hold. A death between the two leaves an adopted BLOCKED row with no collector
node state. These cases build that image with a real expand group, real
lineage frames and the real collector cursor, then restore it through
``BarrierRecoveryCoordinator.restore_from_journal`` (inside ``RowProcessor``)
under a successor leader, so the pre-hold partition, its history projection
and the fenced reset all execute against PostgreSQL:

* the deposed restorer's reset is refused by the leader fence and changes no
  row; the successor resets exactly the pre-hold row, the next intake
  re-adopts it once and the group flushes exactly once;
* a holdless row whose group already shows a completed hold at its own
  collector is history, not a fresh arrival, and is not reset.

The scenario functions take any ``LandscapeDB``, so the SQLite twin in
``tests/integration/pipeline/test_collector_pre_hold_restore.py`` runs the
same code. Every import of a test helper is inside a function, and none names
anything that only the fix adds, so the base tree reaches the coordinator.
Run with ``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer

_INTERLOPER = "worker-interloper"


class _Crash(Exception):
    """A process death at one instant: an ordinary exception the engine does not convert."""


def _adopted_pre_hold_image(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch, *, complete_first_hold: bool) -> None:
    """Member 0 arrives and holds; member 1's arrival dies after its adoption commits, before ``accept``.

    ``complete_first_hold`` closes member 0's hold COMPLETED without any
    release, so the group shows completed history at its own collector.
    """
    from sqlalchemy import select
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _T0,
        RUN_ID,
        _arrive_collector,
        _collector_key,
        _collector_processor,
        _group_rows,
        _mint_expand_group,
        _new_barrier_factory,
        _node_state_rows,
        _real_collector_executor,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for

    from elspeth.contracts import NodeStateStatus
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import node_states_table
    from elspeth.engine.clock import MockClock

    factory = _new_barrier_factory(db, payload_path)
    clock = MockClock(start=_T0)
    executor = _real_collector_executor(factory, clock)
    processor = _collector_processor(factory, executor, clock)
    children, _group_id = _mint_expand_group(factory, processor)
    assert _arrive_collector(factory, processor, children[0], ingest_sequence=1) == []
    if complete_first_hold:
        with db.connection() as conn:
            state_id = conn.execute(
                select(node_states_table.c.state_id).where(
                    node_states_table.c.run_id == RUN_ID,
                    node_states_table.c.node_id == str(_COLLECTOR_NODE),
                    node_states_table.c.token_id == children[0].token_id,
                )
            ).scalar_one()
        factory.execution.complete_node_state(
            state_id,
            NodeStateStatus.COMPLETED,
            output_data={"id": 1},
            duration_ms=1.0,
            member_token=leader_token_for(db, RUN_ID).membership,
        )

    original = TokenSchedulerRepository.adopt_blocked_barrier_item

    def die_after_adoption(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        adoption = original(self, **kwargs)
        if kwargs["token_id"] == children[1].token_id:
            assert adoption.adopted
            raise _Crash("process death between adoption and accept")
        return adoption

    with monkeypatch.context() as patch:
        patch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", die_after_adoption)
        with pytest.raises(_Crash):
            _arrive_collector(factory, processor, children[1], ingest_sequence=2)

    first_epoch = leader_token_for(db, RUN_ID).leader_epoch
    with db.connection() as conn:
        work = _work_rows(conn)
        holds = _node_state_rows(conn, _COLLECTOR_NODE)
        assert work[children[0].token_id] == (TokenWorkStatus.BLOCKED.value, _collector_key(db), first_epoch)
        assert work[children[1].token_id] == (TokenWorkStatus.BLOCKED.value, _collector_key(db), first_epoch)
        assert children[1].token_id not in holds, "the crash image has no hold for the pre-hold arrival"
        expected_first = (NodeStateStatus.COMPLETED.value, True) if complete_first_hold else (NodeStateStatus.OPEN.value, False)
        assert holds == {children[0].token_id: expected_first}
        assert _group_rows(conn) == [("expand", 2, None)]


def _record_resets(monkeypatch: pytest.MonkeyPatch, *, before_first: Callable[[], None] | None) -> list[tuple[list[str], int | Exception]]:
    """Wrap the reset verb: record each call's ids and result; optionally act before the first call."""
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    original = TokenSchedulerRepository.reset_adoption_marker_to_pending
    calls: list[tuple[list[str], int | Exception]] = []

    def recording_reset(self: TokenSchedulerRepository, **kwargs: Any) -> int:
        if not calls and before_first is not None:
            before_first()
        ids = list(kwargs["work_item_ids"])
        try:
            count = original(self, **kwargs)
        except Exception as exc:
            calls.append((ids, exc))
            raise
        calls.append((ids, count))
        return count

    monkeypatch.setattr(TokenSchedulerRepository, "reset_adoption_marker_to_pending", recording_reset)
    return calls


def exercise_pre_hold_reset_is_fenced_and_readopts_once(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stale restore refused at the fence; the live successor resets, re-adopts once and flushes once."""
    import json

    from sqlalchemy import func, select
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _T0,
        RUN_ID,
        _assert_group_released_in_ordinal_order,
        _collector_processor,
        _member_token_id,
        _members_by_ordinal,
        _real_collector_executor,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import expire_leader_seat, leader_token_for

    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import node_states_table, run_coordination_events_table, token_work_items_table
    from elspeth.core.payload_store import FilesystemPayloadStore
    from elspeth.engine.clock import MockClock
    from elspeth.engine.processor import BarrierJournalRestoreContext

    _adopted_pre_hold_image(db, payload_path, monkeypatch, complete_first_hold=False)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    pre_hold_token = _member_token_id(db, 1)
    held_token = _member_token_id(db, 0)

    def depose_the_restorer() -> None:
        expire_leader_seat(db, RUN_ID)
        RunCoordinationRepository(db.engine).acquire_run_leadership(run_id=RUN_ID, worker_id=_INTERLOPER, window_seconds=300)

    resets = _record_resets(monkeypatch, before_first=depose_the_restorer)

    # The first resumer takes the seat, then loses it mid-restore, before its reset.
    with pytest.raises(RunLeadershipLostError):
        _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="pre-hold-stale")
    deposed_epoch = crashed_epoch + 1
    successor = leader_token_for(db, RUN_ID)
    assert successor.worker_id == _INTERLOPER and successor.leader_epoch == deposed_epoch + 1
    assert len(resets) == 1 and isinstance(resets[0][1], RunLeadershipLostError)
    with db.connection() as conn:
        work = _work_rows(conn)
        refusals = conn.execute(
            select(run_coordination_events_table).where(
                run_coordination_events_table.c.run_id == RUN_ID,
                run_coordination_events_table.c.event_type == "fence_refusal",
            )
        ).all()
    assert work[pre_hold_token][2] == crashed_epoch, "the refused reset changed no adoption marker"
    assert work[held_token][2] == crashed_epoch
    assert [(row.leader_epoch, json.loads(row.context_json)["verb"]) for row in refusals] == [
        (deposed_epoch, "reset_adoption_marker_to_pending")
    ]
    (pre_hold_work_item_id,) = resets[0][0]

    # The live successor restores: exactly the pre-hold row is reset to intake-pending.
    factory = RecorderFactory(db, payload_store=FilesystemPayloadStore(Path(payload_path)))
    clock = MockClock(start=_T0 + 20)
    executor = _real_collector_executor(factory, clock)
    processor = _collector_processor(
        factory,
        executor,
        clock,
        barrier_restore=BarrierJournalRestoreContext(resume_checkpoint_id="pre-hold-successor", barrier_scalars=None, batch_id_remap={}),
    )
    assert resets[1:] == [([pre_hold_work_item_id], 1)]
    with db.connection() as conn:
        work = _work_rows(conn)
    assert work[pre_hold_token] == (TokenWorkStatus.BLOCKED.value, work[pre_hold_token][1], None), "persisted reset"
    assert work[held_token][2] == crashed_epoch, "the row with an OPEN hold is restored, not reset"

    adoptions: list[tuple[str, bool, int | None]] = []
    original_adopt = TokenSchedulerRepository.adopt_blocked_barrier_item

    def recording_adopt(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        adoption = original_adopt(self, **kwargs)
        adoptions.append((kwargs["token_id"], adoption.adopted, adoption.barrier_adopted_epoch))
        return adoption

    monkeypatch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", recording_adopt)
    processor.run_barrier_intake(make_context(landscape=factory.plugin_audit_writer(), coordination_token=leader_token_for(db, RUN_ID)))

    assert [entry for entry in adoptions if entry[0] == pre_hold_token] == [(pre_hold_token, True, successor.leader_epoch)]
    _assert_group_released_in_ordinal_order(db, executor)
    member_ids = [token_id for token_id, _ordinal in _members_by_ordinal(db)]
    with db.connection() as conn:
        hold_counts = dict(
            conn.execute(
                select(node_states_table.c.token_id, func.count())
                .where(node_states_table.c.run_id == RUN_ID, node_states_table.c.node_id == str(_COLLECTOR_NODE))
                .where(node_states_table.c.token_id.in_(member_ids))
                .group_by(node_states_table.c.token_id)
            ).all()
        )
        blocked = conn.execute(
            select(func.count()).where(
                token_work_items_table.c.run_id == RUN_ID, token_work_items_table.c.status == TokenWorkStatus.BLOCKED.value
            )
        ).scalar_one()
    assert hold_counts == dict.fromkeys(member_ids, 1), "one hold per arrival attempt that reached accept"
    assert blocked == 0


def exercise_holdless_row_with_group_history_is_not_reset(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A completed hold at the group's own collector is history: the holdless row is left adopted, not reset."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import RUN_ID, _member_token_id, _takeover_collector_processor, _work_rows
    from tests.fixtures.landscape import leader_token_for

    _adopted_pre_hold_image(db, payload_path, monkeypatch, complete_first_hold=True)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    resets = _record_resets(monkeypatch, before_first=None)

    _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="pre-hold-history")

    assert resets == [], "group history at the row's own collector must keep it off the reset"
    with db.connection() as conn:
        work = _work_rows(conn)
    assert work[_member_token_id(db, 1)][2] == crashed_epoch


def test_collector_pre_hold_restore_is_fenced_and_readopts_once_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB(url)
        try:
            assert db.engine.dialect.name == "postgresql"
            exercise_pre_hold_reset_is_fenced_and_readopts_once(db, str(tmp_path / "payloads"), monkeypatch)
        finally:
            db.close()


def test_collector_holdless_row_with_group_history_is_not_reset_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB(url)
        try:
            assert db.engine.dialect.name == "postgresql"
            exercise_holdless_row_with_group_history_is_not_reset(db, str(tmp_path / "payloads"), monkeypatch)
        finally:
            db.close()
