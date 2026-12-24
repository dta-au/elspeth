"""Bind a payload root to this Landscape's store identity.

:func:`provision_payload_root` runs before any payload store is constructed on
a root. A bound root holds one immutable identity record naming the store ID,
namespace and root ID; the Landscape holds the matching namespace row. Identity
is the root's record, never its path, so every path that reaches the same
physical root reads the same root ID.

After validating the Landscape registration, provisioning checks the identity
record before considering whether the root is populated:

* a record and lock matching a READY row return the binding and create nothing;
* a record that names another store, namespace or root ID, or a READY row
  whose record is absent, refuses with :class:`PayloadBindingError`;
* with no matching record, a missing or empty root can be provisioned. The
  matching PENDING registration permits recovery of its exact regular temp
  as the sole entry. Any other populated root (including hidden files and
  empty directories) refuses with :class:`PayloadRootPopulatedError`. A root
  that cannot be listed refuses.

Fresh provisioning records the namespace row PENDING, creates the root,
publishes first the identity and then its lock atomically (exclusive temp,
fsync, no-replace link, directory fsync, temp removal, directory fsync),
verifies both, and admits READY. A PENDING row is resumed only from the
filesystem states provisioning itself leaves.
"""

from __future__ import annotations

import errno
import itertools
import os
import re
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import MultipleResultsFound

from elspeth.contracts.events import TelemetryEvent
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadProvisioningState,
    payload_namespaces_table,
    payload_store_identity_table,
)
from elspeth.core.payload_ledger.binding import PayloadBindingError, _read_store_id, recheck_payload_binding
from elspeth.core.payload_ledger.binding import (
    PayloadIdentityCorruptError as PayloadIdentityCorruptError,
)

# A Landscape has one parent and, when sharing is enabled, one dedicated
# child. They have distinct roots, registrations and locks under one store ID.
PARENT_NAMESPACE = "parent"
SHARE_NAMESPACE = "shares"

IDENTITY_RECORD_NAME = ".elspeth-payload-identity"
LOCK_NAME = ".elspeth-payload.lock"

POPULATED_ROOT_MESSAGE = (
    "This payload directory already contains data and has no matching store identity. "
    "Move the old payload store aside, then provision a new store."
)
# Fixed operator texts, one per binding refusal cause. A Landscape is bound to
# one payload root; it is never rebound, migrated or given a fallback root.
ROOT_RECORD_MISSING_MESSAGE = (
    "This Landscape is bound to a payload store whose identity record is not in this payload directory. "
    "Point the payload directory at the store this Landscape was provisioned with; "
    "a Landscape is never rebound to another payload store."
)
ROOT_IDENTITY_CONFLICT_MESSAGE = (
    "This payload directory holds the identity of a different payload store or Landscape. "
    "Use the payload store this Landscape was provisioned with, or the Landscape this payload store belongs to."
)
ROOT_RECORD_OTHER_LANDSCAPE_MESSAGE = (
    "This payload directory belongs to another Landscape. "
    "Use its matching Landscape, or choose an empty payload directory to provision a new store. "
    "Each audit database needs its own payload directory; in a pipeline settings file, payload_store.base_path sets it."
)
SYMLINK_ROOT_MESSAGE = "The payload root must not be a symbolic link."

_RECORD_HEADER = b"elspeth-payload-store-identity 1\n"
_RECORD = re.compile(re.escape(_RECORD_HEADER) + rb"store_id ([0-9a-f]{32})\nnamespace ([a-z][a-z0-9-]{0,63})\nroot_id ([0-9a-f]{32})\n")
_MAX_RECORD_BYTES = 512
# Enough entries to tell "only provisioning's own files" from anything else.
_ENTRY_PROBE_LIMIT = 4


class PayloadRootPopulatedError(PayloadLedgerError):
    """The root holds an entry and has no matching store identity."""

    def __init__(self) -> None:
        super().__init__(POPULATED_ROOT_MESSAGE)


class PayloadRootUnreadableError(PayloadLedgerError):
    """The root, or its identity record, could not be read."""


class PayloadProvisioningError(PayloadLedgerError):
    """Provisioning could not create, publish or verify the root's identity."""


