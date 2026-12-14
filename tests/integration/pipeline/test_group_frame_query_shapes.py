"""Equivalence and planner checks for the journal probes used during recovery."""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import product
from pathlib import Path

import pytest
from sqlalchemy import event, insert, text

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame, lineage_path_to_json
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.checkpoint.recovery import _group_member_is_settled_or_live
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler.group_losses import GroupLoss, GroupLossRepository
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.schema import token_work_items_table
from tests.fixtures.group_lineage import (
    COALESCE_NODE_ID,
    FORK_GROUP,
    NOW,
    OPENER_NODE_ID,
    RUN_ID,
    payload_json,
    seed_fork_member,
    seed_run,
    terminalize,
)
from tests.helpers.postgres_target import postgres_test_target

_OLD_ARRIVAL = text("""
    SELECT w.work_item_id
    FROM token_work_items AS w JOIN token_lineage_frames AS f
      ON w.run_id = f.run_id AND w.token_id = f.token_id
    WHERE w.run_id = :run_id AND f.group_id = :group_id AND f.member_key = :member_key
      AND w.barrier_blocked_at IS NOT NULL
      AND (w.coalesce_name = :closer OR w.row_union_name = :closer OR w.collector_name = :closer
           OR w.barrier_key = :closer OR w.barrier_key = :collector_key)
    LIMIT 1
""")
_OLD_PENDING_SIBLING = text("""
    SELECT EXISTS (
        SELECT 1 FROM token_work_items AS w JOIN token_lineage_frames AS f
          ON w.run_id = f.run_id AND w.token_id = f.token_id
        WHERE w.run_id = :run_id AND f.group_id = :group_id AND f.member_key != :member_key
          AND (((w.node_id = :node_id OR w.coalesce_node_id = :node_id)
                AND w.status IN ('ready', 'leased') AND w.pending_sink_name IS NULL)
               OR (w.barrier_key = :closer AND w.status = 'blocked' AND w.barrier_adopted_epoch IS NULL))
    )
""")
_CLOSER = "merger"
_OTHER_CLOSER = "other"
_ARRIVAL_CASES: dict[str, dict[str, object]] = {
    "coalesce": {"coalesce_name": _CLOSER},
    "row-union": {"row_union_name": _CLOSER},
    "collector-name": {"collector_name": _CLOSER, "barrier_key": "different-address"},
    "barrier-key": {"barrier_key": _CLOSER},
    "collector-key": {"barrier_key": collector_barrier_key(_CLOSER, FORK_GROUP)},
    "wrong-closer": {"barrier_key": _OTHER_CLOSER},
    "address-only": {"coalesce_name": _CLOSER, "status": TokenWorkStatus.READY, "barrier_blocked_at": None},
}


