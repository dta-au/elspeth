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
  collector is history, not a fresh arrival, and is not reset;
* a holdless row with its own completed collector state, or with a terminal
  outcome, is not reset;
* a holdless row whose group has an adopted member loss and no OPEN hold is
  not reset: re-adopting it would open the group without that loss, so the
  resume refuses on the strict restore path instead;
* with another member's OPEN hold in the group, the same adopted loss does
  not stop the reset: the restore rebuilds that group's losses from the
  ledger, the re-adopted arrival settles the roster and the group fails;
* a staged loss that no leader has adopted yet does not stop the reset either:
  the next intake re-adopts the arrival, its loss replay adopts and notifies
  the staged loss, and the roster settles.

The scenario functions take any ``LandscapeDB``, so the SQLite twin in
``tests/integration/pipeline/test_collector_pre_hold_restore.py`` runs the
same code. Every import of a test helper is inside a function, and only the
best_effort case names anything this tree adds to the death matrix (the
``policy`` keyword and the sink helper), so on the base tree every other case
reaches the coordinator and that one fails at the call.
Run with ``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pytest
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape.database import LandscapeDB

if TYPE_CHECKING:
    from elspeth.contracts import TokenInfo
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine.processor import RowProcessor

pytestmark = pytest.mark.testcontainer

_INTERLOPER = "worker-interloper"


class _Crash(Exception):
    """A process death at one instant: an ordinary exception the engine does not convert."""


def _live_leader(
    db: LandscapeDB, payload_path: str, *, page_fails: bool, policy: Literal["require_all", "best_effort"] = "require_all"
) -> tuple[RecorderFactory, RowProcessor]:
    """The first leader: a real collector executor and processor; ``page_fails`` makes err_page lose its members."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _T0,
        _collector_processor,
        _new_barrier_factory,
        _page_transform,
        _real_collector_executor,
    )

    from elspeth.engine.clock import MockClock

    factory = _new_barrier_factory(db, payload_path)
    clock = MockClock(start=_T0)
    page = _page_transform(factory, fails=True) if page_fails else None
    # The default keeps the base tree's call shape, so the require_all cases still reach the coordinator there.
    if policy == "require_all":
        return factory, _collector_processor(factory, _real_collector_executor(factory, clock), clock, page_transform=page)
    executor = _real_collector_executor(factory, clock, policy=policy)
    return factory, _collector_processor(factory, executor, clock, page_transform=page, policy=policy)


def _complete_collector_hold(db: LandscapeDB, factory: RecorderFactory, token_id: str) -> None:
    """Close ``token_id``'s collector hold COMPLETED through the production writer, with no release."""
    from sqlalchemy import select
    from tests.e2e.recovery.test_barrier_process_death_matrix import _COLLECTOR_NODE
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts import NodeStateStatus
    from elspeth.core.landscape.schema import node_states_table

    with db.connection() as conn:
        state_id = conn.execute(
            select(node_states_table.c.state_id).where(
                node_states_table.c.run_id == RUN_ID,
                node_states_table.c.node_id == str(_COLLECTOR_NODE),
                node_states_table.c.token_id == token_id,
            )
        ).scalar_one()
    factory.execution.complete_node_state(
        state_id,
        NodeStateStatus.COMPLETED,
        output_data={"id": 1},
        duration_ms=1.0,
        member_token=leader_token_for(db, RUN_ID).membership,
    )