@dataclass(frozen=True, slots=True)
class PayloadRootSymlinkRefused(TelemetryEvent):
    """Operational signal for a payload root refused before a pipeline run."""

    path: str


class _RootState(Enum):
    MISSING = "missing"
    DIRECTORY = "directory"


class _NoRecord(Enum):
    NO_RECORD = "no-record"


@dataclass(frozen=True, slots=True)
class _RootIdentity:
    store_id: str
    namespace: str
    root_id: str

    def __post_init__(self) -> None:
        if _RECORD.fullmatch(self.record_bytes()) is None:
            raise PayloadIdentityCorruptError("payload store identity does not fit the identity record format")

    def record_bytes(self) -> bytes:
        return _RECORD_HEADER + self._fields()

    def lock_bytes(self) -> bytes:
        return b"elspeth-payload-store-lock 1\n" + self._fields()

    def _fields(self) -> bytes:
        return f"store_id {self.store_id}\nnamespace {self.namespace}\nroot_id {self.root_id}\n".encode()


@dataclass(frozen=True, slots=True)
class _NamespaceRow:
    state: PayloadProvisioningState
    identity: _RootIdentity
    schema_epoch: int


@dataclass(frozen=True, slots=True)
class _Registration:
    store_id: str | None
    row: _NamespaceRow | None


def provision_payload_root(
    db: LandscapeDB, root: Path, *, telemetry_emit: Callable[[PayloadRootSymlinkRefused], None] | None = None
) -> PayloadBinding:
    """Return the exact READY binding, with optional delivery to the operator's telemetry sink."""
    return _provision(db, root, parent=None, telemetry_emit=telemetry_emit)


def preflight_payload_root(db: LandscapeDB | None, root: Path) -> None:
    """Check a live-run destination without creating a Landscape or repairing a root.

    Pass None for a fresh Landscape. Interrupted provisioning may resume only
    under the original registration. Provisioning repeats all checks on use.
    """
    if (db is not None and not isinstance(db, LandscapeDB)) or not isinstance(root, Path):
        raise PayloadProvisioningError("expected a Landscape database or None and a payload root path")
    path = _resolve_root(root)
    row = None if db is None else _read_registration(db, PARENT_NAMESPACE).row
    record = _read_identity_record(path)
    if record is not _NoRecord.NO_RECORD:
        row = _check_record(record, row)
        if row.state is PayloadProvisioningState.READY:
            _verify_bound_files(path, record, pending=False)
            return
        entries = _pending_entries(path, record)
    else:
        if row is not None and row.state is PayloadProvisioningState.READY:
            raise PayloadBindingError(ROOT_RECORD_MISSING_MESSAGE)
        entries = frozenset() if _root_state(path) is _RootState.MISSING else _first_entries(path)
        if entries and (row is None or entries != {_provisioning_temp_name(row.identity)}):
            raise PayloadRootPopulatedError()
    if row is not None and entries:
        _preflight_pending_files(path, row.identity, entries)


def require_ready_registration_on(conn: Connection, binding: PayloadBinding) -> None:
    """Check the registration in the caller's snapshot without granting write or filesystem authority."""
    if not isinstance(binding, PayloadBinding) or binding.namespace not in (PARENT_NAMESPACE, SHARE_NAMESPACE):
        raise PayloadBindingError("Expected a parent or shares payload binding")
    if not conn.in_transaction() or conn.invalidated:
        raise PayloadBindingError("Payload registration requires the caller's transaction")
    row = _read_registration_on(conn, binding.namespace).row
    if (
        row is None
        or row.state is not PayloadProvisioningState.READY
        or row.identity.store_id != binding.store_id
        or row.identity.namespace != binding.namespace
        or row.identity.root_id != binding.root_id
    ):
        raise PayloadBindingError("Expected a matching READY payload registration")


