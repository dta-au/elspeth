"""SQLite observations at the unissued CLOSE and D19 retirement commit boundaries."""

from __future__ import annotations

import os
from collections.abc import Generator, Iterator
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAttemptError, PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_retirements_table as receipts
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import effects, issuance, retirement
from elspeth.core.payload_ledger.protection import has_live_sources_on
from elspeth.core.payload_ledger.publication import matches_publication_on
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_executor import _cutoff, _file, _orphan, _retired
from tests.unit.core.payload_ledger.test_files import DATA, KEY, LOCAL
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_reconciliation import _scan
from tests.unit.core.payload_ledger.test_retirement import _finish, _terminal_token


@pytest.fixture
def writer(tmp_path: Path) -> Iterator[_Writer]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        store = active_run_payload(db, tmp_path / "payload", "borrower")
        yield _Writer(db, store.binding, store.authority)


@pytest.fixture
def observer(writer: _Writer) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(writer.db.connection_string, create_tables=False, read_only=True) as db:
        yield db


def _store(writer: _Writer) -> LedgerStore:
    return LedgerStore(writer.db, writer.binding, writer.authority, limits=limits(), reopen_policy=LOCAL, max_members=1)


def _yield_before_issue(writer: _Writer, observer: LandscapeDB, origin: str) -> issuance.Reservation:
    db, binding = writer.db, writer.binding
    path = _file(binding, KEY)
    if origin == "ACTIVE":
        assert _retired(db, path.parents[2], DATA) == (binding, (KEY,))
        cutoff = _cutoff(db)
        with db.write_connection() as conn:
            (stage,) = retirement.retirement_page_on(conn, binding, cutoff=cutoff)
            retirement.retire_on(conn, binding, stage, retirement_id="stage", actor_id="owner")
        assert path.read_bytes() == DATA
    else:
        if origin == "DELETED":
            with db.write_connection() as conn:
                conn.execute(
                    digests.insert().values(namespace=binding.namespace, sha256=KEY, state="DELETED", incarnation=7, protection_hint=0)
                )
        assert _orphan(binding, DATA) == KEY
    with observer.connection() as conn:
        assert not has_live_sources_on(conn, binding, (KEY,))
        original = conn.execute(select(digests.c.incarnation, digests.c.byte_receipt)).one_or_none()
    stop = Event()
    confirmed: list[issuance.Reservation] = []
    nominate, confirm = effects.nominate, issuance.confirm_reservation_on

    def listing(root: PayloadBinding) -> Generator[effects.CanonicalNomination | effects.UnattributedName]:
        yield from nominate(root)
        if origin != "ACTIVE":
            path.rename(path.parents[2] / "removed-after-listing")

    def pause(conn: Connection, item: issuance.Reservation) -> bool:
        assert confirm(conn, item)
        with observer.connection() as reader:
            assert confirm(reader, item)
        assert path.exists() == (origin == "ACTIVE")
        confirmed.append(item)
        stop.set()
        return True

    with (
        patch.object(effects, "nominate", listing),
        patch.object(issuance, "confirm_reservation_on", pause),
        patch.object(os, "unlink", wraps=os.unlink) as unlink,
        _scan(db, binding, stop=stop) as scan,
    ):
        result = scan.step().ledger
        unlink.assert_not_called()
    (item,) = confirmed
    assert item.origin == origin and item.member.sha256 == KEY
    assert (item.member.incarnation, item.original_receipt) == (original if original is not None else (1, None))
    assert result.stopped and result.closed and result.epoch == item.epoch and result.close_id is not None
    with observer.connection() as conn:
        assert issuance.confirm_close_on(conn, item.epoch, close_id=result.close_id)
        assert conn.execute(select(reservations.c.state, reservations.c.disposition_id)).one() == ("RETURNED", result.close_id)
        assert conn.execute(select(permits)).first() is None
    return item


