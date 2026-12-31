"""Compare restore reads to the original joins and measure the SQL the readers issue."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, Executable, Row, bindparam, event, insert, text, update
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.sql.visitors import iterate

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler import restore_read_model
from elspeth.core.landscape.scheduler.restore_read_model import BarrierRestoreReadModel
from elspeth.core.landscape.schema import (
    group_losses_table,
    group_records_table,
    node_states_table,
    token_lineage_frames_table,
    tokens_table,
)
from tests.fixtures.group_lineage import COALESCE_NODE_ID, NOW, OPENER_NODE_ID, RUN_ID
from tests.fixtures.landscape import make_recorder_with_run, register_test_node
from tests.helpers.postgres_target import postgres_test_target

_OTHER = "other-run"
_BRANCHES = tuple(f"branch{i}" for i in range(8))
_MERGE_BRANCHES = dict.fromkeys(_BRANCHES, "merge")
# VM steps are deterministic. Reads that stay linear in the groups measure about 1.0 at 50 -> 500
# groups; a read that scans the run's frames once per completed state measures about 9 to 10.
_MAX_STEPS_PER_GROUP_RATIO = 2.0

_OLD_COMPLETED = text("""
    SELECT DISTINCT s.node_id, f.group_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.token_id = f.token_id AND s.run_id = f.run_id
    WHERE s.run_id = :run_id AND s.node_id IN :nodes AND s.completed_at IS NOT NULL
""").bindparams(bindparam("nodes", expanding=True))
_OLD_RELEASED = text("""
    SELECT DISTINCT s.node_id, f.group_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.token_id = f.token_id AND s.run_id = f.run_id
    WHERE s.run_id = :run_id AND s.node_id IN :nodes AND s.completed_at IS NOT NULL AND s.status = 'completed'
""").bindparams(bindparam("nodes", expanding=True))
_OLD_ADOPTION = text("""
    SELECT DISTINCT s.node_id, f.group_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.run_id = f.run_id AND s.token_id = f.token_id
    WHERE s.run_id = :run_id AND s.node_id IN :nodes AND s.completed_at IS NOT NULL AND f.group_id IN :groups
""").bindparams(bindparam("nodes", expanding=True), bindparam("groups", expanding=True))
_OLD_NODES = text("""
    SELECT DISTINCT s.node_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.token_id = f.token_id AND s.run_id = f.run_id
    WHERE s.run_id = :run_id AND f.group_id = :group_id AND s.completed_at IS NOT NULL
""")
_OLD_MEMBERS = text("""
    SELECT DISTINCT s.token_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.token_id = f.token_id AND s.run_id = f.run_id
    WHERE s.run_id = :run_id AND s.node_id = :node_id AND f.group_id = :group_id AND s.completed_at IS NOT NULL
""")
_OLD_HAS_COMPLETED = text("""
    SELECT s.state_id
    FROM node_states AS s JOIN token_lineage_frames AS f ON s.token_id = f.token_id AND s.run_id = f.run_id
    WHERE s.run_id = :run_id AND s.node_id = :node_id AND f.group_id = :group_id AND s.completed_at IS NOT NULL
    LIMIT 1
""")
_OLD_HAS_RELEASED = text("""
    SELECT s.state_id FROM node_states AS s
    WHERE s.run_id = :run_id AND s.node_id = :node_id AND s.completed_at IS NOT NULL AND s.status = 'completed'
      AND EXISTS (SELECT 1 FROM token_lineage_frames AS f WHERE f.token_id = s.token_id
                  AND CASE WHEN f.run_id = s.run_id THEN f.group_id END = :group_id)
    LIMIT 1
