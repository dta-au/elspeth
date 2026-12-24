"""Private byte effects for the payload ledger.

The caller checks ownership and commits PENDING before byte work, then
rechecks authority, receipt and discrepancy version at seal. Held reads
require a current verified hold. Nothing here opens a database or grants a
usable reference. Failed writes leave the exact registered temp for cleanup
only after a committed invalidation or terminal disposition.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from elspeth.contracts.errors import PayloadNotYetVisibleError
from elspeth.contracts.payload_admission import AcquiredMember, PendingAttempt, VerifiedMember
from elspeth.contracts.payload_identity import PayloadAttemptError, PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.liveness import _verify_identity
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError, _open_root, _owned_fd

_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CHUNK_BYTES = 64 * 1024


class MissKind(Enum):
    MISSING = "missing"
    VISIBILITY = "visibility"


@dataclass(frozen=True, slots=True, kw_only=True)
class PayloadObservation:
    """Proposed discrepancy identity. Only the caller can durably record it."""

    binding: PayloadBinding
    sha256: str
    incarnation: int
    byte_receipt: str
    attempt_id: str
    temp_id: str | None
    quarantine_ids: tuple[str, ...]
    kind: MissKind
    event_id: str = field(default_factory=lambda: uuid4().hex, init=False)


class MissingPayloadError(IntegrityError):
    """A cache-independent receipt lookup exhausted its reopens on ENOENT."""

    def __init__(self, observation: PayloadObservation) -> None:
        self.observation = observation
        super().__init__("Receipted payload absent from the local store")


class PayloadUnavailableError(PayloadLedgerError):
    """A visibility observation or an operational failure without absence evidence."""

    def __init__(self, message: str, observation: PayloadObservation | None = None) -> None:
        self.observation = observation
        super().__init__(message)


def _check_directory(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise IntegrityError("Expected a private payload directory")


def _check_root(root_fd: int, binding: PayloadBinding) -> None:
    _check_directory(root_fd)
    if not os.path.samestat(os.fstat(root_fd), binding.root.lstat()):
        raise PayloadBindingError("Payload root changed during verification")
    _verify_identity(root_fd, binding)


@contextmanager
def _bound_root(binding: PayloadBinding, policy: ReopenPolicy) -> Iterator[int]:
    if not isinstance(binding, PayloadBinding) or not isinstance(binding.root, Path) or not binding.root.is_absolute():
        raise PayloadBindingError("Expected a bound payload root")
    if not isinstance(policy, ReopenPolicy):
        raise PayloadLedgerError("Expected an explicit payload lookup policy")
    try:
        root_fd = _open_root(binding.root)
    except PayloadProvisioningError as exc:
        raise PayloadBindingError("Cannot open the bound payload root") from exc
    try:
        with _owned_fd(root_fd):
            _check_root(root_fd, binding)
            yield root_fd
            _check_root(root_fd, binding)
    except OSError as exc:
        raise PayloadUnavailableError("Payload filesystem operation failed") from exc


def _open_entry(parent_fd: int, name: str, *, directory: bool = False) -> int:
    flags = _READ_FLAGS | os.O_DIRECTORY if directory else _READ_FLAGS
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
            raise IntegrityError("Unexpected payload entry type") from exc
        raise


def _regular_file(fd: int, *, canonical: bool = False) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise IntegrityError("Expected a single regular payload file")
    if info.st_nlink == 0 and not canonical:
        raise PayloadUnavailableError("Payload entry was replaced during open")
    # A canonical descriptor can lose its name between open and fstat.
    # Verify its bytes anyway. Only a verified, still-named inode can win.
    return info


def _still_verified(parent: int, name: str, verified: os.stat_result) -> bool:
    """Whether the name still holds exactly the file whose bytes were verified.

    False means the verification proves nothing about the name as it is now,
    and the caller verifies again: another file took the name, or the same
    file changed its size or its times. What changed it does not matter, an
    identical install, a refreshed time or a copy. Only the bytes of an
    unchanged file decide, so a file with other bytes is still refused by
    its hash.
    """
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
        raise IntegrityError("Payload file type changed during verification")
    if not os.path.samestat(verified, current):
        return False
    if verified.st_nlink != 1:
        raise IntegrityError("Payload link changed during verification")
    return (verified.st_size, verified.st_mtime_ns, verified.st_ctime_ns) == (current.st_size, current.st_mtime_ns, current.st_ctime_ns)


def _check_shard(root_fd: int, key: str, shard_fd: int) -> None:
    if not os.path.samestat(os.fstat(shard_fd), os.stat(key[:2], dir_fd=root_fd, follow_symlinks=False)):
        raise IntegrityError("Payload shard changed during verification")


def _verify_bytes(fd: int, sha256: str, *, collect: bool = False, max_bytes: int | None = None) -> bytes | None:
    """Read the descriptor itself. A buffered file could prefetch beyond the cap."""
    digest = hashlib.sha256()
    payload = bytearray()
    while True:
        count = _CHUNK_BYTES if max_bytes is None else min(_CHUNK_BYTES, max_bytes + 1 - len(payload))
        chunk = os.read(fd, count)
        if not chunk:
            break
        if collect:
            payload.extend(chunk)
            if max_bytes is not None and len(payload) > max_bytes:
                return None
        digest.update(chunk)
    if digest.hexdigest() != sha256:
        raise IntegrityError("Payload file differs from the acquired digest")
    return bytes(payload) if collect else None


class _LookupMiss(Exception):
    def __init__(self, kind: MissKind) -> None:
        self.kind = kind
        super().__init__("Payload name lookup exhausted")


class _ReopenBudget:
    """Share one count and one deadline across both sides of a replace.

    The limits are for a name that keeps being replaced or stays invisible. The clock therefore
    starts at the first repeat, so a slow first verification does not use it up.
    """

    def __init__(self, policy: ReopenPolicy) -> None:
        self.policy = policy
        self.deadline: float | None = None
        self.reopens = 0
        self.visibility = policy.shared

    def retry(self, failure: OSError | PayloadUnavailableError) -> None:
        if self.deadline is None:
            self.deadline = monotonic() + self.policy.budget_seconds
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise _LookupMiss(MissKind.VISIBILITY) from failure
        if self.reopens == self.policy.max_reopens:
            raise _LookupMiss(MissKind.VISIBILITY if self.visibility else MissKind.MISSING) from failure
        if self.policy.retry_seconds:
            sleep(min(remaining, self.policy.retry_seconds))
        if monotonic() >= self.deadline:
            raise _LookupMiss(MissKind.VISIBILITY) from failure
        self.reopens += 1


def _canonical(
    root_fd: int,
    key: str,
    budget: _ReopenBudget,
    *,
    collect: bool = False,
    max_bytes: int | None = None,
    durable: bool = False,
    preinstall_shard: int | None = None,
) -> bytes | None:
    """Bound shard and file reopens together, and return only one complete read.

    A handle that went stale during the read, the sync or the check says that
    the file changed on the server, not that it is damaged. What was read is
    dropped and the next look starts from the first byte. A bounded read that
    stopped at its bound is an answer and is never repeated.
    """
    failure: OSError | PayloadUnavailableError
    while True:
        with ExitStack() as stack:
            try:
                if preinstall_shard is None:
                    shard_fd = _open_entry(root_fd, key[:2], directory=True)
                    stack.enter_context(_owned_fd(shard_fd))
                    _check_directory(shard_fd)
                else:
                    shard_fd = preinstall_shard
                try:
                    fd = _open_entry(shard_fd, key)
                except FileNotFoundError:
                    # Only the initial name lookup can establish no orphan.
                    if preinstall_shard is not None and budget.reopens == 0:
                        return None
                    raise
                stack.enter_context(_owned_fd(fd))
                original = _regular_file(fd, canonical=True)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESTALE):
                    raise
                budget.visibility = budget.visibility or exc.errno == errno.ESTALE
                failure = exc
            else:
                result, stopped = None, False
                try:
                    result = _verify_bytes(fd, key, collect=collect, max_bytes=max_bytes)
                    stopped = max_bytes is not None and result is None
                    if durable:
                        os.fsync(fd)
                        os.fsync(shard_fd)
                        os.fsync(root_fd)
                    _check_shard(root_fd, key, shard_fd)
                    if _still_verified(shard_fd, key, original):
                        return result
                    failure = PayloadUnavailableError("Concurrent payload installation")
                except OSError as exc:
                    if exc.errno != errno.ESTALE:
                        raise
                    failure = exc
                if stopped:
                    # The read stopped at its bound, so nothing was verified that could be read again.
                    raise PayloadUnavailableError("Payload replaced during held read") from failure
                # Discard the old bytes before collecting the replacement.
                del result
                budget.visibility = True
        budget.retry(failure)


def _read_receipted(
    root_fd: int,
    binding: PayloadBinding,
    member: AcquiredMember | VerifiedMember,
    *,
    attempt_id: str,
    policy: ReopenPolicy,
    collect: bool = False,
    max_bytes: int | None = None,
) -> bytes | None:
    if member.byte_receipt is None:
        raise PayloadAttemptError("Payload lookup requires a current receipt")
    try:
        return _canonical(root_fd, member.sha256, _ReopenBudget(policy), collect=collect, max_bytes=max_bytes)
    except _LookupMiss as exc:
        observation = PayloadObservation(
            binding=binding,
            sha256=member.sha256,
            incarnation=member.incarnation,
            byte_receipt=member.byte_receipt,
            attempt_id=attempt_id,
            temp_id=member.temp_id if isinstance(member, AcquiredMember) else None,
            quarantine_ids=member.quarantine_ids,
            kind=exc.kind,
        )
        if exc.kind is MissKind.MISSING:
            raise MissingPayloadError(observation) from exc
        raise PayloadUnavailableError(PayloadNotYetVisibleError.message, observation) from exc


def read_held(binding: PayloadBinding, member: VerifiedMember, *, policy: ReopenPolicy, max_bytes: int | None = None) -> bytes | None:
    """Read under the caller's live hold, preserving the bounded oversize outcome."""
    if not isinstance(member, VerifiedMember):
        raise PayloadAttemptError("Expected verified payload evidence")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("Expected a nonnegative integer payload bound")
    with _bound_root(binding, policy) as root_fd:
        return _read_receipted(root_fd, binding, member, attempt_id=member.attempt_id, policy=policy, collect=True, max_bytes=max_bytes)


