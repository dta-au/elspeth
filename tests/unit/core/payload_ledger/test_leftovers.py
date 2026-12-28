"""Refusing reconciliation must preserve even a newer folder beside an older database."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, update

from elspeth.contracts import ReproducibilityGrade, RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, SeatReleaseOutcome
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as run_workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root, require_ready_payload_root
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_files import KEY, _file, _leftover, _Root
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.public_purge import _database_rows, _write_settings, assert_refused, tree_listing
from tests.fixtures.run_payload_admission import active_run_payload, finish_run
from tests.helpers.payload_writes import owner_uses


@pytest.fixture
def root(ledger_db: LandscapeDB, tmp_path: Path) -> _Root:
    return _Root(ledger_db, provision_payload_root(ledger_db, tmp_path / "payloads"))


def _database_copy(db: LandscapeDB, tmp_path: Path) -> str:
    """A second database with the content of this one as it is now: what a restore to this moment gives."""
    url = db.engine.url
    if db.engine.dialect.name == "sqlite":
        assert url.database is not None
        copy = tmp_path / f"copy-{uuid4().hex}.db"
        with closing(sqlite3.connect(url.database)) as source, closing(sqlite3.connect(copy)) as target:
            source.backup(target)
        return f"sqlite:///{copy}"
    name = f"copy_{uuid4().hex}"
    db.engine.dispose()
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE {name} TEMPLATE "{url.database}"')
    finally:
        admin.dispose()
    return url.set(database=name).render_as_string(hide_password=False)


def _heartbeat(db: LandscapeDB, run_id: str, *, seconds: float) -> None:
    """Set the leader seat's deadline on the database clock, as a renewing or a stopped leader leaves it."""
    with db.engine.begin() as conn:
        deadline = read_landscape_decision_time(conn) + timedelta(seconds=seconds)
        conn.execute(
            update(seats)
            .where(seats.c.run_id == run_id, seats.c.leader_worker_id.is_not(None))
            .values(leader_heartbeat_expires_at=deadline)
        )
        conn.execute(update(run_workers).where(run_workers.c.run_id == run_id).values(heartbeat_expires_at=deadline))


def _refuse(root: _Root) -> None:
    db, path = root.db, root.binding.root
    assert require_ready_payload_root(db, path) == root.binding
    settings = _write_settings(path.parent, db.engine.dialect.name, path)
    env = {"PURGE_TEST_URL": db.engine.url.render_as_string(hide_password=False)}
    rows, tree = _database_rows(db), tree_listing(path)
    for args in ((), ("--delete", "--yes"), ("--delete", "--database-is-current"), ("--delete", "--yes", "--database-is-current")):
        with (
            patch("os.unlink", side_effect=AssertionError("unlink")),
            patch.object(LandscapeDB, "from_url", side_effect=AssertionError("opened database")),
        ):
            assert_refused(["--managed", "reconcile-payloads", "--settings", str(settings), *args], env)
        assert tree_listing(path) == tree
        assert _database_rows(db) == rows


def _newer(root: _Root, count: int, *, label: str = "after", when: float | None = None) -> list[str]:
    writer = active_run_payload(root.db, root.binding.root, label)
    keys = []
    for index in range(count):
        data = f"{label} {index}".encode()
        key = writer.store(data)
        assert key == sha256(data).hexdigest()
        keys.append(key)
        if when is not None:
            moment = when + index / 10
            os.utime(_file(root.binding, key), (moment, moment))
    assert owner_uses(root.db, "RUN", label) == {(root.binding.namespace, "RUN", label, "CONTENT", "", key) for key in keys}
    return keys


def _check_restored(root: _Root, restored: LandscapeDB, keys: list[str]) -> None:
    assert keys
    with restored.read_only_connection() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM payload_uses").scalar_one() == 0
    _refuse(_Root(restored, root.binding))
    for key in keys:
        assert sha256(_file(root.binding, key).read_bytes()).hexdigest() == key


