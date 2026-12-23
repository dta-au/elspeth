"""A replay stores its rows before it locks the namespace, and on PostgreSQL nobody waits in a circle for it."""

import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from threading import Event
from types import ModuleType
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg.errors
import pytest
from sqlalchemy import Connection, create_engine, event, func, make_url, select, text
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import OperationalError
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_adoption_time import (
    _begin,
    _clean_one,
    _Clock,
    _completed,
    _open_pins,
    _wait_until_blocked,
    moved_clock,
)
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_executor import _approval, _cutoff, _policy
from tests.unit.core.payload_ledger.test_inline import _another_process
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadBinding, PayloadPinError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.payload_ledger import admission, executor, inheritance, pins, retirement
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.publication import prepare_staging, store_staged_rows_on
from elspeth.core.payload_ledger.retirement import PayloadRetirementError
from elspeth.core.payload_ledger.runtime import RunPayloadContext, _header_receipt

pytestmark = pytest.mark.testcontainer

# Where each step of a replay has stored its rows and asks for the namespace next.
_NAMESPACE_LOCKS: dict[str, tuple[ModuleType, str, str]] = {
    "pin": (inheritance, "renew_staging_on", "prepare_source_pin"),
    "header": (admission, "recheck_payload_binding", "admit_run_on"),
    "release": (pins, "recheck_payload_binding", "_release"),
}

# The rows of each step. Their number follows the size of the source run.
_ROWS: dict[str, tuple[str, ...]] = {
    "pin": ("INSERT INTO payload_pins ", "INSERT INTO payload_pin_members "),
    "header": tuple(f"INSERT INTO payload_{table} " for table in ("publications", "obligations", "associations", "declarations")),
    "release": ("UPDATE payload_pins ", "UPDATE payload_pin_members "),
}


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def clock() -> Iterator[_Clock]:
    with moved_clock() as clock:
        yield clock


@contextmanager
def _paused(module: ModuleType, name: str, caller: str) -> Iterator[tuple[Event, Event]]:
    """Hold the first call of ``name`` from ``caller`` until the second event is set. The first event says that it has been reached."""
    original = vars(module)[name]
    reached, go_on = Event(), Event()

    def pause(*args: Any, **options: Any) -> Any:
        if sys._getframe(1).f_code.co_name == caller and not reached.is_set():
            reached.set()
            assert go_on.wait(60)
        return original(*args, **options)

    with patch.object(module, name, pause):
        try:
            yield reached, go_on
        finally:
            go_on.set()


@contextmanager
def _no_deadlock(db: LandscapeDB) -> Iterator[None]:
    """The ledger repeats a step that PostgreSQL ended for a deadlock, so only the driver error shows it."""
    found: list[BaseException] = []

    def failed(context: ExceptionContext) -> None:
        if isinstance(context.original_exception, psycopg.errors.DeadlockDetected):
            found.append(context.original_exception)

    event.listen(db.engine, "handle_error", failed)
    try:
        yield
    finally:
        event.remove(db.engine, "handle_error", failed)
    assert not found


def _purge(db: LandscapeDB, binding: PayloadBinding) -> executor.PurgePass:
    patient = replace(limits(), lock_timeout_ms=20_000, statement_timeout_ms=30_000, idle_timeout_ms=60_000)
    return executor.execute_purge_pass(
        db,
        binding,
        actor_id="operator",
        cutoff=_cutoff(db) - timedelta(days=1),
        qualification=_approval(db, binding),
        max_batches=100,
        policy=replace(_policy(), arbitration=patient, batch_seconds=60),
    )


def _retired(db: LandscapeDB) -> int:
    with db.read_only_connection() as conn:
        return conn.scalar(select(func.count()).select_from(retirements).where(retirements.c.holder_id == "origin")) or 0


def _another_replay(db: LandscapeDB, path: Path) -> None:
    context, pin = _begin(db, path, run_id="another")
    adopted = context.inherit(pin)
    adopted.activate(token=promoted(adopted))
    release_source_pin(db, admission=adopted.admission, pin=pin)


def _adopt(db: LandscapeDB, context: RunPayloadContext) -> None:
    pin = prepare_source_pin(db, admission=context.admission, source_run_id="origin", mode=RunMode.REPLAY)
    assert pin is not None
    adopted = context.inherit(pin)
    active = adopted.activate(token=promoted(adopted))
    release_source_pin(db, admission=adopted.admission, pin=pin)
    assert all(active.retrieve(member.sha256).startswith(b"source payload ") for member in pin.members)


# A purge leaves a source alone that a pin holds, so it meets a replay only before the pin is committed.
_PAIRS = [("pin", "purge"), *((step, other) for step in _NAMESPACE_LOCKS for other in ("release", "expiry", "replay"))]


