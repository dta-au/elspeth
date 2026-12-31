"""Borrowing through a replay parent confers no Web supply or time-based rights."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.run_payload_admission import WEB_POLICY, finish_run, promoted, staged
from tests.helpers.payload_writes import owner_uses


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_borrowed_content_requires_registration_and_current_access(tmp_path: Path, mode: RunMode) -> None:
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    with LandscapeDB.from_url(url) as db:
        parent = staged(db, tmp_path, run_id="origin")
        key = parent.store.store(b"source input")
        policy = replace(WEB_POLICY, read_content_hashes=frozenset({key}))
        child = staged(db, tmp_path, run_id="target", source_run_id="origin", policy=policy)
        assert not owner_uses(db, "RUN", "target")
        with db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.run_id)) is None
        writer = parent.activate(token=promoted(parent))
        with pytest.raises(PayloadAdmissionError, match="completed source"):
            child.store.retrieve(key)
        assert not owner_uses(db, "RUN", "target")
        finish_run(writer)
        assert child.store.retrieve(key) == b"source input"
        with db.write_connection() as conn:
            old = read_landscape_decision_time(conn) - timedelta(days=365)
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == "origin").values(started_at=old - timedelta(seconds=1), completed_at=old)
            )
        assert child.store.retrieve(key) == b"source input"
        assert child.admission.inputs == ()
        leader = promoted(child, mode=mode)
        store = child.activate(token=leader)
        assert store.retrieve(key) == b"source input"
        binding = store.binding
    with LandscapeDB.from_url(url, create_tables=False) as db:
        fresh = RunPayloadStore.resume(db, binding=binding, token=leader, policy=WEB_POLICY)
        with pytest.raises(PayloadNotFoundError):
            fresh.retrieve(key)
        active = RunPayloadStore.resume(db, binding=binding, token=leader, policy=policy)
        assert active.retrieve(key) == b"source input"
        finish_run(active)
        with pytest.raises(PayloadAuthorityError):
            active.retrieve(key)
        for name in ("origin", "target"):
            assert owner_uses(db, "RUN", name) == {(binding.namespace, "RUN", name, "CONTENT", "", key)}
        assert (binding.root / key[:2] / key).read_bytes() == b"source input"