def content_bytes(binding: PayloadBinding, sha256: str) -> int:
    """The size of a stored payload, to plan the work. It proves nothing. A file that cannot be seen counts as empty."""
    try:
        return os.stat(binding.root / sha256[:2] / sha256, follow_symlinks=False).st_size
    except OSError:
        return 0


def _check_acquisition(pending: PendingAttempt, member: AcquiredMember, content: bytes | None) -> None:
    if not isinstance(pending, PendingAttempt):
        raise PayloadAttemptError("Expected a pending payload attempt")
    pending.require_member(member)
    if (member.temp_id is None) != (content is None) or (content is not None and type(content) is not bytes):
        raise PayloadAttemptError("Supplied bytes must match a registered temporary file")
    if content is not None and hashlib.sha256(content).hexdigest() != member.sha256:
        raise IntegrityError("Supplied payload differs from the acquired digest")


def _write_temp(shard_fd: int, name: str, content: bytes) -> os.stat_result:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, 0o600, dir_fd=shard_fd)
    with _owned_fd(fd):
        view = memoryview(content)
        while view:
            count = os.write(fd, view)
            if count == 0:
                raise PayloadUnavailableError("Payload write made no progress")
            view = view[count:]
        os.fsync(fd)
        return _regular_file(fd)


def _install(root_fd: int, binding: PayloadBinding, member: AcquiredMember, content: bytes, policy: ReopenPolicy) -> None:
    key = member.sha256
    with suppress(FileExistsError):
        os.mkdir(key[:2], 0o700, dir_fd=root_fd)
    shard_fd = _open_entry(root_fd, key[:2], directory=True)
    with _owned_fd(shard_fd):
        _check_directory(shard_fd)
        temp_name = f".{key}.{member.temp_id}.tmp"
        written = _write_temp(shard_fd, temp_name, content)
        temp_fd = _open_entry(shard_fd, temp_name)
        with _owned_fd(temp_fd):
            if not os.path.samestat(written, _regular_file(temp_fd)):
                raise IntegrityError("Payload temp changed after writing")
            _verify_bytes(temp_fd, key)
            budget = _ReopenBudget(policy)
            try:
                _canonical(root_fd, key, budget, preinstall_shard=shard_fd)
            except _LookupMiss as exc:
                raise PayloadUnavailableError("Cannot verify the existing payload") from exc
            _check_root(root_fd, binding)
            _check_shard(root_fd, key, shard_fd)
            if not _still_verified(shard_fd, temp_name, written):
                raise IntegrityError("Payload temp changed after verification")
            os.replace(temp_name, key, src_dir_fd=shard_fd, dst_dir_fd=shard_fd)
    # A concurrent identical install can win. Verify and sync the current name.
    try:
        _canonical(root_fd, key, budget, durable=True)
    except _LookupMiss as exc:
        raise PayloadUnavailableError("Cannot verify the installed payload") from exc


