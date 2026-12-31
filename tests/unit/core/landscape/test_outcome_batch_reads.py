"""One outcome batch reads its stored facts in bounded statements and still judges every token on its own rows."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from sqlalchemy import Connection, func, select

from elspeth.contracts import NodeType
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.bind_budget import BIND_BUDGET_PER_STATEMENT
from elspeth.core.landscape.data_flow.outcomes import TokenOutcomeWrite
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import nodes_table, rows_table, token_outcomes_table, tokens_table
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db, record_statement_binds

_COUNT = BIND_BUDGET_PER_STATEMENT + 1
# The first, a middle and the last token of the first statement, and the only token of the second.
_PLACES = (0, 450, BIND_BUDGET_PER_STATEMENT - 1, BIND_BUDGET_PER_STATEMENT)


class _UndoError(Exception):
    """Ends a transaction whose writes the next case must not see."""


@pytest.fixture
def ledger_db() -> Iterator[LandscapeDB]:
    db = make_landscape_db()
    try:
        yield db
    finally:
        db.close()


class OutcomeBatchCases:
    @pytest.fixture
    def recorded(self, ledger_db: LandscapeDB) -> tuple[RecorderFactory, CoordinationToken, list[TokenOutcomeWrite]]:
        """A run with one token more than one statement reads; the ids sort in the order of the batch."""
        factory = make_factory(ledger_db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        leader = leader_token_for(ledger_db, run.run_id)
        factory.data_flow.register_node(
            "source",
            NodeType.SOURCE,
            "1.0",
            {},
            node_id="source",
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=leader,
        )
        _row, first = factory.data_flow.create_row_with_token(
            "source", 0, {"value": 1}, source_row_index=0, ingest_sequence=0, token_id="token-0000", coordination_token=leader
        )
        with ledger_db.write_connection() as conn:
            stored = dict(conn.execute(select(tokens_table).where(tokens_table.c.token_id == first.token_id)).mappings().one())
            conn.execute(tokens_table.insert(), [{**stored, "token_id": f"token-{i:04}"} for i in range(1, _COUNT)])
        writes = [
            TokenOutcomeWrite(TokenRef(f"token-{i:04}", run.run_id), TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")
            for i in range(_COUNT)
        ]
        return factory, leader, writes

    @pytest.mark.parametrize("fault", ["missing-token", "foreign-row", "abandoned-before", "decided-before"])
    def test_the_stored_history_of_every_place_is_checked(
        self, ledger_db: LandscapeDB, recorded: tuple[RecorderFactory, CoordinationToken, list[TokenOutcomeWrite]], fault: str
    ) -> None:
        factory, leader, writes = recorded
        outcomes = factory.data_flow.outcomes
        other = factory.run_lifecycle.begin_run(config={}, canonical_version="v1").run_id
        for place in _PLACES:
            batch = list(writes)
            token_id = batch[place].ref.token_id
            abandoned = TokenOutcomeWrite(batch[place].ref, None, TerminalPath.ABANDONED)
            with (
                pytest.raises(_UndoError),
                fenced_leader_transaction(ledger_db.engine, token=leader, window_seconds=300, verb="test_batch") as conn,
            ):
                if fault == "missing-token":
                    token_id = f"{token_id}-unknown"
                    batch[place] = replace(batch[place], ref=TokenRef(token_id, leader.run_id))
                    reason = f"Token '{token_id}' does not exist in the tokens table"
                elif fault == "foreign-row":
                    self._move_token(conn, token_id, other)
                    reason = f"token '{token_id}' belongs to run '{other}'"
                else:
                    earlier = abandoned if fault == "abandoned-before" else batch[place]
                    batch[place] = batch[place] if fault == "abandoned-before" else abandoned
                    outcomes.record_token_outcomes_on(conn, run_id=leader.run_id, outcomes=[earlier])
                    reason = f"for token '{token_id}': .* already exists; decided-plus-abandoned"
                before = conn.scalar(select(func.count()).select_from(token_outcomes_table))
                with pytest.raises(AuditIntegrityError, match=reason):
                    outcomes.record_token_outcomes_on(conn, run_id=leader.run_id, outcomes=batch)
                assert conn.scalar(select(func.count()).select_from(token_outcomes_table)) == before
                raise _UndoError

    @staticmethod
    def _move_token(conn: Connection, token_id: str, run_id: str) -> None:
        """Give the token a row of another run, so that both stored records name that run."""
        row = dict(
            conn.execute(
                select(rows_table)
                .join(tokens_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(tokens_table.c.token_id == token_id)
            )
            .mappings()
            .one()
        )
        node = dict(conn.execute(select(nodes_table).where(nodes_table.c.node_id == "source")).mappings().one())
        conn.execute(nodes_table.insert().values(**{**node, "run_id": run_id}))
        conn.execute(rows_table.insert().values(**{**row, "row_id": "row-other", "run_id": run_id}))
        conn.execute(tokens_table.update().where(tokens_table.c.token_id == token_id).values(row_id="row-other", run_id=run_id))

    def test_the_number_of_statements_follows_the_reads_and_not_the_tokens(
        self, ledger_db: LandscapeDB, recorded: tuple[RecorderFactory, CoordinationToken, list[TokenOutcomeWrite]]
    ) -> None:
        factory, leader, writes = recorded
        counts: list[int] = []
        for size in (2, BIND_BUDGET_PER_STATEMENT, _COUNT):
            with (
                pytest.raises(_UndoError),
                fenced_leader_transaction(ledger_db.engine, token=leader, window_seconds=300, verb="test_batch") as conn,
            ):
                with record_statement_binds() as statements:
                    ids = factory.data_flow.outcomes.record_token_outcomes_on(
                        conn, run_id=leader.run_id, outcomes=writes[:size], dependencies_prelocked=True
                    )
                assert len(set(ids)) == size
                counts.append(statements.executions)
                raise _UndoError
        two, one_read, two_reads = counts
        assert 0 < two == one_read == two_reads - 2


class TestSqliteOutcomeBatches(OutcomeBatchCases):
    """SQLite: the write transaction itself keeps the facts stable."""
