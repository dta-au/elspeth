"""A run waits for a removal as long as something shows that the removal goes on, and for one budget when nothing does."""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from elspeth.contracts.payload_identity import PAYLOAD_REMOVAL_UNRESOLVED, PayloadAttemptError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    payload_digests_table,
    payload_epochs_table,
    payload_members_table,
    payload_permits_table,
    payload_reservations_table,
    payload_work_table,
    run_workers_table,
)
from elspeth.core.payload_ledger import arbitration, effects, inline, removals, supervision
from elspeth.core.payload_ledger.provisioning import LOCK_NAME
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.unit.core.payload_ledger import test_runtime as runtime_cases
from tests.unit.core.payload_ledger.test_inline import REMOVAL_STOPPED, _drop_triggers, _leader, _leftover, being_removed
from tests.unit.core.payload_ledger.test_pins import _freeze

ledger_db = runtime_cases.ledger_db

_DATA = b"content under removal"
_BUDGET = 0.4
_LONG = 4 * _BUDGET


def _finish(db: LandscapeDB, ref: str) -> None:
    with db.write_connection() as conn:
        conn.execute(payload_digests_table.update().where(payload_digests_table.c.sha256 == ref).values(state="DELETED", purge_epoch=None))


def _begin_another(db: LandscapeDB, store: RunPayloadStore) -> None:
    with db.write_connection() as conn:
        conn.execute(
            payload_epochs_table.insert().values(
                namespace=store.binding.namespace,
                epoch_id="later",
                executor_id="another",
                storage="local",
                state="OPEN",
                opened_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )


def _acquire(store: RunPayloadStore, *, deferred: bool = True) -> str:
    return store._ledger.acquire(_DATA, deadline=monotonic() + _BUDGET, deferred=deferred).members[0].sha256


def _wait_that_ends(store: RunPayloadStore) -> tuple[float, tuple[object, ...]]:
    """How long the acquisition itself waited, and what its refusal says."""
    started = monotonic()
    with pytest.raises(PayloadAttemptError) as stopped:
        _acquire(store)
    return monotonic() - started, stopped.value.args


@contextmanager
def _after(seconds: float, act: Callable[[], None]) -> Iterator[None]:
    def later() -> None:
        sleep(seconds)
        act()

    with ThreadPoolExecutor(max_workers=1) as pool:
        done = pool.submit(later)
        try:
            yield
        finally:
            done.result()


@pytest.mark.parametrize("route", ["inline", "two-phase"])
def test_a_removal_whose_process_lives_is_waited_for_past_the_budget(
    ledger_db: LandscapeDB, tmp_path: Path, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = being_removed(ledger_db, store, _DATA, executor_id=effects._current_local_executor(uuid4().hex))
    started = monotonic()
    with caplog.at_level(logging.WARNING, logger=removals.__name__), _after(_LONG, lambda: _finish(ledger_db, ref)):
        assert _acquire(store, deferred=route == "inline") == ref
    assert monotonic() - started > _LONG
    (notice,) = [record.getMessage() for record in caplog.records if record.name == removals.__name__]
    assert "`purge` or `reconcile-payloads`" in notice and "goes on waiting while that command works" in notice
    assert ref not in notice and str(tmp_path) not in notice


def test_a_held_removal_window_is_waited_for_and_the_wait_ends_with_it(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """The process of the removal cannot be seen from here, as from another container on the same host."""
    store, _ = _leader(ledger_db, tmp_path)
    being_removed(ledger_db, store, _DATA)
    fd = os.open(store.binding.root / LOCK_NAME, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with _after(_LONG, lambda: os.close(fd)):
        waited, message = _wait_that_ends(store)
    # The last sign can be as old as one budget when the window is given up.
    assert _LONG < waited < _LONG + 10
    assert message == (REMOVAL_STOPPED,)


def test_a_window_that_a_later_command_holds_does_not_keep_a_stopped_removal_waiting(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    being_removed(ledger_db, store, _DATA)
    _begin_another(ledger_db, store)
    fd = os.open(store.binding.root / LOCK_NAME, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The window is given up only so that a wait which follows it ends too.
        with _after(20 * _BUDGET, lambda: fcntl.flock(fd, fcntl.LOCK_UN)):
            waited, _ = _wait_that_ends(store)
        assert waited < 20 * _BUDGET
    finally:
        os.close(fd)


def test_a_removal_that_makes_progress_is_waited_for(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = being_removed(ledger_db, store, _DATA)
    namespace = store.binding.namespace

    def work_on_it() -> None:
        for number in range(6):
            sleep(_BUDGET / 2)
            with ledger_db.write_connection() as conn:
                conn.execute(
                    payload_epochs_table.insert().values(
                        namespace=namespace,
                        epoch_id=f"removal-{number}",
                        executor_id=f"executor-{number}",
                        storage="local",
                        state="OPEN",
                        opened_at=datetime.now(UTC),
                    )
                )
                conn.execute(
                    payload_digests_table.update().where(payload_digests_table.c.sha256 == ref).values(purge_epoch=f"removal-{number}")
                )
        _finish(ledger_db, ref)

    started = monotonic()
    with _after(0, work_on_it):
        assert _acquire(store) == ref
    assert monotonic() - started > 2 * _BUDGET


@pytest.mark.parametrize("later_removal", [False, True])
def test_a_request_without_a_result_ends_the_wait_even_while_another_removal_works(
    ledger_db: LandscapeDB, tmp_path: Path, later_removal: bool
) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = being_removed(ledger_db, store, _DATA)
    namespace, now = store.binding.namespace, datetime.now(UTC)
    with ledger_db.write_connection() as conn:
        _freeze(conn, store.binding, ref, 1)
        work_id = conn.execute(payload_work_table.select()).one().work_id
        key = {"work_id": work_id, "sha256": ref, "namespace": namespace, "incarnation": 1, "epoch_id": "removal"}
        conn.execute(payload_reservations_table.insert().values(**key, origin="DELETED", original_hint=0, reserved_at=now, state="HELD"))
        conn.execute(
            payload_permits_table.insert().values(**key, issuance_id="request", executor_id="executor", issued_at=now, state="ISSUING")
        )
    if later_removal:
        _begin_another(ledger_db, store)
    fd = os.open(store.binding.root / LOCK_NAME, os.O_RDWR)
    try:
        # The window is the later removal's when there is one, and is no sign for this one then.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with _after(_LONG, lambda: fcntl.flock(fd, fcntl.LOCK_UN)):
            waited, message = _wait_that_ends(store)
        assert message == (PAYLOAD_REMOVAL_UNRESOLVED.format(command="`elspeth --managed purge`"),)
        assert later_removal or waited > _LONG
    finally:
        os.close(fd)


def test_a_run_that_lost_its_seat_stops_waiting(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    store, token = _leader(ledger_db, tmp_path)
    ref = being_removed(ledger_db, store, _DATA, executor_id=effects._current_local_executor(uuid4().hex))

    def evict() -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(
                run_workers_table.update()
                .where(run_workers_table.c.worker_id == token.worker_id)
                .values(status="evicted", evicted_at=datetime.now(UTC))
            )

    # The removal ends much later, only so that a wait which ignores the lost seat ends too.
    with _after(20 * _BUDGET, lambda: _finish(ledger_db, ref)), _after(_LONG, evict):
        started = monotonic()
        with pytest.raises(Exception) as refused:
            _acquire(store)
        waited = monotonic() - started
    assert not isinstance(refused.value, PayloadAttemptError), refused.value
    assert waited < 20 * _BUDGET


def test_a_short_database_outage_does_not_end_the_wait(ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = being_removed(ledger_db, store, _DATA, executor_id=effects._current_local_executor(uuid4().hex))
    look, looks = removals._removal_on, 0

    def interrupted(*args: Any) -> removals._Removal | None:
        nonlocal looks
        looks += 1
        if looks in (2, 3):
            busy = sqlite3.OperationalError("database is locked")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("SELECT", {}, busy)
        return look(*args)

    monkeypatch.setattr(removals, "_removal_on", interrupted)
    with _after(_LONG, lambda: _finish(ledger_db, ref)):
        assert _acquire(store) == ref
    assert looks > 3


def test_a_wait_is_counted_when_it_begins_and_when_it_ends_without_the_removal(
    ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, dict[str, str]]] = []

    class _Counter:
        def __init__(self, name: str) -> None:
            self.name = name

        def add(self, amount: int, attributes: dict[str, str]) -> None:
            assert amount == 1
            counted.append((self.name, attributes))

    monkeypatch.setattr(arbitration, "_PHASE_WAITS", _Counter("waits"))
    monkeypatch.setattr(arbitration, "_PHASE_EXHAUSTED", _Counter("exhausted"))
    store, _ = _leader(ledger_db, tmp_path)
    being_removed(ledger_db, store, _DATA)
    with pytest.raises(PayloadAttemptError):
        _acquire(store)
    labels = {"phase": "claim", "reason": "removal"}
    assert counted == [("waits", labels), ("exhausted", labels)]


def test_an_executor_is_identified_by_the_kernel_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process itself, whoever looks for it and the parent that watches it name one executor by the same ID.

    A container image can lack every file that an installed host has, /etc/machine-id among them.
    """
    read = Path.read_text

    def kernel_files(path: Path, *args: Any, **kwargs: Any) -> str:
        if not path.is_relative_to("/proc"):
            raise FileNotFoundError(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", kernel_files)
    nonce = uuid4().hex
    own = effects._current_local_executor(nonce)
    assert effects.local_executor_lives(own)

    program = (
        "import sys, time; from elspeth.core.payload_ledger.effects import _current_local_executor as identify; "
        f"print(identify({nonce!r}), flush=True); time.sleep(600)"
    )
    process = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True)
    assert process.stdout is not None
    try:
        recorded = process.stdout.readline().strip()
        assert recorded != own and effects.local_executor_lives(recorded)
        child = supervision._Child.observe(process.pid)
        os.close(child.descriptor)
        assert recorded == effects.local_executor_id(
            boot_id=child.boot_id, pid_namespace=child.pid_namespace, pid=child.pid, start_ticks=child.start_ticks, nonce=nonce
        )
    finally:
        process.kill()
        process.wait()
        process.stdout.close()


def test_an_executor_lives_until_its_process_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    program = (
        "import sys, time; from elspeth.core.payload_ledger.effects import _current_local_executor as identify; "
        "print(identify('a' * 32), flush=True); time.sleep(600)"
    )
    process = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None
        executor_id = process.stdout.readline().strip()
        assert effects.local_executor_lives(executor_id)
        host = effects._host_identity()
        with monkeypatch.context() as patched:
            # The same process number in another container of this host is another process.
            patched.setattr(effects, "_host_identity", lambda: (host[0], host[1] + 1))
            assert not effects.local_executor_lives(executor_id)
            # Another host, and this host after a restart, have another boot identity.
            patched.setattr(effects, "_host_identity", lambda: (uuid4().hex, host[1]))
            assert not effects.local_executor_lives(executor_id)
        assert not effects.local_executor_lives(executor_id[:-1] + ("0" if executor_id[-1] != "0" else "1"))
    finally:
        process.kill()
    limit = monotonic() + 30
    while Path(f"/proc/{process.pid}/stat").read_bytes().rpartition(b") ")[2][:1] != b"Z" and monotonic() < limit:
        sleep(0.01)
    # It has ended and its parent has not collected it yet, so it is still listed.
    assert Path(f"/proc/{process.pid}").exists() and not effects.local_executor_lives(executor_id)
    process.wait()
    process.stdout.close()
    assert not effects.local_executor_lives(executor_id)


@pytest.mark.parametrize("recorded", ["", "executor", "local-", f"local-{'a' * 32}-short", f"shared-{'a' * 32}-{'b' * 64}"])
def test_an_id_of_no_local_process_does_not_live(recorded: str) -> None:
    assert not effects.local_executor_lives(recorded)


@pytest.mark.parametrize("route", ["inline", "two-phase"])
def test_content_that_retention_is_deciding_on_is_waited_for(ledger_db: LandscapeDB, tmp_path: Path, route: str) -> None:
    store, _ = _leader(ledger_db, tmp_path)
    ref = sha256(_DATA).hexdigest()
    with ledger_db.write_connection() as conn:
        _freeze(conn, store.binding, ref, 1)
    _drop_triggers(ledger_db, payload_members_table)
    _drop_triggers(ledger_db, payload_work_table)

    def give_back() -> None:
        with ledger_db.write_connection() as conn:
            conn.execute(payload_members_table.delete().where(payload_members_table.c.sha256 == ref))
            conn.execute(payload_work_table.delete().where(payload_work_table.c.seed_sha256 == ref))

    with _after(_BUDGET, give_back):
        sealed = store._ledger.acquire(_DATA, deadline=monotonic() + 20, deferred=route == "inline")
    assert sealed.members[0].incarnation == 1 and (store.binding.root / ref[:2] / ref).read_bytes() == _DATA


@pytest.mark.parametrize("ended", [False, True], ids=["the removal stands", "the removal has ended"])
def test_a_removal_that_outlasts_the_budget_of_a_claim_does_not_end_the_run(ledger_db: LandscapeDB, tmp_path: Path, ended: bool) -> None:
    """The time runs out just as the claim is refused, because the file it rests on is being removed."""
    store, _ = _leader(ledger_db, tmp_path)
    ref = _leftover(store.binding.root, _DATA)
    refused: list[int] = []
    waits: list[int] = []
    settle, wait = inline._settle, removals.wait_for_removal
    deadline = monotonic() + 3

    def removal_first(*args: Any) -> None:
        refused.append(1)
        being_removed(ledger_db, store, _DATA)
        (store.binding.root / ref[:2] / ref).unlink()
        if ended:
            _finish(ledger_db, ref)
        try:
            settle(*args)
        finally:
            sleep(max(0.0, deadline - monotonic()))

    def waited(*args: Any, **kwargs: Any) -> None:
        waits.append(1)
        if not ended:
            _finish(ledger_db, ref)
        wait(*args, **kwargs)

    with patch.object(inline, "_settle", removal_first), patch.object(removals, "wait_for_removal", waited):
        sealed = store._ledger.acquire(_DATA, deadline=deadline, deferred=True)
    # The bytes were at hand, so they are stored again as a new incarnation, with a budget of their own.
    assert refused == waits == [1]
    assert sealed.members[0].incarnation == 2 and (store.binding.root / ref[:2] / ref).read_bytes() == _DATA


@pytest.mark.parametrize("route", ["publication", "inherited"])
def test_a_removal_in_each_batch_is_waited_for(ledger_db: LandscapeDB, tmp_path: Path, route: str) -> None:
    """The batches share no budget, and a wait for a command that works uses none up."""
    store, _ = _leader(ledger_db, tmp_path)
    store = replace(store, _policy=replace(store.policy, operation_seconds=_BUDGET))
    # A publication seals a batch at once. Content that a caller inherits is held one digest at a time.
    size = store.policy.max_members if route == "publication" else 1
    refs = sorted(store.store(f"content {number}".encode()) for number in range(3 * size))
    # Recorded, as every payload is that a removal can choose. The seals of this process are gone, as in a run that was taken over.
    inline.settle_naming(store._ledger, refs, deadline=monotonic() + 20)
    store._receipts.by_digest.clear()
    _drop_triggers(ledger_db, payload_members_table)
    _drop_triggers(ledger_db, payload_work_table)
    decided = [refs[batch * size] for batch in range(3)]
    with ledger_db.write_connection() as conn:
        for ref in decided:
            _freeze(conn, store.binding, ref, 1)

    def work_on_them() -> None:
        for ref in decided:
            for revision in range(2, 6):
                sleep(_BUDGET / 2)
                with ledger_db.write_connection() as conn:
                    conn.execute(payload_work_table.update().where(payload_work_table.c.seed_sha256.in_(decided)).values(revision=revision))
            with ledger_db.write_connection() as conn:
                conn.execute(payload_members_table.delete().where(payload_members_table.c.sha256 == ref))
                conn.execute(payload_work_table.delete().where(payload_work_table.c.seed_sha256 == ref))

    started = monotonic()
    with _after(0, work_on_them):
        if route == "publication":
            seals = store._prepare_seals(set(refs))
        else:
            store._hold_incarnations(dict.fromkeys(refs, (1, None)))
            seals = [store._receipts.by_digest[ref] for ref in refs]
    assert monotonic() - started > 6 * _BUDGET
    assert [sorted(member.sha256 for member in seal.members) for seal in seals] == [refs[at : at + size] for at in range(0, 3 * size, size)]
