"""A real held write lock can end in a stop, a lost seat or a successful retry."""

import sqlite3
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import Connection
from sqlalchemy.exc import OperationalError

from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.contracts.payload_policy import OperationDeadline
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger import store as module
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import _DATA, ledger_store
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.helpers.payload_waits import first_call_fails, hold_database
from tests.unit.core.payload_ledger.test_phase_retry import read, register, registered


@pytest.mark.parametrize("outcome", ["stop", "lost", "outage"])
def test_waiting_settlement_rechecks_its_owner(ledger_db: LandscapeDB, tmp_path: Path, outcome: str) -> None:
    store = ledger_store(ledger_db, tmp_path / "payload")
    token = store.authority.token
    assert token is not None
    stop, release = Event(), Event()
    pauses = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 1:
            if outcome == "stop":
                stop.set()
            else:
                release.set()
                if outcome == "lost":
                    make_factory(ledger_db).run_coordination.release_seat(token=token)
        else:
            arbitration_sleep(seconds)

    arbitration_sleep = arbitration.sleep

    def wal_unavailable(conn: Connection) -> None:
        assert conn.in_transaction()
        error = sqlite3.OperationalError("WAL lock protocol interrupted")
        error.sqlite_errorcode = sqlite3.SQLITE_PROTOCOL
        raise OperationalError("interrupted", {}, error)

    write, connections = first_call_fails(module.write_uses_on, wal_unavailable)
    with (
        RunLockWaits(ledger_db.engine, run_id=token.run_id, stop=stop).at_work(),
        hold_database(ledger_db, release),
        patch.object(arbitration, "sleep", pause),
        patch.object(module, "write_uses_on", write),
    ):
        deadline = OperationDeadline(monotonic() + 5)
        if outcome == "outage":
            register(store, _DATA, deadline=deadline)
            assert len(pauses) >= 2
            assert len(connections) == 2 and connections[0] is not connections[1]
        else:
            with pytest.raises(LockWaitStopped if outcome == "stop" else RunLeadershipLostError):
                register(store, _DATA, deadline=deadline)
            assert pauses and not connections
    if outcome == "outage":
        assert read(store) == _DATA
    else:
        assert registered(store) == set()
