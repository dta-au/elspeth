"""Files that no ledger row accounts for, on disposable, explicitly qualified local payload roots."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, func, select, update

from elspeth.contracts import ReproducibilityGrade
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_admission import ClaimRequest, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadBinding, PayloadHolderKind, PayloadLedgerError, PayloadRunMode
from elspeth.contracts.payload_store import IntegrityError as PayloadFolderError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, SeatReleaseOutcome
from elspeth.core.landscape.schema import FROZEN_MEMBER_STATES, PayloadPermitState, metadata
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_members_table as members
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_workers_table as run_workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import arbitration, effects, executor, inline, leftovers
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
from elspeth.core.payload_ledger.attempts import claim_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadRemovalRefused
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.protection import has_live_sources_on
from elspeth.core.payload_ledger.provisioning import provision_share_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.semantics import PayloadEvidenceError
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.retention.report import leftover_removal_line, leftover_summary
from tests.fixtures.landscape import make_factory
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.payload_ledger.test_executor import _approval, _file, _orphan, _policy
from tests.unit.core.payload_ledger.test_files import DATA, KEY, _Root, _temp, _verify
from tests.unit.core.payload_ledger.test_inline import _drop_triggers, _leader, _publish
from tests.unit.core.payload_ledger.test_issuance import _quarantine
from tests.unit.core.payload_ledger.test_runtime import staged
from tests.unit.core.payload_ledger.test_store import _store

HOUR = leftovers.MIN_AGE_FLOOR_SECONDS
# One more than the ledger transactions of one removal, so the last case lets the process finish.
_KILL_POINTS = 34


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@pytest.fixture
def store(ledger_db: LandscapeDB, tmp_path: Path) -> LedgerStore:
    return _store(ledger_db, tmp_path)


EARLIER_RUN = "earlier-run"


@pytest.fixture
def root(ledger_db: LandscapeDB, store: LedgerStore) -> _Root:
    """A store in which a run started and then stopped without closing: the run that leaves files behind.

    Its last heartbeat deadline is over a minute ahead, so a file written in
    a test falls in the span in which the database knows that run was executing.
    """
    active_run_payload(ledger_db, store.binding.root, EARLIER_RUN)
    return _Root(ledger_db, store.binding, store.authority)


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


@pytest.fixture
def second(ledger_db: LandscapeDB) -> Iterator[LandscapeDB]:
    """Another process: its own engine and connections on the same database."""
    with LandscapeDB.from_url(ledger_db.engine.url.render_as_string(hide_password=False), create_tables=False) as db:
        yield db


@contextmanager
def _aged(hours: float = 2) -> Iterator[None]:
    """Time has passed on the host and in the database: files are older, and holders and seats nearer their expiry."""

    def database_clock(conn: Connection) -> datetime:
        return read_landscape_decision_time(conn) + timedelta(hours=hours)

    with (
        patch.object(leftovers, "_wall_clock", lambda: time.time() + hours * 3600),
        patch.object(leftovers, "_database_clock", database_clock),
    ):
        yield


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


def _reserve_holder(root: _Root, name: str, *, hours: float) -> None:
    with root.db.write_connection() as conn:
        reserve_holder_on(
            conn,
            root.binding,
            kind=PayloadHolderKind.RUN,
            holder_id=name,
            owner_id=f"stager-{name}",
            request_id=f"request-{name}",
            expires_at=read_landscape_decision_time(conn) + timedelta(hours=hours),
        )


def _registers(writer: RunPayloadStore, token: CoordinationToken, key: str, name: str) -> bool:
    """A run publishes a row that needs this payload, from another thread as another worker thread would. False when refused."""

    def publish() -> bool:
        try:
            _publish(writer, token, key, name)
        except PayloadLedgerError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(publish).result()


_LEDGER_WORK = ("payload_work", "payload_members", "payload_reservations", "payload_permits", "payload_digests")


def _sweep(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    remove: bool,
    policy: executor.PurgePolicy | None = None,
    stop: Event | None = None,
    current: bool = False,
) -> leftovers.LeftoverSweep:
    return leftovers.LeftoverSweep(
        db,
        binding,
        min_age_seconds=HOUR,
        policy=_policy() if policy is None else policy,
        actor_id="operator" if remove else None,
        qualification=_approval(db, binding) if remove else None,
        database_is_current=current,
        stop=stop,
    )


def _run(
    db: LandscapeDB,
    binding: PayloadBinding,
    *,
    remove: bool,
    policy: executor.PurgePolicy | None = None,
    stop: Event | None = None,
    current: bool = False,
) -> tuple[leftovers.LeftoverTotals, list[leftovers.LeftoverProgress]]:
    steps: list[leftovers.LeftoverProgress] = []
    with _sweep(db, binding, remove=remove, policy=policy, stop=stop, current=current) as sweep:
        totals = leftovers.run_sweep(sweep, steps.append)
    return totals, steps


def _orphan_temp(binding: PayloadBinding, key: str, content: bytes = b"partial") -> Path:
    path = _file(binding, key).with_name(f".{key}.{uuid4().hex}.tmp")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(content)
    return path


def _rows(db: LandscapeDB) -> dict[str, list[tuple[object, ...]]]:
    with db.read_only_connection() as conn:
        return {
            table.name: [tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key.columns))]
            for table in metadata.tables.values()
        }


def _tree(base: Path) -> dict[str, tuple[int, int, int]]:
    return {
        str(path.relative_to(base)): (info.st_ino, info.st_size, info.st_mtime_ns)
        for path in sorted(base.rglob("*"))
        for info in (path.lstat(),)
    }


def _digest(db: LandscapeDB, key: str) -> tuple[str, int] | None:
    with db.connection() as conn:
        row = conn.execute(select(digests.c.state, digests.c.incarnation).where(digests.c.sha256 == key)).one_or_none()
    return None if row is None else (row.state, row.incarnation)


class _Refused(Exception):
    """A registration found that the digest or the file changed after it staged the file."""


def _register_as_a_run_would(db: LandscapeDB, root: _Root, key: str, staged: os.stat_result, *, commit: bool = True) -> bool:
    """One registration on its own connection, with the checks an in-transaction registration makes.

    Under the namespace lock: no frozen member, no issuing permit, no digest row,
    and the file is the one that was staged. Only then are the digest and its
    claim written, in the same transaction.
    """
    path = _file(root.binding, key)
    with db.write_connection() as conn:
        try:
            _registration_checks(conn, root.binding, key, path, staged)
        except _Refused:
            return False
        if commit:
            claim_on(conn, root.binding, root.authority, attempt_id=uuid4().hex, members=(ClaimRequest(key, True),))
    return True


def _registration_checks(conn: Connection, binding: PayloadBinding, key: str, path: Path, staged: os.stat_result) -> None:
    recheck_payload_binding(conn, binding)
    namespace = binding.namespace
    if conn.scalar(
        select(members.c.work_id).where(
            members.c.namespace == namespace, members.c.sha256 == key, members.c.state.in_(FROZEN_MEMBER_STATES)
        )
    ):
        raise _Refused("frozen")
    if conn.scalar(
        select(permits.c.issuance_id).where(
            permits.c.namespace == namespace, permits.c.sha256 == key, permits.c.state == PayloadPermitState.ISSUING
        )
    ):
        raise _Refused("issuing")
    if conn.scalar(select(digests.c.sha256).where(digests.c.namespace == namespace, digests.c.sha256 == key)) is not None:
        raise _Refused("digest")
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise _Refused("file") from None
    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
        staged.st_dev,
        staged.st_ino,
        staged.st_size,
        staged.st_mtime_ns,
    ):
        raise _Refused("file")


@contextmanager
def _at_boundary(index: int, action: Callable[[], None]) -> Iterator[list[int]]:
    """Run ``action`` once, before the sweep opens its transaction number ``index`` (from 0).

    Every ledger transaction of the sweep opens through this one function, and
    none is open when it is entered, so this steps a second connection between
    any two of the sweep's commits.
    """
    opened = [0]
    original = arbitration._transaction

    @contextmanager
    def counted(*args: Any, **kwargs: Any) -> Iterator[Connection]:
        opened[0] += 1
        if opened[0] == index + 1:
            action()
        with original(*args, **kwargs) as conn:
            yield conn

    with patch.object(arbitration, "_transaction", counted):
        yield opened


class LeftoverCases:
    def test_leftover_file_and_temp_are_reported_then_removed(self, root: _Root) -> None:
        key = _orphan(root.binding, b"written, never recorded")
        temp = _orphan_temp(root.binding, key)
        path = _file(root.binding, key)
        with _aged():
            report, _ = _run(root.db, root.binding, remove=False)
            assert (report.leftovers, report.temps, report.removed, report.removed_temps) == (1, 1, 0, 0)
            assert report.complete and path.exists() and temp.exists()
            assert _digest(root.db, key) is None

            totals, steps = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.removed, totals.removed_bytes) == (1, 1, len(b"written, never recorded"))
        assert (totals.temps, totals.removed_temps) == (1, 1)
        assert totals.complete and totals.exit_code == 0
        assert [digest for step in steps for digest in step.removed] == [key]
        assert not path.exists() and not temp.exists()
        # The same records a purge makes: a reservation from ABSENT, a settled permit and a DELETED digest.
        assert _digest(root.db, key) == ("DELETED", 1)
        with root.db.connection() as conn:
            assert conn.execute(select(reservations.c.origin, reservations.c.sha256)).all() == [("ABSENT", key)]
            assert conn.execute(select(permits.c.state, permits.c.sha256)).all() == [("REMOVED", key)]
            assert conn.execute(select(work.c.kind, work.c.state)).all() == [("RECONCILE", "COMPLETE")]
            recorded = [json.loads(body) for body in conn.scalars(select(events.c.evidence_json).where(events.c.sha256 == key))]
        actions = [body["action"] for body in recorded if "action" in body]
        assert actions.count("reserve") == 1
        temp_id = temp.name.split(".")[2]
        assert sorted((body["action"], body["size"], body["temp_id"]) for body in recorded if "temp_id" in body) == [
            ("orphan_temp_removed", 7, temp_id),
            ("remove_orphan_temp", 7, temp_id),
        ]

        with _aged():
            again, _ = _run(root.db, root.binding, remove=True)
        assert (again.leftovers, again.temps, again.removed, again.removed_temps) == (0, 0, 0, 0) and again.complete

    def test_report_changes_nothing(self, root: _Root, tmp_path: Path) -> None:
        key = _orphan(root.binding, b"leftover")
        _orphan_temp(root.binding, key)
        (root.binding.root / "notes.txt").write_text("operator note")
        rows, tree = _rows(root.db), _tree(root.binding.root)
        with (
            _aged(),
            patch.object(os, "unlink", side_effect=AssertionError("a report must not unlink")),
            patch.object(arbitration, "arbitrate", side_effect=AssertionError("a report must not take the purge lock")),
        ):
            totals, _ = _run(root.db, root.binding, remove=False)
        assert (totals.leftovers, totals.temps, totals.unknown) == (1, 1, 1)
        assert totals.complete and totals.exit_code == 0
        assert _rows(root.db) == rows and _tree(root.binding.root) == tree

    def test_registration_at_every_point_of_a_removal_keeps_the_file_or_is_refused(self, root: _Root, tmp_path: Path) -> None:
        """Let a real run register its staged file between every two commits of the sweep, in both orders.

        Whenever the registration commits, the file must survive. Whenever the
        sweep goes on to unlink, the registration must already have been refused.
        """
        writer, token = _leader(root.db, tmp_path, run_id="writer-run")
        outcomes: dict[bool, int] = {True: 0, False: 0}
        index = 0
        while True:
            data = b"in flight %d" % index
            # The run has written the file and holds its seal. No ledger row names the file yet.
            key = writer.store(data)
            path = _file(root.binding, key)
            assert path.read_bytes() == data and _digest(root.db, key) is None
            registered: list[bool] = []
            unlink = os.unlink

            def register(key: str = key, registered: list[bool] = registered, index: int = index) -> None:
                registered.append(_registers(writer, token, key, f"boundary-{index}"))

            def checked_unlink(name: str, *, dir_fd: int, key: str = key, unlink: Callable[..., None] = unlink, index: int = index) -> None:
                if name == key:
                    # At the unlink itself a registration cannot pass.
                    assert _registers(writer, token, key, f"unlink-{index}") is False
                unlink(name, dir_fd=dir_fd)

            # Two hours on, the run's seat has lapsed for the sweep, so its file is nominated. The run itself goes on.
            with _aged(), _at_boundary(index, register) as opened, patch.object(os, "unlink", side_effect=checked_unlink):
                totals, _ = _run(root.db, root.binding, remove=True)
            if not registered:
                # The sweep finished in fewer transactions: every boundary has been stepped.
                assert opened[0] <= index
                assert not path.exists()
                break
            outcomes[registered[0]] += 1
            if registered[0]:
                assert path.read_bytes() == data, f"registered at boundary {index} and the file was removed"
                assert _digest(root.db, key) == ("ACTIVE", 1)
                with root.db.connection() as conn:
                    assert has_live_sources_on(conn, root.binding, (key,))
                assert totals.removed == 0 and writer.retrieve(key) == data
            else:
                assert not path.exists() and _digest(root.db, key) == ("DELETED", 1)
                assert totals.removed == 1
                assert _registers(writer, token, key, f"late-{index}") is False
                if outcomes[False] == 1:
                    # The run brings the bytes again, and the full protocol gives the digest a new incarnation.
                    assert writer.store(data) == key and _registers(writer, token, key, f"again-{index}")
                    assert path.read_bytes() == data and _digest(root.db, key) == ("ACTIVE", 2)
            index += 1
        assert outcomes[True] >= 2 and outcomes[False] >= 2, outcomes

    def test_live_runs_that_adopt_old_leftovers_keep_them(self, root: _Root, tmp_path: Path) -> None:
        """Runs that start later find files of a stopped run and use them. Each file is recorded before it is used."""
        _, stopped_token = _leader(root.db, tmp_path, run_id="stopped-run")
        contents = [f"left by the stopped run {index}".encode() for index in range(4)]
        keys = [sha256(content).hexdigest() for content in contents]
        url = root.db.engine.url.render_as_string(hide_password=False)
        child = os.fork()
        if child == 0:
            # The stopped run's own process: it writes its files and is killed before it records one of them.
            code = 99
            try:
                with LandscapeDB.from_url(url, create_tables=False) as db:
                    writer = RunPayloadStore.resume(db, binding=root.binding, token=stopped_token)
                    code = 70 if [writer.store(content) for content in contents] == keys else 98
            finally:
                os._exit(code)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 70
        assert all(_file(root.binding, key).exists() and _digest(root.db, key) is None for key in keys)
        refresh = 1.0
        with patch.object(inline, "STAGING_REFRESH_SECONDS", refresh), patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25):
            assert leftovers._held_margin() == refresh + 0.25, "the margin follows the writer's own limit"
            time.sleep(refresh + 1.5)
            first, first_token = _leader(root.db, tmp_path, run_id="live-one")
            second_run, second_token = _leader(root.db, tmp_path, run_id="live-two")
            before = [_file(root.binding, key).stat().st_mtime for key in keys]
            assert [first.store(contents[0]), first.store(contents[1]), second_run.store(contents[2])] == keys[:3]
            after = [_file(root.binding, key).stat().st_mtime for key in keys]
            assert all(new > old for new, old in zip(after[:3], before[:3], strict=True)), "adoption gives the file the time of its use"
            assert after[3] == before[3]
            assert [_digest(root.db, key) for key in keys] == [("ACTIVE", 1)] * 3 + [None], "a file that was there is recorded at once"
            for run_id in ("live-one", "live-two"):
                _heartbeat(root.db, run_id, seconds=3 * HOUR)
            with _aged():
                totals, steps = _run(root.db, root.binding, remove=True)
        assert [key for step in steps for key in step.held] == []
        assert [key for step in steps for key in step.removed] == [keys[3]], "the file nobody adopted is a leftover"
        assert totals.exit_code == 0
        # Hours later the live runs publish what they stored.
        assert _registers(first, first_token, keys[0], "one") and _registers(first, first_token, keys[1], "two")
        assert _registers(second_run, second_token, keys[2], "three")
        for key, content in zip(keys[:3], contents[:3], strict=True):
            assert _file(root.binding, key).read_bytes() == content and _digest(root.db, key) == ("ACTIVE", 1)

    def test_files_of_runs_in_progress_stay_and_go_after_the_runs_are_dead(self, root: _Root, tmp_path: Path) -> None:
        """Two runs with staged files, recorded files and a writer killed inside an install each."""
        url = root.db.engine.url.render_as_string(hide_password=False)
        runs_ = {run_id: _leader(root.db, tmp_path, run_id=run_id) for run_id in ("run-a", "run-b")}
        staged_keys: list[str] = []
        recorded: list[str] = []
        for run_id, (writer, token) in runs_.items():
            staged_keys += [writer.store(f"staged by {run_id} {index}".encode()) for index in range(2)]
            key = writer.store(f"recorded by {run_id}".encode())
            assert _registers(writer, token, key, f"recorded-{run_id}")
            recorded.append(key)
            child = os.fork()
            if child == 0:
                # A second process of the same run, killed between writing its temporary file and renaming it.
                code = 99
                try:
                    with LandscapeDB.from_url(url, create_tables=False) as db, patch.object(os, "replace", lambda *a, **k: os._exit(70)):
                        RunPayloadStore.resume(db, binding=root.binding, token=token).store(f"killed in {run_id}".encode())
                    code = 0
                finally:
                    os._exit(code)
            assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 70
        temps = sorted(root.binding.root.glob("*/.*.tmp"))
        assert len(temps) == 2 and len(staged_keys) == 4
        with root.db.read_only_connection() as conn:
            assert conn.scalar(select(func.count()).select_from(acquisitions)) == conn.scalar(
                select(func.count())
                .select_from(acquisitions)
                .where(acquisitions.c.temp_id.not_in([temp.name.split(".")[2] for temp in temps]))
            ), "no record names a killed writer's temporary file"

        for run_id in runs_:
            _heartbeat(root.db, run_id, seconds=3 * HOUR)
        with _aged(), patch.object(os, "unlink", side_effect=AssertionError("a file of a run in progress")):
            live, steps = _run(root.db, root.binding, remove=True)
        assert sorted(key for step in steps for key in step.held) == sorted(staged_keys)
        assert (live.held, live.held_temps, live.registered, live.removed, live.removed_temps) == (4, 2, 2, 0, 0)
        # One run records a staged file after the sweep has passed. The other never does.
        writer, token = runs_["run-a"]
        assert _registers(writer, token, staged_keys[0], "late")

        for run_id in runs_:
            _heartbeat(root.db, run_id, seconds=0)
        time.sleep(0.5)
        with patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25), _aged():
            dead, steps = _run(root.db, root.binding, remove=True)
        assert sorted(key for step in steps for key in step.removed) == sorted(staged_keys[1:])
        assert (dead.removed, dead.removed_temps, dead.held, dead.unexplained, dead.exit_code) == (3, 2, 0, 0, 0)
        assert not any(temp.exists() for temp in temps)
        for key in [*recorded, staged_keys[0]]:
            assert _file(root.binding, key).exists() and _digest(root.db, key) == ("ACTIVE", 1)
        # A worker that was only stalled and comes back cannot record a file that is gone.
        assert _registers(writer, token, staged_keys[1], "too-late") is False

    def test_only_a_run_that_executes_writes_a_file_before_its_record(self, root: _Root, store: LedgerStore, tmp_path: Path) -> None:
        """The span rule rests on this: a staging holder, and a run that is not executing, record first.

        If another kind of holder starts to write a file with no record, this
        fails, and the spans in ``_worker_spans_on`` must then cover it.
        """
        cases: dict[str, Callable[[bytes], object]] = {"staging holder": lambda data: store.acquire(data, deadline=monotonic() + 10)}
        unadmitted = staged(root.db, tmp_path, run_id="not-admitted")
        cases["run before admission"] = unadmitted.store.store
        ended, ended_token = _leader(root.db, tmp_path, run_id="ended-run")
        factory = make_factory(root.db, payload_store=ended)
        factory.run_lifecycle.complete_run(
            RunStatus.COMPLETED, coordination_token=ended_token, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
        )
        cases["run that has ended"] = ended.store
        for name, write in cases.items():
            data = f"written by a {name}".encode()
            key = sha256(data).hexdigest()
            try:
                write(data)
            except PayloadLedgerError:
                assert not _file(root.binding, key).exists(), name
                continue
            assert _digest(root.db, key) is not None, f"a {name} left a file with no record"
        executing, _ = _leader(root.db, tmp_path, run_id="executing-run")
        key = executing.store(b"written by an executing run")
        assert _file(root.binding, key).exists() and _digest(root.db, key) is None
        with root.db.read_only_connection() as conn:
            entry = conn.scalar(select(run_workers.c.entry_point).where(run_workers.c.run_id == "executing-run"))
        assert entry in leftovers.EXECUTING_ENTRY_POINTS

    def test_sweep_waits_for_a_registration_that_holds_the_namespace_lock(self, root: _Root, second: LandscapeDB) -> None:
        key = _orphan(root.binding, b"being registered")
        path = _file(root.binding, key)
        staged = path.lstat()
        with _aged():
            with second.write_connection() as conn:
                _registration_checks(conn, root.binding, key, path, staged)
                # The registration has passed its checks and has not committed.
                totals, _ = _run(root.db, root.binding, remove=True)
                assert totals.removed == 0 and not totals.complete and totals.exit_code == 1
                assert path.read_bytes() == b"being registered"
                claim_on(conn, root.binding, root.authority, attempt_id=uuid4().hex, members=(ClaimRequest(key, True),))
            after, _ = _run(root.db, root.binding, remove=True)
        assert (after.registered, after.leftovers, after.removed) == (1, 0, 0) and after.complete
        assert path.read_bytes() == b"being registered" and _digest(root.db, key) == ("ACTIVE", 1)

    def test_file_adopted_between_scan_and_decision_survives(self, root: _Root) -> None:
        root.plant()
        read_page = leftovers.LeftoverSweep._read_page

        def adopt_after_listing(sweep: leftovers.LeftoverSweep) -> leftovers._Page:
            page = read_page(sweep)
            if page.leftovers:
                assert page.leftovers == (KEY,)
                assert root.claim().members[0].sha256 == KEY
            return page

        with _aged(), patch.object(leftovers.LeftoverSweep, "_read_page", adopt_after_listing):
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.now_referenced, totals.removed) == (1, 1, 0)
        assert totals.complete, "a file a run recorded in time is not a failure"
        assert root.path.read_bytes() == DATA and _digest(root.db, KEY) == ("ACTIVE", 1)
        with root.db.connection() as conn:
            assert conn.execute(select(reservations)).first() is None
            assert conn.execute(select(permits)).first() is None
            assert conn.execute(select(work.c.kind, work.c.state)).all() == [("RECONCILE", "WITHDRAWN")]

    def test_file_written_again_between_listing_and_nomination_waits(self, root: _Root) -> None:
        """A writer that installs the same bytes after the listing has a recent file and no ledger row yet."""
        root.plant()
        read_page = leftovers.LeftoverSweep._read_page

        def install_after_listing(sweep: leftovers.LeftoverSweep) -> leftovers._Page:
            page = read_page(sweep)
            if page.leftovers:
                assert page.leftovers == (KEY,)
                fresh = root.path.with_name(f".{KEY}.{'0' * 32}.tmp")
                fresh.write_bytes(DATA)
                later = leftovers._wall_clock()
                os.utime(fresh, (later, later))
                os.replace(fresh, root.path)
            return page

        rows = _rows(root.db)
        with (
            _aged(),
            patch.object(leftovers.LeftoverSweep, "_read_page", install_after_listing),
            patch.object(os, "unlink", side_effect=AssertionError("recent payload")),
        ):
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.removed) == (1, 0) and totals.complete
        assert root.path.read_bytes() == DATA and _digest(root.db, KEY) is None
        after = _rows(root.db)
        for table in ("payload_work", "payload_members", "payload_reservations", "payload_permits", "payload_digests"):
            assert after[table] == rows[table], f"a file that is too recent is not nominated: {table}"

    def test_live_run_keeps_old_unrecorded_files_until_it_ends(self, root: _Root) -> None:
        """A run may have staged a file hours ago and not recorded it yet. Its age says nothing while the run is live."""
        run = active_run_payload(root.db, root.binding.root, "live-run")
        token = run.authority.token
        assert token is not None
        key = _orphan(root.binding, b"staged by the live run")
        path, temp = _file(root.binding, key), _orphan_temp(root.binding, key)
        # The leader keeps renewing its seat while the host and the database move two hours on.
        _heartbeat(root.db, "live-run", seconds=3 * HOUR)
        rows = _rows(root.db)
        with _aged(), patch.object(os, "unlink", side_effect=AssertionError("a live run's file")):
            report, _ = _run(root.db, root.binding, remove=False)
            kept, steps = _run(root.db, root.binding, remove=True)
        for totals in (report, kept):
            assert (totals.leftovers, totals.held, totals.young) == (0, 1, 0)
            assert (totals.temps, totals.held_temps, totals.young_temps) == (0, 1, 0)
            assert totals.complete and totals.exit_code == 0, "files left for a live run are not a failure"
        assert [step.held for step in steps if step.held] == [(key,)]
        assert kept.removed == 0 and kept.removed_temps == 0
        assert path.read_bytes() == b"staged by the live run" and temp.exists()
        after = _rows(root.db)
        for table in _LEDGER_WORK:
            assert after[table] == rows[table], table

        factory = make_factory(root.db, payload_store=run)
        factory.run_lifecycle.complete_run(
            RunStatus.COMPLETED, coordination_token=token, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
        )
        assert factory.run_coordination.release_seat(token=token) is SeatReleaseOutcome.RELEASED
        with _aged():
            ended, _ = _run(root.db, root.binding, remove=True)
        assert (ended.leftovers, ended.held, ended.removed) == (1, 0, 1)
        assert (ended.temps, ended.held_temps, ended.removed_temps) == (1, 0, 1) and ended.complete
        assert not path.exists() and not temp.exists() and _digest(root.db, key) == ("DELETED", 1)

    def test_run_whose_leader_stopped_holds_files_only_until_its_heartbeat_lapses(self, root: _Root) -> None:
        """Nothing closes the run of a killed worker. Its seat's deadline is the rule a takeover uses, and the rule here."""
        active_run_payload(root.db, root.binding.root, "stopped-run")
        key = _orphan(root.binding, b"staged, then the worker stopped")
        path = _file(root.binding, key)
        two_hours = 2 * HOUR
        # The deadline passed a minute ago: within the margin, the run still counts as live.
        _heartbeat(root.db, "stopped-run", seconds=two_hours - 60)
        with _aged():
            recent, _ = _run(root.db, root.binding, remove=True)
        assert (recent.held, recent.removed) == (1, 0) and path.exists()
        _heartbeat(root.db, "stopped-run", seconds=two_hours - leftovers.CLOCK_MARGIN_SECONDS - 60)
        with _aged():
            lapsed, _ = _run(root.db, root.binding, remove=True)
        assert (lapsed.held, lapsed.leftovers, lapsed.removed) == (0, 1, 1) and lapsed.complete
        assert not path.exists()
        with root.db.connection() as conn:
            assert conn.execute(select(runs.c.status, runs.c.completed_at).where(runs.c.run_id == "stopped-run")).one() == (
                RunStatus.RUNNING,
                None,
            ), "the run was never closed and no longer blocks the cleanup"

    def test_file_reused_by_a_run_that_started_just_after_it_is_left(self, root: _Root) -> None:
        """Written at T, the run starts shortly after and stages the same bytes, then waits for hours on a provider.

        Staging reuses the file and sets its time only when the file is more
        than a minute old, so the file's time stays before the run's start.
        """
        key = _orphan(root.binding, b"written before the run that reuses it")
        path = _file(root.binding, key)
        time.sleep(1.1)
        active_run_payload(root.db, root.binding.root, "batch-run")
        _heartbeat(root.db, "batch-run", seconds=4 * HOUR)
        assert leftovers._held_margin() == leftovers.CLOCK_MARGIN_SECONDS + inline.STAGING_REFRESH_SECONDS
        # With no allowance for clocks, the reuse limit alone still covers the file.
        with (
            patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25),
            _aged(3),
            patch.object(os, "unlink", side_effect=AssertionError("a live run's file")),
        ):
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.held, totals.young, totals.removed) == (0, 1, 0, 0) and totals.complete
        assert path.read_bytes() == b"written before the run that reuses it"

    def test_reserved_holder_holds_later_files_until_it_expires(self, root: _Root) -> None:
        """Only files that are not older than the oldest live holder's start are left for it."""
        before = _orphan(root.binding, b"older than every live holder")
        # The margin exists for clocks that differ. Here one host has both, and a second separates the times.
        time.sleep(1.1)
        with patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25), patch.object(inline, "STAGING_REFRESH_SECONDS", 0):
            _reserve_holder(root, "waiting", hours=5)
            after = _orphan(root.binding, b"written after the holder started")
            with _aged():
                first, _ = _run(root.db, root.binding, remove=True)
            assert (first.leftovers, first.held, first.removed) == (1, 1, 1)
            assert not _file(root.binding, before).exists() and _file(root.binding, after).exists()
        with _aged():
            within_margin, _ = _run(root.db, root.binding, remove=True)
        assert (within_margin.held, within_margin.removed) == (1, 0)
        with _aged(6):
            expired, _ = _run(root.db, root.binding, remove=True)
        assert (expired.held, expired.removed) == (0, 1) and not _file(root.binding, after).exists()

    def test_holder_that_starts_after_the_listing_holds_the_file_at_nomination(self, root: _Root) -> None:
        key = _orphan(root.binding, b"listed, then a run started")
        read_page = leftovers.LeftoverSweep._read_page

        def start_after_listing(sweep: leftovers.LeftoverSweep) -> leftovers._Page:
            page = read_page(sweep)
            if page.leftovers:
                assert page.leftovers == (key,)
                _reserve_holder(root, "late", hours=5)
            return page

        rows = _rows(root.db)
        with (
            _aged(),
            patch.object(leftovers.LeftoverSweep, "_read_page", start_after_listing),
            patch.object(os, "unlink", side_effect=AssertionError("a live holder's file")),
        ):
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.removed) == (1, 0) and totals.complete
        assert _file(root.binding, key).exists()
        after = _rows(root.db)
        for table in _LEDGER_WORK:
            assert after[table] == rows[table], table

    @pytest.mark.parametrize("moment", ["after the run ended", "in the middle of the run"])
    def test_files_recorded_after_the_moment_of_a_restored_database_are_never_removed(
        self, root: _Root, tmp_path: Path, moment: str
    ) -> None:
        """A database restored to an earlier point does not know the payloads recorded since. They are not leftovers."""
        run = active_run_payload(root.db, root.binding.root, "recording-run")
        token = run.authority.token
        assert token is not None
        earlier = _orphan(root.binding, b"a true leftover from before the backup")
        if moment == "after the run ended":
            factory = make_factory(root.db, payload_store=run)
            factory.run_lifecycle.complete_run(
                RunStatus.COMPLETED, coordination_token=token, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
            )
            assert factory.run_coordination.release_seat(token=token) is SeatReleaseOutcome.RELEASED
        # The last heartbeats that the backup holds.
        for run_id in (EARLIER_RUN, "recording-run"):
            _heartbeat(root.db, run_id, seconds=0.2)
        restored_url = _database_copy(root.db, tmp_path)
        time.sleep(1.5)
        # The store goes on working, and the folder is not restored with the database.
        recorded = [_orphan(root.binding, f"recorded after the backup {index}".encode()) for index in range(5)]
        for key in recorded:
            assert _register_as_a_run_would(root.db, root, key, _file(root.binding, key).lstat())
        later_temp = _orphan_temp(root.binding, recorded[0])
        unlink = os.unlink

        def checked_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            assert str(path) == earlier, "a payload the restored database does not know"
            unlink(path, *args, **kwargs)

        with (
            LandscapeDB.from_url(restored_url, create_tables=False) as restored,
            patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25),
            _aged(30),
            patch.object(os, "unlink", side_effect=checked_unlink),
        ):
            report, _ = _run(restored, root.binding, remove=False)
            # They are later than everything the restored database records, so a removal stops before the first file.
            refusal, _ = _run(restored, root.binding, remove=True)
            assert (refusal.refused, refusal.removed, refusal.exit_code) == (True, 0, 1) and _file(root.binding, earlier).exists()
            removal, steps = _run(restored, root.binding, remove=True, current=True)
        for totals in (report, removal):
            assert (totals.registered, totals.unplaced, totals.unplaced_temps) == (0, 5, 1), "the restored database knows none of them"
            assert totals.unexplained == 6 and totals.held == 0 and totals.young == 0
            assert totals.complete and totals.later == 6 and not totals.refused
            assert totals.later_newest == effects.file_age_anchor(later_temp.lstat())
        # The file from before the backup moment is a leftover and goes. The exit code still says to look.
        assert (report.leftovers, removal.leftovers, removal.removed) == (1, 1, 1)
        assert sorted(key for step in steps for key in step.unplaced) == sorted(recorded)
        # Files that the command rightly leaves are explained, and are not a failure of a scheduled removal.
        assert report.exit_code == 0 and removal.exit_code == 0
        for key in recorded:
            assert _file(root.binding, key).exists() and _digest(root.db, key) == ("ACTIVE", 1)
        assert later_temp.exists() and not _file(root.binding, earlier).exists()

    @pytest.mark.parametrize("written", ["inside the covered time", "beyond it", "both"])
    def test_restored_database_and_the_time_that_its_last_runs_cover(self, root: _Root, tmp_path: Path, written: str) -> None:
        """With the real margins: runs that execute at the backup moment cover their last deadline and the clock margin after it.

        Files recorded in that time cannot be told from leftovers, which is
        why the question before a removal names the danger. One file beyond
        it is the sign of an older database and stops the whole removal.
        """
        for name in ("first-run", "second-run"):
            active_run_payload(root.db, root.binding.root, name)
        earlier = [_orphan(root.binding, f"a true leftover from before the backup {index}".encode()) for index in range(2)]
        # The last heartbeats that the backup holds, with the real liveness window.
        for run_id in (EARLIER_RUN, "first-run", "second-run"):
            _heartbeat(root.db, run_id, seconds=80)
        with root.db.read_only_connection() as conn:
            deadline = conn.scalar(select(func.max(run_workers.c.heartbeat_expires_at)))
            assert type(deadline) is datetime
            covered = leftovers._aware(deadline, read_landscape_decision_time(conn)).timestamp() + leftovers.CLOCK_MARGIN_SECONDS
        restored_url = _database_copy(root.db, tmp_path)
        times: dict[int, float] = {}

        def recorded_at(seconds: float, label: str, count: int) -> list[str]:
            """The newer database records these. Their file time is set against the covered time."""
            keys = [_orphan(root.binding, f"recorded {label} {index}".encode()) for index in range(count)]
            for index, key in enumerate(keys):
                info = _file(root.binding, key).lstat()
                assert _register_as_a_run_would(root.db, root, key, info)
                times[info.st_ino] = covered + seconds + index / 10
            return keys

        inside = recorded_at(-5, "inside", 3) if written != "beyond it" else []
        beyond = recorded_at(5, "beyond", 4) if written != "inside the covered time" else []
        anchor = effects.file_age_anchor
        with (
            LandscapeDB.from_url(restored_url, create_tables=False) as restored,
            patch.object(effects, "file_age_anchor", lambda info: times.get(info.st_ino, anchor(info))),
            _aged(30),
        ):
            report, _ = _run(restored, root.binding, remove=False)
            assert (report.leftovers, report.later, report.unexplained) == (2 + len(inside), len(beyond), len(beyond))
            assert report.exit_code == 0 and not report.refused
            question = leftover_removal_line("database", "folder", report)
            assert f"{2 + len(inside)} files in no ledger record can be removed" in question
            assert f"{len(beyond)} further files that no recorded run explains are left." in question
            assert (
                "Continue only if this is the newest copy of this database: files that a newer copy has recorded would be lost." in question
            )
            if not beyond:
                # Nothing shows that the database is older. Only the question stands between these files and a removal.
                return
            assert report.later_newest == covered + 5 + (len(beyond) - 1) / 10
            with patch.object(os, "unlink", side_effect=AssertionError("refused")):
                refusal, steps = _run(restored, root.binding, remove=True)
            assert (refusal.refused, refusal.later, refusal.removed, refusal.exit_code) == (True, len(beyond), 0, 1)
            assert not any(step.removed or step.temp_results or (step.ledger is not None and step.ledger.nominated) for step in steps)
            if written == "beyond it":
                # The operator states that this is the newest copy: the leftovers go, the unexplained files never do.
                removal, _ = _run(restored, root.binding, remove=True, current=True)
                assert (removal.refused, removal.removed, removal.exit_code) == (False, 2, 0)
        for key in inside + beyond:
            assert _file(root.binding, key).exists() and _digest(root.db, key) == ("ACTIVE", 1)
        assert [_file(root.binding, key).exists() for key in earlier] == [written == "both"] * 2

    @pytest.mark.parametrize("later_use", ["the run is resumed and ends", "the run is resumed and still runs", "the run is exported again"])
    def test_run_used_again_on_a_restored_database_does_not_cover_the_time_between(
        self, root: _Root, tmp_path: Path, later_use: str
    ) -> None:
        """Each worker gives its own span. A later worker of an old run does not stretch the run over the lost period."""
        run = active_run_payload(root.db, root.binding.root, "old-run")
        token = run.authority.token
        assert token is not None
        earlier = _orphan(root.binding, b"a true leftover of the first worker")
        if later_use == "the run is exported again":
            factory = make_factory(root.db, payload_store=run)
            factory.run_lifecycle.complete_run(
                RunStatus.COMPLETED, coordination_token=token, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
            )
            assert factory.run_coordination.release_seat(token=token) is SeatReleaseOutcome.RELEASED
        for run_id in (EARLIER_RUN, "old-run"):
            _heartbeat(root.db, run_id, seconds=0.2)
        restored_url = _database_copy(root.db, tmp_path)
        time.sleep(1.5)
        # The lost period: the newer database records these, the restored one never knew them.
        recorded = [_orphan(root.binding, f"recorded in the lost period {index}".encode()) for index in range(5)]
        for key in recorded:
            assert _register_as_a_run_would(root.db, root, key, _file(root.binding, key).lstat())
        time.sleep(1.5)
        unlink = os.unlink
        allowed = {earlier}

        def checked_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            assert str(path) in allowed, "a payload of the lost period"
            unlink(path, *args, **kwargs)

        with LandscapeDB.from_url(restored_url, create_tables=False) as restored, patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25):
            coordination = RunCoordinationRepository(restored.engine)
            if later_use != "the run is exported again":
                again = coordination.acquire_run_leadership(
                    run_id="old-run", worker_id="worker:old-run:resumed", window_seconds=80, entry_point="resume"
                )
                # A file that the resumed worker leaves is a leftover of the database now in use.
                allowed.add(_orphan(root.binding, b"left by the resumed worker"))
                if later_use == "the run is resumed and ends":
                    make_factory(restored).run_lifecycle.complete_run(
                        RunStatus.COMPLETED, coordination_token=again, reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE
                    )
            else:
                again = coordination.acquire_export_leadership(run_id="old-run", worker_id="worker:old-run:export", window_seconds=80)
                # An export worker cannot write a payload, so it explains no file.
                recorded.append(_orphan(root.binding, b"written while only an export held the run"))
            if later_use != "the run is resumed and still runs":
                assert coordination.release_seat(token=again) is SeatReleaseOutcome.RELEASED
            # Otherwise the seat names the resumed worker, whose deadline says nothing about the first worker.
            exported = later_use == "the run is exported again"
            if exported:
                # With no later worker that executes, the files of the lost period are later than everything on record.
                with _aged(30), patch.object(os, "unlink", side_effect=AssertionError("refused")):
                    refusal, _ = _run(restored, root.binding, remove=True)
                assert (refusal.refused, refusal.later, refusal.removed, refusal.exit_code) == (True, len(recorded), 0, 1)
            # A later worker that executes ends after those files, so they are not the sign and only the span rule keeps them.
            with _aged(30), patch.object(os, "unlink", side_effect=checked_unlink):
                removal, steps = _run(restored, root.binding, remove=True, current=exported)
        assert sorted(key for step in steps for key in step.unplaced) == sorted(recorded)
        assert (removal.removed, removal.exit_code) == (len(allowed), 0)
        for key in recorded:
            assert _file(root.binding, key).exists()
        for key in allowed:
            assert not _file(root.binding, key).exists()

    def test_leftovers_of_a_stopped_follower_and_of_a_resumed_run_are_found(self, root: _Root) -> None:
        """What the per-worker rule must not lose: files of a follower that stopped, of a leader that stopped, and of the leader after it."""
        run = active_run_payload(root.db, root.binding.root, "long-run")
        coordination = RunCoordinationRepository(root.db.engine)
        with root.db.read_only_connection() as conn:
            config_hash = conn.scalar(select(runs.c.config_hash).where(runs.c.run_id == "long-run"))
        with patch.object(leftovers, "CLOCK_MARGIN_SECONDS", 0.25):
            for run_id in (EARLIER_RUN, "long-run"):
                _heartbeat(root.db, run_id, seconds=30)
            follower = coordination.admit_follower(
                run_id="long-run",
                worker_id="worker:long-run:follower",
                config_hash=config_hash,
                window_seconds=30,
                payload_binding=root.binding,
            )
            # Only the follower is alive from here: the leaders' last deadlines pass.
            with root.db.engine.begin() as conn:
                conn.execute(
                    update(run_workers)
                    .where(run_workers.c.worker_id != follower.worker_id)
                    .values(heartbeat_expires_at=read_landscape_decision_time(conn))
                )
                conn.execute(update(seats).values(leader_heartbeat_expires_at=read_landscape_decision_time(conn)))
            time.sleep(1)
            by_follower = _orphan(root.binding, b"left by the follower")
            with root.db.engine.begin() as conn:
                conn.execute(
                    update(run_workers)
                    .where(run_workers.c.worker_id == follower.worker_id)
                    .values(heartbeat_expires_at=read_landscape_decision_time(conn))
                )
            time.sleep(1)
            by_nobody = _orphan(root.binding, b"written after every worker stopped")
            time.sleep(1)
            resumed = coordination.acquire_run_leadership(
                run_id="long-run", worker_id="worker:long-run:resumed", window_seconds=80, entry_point="resume"
            )
            by_resumed = _orphan(root.binding, b"left by the resumed leader")
            assert run.authority.token != resumed
            with _aged(30):
                totals, steps = _run(root.db, root.binding, remove=True)
        assert [key for step in steps for key in step.unplaced] == [by_nobody]
        assert sorted(key for step in steps for key in step.removed) == sorted([by_follower, by_resumed])
        assert totals.exit_code == 0 and _file(root.binding, by_nobody).exists()

    def test_file_written_when_no_run_was_on_record_is_never_removed(self, store: LedgerStore, ledger_db: LandscapeDB) -> None:
        """A folder that holds files from a time this database has no run for: another store's, or a newer folder."""
        key = _orphan(store.binding, b"nothing on record wrote this")
        temp = _orphan_temp(store.binding, key)
        with _aged(), patch.object(os, "unlink", side_effect=AssertionError("unexplained file")):
            report, _ = _run(ledger_db, store.binding, remove=False)
            refusal, _ = _run(ledger_db, store.binding, remove=True)
            removal, _ = _run(ledger_db, store.binding, remove=True, current=True)
        # With no run on record every unrecorded file is later than all of them.
        assert (refusal.refused, refusal.later, refusal.exit_code) == (True, 2, 1) and not report.refused
        for totals in (report, removal):
            assert (totals.leftovers, totals.temps, totals.unplaced, totals.unplaced_temps) == (0, 0, 1, 1) and totals.complete
            assert (totals.leftover_bytes, totals.oldest, totals.newest) == (0, None, None)
        assert (report.exit_code, removal.exit_code) == (0, 0) and report.unexplained == removal.unexplained == 2
        assert _file(store.binding, key).exists() and temp.exists()

    def test_worker_of_another_store_in_the_same_database_explains_no_file(self, root: _Root) -> None:
        """Two stores in one database whose runs executed at different times. A file answers to the runs of its own store only."""
        other = provision_share_root(root.db, root.binding)
        assert other.namespace != root.binding.namespace
        with root.db.write_connection() as conn:
            stage = reserve_holder_on(
                conn,
                other,
                kind=PayloadHolderKind.RUN,
                holder_id="other-run",
                owner_id="stager",
                request_id="request",
                expires_at=read_landscape_decision_time(conn) + timedelta(minutes=10),
            )
        make_factory(root.db).run_lifecycle.begin_run(
            {},
            CANONICAL_VERSION,
            run_id="other-run",
            payload_admission=RunPayloadAdmission(other, stage, "request", (), PayloadRunMode.RUNNABLE),
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        with root.db.read_only_connection() as conn:
            held = conn.execute(select(holders.c.namespace, holders.c.state).where(holders.c.holder_id == "other-run")).one()
            executing = conn.scalar(select(run_workers.c.entry_point).where(run_workers.c.run_id == "other-run"))
        assert (held.namespace, held.state, executing) == (other.namespace, "ACTIVE", "run")
        # This store's own run executed hours ago. Only the other store's run was executing when the files below were written.
        with root.db.engine.begin() as conn:
            now = read_landscape_decision_time(conn)
            began, ended = now - timedelta(hours=3), now - timedelta(hours=2)
            conn.execute(
                update(run_workers).where(run_workers.c.run_id == EARLIER_RUN).values(registered_at=began, heartbeat_expires_at=ended)
            )
            conn.execute(update(seats).where(seats.c.run_id == EARLIER_RUN).values(leader_heartbeat_expires_at=ended))
        key = _orphan(root.binding, b"written at a time of the other store's run")
        temp = _orphan_temp(root.binding, key)
        with _aged(), patch.object(os, "unlink", side_effect=AssertionError("a file that no run of its own store explains")):
            report, _ = _run(root.db, root.binding, remove=False)
            assert (report.leftovers, report.temps, report.unplaced, report.unplaced_temps, report.later) == (0, 0, 1, 1, 2)
            # The ledger itself accepts a run only in the store this database is bound to, so a removal stops at its first read.
            for current in (False, True):
                with pytest.raises(PayloadEvidenceError, match="lacks a bound payload generation"):
                    _run(root.db, root.binding, remove=True, current=current)
        assert _file(root.binding, key).exists() and temp.exists()
        # A run of this store at that time: the same files are its leftovers.
        active_run_payload(root.db, root.binding.root, "own-run")
        with _aged():
            explained, _ = _run(root.db, root.binding, remove=False)
        assert (explained.leftovers, explained.temps, explained.unexplained, explained.later) == (1, 1, 0, 0)

    def test_counts_bytes_and_times_of_what_a_removal_would_take(self, root: _Root) -> None:
        first = _orphan(root.binding, b"one")
        time.sleep(0.05)
        second_key = _orphan(root.binding, b"three")
        temp = _orphan_temp(root.binding, first, b"partial")
        with _aged():
            report, _ = _run(root.db, root.binding, remove=False)
        assert (report.leftovers, report.temps, report.leftover_bytes) == (2, 1, len(b"one") + len(b"three") + len(b"partial"))
        times = [effects.file_age_anchor(path.lstat()) for path in (_file(root.binding, first), _file(root.binding, second_key), temp)]
        assert (report.oldest, report.newest) == (min(times), max(times))

    def test_temporary_file_whose_removal_fails_is_reported_and_decided_again(self, root: _Root) -> None:
        key = _orphan(root.binding, b"kept beside its temp")
        _file(root.binding, key).unlink()
        temp = _orphan_temp(root.binding, key)
        unlink = os.unlink

        def failing(path: Any, *args: Any, **kwargs: Any) -> None:
            if str(path).endswith(".tmp"):
                raise OSError(errno.EIO, "input/output error")
            unlink(path, *args, **kwargs)

        with _aged(), patch.object(os, "unlink", side_effect=failing):
            failed, _ = _run(root.db, root.binding, remove=True)
        assert (failed.failed_temps, failed.removed_temps) == (1, 0) and failed.exit_code == 1 and temp.exists()
        with root.db.read_only_connection() as conn:
            actions = [json.loads(row)["action"] for row in conn.scalars(select(events.c.evidence_json).where(events.c.sha256 == key))]
        assert sorted(actions) == ["orphan_temp_failed", "remove_orphan_temp"], "the outcome is recorded, not left open"
        with _aged():
            again, _ = _run(root.db, root.binding, remove=True)
        assert (again.failed_temps, again.removed_temps) == (0, 1) and again.exit_code == 0 and not temp.exists()

    def test_shard_folder_open_to_others_is_named(self, root: _Root) -> None:
        key = _orphan(root.binding, b"in a folder others can write to")
        shard = _file(root.binding, key).parent
        shard.chmod(0o770)
        with _aged(), pytest.raises(PayloadFolderError, match="private payload directory"):
            _run(root.db, root.binding, remove=True)
        assert leftovers.open_shards(root.binding) == (shard.name,)
        shard.chmod(0o700)
        assert leftovers.open_shards(root.binding) == ()

    def test_clocks_that_differ_refuse_while_a_holder_is_live(self, root: _Root) -> None:
        _reserve_holder(root, "waiting", hours=5)
        key = _orphan(root.binding, b"cannot be compared")
        rows, tree = _rows(root.db), _tree(root.binding.root)
        # The host clock is two hours ahead of the database clock.
        with patch.object(leftovers, "_wall_clock", lambda: time.time() + 2 * HOUR):
            for remove in (False, True):
                with pytest.raises(leftovers.LeftoverClockError, match="clock"):
                    _run(root.db, root.binding, remove=remove)
        assert _file(root.binding, key).exists() and _tree(root.binding.root) == tree
        after = _rows(root.db)
        for table in _LEDGER_WORK:
            assert after[table] == rows[table], table

    def test_referenced_file_is_never_nominated(self, root: _Root) -> None:
        pending = root.claim()
        proof = _verify(root, pending)
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, pending, verified=(proof,))
        rows = _rows(root.db)
        with _aged(), patch.object(os, "unlink", side_effect=AssertionError("referenced payload")):
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.listed, totals.registered, totals.leftovers, totals.removed) == (1, 1, 0, 0) and totals.complete
        assert root.path.read_bytes() == DATA
        after = _rows(root.db)
        # Nothing is nominated, so no work, member, reservation or permit row exists to withdraw.
        for table in ("payload_work", "payload_members", "payload_reservations", "payload_permits", "payload_digests", "payload_claims"):
            assert after[table] == rows[table], table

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
        tree, beyond = _tree(binding.root), _tree(outside)

        with _aged():
            report, steps = _run(root.db, binding, remove=False)
            totals, _ = _run(root.db, binding, remove=True)
        for result in (report, totals):
            assert (result.leftovers, result.temps, result.removed, result.removed_temps) == (0, 0, 0, 0)
            assert result.unknown == 7 and result.complete
        names = {(entry.shard, entry.name) for step in steps for entry in step.unknown}
        assert (None, "ab") in names and (None, "notes.txt") in names and (KEY[:2], linked) in names and (KEY[:2], twice) in names
        assert _tree(binding.root) == tree and _tree(outside) == beyond
        assert target.read_bytes() == b"not in the payload folder" and (elsewhere / foreign).read_bytes() == b"foreign"
        with root.db.connection() as conn:
            assert conn.execute(select(work)).first() is None

    def test_recent_files_and_attributed_temps_are_left(self, root: _Root) -> None:
        key = _orphan(root.binding, b"just written")
        recent_temp = _orphan_temp(root.binding, key)
        claimed = root.claim()
        attributed = _temp(root, claimed)
        attributed.parent.mkdir(mode=0o700, exist_ok=True)
        attributed.write_bytes(b"a two-phase writer owns this")

        # No clock patch: every file is seconds old.
        totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.young, totals.young_temps, totals.attributed_temps) == (1, 1, 1)
        assert (totals.leftovers, totals.temps, totals.removed, totals.removed_temps) == (0, 0, 0, 0) and totals.complete
        assert _file(root.binding, key).read_bytes() == b"just written" and recent_temp.exists() and attributed.exists()
        assert _digest(root.db, key) is None

        # Old enough: the leftover temp goes, the temp an acquisition names stays for its own disposition.
        with _aged():
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.temps, totals.removed_temps, totals.attributed_temps) == (1, 1, 1)
        assert not recent_temp.exists() and attributed.read_bytes() == b"a two-phase writer owns this"

    def test_temp_that_an_acquisition_names_or_that_is_recent_is_kept(self, root: _Root) -> None:
        """The decision is made again under the lock, whatever an earlier listing showed."""
        key = sha256(b"late").hexdigest()
        orphan = _orphan_temp(root.binding, key)
        claimed = root.claim()
        owned = _temp(root, claimed)
        owned.parent.mkdir(mode=0o700, exist_ok=True)
        owned.write_bytes(b"a two-phase writer owns this")
        namespace = root.binding.namespace
        with arbitration.arbitrate(
            root.db, root.binding, LockMode.EXCLUSIVE, limits=_policy().arbitration, deadline=monotonic() + 10, owner_id="operator"
        ) as scope:
            local = _approval(root.db, root.binding).qualify(scope)

            def clean(temp: effects.OrphanTemp, older_than: float) -> effects.TempResult:
                return effects.cleanup_orphan_temp(scope, temp, older_than=older_than, operation_id="op", actor_id="operator", local=local)

            unowned = effects.OrphanTemp(namespace=namespace, sha256=key, temp_id=orphan.name.split(".")[2])
            named = effects.OrphanTemp(namespace=namespace, sha256=KEY, temp_id=owned.name.split(".")[2])
            with patch.object(os, "unlink", side_effect=AssertionError("kept temp")):
                assert clean(unowned, time.time() - HOUR) is effects.TempResult.RETAINED
                assert clean(named, time.time() + HOUR) is effects.TempResult.RETAINED
            assert orphan.exists() and owned.read_bytes() == b"a two-phase writer owns this"
            with root.db.connection() as conn:
                assert conn.execute(select(events).where(events.c.operation_id == "op")).first() is None
            with pytest.raises(PayloadLedgerError, match="exact bound temporary payload"):
                clean(replace(unowned, namespace="other"), time.time() + HOUR)
            # Another file takes the name after the decision is recorded: it is kept, and the record says so.
            insert = effects._insert_event_on

            def record_then_replace(conn: Any, binding: Any, event_id: str, event: Any) -> None:
                if "remove_orphan_temp" in event.evidence_json:
                    orphan.unlink()
                    orphan.write_bytes(b"another writer")
                insert(conn, binding, event_id, event)

            with patch.object(effects, "_insert_event_on", record_then_replace):
                assert clean(unowned, time.time() + HOUR) is effects.TempResult.RETAINED
            assert orphan.read_bytes() == b"another writer"
            with root.db.connection() as conn:
                kept = conn.scalars(select(events.c.evidence_json).where(events.c.operation_id == "op")).all()
            assert sorted(json.loads(item)["action"] for item in kept) == ["orphan_temp_kept", "remove_orphan_temp"]
            assert clean(unowned, time.time() + HOUR) is effects.TempResult.REMOVED
            assert clean(unowned, time.time() + HOUR) is effects.TempResult.UNOBSERVED
        assert not orphan.exists() and owned.exists()

    @pytest.mark.parametrize("fault", ["contention", "a commit that cannot be confirmed"])
    def test_removal_that_meets_a_fault_is_finished_before_the_command_returns(self, root: _Root, tmp_path: Path, fault: str) -> None:
        """A fault before each ledger transaction of one removal, several files each time. No file is left under removal."""

        def fail() -> None:
            raise PayloadContentionError("injected") if fault == "contention" else PayloadCommitUnknown("injected")

        def under_removal() -> list[str]:
            with root.db.read_only_connection() as conn:
                deleting = set(conn.scalars(select(digests.c.sha256).where(digests.c.state == "DELETING")))
                frozen = set(conn.scalars(select(members.c.sha256).where(members.c.state.in_(FROZEN_MEMBER_STATES))))
                issuing = set(conn.scalars(select(permits.c.sha256).where(permits.c.state == PayloadPermitState.ISSUING)))
            return sorted(deleting | frozen | issuing)

        reached = 0
        contents: list[bytes] = []
        for index in range(_KILL_POINTS):
            batch = [f"{fault} {index} {number}".encode() for number in range(3)]
            for content in batch:
                _orphan(root.binding, content)
            with _aged(), _at_boundary(index, fail) as opened:
                totals, _ = _run(root.db, root.binding, remove=True)
            if opened[0] <= index:
                # The removal of three files has fewer transactions than this.
                assert totals.complete
                continue
            reached += 1
            contents += batch
            assert under_removal() == [] and totals.begun == (), f"left under removal after a fault before transaction {index}"
            # Where the command says to run it again, nothing waits on that.
            assert totals.unresolved == 0
            with _aged():
                again, _ = _run(root.db, root.binding, remove=True)
            assert again.complete and again.begun == ()
        assert reached >= 20
        # A run that stores the same bytes afterwards is not refused.
        writer, token = _leader(root.db, tmp_path, run_id="later-run")
        for number, content in enumerate(contents[:12]):
            key = writer.store(content)
            _publish(writer, token, key, f"again-{number}")
            assert _file(root.binding, key).read_bytes() == content and _digest(root.db, key) is not None

    def test_removal_that_contention_halts_is_named_when_no_attempt_finishes_it(self, root: _Root) -> None:
        """Contention before each ledger transaction, and no time to finish: what is left under removal is what is named."""

        def fail() -> None:
            raise PayloadContentionError("injected")

        named = 0
        for index in range(_KILL_POINTS):
            _orphan(root.binding, f"halted {index}".encode())
            with _aged(), _at_boundary(index, fail), patch.object(leftovers.LeftoverSweep, "settle", lambda self, seconds: iter(())):
                try:
                    totals = _run(root.db, root.binding, remove=True)[0]
                except PayloadCommitUnknown:
                    # Where the fault makes a commit unconfirmable, the attempts that are switched off here would have run.
                    totals = None
            with root.db.read_only_connection() as conn:
                deleting = tuple(sorted(conn.scalars(select(digests.c.sha256).where(digests.c.state == "DELETING"))))
            if totals is not None:
                assert totals.begun == deleting, f"contention before transaction {index}"
                named += bool(deleting)
            with _aged():
                again, _ = _run(root.db, root.binding, remove=True)
            assert again.complete and again.begun == ()
        assert named

    def test_removal_that_cannot_be_finished_names_the_file(self, root: _Root) -> None:
        """Contention that outlasts every attempt: the command says which file is left and what that means."""
        key = _orphan(root.binding, b"begun and not finished")
        original = arbitration._transaction

        @contextmanager
        def busy(*args: Any, **kwargs: Any) -> Iterator[Connection]:
            # From the moment the removal is recorded as begun, the database is busy.
            if _digest(root.db, key) == ("DELETING", 1):
                raise PayloadContentionError("injected")
            with original(*args, **kwargs) as conn:
                yield conn

        _orphan(root.binding, b"a second file, which waits")
        batch = executor.execute_reconcile_batch
        nominated: list[int] = []

        def counted(*args: Any, **kwargs: Any) -> Any:
            nominated.append(len(kwargs["candidates"]))
            return batch(*args, **kwargs)

        with (
            _aged(),
            patch.object(arbitration, "_transaction", busy),
            patch.object(leftovers, "SETTLE_SECONDS", 1.0),
            patch.object(executor, "execute_reconcile_batch", counted),
        ):
            started = monotonic()
            totals, _ = _run(root.db, root.binding, remove=True)
            # The read that confirms the recorded request repeats until the window's budget ends, then the
            # finishing attempts take their second. Measured 21.1 s with the 20 s window of this policy.
            policy = _policy()
            assert 0.9 <= monotonic() - started < policy.batch_seconds + policy.disposition_seconds + 1.0
        # One file was begun. Every later attempt goes on with it and takes no new file.
        assert sum(nominated) == 1 and len(nominated) > nominated.index(1) + 2, nominated
        if _digest(root.db, key) == ("DELETING", 1):
            assert totals.begun == (key,) and totals.exit_code == 1
            _, warning = leftover_summary(root.binding.root_id, totals, delete=True)
            assert warning is not None and f"begun and is not finished: {key}." in warning
            assert "a pipeline run that stores the same content waits and then stops with an error" in warning
            assert "Run the command again now." in warning
        else:
            pytest.fail(f"the fault came before the removal was begun or after it ended: {_digest(root.db, key)}")
        with _aged():
            again, _ = _run(root.db, root.binding, remove=True)
        assert again.complete and again.begun == () and _digest(root.db, key) == ("DELETED", 1)

    @pytest.mark.parametrize("index", range(_KILL_POINTS))
    def test_killed_removal_is_finished_or_reported_by_the_next_run(self, root: _Root, index: int) -> None:
        """Kill a separate process before one of its ledger transactions, then run the command again."""
        url = root.db.engine.url.render_as_string(hide_password=False)
        key = _orphan(root.binding, b"killed")
        path = _file(root.binding, key)
        child = os.fork()
        if child == 0:
            # A separate process with its own connections. It never returns to pytest.
            code = 99
            try:
                with LandscapeDB.from_url(url, create_tables=False) as db, _aged(), _at_boundary(index, lambda: os._exit(70)):
                    _run(db, root.binding, remove=True)
                code = 0
            finally:
                os._exit(code)
        _, status = os.waitpid(child, 0)
        code = os.waitstatus_to_exitcode(status)
        assert code in (0, 70), f"the child failed: {code}"
        if code == 0:
            # The removal has fewer transactions than this. Every earlier point is another case.
            assert index >= _KILL_POINTS - 8
        with root.db.connection() as conn:
            issued = conn.scalar(select(permits.c.state).where(permits.c.sha256 == key))
        recorded = _digest(root.db, key)
        assert not path.exists() or recorded is None or recorded[0] != "DELETED"
        with _aged():
            totals, _ = _run(root.db, root.binding, remove=True)
        if issued == PayloadPermitState.ISSUING:
            # The request was recorded and its outcome was not. Only the dead process knew whether it
            # unlinked, so the next run reports the request and deletes nothing on a guess.
            assert (totals.unresolved, totals.exit_code, totals.removed) == (1, 1, 0)
            assert _digest(root.db, key) == ("DELETING", 1)
        else:
            assert not path.exists() and _digest(root.db, key) == ("DELETED", 1)
            assert (totals.unresolved, totals.exit_code) == (0, 0) and totals.complete
            with _aged():
                again, _ = _run(root.db, root.binding, remove=True)
            assert (again.removed, again.leftovers) == (0, 0) and again.complete

    def test_kill_points_cover_every_transaction_of_a_removal(self, root: _Root) -> None:
        _orphan(root.binding, b"killed")
        with _aged(), _at_boundary(-1, lambda: None) as opened:
            totals, _ = _run(root.db, root.binding, remove=True)
        assert totals.removed == 1 and _KILL_POINTS - 8 < opened[0] < _KILL_POINTS, opened[0]

    def test_large_folder_is_walked_in_bounded_pages(self, root: _Root) -> None:
        pending = root.claim()
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, pending, verified=(_verify(root, pending),))
        keys = {_orphan(root.binding, bytes([value])) for value in range(7)}
        policy = replace(_policy(), page_size=3)
        windows = executor.execute_reconcile_batch
        opened: list[tuple[str, ...]] = []

        def counted(*args: Any, candidates: tuple[str, ...], **kwargs: Any) -> executor.PurgeProgress:
            opened.append(candidates)
            return windows(*args, candidates=candidates, **kwargs)

        with _aged(), patch.object(executor, "execute_reconcile_batch", counted):
            totals, steps = _run(root.db, root.binding, remove=True, policy=policy)
        assert all(step.listed <= 3 and len(step.leftovers) <= 3 for step in steps)
        assert all(len(candidates) <= 3 for candidates in opened)
        assert (totals.listed, totals.registered, totals.leftovers, totals.removed) == (8, 1, 7, 7) and totals.complete
        assert all(not _file(root.binding, key).exists() for key in keys) and root.path.read_bytes() == DATA

        opened.clear()
        with _aged(), patch.object(executor, "execute_reconcile_batch", counted):
            again, _ = _run(root.db, root.binding, remove=True, policy=policy)
        # With nothing left over, the only ledger window is the one that looks for interrupted work.
        assert opened == [()] and again.removed == 0 and again.complete

    def test_stop_leaves_everything_for_the_next_run(self, root: _Root) -> None:
        key = _orphan(root.binding, b"stopped")
        temp = _orphan_temp(root.binding, key)
        stop = Event()
        stop.set()
        with _aged():
            totals, _ = _run(root.db, root.binding, remove=True, stop=stop)
            assert not totals.complete and totals.exit_code == 1 and totals.removed == 0
            assert _file(root.binding, key).exists() and temp.exists()
            stop.clear()
            totals, _ = _run(root.db, root.binding, remove=True, stop=stop)
        assert totals.complete and (totals.removed, totals.removed_temps) == (1, 1)

    @pytest.mark.parametrize(
        "way",
        ["stop", "deadline", "refused by the folder", "crash", "crash, then a takeover that stops", "crash, then a refused command"],
    )
    def test_file_whose_removal_ended_after_its_reservation_is_found_again(self, root: _Root, way: str) -> None:
        """The record never says DELETED while the file exists, and the next command removes the file."""
        key = _orphan(root.binding, b"reserved and not removed")
        path = _file(root.binding, key)
        url = root.db.engine.url.render_as_string(hide_password=False)
        stop = Event()
        reached: list[int] = []

        def stopped(*args: Any, **kwargs: Any) -> Any:
            # The reservation is committed. The removal was not requested yet.
            assert _digest(root.db, key) == ("DELETING", 1)
            reached.append(1)
            if way == "deadline":
                raise PayloadDeadlineError("injected")
            stop.set()
            raise effects.EffectStopped("injected")

        def never_recorded_as_deleted() -> None:
            assert path.exists()
            digest = _digest(root.db, key)
            assert digest is not None and digest[0] != "DELETED", digest

        with _aged():
            if way.startswith("crash"):
                child = os.fork()
                if child == 0:
                    # A separate process with its own connections. It never returns to pytest.
                    code = 99
                    try:
                        with (
                            LandscapeDB.from_url(url, create_tables=False) as db,
                            patch.object(effects.PayloadIssuer, "issue", lambda *args, **kwargs: os._exit(70)),
                        ):
                            _run(db, root.binding, remove=True)
                    finally:
                        os._exit(code)
                assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 70
                assert _digest(root.db, key) == ("DELETING", 1)
                never_recorded_as_deleted()
            if way == "refused by the folder":
                # What the kernel answers for a folder without write permission. A mode would not stop root.
                with patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "refused")) as unlink:
                    first, _ = _run(root.db, root.binding, remove=True)
                assert unlink.called
                assert first.exit_code == 1 and first.failed >= 1 and first.removed == 0
                never_recorded_as_deleted()
            elif way == "crash, then a refused command":
                refuse = PayloadRemovalRefused("the server may not record a removal")
                with (
                    patch.object(executor, "require_removal_route", side_effect=refuse),
                    patch.object(effects, "require_removal_route", side_effect=refuse),
                    pytest.raises(PayloadRemovalRefused, match="No unfinished removal holds content"),
                ):
                    _run(root.db, root.binding, remove=True)
                never_recorded_as_deleted()
                assert _digest(root.db, key) == ("ACTIVE", 1)
            elif way != "crash":
                with patch.object(effects.PayloadIssuer, "issue", stopped):
                    first, _ = _run(root.db, root.binding, remove=True, stop=stop)
                assert reached and first.exit_code == 1 and first.removed == 0
                never_recorded_as_deleted()
                assert _digest(root.db, key) == ("ACTIVE", 1)
                counted, _ = _run(root.db, root.binding, remove=False)
                assert (counted.leftovers, counted.registered) == (1, 0)
            again, _ = _run(root.db, root.binding, remove=True)
            assert again.complete and again.removed == 1 and not path.exists()
            assert _digest(root.db, key) == ("DELETED", 1)
            last, _ = _run(root.db, root.binding, remove=True)
        assert last.complete and (last.listed, last.removed) == (0, 0)

    def test_file_of_a_deleted_digest_is_a_leftover_unless_a_quarantine_is_open(self, root: _Root) -> None:
        key = _orphan(root.binding, b"written after its removal")
        path = _file(root.binding, key)
        with _aged():
            for _ in range(2):
                removed, _ = _run(root.db, root.binding, remove=True)
                assert removed.removed == 1 and _digest(root.db, key) == ("DELETED", 1) and not path.exists()
                assert _orphan(root.binding, b"written after its removal") == key
            with root.db.write_connection() as conn:
                _quarantine(conn, root.binding, key)
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.leftovers, totals.registered, totals.removed) == (0, 1, 0)
        assert path.exists()

    def test_file_that_a_writer_acquired_and_never_sealed_is_no_leftover(self, root: _Root) -> None:
        """Its digest can look like one that was given back. The acquisition is what tells them apart."""
        pending = root.claim()
        path = _file(root.binding, KEY)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(DATA)
        _drop_triggers(root.db, digests)
        with root.db.write_connection() as conn:
            assert conn.scalar(select(func.count()).select_from(acquisitions).where(acquisitions.c.attempt_id == pending.attempt_id)) == 1
            conn.execute(update(digests).values(protection_hint=0))
        with _aged():
            totals, _ = _run(root.db, root.binding, remove=False)
        assert (totals.leftovers, totals.registered) == (0, 1)

    def test_run_that_stores_the_content_of_an_interrupted_removal_keeps_the_file(self, root: _Root, tmp_path: Path) -> None:
        key = _orphan(root.binding, b"wanted again")

        def interrupted(*args: Any, **kwargs: Any) -> Any:
            raise PayloadDeadlineError("injected")

        with _aged(), patch.object(effects.PayloadIssuer, "issue", interrupted):
            _run(root.db, root.binding, remove=True)
        assert _digest(root.db, key) == ("ACTIVE", 1)
        writer, token = _leader(root.db, tmp_path, run_id="wants-it")
        assert writer.store(b"wanted again") == key
        _publish(writer, token, key)
        assert _digest(root.db, key) == ("ACTIVE", 1)
        with _aged():
            totals, _ = _run(root.db, root.binding, remove=True)
        assert (totals.removed, totals.leftovers) == (0, 0) and writer.retrieve(key) == b"wanted again"

    def test_removal_that_stops_while_counting_does_not_call_itself_a_report(self, root: _Root) -> None:
        _orphan(root.binding, b"left")
        stop = Event()
        stop.set()
        with _aged():
            counted, _ = _run(root.db, root.binding, remove=False, stop=stop)
        assert not counted.complete and not counted.removing
        lines, warning = leftover_summary(root.binding.root_id, counted, delete=True)
        assert not any("Report only" in line for line in lines) and "Nothing was removed: the count of the folder did not finish." in lines
        assert warning is not None and "Counts are partial" in warning
        assert any("Report only" in line for line in leftover_summary(root.binding.root_id, counted)[0])

    def test_inputs_are_checked_before_the_folder_is_listed(self, root: _Root) -> None:
        with patch.object(effects, "nominate") as listing:
            with pytest.raises(PayloadLedgerError, match="at least one hour"):
                leftovers.LeftoverSweep(root.db, root.binding, min_age_seconds=HOUR - 1, policy=_policy())
            with pytest.raises(PayloadLedgerError, match="report has no actor"):
                leftovers.LeftoverSweep(root.db, root.binding, min_age_seconds=HOUR, policy=_policy(), actor_id="operator")
            with pytest.raises(PayloadLedgerError, match="external activation"):
                leftovers.LeftoverSweep(
                    root.db,
                    root.binding,
                    min_age_seconds=HOUR,
                    policy=_policy(),
                    actor_id="operator",
                    qualification=replace(_approval(root.db, root.binding), activation_id=""),
                )
        listing.assert_not_called()


class TestSQLiteLeftovers(LeftoverCases):
    """Exercise the SQLite authority on local storage."""