def require_ready_payload_root(db: LandscapeDB, root: Path) -> PayloadBinding:
    """Open an existing parent without creating a registration or repairing interrupted provisioning."""
    if not isinstance(db, LandscapeDB) or not isinstance(root, Path):
        raise PayloadProvisioningError("expected a Landscape database and payload root path")
    row = _read_registration(db, PARENT_NAMESPACE).row
    if row is None or row.state is not PayloadProvisioningState.READY:
        raise PayloadBindingError("Expected a READY parent payload registration")
    path = _resolve_root(root)
    _verify_bound_files(path, row.identity, pending=False, read_only=db.is_read_only)
    return _binding(row.identity, path)


def provision_share_root(db: LandscapeDB, parent_binding: PayloadBinding) -> PayloadBinding:
    """Bind only the dedicated shares directory under this Landscape's verified parent."""
    if not isinstance(parent_binding, PayloadBinding) or parent_binding.namespace != PARENT_NAMESPACE:
        raise PayloadBindingError("Expected the parent payload binding")
    parent = require_ready_payload_root(db, parent_binding.root)
    if parent != parent_binding:
        raise PayloadBindingError(ROOT_IDENTITY_CONFLICT_MESSAGE)
    return _provision(db, parent.root / SHARE_NAMESPACE, parent=parent)


def _resolve_root(root: Path, *, telemetry_emit: Callable[[PayloadRootSymlinkRefused], None] | None = None) -> Path:
    try:
        path = root.expanduser()
        _root_state(path, telemetry_emit=telemetry_emit)
        return path.resolve()
    except RuntimeError as exc:
        raise PayloadProvisioningError("cannot resolve the payload root path") from exc


def _provision(
    db: LandscapeDB,
    root: Path,
    *,
    parent: PayloadBinding | None,
    telemetry_emit: Callable[[PayloadRootSymlinkRefused], None] | None = None,
) -> PayloadBinding:
    if not isinstance(db, LandscapeDB):
        raise PayloadProvisioningError("expected a Landscape database")
    if not isinstance(root, Path):
        raise PayloadProvisioningError("expected a payload root path")
    if telemetry_emit is not None and not callable(telemetry_emit):
        raise PayloadProvisioningError("expected a callable telemetry sink")
    registration = _read_registration(db, PARENT_NAMESPACE if parent is None else SHARE_NAMESPACE)
    path = _resolve_root(root, telemetry_emit=telemetry_emit)
    if parent is not None and (registration.store_id != parent.store_id or path != parent.root / SHARE_NAMESPACE):
        raise PayloadBindingError(ROOT_IDENTITY_CONFLICT_MESSAGE)
    record = _read_identity_record(path)
    if record is not _NoRecord.NO_RECORD:
        return _bind_recorded_root(db, path, record, registration, parent=parent)
    if registration.row is not None and registration.row.state is PayloadProvisioningState.READY:
        raise PayloadBindingError(ROOT_RECORD_MISSING_MESSAGE)
    entries = frozenset() if _root_state(path) is _RootState.MISSING else _first_entries(path)
    if entries and registration.row is None:
        raise PayloadRootPopulatedError()
    identity = _decide_pending(db, registration, entries, parent=parent)
    if entries:
        if not _remove_regular_temp(path, _provisioning_temp_name(identity), sync_ancestors=True):
            raise PayloadRootPopulatedError()
    else:
        _create_root(path)
    if _first_entries(path):
        raise PayloadRootPopulatedError()
    return _publish_and_admit(db, path, identity, parent=parent)


