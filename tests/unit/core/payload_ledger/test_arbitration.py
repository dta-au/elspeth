"""Finite, optional scheduling in front of mandatory namespace arbitration."""

from __future__ import annotations

import errno
import fcntl
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path
from time import monotonic
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import payload_policy
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ArbitrationLimits, RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_purge_intents_table as intents
from elspeth.core.landscape.schema import sidecar_journal_outbox_table as outbox
from elspeth.core.landscape.schema import sidecar_journal_receipts_table as receipts
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, arbitrate
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, durable_transaction
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode, NestedAcquisitionError, liveness_lock
from elspeth.core.payload_ledger.provisioning import LOCK_NAME, provision_payload_root


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture(name="binding")
def supplied_binding(ledger_db: LandscapeDB, tmp_path: Path) -> PayloadBinding:
    return provision_payload_root(ledger_db, tmp_path / "payload")


def limits() -> ArbitrationLimits:
    return ArbitrationLimits(
        writer_advisory_seconds=0.12,
        purge_advisory_seconds=0.3,
        preference_seconds=10,
        cooldown_seconds=5,
        lock_timeout_ms=80,
        statement_timeout_ms=2000,
        idle_timeout_ms=3000,
        confirmation_timeout_ms=1000,
        completion_timeout_ms=1000,
        batch_limit=10,
        fallback_batch_limit=2,
    )


@contextmanager
def one_clock(now: float, *modules: ModuleType) -> Iterator[MagicMock]:
    """The test's own time for the arbitration, the deadlines and ``modules``.

    A deadline measures the work of its operation itself. With a second clock
    a test would judge how fast the machine is, and not the budget.
    """
    clock = MagicMock(spec=monotonic, return_value=now)
    with ExitStack() as patches:
        for module in (arbitration, payload_policy, *modules):
            patches.enter_context(patch.object(module, "monotonic", clock))
        yield clock


def writer(db: LandscapeDB, binding: PayloadBinding) -> AbstractContextManager[ArbitrationScope]:
    return arbitrate(db, binding, LockMode.SHARED, limits=limits(), deadline=monotonic() + 10)


def purge(db: LandscapeDB, binding: PayloadBinding) -> AbstractContextManager[ArbitrationScope]:
    return arbitrate(db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=monotonic() + 10, owner_id="purger")


type _Acquire = Callable[[LandscapeDB, PayloadBinding], AbstractContextManager[ArbitrationScope]]


