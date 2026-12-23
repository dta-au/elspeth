"""A cleanly closed oversized purge can retain an unissued group reservation."""

from __future__ import annotations

import errno
import fcntl
import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadPermitState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_epochs_table as epochs
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import executor, issuance, removals
from elspeth.core.payload_ledger.arbitration import PayloadDeadlineError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.liveness import AdvisoryFallback
from elspeth.core.payload_ledger.protection import PayloadProtectionError
from elspeth.core.retention.purge import _POLICY
from tests.unit.core.payload_ledger.test_executor import _approval, _connected, _file, _policy
from tests.unit.core.payload_ledger.test_store import _store
from tests.unit.core.payload_ledger.test_store import sqlite_ledger as sqlite_ledger


@pytest.mark.parametrize("readback", ["confirmed", "mismatch", "unrelated"])
def test_interrupted_disposition_requires_exact_readback(ledger_db: LandscapeDB, tmp_path: Path, readback: str) -> None:
    binding, keys, cutoff = _connected(ledger_db, tmp_path)
    qualification = _approval(ledger_db, binding)
    original = issuance.confirm_disposition_on
    observations: list[tuple[Connection, issuance.Issuance, PayloadPermitState, str]] = []

    def observe(conn: Connection, permit: issuance.Issuance, *, state: PayloadPermitState, disposition_id: str) -> bool:
        observations.append((conn, permit, state, disposition_id))
        if len(observations) == 1:
            if readback == "unrelated":
                raise OSError("confirmation interrupted")
            raise PayloadDeadlineError("confirmation cutoff")
        return original(conn, permit, state=state, disposition_id="wrong" if readback == "mismatch" else disposition_id)

    def invoke() -> executor.PurgePass:
        return executor.execute_purge_pass(
            ledger_db, binding, max_batches=4, cutoff=cutoff, actor_id="operator", policy=_policy(), qualification=qualification
        )

    with patch.object(issuance, "confirm_disposition_on", observe), patch.object(os, "unlink", wraps=os.unlink) as unlink:
        if readback == "confirmed":
            partial = invoke()
            (batch,) = partial.batches
            assert batch.stopped and batch.more and batch.closed and not batch.unresolved
            assert partial.exit_code == 1 and partial.physical_removals == 1
            (receipt,) = batch.dispositions
            assert observations[0][1:] == (receipt.issuance, PayloadPermitState.REMOVED, receipt.disposition_id)
        else:
            with pytest.raises(PayloadCommitUnknown) as failure:
                invoke()
            assert isinstance(failure.value.__cause__, OSError if readback == "unrelated" else PayloadDeadlineError)
        unlink.assert_called_once()
    assert len(observations) >= 2
    assert all(item[0] is not observations[0][0] and item[1:] == observations[0][1:] for item in observations[1:])
    with ledger_db.read_only_connection() as conn:
        _, permit, state, operation = observations[0]
        assert original(conn, permit, state=state, disposition_id=operation)
    if readback == "confirmed":
        completed = invoke()
        assert completed.complete and completed.physical_removals == len(keys) - 1 and not completed.absent


@pytest.mark.parametrize(("fallback", "cap"), [(False, 10), (True, 2)], ids=["exclusive", "db-only"])
def test_closed_group_defers_only_unsettled_members_until_followup(
    ledger_db: LandscapeDB, tmp_path: Path, fallback: bool, cap: int
) -> None:
    db = ledger_db
    # One more member than the production batch allows, including the shared input.
    binding, keys, cutoff = _connected(db, tmp_path, outputs=cap)
    content = {key: _file(binding, key).read_bytes() for key in keys}
    qualification = _approval(db, binding)
    limits = RunPayloadPolicy.for_storage(shared=False).limits
    writer = replace(_store(db, tmp_path), limits=limits)

    def invoke() -> executor.PurgePass:
        unavailable = patch.object(fcntl, "flock", side_effect=OSError(errno.ENOSYS, "fixture unavailable"))
        with unavailable if fallback else nullcontext():
            result = executor.execute_purge_pass(
                db, binding, max_batches=1, cutoff=cutoff, actor_id="operator", policy=_POLICY, qualification=qualification
            )
        (batch,) = result.batches
        assert batch.fallback is (AdvisoryFallback.FLOCK if fallback else None)
        assert not batch.unresolved and not batch.contention
        assert len(batch.dispositions) <= cap
        return result

    for _ in range(6):
        partial = invoke()
        (batch,) = partial.batches
        if batch.closed and batch.pending and batch.pending[0].state == "ADMITTED":
            break
        assert batch.more and not batch.dispositions
    else:
        pytest.fail("Expected the oversized group to finish admission across invocations")

    assert partial.exit_code == 1 and not partial.complete
    assert partial.physical_removals == cap
    (held,) = partial.pending_members
    (plan,) = batch.pending
    assert held.work_id == plan.work_id and plan.member_count == len(keys)
    assert held.incarnation == 1 and held.sha256 in keys

    def read_hold() -> str:
        with db.connection() as conn:
            (row,) = conn.execute(select(reservations).where(reservations.c.state == "HELD"))
            assert (row.work_id, row.sha256, row.incarnation) == (held.work_id, held.sha256, held.incarnation)
            assert conn.scalar(select(epochs.c.state).where(epochs.c.epoch_id == row.epoch_id)) == "CLOSED"
            assert conn.execute(select(permits).where(permits.c.sha256 == held.sha256)).first() is None
            assert conn.execute(select(digests.c.state, digests.c.purge_epoch).where(digests.c.sha256 == held.sha256)).one() == (
                "DELETING",
                row.epoch_id,
            )
            return row.epoch_id

    original_epoch = read_hold()
    # The process that began the removal is this one, so the wait for it could not end here.
    with (
        patch.object(removals, "wait_for_removal", side_effect=PayloadProtectionError("waits for the removal")) as waits,
        pytest.raises(PayloadProtectionError, match="waits for the removal"),
    ):
        writer.acquire(content[held.sha256], deadline=monotonic() + 10)
    waits.assert_called_once()
    with db.connection() as conn:
        assert conn.execute(select(attempts).where(attempts.c.holder_id == writer.authority.holder.holder_id)).first() is None

    # No follow-up yet. A settled sibling can already take a new incarnation.
    sibling = batch.dispositions[0].issuance.reservation.member.sha256
    revived = writer.acquire(content[sibling], deadline=monotonic() + 10)
    assert revived.members[0].incarnation == 2
    assert writer.read_held(revived, sibling) == content[sibling]
    assert read_hold() == original_epoch

    completed = invoke()
    assert completed.complete and completed.exit_code == 0 and not completed.pending_members
    assert completed.physical_removals == 1 and not _file(binding, held.sha256).exists()
    (outcome,) = completed.batches[0].dispositions
    assert outcome.issuance.reservation.member == held
    assert outcome.issuance.reservation.epoch.epoch_id != original_epoch
    with db.connection() as conn:
        assert conn.scalar(select(work.c.state).where(work.c.work_id == plan.work_id)) == "COMPLETE"
        assert conn.execute(select(reservations).where(reservations.c.state == "HELD")).first() is None
        assert set(conn.scalars(select(permits.c.sha256).where(permits.c.state == "REMOVED"))) == set(keys)
    assert writer.read_held(revived, sibling) == content[sibling]
    released = writer.acquire(content[held.sha256], deadline=monotonic() + 10)
    assert released.members[0].incarnation == 2
    assert writer.read_held(released, held.sha256) == content[held.sha256]