def _root_state(path: Path, *, telemetry_emit: Callable[[PayloadRootSymlinkRefused], None] | None = None) -> _RootState:
    """Classify ``path`` as missing or a real directory; refuse anything else."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return _RootState.MISSING
    except OSError as exc:
        raise PayloadRootUnreadableError(f"cannot read payload root {path}") from exc
    if stat.S_ISLNK(mode):
        if telemetry_emit is not None:
            event = PayloadRootSymlinkRefused(timestamp=datetime.now(UTC), run_id=f"provisioning-{uuid.uuid4().hex}", path=str(path))
            try:
                telemetry_emit(event)
            except Exception as exc:
                raise PayloadProvisioningError(SYMLINK_ROOT_MESSAGE) from exc
        raise PayloadProvisioningError(SYMLINK_ROOT_MESSAGE)
    if not stat.S_ISDIR(mode):
        raise PayloadProvisioningError(f"payload root is not a directory: {path}")
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise PayloadProvisioningError(f"payload root is group/world-writable: {path}")
    return _RootState.DIRECTORY


def _read_identity_record(root: Path) -> _RootIdentity | Literal[_NoRecord.NO_RECORD]:
    """Read the root's final identity record. A missing root has none."""
    try:
        fd = os.open(root / IDENTITY_RECORD_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return _NoRecord.NO_RECORD
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PayloadIdentityCorruptError(f"payload identity record in {root} is a symlink") from exc
        raise PayloadRootUnreadableError(f"cannot read the payload identity record in {root}") from exc
    try:
        with _owned_fd(fd):
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PayloadIdentityCorruptError(f"payload identity record in {root} is not a regular file")
            raw = bytearray()
            while len(raw) <= _MAX_RECORD_BYTES:
                chunk = os.read(fd, _MAX_RECORD_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
    except OSError as exc:
        raise PayloadRootUnreadableError(f"cannot read the payload identity record in {root}") from exc
    match = _RECORD.fullmatch(raw) if len(raw) <= _MAX_RECORD_BYTES else None
    if match is None:
        raise PayloadIdentityCorruptError(f"payload identity record in {root} is not a complete identity record")
    store_id, namespace, root_id = (part.decode("ascii") for part in match.groups())
    return _RootIdentity(store_id=store_id, namespace=namespace, root_id=root_id)


def _first_entries(root: Path) -> frozenset[str]:
    """Return the names of the first few entries of ``root``. Every entry counts."""
    try:
        with os.scandir(root) as entries:
            return frozenset(itertools.islice((entry.name for entry in entries), _ENTRY_PROBE_LIMIT))
    except OSError as exc:
        raise PayloadRootUnreadableError(f"cannot list payload root {root}") from exc


def _check_record(record: _RootIdentity, row: _NamespaceRow | None) -> _NamespaceRow:
    if row is None:
        raise PayloadBindingError(ROOT_RECORD_OTHER_LANDSCAPE_MESSAGE)
    if row.identity != record:
        raise PayloadBindingError(ROOT_IDENTITY_CONFLICT_MESSAGE)
    return row


def _pending_entries(root: Path, record: _RootIdentity) -> frozenset[str]:
    # The final identity precedes any attempt to publish the lock. Both use
    # the same exact temp, and each publication completes before the next.
    entries = _first_entries(root)
    temp_name = _provisioning_temp_name(record)
    if IDENTITY_RECORD_NAME not in entries or entries - {IDENTITY_RECORD_NAME, temp_name, LOCK_NAME}:
        raise PayloadProvisioningError(f"pending payload root {root} holds entries provisioning did not write")
    return entries


def _preflight_pending_files(root: Path, identity: _RootIdentity, entries: frozenset[str]) -> None:
    """Check an interrupted publication without claiming, syncing or removing its temp."""
    temp_name = _provisioning_temp_name(identity)
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            temp = os.stat(temp_name, dir_fd=root_fd, follow_symlinks=False) if temp_name in entries else None
            if temp is not None and not stat.S_ISREG(temp.st_mode):
                raise PayloadProvisioningError("The payload provisioning temp must be a regular file.")
            # A partial temp has one link. After publication its only other
            # link must be the final file being published, always the lock last.
            temp_links = 1
            for name, expected in ((IDENTITY_RECORD_NAME, identity.record_bytes()), (LOCK_NAME, identity.lock_bytes())):
                if name not in entries:
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root_fd)
                with _owned_fd(fd):
                    linked = temp is not None and os.path.samestat(temp, os.fstat(fd))
                    if name == LOCK_NAME and temp is not None and not linked:
                        raise PayloadProvisioningError("The provisioning temp does not name the pending lock.")
                    if not _matches_record(fd, expected, links=2 if linked else 1):
                        raise PayloadBindingError("Pending payload file differs from its registration")
                    if linked:
                        temp_links += 1
            if temp is not None and temp.st_nlink != temp_links:
                raise PayloadProvisioningError("The provisioning temp has an unexpected link.")
    except OSError as exc:
        raise PayloadProvisioningError("Cannot verify interrupted payload provisioning.") from exc


def _bind_recorded_root(
    db: LandscapeDB, root: Path, record: _RootIdentity, registration: _Registration, *, parent: PayloadBinding | None
) -> PayloadBinding:
    row = _check_record(record, registration.row)
    if row.state is PayloadProvisioningState.READY:
        _verify_bound_files(root, record, pending=False)
        return _binding(record, root)

    entries = _pending_entries(root, record)
    temp_name = _provisioning_temp_name(record)
    if _read_registration(db, record.namespace) != registration:
        raise PayloadProvisioningError("the payload registration changed while provisioning was deciding")
    _sync_ancestors(root)
    has_lock = LOCK_NAME in entries
    if temp_name in entries:
        if not _remove_regular_temp(root, temp_name, linked_lock=record if has_lock else None):
            raise PayloadProvisioningError("The payload provisioning temp must be a regular file.")
    elif not has_lock:
        # Recovery can observe the identity temp unlink before its directory sync.
        try:
            _fsync_directory(root)
        except OSError as exc:
            raise PayloadProvisioningError(f"cannot sync payload root {root}") from exc
    return _finish_provisioning(db, root, record, parent=parent, publish_lock=not has_lock)


def _publish_and_admit(db: LandscapeDB, root: Path, identity: _RootIdentity, *, parent: PayloadBinding | None) -> PayloadBinding:
    """Publish the record in the prepared root, verify it and admit READY."""
    _publish_identity(root, identity)
    if _read_identity_record(root) != identity:
        raise PayloadBindingError(f"payload identity record in {root} does not match its pending registration")
    return _finish_provisioning(db, root, identity, parent=parent, publish_lock=True)


def _finish_provisioning(
    db: LandscapeDB, root: Path, identity: _RootIdentity, *, parent: PayloadBinding | None, publish_lock: bool
) -> PayloadBinding:
    """Finish all filesystem work before the transaction that admits the registration."""
    _verify_bound_files(root, identity, pending=True, publish_lock=publish_lock)
    if parent is not None:
        _verify_bound_files(parent.root, _RootIdentity(parent.store_id, parent.namespace, parent.root_id), pending=False)
    _admit_ready(db, identity, parent=parent)
    return _binding(identity, root)


def _create_root(root: Path) -> None:
    """Create a missing root and sync ancestors, including on retry."""
    try:
        if _root_state(root) is _RootState.MISSING:
            root.parent.mkdir(parents=True, exist_ok=True)
            os.mkdir(root, 0o700)
            fd = _open_directory(root)
            with _owned_fd(fd):
                os.fchmod(fd, 0o700)
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot create payload root {root}") from exc
    _sync_ancestors(root)


def _sync_ancestors(root: Path) -> None:
    # PENDING does not record which directories a prior attempt created.
    for directory in root.parents:
        operation = "open"
        try:
            fd = _open_directory(directory)
            with _owned_fd(fd):
                operation = "fsync"
                os.fsync(fd)
                operation = "close"
        except OSError as exc:
            number = exc.errno
            name = errno.errorcode.get(number, f"errno {number}") if number is not None else "errno unavailable"
            raise PayloadProvisioningError(f"cannot {operation} payload directory {directory}: {name}") from exc


@contextmanager
def _owned_fd(fd: int) -> Iterator[None]:
    """Close once and retain any operation error as the primary failure."""
    try:
        yield
    except BaseException as exc:
        try:
            os.close(fd)
        except OSError as close_error:
            exc.add_note(f"Closing the payload descriptor also failed: {close_error}")
        raise
    else:
        os.close(fd)


def _fsync_directory(directory: Path) -> None:
    fd = _open_root(directory)
    with _owned_fd(fd):
        os.fsync(fd)


def _open_root(root: Path) -> int:
    try:
        return _open_directory(root)
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot open payload root {root}") from exc


def _open_directory(directory: Path) -> int:
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _provisioning_temp_name(identity: _RootIdentity) -> str:
    """Derive the exact temp name from the durable PENDING identity."""
    return f"{IDENTITY_RECORD_NAME}.{identity.root_id}.provisioning"


def _publish_identity(root: Path, identity: _RootIdentity) -> None:
    """Publish the identity record so a final-named record is always complete."""
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            _publish_file(root_fd, _provisioning_temp_name(identity), IDENTITY_RECORD_NAME, identity.record_bytes())
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot publish the payload identity record in {root}") from exc


def _matches_record(fd: int, expected: bytes, *, links: int = 1) -> bool:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != links:
        return False
    with os.fdopen(fd, "rb", closefd=False) as record:
        record.seek(0)
        return record.read(len(expected) + 1) == expected


def _verify_bound_files(root: Path, identity: _RootIdentity, *, pending: bool, publish_lock: bool = False, read_only: bool = False) -> None:
    """Verify the same directory capability before publishing or opening its lock."""
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            identity_fd = os.open(IDENTITY_RECORD_NAME, os.O_RDONLY | flags, dir_fd=root_fd)
            with _owned_fd(identity_fd):
                if not _matches_record(identity_fd, identity.record_bytes()):
                    raise PayloadBindingError("payload root identity differs from its registration")
                if publish_lock:
                    if _first_entries(root) != {IDENTITY_RECORD_NAME}:
                        raise PayloadProvisioningError("the payload root changed before lock publication")
                    try:
                        _publish_file(root_fd, _provisioning_temp_name(identity), LOCK_NAME, identity.lock_bytes())
                    except OSError as exc:
                        raise PayloadProvisioningError(f"cannot publish the payload lock in {root}") from exc
                lock_fd = os.open(LOCK_NAME, (os.O_RDONLY if read_only else os.O_RDWR) | flags, dir_fd=root_fd)
                with _owned_fd(lock_fd):
                    if not _matches_record(lock_fd, identity.lock_bytes()):
                        raise PayloadBindingError("payload lock differs from its registration")
                    if pending:
                        if not publish_lock:
                            # A restart can observe a linked lock before its directory sync.
                            os.fsync(lock_fd)
                            os.fsync(root_fd)
                        if _first_entries(root) != {IDENTITY_RECORD_NAME, LOCK_NAME}:
                            raise PayloadProvisioningError("the pending payload root changed before admission")
                        _require_inode(root_fd, IDENTITY_RECORD_NAME, identity_fd)
                        _require_inode(root_fd, LOCK_NAME, lock_fd)
                        if not _matches_record(identity_fd, identity.record_bytes()) or not _matches_record(lock_fd, identity.lock_bytes()):
                            raise PayloadBindingError("payload identity or lock changed before admission")
                        if not os.path.samestat(os.fstat(root_fd), root.lstat()):
                            raise PayloadProvisioningError("the pending payload directory changed before admission")
    except OSError as exc:
        raise PayloadBindingError("cannot verify the payload identity and lock") from exc


def _require_inode(root_fd: int, name: str, fd: int) -> None:
    if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=root_fd, follow_symlinks=False)):
        raise PayloadProvisioningError("the payload provisioning file changed during publication")