def _crash_after_adoption(
    monkeypatch: pytest.MonkeyPatch, factory: RecorderFactory, processor: RowProcessor, token: TokenInfo, *, ingest_sequence: int
) -> None:
    """``token`` arrives and the process dies right after its adoption commits, before ``accept`` opens its hold."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import _arrive_collector

    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

    original = TokenSchedulerRepository.adopt_blocked_barrier_item

    def die_after_adoption(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        adoption = original(self, **kwargs)
        if kwargs["token_id"] == token.token_id:
            assert adoption.adopted
            raise _Crash("process death between adoption and accept")
        return adoption

    with monkeypatch.context() as patch:
        patch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", die_after_adoption)
        with pytest.raises(_Crash):
            _arrive_collector(factory, processor, token, ingest_sequence=ingest_sequence)


def _lose_member_and_adopt_the_loss(db: LandscapeDB, factory: RecorderFactory, processor: RowProcessor, token: TokenInfo) -> None:
    """``token`` fails at err_page on the real drain, which stages its loss; this leader's next intake adopts and replays it."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import _drive_member_through_page
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    _drive_member_through_page(factory, processor, token)
    processor.run_barrier_intake(make_context(landscape=factory.plugin_audit_writer(), coordination_token=leader_token_for(db, RUN_ID)))


def _mint_three_member_group(db: LandscapeDB, factory: RecorderFactory, processor: RowProcessor) -> list[TokenInfo]:
    """The death matrix's opener expanded into three members instead of two, through the same production calls."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import _OPENER_NODE, _OPENER_TOKEN
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID
    from tests.unit.engine.test_processor import _persist_token_for_scheduler

    from elspeth.contracts.schema_contract import FieldContract, SchemaContract
    from elspeth.testing import make_token_info

    leader = leader_token_for(db, RUN_ID)
    parent = make_token_info(row_id="row-1", token_id=_OPENER_TOKEN, data={"id": 1, "value": 0})
    _persist_token_for_scheduler(factory, parent)
    factory.execution.record_completed_node_state(
        token_id=parent.token_id,
        node_id=str(_OPENER_NODE),
        step_index=1,
        input_data={"id": 1},
        output_data={"id": 1},
        duration_ms=1.0,
        coordination_token=leader,
    )
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract(normalized_name="id", original_name="id", python_type=int, required=False, source="inferred"),
            FieldContract(normalized_name="value", original_name="value", python_type=int, required=False, source="inferred"),
        ),
        locked=True,
    )
    children, _group_id = processor._token_manager.expand_token(
        parent_token=parent,
        expanded_rows=[{"id": 1, "value": value} for value in (10, 20, 40)],
        output_contract=contract,
        node_id=_OPENER_NODE,
        member_token=leader.membership,
    )
    return children


def _adopted_pre_hold_image(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch, *, complete_first_hold: bool) -> None:
    """Member 0 arrives and holds; member 1's arrival dies after its adoption commits, before ``accept``.

    ``complete_first_hold`` closes member 0's hold COMPLETED without any
    release, so the group shows completed history at its own collector.
    """
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _arrive_collector,
        _collector_key,
        _group_rows,
        _mint_expand_group,
        _node_state_rows,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts import NodeStateStatus
    from elspeth.contracts.scheduler import TokenWorkStatus

    factory, processor = _live_leader(db, payload_path, page_fails=False)
    children, _group_id = _mint_expand_group(factory, processor)
    assert _arrive_collector(factory, processor, children[0], ingest_sequence=1) == []
    if complete_first_hold:
        _complete_collector_hold(db, factory, children[0].token_id)
    _crash_after_adoption(monkeypatch, factory, processor, children[1], ingest_sequence=2)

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
        _assert_group_released_in_ordinal_order,
        _collector_processor,
        _member_token_id,
        _members_by_ordinal,
        _real_collector_executor,
        _resume_barrier_factory,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import expire_leader_seat, leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import node_states_table, run_coordination_events_table, token_work_items_table
    from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
    from elspeth.engine.barrier_coordination import BarrierJournalRestoreContext
    from elspeth.engine.clock import MockClock

    _adopted_pre_hold_image(db, payload_path, monkeypatch, complete_first_hold=False)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    pre_hold_token = _member_token_id(db, 1)
    held_token = _member_token_id(db, 0)

    def depose_the_restorer() -> None:
        expire_leader_seat(db, RUN_ID)
        RunCoordinationRepository(db.engine).acquire_run_leadership(
            run_id=RUN_ID,
            worker_id=_INTERLOPER,
            window_seconds=300,
            entry_point="resume",
            payload_binding=require_ready_payload_root(db, Path(payload_path)),
        )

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
    factory = _resume_barrier_factory(db, payload_path, takeover=False)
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
        hold_counts = {
            str(row.token_id): int(row.holds)
            for row in conn.execute(
                select(node_states_table.c.token_id, func.count().label("holds"))
                .where(node_states_table.c.run_id == RUN_ID, node_states_table.c.node_id == str(_COLLECTOR_NODE))
                .where(node_states_table.c.token_id.in_(member_ids))
                .group_by(node_states_table.c.token_id)
            )
        }
        blocked = conn.execute(
            select(func.count()).where(
                token_work_items_table.c.run_id == RUN_ID, token_work_items_table.c.status == TokenWorkStatus.BLOCKED.value
            )
        ).scalar_one()
    assert hold_counts == dict.fromkeys(member_ids, 1), "one hold per arrival attempt that reached accept"
    assert blocked == 0


def exercise_holdless_row_with_group_history_is_not_reset(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A completed hold at the group's own collector is history: the holdless row is left adopted, not reset."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import _member_token_id, _takeover_collector_processor, _work_rows
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.errors import AuditIntegrityError

    _adopted_pre_hold_image(db, payload_path, monkeypatch, complete_first_hold=True)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    resets = _record_resets(monkeypatch, before_first=None)

    # Completing a hold alone writes neither a group release nor a failure verdict.
    with pytest.raises(AuditIntegrityError, match="have BLOCKED members but no release record or recorded group failure"):
        _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="pre-hold-history")

    assert resets == [], "group history at the row's own collector must keep it off the reset"
    with db.connection() as conn:
        work = _work_rows(conn)
    assert work[_member_token_id(db, 1)][2] == crashed_epoch


def _strict_refusal(token_id: str) -> str:
    """The strict restorer's refusal of a live collector row with no hold, as the base tree raises it."""
    import re

    return re.escape(f"No entry in state_ids for journal token {token_id!r}")


