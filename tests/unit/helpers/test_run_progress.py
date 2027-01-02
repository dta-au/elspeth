"""The run-progress snapshot moves with recorded work and never with a liveness clock."""

from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from sqlalchemy import insert, select, update
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.group_lineage import NOW, RUN_ID, SOURCE_NODE_ID, seed_run
from tests.fixtures.landscape import make_landscape_db, recorded_read_ordinal
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.run_progress import landscape_work_counts
from tests.unit.core.payload_ledger.test_active_quarantine import refuse

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import rows_table, run_coordination_table, run_workers_table


def test_payload_preparation_advances_only_the_owning_run(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        writer = active_run_payload(db, tmp_path / "payload", "writing")
        active_run_payload(db, tmp_path / "payload", "other")
        with db.engine.connect() as conn:
            before = landscape_work_counts(conn, "writing")
            other = landscape_work_counts(conn, "other")
        key = sha256(b"one sink member").hexdigest()
        writer.verify((key,), content={key: b"one sink member"})
        with db.engine.connect() as conn:
            assert landscape_work_counts(conn, "writing") == before
        writer.store(b"one payload taken over")
        refuse(db, tmp_path)
        with db.engine.connect() as conn:
            assert landscape_work_counts(conn, "other") == other
            assert landscape_work_counts(conn, "writing") == (*before[:-2], (("CONTENT", 1),), 0)
            assert landscape_work_counts(conn, "refused") == (*other[:-2], (), 1)


def test_a_heartbeat_alone_is_not_progress_but_recorded_work_is() -> None:
    db = make_landscape_db()
    seed_run(db)
    with db.engine.connect() as conn:
        seat = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID)).one()
        worker = conn.execute(select(run_workers_table).where(run_workers_table.c.worker_id == seat.leader_worker_id)).one()
        before = landscape_work_counts(conn, RUN_ID)
    assert seat.leader_worker_id is not None and seat.leader_heartbeat_expires_at is not None, "the seeded run must hold a live seat"

    with db.engine.begin() as conn:
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == RUN_ID)
            .values(
                leader_heartbeat_expires_at=seat.leader_heartbeat_expires_at + timedelta(seconds=30),
                updated_at=seat.updated_at + timedelta(seconds=30),
            )
        )
        conn.execute(
            update(run_workers_table)
            .where(run_workers_table.c.worker_id == seat.leader_worker_id)
            .values(heartbeat_expires_at=worker.heartbeat_expires_at + timedelta(seconds=30))
        )
    with db.engine.connect() as conn:
        moved = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == RUN_ID)).one()
        moved_worker = conn.execute(select(run_workers_table).where(run_workers_table.c.worker_id == seat.leader_worker_id)).one()
        after_heartbeat = landscape_work_counts(conn, RUN_ID)
    assert moved.leader_heartbeat_expires_at != seat.leader_heartbeat_expires_at
    assert moved_worker.heartbeat_expires_at != worker.heartbeat_expires_at
    assert after_heartbeat == before, "renewed leader and worker heartbeats must not count as progress"

    with db.engine.begin() as conn:
        conn.execute(
            insert(rows_table).values(
                row_id="row-2",
                run_id=RUN_ID,
                source_node_id=SOURCE_NODE_ID,
                row_index=1,
                source_row_index=1,
                ingest_sequence=1,
                source_read_ordinal=recorded_read_ordinal(),
                source_data_hash=fake_sha256("hash-row-2"),
                created_at=NOW,
            )
        )
    with db.engine.connect() as conn:
        after_work = landscape_work_counts(conn, RUN_ID)
    assert after_work != before, "recorded work must count as progress"