def _unlink_owned_temp(root_fd: int, temp_name: str, temp_fd: int) -> None:
    _require_inode(root_fd, temp_name, temp_fd)
    os.unlink(temp_name, dir_fd=root_fd)
    os.fsync(root_fd)


def _claim_temp(root_fd: int, temp_name: str, temp_fd: int, *, created: bool) -> None:
    """Avoid taking an active writer's temp for an interrupted publication."""
    try:
        import fcntl
    except ImportError as exc:
        if not created:
            raise PayloadProvisioningError("cannot establish exclusive access to the existing provisioning temp") from exc
    else:
        try:
            fcntl.flock(temp_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # Exclusive creation still proves ownership on a filesystem
            # without flock. A previous owner's temp remains ambiguous.
            if not created or exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise PayloadProvisioningError("cannot establish exclusive access to the provisioning temp") from exc
    # Another starter can claim the name in the open-to-lock window.
    _require_inode(root_fd, temp_name, temp_fd)


def _publish_file(root_fd: int, temp_name: str, final_name: str, record: bytes) -> None:
    """Publish one complete file, never replacing a competing final name."""
    temp_fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=root_fd)
    with _owned_fd(temp_fd):
        _claim_temp(root_fd, temp_name, temp_fd, created=True)
        written = 0
        while written < len(record):
            count = os.write(temp_fd, record[written:])
            if not count:
                raise PayloadProvisioningError("payload provisioning write made no progress")
            written += count
        os.fsync(temp_fd)
        _require_inode(root_fd, temp_name, temp_fd)
        try:
            os.link(temp_name, final_name, src_dir_fd=root_fd, dst_dir_fd=root_fd, follow_symlinks=False)
        except FileExistsError:
            # A peer may have finished the same publication before our
            # exclusive open. Do not strand our new temp in its READY root.
            final_fd = os.open(final_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root_fd)
            with _owned_fd(final_fd):
                if _matches_record(final_fd, record):
                    _unlink_owned_temp(root_fd, temp_name, temp_fd)
            raise
        os.fsync(root_fd)
        _require_inode(root_fd, final_name, temp_fd)
        _unlink_owned_temp(root_fd, temp_name, temp_fd)