""")
_OLD_AWAITING = text("""
    SELECT l.group_id, r.member_count, count(DISTINCT l.member_key), count(l.adopted_epoch),
           sum(CASE WHEN EXISTS (
               SELECT 1 FROM token_lineage_frames AS f WHERE f.token_id = l.token_id AND f.run_id = l.run_id
                 AND CASE WHEN f.group_id = l.group_id AND f.member_key = l.member_key THEN f.kind END = 'expand'
           ) THEN 0 ELSE 1 END)
    FROM group_losses AS l LEFT JOIN group_records AS r ON r.run_id = l.run_id AND r.group_id = l.group_id
    LEFT JOIN collector_group_failures AS c ON c.run_id = l.run_id AND c.group_id = l.group_id
    WHERE l.run_id = :run_id AND l.closer_name = :closer AND c.group_id IS NULL
      AND NOT EXISTS (
          SELECT s.state_id FROM node_states AS s JOIN token_lineage_frames AS f
            ON s.token_id = f.token_id AND s.run_id = f.run_id
          WHERE s.run_id = :run_id AND s.node_id = :node_id AND f.group_id = l.group_id AND s.completed_at IS NOT NULL
      )
    GROUP BY l.group_id, r.member_count ORDER BY l.group_id
""")
_OLD_CANDIDATES = text("""
    WITH fork_branches(member_key, closer_name) AS (
        VALUES ('branch0', 'merge'), ('branch1', 'merge'), ('branch2', 'merge'), ('branch3', 'merge'),
               ('branch4', 'merge'), ('branch5', 'merge'), ('branch6', 'merge'), ('branch7', 'merge')
    ), ordered_fork_roster AS (
        SELECT closer_name, member_key,
               lead(member_key) OVER (PARTITION BY closer_name ORDER BY member_key) AS next_key,
               row_number() OVER (PARTITION BY closer_name ORDER BY member_key) AS position
        FROM fork_branches
    )
    SELECT c.closer_name, c.group_id
    FROM (SELECT DISTINCT closer_name, group_id FROM group_losses WHERE run_id = :run_id AND closer_name IN ('merge')) AS c
    WHERE NOT EXISTS (
        SELECT s.state_id FROM node_states AS s, group_records AS r
        WHERE s.run_id = :run_id AND s.node_id = CASE c.closer_name WHEN 'merge' THEN :node_id END
          AND s.completed_at IS NOT NULL AND s.status = 'completed'
          AND EXISTS (SELECT 1 FROM token_lineage_frames AS f WHERE f.token_id = s.token_id
                      AND CASE WHEN f.run_id = s.run_id THEN f.group_id END = c.group_id)
          AND r.run_id = :run_id AND r.group_id = c.group_id AND r.kind = 'fork'
          AND NOT EXISTS (SELECT 1 FROM token_lineage_frames AS f
                          WHERE f.run_id = :run_id AND f.group_id = c.group_id AND f.kind = 'expand' LIMIT 1)
          AND NOT (
              EXISTS (
                  SELECT 1 FROM ordered_fork_roster AS k WHERE k.closer_name = c.closer_name AND (
                      k.position = 1 AND (SELECT f.token_id FROM token_lineage_frames AS f
                          WHERE f.run_id = :run_id AND f.group_id = c.group_id AND f.member_key < k.member_key LIMIT 1) IS NOT NULL
                      OR k.next_key IS NOT NULL AND (SELECT f.token_id FROM token_lineage_frames AS f
                          WHERE f.run_id = :run_id AND f.group_id = c.group_id
                            AND f.member_key > k.member_key AND f.member_key < k.next_key LIMIT 1) IS NOT NULL
                      OR k.next_key IS NULL AND (SELECT f.token_id FROM token_lineage_frames AS f
                          WHERE f.run_id = :run_id AND f.group_id = c.group_id AND f.member_key > k.member_key LIMIT 1) IS NOT NULL
                  )
              )
              OR NOT EXISTS (SELECT 1 FROM fork_branches WHERE closer_name = c.closer_name)
                 AND (SELECT f.token_id FROM token_lineage_frames AS f
                      WHERE f.run_id = :run_id AND f.group_id = c.group_id LIMIT 1) IS NOT NULL
          )
          AND NOT EXISTS (
              SELECT 1 FROM group_losses AS l
              WHERE l.run_id = :run_id AND l.group_id = c.group_id AND l.closer_name = c.closer_name
                AND NOT EXISTS (
                    SELECT 1 FROM token_lineage_frames AS f WHERE f.token_id = l.token_id AND f.run_id = l.run_id
                      AND CASE WHEN f.group_id = l.group_id AND f.member_key = l.member_key THEN f.kind END = 'fork'
                )
          )
    ) ORDER BY c.closer_name, c.group_id LIMIT 64
