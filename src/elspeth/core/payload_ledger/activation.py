"""External activation for coordinated, offline restore on one local host.

The deployment owns the permanent control directory, generation pin and all
launchers. Keep the launch context open through the last worker and DB close.
A snapshot alone cannot exclude replacement. No record lives under a restored
component. Out-of-band rollback of the control directory is outside this model.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.schema import (
    PayloadEpochState,
    PayloadPermitState,
    PayloadProvisioningState,
    payload_epochs_table,
    payload_permits_table,
)
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.durability import _require_local
from elspeth.core.payload_ledger.provisioning import (
    PARENT_NAMESPACE,
    SHARE_NAMESPACE,
    _open_directory,
    _owned_fd,
    _read_registration,
    _verify_bound_files,
    require_ready_payload_root,
)
from elspeth.core.schema_shape import database_target_is_empty
from elspeth.core.sqlite_inspection import inspect_locked_files

_LIMIT = 65536
_Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
_StoreId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Role = Literal["landscape", "payloads", "sessions", "blobs", "auth"]


class ActivationError(PayloadLedgerError):
    """The deployment cannot currently admit access to these stores."""


def _require_local_mount(fd: int) -> None:
    try:
        mount = effects._observe_mount(fd)
    except PayloadBindingError as exc:
        raise ActivationError("Cannot verify deployment mount") from exc
    if mount.filesystem not in {"ext4", "xfs", "btrfs"}:
        found = ascii(mount.filesystem)[1:-1][:32]
        raise ActivationError(f"A managed store needs local ext4, XFS or Btrfs storage. The mount that was checked is {found}")


def _require_local_destination(path: Path) -> None:
    """Check the installed object, or its nearest existing parent during replacement or enrollment."""
    try:
        while path != path.parent and _absent(path):
            path = path.parent
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        with _owned_fd(fd):
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise ActivationError("Unexpected link at deployment destination")
            _require_local_mount(fd)
    except OSError as exc:
        raise ActivationError("Cannot verify destination mount") from exc


def _database(url: str) -> str:
    """Bind a database without making connection credentials part of the record."""
    parsed = parse_database_url(url)
    if parsed.get_backend_name() == "sqlite":
        if parsed.database and parsed.database != ":memory:" and not parsed.query and not parsed.database.startswith("file:"):
            return str(Path(parsed.database).resolve())
    elif parsed.host and parsed.database and set(parsed.query) <= {"sslmode", "sslrootcert", "connect_timeout"}:
        return f"postgresql://{parsed.host.lower()}:{parsed.port or 5432}/{parsed.database}"
    raise ActivationError("Expected an explicit persistent database target")


def _absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise ActivationError("Cannot inspect a deployment destination") from exc
    return False


def _no_sidecars(path: Path) -> None:
    if not all(_absent(Path(str(path) + suffix)) for suffix in ("-journal", "-wal", "-shm")):
        raise ActivationError("Expected a self-contained offline SQLite backup")


def _require_fresh_database(url: str) -> None:
    location = _database(url)
    if location.startswith("postgresql://"):
        try:
            engine = create_engine(parse_database_url(url), hide_parameters=True)
            try:
                with engine.connect() as conn:
                    _require_local(conn)
                    if not database_target_is_empty(conn):
                        raise ActivationError("Cold enrollment requires an empty PostgreSQL target")
            finally:
                engine.dispose()
        except SQLAlchemyError as exc:
            raise ActivationError("Cannot verify the PostgreSQL target") from exc
    else:
        path = Path(location)
        if not _absent(path):
            raise ActivationError("Cold enrollment must precede SQLite database creation")
        _no_sidecars(path)


def _require_empty_root(path: Path) -> None:
    if not _absent(path):
        try:
            if path.is_symlink() or next(path.iterdir(), None) is not None:
                raise ActivationError("Cold enrollment requires an empty directory")
        except OSError as exc:
            raise ActivationError("Cannot verify an empty deployment directory") from exc


class _Value(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class BackupSet(_Value):
    """Operator-selected digests of one consistent offline recovery set.

    Landscape includes grants and import receipts. The payload tree includes
    the shares and library namespaces. The operator supplies provenance.
    """

    backup_id: _Identifier
    landscape: _Digest
    payloads: _Digest
    sessions: _Digest | None = None
    blobs: _Digest | None = None
    auth: _Digest | None = None


class _Stores(_Value):
    landscape: str
    payloads: str
    sessions: str | None
    data: str | None
    local_auth: bool

    def sqlite_files(self) -> tuple[Path, ...]:
        files = [Path(dsn) for dsn in (self.landscape, self.sessions) if dsn is not None and not dsn.startswith("postgresql://")]
        if self.data is not None and self.local_auth:
            files.append(Path(self.data) / "auth.db")
        return tuple(files)

    def components(self, backup: BackupSet) -> dict[_Role, tuple[Path, str]]:
        if self.landscape.startswith("postgresql://") or (self.sessions is not None and self.sessions.startswith("postgresql://")):
            raise ActivationError("PostgreSQL restore requires a qualified snapshot verifier")
        web = self.data is not None
        if web != (backup.sessions is not None) or web != (backup.blobs is not None) or self.local_auth != (backup.auth is not None):
            raise ActivationError("Backup members differ from the deployment")
        result: dict[_Role, tuple[Path, str]] = {
            "landscape": (Path(self.landscape), backup.landscape),
            "payloads": (Path(self.payloads), backup.payloads),
        }
        if self.data is not None:
            if self.sessions is None or backup.sessions is None or backup.blobs is None:
                raise ActivationError("Missing Web recovery destination or evidence")
            result["sessions"] = Path(self.sessions), backup.sessions
            result["blobs"] = Path(self.data) / "blobs", backup.blobs
            if backup.auth is not None:
                result["auth"] = Path(self.data) / "auth.db", backup.auth
        return result


class _Identity(_Value):
    store_id: _StoreId
    parent: _StoreId
    shares: _StoreId | None


class _Restore(_Value):
    backup: BackupSet
    outgoing: _Identity
    generation: int = Field(ge=1)
    drained: Literal[True]
    completed: tuple[_Role, ...] = ()


class _Record(_Value):
    version: Literal["local-1"] = "local-1"
    deployment_id: _Identifier
    generation: int = Field(ge=1)
    initial_generation: int = Field(ge=1)
    stores: _Stores
    state: Literal["COLD", "ACTIVE", "RESTORING"]
    identity: _Identity | None
    restore: _Restore | None = None

    def check(self, target: ActivationTarget) -> None:
        if self.deployment_id != target.deployment_id or self.generation != target.generation:
            raise ActivationError("Activation belongs to another deployment or generation")
        web = self.stores.sessions is not None
        if (
            web != (self.stores.data is not None)
            or (self.stores.local_auth and not web)
            or self.stores.landscape == self.stores.sessions
            or (self.state == "COLD") != (self.identity is None)
            or (self.identity is not None and (web != (self.identity.shares is not None) or self.identity.parent == self.identity.shares))
        ):
            raise ActivationError("Incomplete deployment identity")
        if self.restore is None:
            if self.state == "RESTORING" or self.generation != self.initial_generation:
                raise ActivationError("Missing recovery set")
        else:
            proof = self.restore
            members = self.stores.components(proof.backup)
            completed = set(proof.completed)
            if (
                self.state == "COLD"
                or proof.generation < self.initial_generation
                or self.generation != proof.generation + int(self.state == "ACTIVE")
                or (self.state == "RESTORING" and self.identity != proof.outgoing)
                or len(completed) != len(proof.completed)
                or not completed.issubset(members)
                or (self.state == "ACTIVE" and completed != members.keys())
            ):
                raise ActivationError("Incomplete deployment restore")
        control = target.record_path.parent
        for location in (self.stores.payloads, self.stores.data, self.stores.landscape, self.stores.sessions):
            if location is not None and not location.startswith("postgresql://"):
                path = Path(location)
                if not path.is_absolute() or control.is_relative_to(path) or path.is_relative_to(control):
                    raise ActivationError("Activation requires a separate permanent control directory")
                _require_local_destination(path)
        if self.stores.data is not None:
            data = Path(self.stores.data)
            _require_local_destination(data / "blobs")
            _require_local_destination(Path(self.stores.payloads) / SHARE_NAMESPACE)
            _require_local_destination(Path(self.stores.payloads) / "library")
            if self.stores.local_auth:
                _require_local_destination(data / "auth.db")


@dataclass(slots=True)
class _Control:
    target: ActivationTarget
    directory: int
    provisioning: bool = False

    def require_idle(self, record: _Record) -> None:
        """Upgrade for an offline SQLite inspection and recheck after the lock conversion."""
        import fcntl

        try:
            fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ActivationError("SQLite preview requires an idle deployment. Please stop all managed clients and retry.") from exc
        except OSError as exc:
            raise ActivationError("Cannot lock the deployment for inspection") from exc
        # A shared-to-exclusive conversion can briefly drop the old lock.
        if self.read() != record:
            raise ActivationError("Deployment activation changed before inspection")

    def read(self, *, initial: bool = False) -> _Record | None:
        try:
            fd = os.open(self.target.record_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ActivationError("Expected one regular activation record")
                directory = os.fstat(self.directory)
                grouped = bool(directory.st_mode & stat.S_ISGID)
                if stat.S_IMODE(info.st_mode) != (0o640 if grouped else 0o600) or (grouped and info.st_gid != directory.st_gid):
                    raise ActivationError("Unexpected activation record permissions")
                raw = stream.read(_LIMIT + 1)
            if len(raw) > _LIMIT:
                raise ActivationError("Oversized activation record")
            record = _Record.model_validate_json(raw)
            # Accept exactly the writer's encoding, including unique keys.
            if record.model_dump_json().encode() != raw:
                raise ActivationError("Unexpected activation record encoding")
            record.check(self.target)
            # A prior rename may have been interrupted before its directory sync.
            os.fsync(self.directory)
            return record
        except FileNotFoundError:
            if initial:
                return None
            raise ActivationError("Missing deployment activation") from None
        except (OSError, ValidationError) as exc:
            raise ActivationError("Cannot verify deployment activation") from exc

    def write(self, record: _Record, *, successor: ActivationTarget | None = None) -> None:
        record.check(self.target if successor is None else successor)
        raw = record.model_dump_json().encode()
        if len(raw) > _LIMIT:
            raise ActivationError("Oversized activation record")
        temporary = f".activation-{uuid4().hex}"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.directory)
            with os.fdopen(fd, "wb") as stream:
                # A dedicated setgid directory selects the service's read group.
                # Apply this only to our new inode, independent of installer umask.
                directory = os.fstat(self.directory)
                if directory.st_mode & stat.S_ISGID:
                    if os.fstat(fd).st_gid != directory.st_gid:
                        raise ActivationError("Activation did not inherit the deployment service group")
                    os.fchmod(fd, 0o640)
                stream.write(raw)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, self.target.record_path.name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            os.fsync(self.directory)
        except OSError as exc:
            raise ActivationError("Deployment activation durability is unconfirmed") from exc


@contextmanager
def _lock(target: ActivationTarget, *, exclusive: bool = False, provision: bool = False) -> Iterator[_Control]:
    """The directory is never replaced. Serialise cold writers without dropping the lifetime lock."""
    with ExitStack() as stack:
        try:
            import fcntl

            directory = _open_directory(target.record_path.parent)
            stack.enter_context(_owned_fd(directory))
            _require_local_mount(directory)
            mode = os.fstat(directory).st_mode
            if mode & stat.S_IWOTH or (mode & stat.S_ISGID and mode & stat.S_IWGRP):
                raise ActivationError("Only the operator may replace activation records")
            fcntl.flock(directory, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            if provision:
                writer = os.open(".provision", os.O_RDONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600, dir_fd=directory)
                stack.enter_context(_owned_fd(writer))
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ActivationError("Deployment control in use. Wait for the current operation to finish and retry.") from exc
        except (ImportError, OSError) as exc:
            raise ActivationError("Deployment control unavailable or in use") from exc
        control = _Control(target, directory, provision)
        try:
            yield control
        finally:
            control.provisioning = False
            control.directory = -1


@dataclass(frozen=True, slots=True)
class ActivationTarget:
    record_path: Path
    deployment_id: str
    generation: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.record_path, Path)
            or not self.record_path.is_absolute()
            or self.record_path.name in {"", ".", "..", ".provision"}
            or self.record_path.parent.resolve() != self.record_path.parent
            or type(self.deployment_id) is not str
            or type(self.generation) is not int
            or self.generation < 1
        ):
            raise ActivationError("Invalid deployment activation target")

    @contextmanager
    def launch(self, *, inspect_only: bool = False) -> Iterator[ActiveDeployment]:
        """Hold until all clients, including background work, have stopped."""
        with _lock(self) as control:
            record = control.read()
            if record is None or record.state != "ACTIVE":
                raise ActivationError("Deployment is offline")
            if inspect_only:
                files = record.stores.sqlite_files()
                if files:
                    control.require_idle(record)
                with ExitStack() as inspection:
                    try:
                        inspection.enter_context(inspect_locked_files(files))
                    except (ValueError, OSError) as exc:
                        raise ActivationError(
                            "SQLite preview requires a cleanly shut down deployment. Verify the stores, "
                            "stop all managed clients and retry. Preserve any journal and WAL files."
                        ) from exc
                    yield ActiveDeployment(self, record, control)
            else:
                yield ActiveDeployment(self, record)

    def require_active(self) -> ActiveDeployment:
        """Read a fresh snapshot. A managed service must retain launch() as well."""
        with self.launch() as active:
            return active

    def confirm_restored(self, backup: BackupSet, *, passphrase: str | None = None) -> ActivationTarget:
        """Recover a lost activate() reply before restarting any clients.

        Derive the only possible successor from the operator's outgoing pin.
        Do not select a recovery set, replace files or advance the generation.
        """
        successor = replace(self, generation=self.generation + 1)
        with _lock(successor, exclusive=True) as control:
            record = control.read()
            if (
                record is None
                or record.state != "ACTIVE"
                or record.restore is None
                or record.restore.generation != self.generation
                or type(backup) is not BackupSet
                or record.restore.backup != backup
            ):
                raise ActivationError("No completed activation for this deployment and recovery set")
            if _verify_installation(record.stores, record.restore, passphrase=passphrase) != record.identity:
                raise ActivationError("Unable to verify the restored deployment")
            return successor

    @contextmanager
    def restore(self, backup: BackupSet, *, passphrase: str | None = None) -> Iterator[RestoreOperation]:
        """Authorize offline replacement. Only the operator installs and syncs components.

        Use the outgoing generation until activate() returns its successor.
        An interrupted operation must present the same pinned recovery set.
        """
        with _lock(self, exclusive=True) as control:
            record = control.read()
            if record is None or record.identity is None or type(backup) is not BackupSet:
                raise ActivationError("Expected an established deployment and selected recovery set")
            record.stores.components(backup)
            if record.state == "ACTIVE":
                # Keep the same exclusive lock from preflight through replacement.
                # Refusal must leave the current generation available for recovery.
                if _inspect_restore(record.stores, passphrase=passphrase) != record.identity:
                    raise ActivationError("Unable to verify the outgoing deployment")
                proof = _Restore(backup=backup, outgoing=record.identity, generation=self.generation, drained=True)
                record = record.model_copy(update={"state": "RESTORING", "restore": proof})
                control.write(record)
            elif record.restore is None or record.restore.backup != backup:
                raise ActivationError("Another recovery set is already selected")
            operation = RestoreOperation(control, record, passphrase)
            try:
                yield operation
            finally:
                operation._open = False

    @contextmanager
    def provision(
        self,
        landscape_url: str,
        payload_root: Path,
        *,
        session_url: str | None = None,
        data_dir: Path | None = None,
        local_auth: bool = False,
        shared: bool = False,
        fresh_only: bool = False,
    ) -> Iterator[ActiveDeployment]:
        """Explicit enrollment before creating any database or store.

        Set fresh_only to require a new decision. Otherwise resume the same
        COLD decision with the original launch configuration
        and the provisioner's normal exact PENDING or READY verification.
        Retain this context after bind() through shutdown, just like launch().
        """
        if shared is not False:
            raise ActivationError("Shared restore requires independent deployment qualification")
        stores = _Stores(
            landscape=_database(landscape_url),
            payloads=str(payload_root.resolve()),
            sessions=None if session_url is None else _database(session_url),
            data=None if data_dir is None else str(data_dir.resolve()),
            local_auth=local_auth,
        )
        cold = _Record(
            deployment_id=self.deployment_id,
            generation=self.generation,
            initial_generation=self.generation,
            stores=stores,
            state="COLD",
            identity=None,
        )
        with _lock(self, provision=True) as control:
            cold.check(self)
            prior = control.read(initial=True)
            if prior is None:
                _require_fresh_database(landscape_url)
                _require_empty_root(payload_root)
                if session_url is not None and data_dir is not None:
                    _require_fresh_database(session_url)
                    _require_empty_root(data_dir / "blobs")
                    if local_auth:
                        _require_fresh_database(f"sqlite:///{data_dir / 'auth.db'}")
                control.write(cold)
            elif fresh_only or prior != cold:
                raise ActivationError("Deployment is already provisioned or locations differ")
            yield ActiveDeployment(self, cold, control)


@dataclass(frozen=True, slots=True)
class ActiveDeployment:
    target: ActivationTarget
    _record: _Record
    _control: _Control | None = field(default=None, compare=False, repr=False)

    @property
    def activation_id(self) -> str:
        return f"{self.target.deployment_id}:{self.target.generation}"

    @property
    def cold(self) -> bool:
        return self._record.state == "COLD"

    @property
    def has_web_stores(self) -> bool:
        return self._record.stores.sessions is not None

    def require_current(self) -> None:
        if self.cold:
            if self._control is None or not self._control.provisioning or self._control.read() != self._record:
                raise ActivationError("Cold enrollment is no longer current")
        elif self._control is not None:
            if self._control.directory < 0 or self._control.read() != self._record:
                raise ActivationError("Deployment inspection is no longer current")
        elif self.target.require_active() != self:
            raise ActivationError("Deployment activation changed")

    def require_inspection(self) -> None:
        """A fresh snapshot alone cannot keep restore excluded during a preview."""
        control = self._control
        if self._record.state != "ACTIVE" or control is None or control.provisioning or control.target != self.target:
            raise ActivationError("Expected the current deployment inspection lease")
        self.require_current()

    def require_landscape(self, url: str) -> None:
        if self._record.stores.landscape != _database(url):
            raise ActivationError("Wrong Landscape for this deployment")

    def verify_existing(self, *, landscape_url: str | None = None, passphrase: str | None = None) -> None:
        """Verify the current schema and both registered roots without provisioning.

        For PostgreSQL the caller must supply the configured connection URL.
        Credentials are never stored in the deployment record.
        """
        self.require_current()
        if self.cold:
            raise ActivationError("Cold enrollment is incomplete")
        if landscape_url is not None:
            self.require_landscape(landscape_url)
        if _inspect(self._record.stores, url=landscape_url, passphrase=passphrase, require_drained=False) != self._record.identity:
            raise ActivationError("Deployment bindings have changed")

    def require_payload_root(self, root: Path) -> None:
        if self._record.stores.payloads != str(root.resolve()):
            raise ActivationError("Wrong payload root for this deployment")

    def require_open_database(self, db: LandscapeDB) -> None:
        """Match the actual open handle, including its dedicated Web registration."""
        self.require_current()
        if self.cold:
            raise ActivationError("Cold enrollment is incomplete")
        self.require_landscape(db.connection_string)
        if _existing_identity(db, self._record.stores) != self._record.identity:
            raise ActivationError("Open Landscape does not belong to this deployment")

    def require_web(self, session_url: str, data_dir: Path, *, local_auth: bool) -> None:
        stores = self._record.stores
        if stores.sessions != _database(session_url) or stores.data != str(data_dir.resolve()) or stores.local_auth is not local_auth:
            raise ActivationError("Wrong Web stores for this deployment")

    def require_binding(self, binding: PayloadBinding) -> None:
        identity = self._record.identity
        if identity is None or type(binding) is not PayloadBinding or binding.store_id != identity.store_id:
            raise ActivationError("Wrong payload store for this deployment")
        parent = Path(self._record.stores.payloads)
        if binding.namespace == PARENT_NAMESPACE:
            path, root_id = parent, identity.parent
        elif binding.namespace == SHARE_NAMESPACE and identity.shares is not None:
            path, root_id = parent / SHARE_NAMESPACE, identity.shares
        else:
            raise ActivationError("Unregistered deployment namespace")
        if binding.root.resolve() != path or binding.root_id != root_id:
            raise ActivationError("Wrong namespace binding for this deployment")

    def bind(self, parent_binding: PayloadBinding, shares_binding: PayloadBinding | None = None) -> ActiveDeployment:
        """Finish cold enrollment with the verified READY bindings from provisioning."""
        self.require_current()
        if not self.cold or self._control is None:
            raise ActivationError("Expected explicit cold enrollment")
        identity = _Identity(
            store_id=parent_binding.store_id,
            parent=parent_binding.root_id,
            shares=None if shares_binding is None else shares_binding.root_id,
        )
        record = self._record.model_copy(update={"state": "ACTIVE", "identity": identity})
        active = ActiveDeployment(self.target, record)
        if parent_binding.namespace != PARENT_NAMESPACE or (shares_binding is not None and shares_binding.namespace != SHARE_NAMESPACE):
            raise ActivationError("Unexpected cold enrollment namespaces")
        active.require_binding(parent_binding)
        if shares_binding is not None:
            active.require_binding(shares_binding)
        self._control.write(record)
        return active


def _inspect(stores: _Stores, *, url: str | None = None, passphrase: str | None, require_drained: bool) -> _Identity:
    if url is None:
        if stores.landscape.startswith("postgresql://"):
            raise ActivationError("PostgreSQL verification requires the configured connection")
        url = f"sqlite:///{stores.landscape}"
    try:
        with LandscapeDB.from_url(url, create_tables=False, read_only=True, passphrase=passphrase) as db:
            identity = _existing_identity(db, stores)
            if require_drained:
                _require_drained(db)
            return identity
    except ActivationError:
        raise
    except (SchemaCompatibilityError, SQLAlchemyError, PayloadLedgerError, OSError, ValueError) as exc:
        raise ActivationError("Cannot verify the existing Landscape and payload registrations") from exc


def _inspect_restore(stores: _Stores, *, passphrase: str | None) -> _Identity:
    """Inspect only Landscape under the exclusive restore lock, preserving a retryable installation."""
    try:
        with inspect_locked_files((Path(stores.landscape),), restore=True):
            return _inspect(stores, passphrase=passphrase, require_drained=True)
    except (OSError, ValueError) as exc:
        raise ActivationError("Cannot inspect the restore Landscape") from exc


def _existing_identity(db: LandscapeDB, stores: _Stores) -> _Identity:
    root = Path(stores.payloads)
    parent = require_ready_payload_root(db, root)
    shares = _read_registration(db, SHARE_NAMESPACE).row
    if (shares is None) != (stores.sessions is None):
        raise ActivationError("Dedicated grant state does not match deployment")
    if shares is not None:
        if shares.state is not PayloadProvisioningState.READY or shares.identity.store_id != parent.store_id:
            raise ActivationError("Dedicated grant binding is not ready")
        _verify_bound_files(root / SHARE_NAMESPACE, shares.identity, pending=False, read_only=True)
    return _Identity(store_id=parent.store_id, parent=parent.root_id, shares=None if shares is None else shares.identity.root_id)


def _require_drained(db: LandscapeDB) -> None:
    """The exclusive deployment lock excludes launchers. Independently exclude outstanding storage requests."""
    with db.connection() as conn:
        epochs = payload_epochs_table.c
        permits = payload_permits_table.c
        if (
            conn.scalar(select(permits.issuance_id).where(permits.state == PayloadPermitState.ISSUING).limit(1)) is not None
            or conn.scalar(select(epochs.epoch_id).where(epochs.state != PayloadEpochState.CLOSED).limit(1)) is not None
        ):
            raise ActivationError("Cannot prove executor and request drain")


def component_digest(path: Path) -> str:
    """Hash a regular file or a complete offline tree including empty directories.

    Each sorted directory entry contributes a type, NUL-terminated raw name
    and fixed-size child digest. The installer must have exclusive custody.
    """
    try:
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode):
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        if not stat.S_ISDIR(mode):
            raise ActivationError("Unsupported recovery component entry")
        digest = hashlib.sha256(b"elspeth-directory-1\0")
        for entry in sorted(path.iterdir(), key=os.fsencode):
            digest.update(b"d" if stat.S_ISDIR(entry.lstat().st_mode) else b"f")
            digest.update(os.fsencode(entry.name) + b"\0")
            digest.update(bytes.fromhex(component_digest(entry)))
        return digest.hexdigest()
    except OSError as exc:
        raise ActivationError("Cannot verify installed recovery component") from exc


def _verify_component(role: _Role, path: Path, expected: str) -> None:
    if role in ("landscape", "sessions", "auth"):
        if not path.is_file():
            raise ActivationError("Expected a self-contained offline SQLite backup")
        _no_sidecars(path)
    elif not path.is_dir():
        raise ActivationError("Expected a complete installed directory")
    if component_digest(path) != expected:
        raise ActivationError("Installed component differs from the selected backup")


def _verify_installation(stores: _Stores, proof: _Restore, *, passphrase: str | None) -> _Identity:
    components = stores.components(proof.backup)
    if components.keys() != set(proof.completed):
        raise ActivationError("Incomplete deployment restore")
    for role, (path, expected) in components.items():
        _verify_component(role, path, expected)
    return _inspect_restore(stores, passphrase=passphrase)


@dataclass(slots=True)
class RestoreOperation:
    """Valid only while the operator holds the exclusive deployment lock."""

    _control: _Control
    _record: _Record
    _passphrase: str | None = field(repr=False)
    _open: bool = True

    def _current(self) -> _Restore:
        if not self._open or self._control.read() != self._record or self._record.restore is None:
            raise ActivationError("Restore no longer holds this deployment")
        return self._record.restore

    def complete(self, role: _Role) -> None:
        """Recheck this exact destination after durable installation."""
        proof = self._current()
        components = self._record.stores.components(proof.backup)
        if role not in components:
            raise ActivationError("Unexpected recovery component")
        _verify_component(role, *components[role])
        if role not in proof.completed:
            updated = proof.model_copy(update={"completed": (*proof.completed, role)})
            record = self._record.model_copy(update={"restore": updated})
            self._control.write(record)
            self._record = record

    def activate(self) -> ActivationTarget:
        """Require every completion and reverify the entire installed set."""
        proof = self._current()
        identity = _verify_installation(self._record.stores, proof, passphrase=self._passphrase)
        successor = replace(self._control.target, generation=proof.generation + 1)
        active = self._record.model_copy(update={"state": "ACTIVE", "generation": successor.generation, "identity": identity})
        self._control.write(active, successor=successor)
        self._open = False
        return successor