def _seed_history(db: LandscapeDB) -> dict[str, tuple[str, ...]]:
    seed_run(db)

    def seed_member(group: str, member: str, work: dict[str, object] | None) -> None:
        token = f"{group}-{member}"
        seed_fork_member(db, token_id=token, member_key=member, group_id=group)
        # Every carrier must reach the arrival limb of the recovery check.
        terminalize(db, token)
        if work is None:
            return
        values = {
            "run_id": RUN_ID,
            "token_id": token,
            "row_id": "row-1",
            "work_item_id": token,
            "node_id": OPENER_NODE_ID,
            "step_index": 1,
            "ingest_sequence": 0,
            "attempt": 0,
            "lineage_path_json": lineage_path_to_json((LineageFrame(FrameKind.FORK, group, member),)),
            "row_payload_json": payload_json(),
            "available_at": NOW,
            "created_at": NOW,
            "updated_at": NOW,
        }
        with db.engine.begin() as conn:
            conn.execute(insert(token_work_items_table).values(values | work))

    for member, stamp in _ARRIVAL_CASES.items():
        seed_member(FORK_GROUP, member, {"status": TokenWorkStatus.BLOCKED, "barrier_blocked_at": NOW} | stamp)
    seed_member(FORK_GROUP, "no-work", None)
    # A matching hold in a different group must not vouch for an unheld member.
    seed_member("other-fork", "address-only", {"status": TokenWorkStatus.BLOCKED, "barrier_blocked_at": NOW, "barrier_key": _CLOSER})
    groups = {FORK_GROUP: (*_ARRIVAL_CASES, "no-work"), "other-fork": ("address-only",)}

    for status, cursor, pending_sink in product(
        (TokenWorkStatus.READY, TokenWorkStatus.LEASED), ("node_id", "coalesce_node_id"), (False, True)
    ):
        group = f"{status}-{cursor}-{pending_sink}"
        seed_member(group, "lost", None)
        seed_member(
            group,
            "sibling",
            {
                "status": status,
                cursor: COALESCE_NODE_ID,
                "pending_sink_name": "some-sink" if pending_sink else None,
                "lease_owner": "worker:test" if status is TokenWorkStatus.LEASED else None,
                "lease_expires_at": NOW if status is TokenWorkStatus.LEASED else None,
            },
        )
        groups[group] = ("lost", "sibling")

    for closer, adopted_epoch in product((_CLOSER, _OTHER_CLOSER), (None, 1)):
        group = f"blocked-{closer}-{adopted_epoch}"
        seed_member(group, "lost", None)
        seed_member(
            group,
            "sibling",
            {"status": TokenWorkStatus.BLOCKED, "barrier_key": closer, "barrier_blocked_at": NOW, "barrier_adopted_epoch": adopted_epoch},
        )
        groups[group] = ("lost", "sibling")

    # A settled sibling still addressed to the closer node, and a ready sibling
    # carrying the closer's barrier key, are not pending at that closer.
    status_guards: dict[str, dict[str, object]] = {
        "terminal-at-closer-node": {"status": TokenWorkStatus.TERMINAL, "coalesce_node_id": COALESCE_NODE_ID},
        "ready-with-closer-key": {"status": TokenWorkStatus.READY, "barrier_key": _CLOSER},
    }
    for group, work in status_guards.items():
        seed_member(group, "lost", None)
        seed_member(group, "sibling", work)
        groups[group] = ("lost", "sibling")
    return groups


def _loss(group: str, member: str, closer: str) -> GroupLoss:
    return GroupLoss(f"loss-{member}", RUN_ID, closer, group, member, f"{group}-{member}", "quarantined", "worker:test", NOW, None)


@pytest.fixture
def seeded_sqlite(tmp_path: Path) -> Iterator[tuple[LandscapeDB, dict[str, tuple[str, ...]]]]:
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        yield db, _seed_history(db)
    finally:
        db.close()


def test_member_arrival_matches_the_old_join(seeded_sqlite: tuple[LandscapeDB, dict[str, tuple[str, ...]]]) -> None:
    db, groups = seeded_sqlite
    # Every case is checked before failing, so a failure names each case that changed.
    mismatches: list[tuple[str, str, str, bool, bool]] = []
    with db.connection() as conn:
        for group, members in groups.items():
            for member, closer in product(members, (_CLOSER, _OTHER_CLOSER)):
                old = (
                    conn.execute(
                        _OLD_ARRIVAL,
                        {
                            "run_id": RUN_ID,
                            "group_id": group,
                            "member_key": member,
                            "closer": closer,
                            "collector_key": collector_barrier_key(closer, group),
                        },
                    ).first()
                    is not None
                )
                new = _group_member_is_settled_or_live(conn, run_id=RUN_ID, group_id=group, member_key=member, closer_name=closer)
                designed = old
                if group == FORK_GROUP:
                    matching = (
                        {"wrong-closer"}
                        if closer == _OTHER_CLOSER
                        else {"coalesce", "row-union", "collector-name", "barrier-key", "collector-key"}
                    )
                    designed = member in matching
                if new != old or new != designed:
                    mismatches.append((group, member, closer, old, new))
    if mismatches:
        pytest.fail("\n".join(repr(case) for case in mismatches))


