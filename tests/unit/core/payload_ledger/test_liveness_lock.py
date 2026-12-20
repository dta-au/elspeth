"""Existence-level tests of the local primitive. Production wiring is separate."""

import errno
import fcntl
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.core.payload_ledger import liveness
from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadBindingError
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode, NestedAcquisitionError, liveness_lock

LOCK = ".elspeth-payload.lock"


@pytest.fixture
def binding(tmp_path: Path) -> PayloadBinding:
    root = tmp_path / "payloads"
    root.mkdir()
    store_id, root_id = "1" * 32, "2" * 32
    (root / ".elspeth-payload-identity").write_bytes(
        f"elspeth-payload-store-identity 1\nstore_id {store_id}\nnamespace parent\nroot_id {root_id}\n".encode()
    )
    return PayloadBinding(store_id, "parent", root_id, root)


@pytest.mark.parametrize("mode", list(LockMode))
def test_mode_and_scope(binding: PayloadBinding, mode: LockMode) -> None:
    """Check local sharing, exclusion and exceptional release, without inferring cross-host behavior."""
    with pytest.raises(RuntimeError, match="body failed"), liveness_lock(binding, mode, budget_seconds=0) as result:
        assert result.fallback is None
        with (binding.root / LOCK).open("r+b") as other:
            if mode is LockMode.SHARED:
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
            else:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise RuntimeError("body failed")
    with (binding.root / LOCK).open("r+b") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("fallback", [False, True])
def test_nested_entry_precedes_io(binding: PayloadBinding, fallback: bool) -> None:
    """Check same-context refusal even during fallback, without exercising caller caches or DB checkout."""
    if fallback:
        (binding.root / LOCK).mkdir()
    with liveness_lock(binding, LockMode.SHARED, budget_seconds=0) as result:
        assert (result.fallback is not None) is fallback
        with patch.object(liveness, "_open_root") as opened, patch.object(fcntl, "flock") as flock:
            with pytest.raises(NestedAcquisitionError), liveness_lock(binding, LockMode.EXCLUSIVE, budget_seconds=0):
                pytest.fail("entered nested scope")
            opened.assert_not_called()
            flock.assert_not_called()


@pytest.mark.parametrize("field", ["store_id", "namespace", "root_id"])
def test_identity_precedes_fallback(binding: PayloadBinding, field: str) -> None:
    """Check the complete filesystem identity before any optional open, independently of DB registration."""
    (binding.root / LOCK).mkdir()
    wrong = {
        "store_id": replace(binding, store_id="a" * 32),
        "namespace": replace(binding, namespace="alternate"),
        "root_id": replace(binding, root_id="a" * 32),
    }[field]
    with patch.object(liveness, "_attempt_lock") as attempt:
        with pytest.raises(PayloadBindingError), liveness_lock(wrong, LockMode.SHARED, budget_seconds=0):
            pytest.fail("entered with another identity")
        attempt.assert_not_called()


def test_open_failure(binding: PayloadBinding) -> None:
    """Check a real open error reports DB-only progress, without performing DB work."""
    (binding.root / LOCK).mkdir()
    with liveness_lock(binding, LockMode.EXCLUSIVE, budget_seconds=1) as result:
        assert result.fallback is AdvisoryFallback.OPEN
        assert result.attempts == 0
        assert result.wait_seconds >= 0


@pytest.mark.parametrize(("mode", "operation"), [(LockMode.SHARED, fcntl.LOCK_SH), (LockMode.EXCLUSIVE, fcntl.LOCK_EX)])
def test_flock_failure(binding: PayloadBinding, mode: LockMode, operation: int) -> None:
    """Check writable nonblocking attempts and error reporting, without measuring contention."""

    def unsupported(fd: int, flags: int) -> None:
        assert flags == operation | fcntl.LOCK_NB
        assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDWR
        raise OSError(errno.ENOTSUP, "unsupported")

    with patch.object(fcntl, "flock", unsupported), liveness_lock(binding, mode, budget_seconds=1) as result:
        assert result.fallback is AdvisoryFallback.FLOCK
        assert result.attempts == 1
        assert result.wait_seconds >= 0


@pytest.mark.parametrize("available", [False, True])
def test_monotonic_budget(binding: PayloadBinding, available: bool) -> None:
    """Check bounded retries against a synthetic monotonic clock, without measuring scheduler latency."""
    now = 10.0
    delays: list[float] = []

    def advance(seconds: float) -> None:
        nonlocal now
        delays.append(seconds)
        assert len(delays) <= 2
        now += seconds

    busy = BlockingIOError(errno.EAGAIN, "busy")
    with (
        patch.object(liveness, "monotonic", lambda: now),
        patch.object(liveness, "sleep", advance),
        patch.object(fcntl, "flock", side_effect=[busy, None if available else busy]),
        liveness_lock(binding, LockMode.EXCLUSIVE, budget_seconds=0.75, retry_seconds=0.5) as result,
    ):
        assert result.fallback is (None if available else AdvisoryFallback.TIMEOUT)
        assert result.attempts == 2
        assert delays == ([0.5] if available else [0.5, 0.25])
        assert result.wait_seconds == sum(delays)


def test_stable_inode(binding: PayloadBinding) -> None:
    """Check repeated entries preserve an open inode and its contents, without claiming crash durability."""
    path = binding.root / LOCK
    path.write_bytes(b"marker")
    with path.open("rb") as original:
        for mode in LockMode:
            with liveness_lock(binding, mode, budget_seconds=0) as result:
                assert result.fallback is None
                assert os.path.samestat(os.fstat(original.fileno()), path.stat())
            assert os.path.samestat(os.fstat(original.fileno()), path.stat())
            assert path.read_bytes() == b"marker"


def test_directory_capability(binding: PayloadBinding) -> None:
    """Check the lock follows the verified descriptor across a rename, without exercising later DB phases."""
    moved = binding.root.with_name("moved")
    verify = liveness._verify_identity

    def move_after_check(root_fd: int, expected: PayloadBinding) -> None:
        verify(root_fd, expected)
        binding.root.rename(moved)
        binding.root.mkdir()

    with patch.object(liveness, "_verify_identity", move_after_check), liveness_lock(binding, LockMode.SHARED, budget_seconds=0) as result:
        assert result.fallback is None
        assert (moved / LOCK).is_file()
        assert not (binding.root / LOCK).exists()
