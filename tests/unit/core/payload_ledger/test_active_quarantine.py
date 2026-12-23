"""Exercise unresolved quarantine with independent, real RUN owners."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAttemptError, PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_acquisition_quarantines_table as links
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import payload_quarantine_table as quarantine
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.payload_ledger import discrepancy, files, retirement
from elspeth.core.payload_ledger.protection import has_live_sources_on, quarantine_on
from elspeth.core.payload_ledger.publication import matches_publication_on
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_closure import _drive, _start
from tests.unit.core.payload_ledger.test_executor import _cutoff, _execute, _file, _retired
from tests.unit.core.payload_ledger.test_files import DATA, KEY
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_reconcile_retirement import _store
from tests.unit.core.payload_ledger.test_reconciliation import _scan
from tests.unit.core.payload_ledger.test_retirement import _finish, _retire


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as ledger:
        yield ledger


def _writer(db: LandscapeDB, root: Path, run_id: str) -> _Writer:
    store = active_run_payload(db, root / "payload", run_id)
    return _Writer(db, store.binding, store.authority)


def _quarantine(db: LandscapeDB, binding: PayloadBinding) -> str:
    with db.write_connection() as conn:
        return quarantine_on(
            conn, binding, sha256=KEY, incarnation=1, work_id="review", reason="closure_member_incarnation", actor_id="operator"
        )


def test_quarantine_allows_active_claims_and_fences_deletion(db: LandscapeDB, tmp_path: Path) -> None:
    first = _writer(db, tmp_path, "first")
    second = _writer(db, tmp_path, "second")
    binding = first.binding
    original = _store(first).acquire(DATA, deadline=monotonic() + 10).members[0]
    path = _file(binding, KEY)
    path.unlink()
    with patch.object(discrepancy, "record_repair_on", wraps=discrepancy.record_repair_on) as record:
        repaired = _store(first).acquire(DATA, deadline=monotonic() + 10)
    record.assert_called_once()
    observation = record.call_args.args[2]
    proof = record.call_args.kwargs["proof"]
    event = observation.event_id
    inode = path.stat().st_ino
    hit = _store(first).acquire(DATA, deadline=monotonic() + 10)
    borrow = _store(second).adopt(KEY, deadline=monotonic() + 10)
    assert path.stat().st_ino == inode
    assert hit.attempt_id != borrow.attempt_id
    for owner, sealed in ((first, hit), (second, borrow)):
        name = owner.authority.holder.holder_id
        (member,) = sealed.members
        assert (member.byte_receipt, member.incarnation, member.quarantine_ids) == (original.byte_receipt, 1, (event,))
        assert _store(owner).read_held(sealed, KEY) == DATA
        with owner.transaction() as conn:
            publication = owner.publish(conn, (sealed,), (PayloadAssociation("payload", KEY, True),), operation=name, publication_id=name)
        with db.connection() as conn:
            assert matches_publication_on(conn, publication)
            assert conn.execute(select(claims.c.holder_id, claims.c.state).where(claims.c.attempt_id == sealed.attempt_id)).one() == (
                name,
                "SEALED",
            )
            assert conn.execute(select(links.c.sha256, links.c.original_event_id).where(links.c.attempt_id == sealed.attempt_id)).one() == (
                KEY,
                event,
            )
    _finish(first)
    cutoff = _finish(second)
    with db.write_connection() as conn:
        candidates = retirement.retirement_page_on(conn, binding, cutoff=cutoff)
    assert {c.holder for c in candidates} == {first.authority.holder, second.authority.holder}
    for candidate in candidates:
        with pytest.raises(retirement.PayloadRetirementQuarantined):
            _retire(first if candidate.holder == first.authority.holder else second, candidate)
    assert path.read_bytes() == DATA
    with db.write_connection() as conn:
        repair_id = conn.execute(select(quarantine.c.repair_event_id).where(quarantine.c.original_event_id == event)).scalar_one()
        assert repair_id is not None
        discrepancy.clear_quarantine_on(
            conn, binding, observation, repaired, proof=proof, repair_event_id=repair_id, operation_id="clear", actor_id="operator"
        )
    for candidate in candidates:
        owner = first if candidate.holder == first.authority.holder else second
        _retire(owner, candidate, retirement_id=candidate.holder.holder_id)
    with db.connection() as conn:
        assert not has_live_sources_on(conn, binding, (KEY,))
    _quarantine(db, binding)
    with _scan(db, binding) as scan:
        result = scan.step().ledger
        assert result.nominated == (KEY,) and result.physical_removals == 0
    assert path.read_bytes() == DATA


@pytest.mark.parametrize("deleted", [True, False])
def test_quarantine_fences_new_incarnations(db: LandscapeDB, tmp_path: Path, deleted: bool) -> None:
    if deleted:
        binding, keys = _retired(db, tmp_path, DATA)
        assert keys == (KEY,) and _execute(db, binding).physical_removals == 1
    # The writer starts after the removal: purge leaves given-up content while a run that started earlier is live.
    writer = _writer(db, tmp_path, "new")
    assert not deleted or writer.binding == binding
    _quarantine(db, writer.binding)
    with pytest.raises(PayloadAttemptError, match="quarantined"):
        _store(writer).acquire(DATA, deadline=monotonic() + 10)
    with db.connection() as conn:
        assert conn.execute(select(digests.c.state, digests.c.incarnation)).one_or_none() == (("DELETED", 1) if deleted else None)
        assert conn.execute(select(claims).where(claims.c.holder_id == "new")).first() is None
    assert not _file(writer.binding, KEY).exists()


def test_given_up_content_waits_for_the_end_of_a_run_that_started_before_it_was_given_up(db: LandscapeDB, tmp_path: Path) -> None:
    writer = _writer(db, tmp_path, "new")
    assert _retired(db, tmp_path, DATA) == (writer.binding, (KEY,))
    path = _file(writer.binding, KEY)
    # The run may have stored the same bytes without a record so far, so nothing is removed while it lives.
    assert _execute(db, writer.binding).physical_removals == 0
    assert path.read_bytes() == DATA
    _finish(writer)
    assert _execute(db, writer.binding).physical_removals == 1
    assert not path.exists()


def test_borrow_after_confirmed_miss_requires_fresh_verification(db: LandscapeDB, tmp_path: Path) -> None:
    owner = _writer(db, tmp_path, "owner")
    borrower = _writer(db, tmp_path, "borrower")
    store = _store(owner)
    initial = store.acquire(DATA, deadline=monotonic() + 10)
    _file(owner.binding, KEY).unlink()
    with pytest.raises(files.MissingPayloadError) as missing:
        store.read_held(initial, KEY)
    evidence = missing.value.observation
    assert evidence is not None
    with db.connection() as conn:
        assert conn.execute(select(quarantine.c.original_event_id, quarantine.c.clearance_event_id)).one() == (evidence.event_id, None)
    with pytest.raises(files.MissingPayloadError) as refused:
        _store(borrower).adopt(KEY, deadline=monotonic() + 10)
    denial = refused.value.observation
    assert denial is not None
    with db.connection() as conn:
        assert conn.execute(select(attempts.c.state).where(attempts.c.attempt_id == denial.attempt_id)).one() == ("INVALIDATED",)
        assert conn.execute(select(links.c.original_event_id).where(links.c.attempt_id == denial.attempt_id)).one() == (evidence.event_id,)
        assert conn.execute(select(publications).where(publications.c.member_count > 0)).first() is None
    repaired = store.acquire(DATA, deadline=monotonic() + 10)
    sealed = _store(borrower).adopt(KEY, deadline=monotonic() + 10)
    for receipt in (repaired, sealed):
        assert receipt.members[0].incarnation == initial.members[0].incarnation
        assert receipt.members[0].byte_receipt == initial.members[0].byte_receipt
        assert evidence.event_id in receipt.members[0].quarantine_ids
    with borrower.transaction() as conn:
        publication = borrower.publish(conn, (sealed,), (PayloadAssociation("borrowed", KEY, True),))
    with db.connection() as conn:
        assert matches_publication_on(conn, publication)
    assert _store(borrower).read_held(sealed, KEY) == DATA


@pytest.mark.parametrize("blocked", [True, False])
@pytest.mark.parametrize("route", ["purge", "reconcile", "closure"])
def test_quarantine_alone_fences_otherwise_due_bytes(db: LandscapeDB, tmp_path: Path, route: str, blocked: bool) -> None:
    binding, (key,) = _retired(db, tmp_path, DATA)
    assert key == KEY
    cutoff = _cutoff(db)
    with db.write_connection() as conn:
        (candidate,) = retirement.retirement_page_on(conn, binding, cutoff=cutoff)
        retirement.retire_on(conn, binding, candidate, retirement_id="due", actor_id="operator")
    if blocked:
        _quarantine(db, binding)
    with db.connection() as conn:
        assert not has_live_sources_on(conn, binding, (KEY,))
        before = conn.execute(select(digests)).one()
        assert before.state == "ACTIVE" and before.protection_hint == 0 and before.byte_receipt is not None
    path = _file(binding, KEY)
    assert path.read_bytes() == DATA
    with patch.object(os, "unlink", wraps=os.unlink) as unlink:
        if route == "closure":
            plan = _drive(db, binding, _start(db, binding, KEY))
            assert plan.state == ("WITHDRAWN" if blocked else "APPROVED")
        else:
            if route == "purge":
                result = _execute(db, binding)
            else:
                with _scan(db, binding) as scan:
                    result = scan.step().ledger
                assert result.nominated == (KEY,)
            assert result.physical_removals == (0 if blocked else 1)
            if not blocked:
                unlink.assert_called_once()
                assert not path.exists()
                return
        unlink.assert_not_called()
    assert path.read_bytes() == DATA
    with db.connection() as conn:
        assert conn.execute(select(digests)).one() == before
        assert conn.execute(select(reservations)).first() is None
        assert conn.execute(select(permits)).first() is None