def verify_member(
    binding: PayloadBinding,
    pending: PendingAttempt,
    member: AcquiredMember,
    *,
    policy: ReopenPolicy,
    content: bytes | None = None,
) -> VerifiedMember:
    """Install supplied bytes without a receipt, or verify the current receipt's bytes."""
    _check_acquisition(pending, member, content)
    receipt = member.byte_receipt
    with _bound_root(binding, policy) as root_fd:
        if receipt is None:
            if content is None or member.temp_id is None:
                raise PayloadAttemptError("Payload installation requires an exact temporary file and bytes")
            _install(root_fd, binding, member, content, policy)
            # A first install is named by its digest on every route, so that writers of the same new bytes agree.
            receipt = member.sha256 if member.incarnation == 1 else member.temp_id
        else:
            _read_receipted(root_fd, binding, member, attempt_id=pending.attempt_id, policy=policy)
    return VerifiedMember.for_attempt(pending, member, byte_receipt=receipt)


@dataclass(frozen=True, slots=True)
class VerifiedRepair:
    """The reinstalled member and its exact discrepancy and installation IDs."""

    verified: VerifiedMember
    original_event_id: str
    temp_id: str


def _check_reinstall(
    binding: PayloadBinding,
    pending: PendingAttempt,
    member: AcquiredMember,
    content: bytes,
    observation: PayloadObservation,
    kind: MissKind,
) -> str:
    """Match a fresh acquisition with bytes at hand to the recorded miss, and return the receipt that both name."""
    _check_acquisition(pending, member, content)
    if (
        not isinstance(observation, PayloadObservation)
        or observation.kind is not kind
        or observation.binding != binding
        or observation.sha256 != member.sha256
        or observation.incarnation != member.incarnation
        or member.byte_receipt is None
        or observation.byte_receipt != member.byte_receipt
        or observation.attempt_id == pending.attempt_id
        or member.temp_id is None
        or observation.temp_id == member.temp_id
    ):
        raise PayloadAttemptError("Payload reinstall requires a fresh acquisition for the exact recorded miss")
    return member.byte_receipt


