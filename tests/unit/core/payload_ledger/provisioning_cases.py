"""Shared SQLite and PostgreSQL cases for payload root provisioning and the binding recheck.

These tests call the provisioning API directly. Startup is tested separately.

Expected texts, file names and the identity record format are written out here
rather than imported, so a changed constant in the package cannot move the
oracle with it.
"""

from __future__ import annotations

import copy
import dataclasses
import errno
import fcntl
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from sqlalchemy import Select, event, literal, select
from sqlalchemy.engine import Connection, Result
from sqlalchemy.sql import Executable

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadProvisioningState
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_store_identity_table as stores
from elspeth.core.payload_ledger import provisioning
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import (
    PayloadIdentityCorruptError,
    PayloadProvisioningError,
    PayloadRootPopulatedError,
    PayloadRootSymlinkRefused,
    PayloadRootUnreadableError,
    provision_payload_root,
)
from tests.unit.core.landscape.payload_ledger_cases import _duplicate

RECORD = ".elspeth-payload-identity"
LOCK = ".elspeth-payload.lock"
NAMESPACE = "parent"
STORE_ID = "0123456789abcdef" * 2
ROOT_ID = "fedcba9876543210" * 2
OTHER_ID = "a" * 32
DIGEST = hashlib.sha256(b"payload bytes").hexdigest()

POPULATED = (
    "This payload directory already contains data and has no matching store identity. "
    "Move the old payload store aside, then provision a new store."
)
RECORD_MISSING = (
    "This Landscape is bound to a payload store whose identity record is not in this payload directory. "
    "Point the payload directory at the store this Landscape was provisioned with; "
    "a Landscape is never rebound to another payload store."
)
IDENTITY_CONFLICT = (
    "This payload directory holds the identity of a different payload store or Landscape. "
    "Use the payload store this Landscape was provisioned with, or the Landscape this payload store belongs to."
)
RECORD_OTHER_LANDSCAPE = (
    "This payload directory belongs to another Landscape. "
    "Use its matching Landscape, or choose an empty payload directory to provision a new store. "
    "Each audit database needs its own payload directory; in a pipeline settings file, payload_store.base_path sets it."
)
SYMLINK_ROOT = "The payload root must not be a symbolic link."

Rows = tuple[list[tuple[object, ...]], list[tuple[object, ...]]]


def record_bytes(store_id: str = STORE_ID, root_id: str = ROOT_ID, namespace: str = NAMESPACE) -> bytes:
    return f"elspeth-payload-store-identity 1\nstore_id {store_id}\nnamespace {namespace}\nroot_id {root_id}\n".encode()


def lock_bytes(store_id: str = STORE_ID, root_id: str = ROOT_ID) -> bytes:
    return f"elspeth-payload-store-lock 1\nstore_id {store_id}\nnamespace parent\nroot_id {root_id}\n".encode()


def temp_name(root_id: str = ROOT_ID) -> str:
    return f".elspeth-payload-identity.{root_id}.provisioning"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def listing(root: Path) -> dict[str, str]:
    """Every entry under ``root``: a file's sha256, ``dir``, or a link's target. A missing root is empty."""
    found: dict[str, str] = {}
    if not os.path.lexists(root):
        return found
    pending = [root]
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            name = entry.relative_to(root).as_posix()
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                found[name] = f"link:{os.readlink(entry)}"
            elif stat.S_ISDIR(mode):
                found[name] = "dir"
                pending.append(entry)
            elif stat.S_ISFIFO(mode):
                found[name] = "fifo"
            else:
                found[name] = sha(entry.read_bytes())
    return found


def ledger_rows(db: LandscapeDB) -> Rows:
    with db.connection() as conn:
        store_rows = [tuple(row) for row in conn.execute(select(stores).order_by(stores.c.singleton_id))]
        namespace_rows = [tuple(row) for row in conn.execute(select(namespaces).order_by(namespaces.c.namespace))]
    return store_rows, namespace_rows


def plant_registration(db: LandscapeDB, state: PayloadProvisioningState, *, store_id: str = STORE_ID, root_id: str = ROOT_ID) -> None:
    """Insert the parent namespace row directly, as an interrupted or finished provisioning leaves it."""
    with db.write_connection() as conn:
        conn.execute(stores.insert().values(singleton_id=1, store_id=store_id))
        conn.execute(
            namespaces.insert().values(
                namespace=NAMESPACE,
                store_id=store_id,
                root_id=root_id,
                state=PayloadProvisioningState.PENDING,
                schema_epoch=SQLITE_SCHEMA_EPOCH,
            )
        )
        if state is PayloadProvisioningState.READY:
            conn.execute(namespaces.update().values(state=PayloadProvisioningState.READY))


def registered(store_id: str, root_id: str, state: str) -> Rows:
    return [(1, store_id)], [(NAMESPACE, store_id, root_id, state, SQLITE_SCHEMA_EPOCH)]


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def plant_canonical(root: Path) -> None:
    write(root / DIGEST[:2] / DIGEST, b"payload bytes")


def plant_hidden(root: Path) -> None:
    write(root / ".hidden", b"hidden")


def plant_empty_dir(root: Path) -> None:
    (root / "empty").mkdir(parents=True)


def plant_temp_and_canonical(root: Path) -> None:
    write(root / temp_name(), record_bytes())
    plant_canonical(root)


def assert_refused(db: LandscapeDB, root: Path, error_type: type[PayloadLedgerError], message: str | None) -> PayloadLedgerError:
    """Require the exact refusal, and no change to ledger rows or to any entry under ``root``."""
    rows = ledger_rows(db)
    files = listing(root)
    root_exists = os.path.lexists(root)
    with pytest.raises(PayloadLedgerError) as error:
        provision_payload_root(db, root)
    assert type(error.value) is error_type
    if message is not None:
        assert str(error.value) == message
    assert ledger_rows(db) == rows
    assert os.path.lexists(root) is root_exists
    assert listing(root) == files
    return error.value


def assert_ready(db: LandscapeDB, root: Path, binding: PayloadBinding) -> None:
    """Require one READY registration and exactly its immutable identity and lock."""
    assert binding.namespace == NAMESPACE
    assert binding.root == root.resolve()
    assert ledger_rows(db) == registered(binding.store_id, binding.root_id, "READY")
    assert listing(root) == {
        RECORD: sha(record_bytes(binding.store_id, binding.root_id)),
        LOCK: sha(lock_bytes(binding.store_id, binding.root_id)),
    }
    assert (root / LOCK).stat().st_nlink == 1
    assert (root / RECORD).stat().st_nlink == 1


def assert_ancestor_sync_refusal(db: LandscapeDB, root: Path, monkeypatch: pytest.MonkeyPatch, operation: Literal["open", "fsync"]) -> None:
    """Inject a failure above the immediate parent of an existing PENDING root."""
    ancestor = root.parent.parent
    ancestor_stat = ancestor.stat()
    root_stat = root.stat()
    entries = listing(root)
    if operation == "open":
        failure = OSError(errno.EACCES, "injected ancestor open failure")
        errno_name = "EACCES"
    else:
        failure = OSError(errno.EIO, "injected ancestor fsync failure")
        errno_name = "EIO"
    open_fd = os.open
    fsync = os.fsync
    temp_opens: list[str] = []

    def record_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if operation == "open" and path == ancestor:
            raise failure
        if path == temp_name() and flags & os.O_CREAT:
            temp_opens.append(path)
        return open_fd(path, flags, mode, dir_fd=dir_fd)

    def record_fsync(fd: int) -> None:
        if operation == "fsync" and os.path.samestat(os.fstat(fd), ancestor_stat):
            raise failure
        fsync(fd)

    monkeypatch.setattr(os, "open", record_open)
    monkeypatch.setattr(os, "fsync", record_fsync)
    refusal: PayloadLedgerError | None = None
    try:
        provision_payload_root(db, root)
    except PayloadLedgerError as exc:
        refusal = exc
    assert ledger_rows(db) == registered(STORE_ID, ROOT_ID, "PENDING")
    assert os.path.samestat(root.stat(), root_stat)
    assert listing(root) == entries
    assert temp_opens == []
    assert type(refusal) is PayloadProvisioningError
    assert str(refusal) == f"cannot {operation} payload directory {ancestor}: {errno_name}"
    assert refusal.__cause__ is failure