def _adopted_loss_pre_hold_image(
    db: LandscapeDB,
    payload_path: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    open_sibling_hold: bool,
    replay_the_loss: bool = True,
    waiting_member: bool = False,
    policy: Literal["require_all", "best_effort"] = "require_all",
) -> list[TokenInfo]:
    """The leader adopts one member's loss; the group's last arrival then dies after its adoption, before its hold.

    Without ``open_sibling_hold`` the group has two members: member 1 is lost
    and its loss adopted, then member 0 dies pre-hold, so the group has no
    hold at all. With it the group has three: member 0 holds, member 1 is
    lost and adopted, member 2 dies pre-hold. Without ``replay_the_loss`` the
    loss is only staged: the pre-hold arrival's intake adopts arrivals before
    it replays losses, so the death leaves the loss unadopted. With
    ``waiting_member`` the group has three members and no hold: member 1 is
    lost, member 0 dies pre-hold and member 2 has not arrived. Returns the
    members in ordinal order.
    """
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR,
        _COLLECTOR_NODE,
        _OPENER_NODE,
        _arrive_collector,
        _collector_key,
        _drive_member_through_page,
        _expand_group_id,
        _group_rows,
        _loss_rows,
        _mint_expand_group,
        _node_state_rows,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.scheduler import TokenWorkStatus

    factory, processor = _live_leader(db, payload_path, page_fails=True, policy=policy)
    if open_sibling_hold:
        children = _mint_three_member_group(db, factory, processor)
        assert _arrive_collector(factory, processor, children[0], ingest_sequence=1) == []
        lost, pre_hold = children[1], children[2]
    elif waiting_member:
        children = _mint_three_member_group(db, factory, processor)
        lost, pre_hold = children[1], children[0]
    else:
        children, _group_id = _mint_expand_group(factory, processor)
        lost, pre_hold = children[1], children[0]
    assert processor._group_bindings.by_opener_node()[_OPENER_NODE].policy == policy, "the binding carries its scope's policy"
    if replay_the_loss:
        _lose_member_and_adopt_the_loss(db, factory, processor, lost)
    else:
        _drive_member_through_page(factory, processor, lost)
    _crash_after_adoption(monkeypatch, factory, processor, pre_hold, ingest_sequence=len(children))

    first_epoch = leader_token_for(db, RUN_ID).leader_epoch
    with db.connection() as conn:
        work = _work_rows(conn)
        holds = _node_state_rows(conn, _COLLECTOR_NODE)
        losses = _loss_rows(conn)
        groups = _group_rows(conn)
    assert work[pre_hold.token_id] == (TokenWorkStatus.BLOCKED.value, _collector_key(db), first_epoch)
    assert holds == ({children[0].token_id: ("open", False)} if open_sibling_hold else {}), "no hold for the pre-hold arrival"
    member_key = lost.lineage_path[-1].member_key
    loss_epoch = first_epoch if replay_the_loss else None
    assert losses == [(str(_COLLECTOR), _expand_group_id(db), member_key, lost.token_id, "quarantined", loss_epoch)], "staged loss"
    assert groups == [("expand", len(children), None)], "the group is still open"
    return children