class ArbitrationCases:
    def test_order_and_scope(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        checks: list[Connection] = []
        with writer(ledger_db, binding) as scope:
            assert scope.db is ledger_db
            assert scope.lock_report.fallback is None
            with patch.object(arbitration, "recheck_payload_binding", wraps=arbitration.recheck_payload_binding) as verify:

                def before(conn: Connection) -> None:
                    verify.assert_not_called()
                    checks.append(conn)

                with scope.transaction(before_binding=before) as conn:
                    assert checks == [conn]
                    verify.assert_called_once_with(conn, binding)
                    with (binding.root / LOCK_NAME).open("r+b") as other, pytest.raises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with scope.transaction() as second:
                assert second.in_transaction()
                assert second is not conn
        with pytest.raises(PayloadLedgerError), scope.transaction():
            pytest.fail("closed scope admitted a new transaction")

    def test_copied_context_cannot_reopen_a_finished_scope(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with writer(ledger_db, binding) as scope:
            copied = copy_context()

        def attempt() -> None:
            with scope.transaction():
                pytest.fail("stale transaction admitted")

        with pytest.raises(PayloadLedgerError):
            copied.run(attempt)

    @pytest.mark.parametrize("acquire", [writer, purge])
    def test_nested_before_checkout(self, ledger_db: LandscapeDB, binding: PayloadBinding, acquire: _Acquire) -> None:
        def unexpected(*args: object) -> None:
            pytest.fail("checked out another connection")

        for context in (ledger_db.write_connection(), ledger_db.connection(), liveness_lock(binding, LockMode.SHARED, budget_seconds=0)):
            with context:
                event.listen(ledger_db.engine, "checkout", unexpected)
                try:
                    with patch.object(arbitration, "liveness_lock") as lock:
                        with pytest.raises(NestedAcquisitionError), acquire(ledger_db, binding):
                            pytest.fail("admitted nested arbitration")
                        lock.assert_not_called()
                finally:
                    event.remove(ledger_db.engine, "checkout", unexpected)

    @pytest.mark.parametrize("acquire", [writer, purge])
    def test_flock_failure_still_verifies_binding(self, ledger_db: LandscapeDB, binding: PayloadBinding, acquire: _Acquire) -> None:
        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOTSUP, "no flock")), acquire(ledger_db, binding) as scope:
            assert scope.lock_report.fallback is AdvisoryFallback.FLOCK
            if acquire is purge:
                assert scope.batch_limit == limits().fallback_batch_limit
            with scope.transaction() as conn:
                assert conn.in_transaction()

        with (
            patch.object(fcntl, "flock", side_effect=OSError(errno.ENOTSUP, "no flock")),
            writer(ledger_db, binding) as scope,
            patch("elspeth.core.payload_ledger.arbitration.recheck_payload_binding", side_effect=PayloadBindingError),
            pytest.raises(PayloadBindingError),
            scope.transaction(),
        ):
            pytest.fail("advisory failure disabled the binding check")

    def test_ticket_cleanup_cannot_mask_lost_confirmation(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        readback = OperationalError(None, None, RuntimeError("confirmation unavailable"))
        cleanup = OperationalError(None, None, RuntimeError("cleanup unavailable"))

        def confirm(conn: Connection) -> bool:
            return conn.scalar(select(intents.c.ticket)) == 1

        with (
            patch.object(ledger_db.engine, "connect", wraps=ledger_db.engine.connect) as checkout,
            pytest.raises(PayloadCommitUnknown) as failure,
            purge(ledger_db, binding) as scope,
        ):
            assert scope.ticket is not None
            with durable_transaction(ledger_db, transaction=scope.transaction, confirm=confirm) as conn:
                assert confirm(conn)
                # The transaction can commit. Every subsequent connection
                # fails, including any attempt to clear the advisory ticket.
                checkout.reset_mock()
                checkout.side_effect = (readback, cleanup)
        assert failure.value.__cause__ is readback
        checkout.assert_called_once()
        with ledger_db.connection() as conn:
            now = read_landscape_decision_time(conn)
            assert conn.scalar(select(intents.c.ticket).where(intents.c.expires_at > now)) == 1
        with purge(ledger_db, binding) as retry:
            assert retry.ticket is None
            assert retry.lock_report.fallback is None
            with retry.transaction() as conn:
                assert confirm(conn)

    def test_ticket_cleanup_cannot_mask_effect_failure(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        primary = OSError("effect failed")
        with (
            patch.object(ledger_db.engine, "connect", wraps=ledger_db.engine.connect) as checkout,
            pytest.raises(OSError) as failure,
            purge(ledger_db, binding) as scope,
        ):
            assert scope.ticket is not None
            checkout.reset_mock()
            checkout.side_effect = OperationalError(None, None, RuntimeError("cleanup unavailable"))
            raise primary
        assert failure.value is primary
        checkout.assert_not_called()

    def test_waiting_purger_has_one_finite_window(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        original_flock = fcntl.flock

        def check_ticket(fd: int, operation: int) -> None:
            require_no_active_transaction(ledger_db.engine)
            with ledger_db.connection() as conn:
                assert conn.scalar(select(intents.c.owner_id)) == "purger"
            original_flock(fd, operation)

        policy = RunPayloadPolicy.for_storage(shared=False)
        with ledger_db.connection() as conn:
            start = read_landscape_decision_time(conn)
        with (
            patch.object(fcntl, "flock", side_effect=check_ticket) as locked,
            patch.object(arbitration, "read_landscape_decision_time", return_value=start),
            one_clock(monotonic()),
            patch.object(arbitration, "liveness_lock", wraps=liveness_lock) as lock,
            arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=policy.limits, deadline=policy.deadline(), owner_id="purger") as first,
        ):
            assert locked.called
            assert lock.call_args.kwargs["budget_seconds"] == pytest.approx(0.3)
            assert first.ticket is not None
            assert first.ticket.ticket == 1
            assert first.batch_limit == limits().batch_limit
            with ledger_db.connection() as conn:
                row = conn.execute(select(intents)).one()
                assert row.owner_id == "purger"
                assert row.expires_at.replace(tzinfo=UTC) == start + timedelta(seconds=10)
                assert row.cooldown_until - row.expires_at == timedelta(seconds=5)
        with ledger_db.connection() as conn:
            now = read_landscape_decision_time(conn)
            assert conn.scalar(select(intents.c.ticket).where(intents.c.expires_at <= now)) == 1
        with purge(ledger_db, binding) as cooldown:
            assert cooldown.ticket is None
        with (
            patch("elspeth.core.payload_ledger.arbitration.read_landscape_decision_time", return_value=now + timedelta(minutes=1)),
            purge(ledger_db, binding) as replacement,
        ):
            assert replacement.ticket is not None
            assert replacement.ticket.ticket == 2

    def test_contending_purger_cannot_renew_or_clear_first_window(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        def second_purger() -> None:
            with arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=monotonic() + 10, owner_id="second") as second:
                assert second.ticket is None
                assert second.lock_report.fallback is AdvisoryFallback.TIMEOUT
                assert second.batch_limit == limits().fallback_batch_limit
                with second.transaction() as conn:
                    assert conn.in_transaction()

        with ThreadPoolExecutor(max_workers=1) as pool, purge(ledger_db, binding) as first:
            assert first.ticket is not None
            with ledger_db.connection() as conn:
                original = conn.execute(select(intents)).one()
            pool.submit(second_purger).result()
            with ledger_db.connection() as conn:
                assert conn.execute(select(intents)).one() == original

    @pytest.mark.parametrize("field", ["owner_id", "ticket"])
    def test_cannot_clear_replaced_window(self, ledger_db: LandscapeDB, binding: PayloadBinding, field: str) -> None:
        with purge(ledger_db, binding) as scope:
            assert scope.ticket is not None
            foreign = replace(scope.ticket, owner_id="other") if field == "owner_id" else replace(scope.ticket, ticket=2)
            with ledger_db.write_connection() as conn:
                arbitration._clear_on(conn, binding, foreign)
            with ledger_db.connection() as conn:
                now = read_landscape_decision_time(conn)
                assert conn.scalar(select(intents.c.namespace).where(intents.c.expires_at > now)) == binding.namespace

    @pytest.mark.parametrize("active", [True, False])
    def test_hint_and_flock_share_one_budget(self, ledger_db: LandscapeDB, binding: PayloadBinding, active: bool) -> None:
        with ledger_db.write_connection() as conn:
            now = read_landscape_decision_time(conn)
            conn.execute(
                intents.insert().values(
                    namespace=binding.namespace,
                    ticket=3,
                    owner_id="purger",
                    expires_at=now + timedelta(seconds=10 if active else -1),
                    cooldown_until=now + timedelta(seconds=20),
                )
            )

        def advance(seconds: float) -> None:
            clock.return_value += seconds

        policy = RunPayloadPolicy.for_storage(shared=False)
        with (
            one_clock(monotonic()) as clock,
            patch.object(arbitration, "sleep", side_effect=advance) as delay,
            patch.object(arbitration, "liveness_lock", wraps=liveness_lock) as lock,
            arbitrate(ledger_db, binding, LockMode.SHARED, limits=policy.limits, deadline=policy.deadline()) as scope,
        ):
            assert delay.called is active
            assert lock.call_args.kwargs["budget_seconds"] == pytest.approx(0 if active else 0.12, abs=1e-6)
            assert scope.advisory_seconds == pytest.approx(0.12 if active else 0)
            with scope.transaction() as conn:
                assert conn.in_transaction()

    def test_timeout_falls_back_to_db(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        fast = replace(limits(), writer_advisory_seconds=0, purge_advisory_seconds=0)
        with (binding.root / LOCK_NAME).open("r+b") as other:
            for mode in (LockMode.SHARED, LockMode.EXCLUSIVE):
                fcntl.flock(other, fcntl.LOCK_EX if mode is LockMode.SHARED else fcntl.LOCK_SH)
                owner = None if mode is LockMode.SHARED else "purger"
                with arbitrate(ledger_db, binding, mode, limits=fast, owner_id=owner, deadline=monotonic() + 10) as scope:
                    assert scope.lock_report.fallback is AdvisoryFallback.TIMEOUT
                    with scope.transaction() as conn:
                        assert conn.in_transaction()

    def test_deadline_is_checked_again_before_each_phase(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with (
            writer(ledger_db, binding) as scope,
            patch.object(arbitration, "monotonic", return_value=monotonic() + 20),
            pytest.raises(arbitration.PayloadDeadlineError),
            scope.transaction(),
        ):
            pytest.fail("deadline no longer applies")
        with (
            pytest.raises(arbitration.PayloadDeadlineError),
            arbitration.arbitrate(ledger_db, binding, LockMode.SHARED, limits=limits(), deadline=monotonic() - 1),
        ):
            pytest.fail("past deadline admitted")

    @pytest.mark.parametrize("deadline", ["10", None, True, float("nan"), float("inf")])
    def test_a_deadline_that_is_no_time_is_the_callers_fault(
        self, ledger_db: LandscapeDB, binding: PayloadBinding, deadline: float
    ) -> None:
        with (
            pytest.raises(PayloadLedgerError, match="absolute monotonic deadline") as refused,
            arbitration.arbitrate(ledger_db, binding, LockMode.SHARED, limits=limits(), deadline=deadline),
        ):
            pytest.fail("a value that is no time was admitted")
        # A caller that waits for an operation to end treats a reached deadline as a wait.
        assert type(refused.value) is PayloadLedgerError


class TestSQLiteArbitration(ArbitrationCases):
    def test_journal_delivery_follows_arbitration(self, tmp_path: Path) -> None:
        journal = tmp_path / "journal.jsonl"
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'journal.db'}", dump_to_jsonl=True, dump_to_jsonl_path=str(journal)) as db:
            bound = provision_payload_root(db, tmp_path / "journal-payload")
            baseline = journal.read_bytes()
            with purge(db, bound) as scope:
                assert scope.ticket is not None
                assert journal.read_bytes() == baseline
                with scope.transaction() as conn:
                    batch = conn.execute(select(outbox.c.batch_id)).scalar_one()
                    assert conn.scalar(select(receipts.c.batch_id).where(receipts.c.batch_id == batch)) is None
            assert b"payload_purge_intents" in journal.read_bytes()[len(baseline) :]
            with db.connection() as conn:
                assert conn.scalar(select(outbox.c.batch_id).where(outbox.c.batch_id == batch)) is None
                assert conn.scalar(select(receipts.c.batch_id).where(receipts.c.batch_id == batch)) == batch

    def test_cipher_busy_begin_is_a_deferral(self, tmp_path: Path) -> None:
        pytest.importorskip("sqlcipher3")

        url = f"sqlite:///{tmp_path / 'cipher.db'}"
        with (
            LandscapeDB.from_url(url, passphrase="fixture") as db,
            LandscapeDB.from_url(url, passphrase="fixture") as rival,
        ):
            bound = provision_payload_root(db, tmp_path / "cipher-payload")
            with writer(db, bound) as scope:
                with rival.write_connection(), pytest.raises(PayloadContentionError), scope.transaction():
                    pytest.fail("contended SQLCipher transaction admitted")
                with scope.transaction() as conn:
                    assert conn.in_transaction()

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("writer_advisory_seconds", float("nan")),
            ("purge_advisory_seconds", float("inf")),
            ("preference_seconds", 0),
            ("cooldown_seconds", -1),
            ("idle_timeout_ms", True),
            ("statement_timeout_ms", 80),
            ("lock_timeout_ms", 0),
            ("fallback_batch_limit", 11),
        ],
    )
    def test_invalid_budgets_are_refused(self, name: str, value: object) -> None:
        with pytest.raises(PayloadLedgerError):
            replace(limits(), **{name: value})

    def test_static_pool_detects_nesting_before_hint(self, tmp_path: Path) -> None:
        with LandscapeDB.in_memory() as db:
            bound = provision_payload_root(db, tmp_path / "static-payload")
            with writer(db, bound) as scope, scope.transaction() as conn:
                assert conn.in_transaction()
                with pytest.raises(NestedAcquisitionError), writer(db, bound):
                    pytest.fail("admitted nested acquisition")

    def test_busy_begin_restores_timeout_on_same_driver(self, ledger_db: LandscapeDB, binding: PayloadBinding, tmp_path: Path) -> None:
        engine = ledger_db.engine
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as rival, writer(ledger_db, binding) as scope:
            with engine.connect() as idle:
                raw = idle.connection.driver_connection
                assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            with rival.write_connection():
                with pytest.raises(PayloadContentionError), scope.transaction():
                    pytest.fail("contended transaction should not be admitted")
                with engine.connect() as after:
                    assert after.connection.driver_connection is raw
                    assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            with scope.transaction() as conn:
                assert conn.connection.driver_connection is raw
                assert raw.execute("PRAGMA busy_timeout").fetchone() == (limits().lock_timeout_ms,)
            assert raw.execute("PRAGMA busy_timeout").fetchone() == (5000,)

    def test_sql_errors_are_not_all_contention(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with writer(ledger_db, binding) as scope:
            with pytest.raises(OperationalError), scope.transaction() as conn:
                conn.exec_driver_sql("SELECT * FROM missing_table")
            with scope.transaction() as conn:
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