@pytest.mark.parametrize(("step", "other"), _PAIRS)
def test_a_replay_that_has_stored_its_rows_never_waits_in_a_circle(
    ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, step: str, other: str
) -> None:
    """The replay locks the source, stores its rows and asks for the namespace. The other one needs the same source."""
    _completed(ledger_db, tmp_path, payloads=8)
    earlier, earlier_pin = _begin(ledger_db, tmp_path, run_id="earlier")
    if other == "expiry":
        clock.ahead += timedelta(hours=1)
    context = staged(ledger_db, tmp_path, run_id="target")
    binding = context.store.binding
    others: dict[str, Callable[[], object]] = {
        "purge": lambda: _purge(ledger_db, binding),
        "release": lambda: release_source_pin(ledger_db, admission=earlier.admission, pin=earlier_pin),
        "expiry": lambda: _clean_one(ledger_db, context, clock, "pin"),
        "replay": lambda: _another_replay(ledger_db, tmp_path),
    }
    if other == "purge":
        # Nothing else keeps the source, so the purge has its payloads to retire.
        release_source_pin(ledger_db, admission=earlier.admission, pin=earlier_pin)
    with _no_deadlock(ledger_db), ThreadPoolExecutor(2) as pool, _paused(*_NAMESPACE_LOCKS[step]) as (stored, go_on):
        replaying = pool.submit(_adopt, ledger_db, context)
        assert stored.wait(60)
        meeting = pool.submit(others[other])
        _wait_until_blocked(ledger_db)
        assert not meeting.done()
        go_on.set()
        replaying.result(120)
        if other == "purge":
            # It nominated the source before the pin, and sees the pin after its wait.
            with pytest.raises(PayloadRetirementError, match="no longer eligible"):
                meeting.result(120)
        else:
            meeting.result(120)
    assert _retired(ledger_db) == 0
    assert _open_pins(ledger_db)[0] == (1 if other == "replay" else 0)


