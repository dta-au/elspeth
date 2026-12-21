"""Delayed producer handoff after a leader delivers a peer's parked work."""

from __future__ import annotations

import pytest
from sqlalchemy import insert, update

from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import scheduler_events_table, token_outcomes_table, token_work_items_table
from tests.fixtures.landscape import landscape_database_now
from tests.unit.core.landscape.test_scheduler_events import (
    _COORD_TOKEN,
    _insert_scheduler_prerequisites,
    _make_pending_sink,
    _make_scheduler_engine,
)


@pytest.mark.parametrize(
    "scenario",
    [
        "claimed",
        "delivered",
        "no_decision",
        "wrong_origin",
        "wrong_actor",
        "wrong_attempt",
        "wrong_node",
        "wrong_status",
        "wrong_owner",
        "still_leased",
        "missing_bundle",
        "direct_follower_terminal",
    ],
)
def test_pending_producer_checks_entire_leader_sink_sequence(scenario: str) -> None:
    engine = _make_scheduler_engine()
    repo = TokenSchedulerRepository(engine)
    now = landscape_database_now(engine)
    payload = _insert_scheduler_prerequisites(engine, now=now)
    work = _make_pending_sink(repo, run_id="run-1", token_id="token-1", row_id="row-1", payload=payload)
    direct = scenario == "direct_follower_terminal"
    if not direct:
        leased = repo.claim_pending_sink(coordination_token=_COORD_TOKEN, lease_owner="worker-b", lease_seconds=60)
        assert leased is not None and leased.work_item_id == work.work_item_id
    if scenario != "claimed":
        if scenario != "no_decision":
            with engine.begin() as conn:
                conn.execute(
                    insert(token_outcomes_table).values(
                        outcome_id="sink-decision",
                        run_id="run-1",
                        token_id="token-1",
                        outcome="success",
                        path="default_flow",
                        completed=1,
                        recorded_at=now,
                        sink_name="sink-a",
                    )
                )
        assert (
            repo.mark_pending_sink_terminal(
                token_id="token-1", expected_lease_owner="worker-a" if direct else "worker-b", coordination_token=_COORD_TOKEN
            )
            == 1
        )
    terminal_changes: dict[str, dict[str, object]] = {
        "wrong_origin": {"from_lease_owner": "worker-a"},
        "wrong_actor": {"caller_owner": "worker-a"},
        "wrong_attempt": {"from_attempt": work.attempt + 1},
        "wrong_node": {"node_id": None},
        "wrong_status": {"from_status": "pending_sink"},
        "wrong_owner": {"to_lease_owner": "worker-b"},
    }
    if scenario in terminal_changes:
        with engine.begin() as conn:
            assert (
                conn.execute(
                    update(scheduler_events_table)
                    .where(scheduler_events_table.c.event_type == "mark_pending_sink_terminal")
                    .values(terminal_changes[scenario])
                ).rowcount
                == 1
            )
    if scenario in {"still_leased", "missing_bundle"}:
        with engine.begin() as conn:
            mutation = update(token_work_items_table).where(token_work_items_table.c.work_item_id == work.work_item_id)
            mutation = mutation.values(lease_expires_at=now) if scenario == "still_leased" else mutation.values(pending_sink_name="")
            assert conn.execute(mutation).rowcount == 1
    assert repo.reads.can_relinquish_pending(
        run_id="run-1", caller_owner="reaper", pending={work.work_item_id: ("token-1", "row-1", "normalize")}
    ) is (scenario in {"claimed", "delivered"})
