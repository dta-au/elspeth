"""Optional file coordination for one bound payload root."""

from __future__ import annotations

import errno
import math
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
from time import monotonic, sleep

from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadBindingError, PayloadLedgerError
from elspeth.core.payload_ledger.provisioning import IDENTITY_RECORD_NAME, _open_root, _owned_fd, _RootIdentity

LOCK_NAME = ".elspeth-payload.lock"
_active = ContextVar[bool]("payload_liveness_active", default=False)


class NestedAcquisitionError(PayloadLedgerError):
    """An acquisition is already active in this context."""


class LockMode(Enum):
    SHARED = auto()
    EXCLUSIVE = auto()


class AdvisoryFallback(Enum):
    OPEN = auto()
    FLOCK = auto()
    TIMEOUT = auto()


@dataclass(frozen=True, slots=True)
class LockReport:
    """Acquisition progress at entry. Any fallback means proceed DB-only."""

    mode: LockMode
    attempts: int
    wait_seconds: float
    fallback: AdvisoryFallback | None


def _verify_identity(root_fd: int, binding: PayloadBinding) -> None:
    expected = _RootIdentity(binding.store_id, binding.namespace, binding.root_id).record_bytes()
    try:
        fd = os.open(IDENTITY_RECORD_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=root_fd)
        with _owned_fd(fd):
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PayloadBindingError("payload root identity is not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as record:
                if record.read(len(expected) + 1) != expected:
                    raise PayloadBindingError("payload root identity differs from the binding")
    except OSError as exc:
        raise PayloadBindingError("cannot verify payload root identity") from exc


def _attempt_lock(stack: ExitStack, root_fd: int, mode: LockMode, budget_seconds: float, retry_seconds: float) -> LockReport:
    start = monotonic()
    attempts = 0

    def report(fallback: AdvisoryFallback | None) -> LockReport:
        return LockReport(mode, attempts, monotonic() - start, fallback)

    try:
        import fcntl
    except ImportError:
        return report(AdvisoryFallback.FLOCK)
    try:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        fd = os.open(LOCK_NAME, flags, 0o600, dir_fd=root_fd)
        stack.enter_context(_owned_fd(fd))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return report(AdvisoryFallback.OPEN)
    except OSError:
        return report(AdvisoryFallback.OPEN)

    operation = fcntl.LOCK_SH if mode is LockMode.SHARED else fcntl.LOCK_EX
    deadline = start + budget_seconds
    while True:
        attempts += 1
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return report(AdvisoryFallback.FLOCK)
        else:
            return report(None)
        remaining = deadline - monotonic()
        if remaining <= 0:
            return report(AdvisoryFallback.TIMEOUT)
        sleep(min(remaining, retry_seconds))
        if monotonic() >= deadline:
            return report(AdvisoryFallback.TIMEOUT)


@contextmanager
def liveness_lock(binding: PayloadBinding, mode: LockMode, *, budget_seconds: float, retry_seconds: float = 0.01) -> Iterator[LockReport]:
    """Wrap a complete acquisition (SHARED) or one batch (EXCLUSIVE). Omit for held reads.

    Finish any hint transaction first. Supply the remaining advisory budget
    (zero allows one immediate try). Enter before cache lookup, checkout and
    run, holder, namespace, digest or session locks. Finish all DB phases,
    including the normal binding recheck, before leaving. Closing the private
    descriptor releases the flock and leaves the same inode for the next user.
    """
    if _active.get():
        raise NestedAcquisitionError("nested payload acquisition")
    if not isinstance(binding, PayloadBinding):
        raise PayloadBindingError("expected a payload binding")
    if not isinstance(mode, LockMode):
        raise PayloadLedgerError("expected a payload lock mode")
    try:
        if type(budget_seconds) not in (int, float) or not math.isfinite(budget_seconds) or budget_seconds < 0:
            raise PayloadLedgerError("expected a finite nonnegative lock budget")
        if type(retry_seconds) not in (int, float) or not math.isfinite(retry_seconds) or retry_seconds <= 0:
            raise PayloadLedgerError("expected a finite positive lock retry interval")
    except OverflowError as exc:
        raise PayloadLedgerError("lock interval exceeds the floating-point range") from exc

    token = _active.set(True)
    try:
        root_fd = _open_root(binding.root)
        with _owned_fd(root_fd), ExitStack() as stack:
            _verify_identity(root_fd, binding)
            result = _attempt_lock(stack, root_fd, mode, budget_seconds, retry_seconds)
            if result.fallback is not None:
                stack.close()
            yield result
    finally:
        _active.reset(token)
