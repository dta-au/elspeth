"""Slice 3 (ADR-030 §E.4 / §G new-errors row): live-BUFFERED restore reads.

``token_outcomes`` has NO non-terminal uniqueness (the only unique index is
partial on ``completed=1``), so a deposed leader's unfenced intake could
historically write a SECOND BUFFERED acceptance which
``get_token_outcome``'s ``ORDER BY ... LIMIT 1`` silently swallowed.
``list_live_buffered_outcomes`` surfaces every live acceptance so the restore
path (``_derive_restored_batch_id``) can refuse loudly with Tier-1 instead of
silent latest-wins; ``find_duplicate_live_buffered_acceptances`` is the run-wide
belt for restore entry.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import Batch, NodeType, Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.core.landscape.schema import tokens_table
from tests.fixtures.audit_hashing import fake_error_hash
from tests.fixtures.landscape import (
    RecorderSetup,
    leader_coordination_token,
    lowered_sqlite_variable_limit,
    make_recorder_with_run,
    record_statement_binds,
    register_test_node,
)

NOW = datetime(2026, 6, 12, 12, 0, 0, tzinfo=UTC)


def _setup_buffered_token() -> tuple[RecorderSetup, str, Batch, Token]:
    """Run + agg node + batch + one token; returns (setup, agg_node_id, batch, token)."""
    setup = make_recorder_with_run(run_id="run-buf-1")
    agg_node_id = register_test_node(
        setup.factory.data_flow, setup.run_id, "agg-node-1", node_type=NodeType.TRANSFORM, plugin_name="batch_stats", sequence=1
    )
    batch = setup.factory.execution.create_batch(agg_node_id, coordination_token=leader_coordination_token(setup.factory, setup.run_id))
    _row, token = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    return setup, agg_node_id, batch, token


def test_single_live_buffered_outcome_is_returned() -> None:
    setup, _node_id, batch, token = _setup_buffered_token()
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    outcome_id = setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )

    live = setup.factory.barrier_restore.list_live_buffered_outcomes(ref)

    assert [outcome.outcome_id for outcome in live] == [outcome_id]
    assert live[0].completed is False
    assert live[0].path is TerminalPath.BUFFERED
    assert live[0].batch_id == batch.batch_id


def test_duplicate_live_buffered_outcomes_are_all_returned_in_order() -> None:
    """The F2 image: no non-terminal uniqueness, so a second BUFFERED INSERT
    succeeds — the verb must surface BOTH, never latest-wins."""
    setup, _node_id, batch, token = _setup_buffered_token()
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    first = setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    second = setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )

    live = setup.factory.barrier_restore.list_live_buffered_outcomes(ref)

    assert len(live) == 2
    assert {outcome.outcome_id for outcome in live} == {first, second}
    # Deterministic order: (recorded_at, outcome_id).
    assert [outcome.outcome_id for outcome in live] == sorted(
        [outcome.outcome_id for outcome in live],
        key=lambda oid: (next(o.recorded_at for o in live if o.outcome_id == oid), oid),
    )
    # The historical read silently took ONE of them — the new verb is what
    # lets the restore path refuse instead.
    silent = setup.factory.data_flow.get_token_outcome(token.token_id)
    assert silent is not None and silent.outcome_id in {first, second}


def test_flushed_token_buffered_history_is_exempt() -> None:
    """A token with a terminal outcome has NO live BUFFERED rows — its
    BUFFERED row is dead history (the batch flushed)."""
    setup, _node_id, batch, token = _setup_buffered_token()
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    setup.factory.data_flow.record_token_outcome_leader(
        ref,
        TerminalOutcome.TRANSIENT,
        TerminalPath.BATCH_CONSUMED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )

    assert setup.factory.barrier_restore.list_live_buffered_outcomes(ref) == []
    assert setup.factory.barrier_restore.find_duplicate_live_buffered_acceptances(setup.run_id) == []


def test_no_outcomes_is_empty() -> None:
    setup, _node_id, _batch, token = _setup_buffered_token()
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    assert setup.factory.barrier_restore.list_live_buffered_outcomes(ref) == []


def test_run_wide_duplicate_sweep_names_only_duplicated_tokens() -> None:
    setup, _node_id, batch, token = _setup_buffered_token()
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    setup.factory.data_flow.record_token_outcome_leader(
        ref,
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )

    # A healthy sibling token with ONE live BUFFERED row stays out of the report.
    _row2, token2 = setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        1,
        {"id": 2},
        source_row_index=1,
        ingest_sequence=1,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )
    setup.factory.data_flow.record_token_outcome_leader(
        TokenRef(token_id=token2.token_id, run_id=setup.run_id),
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
    )

    assert setup.factory.barrier_restore.find_duplicate_live_buffered_acceptances(setup.run_id) == [(token.token_id, 2)]


def test_failed_unrouted_reconcile_read_scopes_to_failure_unrouted() -> None:
    """The aggregation §E.3a reconcile signature (elspeth-55546a6fd6): only
    completed (FAILURE, UNROUTED) tokens are returned. The success-path
    BATCH_CONSUMED residual (elspeth-3977d8ab60, which still owes a sink output)
    and a still-live BUFFERED token are BOTH excluded, so the restore reconcile
    never silently releases a row that is not the failed-flush crash signature.
    """
    setup, _node_id, batch, failed_token = _setup_buffered_token()
    df = setup.factory.data_flow
    run_id = setup.run_id

    # Token A: terminally FAILED via the failure-arm signature → swept.
    df.record_token_outcome_leader(
        TokenRef(token_id=failed_token.token_id, run_id=run_id),
        TerminalOutcome.FAILURE,
        TerminalPath.UNROUTED,
        error_hash=fake_error_hash("deadbeef"),
        coordination_token=leader_coordination_token(setup.factory, run_id),
    )

    # Token B: BATCH_CONSUMED success residual → NOT swept.
    _row_b, token_b = df.create_row_with_token(
        setup.source_node_id,
        1,
        {"id": 2},
        source_row_index=1,
        ingest_sequence=1,
        coordination_token=leader_coordination_token(setup.factory, run_id),
    )
    df.record_token_outcome_leader(
        TokenRef(token_id=token_b.token_id, run_id=run_id),
        TerminalOutcome.TRANSIENT,
        TerminalPath.BATCH_CONSUMED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, run_id),
    )

    # Token C: still live BUFFERED → NOT swept.
    _row_c, token_c = df.create_row_with_token(
        setup.source_node_id,
        2,
        {"id": 3},
        source_row_index=2,
        ingest_sequence=2,
        coordination_token=leader_coordination_token(setup.factory, run_id),
    )
    df.record_token_outcome_leader(
        TokenRef(token_id=token_c.token_id, run_id=run_id),
        None,
        TerminalPath.BUFFERED,
        batch_id=batch.batch_id,
        coordination_token=leader_coordination_token(setup.factory, run_id),
    )

    result = setup.factory.barrier_restore.find_failed_unrouted_terminal_token_ids(
        run_id, [failed_token.token_id, token_b.token_id, token_c.token_id]
    )

    assert result == frozenset({failed_token.token_id})


def test_failed_unrouted_reconcile_read_empty_input_short_circuits() -> None:
    setup, _node_id, _batch, _token = _setup_buffered_token()
    assert setup.factory.barrier_restore.find_failed_unrouted_terminal_token_ids(setup.run_id, []) == frozenset()


# --- Bound-parameter budget (elspeth-5887 X2) ---------------------------------
# Resume reconciles a restored barrier by reading the (FAILURE, UNROUTED)
# terminals among its members, and a barrier's member set has no row cap, so
# the read may not bind a list that grows with the member count. SQLite here
# refuses a statement over 99 binds, with the shared budget lowered to 60.


def test_failed_unrouted_reconcile_read_binds_a_bounded_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.landscape import bind_budget

    monkeypatch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", 60)
    members = 120
    with lowered_sqlite_variable_limit(monkeypatch, 99):
        setup = make_recorder_with_run(run_id="run-bound-1")
        token = leader_coordination_token(setup.factory, setup.run_id)
        token_ids: list[str] = []
        for index in range(members):
            _row, member = setup.factory.data_flow.create_row_with_token(
                setup.source_node_id, index, {"id": index}, source_row_index=index, ingest_sequence=index, coordination_token=token
            )
            token_ids.append(member.token_id)
        # Every member but each seventh carries the failed-flush terminal.
        failed = frozenset(token_id for index, token_id in enumerate(token_ids) if index % 7)
        for token_id in failed:
            setup.factory.data_flow.record_token_outcome_leader(
                TokenRef(token_id=token_id, run_id=setup.run_id),
                TerminalOutcome.FAILURE,
                TerminalPath.UNROUTED,
                error_hash=fake_error_hash("deadbeef"),
                coordination_token=token,
            )
        # Control: this connection refuses a statement that binds one parameter per member.
        with setup.db.connection() as conn, pytest.raises(OperationalError, match="too many SQL variables"):
            conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.token_id.in_(token_ids)))

        with record_statement_binds() as binds:
            result = setup.factory.barrier_restore.find_failed_unrouted_terminal_token_ids(setup.run_id, token_ids)

    assert result == failed
    # 60 chunked ids plus the fixed run / completed / outcome / path predicates.
    assert binds.executions > 0
    assert binds.max_binds <= 60 + 4, binds.statement
