"""A claim names whether an earlier work item of the same token was claimed more than once.

A token's work is a chain of work items: one ends at a hold, and the release
gives the token the next. The claim of a later item says whether an earlier
one was returned to the queue after a claim that did not finish. The engine
then numbers this claim's attempts above everything the token has recorded.

The fact is read by a statement that the claim runs anyway, and it is the
same for every worker of the run.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Dialect

from elspeth.contracts import NodeType
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.landscape.database import Tier1Engine
from elspeth.core.landscape.scheduler.work_items import EARLIER_CLAIM_LOST_COLUMN, earlier_claim_columns, earlier_claim_lost_clause
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import nodes_table, rows_table, run_workers_table, token_work_items_table, tokens_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import expire_lease, landscape_database_now, recorded_read_ordinal
from tests.helpers.sqlite_steps import sqlite_steps
from tests.unit.core.landscape.test_scheduler_events import _insert_scheduler_prerequisites, _make_scheduler_engine

_RUN = "run-1"
_LEADER = CoordinationToken(run_id=_RUN, worker_id="worker-b", leader_epoch=1)
FIRST_STEP, SECOND_STEP, _THIRD_STEP = "normalize", "enrich", "publish"
_STEP_INDEX = {FIRST_STEP: 1, SECOND_STEP: 2, _THIRD_STEP: 3}


class RunOfThreeWorkers:
    """One run with three steps, three workers, and as many tokens as a test asks for."""

    def __init__(self, engine: Tier1Engine | None = None) -> None:
        self.engine: Tier1Engine = _make_scheduler_engine() if engine is None else engine
        self.now: datetime = landscape_database_now(self.engine)
        self.payload = _insert_scheduler_prerequisites(self.engine, now=self.now)
        self.scheduler = TokenSchedulerRepository(self.engine)
        with self.engine.begin() as conn:
            for node_id in (SECOND_STEP, _THIRD_STEP):
                conn.execute(
                    insert(nodes_table).values(
                        run_id=_RUN,
                        node_id=node_id,
                        plugin_name="identity",
                        node_type=NodeType.TRANSFORM.value,
                        plugin_version="1.0",
                        determinism="deterministic",
                        config_hash=fake_sha256("config"),
                        config_json="{}",
                        registered_at=self.now,
                    )
                )
            conn.execute(
                insert(run_workers_table).values(
                    worker_id="worker-c",
                    run_id=_RUN,
                    role="follower",
                    entry_point="join",
                    status="active",
                    registered_at=self.now,
                    heartbeat_expires_at=self.now + timedelta(hours=1),
                )
            )

    def token(self, number: int) -> str:
        """A further token of a row of its own; ``token-1`` exists from the start."""
        with self.engine.begin() as conn:
            conn.execute(
                insert(rows_table).values(
                    row_id=f"row-{number}",
                    run_id=_RUN,
                    source_node_id="source-0",
                    row_index=number,
                    source_row_index=number,
                    ingest_sequence=number,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256(f"hash-row-{number}"),
                    created_at=self.now,
                )
            )
            conn.execute(insert(tokens_table).values(token_id=f"token-{number}", row_id=f"row-{number}", run_id=_RUN, created_at=self.now))
        return f"token-{number}"

    def gives_work(self, token_id: str, node_id: str) -> None:
        """The token's next work item waits, as a release leaves it."""
        number = int(token_id.removeprefix("token-"))
        self.scheduler.enqueue_ready(
            member_token=_LEADER.membership,
            token_id=token_id,
            row_id=f"row-{number}",
            node_id=node_id,
            step_index=_STEP_INDEX[node_id],
            ingest_sequence=0 if number == 1 else number,
            row_payload_json=self.payload,
        )

    def claim(self, worker_id: str) -> TokenWorkItem:
        claimed = self.scheduler.claim_ready(
            member_token=WorkerMembershipToken(run_id=_RUN, worker_id=worker_id), lease_owner=worker_id, lease_seconds=30
        )
        assert claimed is not None
        return claimed

    def loses_its_claim(self, claimed: TokenWorkItem) -> None:
        """The lease runs out and the leader returns the item to the queue."""
        expire_lease(self.engine, claimed.work_item_id)
        assert self.scheduler.recover_expired_leases(stall_budget_seconds=0, coordination_token=_LEADER) == 1

    def finishes(self, claimed: TokenWorkItem) -> None:
        assert claimed.lease_owner is not None
        self.scheduler.mark_terminal(
            member_token=WorkerMembershipToken(run_id=_RUN, worker_id=claimed.lease_owner),
            work_item_id=claimed.work_item_id,
            expected_lease_owner=claimed.lease_owner,
        )


def test_the_claim_of_a_later_work_item_names_a_lost_claim_of_an_earlier_one_to_every_worker() -> None:
    """Three workers, no resume: the first loses its claim, the second finishes the item, the third claims the next."""
    run = RunOfThreeWorkers()
    run.gives_work("token-1", FIRST_STEP)
    first = run.claim("worker-a")
    run.loses_its_claim(first)

    second = run.claim("worker-b")
    # Control: the returned item itself says so by its own number, as before.
    assert (second.token_id, second.attempt, second.earlier_claim_lost) == ("token-1", 2, False)
    run.finishes(second)
    run.gives_work("token-1", SECOND_STEP)

    third = run.claim("worker-c")

    assert (third.token_id, third.node_id, third.attempt, third.earlier_claim_lost) == ("token-1", SECOND_STEP, 1, True)