def _assert_no_hold_adopted_loss_image(db: LandscapeDB, children: list[TokenInfo], epoch: int) -> None:
    """The two-member image with no hold: member 1 lost and adopted, member 0 the one BLOCKED row; no flush or sink work."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _ERR_NODE,
        _OPENER_TOKEN,
        _group_rows,
        _node_state_rows,
        _outcome_rows,
        _work_rows,
    )

    from elspeth.contracts.enums import TerminalOutcome, TerminalPath
    from elspeth.contracts.scheduler import TokenWorkStatus

    pre_hold, lost = children
    with db.connection() as conn:
        work = _work_rows(conn)
        assert work[pre_hold.token_id][2] == epoch
        assert [token_id for token_id, (status, _key, _epoch) in work.items() if status == TokenWorkStatus.BLOCKED.value] == [
            pre_hold.token_id
        ]
        assert TokenWorkStatus.PENDING_SINK.value not in {status for status, _key, _epoch in work.values()}
        assert _outcome_rows(conn) == {
            _OPENER_TOKEN: (TerminalOutcome.TRANSIENT.value, TerminalPath.EXPAND_PARENT.value),
            lost.token_id: (TerminalOutcome.FAILURE.value, TerminalPath.QUARANTINED_AT_SOURCE.value),
        }
        assert _node_state_rows(conn, _COLLECTOR_NODE) == {}
        assert _node_state_rows(conn, _ERR_NODE) == {lost.token_id: ("failed", True)}
        assert _group_rows(conn) == [("expand", 2, None)]


def exercise_holdless_row_with_its_own_collector_state_is_not_reset(
    db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A holdless adopted row whose own hold already COMPLETED at its collector is history: it is not reset.

    With one collector, a member's own non-OPEN collector state is also its
    group's settled evidence at that collector (every non-OPEN status records
    ``completed_at``), so two facts keep this row off the reset at once.
    """
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _arrive_collector,
        _collector_key,
        _mint_expand_group,
        _node_state_rows,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.contracts.scheduler import TokenWorkStatus

    factory, processor = _live_leader(db, payload_path, page_fails=False)
    children, _group_id = _mint_expand_group(factory, processor)
    assert _arrive_collector(factory, processor, children[0], ingest_sequence=1) == []
    _complete_collector_hold(db, factory, children[0].token_id)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    with db.connection() as conn:
        assert _work_rows(conn) == {children[0].token_id: (TokenWorkStatus.BLOCKED.value, _collector_key(db), crashed_epoch)}
        assert _node_state_rows(conn, _COLLECTOR_NODE) == {children[0].token_id: ("completed", True)}
    resets = _record_resets(monkeypatch, before_first=None)

    with pytest.raises(AuditIntegrityError, match="have BLOCKED members but no release record or recorded group failure"):
        _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="holdless-own-state")

    assert resets == [], "the row's own collector state must keep it off the reset"
    with db.connection() as conn:
        assert _work_rows(conn)[children[0].token_id][2] == crashed_epoch