def _remove_regular_temp(root: Path, temp_name: str, *, sync_ancestors: bool = False, linked_lock: _RootIdentity | None = None) -> bool:
    """Unlink an exact provisioning temp only if it is a regular file."""
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            if not stat.S_ISREG(os.stat(temp_name, dir_fd=root_fd, follow_symlinks=False).st_mode):
                return False
            temp_fd = os.open(temp_name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root_fd)
            with _owned_fd(temp_fd):
                _claim_temp(root_fd, temp_name, temp_fd, created=False)
                info = os.fstat(temp_fd)
                if not stat.S_ISREG(info.st_mode):
                    return False
                if linked_lock is not None:
                    _require_inode(root_fd, LOCK_NAME, temp_fd)
                    if not _matches_record(temp_fd, linked_lock.lock_bytes(), links=2):
                        raise PayloadProvisioningError("the linked provisioning temp does not match the pending lock")
                elif info.st_nlink != 1:
                    if sync_ancestors or info.st_nlink != 2:
                        return False
                    _require_inode(root_fd, IDENTITY_RECORD_NAME, temp_fd)
                if sync_ancestors:
                    _sync_ancestors(root)
                    if _first_entries(root) != {temp_name}:
                        raise PayloadRootPopulatedError()
                _unlink_owned_temp(root_fd, temp_name, temp_fd)
            return True
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot remove the provisioning temp in {root}") from exc


