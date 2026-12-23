"""A refused purge gives back what earlier removals left reserved, and removes nothing.

A run which writes reserved or frozen content is refused. Each case interrupts
a removal, refuses the next command as a server with synchronous standbys does,
and then lets a run write the same bytes.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import DEFAULT, patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import closure, effects, executor, issuance
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadRemovalRefused
from elspeth.core.payload_ledger.protection import quarantine_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_arbitration import limits, purge
from tests.unit.core.payload_ledger.test_executor import (
    _approved,
    _connected,
    _execute,
    _file,
    _killed,
    _orphan,
    _outstanding,
    _policy,
    _reconcile,
    _retired,
)

_CLEAR = "No unfinished removal holds content that a run needs."


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


def _refuse(_: Connection) -> None:
    raise PayloadRemovalRefused("refused.")


@contextmanager
def _removals_refused() -> Iterator[None]:
    with (
        patch.object(executor, "require_removal_route", side_effect=_refuse),
        patch.object(effects, "require_removal_route", side_effect=_refuse),
        patch.object(os, "unlink", side_effect=AssertionError("A refused command removed a file")),
    ):
        yield


def _refused(db: LandscapeDB, binding: PayloadBinding, *, reconcile: bool = False, policy: executor.PurgePolicy | None = None) -> str:
    with _removals_refused(), pytest.raises(PayloadRemovalRefused) as refusal:
        _reconcile(db, binding, ()) if reconcile else _execute(db, binding, policy=policy)
    prefix, _, note = str(refusal.value).partition(" ")
    assert prefix == "refused."
    return note


def _write(db: LandscapeDB, tmp_path: Path, *content: bytes) -> None:
    store = active_run_payload(db, tmp_path / "payload", "later")
    for payload in content:
        assert store.retrieve(store.store(payload)) == payload


def _states(db: LandscapeDB) -> tuple[set[str], set[str], set[str]]:
    with db.read_only_connection() as conn:
        work_states, member_states, digest_states = (
            {str(state) for state in conn.scalars(select(column))} for column in (work.c.state, members.c.state, digests.c.state)
        )
    return work_states, member_states, digest_states


@pytest.mark.parametrize("reconcile", [False, True])
def test_a_reserved_payload_is_active_again_and_a_run_can_write_it(ledger_db: LandscapeDB, tmp_path: Path, reconcile: bool) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding)
    assert _states(ledger_db) == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})

    assert _refused(ledger_db, binding, reconcile=reconcile) == _CLEAR

    assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})
    assert _file(binding, key).read_bytes() == b"content"
    with ledger_db.read_only_connection() as conn:
        assert conn.scalars(select(reservations.c.state)).all() == ["RETURNED"]
        assert conn.scalar(select(permits.c.issuance_id)) is None
        assert conn.scalar(select(events.c.event_id).where(events.c.evidence_json.contains('"action": "return"'))) is not None
    _write(ledger_db, tmp_path, b"content")


def test_a_returned_payload_is_removed_by_the_next_accepted_purge(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding)
    _refused(ledger_db, binding)
    assert _execute(ledger_db, binding).physical_removals == 1
    assert not _file(binding, key).exists()


def test_a_reserved_orphan_can_be_written_by_a_run(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    key = _orphan(binding, b"content")
    with _killed(effects.PayloadIssuer, "issue"):
        _reconcile(ledger_db, binding, (key,))
    assert _refused(ledger_db, binding) == _CLEAR
    # The file exists, so its digest does not say DELETED.
    assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})
    assert _file(binding, key).read_bytes() == b"content"
    _write(ledger_db, tmp_path, b"content")


def test_a_file_without_a_record_is_given_back_again_without_being_verified(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    """Nothing relies on it, so a file that does not match its name must not hold its digest."""
    binding = provision_payload_root(ledger_db, tmp_path / "payload")
    key = _orphan(binding, b"content")
    with _killed(effects.PayloadIssuer, "issue"):
        _reconcile(ledger_db, binding, (key,))
    assert _refused(ledger_db, binding) == _CLEAR
    _tampered(_file(binding, key))
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
        assert _reconcile(ledger_db, binding, (key,)).dispositions[0].state == "FAILED"
    assert _refused(ledger_db, binding) == _CLEAR
    assert _states(ledger_db)[2] == {"ACTIVE"} and _file(binding, key).exists()


def test_an_admitted_group_is_given_back_in_pages(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding, cutoff=cutoff)
    assert _states(ledger_db)[:2] == ({"ADMITTED"}, {"RESERVED"})
    assert _refused(ledger_db, binding, policy=replace(_policy(), page_size=1)) == _CLEAR
    assert _states(ledger_db) == ({"COMPLETE"}, {"RELEASED"}, {"ACTIVE"})
    content = [_file(binding, key).read_bytes() for key in keys]
    _write(ledger_db, tmp_path, *content)


def test_a_group_given_back_is_removed_by_the_next_accepted_purge(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding, cutoff=cutoff)
    _refused(ledger_db, binding)
    assert _execute(ledger_db, binding, cutoff=cutoff).physical_removals == len(keys)


@pytest.mark.parametrize("stopped", [effects.EffectStopped, PayloadDeadlineError, PayloadContentionError, PayloadCommitUnknown])
@pytest.mark.parametrize("next_command", ["refused", "accepted"])
def test_an_interrupted_return_can_only_continue(
    ledger_db: LandscapeDB, tmp_path: Path, next_command: str, stopped: type[Exception]
) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    policy = replace(_policy(), page_size=1)
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding, cutoff=cutoff)
    change = closure.return_closure_on
    calls = 0

    def interrupted(
        conn: Connection, binding: PayloadBinding, plan: closure.ClosurePlan, *, verified: frozenset[str], limit: int
    ) -> closure.ClosurePlan:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise stopped("stopped")
        return change(conn, binding, plan, verified=verified, limit=limit)

    with patch.object(closure, "return_closure_on", side_effect=interrupted):
        assert _refused(ledger_db, binding, policy=policy).startswith("Unfinished removals were not all given back")
    assert _states(ledger_db)[:2] == ({"ADMITTED"}, {"RELEASED", "RESERVED"})
    with purge(ledger_db, binding) as scope, scope.transaction() as conn:
        (plan,) = closure.pending_closures_on(conn, binding)
        reservation, *_ = issuance.held_reservations_on(conn, binding, work_id=plan.work_id, limit=1)
        with pytest.raises(PayloadLedgerError, match="Incomplete admission"):
            issuance._require_plan(conn, binding, reservation.member, admitted=True)

    if next_command == "refused":
        assert _refused(ledger_db, binding) == _CLEAR
    else:
        with patch.object(os, "unlink", side_effect=AssertionError("The returned group lost a file")):
            result = _execute(ledger_db, binding, cutoff=cutoff, policy=replace(policy, max_pages=1))
        assert result.withdrawn == (plan.work_id,)
    with ledger_db.read_only_connection() as conn:
        assert conn.scalar(select(work.c.state).where(work.c.work_id == plan.work_id)) == "COMPLETE"
    assert _execute(ledger_db, binding, cutoff=cutoff).physical_removals == len(keys)


def test_a_quarantine_stops_a_return_that_has_begun(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    policy = replace(_policy(), page_size=1)
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding, cutoff=cutoff)
    change = closure.return_closure_on
    with patch.object(closure, "return_closure_on", side_effect=[DEFAULT, effects.EffectStopped("stopped")], wraps=change):
        _refused(ledger_db, binding, policy=policy)
    assert _states(ledger_db)[:2] == ({"ADMITTED"}, {"RELEASED", "RESERVED"})
    with purge(ledger_db, binding) as scope, scope.transaction() as conn:
        (plan,) = closure.pending_closures_on(conn, binding)
        held, *_ = issuance.held_reservations_on(conn, binding, work_id=plan.work_id, limit=1)
        member = held.member
        quarantine_on(
            conn,
            binding,
            sha256=member.sha256,
            incarnation=member.incarnation,
            work_id=plan.work_id,
            reason="closure_provenance",
            actor_id="auditor",
        )
    before = _states(ledger_db)
    with patch.object(os, "unlink", side_effect=AssertionError("A quarantined group lost a file")):
        result = _execute(ledger_db, binding, cutoff=cutoff)
    assert result.withdrawn == () and _states(ledger_db) == before
    assert all(_file(binding, key).exists() for key in keys)


def test_a_withdrawal_page_can_be_exactly_full(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    with _killed(closure, "admit_page_on"):
        _execute(ledger_db, binding, cutoff=cutoff)
    assert _states(ledger_db)[:2] == ({"APPROVED"}, {"VERIFIED"})
    assert _refused(ledger_db, binding, policy=replace(_policy(), page_size=len(keys))) == _CLEAR
    assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})


def test_a_partly_reserved_group_is_given_back(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    policy = replace(_policy(), arbitration=replace(limits(), batch_limit=1, fallback_batch_limit=1))
    cursor = None
    while "RESERVED" not in _states(ledger_db)[1]:
        cursor = _execute(ledger_db, binding, cutoff=cutoff, policy=policy, cursor=cursor).cursor
    work_states, member_states, _ = _states(ledger_db)
    assert "APPROVED" in work_states and "VERIFIED" in member_states
    assert _refused(ledger_db, binding) == _CLEAR
    assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})
    _write(ledger_db, tmp_path, *(_file(binding, key).read_bytes() for key in keys))


def test_an_approved_plan_without_reservations_is_withdrawn(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    _approved(ledger_db, binding, key)
    assert _refused(ledger_db, binding) == _CLEAR
    assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})
    _write(ledger_db, tmp_path, b"content")


def _tampered(path: Path) -> None:
    path.write_bytes(b"changed")


@pytest.mark.parametrize(("damage", "returned"), [(None, True), (Path.unlink, False), (_tampered, False)])
def test_content_with_an_earlier_permit_needs_its_verified_file(
    ledger_db: LandscapeDB, tmp_path: Path, damage: Callable[[Path], None] | None, returned: bool
) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
        assert _execute(ledger_db, binding).dispositions[0].state == "FAILED"
    if damage is not None:
        damage(_file(binding, key))
    note = _refused(ledger_db, binding)
    if returned:
        assert note == _CLEAR
        assert _states(ledger_db) == ({"WITHDRAWN"}, {"RELEASED"}, {"ACTIVE"})
        _write(ledger_db, tmp_path, b"content")
    else:
        assert note.startswith("1 payload(s) stay held") and "Empty synchronous_standby_names, finish the purge" in note
        assert _states(ledger_db) == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})


def _replaced(path: Path) -> None:
    other = path.with_name("other")
    other.write_bytes(b"changed")
    other.replace(path)


@pytest.mark.parametrize("change", [_replaced, _tampered])
def test_a_file_changed_while_it_is_verified_is_not_given_back(
    ledger_db: LandscapeDB, tmp_path: Path, change: Callable[[Path], None]
) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
        assert _execute(ledger_db, binding).dispositions[0].state == "FAILED"
    verify = effects._verify_bytes

    def verified_then_changed(fd: int, sha256: str) -> None:
        verify(fd, sha256)
        change(_file(binding, key))

    with patch.object(effects, "_verify_bytes", side_effect=verified_then_changed) as reads:
        assert _refused(ledger_db, binding).startswith("1 payload(s) stay held")
    reads.assert_called_once()
    assert _states(ledger_db) == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})


def test_a_group_too_large_to_verify_names_a_way_out_that_works(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
        assert _execute(ledger_db, binding).dispositions[0].state == "FAILED"
    with patch.object(effects, "file_verified", side_effect=PayloadDeadlineError("No time left")):
        note = _refused(ledger_db, binding)
    assert note.startswith("Unfinished removals were not all given back") and "empty synchronous_standby_names, finish the purge" in note
    assert _states(ledger_db) == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})
    # The names are empty again: the pending purge finishes.
    assert _execute(ledger_db, binding).physical_removals == 1
    assert not _file(binding, key).exists()


@pytest.mark.parametrize("outstanding", [False, True])
def test_a_return_page_checks_earlier_permits_itself(ledger_db: LandscapeDB, tmp_path: Path, outstanding: bool) -> None:
    if outstanding:
        approval, pending = _outstanding(ledger_db, tmp_path)
        binding, key = approval.binding, pending.reservation.member.sha256
        reason = "removal has begun"
    else:
        binding, (key,) = _retired(ledger_db, tmp_path, b"content")
        with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "blocked")):
            assert _execute(ledger_db, binding).dispositions[0].state == "FAILED"
        reason = "requires its verified file"
    before = _states(ledger_db)
    verified = frozenset({key}) if outstanding else frozenset()
    with ledger_db.write_connection() as conn:
        (plan,) = closure.pending_closures_on(conn, binding, after=None, limit=2)
        with pytest.raises(issuance.PayloadIssuanceError, match=reason):
            closure.return_closure_on(conn, binding, plan, verified=verified, limit=2)
    assert _states(ledger_db) == before == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})


def test_an_outstanding_permit_stays_held(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    approval, pending = _outstanding(ledger_db, tmp_path)
    assert _refused(ledger_db, approval.binding).startswith("1 payload(s) stay held")
    with ledger_db.read_only_connection() as conn:
        assert issuance.confirm_pending_on(conn, pending)


def test_a_partly_removed_group_stays_held(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    unlink = os.unlink

    def second_blocked(name: str, *, dir_fd: int) -> None:
        if name == keys[1]:
            raise PermissionError(errno.EACCES, "blocked")
        unlink(name, dir_fd=dir_fd)

    with patch.object(os, "unlink", side_effect=second_blocked):
        assert _execute(ledger_db, binding, cutoff=cutoff).physical_removals == len(keys) - 1
    assert _refused(ledger_db, binding).startswith("1 payload(s) stay held")
    assert _states(ledger_db)[0] == {"ADMITTED"} and _file(binding, keys[1]).exists()
    assert _execute(ledger_db, binding, cutoff=cutoff).physical_removals == 1
    assert _states(ledger_db)[0] == {"COMPLETE"}


def test_a_quarantined_group_stays_held(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding, (key,) = _retired(ledger_db, tmp_path, b"content")
    with _killed(effects.PayloadIssuer, "issue"):
        _execute(ledger_db, binding)
    with ledger_db.read_only_connection() as conn:
        work_id = conn.execute(select(work.c.work_id)).scalar_one()
    with purge(ledger_db, binding) as scope, scope.transaction() as conn:
        quarantine_on(conn, binding, sha256=key, incarnation=1, work_id=work_id, reason="closure_provenance", actor_id="auditor")
    assert _refused(ledger_db, binding).startswith("1 payload(s) stay held")
    assert _states(ledger_db) == ({"ADMITTED"}, {"RESERVED"}, {"DELETING"})