def exercise_holdless_row_with_a_terminal_outcome_is_not_reset(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A holdless adopted row whose token already has a terminal outcome is not reset; the strict restore refuses it."""
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _member_token_id,
        _resume_barrier_factory,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.audit import TokenRef
    from elspeth.contracts.enums import TerminalOutcome, TerminalPath
    from elspeth.contracts.errors import AuditIntegrityError

    _adopted_pre_hold_image(db, payload_path, monkeypatch, complete_first_hold=False)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    pre_hold_token = _member_token_id(db, 1)
    held_token = _member_token_id(db, 0)
    _resume_barrier_factory(db, payload_path, takeover=False).data_flow.record_token_outcome_leader(
        TokenRef(token_id=pre_hold_token, run_id=RUN_ID),
        TerminalOutcome.FAILURE,
        TerminalPath.UNROUTED,
        coordination_token=leader_token_for(db, RUN_ID),
        error_hash="0" * 16,
    )
    resets = _record_resets(monkeypatch, before_first=None)

    with pytest.raises(AuditIntegrityError, match=_strict_refusal(pre_hold_token)):
        _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="holdless-terminal")

    assert resets == [], "a terminal outcome must keep the row off the reset"
    with db.connection() as conn:
        work = _work_rows(conn)
    assert work[pre_hold_token][2] == crashed_epoch
    assert work[held_token][2] == crashed_epoch


def exercise_adopted_loss_without_open_hold_is_not_reset(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An adopted member loss and no OPEN hold in the group keep the pre-hold row adopted; the resume refuses at restore.

    A reset would re-adopt the row into a group that intake opens without
    the adopted loss, so the roster could never settle.
    """
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _loss_rows,
        _node_state_rows,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.errors import AuditIntegrityError

    children = _adopted_loss_pre_hold_image(db, payload_path, monkeypatch, open_sibling_hold=False)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    pre_hold = children[0]
    _assert_no_hold_adopted_loss_image(db, children, crashed_epoch)
    resets = _record_resets(monkeypatch, before_first=None)

    with pytest.raises(AuditIntegrityError, match=_strict_refusal(pre_hold.token_id)):
        _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="adopted-loss-no-hold")

    assert resets == [], "an adopted loss with no OPEN hold must keep the row off the reset"
    _assert_no_hold_adopted_loss_image(db, children, crashed_epoch)
    with db.connection() as conn:
        assert _work_rows(conn)[pre_hold.token_id][2] == crashed_epoch
        assert [loss[5] for loss in _loss_rows(conn)] == [crashed_epoch]
        assert _node_state_rows(conn, _COLLECTOR_NODE) == {}


