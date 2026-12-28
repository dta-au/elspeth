"""Standalone registration, Web supply and independent confirmation."""

from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import Connection

from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.uses import PayloadUse
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import _DATA, _KEY, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import WEB_POLICY, active_run_payload
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_writes import _another_process, owner_uses


class StoreCases:
    def test_install_and_dedup(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer")
        path = _file(store.binding, _KEY)
        install = files.install
        with patch.object(files, "install", wraps=install) as installed:
            assert store.store(_DATA) == _KEY
            inode = path.stat().st_ino
            with _another_process(ledger_db) as cold:
                assert owner_uses(cold, "RUN", "writer") == {(store.binding.namespace, "RUN", "writer", "CONTENT", "", _KEY)}
            assert store.store(_DATA) == _KEY
            assert installed.call_count == 2
        assert path.stat().st_ino == inode
        assert path.read_bytes() == store.retrieve(_KEY) == _DATA
        assert store.retrieve_bounded(_KEY, max_bytes=len(_DATA) - 1) is None
        path.write_bytes(b"different")
        with pytest.raises(IntegrityError):
            store.store(_DATA)
        assert path.read_bytes() == b"different"

    def test_nested_use_precedes_io(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer")
        assert store.store(_DATA) == _KEY
        with ledger_db.write_connection() as conn, patch.object(files, "read") as read, patch.object(files, "install") as install:
            with pytest.raises(NestedAcquisitionError):
                store.retrieve(_KEY)
            with pytest.raises(NestedAcquisitionError):
                store.store(_DATA)
            with pytest.raises(NestedAcquisitionError):
                store.verify((_KEY,))
            read.assert_not_called()
            install.assert_not_called()
            assert conn.in_transaction()

    def test_web_supply_commits_before_io_and_cannot_grant_access(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer", policy=WEB_POLICY)
        reader = active_run_payload(ledger_db, tmp_path / "payload", "peer", policy=WEB_POLICY)
        expected = {(store.binding.namespace, "RUN", "writer", "SUPPLIED", "", _KEY)}

        def interrupted(*args: object, **kwargs: object) -> None:
            require_no_active_transaction(ledger_db.engine)
            with _another_process(ledger_db) as cold:
                assert owner_uses(cold, "RUN", "writer") == expected
            raise OSError("disk stopped")

        with patch.object(files, "install", interrupted), pytest.raises(OSError, match="disk stopped"):
            store.store(_DATA)
        with patch.object(files, "read") as read, pytest.raises(PayloadNotFoundError):
            reader.read_registered(_KEY, declared=False)
        read.assert_not_called()
        assert store.store(_DATA) == _KEY
        assert owner_uses(ledger_db, "RUN", "writer") == expected | {(store.binding.namespace, "RUN", "writer", "CONTENT", "", _KEY)}
        assert reader.read_registered(_KEY, declared=False) == _DATA

    @pytest.mark.parametrize("phase", ["SUPPLIED", "CONTENT"])
    def test_wrong_confirmation_stops_without_repeating(self, ledger_db: LandscapeDB, tmp_path: Path, phase: str) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer", policy=WEB_POLICY)
        recorded = module.recorded_on
        reads = []

        def different(conn: Connection, facts: tuple[PayloadUse, ...]) -> set[PayloadUse]:
            reads.append(facts[0].purpose)
            if reads[-1] == phase:
                facts = tuple(f._replace(digest="a" * 64) for f in facts)
            return recorded(conn, facts)

        with patch.object(module, "recorded_on", different), pytest.raises(PayloadCommitUnknown):
            store.store(_DATA)
        assert reads == (["SUPPLIED"] if phase == "SUPPLIED" else ["SUPPLIED", "CONTENT"])
        assert _file(store.binding, _KEY).exists() is (phase == "CONTENT")
        assert owner_uses(ledger_db, "RUN", "writer") == {(store.binding.namespace, "RUN", "writer", p, "", _KEY) for p in reads}

    def test_leadership_lost_during_install(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer")
        token = store.authority.token
        assert token is not None
        install = files.install

        def lose(*args: object, **kwargs: object) -> None:
            require_no_active_transaction(ledger_db.engine)
            install(*args, **kwargs)
            make_factory(ledger_db).run_coordination.release_seat(token=token)

        with patch.object(files, "install", lose), pytest.raises(RunLeadershipLostError):
            store.store(_DATA)
        assert _file(store.binding, _KEY).read_bytes() == _DATA
        assert not owner_uses(ledger_db, "RUN", "writer")

    @pytest.mark.parametrize("after", [False, True])
    def test_commit_interruption(self, ledger_db: LandscapeDB, tmp_path: Path, after: bool) -> None:
        store = active_run_payload(ledger_db, tmp_path / "payload", "writer")

        def interrupt() -> None:
            raise OSError("commit interrupted")

        with at_owner_commit(ledger_db, interrupt, after=after), pytest.raises(PayloadCommitUnknown):
            store.store(_DATA)
        expected = {(store.binding.namespace, "RUN", "writer", "CONTENT", "", _KEY)}
        with _another_process(ledger_db) as cold:
            assert owner_uses(cold, "RUN", "writer") == (expected if after else set())
        assert store.store(_DATA) == _KEY
        assert owner_uses(ledger_db, "RUN", "writer") == expected


class TestSQLiteStore(StoreCases):
    pass