def _read_registration_on(conn: Connection, namespace: str) -> _Registration:
    store_id = _read_store_id(conn)
    try:
        row = conn.execute(
            select(
                payload_namespaces_table.c.namespace,
                payload_namespaces_table.c.store_id,
                payload_namespaces_table.c.root_id,
                payload_namespaces_table.c.state,
                payload_namespaces_table.c.schema_epoch,
            ).where(payload_namespaces_table.c.namespace == namespace)
        ).one_or_none()
    except MultipleResultsFound as exc:
        raise PayloadIdentityCorruptError(f"the Landscape has multiple {namespace} payload namespace rows") from exc
    if row is None:
        return _Registration(store_id=store_id, row=None)
    if store_id is None and row.store_id is not None and conn.dialect.name == "postgresql" and _read_store_id(conn) == row.store_id:
        # READ COMMITTED can see the same competing commit between the
        # singleton and namespace reads. Never combine the two snapshots.
        raise PayloadProvisioningError("the payload registration changed during the initial read")
    if store_id is None or row.store_id != store_id:
        raise PayloadIdentityCorruptError("the payload namespace row names a store ID this Landscape does not hold")
    if row.schema_epoch != SQLITE_SCHEMA_EPOCH:
        raise PayloadIdentityCorruptError("the payload namespace schema epoch is unexpected")
    try:
        state = PayloadProvisioningState(row.state)
    except ValueError as exc:
        raise PayloadIdentityCorruptError("the payload namespace provisioning state is unknown") from exc
    identity = _RootIdentity(store_id=row.store_id, namespace=row.namespace, root_id=row.root_id)
    return _Registration(store_id=store_id, row=_NamespaceRow(state=state, identity=identity, schema_epoch=row.schema_epoch))