def exercise_adopted_loss_with_open_hold_is_reset_and_settles(db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another member's OPEN hold puts the group on the restore path, which rebuilds the adopted loss from the ledger.

    The pre-hold row is reset; the next intake re-adopts it once, the roster
    settles (two arrivals and one loss) and require_all fails the group
    without calling the plugin.
    """
    from sqlalchemy import select
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _collector_plugin,
        _loss_rows,
        _node_state_rows,
        _outcome_rows,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.enums import TerminalOutcome, TerminalPath
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import token_work_items_table

    held, lost, pre_hold = _adopted_loss_pre_hold_image(db, payload_path, monkeypatch, open_sibling_hold=True)
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    with db.connection() as conn:
        pre_hold_work_item_id = conn.execute(
            select(token_work_items_table.c.work_item_id).where(
                token_work_items_table.c.run_id == RUN_ID, token_work_items_table.c.token_id == pre_hold.token_id
            )
        ).scalar_one()
    resets = _record_resets(monkeypatch, before_first=None)

    factory, processor, executor = _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="adopted-loss-open-hold")

    assert resets == [([pre_hold_work_item_id], 1)], "the OPEN hold keeps the group restorable, so the pre-hold row is reset"
    with db.connection() as conn:
        work = _work_rows(conn)
    assert work[pre_hold.token_id][2] is None
    assert work[held.token_id][2] == crashed_epoch

    successor = leader_token_for(db, RUN_ID)
    adoptions: list[tuple[str, bool, int | None]] = []
    original_adopt = TokenSchedulerRepository.adopt_blocked_barrier_item

    def recording_adopt(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        adoption = original_adopt(self, **kwargs)
        adoptions.append((kwargs["token_id"], adoption.adopted, adoption.barrier_adopted_epoch))
        return adoption

    monkeypatch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", recording_adopt)
    processor.run_barrier_intake(make_context(landscape=factory.plugin_audit_writer(), coordination_token=successor))

    assert adoptions == [(pre_hold.token_id, True, successor.leader_epoch)]
    assert _collector_plugin(executor).batch_calls == 0, "require_all fails a group with a lost member; the plugin never runs"
    with db.connection() as conn:
        outcomes = _outcome_rows(conn)
        work = _work_rows(conn)
        holds = _node_state_rows(conn, _COLLECTOR_NODE)
        losses = _loss_rows(conn)
    failed = (TerminalOutcome.FAILURE.value, TerminalPath.UNROUTED.value)
    assert (outcomes[held.token_id], outcomes[pre_hold.token_id]) == (failed, failed)
    assert outcomes[lost.token_id] == (TerminalOutcome.FAILURE.value, TerminalPath.QUARANTINED_AT_SOURCE.value)
    assert holds == {held.token_id: ("failed", True), pre_hold.token_id: ("failed", True)}, "one hold per arrival that reached accept"
    assert [loss[5] for loss in losses] == [crashed_epoch], "the ledger loss is not re-adopted"
    assert TokenWorkStatus.BLOCKED.value not in {status for status, _key, _epoch in work.values()}
    assert processor.has_blocked_barrier_work() is False


def exercise_unadopted_loss_without_open_hold_is_reset_and_settles(
    db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A staged, unadopted member loss and no OPEN hold: the pre-hold row is reset and the roster settles.

    No loss is adopted, so nothing keeps the row off the reset. The next
    intake re-adopts the arrival and opens the group with its hold, then its
    loss replay adopts the staged loss and notifies it, so the group sees
    both members and require_all fails it without calling the plugin.
    """
    from sqlalchemy import select
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _ERR_NODE,
        _collector_plugin,
        _group_rows,
        _loss_rows,
        _node_state_rows,
        _outcome_rows,
        _takeover_collector_processor,
        _work_rows,
    )
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.enums import TerminalOutcome, TerminalPath
    from elspeth.contracts.scheduler import TokenWorkStatus
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
    from elspeth.core.landscape.schema import token_work_items_table

    children = _adopted_loss_pre_hold_image(db, payload_path, monkeypatch, open_sibling_hold=False, replay_the_loss=False)
    pre_hold, lost = children
    crashed_epoch = leader_token_for(db, RUN_ID).leader_epoch
    _assert_no_hold_adopted_loss_image(db, children, crashed_epoch)
    with db.connection() as conn:
        assert [loss[5] for loss in _loss_rows(conn)] == [None], "the loss is staged, not adopted"
        pre_hold_work_item_id = conn.execute(
            select(token_work_items_table.c.work_item_id).where(
                token_work_items_table.c.run_id == RUN_ID, token_work_items_table.c.token_id == pre_hold.token_id
            )
        ).scalar_one()
    resets = _record_resets(monkeypatch, before_first=None)

    factory, processor, executor = _takeover_collector_processor(db, payload_path, page_fails=None, checkpoint_id="unadopted-loss-no-hold")

    assert resets == [([pre_hold_work_item_id], 1)], "no adopted loss, so the pre-hold row is reset"
    with db.connection() as conn:
        assert _work_rows(conn)[pre_hold.token_id][2] is None

    successor = leader_token_for(db, RUN_ID)
    assert successor.leader_epoch > crashed_epoch
    adoptions: list[tuple[str, bool, int | None]] = []
    original_adopt = TokenSchedulerRepository.adopt_blocked_barrier_item

    def recording_adopt(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        adoption = original_adopt(self, **kwargs)
        adoptions.append((kwargs["token_id"], adoption.adopted, adoption.barrier_adopted_epoch))
        return adoption

    monkeypatch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", recording_adopt)
    processor.run_barrier_intake(make_context(landscape=factory.plugin_audit_writer(), coordination_token=successor))

    assert adoptions == [(pre_hold.token_id, True, successor.leader_epoch)]
    assert _collector_plugin(executor).batch_calls == 0, "require_all fails a group with a lost member; the plugin never runs"
    with db.connection() as conn:
        outcomes = _outcome_rows(conn)
        work = _work_rows(conn)
        holds = _node_state_rows(conn, _COLLECTOR_NODE)
        losses = _loss_rows(conn)
        assert _node_state_rows(conn, _ERR_NODE) == {lost.token_id: ("failed", True)}
        assert _group_rows(conn) == [("expand", 2, None)], "no release group"
    assert outcomes[pre_hold.token_id] == (TerminalOutcome.FAILURE.value, TerminalPath.UNROUTED.value)
    assert outcomes[lost.token_id] == (TerminalOutcome.FAILURE.value, TerminalPath.QUARANTINED_AT_SOURCE.value)
    assert work[pre_hold.token_id][0] == TokenWorkStatus.TERMINAL.value
    assert holds == {pre_hold.token_id: ("failed", True)}, "one hold, opened by the re-adopted arrival"
    assert [loss[5] for loss in losses] == [successor.leader_epoch], "the successor's replay adopted the staged loss"
    assert TokenWorkStatus.BLOCKED.value not in {status for status, _key, _epoch in work.values()}
    assert TokenWorkStatus.PENDING_SINK.value not in {status for status, _key, _epoch in work.values()}
    assert processor.has_blocked_barrier_work() is False


def exercise_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort(
    db: LandscapeDB, payload_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """best_effort: the staged loss counts as settled, and the survivors flush once when the last member arrives.

    Roster {0, 1, 2}: member 1's loss is staged, member 0 dies pre-hold and
    member 2 has not arrived, so the group has no hold. The resume resets
    member 0; one intake re-adopts it and replays the loss, and the group
    stays held. Member 2's arrival then settles the roster and the one group
    flushes once, with members 0 and 2.
    """
    from tests.e2e.recovery.test_barrier_process_death_matrix import (
        _COLLECTOR_NODE,
        _OPENER_NODE,
        _OPENER_TOKEN,
        _arrive_collector,
        _collector_plugin,
        _expand_group_id,
        _group_rows,
        _loss_rows,
        _node_state_rows,
        _outcome_rows,
        _takeover_collector_processor,
        _work_rows,
        _write_pending_collector_output,
    )
    from tests.fixtures.factories import make_context
    from tests.fixtures.landscape import leader_token_for
    from tests.integration.pipeline.test_barrier_intake_dispositions import RUN_ID

    from elspeth.contracts.enums import TerminalOutcome, TerminalPath
    from elspeth.contracts.scheduler import TokenWorkStatus

    children = _adopted_loss_pre_hold_image(
        db, payload_path, monkeypatch, open_sibling_hold=False, replay_the_loss=False, waiting_member=True, policy="best_effort"
    )
    member_0, lost, member_2 = children
    with db.connection() as conn:
        assert member_2.token_id not in _work_rows(conn), "member 2 has not arrived"
    resets = _record_resets(monkeypatch, before_first=None)

    factory, processor, executor = _takeover_collector_processor(
        db, payload_path, page_fails=None, checkpoint_id="unadopted-loss-best-effort", policy="best_effort"
    )
    successor = leader_token_for(db, RUN_ID)
    assert processor._group_bindings.by_opener_node()[_OPENER_NODE].policy == "best_effort"
    assert len(resets) == 1 and resets[0][1] == 1, "no adopted loss, so the pre-hold row is reset"
    processor.run_barrier_intake(make_context(landscape=factory.plugin_audit_writer(), coordination_token=successor))

    # Between the loss replay and member 2's arrival the group is held: no flush, no completion, no release group.
    assert _collector_plugin(executor).batch_calls == 0
    with db.connection() as conn:
        assert _node_state_rows(conn, _COLLECTOR_NODE) == {member_0.token_id: ("open", False)}
        assert _group_rows(conn) == [("expand", 3, None)]
        assert [loss[5] for loss in _loss_rows(conn)] == [successor.leader_epoch], "the successor's replay adopted the staged loss"
        status, _key, epoch = _work_rows(conn)[member_0.token_id]
        assert (status, epoch) == (TokenWorkStatus.BLOCKED.value, successor.leader_epoch), "re-adopted once, by the successor"
    assert processor.has_blocked_barrier_work() is True

    _arrive_collector(factory, processor, member_2, ingest_sequence=4)

    plugin = _collector_plugin(executor)
    assert plugin.batch_calls == 1 and plugin.seen == [[10, 40]], "one flush, carrying members 0 and 2"
    with db.connection() as conn:
        assert _group_rows(conn) == [("expand", 1, _expand_group_id(db)), ("expand", 3, None)], "one group, one release"
        holds = _node_state_rows(conn, _COLLECTOR_NODE)
        outcomes = _outcome_rows(conn)
    assert holds == {member_0.token_id: ("completed", True), member_2.token_id: ("completed", True), _OPENER_TOKEN: holds[_OPENER_TOKEN]}
    coalesced = (TerminalOutcome.SUCCESS.value, TerminalPath.COALESCED.value)
    assert (outcomes[member_0.token_id], outcomes[member_2.token_id]) == (coalesced, coalesced)
    assert outcomes[lost.token_id] == (TerminalOutcome.FAILURE.value, TerminalPath.QUARANTINED_AT_SOURCE.value)
    assert _write_pending_collector_output(factory) == [{"value": 50, "count": 2}]
    with db.connection() as conn:
        statuses = {status for status, _key, _epoch in _work_rows(conn).values()}
    assert TokenWorkStatus.BLOCKED.value not in statuses and TokenWorkStatus.PENDING_SINK.value not in statuses
    assert processor.has_blocked_barrier_work() is False


def _on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: Callable[[LandscapeDB, str, pytest.MonkeyPatch], None]) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB(url)
        try:
            assert db.engine.dialect.name == "postgresql"
            scenario(db, str(tmp_path / "payloads"), monkeypatch)
        finally:
            db.close()


def test_collector_pre_hold_restore_is_fenced_and_readopts_once_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_pre_hold_reset_is_fenced_and_readopts_once)


def test_collector_holdless_row_with_group_history_is_not_reset_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_holdless_row_with_group_history_is_not_reset)


def test_collector_holdless_row_with_its_own_collector_state_is_not_reset_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_holdless_row_with_its_own_collector_state_is_not_reset)


def test_collector_holdless_row_with_a_terminal_outcome_is_not_reset_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_holdless_row_with_a_terminal_outcome_is_not_reset)


def test_collector_adopted_loss_without_open_hold_is_not_reset_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_adopted_loss_without_open_hold_is_not_reset)


def test_collector_adopted_loss_with_open_hold_is_reset_and_settles_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_adopted_loss_with_open_hold_is_reset_and_settles)


def test_collector_unadopted_loss_without_open_hold_is_reset_and_settles_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_unadopted_loss_without_open_hold_is_reset_and_settles)


def test_collector_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on_postgres(tmp_path, monkeypatch, exercise_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort)
