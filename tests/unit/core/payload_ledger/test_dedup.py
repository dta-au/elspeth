"""A verified hit and purge serialize through database authority even without flock."""

import errno
import fcntl
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism
from elspeth.contracts.payload_admission import AcquiredMember, PendingAttempt, VerifiedMember
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadBinding
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import rows_table as rows
from elspeth.core.payload_ledger import closure, files, removals
from elspeth.core.payload_ledger.attempts import matches_attempt_on
from elspeth.core.payload_ledger.liveness import AdvisoryFallback
from elspeth.core.payload_ledger.protection import PayloadProtectionError, has_live_sources_on
from elspeth.core.payload_ledger.publication import matches_publication_on
from elspeth.core.payload_ledger.store import LedgerStore
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_executor import _execute, _file, _retired
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_runtime import promoted, staged
from tests.unit.core.payload_ledger.test_semantics import _row, _source
from tests.unit.core.payload_ledger.test_store import _DATA, _POLICY
from tests.unit.core.payload_ledger.test_store import sqlite_ledger as sqlite_ledger


class DedupCases:
    @pytest.mark.parametrize("claim_first", [True, False], ids=["claim-first", "purge-first"])
    def test_dedup_acquisition_serializes_with_purge(self, ledger_db: LandscapeDB, tmp_path: Path, claim_first: bool) -> None:
        binding, (key,) = _retired(ledger_db, tmp_path, _DATA)
        path = _file(binding, key)
        inode = path.stat()
        assert path.read_bytes() == _DATA
        stage = staged(ledger_db, tmp_path, run_id="consumer")
        active = stage.activate(token=promoted(stage))
        writer = _Writer(ledger_db, active.binding, active.authority)
        _source(writer, Determinism.IO_READ)
        store = LedgerStore(ledger_db, binding, writer.authority, limits=limits(), reopen_policy=_POLICY, max_members=1)
        with ledger_db.read_only_connection() as conn:
            prior = conn.execute(select(digests)).one()
            assert prior.state == "ACTIVE" and prior.byte_receipt is not None
            assert not has_live_sources_on(conn, binding, (key,))

        # Run the other actor to completion inside the paused actor's syscall
        # or verification hook. Separate pools prevent recycling the same connection.
        url = ledger_db.engine.url.render_as_string(hide_password=False)
        with (
            LandscapeDB.from_url(url, create_tables=False) as purger,
            ThreadPoolExecutor(max_workers=1) as worker,
            patch.object(fcntl, "flock", side_effect=OSError(errno.ENOTSUP, "unavailable")),
            # The consumer started after the content was given up. Without the allowance for the clocks purge need not wait for it.
            patch.object(closure, "CLOCK_MARGIN_SECONDS", 0),
        ):
            if claim_first:
                verify = files.verify_member

                def before_hit(
                    root: PayloadBinding, pending: PendingAttempt, member: AcquiredMember, *, policy: ReopenPolicy, content: bytes | None
                ) -> VerifiedMember:
                    assert member.sha256 == key and member.byte_receipt == prior.byte_receipt
                    with purger.read_only_connection() as conn:
                        assert matches_attempt_on(conn, root, pending)
                    result = worker.submit(_execute, purger, binding).result()
                    assert result.fallback is AdvisoryFallback.FLOCK and result.withdrawn
                    assert result.physical_removals == 0 and not result.dispositions
                    return verify(root, pending, member, policy=policy, content=content)

                with (
                    patch.object(files, "verify_member", side_effect=before_hit) as hit,
                    patch.object(os, "unlink", wraps=os.unlink) as unlink,
                ):
                    sealed = store.acquire(_DATA, deadline=monotonic() + 20)
                hit.assert_called_once()
                unlink.assert_not_called()
                assert os.path.samestat(inode, path.stat())
                assert sealed.members[0].incarnation == prior.incarnation
                assert sealed.members[0].byte_receipt == prior.byte_receipt
            else:
                real_unlink = os.unlink

                def before_unlink(name: str, *, dir_fd: int) -> None:
                    assert name == key and os.path.samestat(os.fstat(dir_fd), path.parent.stat())
                    assert path.read_bytes() == _DATA
                    with ledger_db.read_only_connection() as conn:
                        assert conn.scalar(select(digests.c.state)) == "DELETING"
                        assert conn.scalar(select(permits.c.sha256).where(permits.c.state == "ISSUING")) == key
                    # This hook is the removal. The acquisition claims nothing and goes to its wait, which could not end here.
                    with (
                        patch.object(removals, "wait_for_removal", side_effect=PayloadProtectionError("waits for the removal")) as waits,
                        pytest.raises(PayloadProtectionError, match="waits for the removal"),
                    ):
                        worker.submit(store.acquire, _DATA, deadline=monotonic() + 10).result()
                    waits.assert_called_once()
                    real_unlink(name, dir_fd=dir_fd)

                with (
                    patch.object(os, "unlink", side_effect=before_unlink) as unlink,
                    patch.object(files, "verify_member", wraps=files.verify_member) as hit,
                ):
                    result = _execute(purger, binding)
                unlink.assert_called_once()
                hit.assert_not_called()
                assert result.fallback is AdvisoryFallback.FLOCK and result.closed
                assert result.physical_removals == 1 and not path.exists()
                sealed = store.acquire(_DATA, deadline=monotonic() + 10)
                assert sealed.members[0].incarnation > prior.incarnation
                assert sealed.members[0].byte_receipt != prior.byte_receipt

            with writer.transaction() as conn:
                _row(conn, "consumer", "load", key)
                receipt = writer.publish(conn, (sealed,), (PayloadAssociation("source_data_ref", key, True),))
            with purger.read_only_connection() as conn:
                assert conn.scalar(select(rows.c.source_data_ref)) == key
                assert matches_publication_on(conn, receipt)
                assert has_live_sources_on(conn, binding, (key,))
            assert store.read_held(sealed, key) == _DATA


class TestSQLiteDedup(DedupCases):
    """File-backed SQLite."""
