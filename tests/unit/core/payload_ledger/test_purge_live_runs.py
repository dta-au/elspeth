"""Purge leaves content that a live run stored before any record named it, whatever other holders do with it since."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import closure
from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on
from tests.unit.core.payload_ledger import test_runtime as runtime_cases
from tests.unit.core.payload_ledger.test_closure import _drive, _start
from tests.unit.core.payload_ledger.test_executor import _connected, _execute, _file
from tests.unit.core.payload_ledger.test_inline import _another_process, _attempts, _digest_rows, _holders, _leader, _publish
from tests.unit.core.payload_ledger.test_leftovers import _heartbeat
from tests.unit.core.payload_ledger.test_runtime import staged

ledger_db = runtime_cases.ledger_db

_DATA = b"stored by a live run and by a start that was given up"


def _given_up(db: LandscapeDB, tmp_path: Path, data: bytes = _DATA, *, run_id: str = "given-up") -> None:
    """Another process starts a run, stores ``data`` before its run exists, and gives up."""
    with _another_process(db) as other:
        context = staged(other, tmp_path, run_id=run_id)
        context.store.store(data)
        context.retire_staging()


def _untouched(db: LandscapeDB) -> bool:
    with db.read_only_connection() as conn:
        return all(conn.execute(select(table)).first() is None for table in (work, members, quarantine))


@contextmanager
def _no_margin() -> Iterator[None]:
    """Compare a retirement with the start of a run as they are, without the allowance for the clocks."""
    with patch.object(closure, "CLOCK_MARGIN_SECONDS", 0):
        yield


def _removals(db: LandscapeDB, binding: PayloadBinding) -> int:
    progress = _execute(db, binding)
    assert not progress.unresolved and not progress.more
    return progress.physical_removals


def test_content_that_a_live_run_stored_first_stays_for_it(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, token = _leader(ledger_db, tmp_path)
    before = _attempts(ledger_db)
    ref = store.store(_DATA)
    # New content: nothing names it yet, so the other holder is the only one on record.
    assert _attempts(ledger_db) == before
    _given_up(ledger_db, tmp_path)
    assert _holders(ledger_db, ref) == set()
    for _ in range(2):
        assert _removals(ledger_db, store.binding) == 0
    # Skipped, not begun and given back.
    assert _untouched(ledger_db) and _file(store.binding, ref).read_bytes() == _DATA
    _publish(store, token, ref)
    assert store.retrieve(ref) == _DATA


@pytest.mark.parametrize("ended", [False, True])
def test_content_that_a_run_left_unrecorded_is_purged_once_the_run_has_ended(ledger_db: LandscapeDB, tmp_path: Path, ended: bool) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = store.store(_DATA)
    _given_up(ledger_db, tmp_path)
    if ended:
        _heartbeat(ledger_db, store.run_id, seconds=-7200)
    assert _removals(ledger_db, store.binding) == int(ended)
    assert _file(store.binding, ref).exists() is not ended
    assert _digest_rows(ledger_db, [ref])[ref][0] == ("DELETED" if ended else "ACTIVE")


def test_a_retirement_that_waits_does_not_keep_a_later_one_from_its_turn(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, _ = _connected(ledger_db, tmp_path)
    store, token = _leader(ledger_db, tmp_path, run_id="live")
    ref = store.store(_DATA)
    _given_up(ledger_db, tmp_path)
    assert store.binding == binding
    # The completed run is retired by this purge, so its content comes after the one that waits.
    assert _removals(ledger_db, binding) == len(keys)
    with ledger_db.read_only_connection() as conn:
        order = conn.scalars(select(retirements.c.sha256).order_by(retirements.c.retired_at, retirements.c.retirement_id)).all()
    assert order[0] == ref and set(order[1:]) == set(keys)
    assert not any(_file(binding, key).exists() for key in keys)
    _publish(store, token, ref)
    assert store.retrieve(ref) == _DATA


@pytest.mark.parametrize("stored", ["before the purge", "after the purge"])
def test_a_run_that_starts_after_the_retirement_does_not_keep_the_purge_waiting(
    ledger_db: LandscapeDB, tmp_path: Path, stored: str
) -> None:
    """Such a run finds the digest's row when it stores the content, and records its claim at once."""
    _given_up(ledger_db, tmp_path)
    store, token = _leader(ledger_db, tmp_path)
    if stored == "before the purge":
        ref = store.store(_DATA)
        assert _holders(ledger_db, ref) == {store.run_id}
        with _no_margin():
            assert _removals(ledger_db, store.binding) == 0
        assert _digest_rows(ledger_db, [ref])[ref][:2] == ("ACTIVE", 1)
    else:
        # Within the allowance for the clocks the run could be the earlier one.
        assert _removals(ledger_db, store.binding) == 0
        with _no_margin():
            assert _removals(ledger_db, store.binding) == 1
        ref = store.store(_DATA)
        assert _digest_rows(ledger_db, [ref])[ref][:2] == ("ACTIVE", 2)
    _publish(store, token, ref)
    assert store.retrieve(ref) == _DATA


def test_a_closure_that_was_begun_earlier_is_given_back_before_anything_is_frozen(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, token = _leader(ledger_db, tmp_path)
    ref = store.store(_DATA)
    _given_up(ledger_db, tmp_path)
    with ledger_db.write_connection() as conn:
        (candidate,) = retirement_page_on(conn, store.binding, cutoff=read_landscape_decision_time(conn))
        retire_on(conn, store.binding, candidate, retirement_id="due", actor_id="planner")
    # The page that names the content does not see the live run.
    with patch.object(closure, "oldest_live_start_on", return_value=None):
        plan = _start(ledger_db, store.binding, ref)
    plan = _drive(ledger_db, store.binding, plan)
    assert plan.state == "WITHDRAWN" and plan.verified_count == 0
    with ledger_db.write_connection() as conn:
        assert conn.execute(select(quarantine)).first() is None
        assert closure.due_page_on(conn, store.binding, cutoff=read_landscape_decision_time(conn)) == ()
    _publish(store, token, ref)
    assert store.retrieve(ref) == _DATA
