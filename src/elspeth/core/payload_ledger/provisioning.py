"""Bind a payload root to this Landscape's store identity.

:func:`provision_payload_root` runs before any payload store is constructed on
a root. A bound root holds one immutable identity record naming the store ID,
namespace and root ID; the Landscape holds the matching namespace row. Identity
is the root's record, never its path, so every path that reaches the same
physical root reads the same root ID.

After validating the Landscape registration, provisioning checks the identity
record before considering whether the root is populated:

* a record matching a READY row returns the binding and creates nothing;
* a record that names another store, namespace or root ID, or a READY row
  whose record is absent, refuses with :class:`PayloadBindingError`;
* with no matching record, a missing or empty root can be provisioned. The
  matching PENDING registration permits recovery of its exact regular temp
  as the sole entry. Any other populated root (including hidden files and
  empty directories) refuses with :class:`PayloadRootPopulatedError`. A root
  that cannot be listed refuses.

Fresh provisioning records the namespace row PENDING, creates the root,
publishes the identity record atomically (exclusive temp, fsync, no-replace
link, directory fsync, temp removal, directory fsync), re-reads it, and admits
READY. A PENDING row is resumed only from the filesystem states provisioning
itself leaves.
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
from sqlalchemy.engine import Connection
from sqlalchemy.exc import MultipleResultsFound

from elspeth.contracts.events import TelemetryEvent
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadProvisioningState,
    payload_namespaces_table,
    payload_store_identity_table,
)
from elspeth.core.payload_ledger.binding import (
    PayloadBinding,
    PayloadBindingError,
    PayloadLedgerError,
    _read_store_id,
)
from elspeth.core.payload_ledger.binding import (
    PayloadIdentityCorruptError as PayloadIdentityCorruptError,
)

# The one ledger namespace of a Landscape's parent payload store. The Landscape
# binds exactly one parent root; its row is found by this key, never by path.
PARENT_NAMESPACE = "parent"

IDENTITY_RECORD_NAME = ".elspeth-payload-identity"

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
    "Use its matching Landscape, or choose an empty payload directory to provision a new store."
)
SYMLINK_ROOT_MESSAGE = "The payload root must not be a symbolic link."

_RECORD_HEADER = b"elspeth-payload-store-identity 1\n"
_RECORD = re.compile(re.escape(_RECORD_HEADER) + rb"store_id ([0-9a-f]{32})\nnamespace ([a-z][a-z0-9-]{0,63})\nroot_id ([0-9a-f]{32})\n")
_MAX_RECORD_BYTES = 512
# Enough entries to tell "only provisioning's own files" from anything else.
_ENTRY_PROBE_LIMIT = 3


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
        return _RECORD_HEADER + f"store_id {self.store_id}\nnamespace {self.namespace}\nroot_id {self.root_id}\n".encode()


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
    if not isinstance(db, LandscapeDB):
        raise PayloadProvisioningError("expected a Landscape database")
    if not isinstance(root, Path):
        raise PayloadProvisioningError("expected a payload root path")
    if telemetry_emit is not None and not callable(telemetry_emit):
        raise PayloadProvisioningError("expected a callable telemetry sink")
    registration = _read_registration(db)
    try:
        path = root.expanduser()
        _root_state(path, telemetry_emit=telemetry_emit)
        path = path.resolve()
    except RuntimeError as exc:
        raise PayloadProvisioningError("cannot resolve the payload root path") from exc
    record = _read_identity_record(path)
    if record is not _NoRecord.NO_RECORD:
        return _bind_recorded_root(db, path, record, registration)
    if registration.row is not None and registration.row.state is PayloadProvisioningState.READY:
        raise PayloadBindingError(ROOT_RECORD_MISSING_MESSAGE)
    entries = frozenset() if _root_state(path) is _RootState.MISSING else _first_entries(path)
    if entries:
        if registration.row is None:
            raise PayloadRootPopulatedError()
        identity = _decide_pending(db, registration, entries)
        if not _remove_regular_temp(path, _provisioning_temp_name(identity), sync_ancestors=True):
            raise PayloadRootPopulatedError()
        if _first_entries(path):
            raise PayloadRootPopulatedError()
    else:
        identity = registration.row.identity if registration.row is not None else _decide_pending(db, registration, entries)
        _create_root(path)
    return _publish_and_admit(db, path, identity)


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


def _bind_recorded_root(db: LandscapeDB, root: Path, record: _RootIdentity, registration: _Registration) -> PayloadBinding:
    row = registration.row
    if row is None:
        raise PayloadBindingError(ROOT_RECORD_OTHER_LANDSCAPE_MESSAGE)
    if row.identity != record:
        raise PayloadBindingError(ROOT_IDENTITY_CONFLICT_MESSAGE)
    if row.state is PayloadProvisioningState.PENDING:
        # Interrupted after the link: the final record is complete, and the
        # exact temp remains if the crash came before its removal.
        entries = _first_entries(root)
        temp_name = _provisioning_temp_name(row.identity)
        if entries not in (frozenset({IDENTITY_RECORD_NAME}), frozenset({IDENTITY_RECORD_NAME, temp_name})):
            raise PayloadProvisioningError(f"pending payload root {root} holds entries provisioning did not write")
        if temp_name in entries:
            if not _remove_regular_temp(root, temp_name):
                raise PayloadProvisioningError("The payload provisioning temp must be a regular file.")
        else:
            # Recovery can observe the unlink even when its directory sync did not finish.
            try:
                _fsync_directory(root)
            except OSError as exc:
                raise PayloadProvisioningError(f"cannot sync payload root {root}") from exc
        _admit_ready(db, record)
    return _binding(record, root)


def _publish_and_admit(db: LandscapeDB, root: Path, identity: _RootIdentity) -> PayloadBinding:
    """Publish the record in the prepared root, verify it and admit READY."""
    _publish_identity(root, identity)
    if _read_identity_record(root) != identity:
        raise PayloadBindingError(f"payload identity record in {root} does not match its pending registration")
    _admit_ready(db, identity)
    return _binding(identity, root)


def _create_root(root: Path) -> None:
    """Create a missing root and sync ancestors, including on retry."""
    try:
        if _root_state(root) is _RootState.MISSING:
            root.parent.mkdir(parents=True, exist_ok=True)
            os.mkdir(root, 0o700)
            os.chmod(root, 0o700)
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
    record = identity.record_bytes()
    temp_name = _provisioning_temp_name(identity)
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            temp_fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=root_fd)
            with _owned_fd(temp_fd):
                written = 0
                while written < len(record):
                    written += os.write(temp_fd, record[written:])
                os.fsync(temp_fd)
            os.link(temp_name, IDENTITY_RECORD_NAME, src_dir_fd=root_fd, dst_dir_fd=root_fd, follow_symlinks=False)
            os.fsync(root_fd)
            os.unlink(temp_name, dir_fd=root_fd)
            os.fsync(root_fd)
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot publish the payload identity record in {root}") from exc


def _remove_regular_temp(root: Path, temp_name: str, *, sync_ancestors: bool = False) -> bool:
    """Unlink an exact provisioning temp only if it is a regular file."""
    try:
        root_fd = _open_root(root)
        with _owned_fd(root_fd):
            if not stat.S_ISREG(os.stat(temp_name, dir_fd=root_fd, follow_symlinks=False).st_mode):
                return False
            if sync_ancestors:
                _sync_ancestors(root)
            os.unlink(temp_name, dir_fd=root_fd)
            os.fsync(root_fd)
            return True
    except OSError as exc:
        raise PayloadProvisioningError(f"cannot remove the provisioning temp in {root}") from exc


def _read_registration_on(conn: Connection) -> _Registration:
    store_id = _read_store_id(conn)
    try:
        row = conn.execute(
            select(
                payload_namespaces_table.c.namespace,
                payload_namespaces_table.c.store_id,
                payload_namespaces_table.c.root_id,
                payload_namespaces_table.c.state,
                payload_namespaces_table.c.schema_epoch,
            ).where(payload_namespaces_table.c.namespace == PARENT_NAMESPACE)
        ).one_or_none()
    except MultipleResultsFound as exc:
        raise PayloadIdentityCorruptError("the Landscape has multiple parent payload namespace rows") from exc
    if row is None:
        return _Registration(store_id=store_id, row=None)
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


def _read_registration(db: LandscapeDB) -> _Registration:
    with db.connection() as conn:
        return _read_registration_on(conn)


def _decide_pending(db: LandscapeDB, observed: _Registration, entries: frozenset[str]) -> _RootIdentity:
    """Return the durable PENDING identity authorized for this directory listing."""
    with db.write_connection() as conn:
        if _read_registration_on(conn) != observed:
            raise PayloadProvisioningError("the payload registration changed while provisioning was deciding")
        if observed.row is not None:
            # Fresh provisioning checks emptiness, commits PENDING, then writes
            # the temp. The matching PENDING row is durable evidence of that check.
            identity = observed.row.identity
            if entries != {_provisioning_temp_name(identity)}:
                raise PayloadRootPopulatedError()
            return identity
        store_id = uuid.uuid4().hex if observed.store_id is None else observed.store_id
        identity = _RootIdentity(store_id=store_id, namespace=PARENT_NAMESPACE, root_id=uuid.uuid4().hex)
        if observed.store_id is None:
            conn.execute(payload_store_identity_table.insert().values(singleton_id=1, store_id=identity.store_id))
        conn.execute(
            payload_namespaces_table.insert().values(
                namespace=identity.namespace,
                store_id=identity.store_id,
                root_id=identity.root_id,
                state=PayloadProvisioningState.PENDING,
                schema_epoch=SQLITE_SCHEMA_EPOCH,
            )
        )
    return identity


def _admit_ready(db: LandscapeDB, identity: _RootIdentity) -> None:
    """Admit READY by the PENDING -> READY update; exactly one row must move."""
    with db.write_connection() as conn:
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
