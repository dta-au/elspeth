"""Local liveness lock tests. Production wiring is separate."""

import errno
import fcntl
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import liveness, provisioning
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.liveness import AdvisoryFallback, LockMode, NestedAcquisitionError, liveness_lock
from tests.unit.core.payload_ledger.provisioning_cases import assert_ready, lock_bytes

LOCK = ".elspeth-payload.lock"


@pytest.fixture
def binding(tmp_path: Path) -> PayloadBinding:
    root = tmp_path / "payloads"
    root.mkdir()
    store_id, root_id = "1" * 32, "2" * 32
    (root / ".elspeth-payload-identity").write_bytes(
        f"elspeth-payload-store-identity 1\nstore_id {store_id}\nnamespace parent\nroot_id {root_id}\n".encode()
    )
    (root / LOCK).write_bytes(lock_bytes(store_id, root_id))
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
        (binding.root / LOCK).unlink()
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
    (binding.root / LOCK).unlink()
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
    (binding.root / LOCK).unlink()
    (binding.root / LOCK).mkdir()
    with liveness_lock(binding, LockMode.EXCLUSIVE, budget_seconds=1) as result:
        assert result.fallback is AdvisoryFallback.OPEN
        assert result.attempts == 0
        assert result.wait_seconds >= 0


def test_linked_identity_is_refused_before_lock_attempt(binding: PayloadBinding) -> None:
    binding.root.with_name("second").hardlink_to(binding.root / ".elspeth-payload-identity")
    with patch.object(liveness, "_attempt_lock") as attempt:
        with pytest.raises(PayloadBindingError), liveness_lock(binding, LockMode.SHARED, budget_seconds=0):
            pytest.fail("entered with a multiply-linked identity")
        attempt.assert_not_called()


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


@pytest.mark.parametrize(("setup", "remaining"), [(0.125, 0.125), (0.375, 0.0)])
def test_identity_check_uses_the_same_advisory_budget(binding: PayloadBinding, setup: float, remaining: float) -> None:
    now = 10.0
    verify = liveness._verify_identity
    waits: list[float] = []

    def check(fd: int, target: PayloadBinding) -> None:
        nonlocal now
        verify(fd, target)
        now += setup

    def advance(seconds: float) -> None:
        nonlocal now
        waits.append(seconds)
        now += seconds

    with (
        patch.object(liveness, "monotonic", lambda: now),
        patch.object(liveness, "_verify_identity", check),
        patch.object(liveness, "sleep", advance),
        patch.object(fcntl, "flock", side_effect=BlockingIOError(errno.EAGAIN, "busy")),
        liveness_lock(binding, LockMode.SHARED, budget_seconds=0.25, retry_seconds=0.5) as result,
    ):
        assert result.fallback is AdvisoryFallback.TIMEOUT
        assert result.attempts == 1
        assert waits == ([remaining] if remaining else [])


def test_stable_inode(binding: PayloadBinding) -> None:
    """Check repeated entries preserve an open inode and its contents, without claiming crash durability."""
    path = binding.root / LOCK
    expected = lock_bytes(binding.store_id, binding.root_id)
    with path.open("rb") as original:
        for mode in LockMode:
            with liveness_lock(binding, mode, budget_seconds=0) as result:
                assert result.fallback is None
                assert os.path.samestat(os.fstat(original.fileno()), path.stat())
            assert os.path.samestat(os.fstat(original.fileno()), path.stat())
            assert path.read_bytes() == expected


@pytest.mark.parametrize("contents", [None, b"", b"marker", lock_bytes()])
def test_missing_or_wrong_lock_falls_back_without_creation_or_mutation(binding: PayloadBinding, contents: bytes | None) -> None:
    path = binding.root / LOCK
    if contents is None:
        path.unlink()
    else:
        path.write_bytes(contents)
    with patch.object(fcntl, "flock") as flock, liveness_lock(binding, LockMode.EXCLUSIVE, budget_seconds=0) as result:
        assert result.fallback is AdvisoryFallback.OPEN
        assert result.attempts == 0
        flock.assert_not_called()
    if contents is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == contents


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