def test_each_step_sends_its_rows_before_it_locks_the_namespace(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """The rows of a large source take long, and from the lock on every other payload writer waits."""
    _completed(ledger_db, tmp_path, payloads=8)
    context = staged(ledger_db, tmp_path, run_id="target")
    sent: list[str] = []

    def note(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        sent.append(" ".join(statement.split()))

    def order(step: str) -> str:
        """Each kind of rows as its number, and the lock as L, without repeats."""
        marks = ""
        for query in sent:
            locks = "FROM payload_namespaces" in query and "FOR UPDATE" in query
            mark = "L" if locks else "".join(str(at) for at, rows in enumerate(_ROWS[step]) if query.startswith(rows))
            if not marks.endswith(mark):
                marks += mark
        sent.clear()
        return marks

    event.listen(ledger_db.engine, "before_cursor_execute", note)
    try:
        pin = prepare_source_pin(ledger_db, admission=context.admission, source_run_id="origin", mode=RunMode.REPLAY)
        assert pin is not None
        orders = {"pin": order("pin")}
        adopted = context.inherit(pin)
        sent.clear()
        promoted(adopted)
        orders["header"] = order("header")
        release_source_pin(ledger_db, admission=adopted.admission, pin=pin)
        orders["release"] = order("release")
    finally:
        event.remove(ledger_db.engine, "before_cursor_execute", note)
    assert orders == {"pin": "01L", "header": "0123L", "release": "01L"}


@pytest.mark.parametrize("step", _NAMESPACE_LOCKS)
def test_another_run_writes_while_a_replay_stores_its_rows(ledger_db: LandscapeDB, tmp_path: Path, step: str) -> None:
    """The rows of a large replay take long. Only the deciding count may keep the writers of other runs waiting."""
    _completed(ledger_db, tmp_path, payloads=8)
    context = staged(ledger_db, tmp_path, run_id="target")
    with _another_process(ledger_db) as other, ThreadPoolExecutor(1) as pool:
        beside = staged(other, tmp_path, run_id="beside")
        with _paused(*_NAMESPACE_LOCKS[step]) as (stored, go_on):
            replaying = pool.submit(_adopt, ledger_db, context)
            assert stored.wait(60)
            # The same content as the source, so both need the same digest row.
            beside.store.store_as(b"source payload 3", field_name="input", critical=True)
            assert not replaying.done()
            go_on.set()
            replaying.result(120)
        beside.activate(token=promoted(beside))


@pytest.mark.parametrize("step", ["pin", "header"])
def test_a_repeated_start_inserts_no_row_beside_the_first(ledger_db: LandscapeDB, tmp_path: Path, step: str) -> None:
    """Two inserts with the same key wait for each other. The key names the reservation, and its holder is locked first."""
    _completed(ledger_db, tmp_path, payloads=8)
    context = staged(ledger_db, tmp_path, run_id="target")
    request = partial(prepare_source_pin, ledger_db, admission=context.admission, source_run_id="origin", mode=RunMode.REPLAY)
    inserts: list[str] = []

    def sent(_conn: Connection, _cursor: Any, statement: str, _parameters: Any, _context: Any, _many: bool) -> None:
        if statement.startswith(("INSERT INTO payload_pins", "INSERT INTO payload_publications")):
            inserts.append(statement)

    if step == "header":
        pin = request()
        assert pin is not None
        adopted = context.inherit(pin)
        admission_, receipt = adopted.admission, _header_receipt(adopted.admission, adopted.associations)
        again = prepare_staging(
            admission_.binding,
            admission_.staging,
            publication_id=receipt.publication_id,
            operation_id=receipt.operation_id,
            owner_table="runs",
            owner_key="target",
            seals=admission_.sealed,
            associations=adopted.associations,
        )

        def repeated() -> None:
            with ledger_db.write_connection() as conn:
                store_staged_rows_on(conn, admission_.binding, admission_.staging, again, source_pin=admission_.source_pin)

        first: Callable[[], object] = partial(promoted, adopted)
    else:
        first = repeated = request
    event.listen(ledger_db.engine, "before_cursor_execute", sent)
    try:
        with _no_deadlock(ledger_db), ThreadPoolExecutor(2) as pool, _paused(*_NAMESPACE_LOCKS[step]) as (stored, go_on):
            starting = pool.submit(first)
            assert stored.wait(60)
            waiting = pool.submit(repeated)
            _wait_until_blocked(ledger_db)
            go_on.set()
            result = starting.result(120)
            assert waiting.result(120) == (result if step == "pin" else None)
    finally:
        event.remove(ledger_db.engine, "before_cursor_execute", sent)
    assert len(inserts) == 1


@pytest.mark.parametrize("step", ["header", "release"])
def test_a_purge_finishes_beside_a_replay_whose_pin_is_committed(ledger_db: LandscapeDB, tmp_path: Path, step: str) -> None:
    _completed(ledger_db, tmp_path, payloads=8)
    context = staged(ledger_db, tmp_path, run_id="target")
    with ThreadPoolExecutor(1) as pool, _paused(*_NAMESPACE_LOCKS[step]) as (stored, go_on):
        replaying = pool.submit(_adopt, ledger_db, context)
        assert stored.wait(60)
        _purge(ledger_db, context.store.binding)
        assert not replaying.done()
        go_on.set()
        replaying.result(120)
    assert _retired(ledger_db) == 0


def test_a_purge_that_came_first_ends_the_replay_with_its_reason(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """The purge holds source and namespace. The replay waits for the source with no lock that the purge needs."""
    _completed(ledger_db, tmp_path, payloads=1)
    context = staged(ledger_db, tmp_path, run_id="target")
    with (
        _no_deadlock(ledger_db),
        ThreadPoolExecutor(2) as pool,
        _paused(retirement, "_current_evidence_on", "retire_on") as (holding, go_on),
    ):
        purging = pool.submit(_purge, ledger_db, context.store.binding)
        assert holding.wait(60)
        replaying = pool.submit(prepare_source_pin, ledger_db, admission=context.admission, source_run_id="origin", mode=RunMode.REPLAY)
        _wait_until_blocked(ledger_db)
        go_on.set()
        purging.result(120)
        with pytest.raises(PayloadPinError):
            replaying.result(120)
    assert _retired(ledger_db) == 1
    assert _open_pins(ledger_db) == (0, 0)


def test_no_change_of_a_claim_or_acquisition_blocks_a_row_that_refers_to_it(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """A row that is stored before the namespace is locked waits for no writer that holds the namespace.

    The new rows of a pin refer to acquisitions, those of a header to claims.
    PostgreSQL then takes FOR KEY SHARE, which waits only for a change of a
    key column or a FOR UPDATE. So this asks for that lock at the commit of
    each writer that changes one of these rows.
    """
    tables = ("payload_claims", "payload_acquisitions")
    changed: dict[int, set[str]] = {}
    seen: list[frozenset[str]] = []

    def sent(conn: Connection, _cursor: Any, statement: str, _parameters: Any, _context: Any, _many: bool) -> None:
        for table in tables:
            if statement.startswith(f"UPDATE {table} "):
                changed.setdefault(id(conn), set()).add(table)

    with _another_process(ledger_db) as other:

        def committing(conn: Connection) -> None:
            mine = changed.pop(id(conn), None)
            if mine is None:
                return
            seen.append(frozenset(mine))
            for table in mine:
                with other.engine.connect() as observer:
                    observer.execute(text(f"SELECT 1 FROM {table} FOR KEY SHARE NOWAIT")).all()
                # The same rows are locked, so the statement above has met them.
                with other.engine.connect() as observer, pytest.raises(OperationalError) as refused:
                    observer.execute(text(f"SELECT 1 FROM {table} FOR UPDATE NOWAIT")).all()
                assert isinstance(refused.value.orig, psycopg.errors.LockNotAvailable)

        hooks = (("before_cursor_execute", sent), ("commit", committing))
        for hook, action in hooks:
            event.listen(ledger_db.engine, hook, action)
        try:
            _completed(ledger_db, tmp_path, payloads=3)
            sealing = len(seen)
            context, pin = _begin(ledger_db, tmp_path)
            context.inherit(pin).retire_staging()
            disposing = len(seen)
            release_source_pin(ledger_db, admission=context.admission, pin=pin)
            _purge(ledger_db, context.store.binding)
        finally:
            for hook, action in hooks:
                event.remove(ledger_db.engine, hook, action)
    # The seal of an attempt, the end of a reservation and the retirement by a purge.
    for part in (seen[:sealing], seen[sealing:disposing], seen[disposing:]):
        assert set().union(*part) == set(tables)
    assert _retired(ledger_db) == 3