def test_pending_coalesce_sibling_matches_the_old_join(seeded_sqlite: tuple[LandscapeDB, dict[str, tuple[str, ...]]]) -> None:
    db, groups = seeded_sqlite
    repository = GroupLossRepository(db.engine)
    # Every case is checked before failing, so a failure names each case that changed.
    mismatches: list[tuple[str, str, str, str, bool, bool]] = []
    for group, members in groups.items():
        for member, closer, node in product(members, (_CLOSER, _OTHER_CLOSER), (COALESCE_NODE_ID, "different-node")):
            with db.connection() as conn:
                old = bool(
                    conn.execute(
                        _OLD_PENDING_SIBLING, {"run_id": RUN_ID, "group_id": group, "member_key": member, "closer": closer, "node_id": node}
                    ).scalar_one()
                )
            new = repository.has_pending_coalesce_sibling(_loss(group, member, closer), node_id=node)
            designed = old
            if member == "lost":
                if group.startswith("blocked-"):
                    designed = group == f"blocked-{closer}-None"
                else:
                    designed = node == COALESCE_NODE_ID and group.endswith("-False")
            if new != old or new != designed:
                mismatches.append((group, member, closer, node, old, new))
    if mismatches:
        pytest.fail("\n".join(repr(case) for case in mismatches))


type _CapturedQuery = tuple[str, tuple[object, ...] | dict[str, object]]


def _capture_probe_queries(db: LandscapeDB) -> dict[str, _CapturedQuery]:
    statements: list[_CapturedQuery] = []

    def capture(
        _conn: object, _cursor: object, sql: str, parameters: tuple[object, ...] | dict[str, object], _context: object, _many: bool
    ) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "token_work_items" in sql and "token_lineage_frames" in sql:
            statements.append((sql, parameters))

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        with db.connection() as conn:
            _group_member_is_settled_or_live(conn, run_id=RUN_ID, closer_name=_CLOSER, group_id=FORK_GROUP, member_key="collector-key")
        (arrival,) = statements
        statements.clear()
        GroupLossRepository(db.engine).has_pending_coalesce_sibling(_loss("ready-node_id-False", "lost", _CLOSER), node_id=COALESCE_NODE_ID)
        (sibling,) = statements
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    return {"member_arrival": arrival, "pending_coalesce_sibling": sibling}


def test_pending_coalesce_sibling_starts_from_group_frames(seeded_sqlite: tuple[LandscapeDB, dict[str, tuple[str, ...]]]) -> None:
    db, _ = seeded_sqlite
    sql, parameters = _capture_probe_queries(db)["pending_coalesce_sibling"]
    with db.connection() as conn:
        plan = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", parameters)]
    drive = next(step for step in plan if step.startswith(("SEARCH token_", "SCAN token_")))
    assert drive.startswith("SEARCH token_lineage_frames "), plan


@pytest.mark.testcontainer
def test_postgres_group_frame_query_plans() -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            _seed_history(db)
            queries = _capture_probe_queries(db)
            with db.connection() as conn:
                plans = {
                    name: conn.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {sql}", parameters).scalar_one()[0]["Plan"]
                    for name, (sql, parameters) in queries.items()
                }
        finally:
            db.close()

    output = Path.home() / ".pt" / "s821" / "D" / "d20" / "eqp" / "pg"
    output.mkdir(parents=True, exist_ok=True)
    (output / "group-frame-query-plans.json").write_text(json.dumps(plans, indent=2) + "\n", encoding="utf-8")
    for name, root in plans.items():
        drive = root
        while "Relation Name" not in drive and drive.get("Plans"):
            drive = drive["Plans"][0]
        assert (drive.get("Node Type"), drive.get("Relation Name")) != ("Seq Scan", "token_work_items"), (name, root)
