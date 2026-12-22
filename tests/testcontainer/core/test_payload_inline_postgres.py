"""Inline payload registration on PostgreSQL, and the measured order of its row locks."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep

import pytest
from sqlalchemy import Connection, Select, select, text
from sqlalchemy.exc import OperationalError
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_inline import InlineCases
from tests.unit.core.payload_ledger.test_member import _claimed_item, _writers

from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.schema import (
    payload_holders_table,
    payload_namespaces_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger import inline
from elspeth.core.payload_ledger.member import for_claim
from elspeth.core.payload_ledger.store import LedgerStore

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresInline(InlineCases):
    """PostgreSQL."""


def _inline_locks(conn: Connection, store: LedgerStore) -> None:
    kind = inline._kind(store.authority)
    values = inline._values(store.binding, store.authority)
    assert conn.execute(inline._LOCKS[kind], values).scalar_one() == store.authority.holder.generation
    assert len(conn.execute(inline._NAMESPACES[kind], values).all()) == 1


def _two_phase_locks(conn: Connection, store: LedgerStore) -> None:
    # The two-phase check takes its locks and, with nothing wrong, ends in this one refusal.
    with pytest.raises(PayloadAuthorityError, match="no longer current"):
        inline._refuse_on(conn, store)


def _lock_order(db: LandscapeDB, take: Callable[[Connection], None], rows: dict[str, Select[tuple[object]]]) -> list[str]:
    """Measure the order in which ``take`` locks ``rows``.

    For each row in turn: another session holds it, ``take`` runs until it waits
    for that row, and a third session tries every other row. The rows it cannot
    have are the ones ``take`` locked before the row it is waiting for.
    """
    earlier: dict[str, set[str]] = {}
    for name, target in rows.items():
        with (
            db.engine.connect() as holder,
            db.engine.connect() as waiter,
            db.engine.connect() as prober,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            assert len(holder.execute(target.with_for_update()).all()) == 1
            # The checks under measurement accept only a transaction opened for writing.
            waiter.execution_options(**{WRITE_INTENT_OPTION: True})
            pid = waiter.scalar(text("SELECT pg_backend_pid()"))
            taking = pool.submit(take, waiter)
            waiting = text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted")
            deadline = monotonic() + 15
            while prober.scalar(waiting, {"pid": pid}) == 0:
                assert not taking.done(), f"the statement never waited for {name}: {taking.exception()!r}"
                assert monotonic() < deadline
                sleep(0.02)
            prober.rollback()
            held = set()
            for other, probe in rows.items():
                if other != name:
                    try:
                        assert len(prober.execute(probe.with_for_update(nowait=True)).all()) == 1
                    except OperationalError:
                        held.add(other)
                    prober.rollback()
            earlier[name] = held
            holder.rollback()
            taking.result(timeout=15)
            waiter.rollback()
    order = sorted(rows, key=lambda name: len(earlier[name]))
    # A total order: each row is taken after exactly the rows before it, and before every row after it.
    assert [earlier[name] for name in order] == [set(order[:index]) for index in range(len(order))], earlier
    return order


@pytest.mark.parametrize("kind", ["leader", "member", "item"])
def test_inline_proof_locks_rows_in_the_two_phase_order(ledger_db: LandscapeDB, tmp_path: Path, kind: str) -> None:
    leader, writer, member = _writers(ledger_db, tmp_path)
    token = leader.authority.token
    assert token is not None
    run_id = token.run_id
    h, w = payload_holders_table.c, run_workers_table.c
    rows: dict[str, Select[tuple[object]]] = {
        "seat": select(run_coordination_table.c.run_id).where(run_coordination_table.c.run_id == run_id),
        "run": select(runs_table.c.run_id).where(runs_table.c.run_id == run_id),
        "holder": select(h.holder_id).where(h.holder_id == run_id, h.namespace == leader.binding.namespace),
        "namespace": select(payload_namespaces_table.c.namespace).where(payload_namespaces_table.c.namespace == leader.binding.namespace),
    }
    if kind == "leader":
        store = leader._ledger
        rows["worker"] = select(w.worker_id).where(w.worker_id == token.worker_id)
        expected = ["seat", "worker", "run", "holder", "namespace"]
    else:
        store = writer._ledger
        rows["worker"] = select(w.worker_id).where(w.worker_id == member.worker_id)
        expected = ["worker", "holder", "namespace"]
        if kind == "item":
            item = _claimed_item(ledger_db, member)
            store = for_claim(writer, member_token=member, work_item=item)._ledger
            i = token_work_items_table.c
            rows["item"] = select(i.work_item_id).where(i.work_item_id == item.work_item_id)
            expected = ["worker", "item", "holder", "namespace"]
    assert inline._kind(store.authority) == kind
    locked = {name: rows[name] for name in expected}

    two_phase = _lock_order(ledger_db, lambda conn: _two_phase_locks(conn, store), locked)
    measured = _lock_order(ledger_db, lambda conn: _inline_locks(conn, store), locked)
    assert measured == two_phase == expected
    # Rows the scope reads but does not lock stay free while its locks are held.
    with ledger_db.engine.connect() as taker, ledger_db.engine.connect() as prober:
        taker.execution_options(**{WRITE_INTENT_OPTION: True})
        _inline_locks(taker, store)
        for name in set(rows) - set(expected):
            assert len(prober.execute(rows[name].with_for_update(nowait=True)).all()) == 1
            prober.rollback()