def test_the_fact_stays_with_the_token_through_every_later_work_item() -> None:
    run = RunOfThreeWorkers()
    run.gives_work("token-1", FIRST_STEP)
    run.loses_its_claim(run.claim("worker-a"))
    run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", SECOND_STEP)
    run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", _THIRD_STEP)

    last = run.claim("worker-c")

    assert (last.node_id, last.attempt, last.earlier_claim_lost) == (_THIRD_STEP, 1, True)


def test_a_token_that_lost_no_claim_is_not_named_whatever_other_tokens_lost() -> None:
    run = RunOfThreeWorkers()
    other = run.token(2)
    run.gives_work(other, FIRST_STEP)
    run.loses_its_claim(run.claim("worker-a"))
    run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", FIRST_STEP)
    run.finishes(run.claim("worker-a"))
    run.gives_work("token-1", SECOND_STEP)

    later = run.claim("worker-c")

    assert (later.token_id, later.node_id, later.earlier_claim_lost) == ("token-1", SECOND_STEP, False)


def statements_of(run: RunOfThreeWorkers, call: Callable[[], object]) -> list[tuple[str, Any]]:
    """Every statement the call sends, with its values."""
    sent: list[tuple[str, Any]] = []

    def capture(_conn: object, _cursor: object, statement: str, parameters: object, _context: object, _many: bool) -> None:
        sent.append((statement, parameters))

    event.listen(run.engine, "before_cursor_execute", capture)
    try:
        call()
    finally:
        event.remove(run.engine, "before_cursor_execute", capture)
    return sent


def test_a_rows_first_work_item_is_claimed_without_asking() -> None:
    """A row's first work item is enqueued and claimed in one step; no earlier work item of its token can exist."""
    run = RunOfThreeWorkers()

    sent = statements_of(
        run,
        lambda: run.scheduler.enqueue_ready_claimed(
            member_token=WorkerMembershipToken(run_id=_RUN, worker_id="worker-a"),
            token_id="token-1",
            row_id="row-1",
            node_id=FIRST_STEP,
            step_index=_STEP_INDEX[FIRST_STEP],
            ingest_sequence=0,
            row_payload_json=run.payload,
            lease_owner="worker-a",
            lease_seconds=30,
        ),
    )

    statements = [statement for statement, _values in sent]
    assert any("UPDATE token_work_items" in statement for statement in statements), statements
    assert not [statement for statement in statements if "earlier_work" in statement], statements


def test_the_fact_rides_in_the_statement_that_reads_the_claimed_item_back() -> None:
    """No statement is added to a claim: the one that names the fact is the read of the claimed row."""
    run = RunOfThreeWorkers()
    run.gives_work("token-1", FIRST_STEP)

    statements = [statement for statement, _values in statements_of(run, lambda: run.claim("worker-a"))]

    naming = [statement for statement in statements if "earlier_work" in statement]
    assert len(naming) == 1, statements
    assert naming[0].lstrip().startswith("SELECT") and "token_work_items.lease_owner = ?" in naming[0], naming[0]
    reads_of_the_claimed_row = [
        statement for statement in statements if "token_work_items.lease_owner = ?" in statement and "SELECT" in statement
    ]
    assert reads_of_the_claimed_row == naming, statements


def test_naming_the_fact_costs_the_same_whatever_the_number_of_work_items_in_the_run() -> None:
    steps = []
    for others in (8, 400):
        run = RunOfThreeWorkers()
        for number in range(2, 2 + others):
            run.gives_work(run.token(number), FIRST_STEP)
            run.loses_its_claim(run.claim("worker-a"))
            run.finishes(run.claim("worker-a"))
        run.gives_work("token-1", FIRST_STEP)
        run.finishes(run.claim("worker-a"))
        run.gives_work("token-1", SECOND_STEP)
        steps.append(sqlite_steps(run.engine, lambda run=run: run.claim("worker-c")))
    few, many = steps
    assert few < many * 1.1 and many < few * 1.1, steps


def test_the_fact_is_read_through_the_index_of_a_tokens_work_items() -> None:
    run = RunOfThreeWorkers()
    run.gives_work("token-1", FIRST_STEP)
    [(statement, parameters)] = [sent for sent in statements_of(run, lambda: run.claim("worker-a")) if "earlier_work" in sent[0]]

    def plan_of(text: str) -> str:
        with run.engine.connect() as conn:
            return "\n".join(" ".join(map(str, row)) for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {text}", parameters))

    plan = plan_of(statement)
    # Control: the same statement, told to use no index for the lookup.
    assert statement.count("AS earlier_work") == 1
    control = plan_of(statement.replace("AS earlier_work", "AS earlier_work NOT INDEXED"))

    assert "SEARCH earlier_work USING" in plan and "(run_id=? AND token_id=?" in plan and "SCAN earlier_work" not in plan, plan
    assert "SCAN earlier_work" in control, control


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()], ids=lambda dialect: dialect.name)
def test_every_claim_reads_the_note_through_the_same_column(dialect: Dialect) -> None:
    """A claim holds the write lock, so it does not build the fixed clause again; its SQL stays that of a new clause."""
    (column,) = earlier_claim_columns(True)
    assert earlier_claim_columns(True)[0] is column
    assert earlier_claim_columns(False) == ()

    rebuilt = earlier_claim_lost_clause().label(EARLIER_CLAIM_LOST_COLUMN)
    read_back, expected = (str(select(token_work_items_table).add_columns(note).compile(dialect=dialect)) for note in (column, rebuilt))
    assert read_back == expected
    assert "earlier_work.attempt >" in read_back