def _read_registration(db: LandscapeDB, namespace: str) -> _Registration:
    with db.connection() as conn:
        return _read_registration_on(conn, namespace)


def _decide_pending(db: LandscapeDB, observed: _Registration, entries: frozenset[str], *, parent: PayloadBinding | None) -> _RootIdentity:
    """Return the durable PENDING identity authorized for this directory listing."""
    with db.write_connection() as conn:
        namespace = PARENT_NAMESPACE if parent is None else SHARE_NAMESPACE
        if parent is not None:
            recheck_payload_binding(conn, parent)
        if _read_registration_on(conn, namespace) != observed:
            raise PayloadProvisioningError("the payload registration changed while provisioning was deciding")
        if observed.row is not None:
            # Fresh provisioning checks emptiness, commits PENDING, then writes
            # the temp. The matching PENDING row is durable evidence of that check.
            identity = observed.row.identity
            if entries and entries != {_provisioning_temp_name(identity)}:
                raise PayloadRootPopulatedError()
            return identity
        store_id = uuid.uuid4().hex if observed.store_id is None else observed.store_id
        identity = _RootIdentity(store_id=store_id, namespace=namespace, root_id=uuid.uuid4().hex)
        values = {
            "namespace": identity.namespace,
            "store_id": identity.store_id,
            "root_id": identity.root_id,
            "state": PayloadProvisioningState.PENDING,
            "schema_epoch": SQLITE_SCHEMA_EPOCH,
        }
        if conn.dialect.name == "postgresql":
            # No row exists to lock on first use. A competing transaction
            # must win both inserts or refuse before touching the root.
            if observed.store_id is None:
                claimed_store = conn.execute(
                    postgresql_insert(payload_store_identity_table)
                    .values(singleton_id=1, store_id=identity.store_id)
                    .on_conflict_do_nothing(index_elements=[payload_store_identity_table.c.singleton_id])
                    .returning(payload_store_identity_table.c.store_id)
                ).scalar_one_or_none()
                if claimed_store != identity.store_id:
                    raise PayloadProvisioningError("another provisioner registered the payload store")
            claimed_root = conn.execute(
                postgresql_insert(payload_namespaces_table)
                .values(**values)
                .on_conflict_do_nothing(index_elements=[payload_namespaces_table.c.namespace])
                .returning(payload_namespaces_table.c.root_id)
            ).scalar_one_or_none()
            if claimed_root != identity.root_id:
                raise PayloadProvisioningError("another provisioner registered the payload namespace")
        else:
            # SQLite acquired the write lock before the deciding read.
            if observed.store_id is None:
                conn.execute(payload_store_identity_table.insert().values(singleton_id=1, store_id=identity.store_id))
            conn.execute(payload_namespaces_table.insert().values(**values))
    return identity


def _admit_ready(db: LandscapeDB, identity: _RootIdentity, *, parent: PayloadBinding | None = None) -> None:
    """Admit READY by the PENDING -> READY update; exactly one row must move."""
    with db.write_connection() as conn:
        if parent is not None:
            recheck_payload_binding(conn, parent)
        statement = (
            payload_namespaces_table.update()
            .where(
                payload_namespaces_table.c.namespace == identity.namespace,
                payload_namespaces_table.c.store_id == identity.store_id,
                payload_namespaces_table.c.root_id == identity.root_id,
                payload_namespaces_table.c.state == PayloadProvisioningState.PENDING,
                payload_namespaces_table.c.schema_epoch == SQLITE_SCHEMA_EPOCH,
            )
            .values(state=PayloadProvisioningState.READY)
        )
        if conn.execute(statement).rowcount != 1:
            raise PayloadBindingError(f"payload namespace {identity.namespace!r} was not PENDING for this store and root")


def _binding(identity: _RootIdentity, root: Path) -> PayloadBinding:
    return PayloadBinding(store_id=identity.store_id, namespace=identity.namespace, root_id=identity.root_id, root=root)