def test_binding_twin_refused_before_open(tmp_path: Path) -> None:
    """Check nominal refusal on a READY root before open, without claiming a live DB recheck."""
    root = tmp_path / "payloads"
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        ready = provisioning.provision_payload_root(db, root)
        assert_ready(db, root, ready)
        original = (root / LOCK).stat()
        twin = SimpleNamespace(store_id=ready.store_id, namespace=ready.namespace, root_id=ready.root_id, root=ready.root)
        with patch.object(liveness, "_open_root", wraps=provisioning._open_root) as opened:
            with pytest.raises(PayloadBindingError), liveness_lock(cast(PayloadBinding, twin), LockMode.SHARED, budget_seconds=0):
                pytest.fail("entered with a binding twin")
            opened.assert_not_called()
        assert os.path.samestat(original, (root / LOCK).stat())


def test_invalid_mode_refused_before_open(binding: PayloadBinding) -> None:
    """Check typed refusal of a mode name before open, without exercising flock."""
    with patch.object(liveness, "_open_root", wraps=provisioning._open_root) as opened:
        with pytest.raises(PayloadLedgerError), liveness_lock(binding, cast(LockMode, "SHARED"), budget_seconds=0):
            pytest.fail("entered with a mode name")
        opened.assert_not_called()


@pytest.mark.parametrize(
    ("budget", "retry"),
    [
        pytest.param(True, 1, id="budget-bool"),
        pytest.param("1", 1, id="budget-str"),
        pytest.param(float("nan"), 1, id="budget-nan"),
        pytest.param(float("inf"), 1, id="budget-inf"),
        pytest.param(-1, 1, id="budget-negative"),
        pytest.param(10**400, 1, id="budget-overflow"),
        pytest.param(0, True, id="retry-bool"),
        pytest.param(0, "1", id="retry-str"),
        pytest.param(0, float("nan"), id="retry-nan"),
        pytest.param(0, float("inf"), id="retry-inf"),
        pytest.param(0, -1, id="retry-negative"),
        pytest.param(0, 0, id="retry-zero"),
        pytest.param(0, 10**400, id="retry-overflow"),
    ],
)
def test_invalid_intervals_refused_before_open(binding: PayloadBinding, budget: object, retry: object) -> None:
    """Check typed interval refusal before open, without measuring wait time."""
    with patch.object(liveness, "_open_root", wraps=provisioning._open_root) as opened:
        with (
            pytest.raises(PayloadLedgerError),
            liveness_lock(binding, LockMode.SHARED, budget_seconds=cast(float, budget), retry_seconds=cast(float, retry)),
        ):
            pytest.fail("entered with invalid lock timing")
        opened.assert_not_called()


def test_integer_intervals(binding: PayloadBinding) -> None:
    """Check zero budget and a positive integer retry on first success, without timing a retry."""
    with liveness_lock(binding, LockMode.SHARED, budget_seconds=0, retry_seconds=1) as result:
        assert result.fallback is None
        assert result.attempts == 1


@pytest.mark.parametrize("target_kind", ["dangling", "regular", "provisioned"])
def test_symlink_lock_open_fallback(binding: PayloadBinding, target_kind: str) -> None:
    """Check local OPEN fallback and target preservation, without testing concurrent replacement."""
    target = binding.root.with_name("target")
    lock = binding.root / LOCK
    if target_kind == "provisioned":
        lock.rename(target)
    else:
        lock.unlink()
        if target_kind == "regular":
            target.write_bytes(b"marker")
    original = target.stat() if target_kind != "dangling" else None
    lock.symlink_to(target)
    with patch.object(fcntl, "flock", wraps=fcntl.flock) as flock, liveness_lock(binding, LockMode.SHARED, budget_seconds=0) as result:
        assert result.fallback is AdvisoryFallback.OPEN
        assert result.attempts == 0
        flock.assert_not_called()
    if original is not None:
        assert os.path.samestat(original, target.stat())
        assert target.read_bytes() == (lock_bytes(binding.store_id, binding.root_id) if target_kind == "provisioned" else b"marker")
    else:
        assert not target.exists()


def test_hard_link_lock_open_fallback(binding: PayloadBinding) -> None:
    """Check local OPEN fallback for a two-link inode, without exercising DB work."""
    lock = binding.root / LOCK
    binding.root.with_name("second").hardlink_to(lock)
    assert lock.stat().st_nlink == 2
    with liveness_lock(binding, LockMode.SHARED, budget_seconds=0) as result:
        assert result.fallback is AdvisoryFallback.OPEN
        assert result.attempts == 0