def replace_registration_result(conn: Connection, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """Supply a reader fixture while keeping the actual store and its schema intact."""
    execute = conn.execute

    def read_fixture(statement: Executable) -> Result[Any]:
        if not isinstance(statement, Select):
            return execute(statement)
        froms = statement.get_final_froms()
        if froms not in ([stores], [namespaces]):
            return execute(statement)
        actual = execute(statement).one_or_none()
        if actual is None:
            return execute(statement)
        row = dict(actual._mapping)
        match fault, froms == [stores]:
            case "store-mismatch", True:
                row["store_id"] = OTHER_ID
            case "malformed-store", True:
                row["store_id"] = STORE_ID.upper()
            case "namespace-store-mismatch", False:
                row["store_id"] = OTHER_ID
            case "wrong-singleton-key", True:
                row["singleton_id"] = 2
            case (("null-store" | "null-store-only"), True):
                row["store_id"] = None
            case "wrong-epoch", False:
                row["schema_epoch"] = SQLITE_SCHEMA_EPOCH + 1
            case "unknown-state", False:
                row["state"] = "unknown"
            case "null-state", False:
                row["state"] = None
        replacement = select(*(literal(value).label(key) for key, value in row.items()))
        if (fault, froms == [stores]) in {("multiple-stores", True), ("multiple-namespaces", False)}:
            return execute(replacement.union_all(replacement))
        return execute(replacement)

    monkeypatch.setattr(conn, "execute", read_fixture)


class ProvisioningCases:
    """Provisioning, populated-root refusal, binding and interrupted provisioning at the API."""

    @pytest.fixture(autouse=True)
    def _roots_the_cases_make_are_owner_writable_only(self) -> Iterator[None]:
        """The cases plant roots with a plain mkdir; a group-writable one is refused before the state under test."""
        previous = os.umask(0o022)
        yield
        os.umask(previous)

    @pytest.mark.parametrize("invalid", ["db", "root", "telemetry_emit"])
    def test_invalid_provisioning_argument(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
    ) -> None:
        """Prove API refusal before registration or root inspection, without exercising startup."""
        root = tmp_path / "payloads"
        db = cast(LandscapeDB, object()) if invalid == "db" else ledger_db
        path = cast(Path, str(root)) if invalid == "root" else root
        emit = cast(Callable[[PayloadRootSymlinkRefused], None], False) if invalid == "telemetry_emit" else None

        def unexpected_read(*args: object, **kwargs: object) -> None:
            raise AssertionError("Invalid provisioning input reached registration or root inspection")

        with monkeypatch.context() as fixture:
            fixture.setattr(provisioning, "_read_registration", unexpected_read)
            fixture.setattr(provisioning, "_root_state", unexpected_read)
            with pytest.raises(PayloadProvisioningError) as error:
                provision_payload_root(db, path, telemetry_emit=emit)
        assert type(error.value) is PayloadProvisioningError
        assert not os.path.lexists(root)
        assert ledger_rows(ledger_db) == ([], [])

    @pytest.mark.parametrize(
        "plant",
        [
            pytest.param(plant_canonical, id="canonical-file"),
            pytest.param(plant_hidden, id="hidden-file-only"),
            pytest.param(plant_empty_dir, id="empty-dir-only"),
            pytest.param(plant_temp_and_canonical, id="temp-and-canonical"),
        ],
    )
    def test_provisioning_api_refuses_populated_payload_root(
        self, ledger_db: LandscapeDB, tmp_path: Path, plant: Callable[[Path], None]
    ) -> None:
        """RED (existence-level on base). A populated root with no identity is refused, untouched."""
        root = tmp_path / "payloads"
        root.mkdir()
        plant(root)
        assert ledger_rows(ledger_db) == ([], [])
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    def test_empty_root_provisions_ready(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """POSITIVE CONTROL. An empty root provisions to READY and holds only its identity record."""
        root = tmp_path / "payloads"
        root.mkdir()
        assert_ready(ledger_db, root, provision_payload_root(ledger_db, root))

    def test_missing_root_provisions_ready(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """POSITIVE CONTROL. A missing root, parents included, is new and provisions to READY."""
        root = tmp_path / "state" / "payloads"
        binding = provision_payload_root(ledger_db, root)
        assert_ready(ledger_db, root, binding)
        assert stat.S_IMODE(os.stat(root).st_mode) == 0o700

    @pytest.mark.parametrize("operation", ["expanduser", "resolve"])
    def test_root_path_failure_is_chained_before_provisioning(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        root = tmp_path / "payloads"
        failure = RuntimeError("injected path failure")
        original = Path.expanduser if operation == "expanduser" else Path.resolve

        def fail_for_root(path: Path) -> Path:
            if path == root:
                raise failure
            return original(path)

        with monkeypatch.context() as fixture:
            fixture.setattr(Path, operation, fail_for_root)
            with pytest.raises((PayloadLedgerError, RuntimeError)) as error:
                provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadProvisioningError
        assert error.value.__cause__ is failure
        assert ledger_rows(ledger_db) == ([], [])
        assert not os.path.lexists(root)

    def test_malformed_pending_root_id_is_refused_before_publication(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING, root_id="z" * 32)
        root = tmp_path / "payloads"
        root.mkdir()
        assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)

    def test_changed_store_before_pending_insert_is_refused(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the deciding read sees another valid singleton, with no namespace yet."""
        with ledger_db.write_connection() as conn:
            conn.execute(stores.insert().values(singleton_id=1, store_id=STORE_ID))
        write_connection = ledger_db.write_connection

        @contextmanager
        def changed_store() -> Iterator[Connection]:
            with write_connection() as conn, monkeypatch.context() as fixture:
                replace_registration_result(conn, fixture, "store-mismatch")
                yield conn

        monkeypatch.setattr(ledger_db, "write_connection", changed_store)
        assert_refused(ledger_db, tmp_path / "payloads", PayloadProvisioningError, None)

    def test_matching_identity_returns_same_binding_and_creates_nothing(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A READY root with its own record binds again, changing nothing."""
        root = tmp_path / "payloads"
        first = provision_payload_root(ledger_db, root)
        plant_canonical(root)
        rows = ledger_rows(ledger_db)
        files = listing(root)
        assert provision_payload_root(ledger_db, root) == first
        assert ledger_rows(ledger_db) == rows
        assert listing(root) == files

    @pytest.mark.parametrize("phase", ["before-identity-link", "before-lock-link"])
    def test_competing_provisioner_cannot_unlink_an_active_temp(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        """Pause the active writer between fsync and link, then try to resume its PENDING state."""
        root = tmp_path / "payloads"
        link = os.link
        paused, resume = Event(), Event()
        target = RECORD if phase == "before-identity-link" else LOCK

        def pause_first_link(src: str, dst: str, **kwargs: Any) -> None:
            if dst == target and not paused.is_set():
                paused.set()
                assert resume.wait(90)
            link(src, dst, **kwargs)

        monkeypatch.setattr(os, "link", pause_first_link)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(provision_payload_root, ledger_db, root)
            try:
                assert paused.wait(60)
                entries = listing(root)
                rows = ledger_rows(ledger_db)
                [(_, _, root_id, state, _)] = rows[1]
                assert state == "PENDING" and isinstance(root_id, str)
                temp = root / temp_name(root_id)
                inode = temp.stat()
                with pytest.raises(PayloadProvisioningError):
                    provision_payload_root(ledger_db, root)
                assert listing(root) == entries
                assert os.path.samestat(inode, temp.stat())
                assert ledger_rows(ledger_db) == rows
            finally:
                resume.set()
            winner = first.result()
        assert_ready(ledger_db, root, winner)
        assert provision_payload_root(ledger_db, root) == winner

    @pytest.mark.parametrize("stage", ["identity", "lock"])
    def test_late_temp_creation_does_not_leave_a_temp_in_a_ready_root(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        """A contender resumes only after its peer has fully published and committed READY."""
        root = tmp_path / "payloads"
        root.mkdir()
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        if stage == "lock":
            write(root / RECORD, record_bytes())
        open_fd = os.open
        paused, resume = Event(), Event()

        def pause_creator(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == temp_name() and flags & os.O_CREAT and not paused.is_set():
                paused.set()
                assert resume.wait(90)
            return open_fd(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", pause_creator)
        with ThreadPoolExecutor(max_workers=1) as pool:
            contender = pool.submit(provision_payload_root, ledger_db, root)
            try:
                assert paused.wait(60)
                winner = provision_payload_root(ledger_db, root)
                assert_ready(ledger_db, root, winner)
                original = (root / LOCK).stat()
            finally:
                resume.set()
            with pytest.raises(PayloadProvisioningError):
                contender.result()
        assert_ready(ledger_db, root, winner)
        assert os.path.samestat(original, (root / LOCK).stat())
        assert provision_payload_root(ledger_db, root) == winner

    @pytest.mark.parametrize("pending", [False, True])
    def test_unbound_lock_is_a_populated_root_without_any_lock_open(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: bool
    ) -> None:
        if pending:
            plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / LOCK, lock_bytes())
        open_fd = os.open

        def forbid_lock(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            assert path not in (LOCK, root / LOCK)
            return open_fd(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", forbid_lock)
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    @pytest.mark.parametrize("state", [PayloadProvisioningState.PENDING, PayloadProvisioningState.READY])
    @pytest.mark.parametrize(
        "fault", ["wrong-store", "wrong-root", "identity", "trailing", "empty", "symlink", "hardlink", "fifo", "directory"]
    )
    def test_lock_requires_exact_binding_and_inode(
        self, ledger_db: LandscapeDB, tmp_path: Path, state: PayloadProvisioningState, fault: str
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, state)
        write(root / RECORD, record_bytes())
        lock = root / LOCK
        outside = tmp_path / "outside"
        outside.write_bytes(lock_bytes())
        if fault == "symlink":
            lock.symlink_to(outside)
        elif fault == "hardlink":
            lock.hardlink_to(outside)
        elif fault == "fifo":
            os.mkfifo(lock)
        elif fault == "directory":
            lock.mkdir()
        else:
            lock.write_bytes(
                {
                    "wrong-store": lock_bytes(store_id=OTHER_ID),
                    "wrong-root": lock_bytes(root_id=OTHER_ID),
                    "identity": record_bytes(),
                    "trailing": lock_bytes() + b"x",
                    "empty": b"",
                }[fault]
            )
        before = lock.lstat()
        assert_refused(ledger_db, root, PayloadBindingError, None)
        assert os.path.samestat(before, lock.lstat())
        assert outside.read_bytes() == lock_bytes()

    def test_ready_without_lock_is_refused_without_recreation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.READY)
        write(root / RECORD, record_bytes())
        assert_refused(ledger_db, root, PayloadBindingError, None)

    @pytest.mark.parametrize("phase", ["create", "recover"])
    def test_temp_inode_rechecked_after_exclusion(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        temp = root / temp_name()
        if phase == "recover":
            write(temp, b"torn")
        flock = fcntl.flock
        displaced: list[os.stat_result] = []

        def swap_before_exclusion(fd: int, operation: int) -> None:
            assert operation == fcntl.LOCK_EX | fcntl.LOCK_NB
            displaced.append(os.fstat(fd))
            assert os.path.samestat(temp.stat(), displaced[0])
            temp.unlink()
            temp.write_bytes(b"other temp")
            flock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", swap_before_exclusion)
        with pytest.raises(PayloadProvisioningError):
            provision_payload_root(ledger_db, root)
        assert len(displaced) == 1
        assert not os.path.samestat(temp.stat(), displaced[0])
        assert listing(root) == {temp_name(): sha(b"other temp")}
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")

    @pytest.mark.parametrize("interrupted", [False, True])
    def test_unsupported_temp_exclusion_permits_only_exclusive_creation(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)

        def unsupported(fd: int, operation: int) -> None:
            raise OSError(errno.ENOTSUP, "unsupported")

        monkeypatch.setattr(fcntl, "flock", unsupported)
        if interrupted:
            write(root / temp_name(), b"unfinished")
            assert_refused(ledger_db, root, PayloadProvisioningError, None)
        else:
            assert_ready(ledger_db, root, provision_payload_root(ledger_db, root))

    @pytest.mark.parametrize("phase", ["file", "linked", "unlinked"])
    def test_interrupted_lock_publication_restarts_before_ready(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        write(root / RECORD, record_bytes())
        lock, temp = root / LOCK, root / temp_name()
        fsync = os.fsync
        failure = OSError(errno.EIO, "injected lock sync failure")

        def fail_sync(fd: int) -> None:
            target = os.fstat(fd)
            if phase == "file" and temp.exists() and os.path.samestat(target, temp.stat()):
                raise failure
            if phase != "file" and os.path.samestat(target, root.stat()) and lock.exists() and temp.exists() is (phase == "linked"):
                raise failure
            fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_sync)
            with pytest.raises(PayloadProvisioningError) as refused:
                provision_payload_root(ledger_db, root)
            assert refused.value.__cause__ is failure
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert lock.exists() is (phase != "file")
        assert temp.exists() is (phase != "unlinked")
        if phase == "linked":
            assert temp.samefile(lock)
        original = lock.stat() if lock.exists() else None
        binding = provision_payload_root(ledger_db, root)
        assert_ready(ledger_db, root, binding)
        if original is not None:
            assert os.path.samestat(original, lock.stat())

    def test_lock_publication_never_overwrites_a_racing_name(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        link = os.link
        planted = b"competing lock"

        def race_link(src: str, dst: str, **kwargs: Any) -> None:
            if dst == LOCK:
                assert (root / RECORD).read_bytes() == record_bytes()
                assert (root / src).read_bytes() == lock_bytes()
                write(root / LOCK, planted)
            link(src, dst, **kwargs)

        monkeypatch.setattr(os, "link", race_link)
        with pytest.raises(PayloadProvisioningError) as error:
            provision_payload_root(ledger_db, root)
        assert isinstance(error.value.__cause__, FileExistsError)
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {RECORD: sha(record_bytes()), LOCK: sha(planted), temp_name(): sha(lock_bytes())}
        assert_refused(ledger_db, root, PayloadProvisioningError, None)

    def test_bound_identity_is_rechecked_after_lock_publication(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        link = os.link

        def change_identity_on_lock_link(src: str, dst: str, **kwargs: Any) -> None:
            link(src, dst, **kwargs)
            if dst == LOCK:
                (root / RECORD).write_bytes(record_bytes(root_id=OTHER_ID))

        monkeypatch.setattr(os, "link", change_identity_on_lock_link)
        with pytest.raises(PayloadBindingError):
            provision_payload_root(ledger_db, root)
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {RECORD: sha(record_bytes(root_id=OTHER_ID)), LOCK: sha(lock_bytes())}

    def test_sole_temp_still_requires_an_empty_root_at_cleanup(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        write(root / temp_name(), b"incomplete")
        sync = provisioning._sync_ancestors

        def sync_then_plant(path: Path) -> None:
            sync(path)
            plant_hidden(path)

        monkeypatch.setattr(provisioning, "_sync_ancestors", sync_then_plant)
        with pytest.raises(PayloadRootPopulatedError):
            provision_payload_root(ledger_db, root)
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {temp_name(): sha(b"incomplete"), ".hidden": sha(b"hidden")}

    def test_solo_temp_cannot_link_outside_root(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payloads"
        root.mkdir()
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        outside = tmp_path / "outside"
        outside.write_bytes(b"incomplete")
        (root / temp_name()).hardlink_to(outside)
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)
        assert outside.stat().st_nlink == 2

    @pytest.mark.parametrize("extra", ["none", "temp-link", "foreign-temp", "temp-link-and-other"])
    def test_pending_complete_lock_retains_exact_inode_on_restart(self, ledger_db: LandscapeDB, tmp_path: Path, extra: str) -> None:
        root = tmp_path / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        write(root / RECORD, record_bytes())
        lock = root / LOCK
        write(lock, lock_bytes())
        if extra == "foreign-temp":
            write(root / temp_name(), lock_bytes())
        if extra in ("temp-link", "temp-link-and-other"):
            (root / temp_name()).hardlink_to(lock)
        if extra == "temp-link-and-other":
            plant_hidden(root)
        original = lock.stat()
        if extra in ("foreign-temp", "temp-link-and-other"):
            assert_refused(ledger_db, root, PayloadProvisioningError, None)
        else:
            first = provision_payload_root(ledger_db, root)
            assert_ready(ledger_db, root, first)
            assert provision_payload_root(ledger_db, root) == first
        assert os.path.samestat(original, lock.stat())

    @pytest.mark.parametrize("stage", ["identity", "identity-temp", "lock", "lock-temp"])
    @pytest.mark.parametrize("operation", ["open", "fsync"])
    def test_recorded_pending_rechecks_ancestors_before_recovery(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: Literal["open", "fsync"], stage: str
    ) -> None:
        root = tmp_path.resolve() / "first" / "second" / "payloads"
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        write(root / RECORD, record_bytes())
        if stage.startswith("lock"):
            write(root / LOCK, lock_bytes())
        if stage.endswith("-temp"):
            (root / temp_name()).hardlink_to(root / (LOCK if stage.startswith("lock") else RECORD))
        assert_ancestor_sync_refusal(ledger_db, root, monkeypatch, operation)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(record_bytes(store_id=OTHER_ID), id="record-names-another-store"),
            pytest.param(record_bytes(root_id=OTHER_ID), id="record-names-another-root"),
            pytest.param(record_bytes(namespace="second"), id="record-names-another-namespace"),
        ],
    )
    def test_record_naming_another_identity_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path, record: bytes) -> None:
        """A record that disagrees with this Landscape's registration is refused."""
        plant_registration(ledger_db, PayloadProvisioningState.READY)
        root = tmp_path / "payloads"
        write(root / RECORD, record)
        assert_refused(ledger_db, root, PayloadBindingError, IDENTITY_CONFLICT)

    def test_record_from_another_landscape_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """One physical root already carrying another Landscape's identity cannot be registered here."""
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        assert_refused(ledger_db, root, PayloadBindingError, RECORD_OTHER_LANDSCAPE)

    @pytest.mark.parametrize(
        "plant",
        [
            pytest.param(None, id="root-missing"),
            pytest.param(lambda root: root.mkdir(), id="root-empty"),
            pytest.param(plant_canonical, id="root-with-data"),
            pytest.param(lambda root: write(root / temp_name(), record_bytes()), id="exact-temp-only"),
        ],
    )
    def test_ready_row_without_its_record_is_refused(
        self, ledger_db: LandscapeDB, tmp_path: Path, plant: Callable[[Path], None] | None
    ) -> None:
        """RED (existence-level on base). A READY registration whose record is absent from the root is refused."""
        plant_registration(ledger_db, PayloadProvisioningState.READY)
        root = tmp_path / "payloads"
        if plant is not None:
            plant(root)
        assert_refused(ledger_db, root, PayloadBindingError, RECORD_MISSING)
        assert os.path.lexists(root) is (plant is not None)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(record_bytes()[:-9], id="torn"),
            pytest.param(b"", id="empty"),
            pytest.param(record_bytes() + b"origin restore\n", id="unexpected-field"),
            pytest.param(record_bytes().replace(b"identity 1", b"identity 2"), id="unknown-version"),
        ],
    )
    def test_unparseable_identity_record_is_corrupt_not_populated(self, ledger_db: LandscapeDB, tmp_path: Path, record: bytes) -> None:
        """RED (existence-level on base). A final record that does not parse is corrupt identity, not a populated root."""
        root = tmp_path / "payloads"
        write(root / RECORD, record)
        assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)

    def test_identity_record_symlink_is_corrupt(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A final record that is a symlink is corrupt identity, never followed."""
        write(tmp_path / "elsewhere", record_bytes())
        root = tmp_path / "payloads"
        root.mkdir()
        (root / RECORD).symlink_to(tmp_path / "elsewhere")
        assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)

    def test_final_identity_fifo_is_refused_without_blocking(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        root.mkdir()
        record = root / RECORD
        os.mkfifo(record)
        open_fd = os.open

        def guarded_open(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == record:
                assert flags & os.O_NONBLOCK
            return open_fd(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", guarded_open)
        assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)
        assert listing(root) == {RECORD: "fifo"}

    @pytest.mark.parametrize("extra", [b"", b"trailing bytes", b"x" * 4096], ids=["valid", "trailing", "oversized"])
    def test_final_identity_reads_short_chunks_until_eof_or_size_limit(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: bytes
    ) -> None:
        root = tmp_path / "payloads"
        record = root / RECORD
        write(record, record_bytes() + extra)
        write(root / LOCK, lock_bytes())
        plant_registration(ledger_db, PayloadProvisioningState.READY)
        target = record.stat()
        read = os.read
        reads: list[bytes] = []

        def short_read(fd: int, count: int) -> bytes:
            if not os.path.samestat(os.fstat(fd), target):
                return read(fd, count)
            chunk = read(fd, min(count, len(record_bytes()) if extra else 7))
            reads.append(chunk)
            return chunk

        monkeypatch.setattr(os, "read", short_read)
        if extra:
            assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)
            if len(extra) > 512:
                assert sum(map(len, reads)) == 513
        else:
            binding = provision_payload_root(ledger_db, root)
            assert len(reads) > 2 and reads[-1] == b"" and b"".join(reads) == record_bytes()
            assert_ready(ledger_db, root, binding)

    @pytest.mark.parametrize("nonregular", [False, True], ids=["close-only", "primary-refusal"])
    def test_final_identity_close_failure_keeps_typed_refusal(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nonregular: bool
    ) -> None:
        root = tmp_path / "payloads"
        record = root / RECORD
        if nonregular:
            record.mkdir(parents=True)
        else:
            write(record, record_bytes())
        plant_registration(ledger_db, PayloadProvisioningState.READY)
        target = record.stat()
        close = os.close

        def failing_close(fd: int) -> None:
            is_record = os.path.samestat(os.fstat(fd), target)
            close(fd)
            if is_record:
                raise OSError("injected close failure")

        monkeypatch.setattr(os, "close", failing_close)
        error_type = PayloadIdentityCorruptError if nonregular else PayloadRootUnreadableError
        refusal = assert_refused(ledger_db, root, error_type, None)
        if nonregular:
            assert "Closing the payload descriptor also failed: injected close failure" in vars(refusal).get("__notes__", ())

    @pytest.mark.parametrize("phase", ["ancestor", "new-temp", "publication", "temp-recovery"])
    def test_provisioning_close_failure_keeps_pending_registration(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        root = tmp_path / "payloads"
        root.mkdir()
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        if phase == "temp-recovery":
            write(root / RECORD, record_bytes())
            write(root / temp_name(), record_bytes())
        close, fsync = os.close, os.fsync
        new_temp: int | None = None

        def remember_temp(fd: int) -> None:
            nonlocal new_temp
            temp = root / temp_name()
            if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
                new_temp = fd
            fsync(fd)

        def failing_close(fd: int) -> None:
            if phase == "new-temp":
                # The exclusive creator keeps the descriptor until the
                # no-replace link and temp removal have both completed.
                matched = fd == new_temp
            else:
                target = tmp_path if phase == "ancestor" else root
                matched = os.path.samestat(os.fstat(fd), target.stat())
            close(fd)
            if matched:
                raise OSError("injected provisioning close failure")

        monkeypatch.setattr(os, "fsync", remember_temp)
        monkeypatch.setattr(os, "close", failing_close)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadProvisioningError
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        expected_files = {
            "ancestor": {},
            "new-temp": {RECORD: sha(record_bytes())},
            "publication": {RECORD: sha(record_bytes())},
            "temp-recovery": {RECORD: sha(record_bytes())},
        }
        assert listing(root) == expected_files[phase]

    @pytest.mark.parametrize("create_root", [pytest.param(False, id="root-missing"), pytest.param(True, id="root-empty")])
    def test_interrupted_provisioning_publishes_pending_identity(self, ledger_db: LandscapeDB, tmp_path: Path, create_root: bool) -> None:
        """RED (existence-level on base). A PENDING row whose root is missing or empty publishes that exact identity."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        if create_root:
            root.mkdir()
        binding = provision_payload_root(ledger_db, root)
        assert (binding.store_id, binding.root_id) == (STORE_ID, ROOT_ID)
        assert_ready(ledger_db, root, binding)

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param(record_bytes(), id="complete"),
            pytest.param(record_bytes()[:-9], id="torn"),
            pytest.param(b"", id="empty"),
            pytest.param(b"invalid record\n", id="unparseable"),
            pytest.param(record_bytes(store_id=OTHER_ID), id="content-names-another-store"),
        ],
    )
    def test_interrupted_provisioning_temp_only_resumes(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: bytes
    ) -> None:
        """The exact temp is discarded and the final record is written from the committed PENDING identity."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), contents)
        open_fd = os.open
        created: list[str] = []

        def record_create(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == temp_name() and flags & os.O_CREAT:
                assert flags & os.O_EXCL
                assert listing(root) == ({} if not created else {RECORD: sha(record_bytes())})
                created.append(path)
            return open_fd(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", record_create)
        binding = provision_payload_root(ledger_db, root)
        assert created == [temp_name(), temp_name()]
        assert (binding.store_id, binding.root_id) == (STORE_ID, ROOT_ID)
        assert_ready(ledger_db, root, binding)

    def test_temp_recovery_syncs_cleanup_and_complete_publication_in_order(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Observe the names at each successful sync, including the empty root before republication."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        temp = root / temp_name()
        write(temp, record_bytes()[:-9])
        write_fd, fsync, link = os.write, os.fsync, os.link
        events: list[tuple[str, ...]] = []
        writes: list[int] = []

        def short_write(fd: int, data: bytes) -> int:
            if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
                count = write_fd(fd, data[:7])
                writes.append(count)
                return count
            return write_fd(fd, data)

        def record_sync(fd: int) -> None:
            fsync(fd)
            target = os.fstat(fd)
            if os.path.samestat(target, root.stat()):
                events.append(("root sync", *sorted(entry.name for entry in root.iterdir())))
            elif temp.exists() and os.path.samestat(target, temp.stat()):
                assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
                assert len(writes) > 1
                if (root / RECORD).exists():
                    assert not (root / LOCK).exists()
                    assert temp.read_bytes() == lock_bytes()
                    events.append(("lock sync",))
                else:
                    assert temp.read_bytes() == record_bytes()
                    events.append(("temp sync",))

        def record_link(src: str, dst: str, **kwargs: Any) -> None:
            link(src, dst, **kwargs)
            events.append(("link", src, dst))

        monkeypatch.setattr(os, "write", short_write)
        monkeypatch.setattr(os, "fsync", record_sync)
        monkeypatch.setattr(os, "link", record_link)
        binding = provision_payload_root(ledger_db, root)
        assert events == [
            ("root sync",),
            ("temp sync",),
            ("link", temp_name(), RECORD),
            ("root sync", RECORD, temp_name()),
            ("root sync", RECORD),
            ("lock sync",),
            ("link", temp_name(), LOCK),
            ("root sync", RECORD, temp_name(), LOCK),
            ("root sync", RECORD, LOCK),
        ]
        assert_ready(ledger_db, root, binding)

    def test_temp_recovery_refuses_entry_arriving_after_cleanup(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes())
        remove = provisioning._remove_regular_temp

        def remove_then_plant(path: Path, name: str, *, sync_ancestors: bool) -> bool:
            removed = remove(path, name, sync_ancestors=sync_ancestors)
            assert removed
            plant_hidden(path)
            return removed

        monkeypatch.setattr(provisioning, "_remove_regular_temp", remove_then_plant)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadRootPopulatedError
        assert str(error.value) == POPULATED
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {".hidden": sha(b"hidden")}

    def test_temp_exemption_refuses_second_entry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        plant_temp_and_canonical(root)
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    def test_temp_exemption_refuses_hidden_entry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes())
        plant_hidden(root)
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    def test_temp_exemption_refuses_empty_dir_entry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes())
        plant_empty_dir(root)
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param(temp_name()[:-1] + "h", id="suffix-character-changed"),
            pytest.param(temp_name() + "~", id="suffix-added"),
            pytest.param(".elspeth-payload-identity.", id="prefix-only"),
            pytest.param(temp_name("z" * 32), id="nonhex-root-id"),
        ],
    )
    def test_temp_exemption_refuses_near_name(self, ledger_db: LandscapeDB, tmp_path: Path, name: str) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / name, record_bytes())
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    @pytest.mark.parametrize("operation", ["open", "fsync"])
    def test_temp_exemption_ancestor_sync_failure_preserves_temp(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: Literal["open", "fsync"]
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path.resolve() / "first" / "second" / "payloads"
        write(root / temp_name(), record_bytes()[:-9])
        assert_ancestor_sync_refusal(ledger_db, root, monkeypatch, operation)

    def test_temp_exemption_refuses_non_matching_pending_row(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(OTHER_ID), record_bytes())
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    @pytest.mark.parametrize("entry_type", ["directory", "symlink"])
    def test_temp_exemption_refuses_nonregular_exact_name(self, ledger_db: LandscapeDB, tmp_path: Path, entry_type: str) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        entry = root / temp_name()
        if entry_type == "directory":
            entry.mkdir(parents=True)
        else:
            root.mkdir()
            entry.symlink_to(tmp_path / "elsewhere")
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    def test_temp_exemption_rechecks_epoch_before_removing_temp(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes())
        write_connection = ledger_db.write_connection

        @contextmanager
        def fixture_connection() -> Iterator[Connection]:
            with write_connection() as conn, monkeypatch.context() as fixture:
                replace_registration_result(conn, fixture, "wrong-epoch")
                yield conn

        monkeypatch.setattr(ledger_db, "write_connection", fixture_connection)
        assert_refused(ledger_db, root, PayloadIdentityCorruptError, None)

    def test_temp_exemption_refuses_registration_changed_to_ready(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A committed state change after the listing must leave the exact temp untouched."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes()[:-9])
        entries = listing(root)
        first_entries = provisioning._first_entries

        def list_then_admit(path: Path) -> frozenset[str]:
            names = first_entries(path)
            if names == {temp_name()}:
                with ledger_db.write_connection() as conn:
                    conn.execute(namespaces.update().values(state=PayloadProvisioningState.READY))
            return names

        monkeypatch.setattr(provisioning, "_first_entries", list_then_admit)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert listing(root) == entries
        assert type(error.value) is PayloadProvisioningError
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "READY")

    def test_interrupted_provisioning_matching_record_completes_ready(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A complete matching record with a PENDING row is admitted READY."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        assert_ready(ledger_db, root, provision_payload_root(ledger_db, root))

    def test_interrupted_provisioning_matching_record_and_temp_completes_ready(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). Interrupted after the link: the temp is removed and READY admitted."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        write(root / temp_name(), record_bytes())
        assert_ready(ledger_db, root, provision_payload_root(ledger_db, root))

    def test_interrupted_provisioning_matching_record_with_another_temp_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        write(root / temp_name(OTHER_ID), record_bytes())
        assert_refused(ledger_db, root, PayloadProvisioningError, None)

    @pytest.mark.parametrize("entry_type", ["directory", "symlink"])
    def test_interrupted_provisioning_matching_record_with_nonregular_temp_is_refused(
        self, ledger_db: LandscapeDB, tmp_path: Path, entry_type: str
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        entry = root / temp_name()
        if entry_type == "directory":
            entry.mkdir()
        else:
            entry.symlink_to(root / RECORD)
        assert_refused(ledger_db, root, PayloadProvisioningError, "The payload provisioning temp must be a regular file.")

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(record_bytes(store_id=OTHER_ID), id="another-store"),
            pytest.param(record_bytes(root_id=OTHER_ID), id="another-root"),
        ],
    )
    def test_interrupted_provisioning_record_naming_another_identity_is_refused(
        self, ledger_db: LandscapeDB, tmp_path: Path, record: bytes
    ) -> None:
        """RED (existence-level on base). A complete record naming another identity than the PENDING row is refused."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record)
        assert_refused(ledger_db, root, PayloadBindingError, IDENTITY_CONFLICT)

    def test_interrupted_provisioning_matching_record_with_foreign_entry_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A PENDING root holding an entry provisioning never writes is not admitted."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        plant_canonical(root)
        assert_refused(ledger_db, root, PayloadProvisioningError, None)

    @pytest.mark.parametrize("with_temp", [pytest.param(False, id="entry-only"), pytest.param(True, id="entry-and-temp")])
    def test_interrupted_provisioning_foreign_entry_refused_as_populated(
        self, ledger_db: LandscapeDB, tmp_path: Path, with_temp: bool
    ) -> None:
        """RED (existence-level on base). Any other entry with no record, with or without the temp, is refused as populated."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        plant_canonical(root)
        if with_temp:
            write(root / temp_name(), record_bytes())
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)

    def test_temp_without_pending_row_refused_as_populated(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). The provisioning temp with no PENDING row is refused as populated."""
        root = tmp_path / "payloads"
        write(root / temp_name(), record_bytes())
        assert_refused(ledger_db, root, PayloadRootPopulatedError, POPULATED)
        assert ledger_rows(ledger_db) == ([], [])

    def test_parent_symlink_alias_binds_the_same_root(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A second path to the same root binds it; a second namespace cannot.

        Identity is the root's record, never its path, so a path through a
        symlinked parent yields the same binding from this Landscape and creates
        nothing. One physical root under two Landscape databases is the
        conflicting-identity case, covered by
        ``test_record_from_another_landscape_is_refused``.
        """
        real = tmp_path / "real"
        real.mkdir()
        first = provision_payload_root(ledger_db, real / "payloads")
        alias = tmp_path / "alias"
        alias.symlink_to(real, target_is_directory=True)
        rows = ledger_rows(ledger_db)
        files = listing(real / "payloads")
        assert provision_payload_root(ledger_db, alias / "payloads") == first
        assert ledger_rows(ledger_db) == rows
        assert listing(real / "payloads") == files
        second_namespace = namespaces.insert().values(
            namespace="second",
            store_id=first.store_id,
            root_id=first.root_id,
            state=PayloadProvisioningState.PENDING,
            schema_epoch=SQLITE_SCHEMA_EPOCH,
        )
        _duplicate(ledger_db, second_namespace, "payload_namespaces_root_id_key")

    def test_renamed_parent_binds_the_same_identity(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). The same root reached by a different resolved path binds by its record.

        Treat a binding refusal as the absence of a binding so the assertion
        checks the result of provision even when the call refuses.
        """
        (tmp_path / "before").mkdir()
        first = provision_payload_root(ledger_db, tmp_path / "before" / "payloads")
        os.rename(tmp_path / "before", tmp_path / "after")
        root = tmp_path / "after" / "payloads"
        rows = ledger_rows(ledger_db)
        files = listing(root)
        expected = dataclasses.replace(first, root=root.resolve())
        assert expected.root != first.root
        try:
            moved: PayloadBinding | None = provision_payload_root(ledger_db, root)
        except PayloadBindingError:
            moved = None
        assert moved == expected
        assert ledger_rows(ledger_db) == rows
        assert listing(root) == files

    def test_root_path_that_is_a_symlink_is_refused(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A root path whose last component is a symlink is refused."""
        real = tmp_path / "payloads"
        provision_payload_root(ledger_db, real)
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        files = listing(real)
        assert_refused(ledger_db, link, PayloadProvisioningError, SYMLINK_ROOT)
        assert link.is_symlink()
        assert listing(real) == files

    @pytest.mark.parametrize("sink_fails", [False, True])
    def test_symlink_refusal_delivers_path_only_to_operator_telemetry(
        self, ledger_db: LandscapeDB, tmp_path: Path, sink_fails: bool
    ) -> None:
        real = tmp_path / "real"
        plant_hidden(real)
        link = tmp_path / "payloads"
        link.symlink_to(real, target_is_directory=True)
        events: list[PayloadRootSymlinkRefused] = []
        failure = OSError("operator sink unavailable")
        before = ledger_rows(ledger_db), listing(real), os.readlink(link)

        def emit(event: PayloadRootSymlinkRefused) -> None:
            events.append(event)
            if sink_fails:
                raise failure

        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, link, telemetry_emit=emit)
        assert type(error.value) is PayloadProvisioningError
        assert str(error.value) == SYMLINK_ROOT and str(link) not in str(error.value)
        assert error.value.__cause__ is (failure if sink_fails else None)
        [event] = events
        assert type(event) is PayloadRootSymlinkRefused
        assert event.to_dict()["path"] == str(link)
        assert (ledger_rows(ledger_db), listing(real), os.readlink(link)) == before

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes, so an unlistable root cannot be built")
    def test_unlistable_root_refuses(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A root that cannot be listed cannot be shown empty and is refused.

        Mode 0o300 keeps search permission, so the record lookup finds no
        record and the refusal comes from listing the root.
        """
        root = tmp_path / "payloads"
        root.mkdir()
        os.chmod(root, 0o300)
        try:
            with pytest.raises(PayloadLedgerError) as error:
                provision_payload_root(ledger_db, root)
            assert type(error.value) is PayloadRootUnreadableError
            assert ledger_rows(ledger_db) == ([], [])
        finally:
            os.chmod(root, 0o700)
        assert listing(root) == {}

    @pytest.mark.parametrize(
        ("replacement", "error_type"),
        [
            pytest.param(None, PayloadBindingError, id="missing"),
            pytest.param(record_bytes()[:-9], PayloadIdentityCorruptError, id="torn"),
            pytest.param(record_bytes(root_id=OTHER_ID), PayloadBindingError, id="different-root"),
        ],
    )
    def test_publication_requires_matching_readback_before_ready(
        self,
        ledger_db: LandscapeDB,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        replacement: bytes | None,
        error_type: type[PayloadLedgerError],
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        publish = provisioning._publish_identity

        def change_after_publish(path: Path, identity: provisioning._RootIdentity) -> None:
            publish(path, identity)
            final = path / RECORD
            assert final.read_bytes() == record_bytes()
            final.unlink()
            if replacement is not None:
                write(final, replacement)

        monkeypatch.setattr(provisioning, "_publish_identity", change_after_publish)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is error_type
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == ({} if replacement is None else {RECORD: sha(replacement)})

    @pytest.mark.parametrize(
        ("store_id", "root_id"),
        [pytest.param(OTHER_ID, ROOT_ID, id="different-store"), pytest.param(STORE_ID, OTHER_ID, id="different-root")],
    )
    def test_ready_admission_requires_exact_pending_identity(
        self, ledger_db: LandscapeDB, tmp_path: Path, store_id: str, root_id: str
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes(store_id, root_id))
        identity = provisioning._read_identity_record(root)
        assert isinstance(identity, provisioning._RootIdentity)
        with pytest.raises(PayloadBindingError) as error:
            provisioning._admit_ready(ledger_db, identity)
        assert type(error.value) is PayloadBindingError
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {RECORD: sha(record_bytes(store_id, root_id))}

    def test_ready_admission_requires_exactly_one_pending_row(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RED (existence-level on base). READY is admitted only by moving exactly one PENDING row.

        Another writer admits the row between publication and admission, so
        provisioning's own PENDING -> READY update moves no row.
        """
        publish = provisioning._publish_identity
        root = tmp_path / "payloads"
        admitted: list[PayloadBinding] = []

        def publish_then_admit_elsewhere(root: Path, identity: provisioning._RootIdentity) -> None:
            publish(root, identity)
            with ledger_db.write_connection() as conn:
                conn.execute(namespaces.update().values(state=PayloadProvisioningState.READY))
            admitted.append(PayloadBinding(identity.store_id, identity.namespace, identity.root_id, root))

        monkeypatch.setattr(provisioning, "_publish_identity", publish_then_admit_elsewhere)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadBindingError
        [binding] = admitted
        assert_ready(ledger_db, root, binding)

    def test_publication_preserves_existing_final_record(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A different complete record arrives after the empty directory check."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        publish = provisioning._publish_identity
        existing = record_bytes(root_id=OTHER_ID)

        def plant_then_publish(path: Path, identity: provisioning._RootIdentity) -> None:
            write(path / RECORD, existing)
            publish(path, identity)

        monkeypatch.setattr(provisioning, "_publish_identity", plant_then_publish)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert listing(root) == {RECORD: sha(existing), temp_name(): sha(record_bytes())}
        assert type(error.value) is PayloadProvisioningError
        assert isinstance(error.value.__cause__, FileExistsError)
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")

    def test_temp_create_is_exclusive(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """RED (existence-level on base). A file already at the temp's exact name is never written through.

        The file appears after the emptiness check, as another writer racing
        provisioning would leave it.
        """
        publish = provisioning._publish_identity

        def plant_then_publish(root: Path, identity: provisioning._RootIdentity) -> None:
            assert ledger_rows(ledger_db) == registered(identity.store_id, identity.root_id, "PENDING")
            write(root / temp_name(identity.root_id), b"planted by another writer")
            publish(root, identity)

        monkeypatch.setattr(provisioning, "_publish_identity", plant_then_publish)
        root = tmp_path / "payloads"
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadProvisioningError
        store_rows, namespace_rows = ledger_rows(ledger_db)
        assert len(store_rows) == 1
        [(namespace, store_id, root_id, state, epoch)] = namespace_rows
        assert isinstance(root_id, str)
        assert (namespace, store_id, state, epoch) == (NAMESPACE, store_rows[0][1], "PENDING", SQLITE_SCHEMA_EPOCH)
        assert listing(root) == {temp_name(root_id): sha(b"planted by another writer")}

    @pytest.mark.parametrize("operation", ["open", "fsync"])
    def test_ancestor_sync_failure_refuses_before_publication(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: Literal["open", "fsync"]
    ) -> None:
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path.resolve() / "first" / "second" / "payloads"
        root.mkdir(parents=True)
        assert_ancestor_sync_refusal(ledger_db, root, monkeypatch, operation)

    def test_interruption_at_each_parent_sync_retries_before_publication(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "first" / "second" / "payloads"
        ancestors = tuple(root.parents)
        fsync = os.fsync
        synced: list[Path] = []
        stop_at: Path | None = None

        def record_fsync(fd: int) -> None:
            target = os.fstat(fd)
            directory = (
                next((path for path in ancestors if os.path.samestat(target, path.stat())), None) if stat.S_ISDIR(target.st_mode) else None
            )
            if directory is not None:
                assert root.is_dir()
                assert listing(root) == {}
                if directory == stop_at:
                    raise OSError("injected parent directory sync failure")
            fsync(fd)
            if directory is not None:
                synced.append(directory)

        monkeypatch.setattr(os, "fsync", record_fsync)
        initial_ids: tuple[object, object] | None = None
        for index, ancestor in enumerate(ancestors):
            stop_at = ancestor
            synced.clear()
            with pytest.raises(PayloadLedgerError) as error:
                provision_payload_root(ledger_db, root)
            assert type(error.value) is PayloadProvisioningError
            assert tuple(synced) == ancestors[:index]
            stores_before, rows = ledger_rows(ledger_db)
            [(namespace, store_id, root_id, state, epoch)] = rows
            assert stores_before == [(1, store_id)]
            assert (namespace, state, epoch) == (NAMESPACE, "PENDING", SQLITE_SCHEMA_EPOCH)
            if initial_ids is None:
                initial_ids = (store_id, root_id)
            assert (store_id, root_id) == initial_ids
            assert root.is_dir() and listing(root) == {}
        stop_at = None
        synced.clear()
        binding = provision_payload_root(ledger_db, root)
        assert tuple(synced) == ancestors
        assert (binding.store_id, binding.root_id) == initial_ids
        assert_ready(ledger_db, root, binding)

    def test_final_only_retry_synchronizes_unlink_before_ready(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "payloads"
        root.mkdir()
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        fsync = os.fsync
        final_only_syncs = 0

        def fail_after_unlink_once(fd: int) -> None:
            nonlocal final_only_syncs
            if os.path.samestat(os.fstat(fd), root.stat()) and listing(root) == {RECORD: sha(record_bytes())}:
                assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
                final_only_syncs += 1
                if final_only_syncs == 1:
                    raise OSError("injected directory sync failure after temp removal")
            fsync(fd)

        monkeypatch.setattr(os, "fsync", fail_after_unlink_once)
        with pytest.raises(PayloadLedgerError) as error:
            provision_payload_root(ledger_db, root)
        assert type(error.value) is PayloadProvisioningError
        assert final_only_syncs == 1
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {RECORD: sha(record_bytes())}
        binding = provision_payload_root(ledger_db, root)
        assert final_only_syncs == 2
        assert_ready(ledger_db, root, binding)

    @pytest.mark.parametrize(
        ("fault", "state"),
        [
            ("wrong-epoch", PayloadProvisioningState.PENDING),
            ("wrong-epoch", PayloadProvisioningState.READY),
            ("unknown-state", PayloadProvisioningState.PENDING),
            ("null-state", PayloadProvisioningState.PENDING),
            ("store-mismatch", PayloadProvisioningState.PENDING),
            ("multiple-stores", PayloadProvisioningState.PENDING),
            ("multiple-namespaces", PayloadProvisioningState.PENDING),
            ("wrong-singleton-key", PayloadProvisioningState.PENDING),
            ("null-store", PayloadProvisioningState.PENDING),
            ("null-store-only", None),
        ],
    )
    def test_provisioning_refuses_invalid_registration_before_touching_root(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, state: PayloadProvisioningState | None
    ) -> None:
        root = tmp_path / "payloads"
        if state is None:
            with ledger_db.write_connection() as conn:
                conn.execute(stores.insert().values(singleton_id=1, store_id=STORE_ID))
        else:
            plant_registration(ledger_db, state)
        if state is PayloadProvisioningState.READY:
            write(root / RECORD, record_bytes())
        rows, files = ledger_rows(ledger_db), listing(root)
        exists = root.exists()
        connection = ledger_db.connection
        lstat = os.lstat

        def guard_root_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            assert path != root, "registration must be refused before inspecting the root"
            return lstat(path, *args, **kwargs)

        @contextmanager
        def fixture_connection() -> Iterator[Connection]:
            with connection() as conn, monkeypatch.context() as fixture:
                replace_registration_result(conn, fixture, fault)
                yield conn

        with monkeypatch.context() as fixture:
            fixture.setattr(ledger_db, "connection", fixture_connection)
            if fault == "wrong-epoch":
                fixture.setattr(os, "lstat", guard_root_stat)
            with pytest.raises(PayloadLedgerError) as error:
                provision_payload_root(ledger_db, root)
            assert type(error.value) is PayloadIdentityCorruptError
        assert ledger_rows(ledger_db) == rows
        assert root.exists() is exists
        assert listing(root) == files


class BindingRecheckCases:
    """The binding recheck a ledger transaction runs before relying on a binding."""

    def test_recheck_refuses_binding_twin_before_sql(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Prove matching READY fields alone are refused before SQL, without exercising lock contention."""
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        twin = SimpleNamespace(store_id=binding.store_id, namespace=binding.namespace, root_id=binding.root_id, root=binding.root)
        with ledger_db.write_connection() as conn:
            statements: list[str] = []

            @event.listens_for(conn, "before_cursor_execute")
            def observe(connection: Connection, cursor: object, statement: str, parameters: object, context: object, many: bool) -> None:
                statements.append(statement)

            refusal = None
            try:
                recheck_payload_binding(conn, cast(PayloadBinding, twin))
            except PayloadBindingError as exc:
                refusal = exc
            assert statements == []
            assert type(refusal) is PayloadBindingError
            recheck_payload_binding(conn, binding)
            assert statements
        assert_ready(ledger_db, binding.root, binding)

    def test_recheck_passes_for_exact_ready_binding(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """POSITIVE CONTROL. The exact READY binding passes inside the caller's write transaction."""
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, binding)

    def test_recheck_refuses_outside_write_transaction(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A read connection, or the write marker with no transaction, is refused."""
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with pytest.raises(PayloadLedgerError) as read_error, ledger_db.connection() as conn:
            recheck_payload_binding(conn, binding)
        assert type(read_error.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)
        with ledger_db.engine.connect() as conn:
            conn.execution_options(**{WRITE_INTENT_OPTION: True})
            assert not conn.in_transaction()
            with pytest.raises(PayloadLedgerError) as idle_error:
                recheck_payload_binding(conn, binding)
        assert type(idle_error.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)

    @pytest.mark.parametrize("marker", [False, 1], ids=["false", "integer-one"])
    def test_recheck_requires_boolean_true_write_intent(self, ledger_db: LandscapeDB, tmp_path: Path, marker: int) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn:
            conn.execution_options(**{WRITE_INTENT_OPTION: marker})
            assert conn.in_transaction()
            assert conn.get_execution_options()[WRITE_INTENT_OPTION] is marker
            with pytest.raises(PayloadBindingError) as error:
                recheck_payload_binding(conn, binding)
            assert type(error.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)

    def test_recheck_refuses_unsupported_dialect(self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn, monkeypatch.context() as fixture:
            # Keep the engine's shared dialect intact while varying only the connection's reported name.
            dialect = copy.copy(conn.dialect)
            dialect.name = "unsupported"
            fixture.setattr(conn, "dialect", dialect)
            with pytest.raises(PayloadBindingError) as error:
                recheck_payload_binding(conn, binding)
            assert type(error.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)

    def test_recheck_refuses_pending_row(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). A PENDING registration is not a binding."""
        plant_registration(ledger_db, PayloadProvisioningState.PENDING)
        root = tmp_path / "payloads"
        write(root / RECORD, record_bytes())
        binding = PayloadBinding(store_id=STORE_ID, namespace=NAMESPACE, root_id=ROOT_ID, root=root)
        with pytest.raises(PayloadLedgerError) as error, ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, binding)
        assert type(error.value) is PayloadBindingError
        assert ledger_rows(ledger_db) == registered(STORE_ID, ROOT_ID, "PENDING")
        assert listing(root) == {RECORD: sha(record_bytes())}

    @pytest.mark.parametrize(
        "alter",
        [
            pytest.param(lambda bound: dataclasses.replace(bound, store_id=OTHER_ID), id="another-store"),
            pytest.param(lambda bound: dataclasses.replace(bound, root_id=OTHER_ID), id="another-root"),
            pytest.param(lambda bound: dataclasses.replace(bound, namespace=OTHER_ID), id="another-namespace"),
        ],
    )
    def test_recheck_refuses_another_identity(
        self, ledger_db: LandscapeDB, tmp_path: Path, alter: Callable[[PayloadBinding], PayloadBinding]
    ) -> None:
        """RED (existence-level on base). A binding naming another store, root or namespace is refused."""
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with pytest.raises(PayloadLedgerError) as error, ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, alter(binding))
        assert type(error.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)

    @pytest.mark.parametrize(
        ("fault", "error_type"),
        [
            ("wrong-epoch", PayloadBindingError),
            ("store-mismatch", PayloadBindingError),
            ("multiple-namespaces", PayloadBindingError),
            ("multiple-stores", PayloadIdentityCorruptError),
            ("wrong-singleton-key", PayloadIdentityCorruptError),
            ("null-store", PayloadIdentityCorruptError),
            ("malformed-store", PayloadIdentityCorruptError),
            ("namespace-store-mismatch", PayloadBindingError),
        ],
        ids=[
            "wrong-epoch",
            "store-mismatch",
            "multiple-namespaces",
            "multiple-stores",
            "wrong-singleton-key",
            "null-store",
            "malformed-store",
            "namespace-store-mismatch",
        ],
    )
    def test_recheck_refuses_invalid_registration(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, error_type: type[PayloadLedgerError]
    ) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.write_connection() as conn, monkeypatch.context() as fixture:
            replace_registration_result(conn, fixture, fault)
            with pytest.raises(PayloadLedgerError) as error:
                recheck_payload_binding(conn, binding)
            assert type(error.value) is error_type
        assert_ready(ledger_db, binding.root, binding)