def install_again(
    binding: PayloadBinding,
    pending: PendingAttempt,
    member: AcquiredMember,
    *,
    content: bytes,
    observation: PayloadObservation,
    policy: ReopenPolicy,
) -> VerifiedMember:
    """Store bytes at hand for a payload that storage has not shown yet.

    Nothing was contradicted, so there is no quarantine to link and no repair
    to record. The current receipt stays.
    """
    receipt = _check_reinstall(binding, pending, member, content, observation, MissKind.VISIBILITY)
    with _bound_root(binding, policy) as root_fd:
        _install(root_fd, binding, member, content, policy)
    return VerifiedMember.for_attempt(pending, member, byte_receipt=receipt)


def repair_member(
    binding: PayloadBinding,
    pending: PendingAttempt,
    member: AcquiredMember,
    *,
    content: bytes,
    observation: PayloadObservation,
    event_id: str,
    policy: ReopenPolicy,
) -> VerifiedRepair:
    """Reinstall only after a fresh admission links the committed discrepancy.

    The caller records and later links the repair evidence. Repair preserves
    the current receipt and never clears a quarantine.
    """
    receipt = _check_reinstall(binding, pending, member, content, observation, MissKind.MISSING)
    if (
        type(event_id) is not str
        or event_id != observation.event_id
        or member.temp_id is None
        or member.quarantine_ids != tuple(sorted((*observation.quarantine_ids, event_id)))
    ):
        raise PayloadAttemptError("Payload repair requires a fresh acquisition for the exact recorded discrepancy")
    with _bound_root(binding, policy) as root_fd:
        _install(root_fd, binding, member, content, policy)
    verified = VerifiedMember.for_attempt(pending, member, byte_receipt=receipt)
    return VerifiedRepair(verified, event_id, member.temp_id)
