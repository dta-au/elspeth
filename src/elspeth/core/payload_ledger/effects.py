"""Private observations and synchronous payload effects on a bound root.

Names in a directory supply no deletion authority. An exact attempt disposition
authorizes only its own temp. A canonical unlink requires a separate issuance
confirmed on the authority and consumed by its original live executor.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from threading import Event, current_thread
from uuid import UUID, uuid4

from sqlalchemy import Connection, select

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError, _check_id, _check_text, _check_version
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.schema import PayloadAuditEventKind, PayloadPermitState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_audit_events_table as events
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import arbitration, issuance, liveness
from elspeth.core.payload_ledger.arbitration import ArbitrationScope
from elspeth.core.payload_ledger.attempts import attempt_disposition_complete
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discrepancy import _Event, _insert_event_on
from elspeth.core.payload_ledger.durability import durable_transaction, require_removal_route
from elspeth.core.payload_ledger.files import (
    PayloadUnavailableError,
    _check_directory,
    _check_root,
    _check_shard,
    _open_entry,
    _regular_file,
    _still_verified,
    _verify_bytes,
)
from elspeth.core.payload_ledger.issuance import Issuance, PurgeEpoch, Reservation
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.provisioning import IDENTITY_RECORD_NAME, LOCK_NAME, _open_root, _owned_fd


def _require_exclusive(scope: ArbitrationScope) -> None:
    if (
        not isinstance(scope, ArbitrationScope)
        or scope.lock_report.mode is not LockMode.EXCLUSIVE
        or arbitration._owner.active is not scope
        or not liveness._active.get()
    ):
        raise PayloadLedgerError("Expected the current exclusive payload arbitration scope")
    require_no_active_transaction(scope.db.engine)
    arbitration._remaining_ms(scope.deadline)


@contextmanager
def _root(binding: PayloadBinding) -> Iterator[int]:
    if not isinstance(binding, PayloadBinding) or not isinstance(binding.root, Path) or not binding.root.is_absolute():
        raise PayloadBindingError("Expected a bound payload root")
    fd = _open_root(binding.root)
    with _owned_fd(fd):
        _check_root(fd, binding)
        yield fd
        _check_root(fd, binding)


def _mount_id(fd: int) -> int:
    """Require positive mount evidence. A bind mount may share st_dev."""
    try:
        with Path(f"/proc/self/fdinfo/{fd}").open(encoding="ascii") as info:
            for line in info:
                if line.startswith("mnt_id:"):
                    return int(line.removeprefix("mnt_id:"))
    except (OSError, ValueError) as exc:
        raise PayloadBindingError("Payload effect requires a verified directory mount") from exc
    raise PayloadBindingError("Payload directory mount identity unavailable")


@contextmanager
def _shard(root_fd: int, prefix: str) -> Iterator[int]:
    shard_fd = _open_entry(root_fd, prefix, directory=True)
    with _owned_fd(shard_fd):
        _check_directory(shard_fd)
        if _mount_id(root_fd) != _mount_id(shard_fd):
            raise PayloadBindingError("Payload shard crosses the root mount")
        _check_shard(root_fd, prefix, shard_fd)
        yield shard_fd
        _check_shard(root_fd, prefix, shard_fd)


def file_verified(scope: ArbitrationScope, sha256: str) -> bool:
    """Read the whole canonical file. Under exclusive arbitration no other purge can remove it afterwards."""
    _require_exclusive(scope)
    with _root(scope.binding) as root_fd:
        try:
            with _shard(root_fd, sha256[:2]) as shard_fd:
                fd = _open_entry(shard_fd, sha256)
                with _owned_fd(fd):
                    info = _regular_file(fd)
                    _verify_bytes(fd, sha256)
                    verified = _still_verified(shard_fd, sha256, info)
        except (OSError, IntegrityError, PayloadUnavailableError):
            return False
    _require_exclusive(scope)
    return verified


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


@dataclass(frozen=True, slots=True)
class CanonicalNomination:
    """Recount protection for this key under fresh arbitration before reservation."""

    sha256: str


@dataclass(frozen=True, slots=True)
class UnattributedName:
    """Preserve these names, including possible attempt temps awaiting attribution."""

    shard: str | None
    name: str


def nominate(binding: PayloadBinding) -> Generator[CanonicalNomination | UnattributedName]:
    """Stream strict direct children only. No receipt, claim or liveness inference."""
    with _root(binding) as root_fd, os.scandir(root_fd) as entries:
        for child in entries:
            prefix = child.name
            if prefix in (IDENTITY_RECORD_NAME, LOCK_NAME):
                continue
            if re.fullmatch(r"[0-9a-f]{2}", prefix) is None or not child.is_dir(follow_symlinks=False):
                yield UnattributedName(None, prefix)
                continue
            with _shard(root_fd, prefix) as shard_fd, os.scandir(shard_fd) as members:
                for member in members:
                    key = member.name
                    if key.startswith(prefix) and re.fullmatch(r"[0-9a-f]{64}", key):
                        try:
                            info = member.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if _regular(info):
                            yield CanonicalNomination(key)
                            continue
                    yield UnattributedName(prefix, key)


@dataclass(frozen=True, slots=True, kw_only=True)
class TempCleanup:
    namespace: str
    attempt_id: str
    sha256: str
    incarnation: int
    temp_id: str
    disposition_id: str

    def __post_init__(self) -> None:
        _check_text(self.namespace)
        _check_version(self.sha256, self.incarnation)
        _check_id(self.attempt_id)
        _check_id(self.temp_id)
        _check_text(self.disposition_id)


class TempResult(Enum):
    REMOVED = auto()
    UNOBSERVED = auto()
    RETAINED = auto()
    FAILED = auto()


def _terminal_temp(conn: Connection, expected: TempCleanup) -> bool:
    # Retained globally unique attempt and temp IDs cannot follow a revival.
    statement = (
        select(acquisitions.c.temp_id)
        .join(attempts)
        .where(
            acquisitions.c.namespace == expected.namespace,
            acquisitions.c.sha256 == expected.sha256,
            acquisitions.c.incarnation == expected.incarnation,
            acquisitions.c.attempt_id == expected.attempt_id,
            acquisitions.c.temp_id == expected.temp_id,
            acquisitions.c.supplied.is_(True),
            attempts.c.disposition_id == expected.disposition_id,
            attempt_disposition_complete(),
        )
    )
    return conn.execute(statement).scalar_one_or_none() == expected.temp_id


def _target_size(shard_fd: int, name: str) -> int | None:
    try:
        info = os.stat(name, dir_fd=shard_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not _regular(info):
        raise IntegrityError("Expected a single regular payload file")
    return info.st_size


def cleanup_temp(
    scope: ArbitrationScope, expected: TempCleanup, *, local: LocalQualification | None = None, stop: Event | None = None
) -> TempResult:
    """Recheck committed attribution, then unlink the exact private temp only."""
    _require_exclusive(scope)
    if not isinstance(expected, TempCleanup) or expected.namespace != scope.binding.namespace:
        raise PayloadLedgerError("Expected an exact bound temporary payload")
    if stop is not None and not isinstance(stop, Event):
        raise PayloadLedgerError("Expected a cooperative stop event")
    with durable_transaction(scope.db, transaction=scope.transaction, confirm=lambda conn: _terminal_temp(conn, expected)) as conn:
        require_removal_route(conn)
        if not _terminal_temp(conn, expected):
            raise PayloadLedgerError("Missing terminal payload attempt or temporary file binding")
    _require_exclusive(scope)
    key = expected.sha256
    name = f".{key}.{expected.temp_id}.tmp"
    with _root(scope.binding) as root_fd:
        _require_local(scope, root_fd, local)
        try:
            os.stat(key[:2], dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return TempResult.UNOBSERVED
        with _shard(root_fd, key[:2]) as shard_fd:
            if _target_size(shard_fd, name) is None:
                return TempResult.UNOBSERVED
            _check_root(root_fd, scope.binding)
            _check_shard(root_fd, key, shard_fd)
            _require_exclusive(scope)
            if stop is not None and stop.is_set():
                raise EffectStopped("Temporary payload cleanup stopped")
            try:
                os.unlink(name, dir_fd=shard_fd)
            except FileNotFoundError:
                # A late writer can replace its own temp. Keep its attribution.
                return TempResult.UNOBSERVED
            os.fsync(shard_fd)
    return TempResult.REMOVED


@dataclass(frozen=True, slots=True, kw_only=True)
class OrphanTemp:
    """A private temp name that no acquisition holds. The name is its only identity."""

    namespace: str
    sha256: str
    temp_id: str

    def __post_init__(self) -> None:
        _check_text(self.namespace)
        _check_version(self.sha256, 1)
        _check_id(self.temp_id)

    @property
    def name(self) -> str:
        return f".{self.sha256}.{self.temp_id}.tmp"


class _Attributed(Exception):
    """An acquisition names this temp. Its attempt disposition decides it."""


def _temp_decision(conn: Connection, expected: OrphanTemp, event_id: str) -> bool:
    return (
        conn.scalar(
            select(events.c.event_id).where(
                events.c.event_id == event_id,
                events.c.namespace == expected.namespace,
                events.c.sha256 == expected.sha256,
                events.c.event_kind == PayloadAuditEventKind.DECISION,
            )
        )
        == event_id
    )


def _temp_event(expected: OrphanTemp, action: str, *, operation_id: str, actor_id: str, size: int) -> tuple[str, _Event]:
    evidence = canonical_json({"action": action, "temp_id": expected.temp_id, "size": size})
    return uuid4().hex, _Event(expected.sha256, PayloadAuditEventKind.DECISION, operation_id, actor_id, evidence)


def _temp_stat(shard_fd: int, name: str) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=shard_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not _regular(info):
        raise IntegrityError("Expected a single regular payload file")
    return info


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    # An inode number is reused as soon as it is free, so the change times are part of the identity.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def file_age_anchor(info: os.stat_result) -> float:
    """The later of the content and inode change times. A rename or a restore moves it forward."""
    return max(info.st_mtime, info.st_ctime)


def cleanup_orphan_temp(
    scope: ArbitrationScope,
    expected: OrphanTemp,
    *,
    older_than: float,
    operation_id: str,
    actor_id: str,
    local: LocalQualification | None = None,
    stop: Event | None = None,
) -> TempResult:
    """Remove one private temp that no acquisition names, recording the decision first.

    A two-phase writer commits its temp identity before it writes the file, and
    that row is retained. A temp name without a row therefore comes from an
    installer that renames its temp in the same call, and no record can refer
    to a temp name. The absence of a row is read under the namespace lock. The
    age bound is a second guard: removing the temp of a live installer makes
    its rename fail, and that acquisition fails with an error.
    """
    _require_exclusive(scope)
    if not isinstance(expected, OrphanTemp) or expected.namespace != scope.binding.namespace:
        raise PayloadLedgerError("Expected an exact bound temporary payload")
    if stop is not None and not isinstance(stop, Event):
        raise PayloadLedgerError("Expected a cooperative stop event")
    if type(older_than) not in (float, int) or older_than <= 0:
        raise PayloadLedgerError("Expected a temporary payload age bound")
    for text in (operation_id, actor_id):
        if type(text) is not str or not 1 <= len(text) <= 128 or "\x00" in text:
            raise PayloadLedgerError("Expected a temporary payload operation and actor")
    key, name = expected.sha256, expected.name

    def observe(root_fd: int, shard_fd: int) -> os.stat_result | None:
        info = _temp_stat(shard_fd, name)
        _check_root(root_fd, scope.binding)
        _check_shard(root_fd, key, shard_fd)
        return info

    with _root(scope.binding) as root_fd:
        _require_local(scope, root_fd, local)
        try:
            os.stat(key[:2], dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return TempResult.UNOBSERVED
        with _shard(root_fd, key[:2]) as shard_fd:
            first = observe(root_fd, shard_fd)
    if first is None:
        return TempResult.UNOBSERVED
    if file_age_anchor(first) > older_than:
        return TempResult.RETAINED

    decision, event = _temp_event(expected, "remove_orphan_temp", operation_id=operation_id, actor_id=actor_id, size=first.st_size)
    try:
        with durable_transaction(
            scope.db, transaction=scope.transaction, confirm=lambda conn: _temp_decision(conn, expected, decision)
        ) as conn:
            require_removal_route(conn)
            if conn.scalar(select(acquisitions.c.temp_id).where(acquisitions.c.temp_id == expected.temp_id).limit(1)) is not None:
                raise _Attributed
            _insert_event_on(conn, scope.binding, decision, event)
    except _Attributed:
        return TempResult.RETAINED
    _require_exclusive(scope)

    action = "orphan_temp_absent"
    with _root(scope.binding) as root_fd:
        _require_local(scope, root_fd, local)
        with _shard(root_fd, key[:2]) as shard_fd:
            current = observe(root_fd, shard_fd)
            if current is not None and (_file_identity(current) != _file_identity(first) or file_age_anchor(current) > older_than):
                # Another file took the name, or this one changed, after the decision was recorded.
                action = "orphan_temp_kept"
            elif current is not None:
                _require_exclusive(scope)
                if stop is not None and stop.is_set():
                    raise EffectStopped("Temporary payload cleanup stopped")
                try:
                    os.unlink(expected.name, dir_fd=shard_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    # The request failed and the file may still be there. A later run decides it again.
                    action = "orphan_temp_failed"
                else:
                    os.fsync(shard_fd)
                    action = "orphan_temp_removed"
    outcome, event = _temp_event(expected, action, operation_id=operation_id, actor_id=actor_id, size=first.st_size)
    with durable_transaction(scope.db, transaction=scope.transaction, confirm=lambda conn: _temp_decision(conn, expected, outcome)) as conn:
        _insert_event_on(conn, scope.binding, outcome, event)
    if action == "orphan_temp_removed":
        return TempResult.REMOVED
    if action == "orphan_temp_failed":
        return TempResult.FAILED
    return TempResult.RETAINED if action == "orphan_temp_kept" else TempResult.UNOBSERVED


class StorageProfile(Enum):
    LOCAL = "local"
    SHARED = "shared"


class EffectStopped(PayloadLedgerError):
    """A cooperative stop was observed before a new effect could begin."""


class EffectUnresolved(PayloadLedgerError):
    """The exact issuance must stay active until request disposition is proven."""

    def __init__(self, permit: Issuance) -> None:
        self.issuance = permit
        super().__init__("Payload request or storage durability unresolved")


@dataclass(frozen=True, slots=True)
class JoinedRequest:
    """Local knowledge after permanent stop, never a dispatch capability."""

    issuance: Issuance
    sent: bool
    outcome: DefinitiveOutcome | None


@dataclass(frozen=True, slots=True)
class JoinedIssuer:
    epoch: PurgeEpoch
    _issuer: PayloadIssuer = field(repr=False, compare=False)

    @property
    def batch_limit(self) -> int:
        self.require_joined()
        return self._issuer._scope.batch_limit

    def require_joined(self) -> None:
        _require_owner(self._issuer)
        if self._issuer._joined is not self or self._issuer.epoch != self.epoch:
            raise PayloadLedgerError("Expected the joined original payload executor")

    def request(self, issuance_id: str) -> JoinedRequest | None:
        """Recover the exact call even if interruption prevented its return."""
        self.require_joined()
        issuer = self._issuer
        if issuer._unconfirmed is not None:
            if issuer._unconfirmed.issuance_id == issuance_id:
                return JoinedRequest(issuer._unconfirmed, False, None)
            return None
        if issuer._permit is None or issuer._permit.issuance_id != issuance_id:
            return None
        return JoinedRequest(issuer._permit, issuer._sent, issuer._outcome)


@dataclass(frozen=True, slots=True)
class CertifiedUnsent:
    issuance: Issuance
    _issuer: PayloadIssuer = field(repr=False, compare=False)

    def require_unsent(self) -> None:
        _require_owner(self._issuer)
        if (
            self._issuer._joined is None
            or self._issuer._unsent is not self
            or self._issuer._permit is not self.issuance
            or self._issuer._sent
        ):
            raise PayloadLedgerError("Expected affirmative evidence of an unsent payload issuance")


@dataclass(frozen=True, slots=True)
class DefinitiveOutcome:
    """A removal can lack a measured size when a late install wins the race."""

    issuance: Issuance
    state: PayloadPermitState
    storage: StorageProfile
    physical_removals: int
    removed_bytes: int | None
    errno: int | None
    _issuer: PayloadIssuer = field(repr=False, compare=False)

    def require_definitive(self) -> None:
        _require_owner(self._issuer)
        if (
            self._issuer._outcome is not self
            or self._issuer._permit is not self.issuance
            or not self._issuer._sent
            or self.storage.value != self.issuance.reservation.epoch.storage
        ):
            raise PayloadLedgerError("Expected the original definitive payload request outcome")


def _require_owner(issuer: PayloadIssuer) -> None:
    if (
        not isinstance(issuer, PayloadIssuer)
        or issuer._original is not issuer
        or issuer._pid != os.getpid()
        or issuer._thread is not current_thread()
    ):
        raise PayloadLedgerError("Only the original live payload executor may act")


@dataclass(frozen=True, slots=True)
class _SharedDisposition:
    issuance: Issuance
    errno: int | None
    requests_drained: bool
    removal_durable: bool


def _shared_verifier(root_fd: int) -> Callable[[Issuance, int | None], _SharedDisposition]:
    """No shared deployment has qualified request and resend disposition yet."""
    raise PayloadBindingError("No qualified shared payload storage verifier")


@dataclass(frozen=True, slots=True)
class MountObservation:
    mount_id: int
    filesystem: str
    device: int
    root_inode: int


@dataclass(frozen=True, slots=True, kw_only=True)
class LocalQualification:
    """External approval for the observed local root during one active scope."""

    scope: ArbitrationScope
    mount: MountObservation
    _pid: int = field(init=False, default_factory=os.getpid)


def _observe_mount(root_fd: int) -> MountObservation:
    identity = _mount_id(root_fd)
    root = os.fstat(root_fd)
    try:
        with Path("/proc/self/mountinfo").open(encoding="utf-8", errors="surrogateescape") as mounts:
            for line in mounts:
                if line.partition(" ")[0] == str(identity):
                    filesystem = line.partition(" - ")[2].partition(" ")[0]
                    if filesystem:
                        return MountObservation(identity, filesystem, root.st_dev, root.st_ino)
                    break
    except OSError as exc:
        raise PayloadBindingError("Cannot verify local payload storage") from exc
    raise PayloadBindingError("Unqualified local payload storage")


def observe_mount(binding: PayloadBinding) -> MountObservation:
    """Sample the bound root without taking a purge preference ticket.

    Every batch must verify this observation again under exclusive arbitration.
    """
    with _root(binding) as root_fd:
        return _observe_mount(root_fd)


def _require_local(scope: ArbitrationScope, root_fd: int, local: LocalQualification | None) -> None:
    if (
        not isinstance(local, LocalQualification)
        or local.scope is not scope
        or local._pid != os.getpid()
        or not isinstance(local.mount, MountObservation)
        or local.mount.filesystem not in {"ext4", "xfs", "btrfs"}
        or local.mount != _observe_mount(root_fd)
    ):
        raise PayloadBindingError("Expected explicit local qualification for this exact mount and scope")


def local_executor_id(*, machine_id: str, boot_id: str, pid_namespace: int, pid: int, start_ticks: int, nonce: str) -> str:
    """Bind a unique local issuer to its process incarnation without storing host IDs.

    This matching key provides no process-exit or request-drain evidence.
    """
    for identity in (machine_id, nonce):
        if type(identity) is not str or re.fullmatch(r"[0-9a-f]{32}", identity) is None or identity == "0" * 32:
            raise PayloadLedgerError("Invalid local payload executor identity")
    if type(boot_id) is not str or len(boot_id) not in (32, 36):
        raise PayloadLedgerError("Invalid local payload executor boot identity")
    try:
        boot = UUID(boot_id)
    except ValueError:
        raise PayloadLedgerError("Invalid local payload executor boot identity") from None
    if boot.int == 0 or boot_id not in (boot.hex, str(boot)):
        raise PayloadLedgerError("Invalid local payload executor boot identity")
    for value in (pid_namespace, pid, start_ticks):
        if type(value) is not int or not 1 <= value < 2**64:
            raise PayloadLedgerError("Invalid local payload executor process identity")
    key = f"payload-executor/{machine_id}/{boot.hex}/{pid_namespace}/{pid}/{start_ticks}/{nonce}"
    return f"local-{nonce}-{hashlib.sha256(key.encode('ascii')).hexdigest()}"


def _host_identity() -> tuple[str, str, int]:
    """This host, its boot and the process namespace in which its process numbers count."""
    return (
        Path("/etc/machine-id").read_text(encoding="ascii").strip(),
        Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        Path("/proc/self/ns/pid").stat().st_ino,
    )


def _current_local_executor(nonce: str) -> str:
    try:
        # comm (field 2) can contain spaces and parentheses. Field 22 is
        # the process start time in clock ticks since the recorded boot.
        process = Path("/proc/self/stat").read_bytes()
        identity, separator, remainder = process.rpartition(b") ")
        fields = remainder.split()
        pid = os.getpid()
        if not separator or identity.partition(b" (")[0] != str(pid).encode("ascii") or len(fields) < 20:
            raise PayloadLedgerError("Missing local payload process identity")
        machine_id, boot_id, pid_namespace = _host_identity()
        return local_executor_id(
            machine_id=machine_id, boot_id=boot_id, pid_namespace=pid_namespace, pid=pid, start_ticks=int(fields[19]), nonce=nonce
        )
    except (OSError, ValueError):
        raise PayloadLedgerError("Cannot establish local payload executor identity") from None


def local_executor_lives(executor_id: str) -> bool:
    """Whether the process behind a recorded executor ID runs where this process can see it.

    False proves nothing. The executor can run in another container or on another host.
    """
    recorded = re.fullmatch(r"local-([0-9a-f]{32})-[0-9a-f]{64}", executor_id)
    if recorded is None:
        return False
    try:
        machine_id, boot_id, pid_namespace = _host_identity()
        processes = [int(name) for name in os.listdir("/proc") if name.isdecimal()]
    except OSError:
        return False
    for pid in processes:
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b") ")[2].split()
        except OSError:
            # It ended since the listing, or this process may not see it.
            continue
        # A process that has ended stays listed as a zombie until its parent collects it.
        if len(fields) < 20 or fields[0] in (b"Z", b"X") or int(fields[19]) < 1:
            continue
        if executor_id == local_executor_id(
            machine_id=machine_id,
            boot_id=boot_id,
            pid_namespace=pid_namespace,
            pid=pid,
            start_ticks=int(fields[19]),
            nonce=recorded[1],
        ):
            return True
    return False


class PayloadIssuer:
    """The sole synchronous executor for one purge epoch and bounded batch.

    Only the original exclusive scope can issue, retry or dispatch. The
    owner can join even after expiry, then use fresh bounded arbitration
    to record disposition. No ledger row can recreate a right to dispatch.
    """

    def __init__(
        self,
        scope: ArbitrationScope,
        *,
        storage: StorageProfile,
        epoch_id: str,
        local: LocalQualification | None = None,
        stop: Event | None = None,
    ) -> None:
        _require_exclusive(scope)
        if stop is not None and not isinstance(stop, Event):
            raise PayloadLedgerError("Expected a cooperative stop event")
        if not isinstance(storage, StorageProfile) or (storage is StorageProfile.SHARED and local is not None):
            raise PayloadLedgerError("Expected a payload storage profile")
        self._local = local
        self._stop = stop
        self._scope = scope
        self._original = self
        self._pid = os.getpid()
        self._thread = current_thread()
        self._permit: Issuance | None = None
        self._unconfirmed: Issuance | None = None
        self._outcome: DefinitiveOutcome | None = None
        self._unsent: CertifiedUnsent | None = None
        self._joined: JoinedIssuer | None = None
        self._busy = False
        self._started = False
        self._sent = False
        self._remaining = scope.batch_limit
        nonce = uuid4().hex
        executor_id = _current_local_executor(nonce) if storage is StorageProfile.LOCAL else nonce
        with durable_transaction(
            scope.db, transaction=scope.transaction, confirm=lambda conn: issuance.confirm_epoch_on(conn, epoch)
        ) as conn:
            epoch = issuance.open_epoch_on(conn, scope.binding, epoch_id=epoch_id, executor_id=executor_id, storage=storage.value)
        self._epoch = epoch

    @property
    def epoch(self) -> PurgeEpoch:
        return self._epoch

    @property
    def unconfirmed(self) -> Issuance | None:
        """Recovery identity only. This permit is never dispatchable."""
        return self._unconfirmed

    def _allow_effect(self) -> None:
        _require_exclusive(self._scope)
        if self._stop is not None and self._stop.is_set():
            raise EffectStopped("Payload dispatch stopped")

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        _require_owner(self)
        self._allow_effect()
        if self._busy or self._joined is not None:
            raise PayloadLedgerError("Payload executor busy or already joined")
        self._busy = True
        try:
            yield
        finally:
            self._busy = False

    def issue(self, reservation: Reservation, *, issuance_id: str) -> Issuance:
        with self._exclusive():
            if not isinstance(reservation, Reservation) or reservation.epoch != self.epoch:
                raise PayloadLedgerError("Expected the original executor's exact reservation")
            return self._record(reservation, issuance_id, previous=None)

    def retry(self, outcome: DefinitiveOutcome, *, disposition_id: str, issuance_id: str) -> Issuance:
        """Retire a definite failure and replace its permit in one decision."""
        with self._exclusive():
            if outcome is not self._outcome or not isinstance(outcome, DefinitiveOutcome) or outcome.state is not PayloadPermitState.FAILED:
                raise PayloadLedgerError("Expected this executor's definitive failed request")
            outcome.require_definitive()
            return self._record(outcome.issuance.reservation, issuance_id, previous=(outcome, disposition_id))

    def _record(self, reservation: Reservation, issuance_id: str, *, previous: tuple[DefinitiveOutcome, str] | None) -> Issuance:
        if self._remaining == 0 or self._unconfirmed is not None:
            raise PayloadLedgerError("Payload issuance budget exhausted or prior commit unknown")
        scope = self._scope
        permit: Issuance | None = None

        def confirm(conn: Connection) -> bool:
            # The COMMIT itself can have waited on a standby named since the first check.
            require_removal_route(conn)
            if permit is None or not issuance.confirm_issuance_on(conn, permit):
                return False
            if previous is None:
                return True
            prior, disposition_id = previous
            return issuance.confirm_disposition_on(conn, prior.issuance, state=prior.state, disposition_id=disposition_id)

        with durable_transaction(scope.db, transaction=scope.transaction, confirm=confirm) as conn:
            require_removal_route(conn)
            if previous is None:
                permit = issuance.issue_on(conn, scope.binding, reservation, issuance_id=issuance_id)
            else:
                prior, disposition_id = previous
                permit = issuance.retry_on(conn, scope.binding, prior, disposition_id=disposition_id, issuance_id=issuance_id)
            if permit.reservation != reservation or permit.issuance_id != issuance_id:
                raise PayloadLedgerError("Expected an exact payload issuance")
            # Retain the identity before COMMIT or readback can be interrupted.
            # Even UNSENT requires an independent check that it committed.
            self._unconfirmed = permit
        self._permit = permit
        self._remaining -= 1
        self._started = self._sent = False
        self._outcome = None
        self._unconfirmed = None
        return permit

    def join(self) -> JoinedIssuer:
        """Stop the synchronous issuer permanently, even after its cutoff."""
        _require_owner(self)
        if self._busy or self._joined is not None:
            raise PayloadLedgerError("Payload executor busy or already joined")
        self._joined = JoinedIssuer(self.epoch, self)
        return self._joined

    def _confirm_active(self, scope: ArbitrationScope, permit: Issuance, *, for_dispatch: bool) -> None:
        # A paused executor can outlive its initial readback. Confirm the
        # outstanding request in the bounded phase and release all DB locks
        # before any effect. A historical permit cannot pass this read.
        confirm = issuance.confirm_issuance_on if for_dispatch else issuance.confirm_pending_on
        with durable_transaction(scope.db, transaction=scope.transaction, confirm=lambda conn: confirm(conn, permit)) as conn:
            if for_dispatch:
                require_removal_route(conn)
        _require_exclusive(scope)

    def certify_unsent(self, permit: Issuance, *, disposition_scope: ArbitrationScope | None = None) -> CertifiedUnsent:
        """Allow a fresh, exact authority scope for readback after joining."""
        _require_owner(self)
        if self._joined is None or self._busy or not isinstance(permit, Issuance):
            raise PayloadLedgerError("Payload executor must be joined first")
        if permit is not self._unconfirmed and (permit is not self._permit or self._sent):
            raise PayloadLedgerError("Cannot certify a dispatched or foreign permit unsent")
        scope = self._scope if disposition_scope is None else disposition_scope
        _require_exclusive(scope)
        if scope.db.engine is not self._scope.db.engine or scope.binding != self.epoch.binding:
            raise PayloadBindingError("Expected the original payload authority and binding")
        # Quarantine bars dispatch, but never hides a committed outstanding
        # permit from its joined issuer. A transfer bars both operations.
        self._confirm_active(scope, permit, for_dispatch=False)
        if permit is self._unconfirmed:
            self._permit = permit
            self._unconfirmed = None
            self._sent = False
            self._outcome = None
        if self._unsent is None:
            self._unsent = CertifiedUnsent(permit, self)
        return self._unsent

    def dispatch(self, permit: Issuance) -> DefinitiveOutcome:
        """Use the original confirmed permit at most once on this thread."""
        with self._exclusive():
            if not isinstance(permit, Issuance) or permit is not self._permit or self._unconfirmed is not None or self._started:
                raise PayloadLedgerError("Expected this executor's unused, confirmed payload issuance")
            self._started = True
            self._confirm_active(self._scope, permit, for_dispatch=True)
            key = permit.reservation.member.sha256
            binding = self._scope.binding
            storage = StorageProfile(self.epoch.storage)
            try:
                with _root(binding) as root_fd:
                    verifier = None
                    if storage is StorageProfile.SHARED:
                        verifier = _shared_verifier(root_fd)
                    else:
                        _require_local(self._scope, root_fd, self._local)

                    # A missing directory is not an unlink result. Establish
                    # only the pinned shard needed for this exact operation.
                    try:
                        os.stat(key[:2], dir_fd=root_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        # An independent writer can create the same shard.
                        _check_root(root_fd, binding)
                        self._allow_effect()
                        with suppress(FileExistsError):
                            os.mkdir(key[:2], mode=0o700, dir_fd=root_fd)
                        os.fsync(root_fd)
                    with _shard(root_fd, key[:2]) as shard_fd:
                        size = _target_size(shard_fd, key)
                        _check_root(root_fd, binding)
                        _check_shard(root_fd, key, shard_fd)
                        _require_owner(self)
                        self._allow_effect()
                        error = None
                        # From this point even interruption cannot certify
                        # the request unsent. Never retry this syscall here.
                        self._sent = True
                        try:
                            os.unlink(key, dir_fd=shard_fd)
                        except OSError as exc:
                            if exc.errno not in (errno.ENOENT, errno.EACCES, errno.EPERM, errno.EROFS):
                                raise
                            error = exc.errno
                        else:
                            os.fsync(shard_fd)
                        if storage is StorageProfile.SHARED:
                            if verifier is None:
                                raise EffectUnresolved(permit)
                            proof = verifier(permit, error)
                            if (
                                not isinstance(proof, _SharedDisposition)
                                or proof.issuance != permit
                                or proof.errno != error
                                or proof.requests_drained is not True
                                or (error is None and proof.removal_durable is not True)
                            ):
                                raise EffectUnresolved(permit)
            except EffectUnresolved:
                raise
            except (OSError, PayloadLedgerError, IntegrityError) as exc:
                if self._sent:
                    raise EffectUnresolved(permit) from exc
                raise

            if error is None:
                state = PayloadPermitState.REMOVED
            elif error == errno.ENOENT:
                state = PayloadPermitState.LOGICAL if storage is StorageProfile.SHARED else PayloadPermitState.ABSENT
            else:
                state = PayloadPermitState.FAILED
            self._outcome = DefinitiveOutcome(
                issuance=permit,
                state=state,
                storage=storage,
                physical_removals=int(error is None),
                removed_bytes=size if error is None else 0,
                errno=error,
                _issuer=self,
            )
            return self._outcome
