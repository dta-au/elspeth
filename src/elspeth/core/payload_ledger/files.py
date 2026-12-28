"""Verify private payload files outside the caller's database transactions."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from enum import Enum
from pathlib import Path
from time import sleep
from uuid import uuid4

from elspeth.contracts.errors import PayloadNotYetVisibleError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError, _check_digest
from elspeth.contracts.payload_policy import ReopenPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import (
    IDENTITY_RECORD_NAME,
    PayloadProvisioningError,
    _matches_record,
    _open_root,
    _owned_fd,
    _RootIdentity,
)

_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CHUNK_BYTES = 64 * 1024


class MissKind(Enum):
    MISSING = "missing"
    VISIBILITY = "visibility"


class MissingPayloadError(IntegrityError):
    """A registered local file was absent after bounded reopens."""


class PayloadUnavailableError(PayloadLedgerError):
    """An operational failure or temporary visibility delay."""

    def __init__(self, message: str, *, unseen_digest: str | None = None) -> None:
        self.file_failure: str | None = None
        self.unseen_digest = unseen_digest
        super().__init__(message)


def _verify_identity(root_fd: int, binding: PayloadBinding) -> None:
    expected = _RootIdentity(binding.store_id, binding.namespace, binding.root_id).record_bytes()
    try:
        fd = os.open(IDENTITY_RECORD_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=root_fd)
        with _owned_fd(fd):
            if not _matches_record(fd, expected):
                raise PayloadBindingError("payload root identity differs from the binding")
    except OSError as exc:
        raise PayloadBindingError("cannot verify payload root identity") from exc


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
            raise IntegrityError("Unexpected payload entry type", file_failure=None if directory else "damaged") from exc
        raise


def _regular_file(fd: int, *, canonical: bool = False) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise IntegrityError("Expected a single regular payload file", file_failure="damaged")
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
        raise IntegrityError("Payload file type changed during verification", file_failure="damaged")
    if not os.path.samestat(verified, current):
        return False
    if verified.st_nlink != 1:
        raise IntegrityError("Payload link changed during verification", file_failure="damaged")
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
        raise IntegrityError("Payload file differs from the acquired digest", file_failure="damaged")
    return bytes(payload) if collect else None


class _LookupMiss(Exception):
    def __init__(self, kind: MissKind) -> None:
        self.kind = kind
        super().__init__("Payload name lookup exhausted")


class _ReopenBudget:
    """Share one count of reopens and one sum of pauses across both sides of a replace.

    The time that the reads themselves take is not limited: on slow storage a
    large payload that is installed again meanwhile is still found.
    """

    def __init__(self, policy: ReopenPolicy) -> None:
        self.policy = policy
        self.pauses = policy.budget_seconds
        self.reopens = 0
        self.visibility = policy.shared

    def retry(self, failure: OSError | PayloadUnavailableError) -> None:
        if self.pauses <= 0:
            raise _LookupMiss(MissKind.VISIBILITY) from failure
        if self.reopens == self.policy.max_reopens:
            raise _LookupMiss(MissKind.VISIBILITY if self.visibility else MissKind.MISSING) from failure
        if self.policy.retry_seconds:
            pause = min(self.pauses, self.policy.retry_seconds)
            sleep(pause)
            self.pauses -= pause
            if self.pauses <= 0:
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
    initial_shard: int | None = None,
    allow_absent: bool = False,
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
                if initial_shard is None:
                    shard_fd = _open_entry(root_fd, key[:2], directory=True)
                    stack.enter_context(_owned_fd(shard_fd))
                    _check_directory(shard_fd)
                else:
                    shard_fd = initial_shard
                    initial_shard = None
                try:
                    fd = _open_entry(shard_fd, key)
                except FileNotFoundError:
                    # Only the initial name lookup can establish no orphan.
                    if allow_absent:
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
        allow_absent = False
        budget.retry(failure)


def read(binding: PayloadBinding, key: str, *, policy: ReopenPolicy, max_bytes: int | None = None, collect: bool = True) -> bytes | None:
    _check_digest(key)
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0 or not collect):
        raise ValueError("Expected a nonnegative integer payload bound")
    with _bound_root(binding, policy) as root_fd:
        try:
            return _canonical(root_fd, key, _ReopenBudget(policy), collect=collect, max_bytes=max_bytes)
        except _LookupMiss as exc:
            failure = "missing" if isinstance(exc.__cause__, FileNotFoundError) and exc.__cause__.filename in (key[:2], key) else None
            if exc.kind is MissKind.MISSING:
                raise MissingPayloadError("Registered payload absent from the local store", file_failure=failure) from exc
            error = PayloadUnavailableError(PayloadNotYetVisibleError.message, unseen_digest=key)
            error.file_failure = failure
            raise error from exc


def install(binding: PayloadBinding, key: str, content: bytes, *, policy: ReopenPolicy) -> None:
    _check_digest(key)
    if type(content) is not bytes or hashlib.sha256(content).hexdigest() != key:
        raise IntegrityError("Supplied payload differs from its digest")
    with _bound_root(binding, policy) as root_fd:
        _install(root_fd, binding, key, content, policy)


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


def _install(root_fd: int, binding: PayloadBinding, key: str, content: bytes, policy: ReopenPolicy) -> None:
    with suppress(FileExistsError):
        os.mkdir(key[:2], 0o700, dir_fd=root_fd)
    budget = _ReopenBudget(policy)
    while True:
        try:
            shard_fd = _open_entry(root_fd, key[:2], directory=True)
            break
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ESTALE):
                raise
            try:
                budget.retry(exc)
            except _LookupMiss as miss:
                raise PayloadUnavailableError("Cannot open the payload shard") from miss
    with _owned_fd(shard_fd):
        _check_directory(shard_fd)
        try:
            os.stat(key, dir_fd=shard_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            try:
                _canonical(root_fd, key, budget, durable=True, initial_shard=shard_fd)
            except _LookupMiss as exc:
                raise PayloadUnavailableError("Cannot verify the existing payload") from exc
            return
        temp_name = f".{key}.{uuid4().hex}.tmp"
        written = _write_temp(shard_fd, temp_name, content)
        temp_fd = _open_entry(shard_fd, temp_name)
        with _owned_fd(temp_fd):
            if not os.path.samestat(written, _regular_file(temp_fd)):
                raise IntegrityError("Payload temp changed after writing")
            _verify_bytes(temp_fd, key)
            try:
                _canonical(root_fd, key, budget, initial_shard=shard_fd, allow_absent=True)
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
