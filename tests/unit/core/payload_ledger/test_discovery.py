"""Bounded independent purge nominations, recovery and read-only preview."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_retirements_table as retirements
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import closure
from elspeth.core.payload_ledger.closure import DueCursor, WorkCursor, begin_closure_on
from elspeth.core.payload_ledger.discovery import PurgeCursor, discover_on, dry_run_on, preview_purge
from elspeth.core.payload_ledger.pins import close_grant_on, release_pin_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.retirement import retire_on, retirement_page_on
from tests.unit.core.payload_ledger.test_closure import X, Y, Z, _retired_stage
from tests.unit.core.payload_ledger.test_pins import make_share
from tests.unit.core.payload_ledger.test_retirement import _finish, _writer


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'discovery.db'}") as db:
        yield db


_CUTOFF = datetime(2025, 1, 1, tzinfo=UTC)


class DiscoveryCases:
    @pytest.mark.parametrize("reconcile", [False, True], ids=["purge", "reconcile"])
    def test_writer_can_protect_candidate_during_coverage(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reconcile: bool
    ) -> None:
        from elspeth.core.landscape.schema import payload_reservations_table as reservations
        from elspeth.core.payload_ledger import semantics
        from tests.unit.core.payload_ledger.test_executor import _execute, _file, _orphan, _reconcile, _retired
        from tests.unit.core.payload_ledger.test_runtime import promoted, staged

        if reconcile:
            binding = provision_payload_root(ledger_db, tmp_path / "payload")
            shared, control = _orphan(binding, b"shared"), _orphan(binding, b"control")
        else:
            binding, (shared, control) = _retired(ledger_db, tmp_path, b"shared", b"control")
        writer = staged(ledger_db, tmp_path, run_id="concurrent")
        original = semantics.require_complete_on
        published: list[str] = []

        def publish() -> str:
            digest = writer.store.store_as(b"shared", field_name="shared", critical=True)
            writer.store.store_as(b"disjoint", field_name="other", critical=False)
            promoted(writer)
            return digest

        def owners(conn: Connection) -> set[str]:
            return {item.holder.holder_id for item in semantics.iter_attributions_on(conn, binding, sha256=shared)}

        def interleave(conn: Connection, selected: PayloadBinding) -> None:
            original(conn, selected)
            before = owners(conn)
            assert writer.run_id not in before
            # The coverage snapshot stays open until a separate writer commits.
            with ThreadPoolExecutor(max_workers=1) as pool:
                published.append(pool.submit(publish).result(timeout=20))
            assert owners(conn) == before

        monkeypatch.setattr(semantics, "require_complete_on", interleave)
        # The writer started after the content was given up. Without the allowance for the clocks purge need not wait for it.
        monkeypatch.setattr(closure, "CLOCK_MARGIN_SECONDS", 0)
        if reconcile:
            candidates = tuple(sorted((shared, control)))
            result = _reconcile(ledger_db, binding, candidates)
            assert result.nominated == candidates
        else:
            result = _execute(ledger_db, binding)
            assert {receipt.candidate.sha256 for receipt in result.retirements} == {shared, control}
        assert published == [shared]
        assert result.physical_removals == 1
        assert _file(binding, shared).read_bytes() == b"shared"
        assert not _file(binding, control).exists()
        with ledger_db.read_only_connection() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            assert owners(conn) == {writer.run_id}
            assert conn.scalar(select(reservations.c.sha256).where(reservations.c.sha256 == shared)) is None

    def test_coverage_preserves_existing_freeze(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core.payload_ledger import semantics
        from elspeth.core.payload_ledger.protection import PayloadProtectionError
        from tests.unit.core.payload_ledger.test_executor import _approved, _execute, _file, _retired
        from tests.unit.core.payload_ledger.test_runtime import staged

        binding, (key,) = _retired(ledger_db, tmp_path, b"frozen")
        plan = _approved(ledger_db, binding, key)
        writer = staged(ledger_db, tmp_path, run_id="late")
        original = semantics.require_complete_on
        refused: list[str] = []

        def once() -> None:
            # One try: a run waits here, because the process that holds the removal is this one and lives.
            writer.store._ledger._acquire({key: b"frozen"}, deadline=monotonic() + 20, deferred=False)

        def interleave(conn: Connection, selected: PayloadBinding) -> None:
            original(conn, selected)
            with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(PayloadProtectionError, match="frozen"):
                pool.submit(once).result(timeout=20)
            refused.append(key)

        monkeypatch.setattr(semantics, "require_complete_on", interleave)
        result = _execute(ledger_db, binding)
        assert refused == [key]
        assert result.physical_removals == 1
        (removed,) = result.dispositions
        assert removed.issuance.reservation.member.work_id == plan.work_id
        assert not _file(binding, key).exists()

    def test_coverage_cannot_authorize_a_replaced_root(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.core.payload_ledger import semantics
        from elspeth.core.payload_ledger.binding import PayloadBindingError
        from elspeth.core.payload_ledger.provisioning import IDENTITY_RECORD_NAME, _RootIdentity
        from tests.unit.core.payload_ledger.test_executor import _execute, _file, _retired

        binding, (key,) = _retired(ledger_db, tmp_path, b"preserve")
        original = semantics.require_complete_on

        def interleave(conn: Connection, selected: PayloadBinding) -> None:
            original(conn, selected)
            # The database registration is immutable once READY. Replace its
            # filesystem counterpart after the read, before advisory entry.
            other = _RootIdentity(binding.store_id, binding.namespace, "0" * 32)
            (binding.root / IDENTITY_RECORD_NAME).write_bytes(other.record_bytes())

        monkeypatch.setattr(semantics, "require_complete_on", interleave)
        with pytest.raises(PayloadBindingError, match="root identity"):
            _execute(ledger_db, binding)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(retirements.c.retirement_id)) is None
        assert _file(binding, key).read_bytes() == b"preserve"

    def test_recover_interrupted_work_independently_of_new_nominations(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X, Y, Z)
        with ledger_db.write_connection() as conn:
            first = discover_on(conn, binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)
            assert [seed.sha256 for seed in first.due_run] == [X]
            assert first.has_more
            assert first.next_cursor.run == first.due_run[0].cursor
            assert first.due_share == first.recovery == ()
            plan = begin_closure_on(conn, binding, seed=first.due_run[0], work_id="queued", planner_id="stopped")
        with ledger_db.write_connection() as conn:
            second = discover_on(conn, binding, cutoff=_CUTOFF, cursor=first.next_cursor, limit=1)
            assert [seed.sha256 for seed in second.due_run] == [Y]
            assert second.recovery == (plan,)
            assert second.next_cursor.recovery == plan.cursor
        with ledger_db.write_connection() as conn:
            assert discover_on(conn, binding, cutoff=_CUTOFF, cursor=first.next_cursor, limit=1) == second
            last = discover_on(conn, binding, cutoff=_CUTOFF, cursor=second.next_cursor, limit=1)
            assert [seed.sha256 for seed in last.due_run] == [Z]
            assert last.recovery == ()
            assert not last.has_more

    def test_independent_share_budget_and_pin_barrier(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        share = make_share(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            grant = share.activate(conn).grant
            pin = share.issue(conn, grant)
            close_grant_on(conn, share.binding, grant, retirement_id="share-closed")
        with ledger_db.read_only_connection() as conn:
            page = dry_run_on(conn, share.binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)
            assert page.retirements == ()
            assert not page.has_more
        with ledger_db.write_connection() as conn:
            release_pin_on(conn, share.binding, pin)
        with ledger_db.read_only_connection() as conn:
            page = dry_run_on(conn, share.binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)
            assert page.has_more
            last = dry_run_on(conn, share.binding, cutoff=_CUTOFF, cursor=page.next_cursor, limit=1)
            assert not last.has_more
            assert page.next_cursor.retirement == page.retirements[0].cursor
            assert last.next_cursor.retirement == last.retirements[0].cursor
        with ledger_db.write_connection() as conn:
            candidates = retirement_page_on(conn, share.binding, cutoff=_CUTOFF)
            assert len(candidates) == 2
            assert page.retirements + last.retirements == candidates
            for index, candidate in enumerate(candidates):
                retire_on(conn, share.binding, candidate, actor_id="planner", retirement_id=f"share-{index}")
            _retired_stage(conn, share.binding, X, Y)
        with ledger_db.write_connection() as conn:
            after = replace(last.next_cursor, work_id="group", after_sha256=Z)
            first = discover_on(conn, share.binding, cutoff=_CUTOFF, cursor=after, limit=1)
            assert first.has_more
            assert first.next_cursor == replace(after, run=first.due_run[0].cursor, share=first.due_share[0].cursor)
            second = discover_on(conn, share.binding, cutoff=_CUTOFF, cursor=first.next_cursor, limit=1)
            assert not second.has_more
            assert [item.sha256 for item in first.due_run + second.due_run] == [X, Y]
            assert [item.sha256 for item in first.due_share + second.due_share] == [item.sha256 for item in candidates]

    def test_dry_run_filters_run_by_strict_completion_time(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        writer = _writer(ledger_db, tmp_path)
        writer.seal(X)
        cutoff = _finish(writer)
        with ledger_db.write_connection() as conn:
            (candidate,) = retirement_page_on(conn, writer.binding, cutoff=cutoff)
        assert candidate.completed_at is not None
        with ledger_db.read_only_connection() as conn:
            new = dry_run_on(conn, writer.binding, cutoff=candidate.completed_at, cursor=PurgeCursor(), limit=100)
            assert new.retirements == ()
            expired = dry_run_on(conn, writer.binding, cutoff=cutoff, cursor=PurgeCursor(), limit=100)
            assert expired.retirements == (candidate,)
            assert not expired.has_more
            assert conn.scalar(select(retirements.c.retirement_id)) is None

    def test_preview_is_one_read_only_snapshot_with_no_effects(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.core.payload_ledger import semantics

        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X, Y, Z)
            first = discover_on(conn, binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)
            plan = begin_closure_on(conn, binding, seed=first.due_run[0], work_id="stopped", planner_id="previous")
            work_before = conn.execute(select(work)).all()
            due_before = conn.execute(select(retirements).order_by(retirements.c.retirement_id)).all()
        checks: list[PayloadBinding] = []
        require_complete = semantics.require_complete_on

        def require_snapshot(conn: Connection, selected: PayloadBinding) -> None:
            checks.append(selected)
            assert conn.in_transaction()
            if conn.dialect.name == "postgresql":
                assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
                assert conn.exec_driver_sql("SHOW transaction_isolation").scalar_one() == "repeatable read"
            else:
                assert conn.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
            require_complete(conn, selected)

        monkeypatch.setattr(semantics, "require_complete_on", require_snapshot)
        cutoff = _CUTOFF + timedelta(days=1)
        preview = preview_purge(ledger_db, binding, cutoff=cutoff, cursor=PurgeCursor(), limit=1)
        assert checks == [binding]
        assert preview.retirements == preview.due_share == ()
        assert [item.sha256 for item in preview.due_run] == [Y]
        assert preview.recovery == (plan,)
        assert preview.recovery[0].cutoff == _CUTOFF
        assert preview.due_run[0].cutoff == cutoff
        assert preview.has_more
        with ledger_db.read_only_connection() as conn:
            assert work_before == conn.execute(select(work)).all()
            assert due_before == conn.execute(select(retirements).order_by(retirements.c.retirement_id)).all()
        with pytest.raises(PayloadLedgerError):
            preview_purge(ledger_db, replace(binding, root_id="0" * 32), cutoff=cutoff, cursor=PurgeCursor(), limit=1)

    def test_preview_refuses_incomplete_retained_run_even_with_no_candidates(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        # This low-level fixture inserts the header but omits the empty
        # publication normally written by RunLifecycleRepository.
        writer = _writer(ledger_db, tmp_path)
        with pytest.raises(PayloadLedgerError, match="exact admission publication"):
            preview_purge(ledger_db, writer.binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)

    def test_maximum_page_looks_ahead_without_losing_the_next_member(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.authority import retire_staging_on
        from tests.unit.core.payload_ledger.test_admission import _reserve
        from tests.unit.core.payload_ledger.test_attempts import _Ledger

        stage = _reserve(ledger_db, tmp_path)
        keys = tuple(f"{index:064x}" for index in range(101))
        ledger = _Ledger(ledger_db, stage.binding, stage.staging)
        ledger.seal(ledger.claim(*keys))
        with ledger_db.write_connection() as conn:
            retire_staging_on(conn, stage.binding, stage.staging, retirement_id="staging-closed")
        first = preview_purge(ledger_db, stage.binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=100)
        assert first.has_more and len(first.retirements) == 100
        second = preview_purge(ledger_db, stage.binding, cutoff=_CUTOFF, cursor=first.next_cursor, limit=100)
        assert not second.has_more and len(second.retirements) == 1
        assert tuple(item.sha256 for item in first.retirements + second.retirements) == keys

    def test_selection_rejects_invalid_bounds_and_wrong_registration(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payload")
        with ledger_db.read_only_connection() as conn:
            with pytest.raises(PayloadLedgerError):
                discover_on(conn, binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)
            for limit in (0, 101, True):
                with pytest.raises(PayloadLedgerError):
                    dry_run_on(conn, binding, cutoff=_CUTOFF, cursor=PurgeCursor(), limit=limit)
            for cutoff in (_CUTOFF.replace(tzinfo=None), datetime.max.replace(tzinfo=UTC)):
                with pytest.raises(PayloadLedgerError):
                    dry_run_on(conn, binding, cutoff=cutoff, cursor=PurgeCursor(), limit=100)
            with pytest.raises(PayloadLedgerError):
                dry_run_on(conn, replace(binding, root_id="0" * 32), cutoff=_CUTOFF, cursor=PurgeCursor(), limit=1)


def test_cursor_requires_exact_continuations() -> None:
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(work_id="blocked")
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(after_sha256=X)
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(work_id="blocked", after_sha256="A" * 64)
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(run=DueCursor(_CUTOFF.replace(tzinfo=None), "item"))
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(share=DueCursor(_CUTOFF, ""))
    with pytest.raises(PayloadLedgerError):
        PurgeCursor(recovery=WorkCursor(_CUTOFF, "a" * 65))


class TestDiscoverySQLite(DiscoveryCases):
    """SQLite candidate order and replay."""
