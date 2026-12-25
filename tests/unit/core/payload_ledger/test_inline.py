"""An executing RUN registers its payloads inside the transaction that records them."""

from __future__ import annotations

import errno
import gc
import multiprocessing
import os
import stat
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event, current_thread, get_ident
from time import monotonic, sleep, time
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4
from weakref import ref as weak

import pytest
from sqlalchemy import Table, event, false, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.util import find_tables

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.errors import RunLeadershipLostError, RunMembershipLostError, SchedulerLeaseLostError
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import (
    PayloadAssociation,
    PayloadAttemptError,
    PayloadAuthorityError,
    PayloadBinding,
    PayloadLedgerError,
    PayloadUnregisteredError,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB, begin_write
from elspeth.core.landscape.fenced_proofs import PROVEN_TABLES
from elspeth.core.landscape.item_fencing import fenced_item_transaction
from elspeth.core.landscape.run_coordination_repository import (
    RunCoordinationRepository,
    fenced_leader_transaction,
    fenced_member_transaction,
)
from elspeth.core.landscape.schema import (
    PayloadAuditEventKind,
    payload_acquisitions_table,
    payload_attempts_table,
    payload_audit_events_table,
    payload_claims_table,
    payload_digests_table,
    payload_epochs_table,
    payload_holders_table,
    payload_members_table,
    payload_namespaces_table,
    payload_publications_table,
    payload_quarantine_table,
    payload_work_table,
    run_coordination_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger import arbitration, closure, files, inline, protection
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadDurabilityError
from elspeth.core.payload_ledger.member import for_claim
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy
from elspeth.core.payload_ledger.runtime import JournalHold, RunPayloadPublication, RunPayloadStore
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_ledger.transitions import DigestVersion
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.core.payload_ledger import test_runtime as runtime_cases
from tests.unit.core.payload_ledger.test_admission import _RUN
from tests.unit.core.payload_ledger.test_executor import _execute
from tests.unit.core.payload_ledger.test_member import _claimed_item, _writers
from tests.unit.core.payload_ledger.test_pins import _freeze
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

ledger_db = runtime_cases.ledger_db

_DATA = b"inline payload"
_KEY = sha256(_DATA).hexdigest()


def _leader(db: LandscapeDB, tmp_path: Path, *, run_id: str = _RUN) -> tuple[RunPayloadStore, CoordinationToken]:
    context = staged(db, tmp_path, run_id=run_id)
    token = promoted(context)
    return context.activate(token=token), token


def _prepare(store: RunPayloadStore, ref: str, name: str = "one") -> RunPayloadPublication:
    role = (PayloadAssociation("field", ref, True),)
    return store.prepare(role, operation_id=f"op-{name}", publication_id=f"pub-{name}", owner_table="rows", owner_key=name)


@contextmanager
def _leading(store: RunPayloadStore, token: CoordinationToken) -> Iterator[Any]:
    with fenced_leader_transaction(store.db.engine, token=token, window_seconds=300, verb="payload_test") as conn:
        yield conn


def _publish(store: RunPayloadStore, token: CoordinationToken, ref: str, name: str = "one") -> RunPayloadPublication:
    publication = _prepare(store, ref, name)
    with _leading(store, token) as conn:
        publication.publish_on(conn)
    return publication


def _holds(store: RunPayloadStore, contents: dict[str, bytes]) -> dict[str, JournalHold]:
    """Acquire the payloads of one output write together."""
    return store.journal_holds(contents, contents.__getitem__)


def _all(db: LandscapeDB, table: Table) -> list[Any]:
    with db.read_only_connection() as conn:
        return list(conn.execute(select(table)).all())


def _attempts(db: LandscapeDB) -> set[str]:
    """Attempt ids of this test's RUN writers. Admission's own attempts are excluded by the caller."""
    return {row.attempt_id for row in _all(db, payload_attempts_table)}


def _seal(store: RunPayloadStore, ref: str) -> SealedAttempt:
    return store._receipts.by_digest[ref]


REMOVAL_STOPPED = (
    "The run stores content whose removal was begun and has stopped before its end. "
    "Run `elspeth --managed purge` or `elspeth --managed reconcile-payloads --delete` again: it finishes the removal. "
    "Then `elspeth resume` continues the run; start it again if resume is refused."
)


def being_removed(db: LandscapeDB, store: RunPayloadStore, data: bytes, *, executor_id: str = "executor") -> str:
    """Leave the digest of ``data`` as a removal that began and has not finished leaves it."""
    ref = sha256(data).hexdigest()
    namespace = store.binding.namespace
    with db.write_connection() as conn:
        conn.execute(
            payload_epochs_table.insert().values(
                namespace=namespace, epoch_id="removal", executor_id=executor_id, storage="local", state="OPEN", opened_at=datetime.now(UTC)
            )
        )
        conn.execute(
            payload_digests_table.insert().values(
                namespace=namespace,
                sha256=ref,
                state="DELETING",
                incarnation=1,
                byte_receipt=None,
                protection_hint=0,
                purge_epoch="removal",
            )
        )
    return ref


def _path(store: RunPayloadStore, ref: str) -> Path:
    return store.binding.root / ref[:2] / ref


def _unanchored(probes: Any) -> list[str]:
    """Names of the witness queries that could find a row for a digest that has no digest row."""

    def anchored(table: Table, seen: frozenset[str] = frozenset()) -> bool:
        for key in table.foreign_key_constraints:
            target = key.referred_table
            if "sha256" not in {column.name for column in key.columns} or target.name in seen:
                continue
            if target is payload_digests_table or anchored(target, seen | {table.name}):
                return True
        return False

    loose = []
    for name, query in probes:
        tables = [table for table in find_tables(query, include_joins=False) if "sha256" in table.c]
        if not tables or not all(isinstance(table, Table) and anchored(table) for table in tables):
            loose.append(name)
    return loose


def _digest_state(db: LandscapeDB, ref: str) -> list[tuple[Any, ...]]:
    return [
        (row.state, row.incarnation, row.byte_receipt, row.protection_hint) for row in _all(db, payload_digests_table) if row.sha256 == ref
    ]


def seal_ids(db: LandscapeDB, ref: str) -> list[str]:
    return [row.attempt_id for row in _all(db, payload_claims_table) if row.sha256 == ref and row.state == "SEALED"]


@contextmanager
def _another_process(db: LandscapeDB) -> Iterator[LandscapeDB]:
    """A second engine on the same database shares nothing in memory with the first, as another process would."""
    with LandscapeDB.from_url(db.engine.url.render_as_string(hide_password=False), create_tables=False) as other:
        yield other


def _leftover(root: Path, data: bytes, *, age: float = 600.0) -> str:
    """A canonical file that no digest row names, as a writer that died after its rename leaves one."""
    key = sha256(data).hexdigest()
    path = root / key[:2] / key
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    old = time() - age
    os.utime(path, (old, old))
    return key


@contextmanager
def _touched_while_verified(path: Path, times: int = 1) -> Iterator[list[int]]:
    """Give the file a new time right after each of its next ``times`` hashes, as another writer's refresh does."""
    verify = files._verify_bytes
    left = [times]

    def touched(fd: int, key: str, **kwargs: Any) -> Any:
        result = verify(fd, key, **kwargs)
        if left[0] and path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            left[0] -= 1
            os.utime(path)
        return result

    with patch.object(files, "_verify_bytes", touched):
        yield left


def _stage_and_publish(url: str, parent: Path, run_id: str, data: bytes, gate: Any) -> None:
    """One writer with a RUN and an engine of its own: wait at the gate, stage the payload, publish it."""
    with LandscapeDB.from_url(url, create_tables=False) as db:
        context = staged(db, parent, run_id=run_id)
        token = promoted(context)
        store = context.activate(token=token)
        gate.wait(120)
        ref = store.store(data)
        publication = _prepare(store, ref, run_id)
        with _leading(store, token) as conn:
            publication.publish_on(conn)
        assert store.retrieve(ref) == data


class _Killed(BaseException):
    """Ends a protocol writer where a killed process would end: no abort, nothing after."""


_STOPS = ("claimed", "written", "sealed", "aborted", "killed_claimed", "killed_written")


@contextmanager
def _protocol(ledger: LedgerStore, payloads: tuple[bytes, ...], stop: str) -> Iterator[Any]:
    """Run the two-phase protocol for ``payloads`` in another thread, as far as ``stop``.

    ``claimed`` waits after the claim committed, ``written`` after the files were installed.
    The yielded call lets the writer go on and returns its seal, or None when it did not seal.
    """
    reached, go = Event(), Event()
    verify, seal = files.verify_member, LedgerStore._seal
    halted: list[str] = []
    name = f"protocol-{uuid4().hex}"

    def halt() -> None:
        if halted:
            return
        halted.append(stop)
        reached.set()
        if stop.startswith("killed"):
            raise _Killed
        assert go.wait(120)

    def verifying(*args: Any, **kwargs: Any) -> Any:
        if current_thread().name.startswith(name):
            if stop in ("claimed", "killed_claimed"):
                halt()
            if stop == "aborted":
                raise files.PayloadUnavailableError("injected failure before installation")
        return verify(*args, **kwargs)

    def sealing(self: LedgerStore, *args: Any, **kwargs: Any) -> Any:
        if current_thread().name.startswith(name) and stop in ("written", "killed_written"):
            halt()
        return seal(self, *args, **kwargs)

    def finish() -> SealedAttempt | None:
        go.set()
        try:
            return writer.result(120)
        except (_Killed, files.PayloadUnavailableError):
            return None

    with (
        patch.object(files, "verify_member", verifying),
        patch.object(LedgerStore, "_seal", sealing),
        ThreadPoolExecutor(1, thread_name_prefix=name) as pool,
    ):
        writer = pool.submit(ledger.acquire_many, supplied=payloads, adopt=(), deadline=monotonic() + 120, deferred=False)
        try:
            while not reached.wait(0.01) and not writer.done():
                pass
            yield finish
        finally:
            go.set()


def _digest_rows(db: LandscapeDB, keys: list[str]) -> dict[str, tuple[Any, ...]]:
    return {
        row.sha256: (row.state, row.incarnation, row.byte_receipt, row.protection_hint)
        for row in _all(db, payload_digests_table)
        if row.sha256 in keys
    }


def _holders(db: LandscapeDB, key: str) -> set[str]:
    return {
        row.holder_id
        for row in _all(db, payload_claims_table)
        if row.sha256 == key and row.state == "SEALED" and row.protection_ended_by is None and row.retirement_id is None
    }


@contextmanager
def _counting(db: LandscapeDB, statement: object) -> Iterator[list[int]]:
    seen = [0]

    def observe(conn: object, clauseelement: object, multiparams: object, params: object, execution_options: object) -> None:
        if clauseelement is statement:
            seen[0] += 1

    event.listen(db.engine, "before_execute", observe)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_execute", observe)


# What the transition of one member that joins another writer's first install sends, on SQLite and PostgreSQL: the
# namespace and the store identity, a savepoint, the update, the clock, the audit decision and the release.
_JOIN_STATEMENTS = 7
_WRITE_DEATHS = ("first_file_synced", "first_renamed", "all_renamed", "first_directory_synced", "directories_synced", "staged")
_DEATHS = ("temp_written", "renamed", "staged", "registered", "commit", "committed")


class InlineCases:
    # ------------------------------------------------------------ what is written, and when

    def test_acquisition_writes_no_row_and_the_publication_registers_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        events = len(_all(ledger_db, payload_audit_events_table))
        ref = store.store(_DATA)
        sealed = _seal(store, ref)
        assert _path(store, ref).read_bytes() == _DATA
        assert _attempts(ledger_db) == before
        assert [row for row in _all(ledger_db, payload_digests_table) if row.sha256 == ref] == []
        receipt = _publish(store, token, ref).receipt
        (digest,) = [row for row in _all(ledger_db, payload_digests_table) if row.sha256 == ref]
        (member,) = sealed.members
        assert (digest.state, digest.incarnation, digest.byte_receipt, digest.protection_hint) == ("ACTIVE", 1, member.byte_receipt, 1)
        (attempt,) = [row for row in _all(ledger_db, payload_attempts_table) if row.attempt_id == sealed.attempt_id]
        assert attempt.state == "SEALED" and attempt.admitted_at == attempt.sealed_at and attempt.worker_id == token.worker_id
        (acquired,) = [row for row in _all(ledger_db, payload_acquisitions_table) if row.attempt_id == sealed.attempt_id]
        # The receipt of a first install is the digest, so that every writer of the same new bytes names the same one.
        assert acquired.supplied is True and len(acquired.temp_id) == 32 and acquired.byte_receipt == member.byte_receipt == ref
        (claim,) = [row for row in _all(ledger_db, payload_claims_table) if row.attempt_id == sealed.attempt_id]
        assert claim.state == "SEALED" and claim.retirement_id is None and claim.protection_ended_by is None
        # One decision records the digest's creation with its receipt.
        decisions = _all(ledger_db, payload_audit_events_table)[events:]
        assert [(row.sha256, row.event_kind, row.operation_id) for row in decisions] == [(ref, "DECISION", sealed.attempt_id)]
        again = _prepare(store, ref)
        with ledger_db.read_only_connection() as conn:
            assert again.matches_on(conn) and receipt.obligations[0].attempt_id == sealed.attempt_id
        assert store.retrieve(ref) == _DATA

    def test_a_rolled_back_registration_leaves_no_row_and_the_retry_registers(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        with pytest.raises(RuntimeError, match="owner failed"), _leading(store, token) as conn:
            publication.publish_on(conn)
            assert conn.scalar(select(payload_digests_table.c.state).where(payload_digests_table.c.sha256 == ref)) == "ACTIVE"
            raise RuntimeError("owner failed")
        assert _attempts(ledger_db) == before
        assert _all(ledger_db, payload_publications_table) == [
            row for row in _all(ledger_db, payload_publications_table) if row.owner_table == "runs"
        ]
        # The same seal and the same prepared publication are still good, and register when the transaction commits.
        # Nothing remembers the first attempt as done: the claims are read again.
        with _leading(store, token) as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before | {_seal(store, ref).attempt_id}
        assert store.retrieve(ref) == _DATA

    def test_a_publication_without_a_payload_asks_only_for_the_clock_the_prior_one_and_the_route(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        dialect = ledger_db.engine.dialect.name

        def empty(owner_key: str) -> RunPayloadPublication:
            return store.prepare((), operation_id="rows:empty", publication_id="empty", owner_table="rows", owner_key=owner_key)

        first, other = empty("first"), empty("other")
        with (
            _counting(ledger_db, inline._inside_view(dialect)) as full,
            _counting(ledger_db, inline._inside_view(dialect, payloads=False)) as small,
        ):
            for _ in range(2):
                with _leading(store, token) as conn:
                    first.publish_on(conn)
            # The second is found as the prior one. Another owner under its identity is refused.
            with pytest.raises(PayloadPublicationDiscrepancy), _leading(store, token) as conn:
                other.publish_on(conn)
            assert (full, small) == ([0], [3])
            _publish(store, token, store.store(_DATA))
            assert (full, small) == ([1], [3])
        (row,) = [row for row in _all(ledger_db, payload_publications_table) if row.publication_id == "empty"]
        assert (row.owner_key, row.member_count) == ("first", 0)
        assert abs(row.published_at.replace(tzinfo=UTC) - datetime.now(UTC)) < timedelta(minutes=5)
        if dialect == "postgresql":
            with pytest.raises(PayloadDurabilityError), _leading(store, token) as conn:
                conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
                first.publish_on(conn)

    def test_a_payload_staged_by_this_writer_is_prepared_for_its_record_without_a_read(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        """The transaction that records it checks the writer, the digest rows and the file. A changed file is refused at once."""
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        with patch.object(inline, "_outside", wraps=inline._outside) as reads:
            publication = _prepare(store, ref)
            assert reads.call_count == 0
            with _leading(store, token) as conn:
                publication.publish_on(conn)
            # A row backs the seal now, and retention can end that. It is read.
            _prepare(store, ref, "two")
            assert reads.call_count == 1
            other = store.store(b"other")
            reads.reset_mock()
            _path(store, other).unlink()
            with pytest.raises(PayloadAttemptError):
                _prepare(store, other, "three")
            assert reads.call_count == 0

    def test_a_payload_changed_or_a_seat_lost_after_the_preparation_is_refused_by_the_transaction(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        gone, kept = store.store(b"gone"), store.store(b"kept")
        first, second = _prepare(store, gone, "first"), _prepare(store, kept, "second")
        _path(store, gone).unlink()
        with pytest.raises(inline.PayloadRegistrationRace), _leading(store, token) as conn:
            first.publish_on(conn)
        expire_leader_seat(ledger_db, _RUN)
        RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=store.binding
        )
        with pytest.raises(RunLeadershipLostError), _leading(store, token) as conn:
            second.publish_on(conn)
        assert _attempts(ledger_db) == before
        assert {row.owner_key for row in _all(ledger_db, payload_publications_table)}.isdisjoint({"first", "second"})

    def test_a_registered_seal_is_reused_without_another_attempt(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        _publish(store, token, ref, "one")
        registered = _attempts(ledger_db)
        again = _publish(store, token, ref, "two")
        with _leading(store, token) as conn:
            again.publish_on(conn)
        assert _attempts(ledger_db) == registered
        assert len([row for row in _all(ledger_db, payload_publications_table) if row.owner_table == "rows"]) == 2

    def test_lost_evidence_under_a_registered_seal_is_refused_at_the_hold_and_in_the_transaction(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        publication = _publish(store, token, ref)
        again = _prepare(store, ref, "two")
        _drop_triggers(ledger_db, payload_digests_table)
        with ledger_db.write_connection() as conn:
            conn.execute(payload_digests_table.update().where(payload_digests_table.c.sha256 == ref).values(protection_hint=0))
        with pytest.raises(PayloadAttemptError):
            _prepare(store, ref, "three")
        with pytest.raises(PayloadAttemptError), _leading(store, token) as conn:
            again.publish_on(conn)
        with pytest.raises(PayloadAttemptError), _leading(store, token) as conn:
            publication.validate_on(conn)

    # ------------------------------------------------------------ the proof

    def test_the_proof_is_taken_once_for_a_fenced_transaction_and_every_time_outside_one(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first, second = _prepare(store, store.store(_DATA), "one"), _prepare(store, store.store(b"second"), "two")
        with _counting(ledger_db, inline._locks("leader")) as locked:
            with _leading(store, token) as conn:
                first.publish_on(conn)
                second.publish_on(conn)
            assert locked == [1]
            with _leading(store, token) as conn:
                first.validate_on(conn)
            assert locked == [2]
            with ledger_db.write_connection() as conn:
                first.validate_on(conn)
                second.validate_on(conn)
            # No fenced context holds a proof here, so none is kept: validate_on proves, then decides.
            assert locked == [6]

    def test_the_commit_route_is_checked_in_every_registering_transaction(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        publication = _prepare(store, store.store(_DATA))
        before = _attempts(ledger_db)
        sqlite = ledger_db.engine.dialect.name == "sqlite"
        # SQLite fixes its setting when the transaction begins, so there the check itself is made to refuse.
        refusing = patch.object(inline, "_require_local", side_effect=PayloadDurabilityError("refused")) if sqlite else nullcontext()
        with refusing, pytest.raises(PayloadDurabilityError), _leading(store, token) as conn:
            if not sqlite:
                conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before
        with _leading(store, token) as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before | {publication.receipt.obligations[0].attempt_id}

    @pytest.mark.parametrize("table", sorted(PROVEN_TABLES, key=lambda table: table.name), ids=lambda table: table.name)
    def test_a_write_to_a_proven_table_ends_the_proof(self, ledger_db: LandscapeDB, tmp_path: Path, table: Table) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first, second = _prepare(store, store.store(_DATA), "one"), _prepare(store, store.store(b"second"), "two")
        column = next(iter(table.primary_key.columns))
        with _counting(ledger_db, inline._locks("leader")) as locked, _leading(store, token) as conn:
            first.publish_on(conn)
            # It changes no row. The proof ends because the statement could have.
            conn.execute(table.update().where(false()).values({column: column}))
            second.publish_on(conn)
        assert locked == [2]

    def test_other_writes_reads_and_savepoints_keep_the_proof_but_a_savepoint_rollback_ends_it(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first, second = _prepare(store, store.store(_DATA), "one"), _prepare(store, store.store(b"second"), "two")
        with _counting(ledger_db, inline._locks("leader")) as locked, _leading(store, token) as conn:
            first.publish_on(conn)
            conn.execute(select(runs_table.c.run_id)).all()
            conn.execute(payload_digests_table.update().where(false()).values(protection_hint=1))
            with conn.begin_nested():
                first.validate_on(conn)
            assert locked == [1]
            savepoint = conn.begin_nested()
            savepoint.rollback()
            second.publish_on(conn)
            assert locked == [2]

    @pytest.mark.parametrize("lost", ["run", "holder", "worker", "seat"])
    def test_a_transaction_that_ends_its_own_authority_cannot_publish_afterwards(
        self, ledger_db: LandscapeDB, tmp_path: Path, lost: str
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        first, second = _prepare(store, store.store(_DATA), "one"), _prepare(store, store.store(b"second"), "two")
        before = _attempts(ledger_db)
        table, change = {
            "run": (runs_table, runs_table.update().where(runs_table.c.run_id == _RUN).values(payload_mode="CANCELLED")),
            "holder": (
                payload_holders_table,
                payload_holders_table.update().where(payload_holders_table.c.holder_id == _RUN).values(reservation_id="f" * 32),
            ),
            "worker": (
                run_workers_table,
                run_workers_table.update().where(run_workers_table.c.worker_id == token.worker_id).values(role="follower"),
            ),
            "seat": (
                run_coordination_table,
                run_coordination_table.update().where(run_coordination_table.c.run_id == _RUN).values(leader_epoch=token.leader_epoch + 1),
            ),
        }[lost]
        _drop_triggers(ledger_db, table)
        with pytest.raises(_Abandon), _leading(store, token) as conn:
            first.publish_on(conn)
            assert conn.execute(change).rowcount == 1
            # The proof taken for the first publication no longer describes these rows.
            with pytest.raises(PayloadLedgerError):
                second.publish_on(conn)
            raise _Abandon
        assert _attempts(ledger_db) == before

    def test_a_member_and_a_claimed_item_prove_their_own_scope(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        item = _claimed_item(ledger_db, member)
        scoped = for_claim(writer, member_token=member, work_item=item)
        mine, claimed = _prepare(writer, writer.store(_DATA), "member"), _prepare(scoped, scoped.store(b"claimed"), "item")
        with (
            _counting(ledger_db, inline._locks("member")) as members,
            _counting(ledger_db, inline._locks("item")) as items,
            fenced_item_transaction(ledger_db.engine, member_token=member, work_item=item, verb="payload_test") as conn,
        ):
            mine.publish_on(conn)
            claimed.publish_on(conn)
            claimed.validate_on(conn)
        assert (members, items) == ([1], [1])
        assert writer.retrieve(mine.receipt.obligations[0].sha256) == _DATA
        # A write to the claimed item ends the item's proof, and the next check finds the claim gone.
        _drop_triggers(ledger_db, token_work_items_table)
        with (
            pytest.raises(_Abandon),
            fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn,
        ):
            claimed.validate_on(conn)
            rotate = token_work_items_table.update().where(token_work_items_table.c.work_item_id == item.work_item_id)
            assert conn.execute(rotate.values(attempt=item.attempt + 1)).rowcount == 1
            with pytest.raises(SchedulerLeaseLostError):
                claimed.validate_on(conn)
            raise _Abandon

    # ------------------------------------------------------------ routing: what does not register inline

    def test_only_the_run_port_defers_and_only_for_an_executing_run(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        context.store.store(b"preflight")
        assert len(_attempts(ledger_db) - before) == 1
        store = context.activate(token=promoted(context))
        admitted = _attempts(ledger_db)
        direct = store._ledger.acquire(b"direct", deadline=monotonic() + 10)
        assert _attempts(ledger_db) == admitted | {direct.attempt_id}
        operation = store.for_operation("operation")
        with pytest.raises(PayloadAuthorityError):
            operation.store(b"needs an open operation")
        store.store(_DATA)
        assert _attempts(ledger_db) == admitted | {direct.attempt_id}

    def test_adoption_without_bytes_defers_only_under_a_claim_this_process_registered(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        _publish(store, token, ref)
        registered = _attempts(ledger_db)
        # The same process, a writer with no memory of the digest: the registered claim lets it defer.
        cold = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        adopted = cold.adopt(ref)
        assert _attempts(ledger_db) == registered
        _publish(cold, token, ref, "cold")
        assert _attempts(ledger_db) == registered | {adopted.attempt_id}
        # Another process has no such memory, so its adoption is the complete two-phase acquisition.
        with _another_process(ledger_db) as other:
            remote = RunPayloadStore.resume(other, binding=store.binding, token=token)
            sealed = remote.adopt(ref)
            assert _attempts(ledger_db) == registered | {adopted.attempt_id, sealed.attempt_id}
            assert remote.retrieve(ref) == _DATA
            # A payload that only this process has staged does not exist for the other one.
            unpublished = store.store(b"not yet recorded")
            with pytest.raises(PayloadUnregisteredError):
                remote.adopt(unpublished)

    def test_a_member_and_a_new_leader_after_takeover_acquire_what_they_did_not_register_through_the_protocol(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        leader, _, member = _writers(ledger_db, tmp_path)
        token = leader.authority.token
        assert token is not None
        ref = leader.store(_DATA)
        _publish(leader, token, ref)
        registered = _attempts(ledger_db)
        with _another_process(ledger_db) as other:
            from elspeth.core.payload_ledger.member import member_payload_store

            follower = member_payload_store(other, binding=leader.binding, member_token=member)
            held = follower.adopt(ref)
            assert _attempts(ledger_db) == registered | {held.attempt_id}
            expire_leader_seat(ledger_db, _RUN)
            successor = RunCoordinationRepository(other.engine).acquire_run_leadership(
                run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=leader.binding
            )
            resumed = RunPayloadStore.resume(other, binding=leader.binding, token=successor)
            taken = resumed.adopt(ref)
            assert {held.attempt_id, taken.attempt_id} < _attempts(ledger_db)
            fresh = resumed.store(b"after takeover")
            _publish(resumed, successor, fresh, "successor")
            assert resumed.retrieve(fresh) == b"after takeover" and resumed.retrieve(ref) == _DATA

    @pytest.mark.parametrize("shape", ["deleted", "no_receipt", "unprotected", "quarantined", "missing_file", "corrupt_file"])
    def test_a_digest_shape_staging_does_not_recognise_takes_the_protocol(self, ledger_db: LandscapeDB, tmp_path: Path, shape: str) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        _publish(store, token, ref)
        path = _path(store, ref)
        change = {
            "deleted": {"state": "DELETED", "byte_receipt": None, "protection_hint": 0},
            "no_receipt": {"byte_receipt": None},
            "unprotected": {"protection_hint": 0},
        }
        if shape in change:
            _drop_triggers(ledger_db, payload_digests_table)
            with ledger_db.write_connection() as conn:
                conn.execute(payload_digests_table.update().where(payload_digests_table.c.sha256 == ref).values(change[shape]))
        elif shape == "corrupt_file":
            path.chmod(0o600)
            path.write_bytes(b"X" * len(_DATA))
        else:
            path.unlink()
            if shape == "quarantined":
                # A held read reports the miss, which opens a quarantine. Put the same bytes back under the name.
                with pytest.raises(IntegrityError):
                    store.retrieve(ref)
                path.write_bytes(_DATA)
                path.chmod(0o400)
        before = _attempts(ledger_db)
        with (
            patch.object(inline, "_install", wraps=inline._install) as installed,
            patch.object(inline, "_register_on", wraps=inline._register_on) as registered,
            patch.object(LedgerStore, "_claim", autospec=True, side_effect=LedgerStore._claim) as claimed,
        ):
            try:
                sealed = store._ledger.acquire(_DATA, deadline=monotonic() + 10, deferred=True)
            except (PayloadLedgerError, IntegrityError):
                # The protocol's own refusal of this shape. Staging neither completed nor refused it.
                sealed = None
        installed.assert_not_called()
        registered.assert_not_called()
        assert claimed.call_count >= 1
        if sealed is not None:
            assert sealed.attempt_id in _attempts(ledger_db) - before

    # ------------------------------------------------------------ changes between staging and registration

    def _two_runs(self, db: LandscapeDB, other: LandscapeDB, tmp_path: Path) -> tuple[Any, Any]:
        first = _leader(db, tmp_path)
        context = staged(other, tmp_path, run_id="second")
        peer = promoted(context)
        return first, (context.activate(token=peer), peer)

    def _shared(self, db: LandscapeDB, ref: str) -> None:
        """Both runs hold one digest: one row, one first-install record, a sealed claim each, and no temp file."""
        assert [(row.state, row.incarnation, row.byte_receipt) for row in _all(db, payload_digests_table) if row.sha256 == ref] == [
            ("ACTIVE", 1, ref)
        ]
        events = [row for row in _all(db, payload_audit_events_table) if row.sha256 == ref]
        assert [row.event_kind for row in events] == [PayloadAuditEventKind.DECISION.value]
        claims = [row for row in _all(db, payload_claims_table) if row.sha256 == ref and row.state == "SEALED"]
        assert sorted(row.holder_id for row in claims) == sorted([_RUN, "second"])

    @pytest.mark.parametrize("order", ["staged first registers first", "staged first registers last"])
    def test_writers_that_find_the_same_new_file_share_its_row(self, ledger_db: LandscapeDB, tmp_path: Path, order: str) -> None:
        with _another_process(ledger_db) as other:
            (store, token), (second, peer) = self._two_runs(ledger_db, other, tmp_path)
            ref = store.store(_DATA)
            identity = _path(store, ref).stat()
            assert second.store(_DATA) == ref
            assert os.path.samestat(identity, _path(store, ref).stat())
            turns = [(store, token, "one"), (second, peer, "two")]
            for writer, held, name in turns if order.endswith("first") else reversed(turns):
                _publish(writer, held, ref, name)
            self._shared(ledger_db, ref)
            assert store.retrieve(ref) == second.retrieve(ref) == _DATA
            assert [entry.name for entry in _path(store, ref).parent.iterdir()] == [ref]

    @pytest.mark.parametrize("order", ["replaced registers first", "replaced registers last"])
    def test_writers_that_both_install_the_same_new_file_converge(self, ledger_db: LandscapeDB, tmp_path: Path, order: str) -> None:
        """Nothing orders two installs of one name here, as on a folder where no lock would hold."""
        with _another_process(ledger_db) as other:
            (store, token), (second, peer) = self._two_runs(ledger_db, other, tmp_path)
            ref = store.store(_DATA)
            verified = _path(store, ref).stat()
            before = inline._verified

            def unseen(root_fd: int, key: str, *, durable: bool, deadline: float, refresh: bool = False) -> Any:
                # The second writer looked before the first one's rename, so it installs too.
                return None if durable else before(root_fd, key, durable=durable, deadline=deadline)

            with patch.object(inline, "_verified", unseen):
                assert second.store(_DATA) == ref
            assert not os.path.samestat(verified, _path(store, ref).stat())
            turns = [(store, token, "one"), (second, peer, "two")]
            for writer, held, name in turns if order.endswith("first") else reversed(turns):
                _publish(writer, held, ref, name)
            self._shared(ledger_db, ref)
            assert store.retrieve(ref) == second.retrieve(ref) == _DATA
            assert [entry.name for entry in _path(store, ref).parent.iterdir()] == [ref]

    def test_a_name_replaced_while_it_is_verified_is_verified_again(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        path = _path(store, _KEY)
        path.parent.mkdir(mode=0o700)
        path.write_bytes(_DATA)
        before = _attempts(ledger_db)
        checked = files._still_verified
        seen: list[bool] = []

        def replaced_once(shard_fd: int, name: str, info: os.stat_result) -> bool:
            if name == _KEY and not seen:
                # Another writer's identical install takes the name between the open and this check.
                path.unlink()
                path.write_bytes(_DATA)
            seen.append(checked(shard_fd, name, info))
            return seen[-1]

        with patch.object(files, "_still_verified", replaced_once):
            ref = store.store(_DATA)
        assert seen == [False, True]
        # Recorded at once, because the file was there before, and by this module: the two-phase protocol stages nothing.
        (entry,) = store._ledger.staging.naming([_KEY])
        assert entry.registered and _attempts(ledger_db) - before == {entry.sealed.attempt_id}
        _publish(store, token, ref)
        assert store.retrieve(ref) == _DATA

    def test_a_file_that_appears_after_the_look_at_the_names_is_registered_at_once(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        path = _path(store, _KEY)
        before = _attempts(ledger_db)
        verified = inline._verified
        seen: list[bool] = []

        def appears_first(root_fd: int, key: str, **options: Any) -> Any:
            # The names were looked at and this one was absent. Another writer's install lands before the bytes are checked.
            seen.append(path.exists())
            path.parent.mkdir(mode=0o700)
            path.write_bytes(_DATA)
            return verified(root_fd, key, **options)

        with patch.object(inline, "_verified", appears_first):
            assert store.store(_DATA) == _KEY
        assert seen == [False]
        # The cleanup may have seen the file before this RUN did, so the claim does not wait for the publication.
        (entry,) = store._ledger.staging.naming([_KEY])
        assert entry.registered and _attempts(ledger_db) - before == {entry.sealed.attempt_id}
        _publish(store, token, _KEY)
        assert store.retrieve(_KEY) == _DATA

    def test_two_writers_of_one_process_that_install_the_same_new_file_both_publish(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        token = leader.authority.token
        assert token is not None
        existing = inline._existing
        nested: list[str] = []

        def racing(root_fd: int, key: str, *, durable: bool, refresh: bool = False) -> Any:
            found = existing(root_fd, key, durable=durable, refresh=refresh)
            if not nested:
                # The other writer stages the same new bytes between this writer's look and its install.
                nested.append("busy")
                nested.append(writer.store(_DATA))
            return found

        with patch.object(inline, "_existing", racing):
            ref = leader.store(_DATA)
        assert nested == ["busy", ref]
        # The hold check of each writer accepts the file the other one installed.
        publication = _prepare(writer, ref, "member")
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            publication.publish_on(conn)
        _publish(leader, token, ref, "leader")
        assert len([row for row in _all(ledger_db, payload_digests_table) if row.sha256 == ref]) == 1
        claims = [row for row in _all(ledger_db, payload_claims_table) if row.sha256 == ref and row.state == "SEALED"]
        assert len(claims) == 2
        assert leader.retrieve(ref) == writer.retrieve(ref) == _DATA

    @pytest.mark.parametrize("adopted", [False, True])
    def test_a_hold_read_that_began_before_the_commit_does_not_decide_the_registration(
        self, ledger_db: LandscapeDB, tmp_path: Path, adopted: bool
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        if adopted:
            # The RUN holds the digest already, so the attempt under test adopts its row.
            _publish(store, token, store.store(_DATA), "zero")
        ref = store.store(_DATA)
        seal = _seal(store, ref)
        publication = _prepare(store, ref)
        owner = _leading(store, token)
        conn = owner.__enter__()
        publication.publish_on(conn)
        reading = inline._outside

        def before_the_commit(*args: Any) -> Any:
            # Another thread's hold check reads while the transaction is open and goes on after its commit.
            view = reading(*args)
            owner.__exit__(None, None, None)
            return view

        with patch.object(inline, "_outside", before_the_commit):
            store._ledger._check_hold(seal)
        # That read saw no claim. It must not be taken for the outcome: the attempt stays undecided, not staged again.
        undecided = store._ledger.staging.find(seal.attempt_id)
        assert undecided is not None and undecided.undecided and not undecided.registered
        attempts = _attempts(ledger_db)
        assert seal.attempt_id in attempts
        # The next read began after the commit and finds the registration.
        _publish(store, token, ref, "two")
        _publish(store, token, ref, "three")
        assert _attempts(ledger_db) == attempts
        entry = store._ledger.staging.find(seal.attempt_id)
        assert entry is not None and entry.registered and entry.pending is None

    @pytest.mark.parametrize("committed", [True, False])
    def test_an_attempt_keeps_no_ended_transaction(self, ledger_db: LandscapeDB, tmp_path: Path, committed: bool) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        with nullcontext() if committed else pytest.raises(RuntimeError, match="roll back"), _leading(store, token) as conn:
            publication.publish_on(conn)
            entry = store._ledger.staging.find(_seal(store, ref).attempt_id)
            assert entry is not None and entry.in_flight and entry.written_in(conn.get_transaction())
            transaction = weak(conn.get_transaction())
            if not committed:
                raise RuntimeError("roll back")
        del conn
        gc.collect()
        assert transaction() is None
        # The end is still known, and only the claims say how the transaction ended.
        assert entry.undecided and not entry.in_flight and not entry.written_in(None)
        _publish(store, token, ref, "two")
        _publish(store, token, ref, "three")
        assert entry.registered

    def test_a_closed_store_gives_back_its_engine(self, tmp_path: Path) -> None:
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'closed.db'}")
        store, token = _leader(db, tmp_path)
        _publish(store, token, store.store(_DATA))
        engine = weak(db.engine)
        db.close()
        del db, store, token
        gc.collect()
        assert engine() is None

    def test_rows_that_a_savepoint_rolled_back_are_inserted_again_in_the_same_transaction(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        first, second = _prepare(store, ref, "one"), _prepare(store, ref, "two")
        with _leading(store, token) as conn:
            savepoint = conn.begin_nested()
            first.publish_on(conn)
            savepoint.rollback()
            second.publish_on(conn)
        assert [row.owner_key for row in _all(ledger_db, payload_publications_table) if row.owner_table == "rows"] == ["two"]
        assert seal_ids(ledger_db, ref) == [_seal(store, ref).attempt_id]
        assert store.retrieve(ref) == _DATA

    @pytest.mark.parametrize("where", ["stat", "open"])
    def test_a_stale_handle_on_a_shared_folder_is_looked_up_again(self, ledger_db: LandscapeDB, tmp_path: Path, where: str) -> None:
        """Injected errors only: no network file system was mounted for this test."""
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        stat, opened = os.stat, files._open_entry
        raised: list[str] = []

        def stale_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if str(path).endswith(ref) and not raised:
                raised.append("stat")
                raise OSError(errno.ESTALE, "Stale file handle")
            return stat(path, *args, **kwargs)

        def stale_open(*args: Any, **kwargs: Any) -> int:
            if args[1] == ref and len(raised) == 1:
                raised.append("open")
                raise OSError(errno.ESTALE, "Stale file handle")
            return opened(*args, **kwargs)

        with patch.object(os, "stat", stale_stat), patch.object(files, "_open_entry", stale_open if where == "open" else opened):
            _publish(store, token, ref)
        assert raised == (["stat", "open"] if where == "open" else ["stat"])
        assert store.retrieve(ref) == _DATA

    def test_a_handle_that_stays_stale_is_refused_inside_the_budget(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        stat = os.stat

        def stale(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if str(path).endswith(ref):
                raise OSError(errno.ESTALE, "Stale file handle")
            return stat(path, *args, **kwargs)

        def gone(*args: Any, **kwargs: Any) -> int:
            raise OSError(errno.ESTALE, "Stale file handle")

        started = monotonic()
        with (
            patch.object(os, "stat", stale),
            patch.object(files, "_open_entry", gone),
            patch.object(inline, "_budget", lambda store: monotonic() + 0.5),
            pytest.raises(inline.PayloadRegistrationRace),
            _leading(store, token) as conn,
        ):
            publication.publish_on(conn)
        assert 0.4 < monotonic() - started < 5
        assert _attempts(ledger_db) == before

    def test_staging_an_old_unregistered_file_gives_it_a_new_modification_time(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        path = _path(store, _KEY)
        path.parent.mkdir(mode=0o700)
        path.write_bytes(_DATA)
        old = time() - 2 * 86400
        os.utime(path, (old, old))
        ref = store.store(_DATA)
        assert time() - path.stat().st_mtime < inline.STAGING_REFRESH_SECONDS == 60
        # A file that was just written is left as it is, so that two writers do not change it under each other.
        recent = path.stat()
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            assert context.activate(token=promoted(context)).store(_DATA) == ref
        assert os.path.samestat(recent, path.stat()) and recent.st_mtime_ns == path.stat().st_mtime_ns
        _publish(store, token, ref)
        # Once a digest row names the file, staging no longer touches it.
        os.utime(path, (old, old))
        cold = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        assert cold.store(_DATA) == ref and abs(path.stat().st_mtime - old) < 1

    @pytest.mark.parametrize("times", [1, 3])
    def test_staging_verifies_again_a_file_that_another_writer_refreshes_meanwhile(
        self, ledger_db: LandscapeDB, tmp_path: Path, times: int
    ) -> None:
        with _another_process(ledger_db) as other:
            (store, token), (second, peer) = self._two_runs(ledger_db, other, tmp_path)
            ref = _leftover(store.binding.root, _DATA)
            before = _attempts(ledger_db)
            with _touched_while_verified(_path(store, ref), times) as left:
                assert store.store(_DATA) == ref
            # Recorded at once, because the file was there before, and by this module: the two-phase protocol stages nothing.
            (entry,) = store._ledger.staging.naming([ref])
            assert left == [0] and entry.registered and _attempts(ledger_db) - before == {entry.sealed.attempt_id}
            assert second.store(_DATA) == ref
            _publish(second, peer, ref, "two")
            _publish(store, token, ref, "one")
            self._shared(ledger_db, ref)
            assert store.retrieve(ref) == second.retrieve(ref) == _DATA

    @pytest.mark.parametrize("check", ["hold", "registration", "read", "bounded read"])
    def test_every_check_verifies_again_a_file_whose_time_changes_while_it_is_verified(
        self, ledger_db: LandscapeDB, tmp_path: Path, check: str
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        seal = _seal(store, ref)
        path = _path(store, ref)
        if "read" not in check:
            # The staged identity is stale, so the check itself verifies the file again.
            os.utime(path, (time() - 600, time() - 600))
        # The file changes its time during the next hash: the check's own, or the read's.
        with _touched_while_verified(path) as left:
            if check == "hold":
                store._ledger._check_hold(seal)
            elif check == "registration":
                _publish(store, token, ref)
            elif check == "read":
                assert store.retrieve(ref) == _DATA
            else:
                assert store.retrieve_bounded(ref, max_bytes=len(_DATA)) == _DATA
        assert left == [0]
        if check != "registration":
            assert _all(ledger_db, payload_claims_table) == []
            _publish(store, token, ref)
        assert seal_ids(ledger_db, ref) == [seal.attempt_id]
        assert store.retrieve(ref) == _DATA

    def test_a_file_that_keeps_changing_while_it_is_verified_is_refused_inside_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        os.utime(_path(store, ref), (time() - 600, time() - 600))
        started = monotonic()
        with (
            _touched_while_verified(_path(store, ref), 10**9),
            pytest.raises(inline.PayloadRegistrationRace, match="file changed"),
            _leading(store, token) as conn,
        ):
            publication.publish_on(conn)
        assert monotonic() - started < 30
        assert _all(ledger_db, payload_claims_table) == []

    @pytest.mark.parametrize("writers", [2, 3])
    @pytest.mark.parametrize("kind", ["threads", "processes"])
    def test_writers_that_stage_the_same_old_leftover_at_once_all_publish(
        self, ledger_db: LandscapeDB, tmp_path: Path, writers: int, kind: str
    ) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        # Large enough that the writers' hashes overlap each other's refresh of the file's time.
        data = os.urandom(1024) * 8192
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        names = [f"writer-{index}" for index in range(writers)]
        for attempt in range(3):
            payload = data + bytes([attempt])
            ref = _leftover(store.binding.root, payload)
            if kind == "threads":
                gate: Any = Barrier(writers)
                with ThreadPoolExecutor(writers) as pool:
                    work = [pool.submit(_stage_and_publish, url, tmp_path, f"{name}-{attempt}", payload, gate) for name in names]
                    for item in work:
                        item.result(180)
            else:
                context = multiprocessing.get_context("spawn")
                gate = context.Barrier(writers)
                spawned = [
                    context.Process(target=_stage_and_publish, args=(url, tmp_path, f"{name}-{attempt}", payload, gate)) for name in names
                ]
                for process in spawned:
                    process.start()
                for process in spawned:
                    process.join(timeout=180)
                assert [process.exitcode for process in spawned] == [0] * writers
            assert _digest_state(ledger_db, ref) == [("ACTIVE", 1, ref, 1)]
            claims = [row for row in _all(ledger_db, payload_claims_table) if row.sha256 == ref and row.state == "SEALED"]
            assert sorted(row.holder_id for row in claims) == sorted(f"{name}-{attempt}" for name in names)
            assert list(store.binding.root.rglob(".*.tmp")) == []

    def test_a_commit_taken_for_a_rollback_is_found_by_the_read_under_the_lock(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        refs = [store.store(payload) for payload in (b"unknown one", b"unknown two", b"unknown three")]
        for index, ref in enumerate(refs):
            _publish(store, token, ref, f"first-{index}")
        attempts = _attempts(ledger_db)
        # What a read that could not yet see the commit leaves behind: staged, with no transaction to ask.
        entries = [store._ledger.staging.find(_seal(store, ref).attempt_id) for ref in refs]
        for entry in entries:
            assert entry is not None
            entry.registered, entry.pending = False, None
        publications = [_prepare(store, ref, f"second-{index}") for index, ref in enumerate(refs)]
        with _leading(store, token) as conn:
            for publication in publications:
                publication.publish_on(conn)
        assert _attempts(ledger_db) == attempts
        assert all(entry is not None and entry.registered for entry in entries)
        for ref in refs:
            assert seal_ids(ledger_db, ref) == [_seal(store, ref).attempt_id]

    def test_a_member_seal_staged_before_a_takeover_is_refused_everywhere(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, writer, member = _writers(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = writer.store(b"prior epoch")
        publication = _prepare(writer, ref)
        expire_leader_seat(ledger_db, _RUN)
        RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=80, entry_point="resume", payload_binding=writer.binding
        )
        taken = _attempts(ledger_db)
        with pytest.raises(PayloadLedgerError):
            writer.retrieve(ref)
        with (
            pytest.raises((PayloadLedgerError, RunMembershipLostError)),
            fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn,
        ):
            publication.publish_on(conn)
        with pytest.raises(PayloadLedgerError):
            writer.store(b"stale")
        assert _attempts(ledger_db) == taken and _seal(writer, ref).attempt_id not in taken - before

    def test_no_witness_of_a_digest_can_exist_without_its_digest_row(self, ledger_db: LandscapeDB) -> None:
        """Registration of a new digest reads no witness tables: the schema leaves none to find.

        The witnesses are the ones the protection count itself consults. Each of
        them reaches ``payload_digests`` through enforced foreign keys on the digest.
        """
        assert _unanchored(protection._source_probes("namespace", "digest")) == []
        # A witness on a table with no such chain is noticed.
        loose = select(payload_work_table.c.work_id).where(payload_work_table.c.work_id == "digest")
        assert _unanchored((("loose", loose),)) == ["loose"]
        assert _unanchored((("empty", select(payload_digests_table.c.sha256)),)) == ["empty"]
        if ledger_db.engine.dialect.name != "sqlite":
            return
        # SQLite enforces foreign keys per connection. Every way to a Landscape connection has them on.
        with ledger_db.write_connection() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        with ledger_db.read_only_connection() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        with begin_write(ledger_db.engine) as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        with ledger_db.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        with _another_process(ledger_db) as other, other.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1

    @pytest.mark.timing_sensitive
    def test_a_registration_of_its_own_outlasts_a_short_database_stall(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, _ = _writers(ledger_db, tmp_path)
        ref = leader.store(b"shared between writers")
        ready = Event()

        def hold() -> None:
            with _another_process(ledger_db) as other, other.write_connection() as conn:
                conn.execute(select(payload_namespaces_table).with_for_update())
                ready.set()
                # Longer than one lock wait, so the registration must ask again, and well inside its budget.
                sleep(stalled)

        policy = RunPayloadPolicy()
        stalled = policy.limits.lock_timeout_ms / 1000 + 1.5
        assert stalled < policy.operation_seconds / 2
        with ThreadPoolExecutor(1) as pool:
            stall = pool.submit(hold)
            assert ready.wait(30)
            # The second writer registers the first one's staged attempt before it stages the same digest.
            assert writer.store(b"shared between writers") == ref
            stall.result()
        assert _seal(leader, ref).attempt_id in _attempts(ledger_db)

    def test_a_hold_check_in_one_thread_and_a_commit_in_another_agree(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        seal = _seal(store, ref)
        publication = _prepare(store, ref)
        inserted, read, committed = Event(), Event(), Event()
        reading = inline._outside
        checker = get_ident()

        def owner() -> None:
            with _leading(store, token) as conn:
                publication.publish_on(conn)
                inserted.set()
                assert read.wait(30)
            committed.set()

        def paused(*args: Any) -> Any:
            view = reading(*args)
            if get_ident() != checker and not committed.is_set():
                # This thread has read while the other thread's transaction was open. Let it commit, then go on.
                read.set()
                assert committed.wait(30)
            return view

        def check() -> None:
            assert inserted.wait(30)
            store._ledger._check_hold(seal)

        with patch.object(inline, "_outside", paused), ThreadPoolExecutor(2) as pool:
            first, second = pool.submit(owner), pool.submit(check)
            second.result(60)
            first.result(60)
        attempts = _attempts(ledger_db)
        _publish(store, token, ref, "two")
        assert _attempts(ledger_db) == attempts and seal.attempt_id in attempts

    def test_a_file_replaced_by_an_identical_install_is_read_under_its_unregistered_seal(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        path = _path(store, ref)
        path.unlink()
        path.write_bytes(_DATA)
        assert store.retrieve(ref) == _DATA
        assert _all(ledger_db, payload_claims_table) == []
        _publish(store, token, ref)
        assert store.retrieve(ref) == _DATA

    @pytest.mark.parametrize("stop", _STOPS)
    @pytest.mark.parametrize("staged_first", [True, False])
    def test_an_inline_writer_and_a_protocol_writer_of_the_same_new_payloads_both_register(
        self, ledger_db: LandscapeDB, tmp_path: Path, stop: str, staged_first: bool
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        payloads = (b"mixed one", b"mixed two", b"mixed three")
        keys = [sha256(payload).hexdigest() for payload in payloads]
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            refs = [store.store(payload) for payload in payloads] if staged_first else []
            # The protocol writer takes the first two digests; the third stays this writer's alone.
            with _protocol(second._ledger, payloads[:2], stop) as finish:
                if not staged_first:
                    refs = [store.store(payload) for payload in payloads]
                publications = [_prepare(store, ref, f"mixed-{index}") for index, ref in enumerate(refs)]
                with _leading(store, token) as conn:
                    for publication in publications:
                        publication.publish_on(conn)
                sealed = finish()
            assert (sealed is not None) == (stop in ("claimed", "written", "sealed"))
            assert refs == keys
            # One record per digest, each with its own digest as the first-install receipt.
            assert _digest_rows(ledger_db, keys) == {key: ("ACTIVE", 1, key, 1) for key in keys}
            if sealed is not None:
                assert sorted((member.sha256, member.byte_receipt) for member in sealed.members) == sorted((key, key) for key in keys[:2])
            for index, key in enumerate(keys):
                assert _holders(ledger_db, key) == ({_RUN, "second"} if sealed is not None and index < 2 else {_RUN})
            receipts = [(row.sha256, row.byte_receipt) for row in _all(ledger_db, payload_acquisitions_table) if row.sha256 in keys]
            assert all(receipt in (None, key) for key, receipt in receipts)
            assert list(store.binding.root.rglob(".*.tmp")) == []
            for ref, payload in zip(refs, payloads, strict=True):
                assert store.retrieve(ref) == payload
                if sealed is not None and payload in payloads[:2]:
                    assert second._ledger.read_held(sealed, ref) == payload

    def test_more_payloads_than_one_bind_page_join_what_protocol_writers_left_in_every_state(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        payloads = tuple(f"paged {index}".encode() for index in range(126))
        keys = [sha256(payload).hexdigest() for payload in payloads]
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            refs = [store.store(payload) for payload in payloads]
            # Three payloads per protocol attempt, the stops in turn; every seventh trio is left to this writer alone.
            outcome: dict[str, bool] = {}
            waiting: list[tuple[int, Any]] = []
            with ExitStack() as paused:
                for index in range(0, len(payloads), 3):
                    stop = (*_STOPS, None)[(index // 3) % 7]
                    if stop is None:
                        continue
                    finish = paused.enter_context(_protocol(second._ledger, payloads[index : index + 3], stop))
                    if stop in ("claimed", "written"):
                        # These writers stay where they are until this writer has published.
                        waiting.append((index, finish))
                        continue
                    sealed = finish()
                    outcome.update(dict.fromkeys(keys[index : index + 3], sealed is not None))
                publications = [_prepare(store, ref, f"paged-{index}") for index, ref in enumerate(refs)]
                with _leading(store, token) as conn:
                    for publication in publications:
                        publication.publish_on(conn)
                for index, finish in waiting:
                    outcome.update(dict.fromkeys(keys[index : index + 3], finish() is not None))
            assert sorted(outcome.values()).count(True) == 54 and len(outcome) == 108
            assert _digest_rows(ledger_db, keys) == {key: ("ACTIVE", 1, key, 1) for key in keys}
            claims = _all(ledger_db, payload_claims_table)
            for key in keys:
                held = {row.holder_id for row in claims if row.sha256 == key and row.state == "SEALED" and row.protection_ended_by is None}
                assert held == ({_RUN, "second"} if key in outcome and outcome[key] else {_RUN}), key
            for ref, payload in zip(refs, payloads, strict=True):
                assert store.retrieve(ref) == payload

    def test_one_publication_of_more_payloads_than_one_bind_page_joins_what_protocol_writers_left(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        payloads = tuple(f"one publication {index}".encode() for index in range(126))
        keys = [sha256(payload).hexdigest() for payload in payloads]
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            refs = [store.store(payload) for payload in payloads]
            outcome: dict[str, bool] = {}
            waiting: list[tuple[int, Any]] = []
            with ExitStack() as paused:
                for index in range(0, len(payloads), 3):
                    stop = (*_STOPS, None)[(index // 3) % 7]
                    if stop is None:
                        continue
                    finish = paused.enter_context(_protocol(second._ledger, payloads[index : index + 3], stop))
                    if stop in ("claimed", "written"):
                        waiting.append((index, finish))
                        continue
                    outcome.update(dict.fromkeys(keys[index : index + 3], finish() is not None))
                # One publication names all 126, so one read and one registration carry them together.
                roles = tuple(PayloadAssociation(f"field-{index}", ref, True) for index, ref in enumerate(refs))
                publication = store.prepare(roles, operation_id="op-all", publication_id="pub-all", owner_table="rows", owner_key="all")
                with _leading(store, token) as conn:
                    publication.publish_on(conn)
                for index, finish in waiting:
                    outcome.update(dict.fromkeys(keys[index : index + 3], finish() is not None))
            assert sorted(outcome.values()).count(True) == 54 and len(outcome) == 108
            assert _digest_rows(ledger_db, keys) == {key: ("ACTIVE", 1, key, 1) for key in keys}
            for key in keys:
                assert _holders(ledger_db, key) == ({_RUN, "second"} if outcome.get(key) else {_RUN}), key
            for ref, payload in zip(refs, payloads, strict=True):
                assert store.retrieve(ref) == payload

    # ------------------------------------------------------------ an orderly end

    def test_an_orderly_end_registers_everything_this_process_staged_for_the_run_and_nothing_else(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        leader, writer, _member = _writers(ledger_db, tmp_path)
        other, _ = _leader(ledger_db, tmp_path, run_id="goes-on")
        # More single attempts than one bind page, one attempt of three payloads, and a member's own.
        singles = [leader.store(f"single {index}".encode()) for index in range(126)]
        trio = leader._ledger.acquire_many(supplied=(b"trio a", b"trio b", b"trio c"), adopt=(), deadline=monotonic() + 30, deferred=True)
        members = [writer.store(f"member {index}".encode()) for index in range(3)]
        theirs = [other.store(f"other run {index}".encode()) for index in range(3)]
        # A seal on a payload that is registered already installs nothing, so the end has nothing to register for it.
        registered = leader.store(b"registered before")
        token = leader.authority.token
        assert token is not None
        _publish(leader, token, registered)
        unused = _seal(writer, writer.store(b"registered before"))
        # One file changed after it was staged: its attempt cannot register and is forgotten.
        changed = singles[7]
        path = _path(leader, changed)
        path.chmod(0o600)
        path.write_bytes(b"X" * len(b"single 7"))
        expected = {*singles, *(member.sha256 for member in trio.members), *members} - {changed}
        assert _digest_rows(ledger_db, [*expected, changed, *theirs]) == {}

        assert leader.settle_staged() == (len(expected) - 2, 1)
        assert unused.attempt_id not in _attempts(ledger_db)
        assert _digest_rows(ledger_db, [*expected, changed, *theirs]) == {key: ("ACTIVE", 1, key, 1) for key in expected}
        for key in expected:
            assert _holders(ledger_db, key) == {_RUN}, key
        claims = [row for row in _all(ledger_db, payload_claims_table) if row.sha256 in {member.sha256 for member in trio.members}]
        assert {row.attempt_id for row in claims} == {trio.attempt_id} and len(claims) == 3
        # Nothing is left to do, for either writer of the run. The other run registers its own.
        assert leader.settle_staged() == (0, 0) and writer.settle_staged() == (0, 0)
        assert other.settle_staged() == (3, 0)
        for key in theirs:
            assert _holders(ledger_db, key) == {"goes-on"}

    def test_an_orderly_end_reads_once_per_page_what_a_transaction_left_undecided(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        other, other_token = _leader(ledger_db, tmp_path, run_id="goes-on")
        # 110 publications committed and three rolled back, none of them looked at since.
        committed = [store.store(f"committed {index}".encode()) for index in range(110)]
        publications = [_prepare(store, ref, f"c{index}") for index, ref in enumerate(committed)]
        with _leading(store, token) as conn:
            for publication in publications:
                publication.publish_on(conn)
        lost = [store.store(f"rolled back {index}".encode()) for index in range(3)]
        undone = [_prepare(store, ref, f"r{index}") for index, ref in enumerate(lost)]
        with pytest.raises(ZeroDivisionError), _leading(store, token) as conn:
            for publication in undone:
                publication.publish_on(conn)
            raise ZeroDivisionError
        theirs = other.store(b"committed by the other run")
        _publish(other, other_token, theirs)
        entries = [store._ledger.staging.find(_seal(store, ref).attempt_id) for ref in (*committed, *lost)]
        assert all(entry is not None and entry.undecided for entry in entries)
        assert _digest_rows(ledger_db, lost) == {}
        with (
            patch.object(inline, "_outside", wraps=inline._outside) as reads,
            patch.object(inline, "settle", wraps=inline.settle) as settled,
        ):
            assert store.settle_staged() == (3, 0)
        # 113 digests are two pages. Only the three whose transaction was rolled back need one of their own.
        assert reads.call_count == 2 and settled.call_count == 3
        assert all(entry is not None and entry.registered and entry.pending is None for entry in entries)
        assert _digest_rows(ledger_db, [*committed, *lost]) == {key: ("ACTIVE", 1, key, 1) for key in (*committed, *lost)}
        for key in (*committed, *lost):
            assert _holders(ledger_db, key) == {_RUN}
        with patch.object(inline, "_outside", wraps=inline._outside) as reads:
            assert store.settle_staged() == (0, 0)
        assert reads.call_count == 0

    def test_only_a_member_that_joins_another_writers_install_costs_a_digest_transition(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        sent, inside = [0], [0]
        transition = inline.transition_digest

        def count(conn: object, cursor: object, statement: object, parameters: object, context: object, many: object) -> None:
            sent[0] += 1

        def counted(*args: Any, **named: Any) -> DigestVersion:
            before = sent[0]
            version = transition(*args, **named)
            inside[0] += sent[0] - before
            return version

        def published(name: str, payloads: tuple[bytes, ...], joined: int, second: RunPayloadStore) -> tuple[int, int, int]:
            refs = [store.store(payload) for payload in payloads]
            if joined:
                # The other writer claimed these and went no further.
                with _protocol(second._ledger, payloads[:joined], "killed_claimed") as finish:
                    assert finish() is None
            roles = tuple(PayloadAssociation(f"field-{index}", ref, True) for index, ref in enumerate(refs))
            publication = store.prepare(roles, operation_id=f"op-{name}", publication_id=f"pub-{name}", owner_table="rows", owner_key=name)
            with patch.object(inline, "transition_digest", wraps=counted) as transitions:
                event.listen(ledger_db.engine, "before_cursor_execute", count)
                try:
                    start, within = sent[0], inside[0]
                    with _leading(store, token) as conn:
                        publication.publish_on(conn)
                    transitions_sent = inside[0] - within
                    others_sent = sent[0] - start - transitions_sent
                finally:
                    event.remove(ledger_db.engine, "before_cursor_execute", count)
            keys = [sha256(payload).hexdigest() for payload in payloads]
            assert _digest_rows(ledger_db, keys) == {key: ("ACTIVE", 1, key, 1) for key in keys}
            return transitions.call_count, transitions_sent, others_sent

        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            plain = published("plain", tuple(f"plain {index}".encode() for index in range(6)), 0, second)
            fewer = published("fewer", tuple(f"fewer {index}".encode() for index in range(6)), 2, second)
            mixed = published("mixed", tuple(f"mixed {index}".encode() for index in range(6)), 4, second)
        assert (plain[0], fewer[0], mixed[0]) == (0, 2, 4)
        assert (plain[1], fewer[1], mixed[1]) == (0, 2 * _JOIN_STATEMENTS, 4 * _JOIN_STATEMENTS), (plain, fewer, mixed)
        # Everything else is sent once for the page, however many of its members join.
        assert plain[2] == fewer[2] == mixed[2], (plain, fewer, mixed)

    def test_first_installs_that_lost_their_protection_after_staging_are_protected_again(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        payloads = (b"kept by another writer", b"left by another writer", b"left by another writer too", b"this writer alone")
        keys = [sha256(payload).hexdigest() for payload in payloads]
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            refs = [store.store(payload) for payload in payloads]
            for payload in payloads[:3]:
                second._ledger.acquire(payload, deadline=monotonic() + 30, deferred=False)
            _drop_triggers(ledger_db, payload_digests_table)
            # Test-only: two of the three rows as they stand once their last protecting claim has ended.
            with ledger_db.write_connection() as conn:
                conn.execute(payload_digests_table.update().where(payload_digests_table.c.sha256.in_(keys[1:3])).values(protection_hint=0))
            roles = tuple(PayloadAssociation(f"field-{index}", ref, True) for index, ref in enumerate(refs))
            publication = store.prepare(roles, operation_id="op-all", publication_id="pub-all", owner_table="rows", owner_key="all")
            with _leading(store, token) as conn:
                publication.publish_on(conn)
            assert _digest_rows(ledger_db, keys) == {key: ("ACTIVE", 1, key, 1) for key in keys}
            for key in keys:
                assert _RUN in _holders(ledger_db, key)
            for ref, payload in zip(refs, payloads, strict=True):
                assert store.retrieve(ref) == payload

    def test_a_digest_that_is_not_the_first_install_after_staging_is_refused_whole_and_the_retry_completes(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        with _another_process(ledger_db) as other:
            context = staged(other, tmp_path, run_id="second")
            second = context.activate(token=promoted(context))
            ref = store.store(_DATA)
            second._ledger.acquire(_DATA, deadline=monotonic() + 30, deferred=False)
            _drop_triggers(ledger_db, payload_digests_table)
            _drop_triggers(ledger_db, payload_acquisitions_table)
            # Test-only: another receipt stands for an install that is not the first one.
            with ledger_db.write_connection() as conn:
                conn.execute(payload_digests_table.update().values(byte_receipt="f" * 32))
                conn.execute(payload_acquisitions_table.update().values(byte_receipt="f" * 32))
            before = _attempts(ledger_db)
            publication = _prepare(store, ref)
            with pytest.raises(inline.PayloadRegistrationRace, match="digest changed"), _leading(store, token) as conn:
                publication.publish_on(conn)
            assert _attempts(ledger_db) == before
            assert [row for row in _all(ledger_db, payload_publications_table) if row.owner_key == "one"] == []
            # Acquire again: the digest is registered now, so this RUN adds its own claim on the same bytes.
            assert store.store(_DATA) == ref
            _publish(store, token, ref)
            assert _holders(ledger_db, ref) == {_RUN, "second"}
            assert store.retrieve(ref) == _DATA

    @pytest.mark.parametrize("fault", ["write", "sync"])
    def test_an_install_that_fails_part_way_leaves_no_temp_file(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        store, token = _leader(ledger_db, tmp_path)
        shard = store.binding.root / _KEY[:2]
        write, sync = os.write, os.fsync

        def half(fd: int, data: Any) -> int:
            if bytes(data) == _DATA:
                return write(fd, data[:5])
            if bytes(data) == _DATA[5:]:
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(fd, data)

        def unsynced(fd: int) -> None:
            if any(shard.glob(".*.tmp")):
                raise OSError(errno.EIO, "Input/output error")
            sync(fd)

        failing = patch.object(os, "write", half) if fault == "write" else patch.object(os, "fsync", unsynced)
        with failing, pytest.raises(files.PayloadUnavailableError) as refused:
            store.store(_DATA)
        cause = refused.value.__cause__
        assert isinstance(cause, OSError) and cause.errno == (errno.ENOSPC if fault == "write" else errno.EIO)
        assert list(shard.iterdir()) == []
        assert store._ledger.staging.naming([_KEY]) == []
        ref = store.store(_DATA)
        _publish(store, token, ref)
        assert store.retrieve(ref) == _DATA

    def test_an_install_never_removes_a_temp_file_it_did_not_create(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        shard = store.binding.root / _KEY[:2]
        shard.mkdir(mode=0o700)
        ids = iter(["a" * 32, "b" * 32])
        other = shard / f".{_KEY}.{'b' * 32}.tmp"
        other.write_bytes(b"another writer")
        with patch.object(inline, "uuid4", lambda: UUID(next(ids))), pytest.raises(files.PayloadUnavailableError) as refused:
            store.store(_DATA)
        assert isinstance(refused.value.__cause__, FileExistsError)
        assert other.read_bytes() == b"another writer"
        assert [entry.name for entry in shard.iterdir()] == [other.name]

    @pytest.mark.parametrize("change", ["other bytes", "removed"])
    def test_a_file_that_changed_after_staging_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path, change: str) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        path = _path(store, ref)
        path.unlink()
        if change == "other bytes":
            path.write_bytes(_DATA[::-1])
        with pytest.raises(inline.PayloadRegistrationRace), _leading(store, token) as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before
        with pytest.raises(PayloadAttemptError, match=f"removed or changed after this run stored it .payload {ref}"):
            _prepare(store, ref, "two")

    @pytest.mark.parametrize("route", ["inline", "two-phase"])
    def test_storing_content_whose_removal_stopped_says_what_the_operator_can_do(
        self, ledger_db: LandscapeDB, tmp_path: Path, route: str
    ) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        data = b"content under removal"
        ref = being_removed(ledger_db, store, data)
        started = monotonic()
        with pytest.raises(PayloadAttemptError) as refused:
            store._ledger.acquire(data, deadline=monotonic() + 0.4, deferred=route == "inline")
        waited = monotonic() - started
        # One owner of the wait for both routes. Its message stands alone: the refusal of the last try is not shown with it.
        assert type(refused.value) is PayloadAttemptError
        assert refused.value.__cause__ is None and refused.value.__suppress_context__
        assert refused.value.args == (REMOVAL_STOPPED,)
        text = str(refused.value)
        assert ref not in text and data.decode() not in text and str(tmp_path) not in text and "/" not in text
        assert 0.3 < waited < 5
        with ledger_db.read_only_connection() as conn:
            assert (
                conn.execute(select(payload_digests_table.c.state).where(payload_digests_table.c.sha256 == ref)).scalar_one() == "DELETING"
            )

    @pytest.mark.parametrize("committed", [True, False], ids=["reply-lost", "commit-failed"])
    def test_a_registration_whose_commit_answer_is_lost_is_decided_by_its_claims(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        ledger, entry = store._ledger, store._ledger.staging.find(_seal(store, ref).attempt_id)
        assert entry is not None
        commit = ledger_db.engine.dialect.do_commit
        failed: list[bool] = []

        def lose_the_answer(raw: Any) -> None:
            if registrations.call_count != 1 or failed:
                commit(raw)
                return
            failed.append(True)
            if committed:
                commit(raw)
            raise OperationalError("COMMIT", {}, ConnectionResetError("reply lost"), connection_invalidated=True)

        monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", lose_the_answer)
        with patch.object(inline, "_register_on", wraps=inline._register_on) as registrations:
            if committed:
                assert inline.settle(ledger, entry, deadline=monotonic() + 20)
            else:
                with pytest.raises(PayloadCommitUnknown):
                    inline.settle(ledger, entry, deadline=monotonic() + 20)
        # A commit that was sent is never sent again.
        assert failed == [True] and registrations.call_count == 1
        assert entry.registered is committed
        assert _digest_rows(ledger_db, [ref]) == ({ref: ("ACTIVE", 1, ref, 1)} if committed else {})
        # What was rolled back is still staged, and the next registration writes it.
        assert inline.settle(ledger, entry, deadline=monotonic() + 20) and entry.registered
        assert _digest_rows(ledger_db, [ref]) == {ref: ("ACTIVE", 1, ref, 1)}

    def test_a_freeze_after_staging_is_refused_and_a_freeze_before_it_is_waited_out(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        with ledger_db.write_connection() as conn:
            _freeze(conn, store.binding, ref, 1)
        with pytest.raises(inline.PayloadRegistrationRace), _leading(store, token) as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before
        # While the freeze stands and nobody works on it, a new acquisition waits for one budget and then names the command.
        started = monotonic()
        with pytest.raises(PayloadAttemptError, match="Run `elspeth --managed purge` again"):
            store._ledger.acquire(_DATA, deadline=monotonic() + 0.4, deferred=True)
        assert 0.3 < monotonic() - started < 5

        def release() -> None:
            sleep(0.3)
            with ledger_db.write_connection() as conn:
                conn.execute(payload_members_table.delete().where(payload_members_table.c.sha256 == ref))
                conn.execute(payload_work_table.delete().where(payload_work_table.c.seed_sha256 == ref))

        _drop_triggers(ledger_db, payload_members_table)
        _drop_triggers(ledger_db, payload_work_table)
        with ThreadPoolExecutor(max_workers=1) as pool:
            done = pool.submit(release)
            try:
                assert store.store(_DATA) == ref
            finally:
                done.result()
        _publish(store, token, ref)
        assert store.retrieve(ref) == _DATA

    @pytest.mark.parametrize("moment", ["after staging", "before the claim", "before every claim"])
    def test_a_purge_never_ends_a_run_that_supplies_the_bytes_of_an_expired_holder(
        self, ledger_db: LandscapeDB, tmp_path: Path, moment: str
    ) -> None:
        # Another holder protects the digest when this RUN acquires it, then retires, and the purge runs.
        earlier = staged(ledger_db, tmp_path)
        ref = earlier.store.store(_DATA)
        binding = earlier.store.binding
        path = binding.root / ref[:2] / ref
        context = staged(ledger_db, tmp_path, run_id="consumer")
        store = context.activate(token=(token := promoted(context)))
        removed: list[int] = []
        settle = inline._settle

        def purge() -> None:
            earlier.retire_staging()
            # The holder stands for an expired run, whose content purge takes whatever runs are live.
            with patch.object(closure, "oldest_live_start_on", return_value=None):
                removed.append(_execute(ledger_db, binding).physical_removals)

        def purge_first(*args: Any) -> None:
            if not removed:
                purge()
            settle(*args)

        if moment == "after staging":
            assert store.store(_DATA) == ref
            # The claim is committed before the owner relies on the bytes, so the purge leaves them.
            assert _holders(ledger_db, ref) == {_RUN, "consumer"}
            purge()
            assert removed == [0]
        elif moment == "before the claim":
            with patch.object(inline, "_settle", purge_first):
                assert store.store(_DATA) == ref
            # The bytes were at hand, so they are stored again as a new incarnation.
            assert removed == [1]
            assert _seal(store, ref).members[0].incarnation == 2
        else:
            # A row that keeps changing ends inside the budget, with nothing recorded for this RUN.
            before = _attempts(ledger_db)
            with patch.object(inline, "_settle", side_effect=inline.PayloadRegistrationRace("injected")):
                started = monotonic()
                with pytest.raises(inline.PayloadRegistrationRace):
                    store._ledger.acquire(_DATA, deadline=monotonic() + 0.4, deferred=True)
                assert 0.3 < monotonic() - started < 5
            assert _attempts(ledger_db) == before
            return
        assert path.read_bytes() == _DATA
        assert _holders(ledger_db, ref) == {"consumer"}
        _publish(store, token, ref)
        assert store.retrieve(ref) == _DATA
        assert _execute(ledger_db, binding).physical_removals == 0 and path.read_bytes() == _DATA

    def test_authority_that_ends_before_the_claim_on_anothers_payload_gets_the_protocols_refusal(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        other = staged(ledger_db, tmp_path, run_id="other")
        ref = other.store.store(_DATA)
        store, _ = _leader(ledger_db, tmp_path)
        settle = inline._settle

        def lose_the_seat(*args: Any) -> None:
            expire_leader_seat(ledger_db, _RUN)
            RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
                run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=store.binding
            )
            settle(*args)

        with patch.object(inline, "_settle", lose_the_seat), pytest.raises(RunLeadershipLostError):
            store.store(_DATA)
        assert _holders(ledger_db, ref) == {"other"}
        assert list(store._ledger.staging.entries) == []

    def test_takeover_between_staging_and_registration_registers_nothing(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        ref = store.store(_DATA)
        publication = _prepare(store, ref)
        expire_leader_seat(ledger_db, _RUN)
        successor = RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=store.binding
        )
        with pytest.raises(RunLeadershipLostError), _leading(store, token) as conn:
            publication.publish_on(conn)
        with pytest.raises(PayloadLedgerError), ledger_db.write_connection() as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before
        resumed = RunPayloadStore.resume(ledger_db, binding=store.binding, token=successor)
        assert resumed.store(_DATA) == ref
        _publish(resumed, successor, ref)
        assert resumed.retrieve(ref) == _DATA
        assert {row.worker_id for row in _all(ledger_db, payload_attempts_table) if row.attempt_id not in before} == {successor.worker_id}

    # ------------------------------------------------------------ one process, several writers

    def test_a_seal_is_accepted_only_from_the_writer_that_staged_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        token = leader.authority.token
        assert token is not None
        before = _attempts(ledger_db)
        ref = leader.store(_DATA)
        sealed, foreign = _seal(leader, ref), _prepare(leader, ref).receipt
        with pytest.raises(PayloadAttemptError):
            writer._ledger._check_hold(sealed)
        with (
            pytest.raises(PayloadAuthorityError, match="another writer"),
            fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn,
        ):
            inline.decide_on(conn, writer._ledger, (sealed,), (foreign,))
        assert _attempts(ledger_db) == before

    def test_a_staged_payload_is_registered_before_another_writer_of_this_process_acquires_it(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        leader, writer, member = _writers(ledger_db, tmp_path)
        token = leader.authority.token
        assert token is not None
        before = _attempts(ledger_db)
        ref = leader.store(_DATA)
        first = _seal(leader, ref)
        # A claimed item of the same worker adopts the digest: the leader's attempt is registered first, under the leader's seat.
        item = _claimed_item(ledger_db, token.membership)
        scoped = for_claim(leader, member_token=token.membership, work_item=item)
        adopted = scoped.adopt(ref)
        assert _attempts(ledger_db) == before | {first.attempt_id}
        (attempt,) = [row for row in _all(ledger_db, payload_attempts_table) if row.attempt_id == first.attempt_id]
        assert (attempt.worker_id, attempt.seat_epoch) == (token.worker_id, token.leader_epoch)
        # Another worker's writer supplies the same bytes: the item's attempt is registered before it stages.
        assert writer.store(_DATA) == ref
        assert _attempts(ledger_db) == before | {first.attempt_id, adopted.attempt_id}
        _publish(leader, token, ref)
        publication = _prepare(writer, ref, "member")
        with fenced_member_transaction(ledger_db.engine, member_token=member, verb="payload_test") as conn:
            publication.publish_on(conn)
        assert _attempts(ledger_db) == before | {first.attempt_id, adopted.attempt_id, _seal(writer, ref).attempt_id}
        assert writer.retrieve(ref) == leader.retrieve(ref) == scoped.retrieve(ref) == _DATA

    def test_a_staged_payload_has_a_claim_of_its_own_only_where_retention_could_remove_the_file(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        # No digest row: retention has nothing to act on, and the read is checked against the staged file.
        ref = store.store(_DATA)
        assert store.retrieve(ref) == _DATA and _attempts(ledger_db) == before
        # Other bytes take the name while it is being read: the name no longer holds what was staged.
        reading = files.read_held

        def replaced_during_read(*args: Any, **kwargs: Any) -> bytes:
            content = reading(*args, **kwargs)
            _path(store, ref).unlink()
            _path(store, ref).write_bytes(_DATA[::-1])
            return content

        with patch.object(files, "read_held", replaced_during_read), pytest.raises(PayloadAttemptError):
            store.retrieve(ref)
        with pytest.raises(PayloadAttemptError):
            store.retrieve(ref)
        assert _attempts(ledger_db) == before and _all(ledger_db, payload_quarantine_table) == []
        # A registered claim of this RUN: another writer's staged seal on the digest reads under it.
        mine = store.store(b"mine")
        _publish(store, token, mine)
        registered = _attempts(ledger_db)
        cold = RunPayloadStore.resume(ledger_db, binding=store.binding, token=token)
        cold.adopt(mine)
        assert cold.retrieve(mine) == b"mine" and _attempts(ledger_db) == registered
        # A digest only another holder protects: this RUN's claim is committed before its bytes are read.
        other = staged(ledger_db, tmp_path, run_id="other")
        theirs = other.store.store(b"theirs")
        registered = _attempts(ledger_db)
        assert store.store(b"theirs") == theirs
        assert _attempts(ledger_db) == registered | {_seal(store, theirs).attempt_id}
        assert store.retrieve(theirs) == b"theirs"
        assert _attempts(ledger_db) == registered | {_seal(store, theirs).attempt_id}
        (claim,) = [row for row in _all(ledger_db, payload_claims_table) if row.sha256 == theirs and row.holder_id == _RUN]
        assert claim.state == "SEALED" and claim.protection_ended_by is None

    def test_a_page_of_payloads_is_staged_with_one_read_and_as_each_would_be_alone(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """An output write holds the payloads of all its rows. Each keeps an attempt of its own."""
        store, token = _leader(ledger_db, tmp_path)
        contents = {sha256(data).hexdigest(): data for data in (f"payload {index}".encode() for index in range(230))}
        published, staged_before, theirs, leftover, *new = list(contents)
        _publish(store, token, store.store(contents[published]))
        first = _seal(store, store.store(contents[staged_before]))
        assert staged(ledger_db, tmp_path, run_id="other").store.store(contents[theirs]) == theirs
        assert _leftover(store.binding.root, contents[leftover]) == leftover
        before = _attempts(ledger_db)
        with (
            patch.object(inline, "_outside", wraps=inline._outside) as reads,
            patch.object(inline, "_settle", wraps=inline._settle) as transactions,
            patch.object(LedgerStore, "acquire", autospec=True, side_effect=LedgerStore.acquire) as alone,
        ):
            holds = _holds(store, contents)
        # A read for each page, and two more for the payload with an earlier attempt that no claim backs yet.
        assert [len(call.args[1]) for call in reads.call_args_list if len(call.args[1]) > 1] == [100, 100, 30]
        assert [call.args[1] for call in alone.call_args_list] == [contents[staged_before]]
        seals = {key: hold.sealed for key, hold in holds.items()}
        assert list(seals) == list(contents)
        assert all([member.sha256 for member in sealed.members] == [key] for key, sealed in seals.items())
        assert len({sealed.attempt_id for sealed in seals.values()}) == len(contents)
        # A file that a removal could still take has its claim already. No other payload has.
        assert _attempts(ledger_db) == before | {first.attempt_id, seals[theirs].attempt_id, seals[leftover].attempt_id}
        assert sum(len(call.args[2]) for call in transactions.call_args_list) == 3
        for key in (published, staged_before, theirs, leftover, new[0], new[-1]):
            _publish(store, token, key, f"row-{key[:8]}")
            assert _seal(store, key) == seals[key] and store.retrieve(key) == contents[key]

    def test_a_page_whose_registration_is_refused_starts_again_one_by_one(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        contents = {sha256(data).hexdigest(): data for data in (b"one", b"two", b"three")}
        exposed, gone, _new = contents
        for key in (exposed, gone):
            _leftover(store.binding.root, contents[key])
        register = inline._register_page

        def after_a_removal(ledger: LedgerStore, page: list[inline.Staged], *, deadline: float) -> bool:
            _path(store, gone).unlink()
            return register(ledger, page, deadline=deadline)

        before = _attempts(ledger_db)
        with patch.object(inline, "_register_page", after_a_removal):
            seals = {key: hold.sealed for key, hold in _holds(store, contents).items()}
        # The payload whose file was removed is written again, and nothing of the refused page is left behind.
        assert _attempts(ledger_db) == before | {seals[exposed].attempt_id}
        assert set(store._ledger.staging.entries) >= {sealed.attempt_id for sealed in seals.values()}
        assert sum(entry.sealed.members[0].sha256 in contents for entry in store._ledger.staging.entries.values()) == 3
        for key, data in contents.items():
            _publish(store, token, key, f"row-{key[:8]}")
            assert store.retrieve(key) == data

    def test_a_page_after_a_takeover_gets_the_refusal_of_one_payload(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        expire_leader_seat(ledger_db, _RUN)
        RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=store.binding
        )
        before = _attempts(ledger_db)
        with pytest.raises(RunLeadershipLostError) as alone:
            store.store(b"one")
        with pytest.raises(RunLeadershipLostError) as paged:
            _holds(store, {sha256(data).hexdigest(): data for data in (b"one", b"two")})
        assert str(paged.value) == str(alone.value)
        assert _attempts(ledger_db) == before and list(store._ledger.staging.entries) == []

    def test_a_page_with_a_payload_under_removal_is_left_to_the_wait_of_one_payload(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        being_removed(ledger_db, store, b"two")
        contents = {sha256(data).hexdigest(): data for data in (b"one", b"two")}
        assert store._ledger.acquire_each([contents], deadline=lambda: monotonic() + 0.4) == {}
        with (
            patch.object(type(store._policy), "deadline", lambda _policy: monotonic() + 0.4),
            pytest.raises(PayloadAttemptError) as refused,
        ):
            _holds(store, contents)
        assert refused.value.args == (REMOVAL_STOPPED,)

    def test_a_page_accepts_only_bytes_under_their_own_digest(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, _ = _leader(ledger_db, tmp_path)
        with pytest.raises(PayloadAttemptError, match="under their own digests"):
            _holds(store, {sha256(b"one").hexdigest(): b"one", sha256(b"three").hexdigest(): b"four"})
        assert not _path(store, sha256(b"one").hexdigest()).exists()

    def test_an_output_write_syncs_each_file_and_each_directory_once_and_only_then_records_a_payload(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        root = store.binding.root
        contents = {sha256(data).hexdigest(): data for data in (f"row {index}".encode() for index in range(230))}
        leftover = _leftover(root, b"left behind")
        # A small map registers attempts during the acquisition, and so does the file that a removal could still take.
        store._ledger.staging.capacity = 40
        steps: list[tuple[str, str]] = []
        sync, rename = os.fsync, os.replace

        def synced(fd: int) -> None:
            sync(fd)
            steps.append(("sync", Path(os.readlink(f"/proc/self/fd/{fd}")).name))

        def renamed(source: str, target: str, **kwargs: Any) -> None:
            rename(source, target, **kwargs)
            steps.append(("rename", target))

        def recorded(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
            if statement.startswith(("INSERT INTO payload_digests", "INSERT INTO payload_claims")):
                steps.append(("record", ""))

        event.listen(ledger_db.engine, "before_cursor_execute", recorded)
        try:
            with patch.object(os, "fsync", synced), patch.object(os, "replace", renamed):
                holds = _holds(store, contents | {leftover: b"left behind"})
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", recorded)
        syncs = Counter(name for kind, name in steps if kind == "sync")
        shards = {key[:2] for key in contents}
        assert sorted(name for kind, name in steps if kind == "rename") == sorted(contents)
        assert sorted(name.split(".")[1] for name in syncs if name.endswith(".tmp")) == sorted(contents)
        # The file that was there already is synced as before, with its own directories.
        assert {
            name: count - (name == leftover[:2]) for name, count in syncs.items() if len(name) == 2 and name in shards
        } == dict.fromkeys(shards, 1)
        assert (syncs[leftover], syncs[root.name]) == (1, 2)
        place = {step: index for index, step in enumerate(steps)}
        for name in (name for name in syncs if name.endswith(".tmp")):
            key = name.split(".")[1]
            assert steps.index(("sync", name)) < place["rename", key] < place["sync", key[:2]]
        records = [index for index, (kind, _) in enumerate(steps) if kind == "record"]
        assert len(records) > 2 and min(records) > max(place["sync", name] for name in (*shards, root.name))
        for key in (leftover, *list(contents)[:3]):
            _publish(store, token, key, f"row-{key[:8]}")
        assert store.retrieve(leftover) == b"left behind" and set(holds) == {*contents, leftover}

    def test_an_output_write_whose_directory_sync_fails_records_nothing_and_the_retry_completes(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        contents = {sha256(data).hexdigest(): data for data in (b"one", b"two", b"three")}
        before = _attempts(ledger_db)
        entries = list(store._ledger.staging.entries)
        sync = os.fsync

        def failing(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "injected")
            sync(fd)

        with patch.object(os, "fsync", failing), pytest.raises(files.PayloadUnavailableError):
            _holds(store, contents)
        assert _attempts(ledger_db) == before and list(store._ledger.staging.entries) == entries
        assert store._ledger.staging.shards.isdisjoint(key[:2] for key in contents)
        _holds(store, contents)
        for key, data in contents.items():
            _publish(store, token, key, f"row-{key[:8]}")
            assert store.retrieve(key) == data

    def test_an_output_write_leaves_a_payload_that_another_writer_staged_meanwhile_to_the_single_acquisition(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        contents = {sha256(data).hexdigest(): data for data in (b"one", b"two", b"three")}
        shared = next(iter(contents))
        sync_shards = inline._sync_shards
        others: list[SealedAttempt] = []

        def meanwhile(*args: Any, **kwargs: Any) -> None:
            assert store.store(contents[shared]) == shared
            others.append(_seal(store, shared))
            sync_shards(*args, **kwargs)

        before = _attempts(ledger_db)
        with patch.object(inline, "_sync_shards", meanwhile):
            holds = _holds(store, contents)
        (other,) = others
        # The other attempt was registered before this one, so one digest never has two unregistered attempts.
        assert holds[shared].sealed.attempt_id != other.attempt_id
        assert other.attempt_id in _attempts(ledger_db) - before
        for key in contents:
            _publish(store, token, key, f"row-{key[:8]}")

    @pytest.mark.timing_sensitive
    @pytest.mark.parametrize("point", _WRITE_DEATHS)
    def test_a_process_that_dies_while_it_acquires_an_output_write_leaves_only_files_without_a_record(
        self, ledger_db: LandscapeDB, tmp_path: Path, point: str
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        before = _attempts(ledger_db)
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        process = multiprocessing.get_context("spawn").Process(target=_die_in_a_write, args=(url, store.binding, token, point))
        process.start()
        process.join(timeout=120)
        assert process.exitcode == 73

        contents = {sha256(data).hexdigest(): data for data in _WRITE}
        found = {path.name for path in store.binding.root.rglob("*") if path.is_file() and len(path.parent.name) == 2}
        named = {name for name in found if not name.startswith(".")} & set(contents)
        temps = [name for name in found if name.startswith(".")]
        assert len(named) == {"first_file_synced": 0, "first_renamed": 1}.get(point, len(contents))
        assert len(temps) == (point == "first_file_synced")
        assert _attempts(ledger_db) == before
        assert [row for row in _all(ledger_db, payload_digests_table) if row.sha256 in contents] == []
        # The files are what a single install leaves between its rename and its record. A resume verifies and records them.
        with _another_process(ledger_db) as other:
            resumed = RunPayloadStore.resume(other, binding=store.binding, token=token)
            _holds(resumed, contents)
            for key, data in contents.items():
                _publish(resumed, token, key, f"row-{key[:8]}")
                assert resumed.retrieve(key) == data
            assert _execute(other, store.binding).physical_removals == 0
            assert all(resumed.retrieve(key) == data for key, data in contents.items())

    def test_the_map_is_bounded_and_a_dropped_seal_is_still_good(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        staging = store._ledger.staging
        staging.capacity = 2
        before = _attempts(ledger_db)
        refs = [store.store(f"payload {index}".encode()) for index in range(5)]
        seals = [_seal(store, ref) for ref in refs]
        assert list(staging.entries) == [seal.attempt_id for seal in seals[3:]]
        # Each attempt the map dropped was registered first, so its seal is checked like any registered seal.
        assert _attempts(ledger_db) == before | {seal.attempt_id for seal in seals[:3]}
        for index, ref in enumerate(refs):
            _publish(store, token, ref, f"row-{index}")
            assert store.retrieve(ref) == f"payload {index}".encode()
        assert _attempts(ledger_db) == before | {seal.attempt_id for seal in seals}
        assert len(staging.entries) == 2

    def test_a_full_map_decides_a_page_of_old_attempts_with_one_read(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        staging = store._ledger.staging
        staging.capacity = 130
        seals = []
        with (
            patch.object(inline, "_outside", wraps=inline._outside) as reads,
            patch.object(inline, "settle", wraps=inline.settle) as settled,
        ):
            for index in range(400):
                ref = store.store(f"payload {index}".encode())
                seals.append(_seal(store, ref))
                _publish(store, token, ref, f"row-{index}")
                assert len(staging.entries) <= 130
        # Staging reads once for a payload. The hold check before its record asks only for its file, because the
        # transaction reads the ledger under its locks. The map adds one read at payloads 131, 231 and 331.
        assert settled.call_count == 0
        assert reads.call_count == 400 + 3
        assert [len(call.args[2]) for call in reads.call_args_list if len(call.args[2]) > 1] == [100, 100, 100]
        assert {seal.attempt_id for seal in seals} <= _attempts(ledger_db)
        assert len(staging.newest) == len(staging.entries)
        # A dropped seal is still good, for a hold and in a transaction.
        assert staging.find(seals[0].attempt_id) is None
        store._ledger._check_hold(seals[0])
        _publish(store, token, seals[0].members[0].sha256, "again")

    def test_a_full_map_decides_the_attempts_of_every_claimed_item_with_one_read(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        leader, _, _ = _writers(ledger_db, tmp_path)
        other, other_token = _leader(ledger_db, tmp_path, run_id="goes-on")
        token = leader.authority.token
        assert token is not None
        scoped = for_claim(leader, member_token=token.membership, work_item=_claimed_item(ledger_db, token.membership))
        mine = [writer.store(f"writer {index}".encode()) for index, writer in enumerate((leader, scoped))]
        for index, (writer, ref) in enumerate(zip((leader, scoped), mine, strict=True)):
            publication = _prepare(writer, ref, f"mine-{index}")
            with _leading(leader, token) as conn:
                publication.publish_on(conn)
        theirs = other.store(b"the other run")
        _publish(other, other_token, theirs)
        staging = leader._ledger.staging
        assert len(staging.entries) == 3 and all(entry.undecided for entry in staging.entries.values())
        staging.capacity = 3
        with (
            patch.object(inline, "_outside", wraps=inline._outside) as reads,
            patch.object(inline, "settle", wraps=inline.settle) as settled,
        ):
            last = leader.store(b"one more")
        # One for the new payload, one for each RUN.
        assert reads.call_count == 3 and settled.call_count == 0
        assert list(staging.entries) == [_seal(leader, last).attempt_id]

    def test_a_full_map_keeps_what_an_open_transaction_wrote_and_registers_what_was_rolled_back(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        staging = store._ledger.staging
        done = store.store(b"committed")
        _publish(store, token, done, "done")
        held = [store.store(f"held {index}".encode()) for index in range(3)]
        lost = [store.store(f"rolled back {index}".encode()) for index in range(2)]
        waiting = [_prepare(store, ref, f"held-{index}") for index, ref in enumerate(held)]
        undone = [_prepare(store, ref, f"lost-{index}") for index, ref in enumerate(lost)]
        with pytest.raises(ZeroDivisionError), _leading(store, token) as conn:
            for publication in undone:
                publication.publish_on(conn)
            raise ZeroDivisionError
        entries = {ref: staging.find(_seal(store, ref).attempt_id) for ref in (done, *held, *lost)}
        written, finish = Event(), Event()

        def owner() -> None:
            with _leading(store, token) as conn:
                for publication in waiting:
                    publication.publish_on(conn)
                written.set()
                assert finish.wait(60)

        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(owner)
            try:
                assert written.wait(60)
                staging.capacity = 3
                with patch.object(inline, "settle", wraps=inline.settle) as settled:
                    first = store.store(b"stored meanwhile")
                # Only the committed attempt was dropped. The three of the open transaction are kept above the bound.
                assert settled.call_count == 0
                assert list(staging.entries) == [_seal(store, ref).attempt_id for ref in (*held, *lost, first)]
                assert all(entries[ref] is not None and entries[ref].in_flight for ref in held)
            finally:
                finish.set()
            running.result(60)
        # Its transaction has ended now: one read drops what it committed, and a second finds no claim for the rest.
        # What was rolled back, and what nobody has recorded yet, is registered in one transaction before it is dropped.
        with (
            patch.object(inline, "_decide_page", wraps=inline._decide_page) as decided,
            patch.object(inline, "_settle", wraps=inline._settle) as transactions,
        ):
            second = store.store(b"stored afterwards")
        assert decided.call_count == 2 and transactions.call_count == 1
        assert list(staging.entries) == []
        assert _digest_rows(ledger_db, [*held, *lost]) == {key: ("ACTIVE", 1, key, 1) for key in (*held, *lost)}
        for ref in (*held, *lost, first, second):
            assert seal_ids(ledger_db, ref) == [_seal(store, ref).attempt_id]
        # Every seal is still good, whatever the map did with it.
        for index, ref in enumerate((done, *held, *lost, first, second)):
            _publish(store, token, ref, f"after-{index}")
            assert store.retrieve(ref)

    def test_a_full_map_registers_a_page_of_attempts_that_nobody_has_recorded_yet_in_one_transaction(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        # A sink stages every row of its batch before it records the first one.
        store, token = _leader(ledger_db, tmp_path)
        staging = store._ledger.staging
        staging.capacity = 130
        before = _attempts(ledger_db)
        refs: list[str] = []
        with (
            patch.object(inline, "_settle", wraps=inline._settle) as transactions,
            patch.object(inline, "settle", wraps=inline.settle) as settled,
        ):
            for index in range(330):
                refs.append(store.store(f"payload {index}".encode()))
                assert len(staging.entries) <= 130
        assert [len(call.args[2]) for call in transactions.call_args_list] == [100, 100] and settled.call_count == 0
        seals = [_seal(store, ref) for ref in refs]
        assert _attempts(ledger_db) == before | {seal.attempt_id for seal in seals[:200]}
        for index in (0, 99, 100, 199, 200, 329):
            _publish(store, token, refs[index], f"row-{index}")
            assert store.retrieve(refs[index]) == f"payload {index}".encode()

    def test_an_attempt_that_can_no_longer_register_does_not_take_its_page_with_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        staging = store._ledger.staging
        staging.capacity = 4
        before = _attempts(ledger_db)
        refs = [store.store(f"payload {index}".encode()) for index in range(4)]
        _path(store, refs[1]).unlink()
        for index in (4, 5):
            refs.append(store.store(f"payload {index}".encode()))
            assert len(staging.entries) == 4
        # Each payload over the bound took the oldest attempt by itself: the first was registered, the second forgotten.
        seals = [_seal(store, ref) for ref in refs]
        assert list(staging.entries) == [seal.attempt_id for seal in seals[2:]]
        assert _attempts(ledger_db) == before | {seals[0].attempt_id}
        # Without it the next page is whole again.
        refs.append(store.store(b"payload 6"))
        assert list(staging.entries) == []
        assert _attempts(ledger_db) == before | {_seal(store, ref).attempt_id for ref in (refs[0], *refs[2:])}
        with pytest.raises(PayloadAttemptError):
            _prepare(store, refs[1])
        _publish(store, token, refs[2])

    def test_a_page_read_that_waits_for_the_database_is_repeated_inside_its_budget(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        for index in range(3):
            _publish(store, token, store.store(f"payload {index}".encode()), f"row-{index}")
        staging = store._ledger.staging
        staging.capacity = 3
        read, failures = inline._read_outside, [2]
        lost_connection = OperationalError("SELECT", {}, ConnectionError("injected"), connection_invalidated=True)

        def failing(db: LandscapeDB, kind: str, values: Any) -> Any:
            if len(values["held"]) > 1 and failures[0]:
                failures[0] -= 1
                raise lost_connection
            return read(db, kind, values)

        with (
            patch.object(inline, "_read_outside", failing),
            patch.object(arbitration, "transient_reason", lambda exc, engine: "disconnect" if exc is lost_connection else None),
        ):
            last = store.store(b"one more")
            assert failures == [0] and list(staging.entries) == [_seal(store, last).attempt_id]
            # A database that stays away ends the wait inside the budget. The attempts stay in the map, undecided.
            staging.capacity = 10
            for index in range(3):
                _publish(store, token, store.store(f"later {index}".encode()), f"later-{index}")
            staging.capacity = 3
            failures[0] = 10**6
            started = monotonic()
            with pytest.raises(OperationalError):
                store._ledger.acquire(b"no answer", deadline=monotonic() + 0.6, deferred=True)
            assert monotonic() - started < 5
            assert len(staging.entries) == 5
        # The next payload finds the database again and brings the map back to its bound.
        store.store(b"answer")
        assert len(staging.entries) <= 3

    def test_a_full_map_after_a_takeover_drops_what_was_recorded_and_forgets_the_rest(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        recorded = store.store(b"recorded")
        _publish(store, token, recorded)
        unused = store.store(b"never recorded")
        expire_leader_seat(ledger_db, _RUN)
        successor = RunCoordinationRepository(ledger_db.engine).acquire_run_leadership(
            run_id=_RUN, worker_id=mint_worker_id(_RUN), window_seconds=300, entry_point="resume", payload_binding=store.binding
        )
        resumed = RunPayloadStore.resume(ledger_db, binding=store.binding, token=successor)
        staging = store._ledger.staging
        staging.capacity = 1
        before = _attempts(ledger_db)
        last = resumed.store(b"by the new leader")
        assert list(staging.entries) == [_seal(resumed, last).attempt_id]
        assert _attempts(ledger_db) == before
        assert set(_digest_rows(ledger_db, [recorded, unused])) == {recorded}

    def test_a_payload_this_run_holds_is_not_claimed_again_after_the_map_dropped_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        _publish(store, token, ref)
        staging = store._ledger.staging
        for entry in list(staging.entries.values()):
            staging.discard(entry)
        before = _attempts(ledger_db)
        assert store.store(_DATA) == ref
        assert _attempts(ledger_db) == before
        _publish(store, token, ref, "two")
        assert _attempts(ledger_db) == before | {_seal(store, ref).attempt_id}

    def test_an_outcome_is_read_from_the_claims_never_remembered_from_the_commit(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, token = _leader(ledger_db, tmp_path)
        ref = store.store(_DATA)
        entry = store._ledger.staging.find(_seal(store, ref).attempt_id)
        assert entry is not None and not entry.registered and not entry.undecided
        publication = _prepare(store, ref)
        with pytest.raises(RuntimeError), _leading(store, token) as conn:
            publication.publish_on(conn)
            assert entry.written_in(conn.get_transaction())
            raise RuntimeError
        assert entry.undecided and not entry.registered
        _publish(store, token, ref)
        assert entry.undecided and not entry.registered
        _prepare(store, ref, "two")
        assert entry.registered and not entry.undecided

    # ------------------------------------------------------------ process death

    @pytest.mark.timing_sensitive
    @pytest.mark.parametrize("point", _DEATHS)
    def test_a_process_that_dies_at_any_boundary_leaves_nothing_a_resume_cannot_finish(
        self, ledger_db: LandscapeDB, tmp_path: Path, point: str
    ) -> None:
        store, token = _leader(ledger_db, tmp_path)
        recorded = store.store(_DATA)
        _publish(store, token, recorded)
        before = _attempts(ledger_db)
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        process = multiprocessing.get_context("spawn").Process(target=_die_at, args=(url, store.binding, token, point))
        process.start()
        process.join(timeout=120)
        assert process.exitcode == 73

        flight = sha256(_FLIGHT).hexdigest()
        committed = point == "committed"

        def leftovers() -> list[str]:
            return sorted(path.name for path in store.binding.root.rglob(".*.tmp"))

        # What the dead process left: a temp file only if it died before the rename, the canonical file after it,
        # and ledger rows only if its owner's transaction committed.
        abandoned = leftovers()
        assert [name.split(".")[1] for name in abandoned] == ([flight] if point == "temp_written" else [])
        assert _path(store, flight).exists() == (point != "temp_written")
        assert [row.sha256 for row in _all(ledger_db, payload_digests_table) if row.sha256 == flight] == [flight] * committed
        assert len(_attempts(ledger_db) - before) == committed
        assert len([row for row in _all(ledger_db, payload_publications_table) if row.owner_key == "flight"]) == committed

        with _another_process(ledger_db) as other:
            resumed = RunPayloadStore.resume(other, binding=store.binding, token=token)
            if committed:
                resumed.adopt(flight)
            else:
                # The unit of work was not recorded, so the resume runs it again. It reuses a file that verifies.
                assert resumed.store(_FLIGHT) == flight
                _publish(resumed, token, flight, "flight")
            resumed.adopt(recorded)
            assert (resumed.retrieve(flight), resumed.retrieve(recorded)) == (_FLIGHT, _DATA)
            assert _execute(other, store.binding).physical_removals == 0
            assert (resumed.retrieve(flight), resumed.retrieve(recorded)) == (_FLIGHT, _DATA)
        registered = {row.sha256 for row in _all(ledger_db, payload_digests_table) if row.state == "ACTIVE"}
        on_disk = {path.name for path in store.binding.root.rglob("*") if path.is_file() and not path.name.startswith(".")}
        assert {flight, recorded} <= on_disk <= registered
        # Nothing refers to the dead process's temp file, and nothing here removes it.
        assert leftovers() == abandoned


_FLIGHT = b"in flight when the process died"


def _die_at(url: str, binding: PayloadBinding, token: CoordinationToken, point: str) -> None:
    """Run one acquisition and its publication in this process, and die at the named boundary."""
    with LandscapeDB.from_url(url, create_tables=False) as db:
        store = RunPayloadStore.resume(db, binding=binding, token=token)
        rename = os.replace

        def replace(*args: Any, **kwargs: Any) -> None:
            if point == "temp_written":
                os._exit(73)
            rename(*args, **kwargs)
            if point == "renamed":
                os._exit(73)

        with patch.object(os, "replace", replace):
            ref = store.store(_FLIGHT)
        if point == "staged":
            os._exit(73)
        publication = _prepare(store, ref, "flight")
        with _leading(store, token) as conn:
            publication.publish_on(conn)
            if point == "registered":
                os._exit(73)
            if point == "commit":
                event.listen(db.engine, "commit", lambda _conn: os._exit(73))
        # Reaching the end at any point but the last means the boundary was never met.
        os._exit(73 if point == "committed" else 1)


_WRITE = tuple(f"row {index} of the write".encode() for index in range(6))


def _die_in_a_write(url: str, binding: PayloadBinding, token: CoordinationToken, point: str) -> None:
    """Acquire the payloads of one output write in this process, and die at the named boundary."""
    with LandscapeDB.from_url(url, create_tables=False) as db:
        store = RunPayloadStore.resume(db, binding=binding, token=token)
        contents = {sha256(data).hexdigest(): data for data in _WRITE}
        sync, rename = os.fsync, os.replace
        renames, directories = 0, 0

        def synced(fd: int) -> None:
            nonlocal directories
            directory = stat.S_ISDIR(os.fstat(fd).st_mode)
            if directory and point == "all_renamed" and renames == len(contents):
                os._exit(73)
            sync(fd)
            directories += directory
            if (point == "first_file_synced" and not directory) or (point == "first_directory_synced" and directories == 1):
                os._exit(73)

        def renamed(*args: Any, **kwargs: Any) -> None:
            nonlocal renames
            rename(*args, **kwargs)
            renames += 1
            if point == "first_renamed":
                os._exit(73)

        def remembered(_map: inline.StagedMap, _entry: inline.Staged) -> bool:
            os._exit(73)

        remembering = patch.object(inline.StagedMap, "add_first", remembered) if point == "directories_synced" else nullcontext()
        with patch.object(os, "fsync", synced), patch.object(os, "replace", renamed), remembering:
            _holds(store, contents)
        os._exit(73 if point == "staged" else 1)


class _Abandon(Exception):
    """Ends a test transaction that must not commit."""


def _drop_triggers(db: LandscapeDB, table: Table) -> None:
    """Test-only: let a later statement make a change the schema's triggers would refuse."""
    with db.write_connection() as conn:
        postgres = conn.dialect.name == "postgresql"
        names = conn.exec_driver_sql(
            "SELECT tgname FROM pg_trigger JOIN pg_class ON pg_class.oid = tgrelid "
            "WHERE NOT tgisinternal AND relname = %s AND relnamespace = current_schema()::regnamespace"
            if postgres
            else "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?",
            (table.name,),
        ).all()
        for (name,) in names:
            conn.exec_driver_sql(f'DROP TRIGGER "{name}" ON "{table.name}"' if postgres else f'DROP TRIGGER "{name}"')


class TestSQLiteInline(InlineCases):
    """File-backed SQLite."""


def test_statement_lock_order_is_the_two_phase_order() -> None:
    """The rendered OF list is the order PostgreSQL locks in. The PostgreSQL suite measures that it does."""
    from sqlalchemy.dialects import postgresql

    rendered = {
        kind: str(statement.compile(dialect=postgresql.dialect()))
        for kind, statement in ((kind, inline._locks(kind)) for kind in ("leader", "member", "item"))
    }
    assert rendered["leader"].endswith("FOR UPDATE OF run_coordination, run_workers, runs, payload_holders")
    assert rendered["member"].endswith("FOR UPDATE OF run_workers, payload_holders")
    assert rendered["item"].endswith("FOR UPDATE OF run_workers, token_work_items, payload_holders")