@pytest.mark.parametrize("origin", ["DELETED", "ABSENT", "ACTIVE"])
def test_closed_reconcile_preserves_origin_and_borrow_authority(writer: _Writer, observer: LandscapeDB, origin: str) -> None:
    item = _yield_before_issue(writer, observer, origin)
    with observer.connection() as conn:
        state, version, receipt, epoch = conn.execute(
            select(digests.c.state, digests.c.incarnation, digests.c.byte_receipt, digests.c.purge_epoch)
        ).one()
        assert state == ("DELETED" if origin == "DELETED" else "ACTIVE")
        assert (version, receipt, epoch) == (item.member.incarnation, item.original_receipt, None)
    store = _store(writer)
    if origin != "ACTIVE":
        assert receipt is None
        with pytest.raises(PayloadAttemptError, match="current receipt"):
            store.adopt(KEY, deadline=monotonic() + 10)
        with observer.connection() as conn:
            for table in (claims, attempts):
                assert conn.execute(select(table)).first() is None
            assert conn.execute(select(publications.c.owner_table, publications.c.member_count)).one() == ("runs", 0)
        return
    assert receipt is not None
    sealed = store.adopt(KEY, deadline=monotonic() + 10)
    assert sealed.members[0].byte_receipt == receipt
    with writer.transaction() as conn:
        publication = writer.publish(conn, (sealed,), (PayloadAssociation("borrowed", KEY, True),))
    with observer.connection() as conn:
        assert matches_publication_on(conn, publication)
        assert has_live_sources_on(conn, writer.binding, (KEY,))
    with _scan(writer.db, writer.binding) as scan, patch.object(os, "unlink", wraps=os.unlink) as unlink:
        recount = scan.step().ledger
        assert recount.nominated == (KEY,) and recount.withdrawn and not recount.dispositions
        unlink.assert_not_called()
    assert store.read_held(sealed, KEY) == DATA


@pytest.mark.parametrize("origin", ["DELETED", "ABSENT"])
def test_revival_after_a_closed_reservation_advances_only_a_deleted_incarnation(
    writer: _Writer, observer: LandscapeDB, origin: str
) -> None:
    """No request ever named the reserved version, so a digest that had no record keeps its first version for its first writer."""
    item = _yield_before_issue(writer, observer, origin)
    sealed = _store(writer).acquire(DATA, deadline=monotonic() + 10)
    assert sealed.members[0].incarnation == item.member.incarnation + (origin == "DELETED")
    with observer.connection() as conn:
        assert conn.execute(select(digests.c.state, digests.c.incarnation)).one() == ("ACTIVE", sealed.members[0].incarnation)


@pytest.mark.parametrize("inconsistent", [False, True], ids=["valid", "lost-clamp"])
def test_d19_early_retirement_then_reconcile_requires_mark(writer: _Writer, observer: LandscapeDB, inconsistent: bool) -> None:
    db, binding = writer.db, writer.binding
    sealed = _store(writer).acquire(DATA, deadline=monotonic() + 10)
    with writer.transaction() as conn:
        writer.publish(conn, (sealed,), (PayloadAssociation("critical", KEY, True),))
    cutoff = _finish(writer)
    run_state = select(runs.c.payloads_purged_at, runs.c.reproducibility_grade)
    with observer.connection() as conn:
        assert conn.execute(run_state).one() == (None, Grade.REPLAY_REPRODUCIBLE)
        assert conn.execute(select(digests.c.state)).scalar_one() == "ACTIVE"
    with db.write_connection() as conn:
        (candidate,) = retirement.retirement_page_on(conn, binding, cutoff=cutoff)
    assert candidate.sha256 == KEY and candidate.holder == writer.authority.holder

    def check_commit() -> None:
        with observer.connection() as reader:
            assert reader.execute(select(receipts.c.retirement_id, receipts.c.state)).one() == ("decision", "DUE")
            mark, grade = reader.execute(run_state).one()
            assert mark is not None
            assert grade == Grade.ATTRIBUTABLE_ONLY
            assert receipt.critical and retirement.matches_retirement_on(reader, receipt)

    path = _file(binding, KEY)
    with _terminal_token(db, candidate) as token:
        with fenced_leader_transaction(db.engine, token=token, window_seconds=80, verb="retire") as conn:
            receipt = retirement.retire_on(conn, binding, candidate, retirement_id="decision", actor_id="operator", token=token)
        # Observe the commit before even releasing the terminal seat.
        check_commit()
        assert path.read_bytes() == DATA
    if inconsistent:
        with db.write_connection() as conn:
            assert conn.execute(runs.update().values(reproducibility_grade=Grade.REPLAY_REPRODUCIBLE)).rowcount == 1

    remove = os.unlink

    def observe_unlink(name: str, *, dir_fd: int) -> None:
        assert name == KEY and os.path.samestat(os.fstat(dir_fd), path.parent.stat())
        check_commit()
        remove(name, dir_fd=dir_fd)

    with _scan(db, binding) as scan, patch.object(os, "unlink", side_effect=observe_unlink) as unlink:
        result = scan.step().ledger
        assert result.nominated == (KEY,) and not result.retirements
        if inconsistent:
            unlink.assert_not_called()
            assert result.quarantine_ids and result.withdrawn and path.read_bytes() == DATA
        else:
            unlink.assert_called_once()
            assert result.physical_removals == 1 and not path.exists()