""")


def _seed(db: LandscapeDB, size: int, run: str = RUN_ID, *, background: int = 0, all_released: bool = False) -> None:
    """Nested fork, expansion and eight-way fork. Node and group ids repeat across runs, token ids are global."""
    setup = make_recorder_with_run(db=db, run_id=run)
    register_test_node(setup.factory.data_flow, run, COALESCE_NODE_ID, node_type=NodeType.COALESCE)
    register_test_node(setup.factory.data_flow, run, OPENER_NODE_ID)
    row_id = f"row-{run}"
    setup.factory.data_flow.create_row_with_token(
        setup.source_node_id,
        0,
        {"id": 1},
        row_id=row_id,
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=setup.coordination_token,
    )
    tokens: list[dict[str, object]] = []
    frames: list[dict[str, object]] = []
    states: list[dict[str, object]] = []
    records: list[dict[str, object]] = []
    losses: list[dict[str, object]] = []

    def mint(name: str, *path: tuple[str, str, str]) -> str:
        token = f"{run}-{name}"
        tokens.append({"token_id": token, "run_id": run, "row_id": row_id, "created_at": NOW})
        for depth, (kind, group, member) in enumerate(path):
            frames.append({"token_id": token, "run_id": run, "depth": depth, "kind": kind, "group_id": group, "member_key": member})
        return token

    def state(token: str, node: str, status: NodeStateStatus) -> None:
        states.append(
            {
                "state_id": f"{run}-state-{len(states)}",
                "token_id": token,
                "run_id": run,
                "node_id": node,
                "step_index": 1,
                "claim_first_attempt": 0,
                "status": status.value,
                "input_hash": "0" * 64,
                "started_at": NOW,
                "completed_at": None if status is NodeStateStatus.OPEN else NOW,
            }
        )

    for i in range(size):
        outer, middle, inner = f"outer-{i}", f"expand-{i}", f"inner-{i}"
        prefix = ("fork", outer, "left")
        expansion = ("expand", middle, f"{run}-opener-{i}")
        root = mint(f"root-{i}")
        parent = mint(f"parent-{i}", prefix)
        opener = mint(f"opener-{i}", prefix, expansion)
        for group, kind, owner, width in ((outer, "fork", root, 2), (middle, "expand", parent, 2), (inner, "fork", opener, 8)):
            records.append(
                {"run_id": run, "group_id": group, "kind": kind, "opener_token_id": owner, "member_count": width, "created_at": NOW}
            )
        side = mint(f"side-{i}", ("fork", outer, "right"))
        state(side, OPENER_NODE_ID, NodeStateStatus.COMPLETED)
        lost = mint(f"lost-{i}", prefix, ("expand", middle, f"{run}-lost-{i}"))
        members = [mint(f"{branch}-{i}", prefix, expansion, ("fork", inner, branch)) for branch in _BRANCHES]
        for group, closer, token, member in ((middle, "collect", lost, lost), (inner, "merge", members[0], _BRANCHES[0])):
            losses.append(
                {
                    "loss_id": f"{run}-{group}",
                    "run_id": run,
                    "closer_name": closer,
                    "group_id": group,
                    "member_key": member,
                    "token_id": token,
                    "recorded_at": NOW,
                    "recorded_by": "worker:test",
                    "reason": "quarantined",
                    "adopted_epoch": 1 if i % 2 else None,
                }
            )
        if all_released or i == 0:
            for token in members[1:]:
                state(token, COALESCE_NODE_ID, NodeStateStatus.COMPLETED)
        elif i == 1:
            state(members[1], COALESCE_NODE_ID, NodeStateStatus.FAILED)
        elif i == 2:
            state(members[1], COALESCE_NODE_ID, NodeStateStatus.OPEN)
        elif i == 3:
            state(members[1], OPENER_NODE_ID, NodeStateStatus.COMPLETED)
        # At i == 4 no inner member has any node state.
    for i in range(background):
        state(mint(f"noise-{i}", ("fork", f"noise-{i}", "left")), OPENER_NODE_ID, NodeStateStatus.COMPLETED)
    with db.engine.begin() as conn:
        for table, rows in (
            (tokens_table, tokens),
            (token_lineage_frames_table, frames),
            (node_states_table, states),
            (group_records_table, records),
            (group_losses_table, losses),
        ):
            conn.execute(insert(table), rows)


@pytest.fixture
def history(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'restore.db'}") as db:
        _seed(db, 5)
        _seed(db, 5, _OTHER, all_released=True)
        yield db


def _adoption(reads: BarrierRestoreReadModel, run: str, nodes: frozenset[str], groups: frozenset[str]) -> frozenset[tuple[str, str]]:
    return reads.get_collector_adoption_history(
        run_id=run, node_ids=nodes, collector_names=frozenset(), token_ids=(), group_ids=groups
    ).settled_groups


def _candidates(
    reads: BarrierRestoreReadModel, run: str, node: str, *, branch_closers: Mapping[str, str] = _MERGE_BRANCHES
) -> list[tuple[str, str]]:
    return list(
        reads.group_failure_candidates(
            run_id=run,
            coalesce_closer_nodes=dict.fromkeys(branch_closers.values(), node),
            collector_by_node={},
            empty_collector_by_opener={},
            scope_opener_nodes=(),
            fork_branch_closers=branch_closers,
            enclosing_fork_closers=None,
            check_group_lineage=lambda group: pytest.fail(f"Unexpected delivery check for {group}"),
        )
    )


def test_sweeps_match_original_joins(history: LandscapeDB) -> None:
    reads = RecorderFactory(history).barrier_restore
    mismatches = []
    groups = frozenset({"outer-0", "expand-1", "inner-2", "inner-3", "missing"})
    scopes = ((), (COALESCE_NODE_ID,), (OPENER_NODE_ID,), (COALESCE_NODE_ID, OPENER_NODE_ID), ("absent",))
    with history.connection() as conn:
        for run, scope in product((RUN_ID, _OTHER, "absent"), scopes):
            nodes = frozenset(scope)
            params = {"run_id": run, "nodes": scope, "groups": tuple(groups)}
            for name, query, actual in (
                ("completed", _OLD_COMPLETED, reads.get_completed_group_ids_for_nodes(run, nodes)),
                ("released", _OLD_RELEASED, reads.get_released_group_ids_for_nodes(run, nodes)),
                ("adoption", _OLD_ADOPTION, _adoption(reads, run, nodes, groups)),
            ):
                old = {(row.node_id, row.group_id) for row in conn.execute(query, params)}
                if old != actual:
                    mismatches.append((name, run, scope, old - actual, actual - old))
    if mismatches:
        pytest.fail("\n".join(map(repr, mismatches)))


def test_group_probes_match_original_joins(history: LandscapeDB) -> None:
    reads = RecorderFactory(history).barrier_restore
    mismatches: list[tuple[object, ...]] = []
    groups = [f"{kind}-{i}" for kind, i in product(("outer", "expand", "inner"), range(5))]
    with history.connection() as conn:
        for run, group in product((RUN_ID, _OTHER, "absent"), [*groups, "missing"]):
            old_nodes = frozenset(conn.execute(_OLD_NODES, {"run_id": run, "group_id": group}).scalars())
            actual_nodes = reads.resolve_group_collector_node(run_id=run, group_id=group)
            if old_nodes != actual_nodes:
                mismatches.append(("nodes", run, group, old_nodes, actual_nodes))
            for node in (COALESCE_NODE_ID, OPENER_NODE_ID, "missing"):
                params = {"run_id": run, "node_id": node, "group_id": group}
                for name, old, actual in (
                    ("members", frozenset(conn.execute(_OLD_MEMBERS, params).scalars()), reads.get_settled_member_token_ids(**params)),
                    (
                        "completed",
                        conn.execute(_OLD_HAS_COMPLETED, params).first() is not None,
                        reads.has_completed_group_for_node(**params),
                    ),
                    ("released", conn.execute(_OLD_HAS_RELEASED, params).first() is not None, reads.has_released_group_for_node(**params)),
                ):
                    if old != actual:
                        mismatches.append((name, run, group, node, old, actual))
    if mismatches:
        pytest.fail("\n".join(map(repr, mismatches)))


def test_verdict_and_candidate_probes_match_original_joins(history: LandscapeDB) -> None:
    reads = RecorderFactory(history).barrier_restore
    mismatches: list[tuple[object, ...]] = []
    with history.connection() as conn:
        for run, node in product((RUN_ID, _OTHER), (COALESCE_NODE_ID, OPENER_NODE_ID, "missing")):
            params = {"run_id": run, "node_id": node, "closer": "collect"}
            old = [(row[0], row[3] > 0) for row in conn.execute(_OLD_AWAITING, params)]
            awaiting = reads.collector_groups_awaiting_verdict(run_id=run, closers=(("collect", node, "require_all"),))
            actual = [(item.group_id, item.has_adopted_loss) for item in awaiting]
            if old != actual:
                mismatches.append(("verdict", run, node, old, actual))
            candidates = [(row.closer_name, row.group_id) for row in conn.execute(_OLD_CANDIDATES, params)]
            result = _candidates(reads, run, node)
            if candidates != result:
                mismatches.append(("candidates", run, node, candidates, result))
    if mismatches:
        pytest.fail("\n".join(map(repr, mismatches)))


type _Query = tuple[str, tuple[object, ...] | dict[str, object]]


def _queries(db: LandscapeDB, *, include_multi_node: bool = False) -> dict[str, _Query]:
    reads = RecorderFactory(db).barrier_restore
    nodes = frozenset({COALESCE_NODE_ID})
    point = {"run_id": RUN_ID, "group_id": "inner-2", "node_id": COALESCE_NODE_ID}
    calls: dict[str, Callable[[], object]] = {
        "completed": lambda: reads.get_completed_group_ids_for_nodes(RUN_ID, nodes),
        "released": lambda: reads.get_released_group_ids_for_nodes(RUN_ID, nodes),
        "adoption": lambda: _adoption(reads, RUN_ID, nodes, frozenset({"inner-0", "outer-1"})),
        "nodes": lambda: reads.resolve_group_collector_node(run_id=RUN_ID, group_id="inner-2"),
        "members": lambda: reads.get_settled_member_token_ids(**point),
        "has_completed": lambda: reads.has_completed_group_for_node(**point),
        "has_released": lambda: reads.has_released_group_for_node(**point),
        "verdict": lambda: reads.collector_groups_awaiting_verdict(run_id=RUN_ID, closers=(("collect", COALESCE_NODE_ID, "require_all"),)),
        "candidates": lambda: _candidates(reads, RUN_ID, COALESCE_NODE_ID),
    }
    if include_multi_node:
        both = frozenset({COALESCE_NODE_ID, OPENER_NODE_ID})
        calls["completed_both"] = lambda: reads.get_completed_group_ids_for_nodes(RUN_ID, both)
        calls["released_both"] = lambda: reads.get_released_group_ids_for_nodes(RUN_ID, both)
    captured: list[_Query] = []

    def capture(
        _conn: object, _cursor: object, sql: str, parameters: tuple[object, ...] | dict[str, object], context: ExecutionContext, _many: bool
    ) -> None:
        if context.compiled is not None:
            tables = {part.table for part in iterate(context.compiled.statement) if isinstance(part, Column)}
            if {node_states_table, token_lineage_frames_table} <= tables:
                captured.append((sql, parameters))

    queries: dict[str, _Query] = {}
    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        for name, call in calls.items():
            captured.clear()
            call()
            (queries[name],) = captured
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    return queries


def _steps(conn: sqlite3.Connection, query: _Query) -> int:
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    sql, params = query
    conn.execute(sql, params).fetchall()
    conn.set_progress_handler(tick, 1)
    try:
        conn.execute(sql, params).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
    return steps


@pytest.mark.parametrize(
    "index_order",
    [
        pytest.param(("ix_node_states_run", "ix_node_states_token"), id="fresh"),
        pytest.param(("ix_node_states_token", "ix_node_states_run"), id="adverse"),
    ],
)
def test_restore_frame_steps_per_group(
    tmp_path: Path, record_property: Callable[[str, object], None], index_order: tuple[str, str]
) -> None:
    small, large = 50, 500
    samples: dict[int, dict[str, int]] = {}
    for size in (small, large):
        path = tmp_path / f"restore-{size}.db"
        with LandscapeDB.from_url(f"sqlite:///{path}") as db:
            _seed(db, size, all_released=True)
            queries = _queries(db, include_multi_node=True)
        with closing(sqlite3.connect(path)) as conn:
            # create_all iterates a set, so force the last index in both cases.
            last = index_order[-1]
            (ddl,) = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (last,)).fetchone()
            conn.execute(f"DROP INDEX {last}")
            conn.execute(ddl)
            indexes = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'node_states' AND name IN (?, ?) ORDER BY rowid",
                index_order,
            )
            assert tuple(name for (name,) in indexes) == index_order
            samples[size] = {name: _steps(conn, query) for name, query in queries.items()}

    # A point probe repeats once per group. Sweeps read all groups in one call.
    points = {"nodes", "members", "has_completed", "has_released", "adoption"}
    ratios = {name: samples[large][name] / steps * (1 if name in points else small / large) for name, steps in samples[small].items()}
    record_property("restore_steps", json.dumps({"samples": samples, "ratios": ratios}))
    over = {name: ratio for name, ratio in ratios.items() if ratio > _MAX_STEPS_PER_GROUP_RATIO}
    assert not over, f"restore reads grow faster than the groups: {over=} {samples=}"


def _fetched_per_page(groups: list[str], owing: set[str], page: int) -> list[int]:
    """The rows of each page: the groups that owe a loss, and the last group of a full page."""
    pages = [groups[start : start + page] for start in range(0, len(groups) + 1, page)]
    return [len([group for number, group in enumerate(tested, 1) if group in owing or number == page]) for tested in pages]


@contextmanager
def _count_fetched(patch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    fetched: list[int] = []
    fetch = DatabaseOps.execute_fetchall

    def counting_fetch(self: DatabaseOps, query: Executable) -> list[Row[Any]]:
        rows = fetch(self, query)
        fetched.append(len(rows))
        return rows

    with patch.context() as counted:
        counted.setattr(DatabaseOps, "execute_fetchall", counting_fetch)
        yield fetched


def _fail_at_the_closer(conn: Connection, indexes: Iterable[int]) -> None:
    conn.execute(
        update(node_states_table)
        .where(node_states_table.c.node_id == COALESCE_NODE_ID, node_states_table.c.token_id == bindparam("token"))
        .values(status=NodeStateStatus.FAILED.value),
        [{"token": f"{RUN_ID}-{branch}-{index}"} for index in indexes for branch in _BRANCHES[1:]],
    )


_PAGE = 4
_REAL_PAGE = restore_read_model._FAILURE_CANDIDATE_PAGE_SIZE
# The groups of each closer in id order: "." is settled, and "x" owes its enclosing group a loss.
_LAYOUTS: Mapping[str, tuple[int, Mapping[str, str]]] = {
    "full-page-with-none-then-one": (_PAGE, {"merge": "....x"}),
    "last-of-a-full-page": (_PAGE, {"merge": "...x.."}),
    "exactly-one-full-page": (_PAGE, {"merge": ".x.."}),
    "exactly-one-full-page-with-none": (_PAGE, {"merge": "...."}),
    "two-closers": (_PAGE, {"merge": "....x", "union": "...x."}),
    "real-page-size": (_REAL_PAGE, {"merge": "." * _REAL_PAGE + "x"}),
}


def _check_failure_pages(db: LandscapeDB, patch: pytest.MonkeyPatch, layout: str) -> None:
    """Every page returns the groups that owe a loss, and one row more if it is full and its last group owes nothing."""
    page, closers = _LAYOUTS[layout]
    patch.setattr(restore_read_model, "_FAILURE_CANDIDATE_PAGE_SIZE", page)
    size = sum(len(groups) for groups in closers.values())
    _seed(db, size, all_released=True)
    order = sorted(range(size), key=str)
    branch_closers = dict(_MERGE_BRANCHES)
    expected: list[tuple[str, str]] = []
    fetched_per_page: list[int] = []
    with db.engine.begin() as conn:
        for closer, marks in sorted(closers.items()):
            indexes, order = order[: len(marks)], order[len(marks) :]
            if closer != "merge":
                branch_closers.update({f"{closer}-{branch}": closer for branch in _BRANCHES})
                for table in (token_lineage_frames_table, group_losses_table):
                    conn.execute(
                        update(table)
                        .where(table.c.group_id.in_([f"inner-{index}" for index in indexes]))
                        .values(member_key=closer + "-" + table.c.member_key)
                    )
                losses = group_losses_table.c
                conn.execute(update(group_losses_table).where(losses.member_key.startswith(f"{closer}-")).values(closer_name=closer))
            owing = [index for index, mark in zip(indexes, marks, strict=True) if mark == "x"]
            if owing:
                _fail_at_the_closer(conn, owing)
            names = {f"inner-{index}" for index in owing}
            expected.extend((closer, name) for name in sorted(names))
            fetched_per_page.extend(_fetched_per_page([f"inner-{index}" for index in indexes], names, page))
    with _count_fetched(patch) as fetched:
        walked = _candidates(RecorderFactory(db).barrier_restore, RUN_ID, COALESCE_NODE_ID, branch_closers=branch_closers)
    assert walked == expected
    assert fetched == fetched_per_page


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_failure_pages_return_only_the_groups_that_owe_a_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'pages.db'}") as db:
        _check_failure_pages(db, monkeypatch, layout)


@pytest.mark.testcontainer
@pytest.mark.parametrize("layout", _LAYOUTS)
def test_postgres_failure_pages_return_only_the_groups_that_owe_a_loss(monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        _check_failure_pages(db, monkeypatch, layout)


@pytest.mark.parametrize("page_size", (16, restore_read_model._FAILURE_CANDIDATE_PAGE_SIZE))
def test_surviving_failures_do_not_rescan_settled_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_size: int) -> None:
    """The candidate walk reads bounded pages and stays linear when many failed groups survive the prune.

    A failed group inside a collector region is a candidate on every resume.
    Here half of the groups released and half failed at the closer.
    """
    small, large = 100, 800
    steps_per_group: dict[int, float] = {}
    monkeypatch.setattr(restore_read_model, "_FAILURE_CANDIDATE_PAGE_SIZE", page_size)
    for size in (small, large):
        steps = 0

        def tick() -> int:
            nonlocal steps
            steps += 1
            return 0

        def count_steps(conn: Connection, *_args: object) -> None:
            driver = conn.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            driver.set_progress_handler(tick, 1)

        with LandscapeDB.from_url(f"sqlite:///{tmp_path / f'surviving-{size}.db'}") as db:
            _seed(db, size, all_released=True)
            failed = [f"inner-{index}" for index in range(1, size, 2)]
            with db.engine.begin() as conn:
                _fail_at_the_closer(conn, range(1, size, 2))
            reads = RecorderFactory(db).barrier_restore
            event.listen(db.engine, "before_cursor_execute", count_steps)
            try:
                with _count_fetched(monkeypatch) as fetched:
                    walked = _candidates(reads, RUN_ID, COALESCE_NODE_ID)
            finally:
                event.remove(db.engine, "before_cursor_execute", count_steps)
        assert fetched == _fetched_per_page(sorted(f"inner-{index}" for index in range(size)), set(failed), page_size)
        assert walked == [("merge", group) for group in sorted(failed)]
        steps_per_group[size] = steps / size

    assert steps_per_group[small] > 0
    assert steps_per_group[large] <= _MAX_STEPS_PER_GROUP_RATIO * steps_per_group[small], steps_per_group


@pytest.mark.testcontainer
def test_postgres_restore_frame_plans(record_property: Callable[[str, object], None]) -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB.from_url(url) as db:
        # Give the planner a selective closer node among ordinary transform states.
        _seed(db, 5, background=5000)
        with db.engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE node_states, token_lineage_frames, group_losses, group_records")
        queries = _queries(db)
        with db.connection() as conn:
            plans = {
                name: conn.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {sql}", params).scalar_one()[0]["Plan"]
                for name, (sql, params) in queries.items()
            }
    record_property("postgres_plans", json.dumps(plans, sort_keys=True))
    for name, plan in plans.items():
        # The verdict and candidate readers have independent subplans under
        # a ledger read. Check their access paths too.
        pending = [plan]
        seen = set()
        while pending:
            step = pending.pop()
            pending.extend(step.get("Plans", ()))
            assert step.get("Index Name") != "ix_node_states_run", (name, plan)
            relation = step.get("Relation Name")
            if relation in {"node_states", "token_lineage_frames"}:
                seen.add(relation)
                assert step["Node Type"] != "Seq Scan", (name, plan)
        assert seen == {"node_states", "token_lineage_frames"}, (name, plan)