class LeftoverCases:
    @pytest.mark.parametrize("moment", ["after the run ended", "in the middle of the run"])
    def test_files_recorded_after_the_moment_of_a_restored_database_are_never_removed(
        self, root: _Root, tmp_path: Path, moment: str
    ) -> None:
        run = active_run_payload(root.db, root.binding.root, "recording-run")
        earlier = _leftover(root.binding.root, b"earlier", age=0)
        if moment == "after the run ended":
            finish_run(run)
        _heartbeat(root.db, run.run_id, seconds=0.2)
        restored_url = _database_copy(root.db, tmp_path)
        time.sleep(1.5)
        newer = _newer(root, 5)
        temp = _file(root.binding, newer[0]).with_name(f".{newer[0]}.{uuid4().hex}.tmp")
        temp.write_bytes(b"partial")
        with LandscapeDB.from_url(restored_url, create_tables=False) as restored:
            _check_restored(root, restored, [earlier, *newer])
        assert temp.read_bytes() == b"partial"

    @pytest.mark.parametrize("written", ["inside the covered time", "beyond it", "both"])
    def test_restored_database_and_the_time_that_its_last_runs_cover(self, root: _Root, tmp_path: Path, written: str) -> None:
        for name in ("first-run", "second-run"):
            active_run_payload(root.db, root.binding.root, name)
            _heartbeat(root.db, name, seconds=80)
        earlier = [_leftover(root.binding.root, f"earlier {i}".encode(), age=0) for i in range(2)]
        with root.db.read_only_connection() as conn:
            deadline = conn.scalar(select(func.max(run_workers.c.heartbeat_expires_at)))
            assert isinstance(deadline, datetime)
            # Preserve the former five-minute uncertainty interval for cleanup qualification.
            covered = deadline.replace(tzinfo=UTC).timestamp() + 300
        restored_url = _database_copy(root.db, tmp_path)
        inside = _newer(root, 3, label="inside", when=covered - 5) if written != "beyond it" else []
        beyond = _newer(root, 4, label="beyond", when=covered + 5) if written != "inside the covered time" else []
        assert all(_file(root.binding, k).stat().st_mtime < covered for k in inside)
        assert all(_file(root.binding, k).stat().st_mtime > covered for k in beyond)
        with LandscapeDB.from_url(restored_url, create_tables=False) as restored:
            _check_restored(root, restored, earlier + inside + beyond)

    @pytest.mark.parametrize("later_use", ["the run is resumed and ends", "the run is resumed and still runs", "the run is exported again"])
    def test_run_used_again_on_a_restored_database_does_not_cover_the_time_between(
        self, root: _Root, tmp_path: Path, later_use: str
    ) -> None:
        run = active_run_payload(root.db, root.binding.root, "old-run")
        earlier = _leftover(root.binding.root, b"left by first worker", age=0)
        exported = later_use == "the run is exported again"
        if exported:
            finish_run(run)
        _heartbeat(root.db, run.run_id, seconds=0.2)
        restored_url = _database_copy(root.db, tmp_path)
        time.sleep(1.5)
        gap = _newer(root, 5)
        time.sleep(1.5)
        with LandscapeDB.from_url(restored_url, create_tables=False) as restored:
            coordination = RunCoordinationRepository(restored.engine)
            if exported:
                again = coordination.acquire_export_leadership(
                    run_id="old-run", worker_id="worker:old-run:export", window_seconds=80, payload_binding=root.binding
                )
                later = _leftover(root.binding.root, b"unexplained during export", age=0)
            else:
                again = coordination.acquire_run_leadership(
                    run_id="old-run",
                    worker_id="worker:old-run:resumed",
                    window_seconds=80,
                    entry_point="resume",
                    payload_binding=root.binding,
                )
                later = _leftover(root.binding.root, b"left by resumed worker", age=0)
                if later_use == "the run is resumed and ends":
                    make_factory(restored).run_lifecycle.complete_run(
                        RunStatus.COMPLETED, coordination_token=again, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
                    )
            if later_use != "the run is resumed and still runs":
                assert coordination.release_seat(token=again) is SeatReleaseOutcome.RELEASED
            _check_restored(root, restored, [earlier, *gap, later])

    def test_files_of_follower_gap_and_resumed_leader_stay(self, root: _Root) -> None:
        run = active_run_payload(root.db, root.binding.root, "long-run")
        coordination = RunCoordinationRepository(root.db.engine)
        with root.db.read_only_connection() as conn:
            config_hash = conn.execute(select(runs.c.config_hash).where(runs.c.run_id == run.run_id)).scalar_one()
        follower = coordination.admit_follower(
            run_id=run.run_id,
            worker_id="worker:long-run:follower",
            config_hash=config_hash,
            window_seconds=30,
            payload_binding=root.binding,
        )
        with root.db.write_connection() as conn:
            deadline = read_landscape_decision_time(conn)
            conn.execute(update(run_workers).where(run_workers.c.worker_id != follower.worker_id).values(heartbeat_expires_at=deadline))
            conn.execute(update(seats).values(leader_heartbeat_expires_at=deadline))
        time.sleep(1)
        _leftover(root.binding.root, b"left by follower", age=0)
        with root.db.write_connection() as conn:
            conn.execute(
                update(run_workers)
                .where(run_workers.c.worker_id == follower.worker_id)
                .values(heartbeat_expires_at=read_landscape_decision_time(conn))
            )
        time.sleep(1)
        _leftover(root.binding.root, b"written after all workers stopped", age=0)
        time.sleep(1)
        resumed = coordination.acquire_run_leadership(
            run_id=run.run_id, worker_id="worker:long-run:resumed", window_seconds=80, entry_point="resume", payload_binding=root.binding
        )
        assert resumed != run.authority.token
        _leftover(root.binding.root, b"left by resumed leader", age=0)
        _refuse(root)

    def test_file_written_when_no_run_was_on_record_is_never_removed(self, root: _Root) -> None:
        key = _leftover(root.binding.root, b"no run wrote this")
        temp = root.temporary(b"partial")
        with root.db.read_only_connection() as conn:
            assert conn.execute(select(runs)).first() is None
        _refuse(root)
        assert _file(root.binding, key).exists() and temp.read_bytes() == b"partial"

    def test_worker_does_not_explain_another_namespaces_files(self, root: _Root) -> None:
        other = provision_share_root(root.db, root.binding)
        assert other.namespace != root.binding.namespace
        writer = active_run_payload(root.db, root.binding.root, "own-run")
        key = writer.store(b"registered only in parent")
        assert _leftover(other.root, b"registered only in parent", age=0) == key
        temp = _Root(root.db, other).temporary()
        _refuse(root)
        assert _file(other, key).exists() and temp.exists()

    @pytest.mark.parametrize("skew", [-7200, 0, 7200])
    def test_live_registration_unknown_time_and_temporary_files(self, root: _Root, skew: int) -> None:
        writer = active_run_payload(root.db, root.binding.root, "live")
        key = writer.store(b"recorded")
        unplaced = _leftover(root.binding.root, b"unplaced", age=skew)
        temp = root.temporary(b"partial")
        when = time.time() - skew
        os.utime(temp, (when, when))
        with patch("time.time", return_value=when):
            _refuse(root)
        assert writer.retrieve(key) == b"recorded"
        assert _file(root.binding, unplaced).read_bytes() == b"unplaced" and temp.read_bytes() == b"partial"

    def test_unknown_names_and_links_are_listed_and_left(self, root: _Root, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        target = outside / "kept.bin"
        target.write_bytes(b"not in the payload folder")
        binding = root.binding
        shard = binding.root / KEY[:2]
        shard.mkdir(mode=0o700)
        linked = sha256(b"linked").hexdigest()
        linked = KEY[:2] + linked[2:]
        (shard / linked).symlink_to(target)
        twice = KEY[:2] + sha256(b"two names").hexdigest()[2:]
        (shard / twice).write_bytes(b"two names")
        os.link(shard / twice, outside / "second-name")
        (shard / f".{KEY}.{uuid4().hex}.tmp").symlink_to(target)
        (shard / "README").write_text("unexpected")
        (shard / (KEY[:2] + "f" * 62)).mkdir()
        (binding.root / "notes.txt").write_text("operator note")
        # A shard-shaped name that is a link to a folder outside, holding a canonical name.
        elsewhere = outside / "ab"
        elsewhere.mkdir()
        foreign = "ab" + sha256(b"foreign").hexdigest()[2:]
        (elsewhere / foreign).write_bytes(b"foreign")
        (binding.root / "ab").symlink_to(elsewhere, target_is_directory=True)
        before = tree_listing(outside)
        _refuse(root)
        assert tree_listing(outside) == before
        assert (shard / linked).is_symlink() and (binding.root / "ab").is_symlink()
        assert (shard / twice).samefile(outside / "second-name")
        assert target.read_bytes() == b"not in the payload folder" and (elsewhere / foreign).read_bytes() == b"foreign"


class TestSQLiteLeftovers(LeftoverCases):
    """Exercise the SQLite authority on local storage."""
