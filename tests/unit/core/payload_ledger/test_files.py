"""Verified filesystem effects on already acquired payload members."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from time import sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from elspeth.contracts.payload_admission import AcquiredMember, ClaimRequest, PendingAttempt, VerifiedMember
from elspeth.contracts.payload_identity import PayloadAttemptError, PayloadAuthority, PayloadBinding, PayloadHolderKind
from elspeth.contracts.payload_policy import ReopenPolicy, RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAuditEventKind, payload_audit_events_table, payload_quarantine_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.attempts import claim_on, require_seal_on, seal_on
from elspeth.core.payload_ledger.authority import reserve_holder_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import provision_payload_root

DATA = b"known payload bytes"
KEY = hashlib.sha256(DATA).hexdigest()
LOCAL = ReopenPolicy(shared=False, max_reopens=2, retry_seconds=0, budget_seconds=1)
SHARED = replace(LOCAL, shared=True)


@dataclass(frozen=True)
class _Root:
    db: LandscapeDB
    binding: PayloadBinding
    authority: PayloadAuthority

    @property
    def path(self) -> Path:
        return self.binding.root / KEY[:2] / KEY

    def plant(self, content: bytes = DATA) -> None:
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        self.path.write_bytes(content)

    def claim(self, *, supplied: bool = True) -> PendingAttempt:
        with self.db.write_connection() as conn:
            return claim_on(conn, self.binding, self.authority, attempt_id=uuid4().hex, members=(ClaimRequest(KEY, supplied),))

    def pending(self, *, receipt: str | None = None, links: tuple[str, ...] = (), supplied: bool = True) -> PendingAttempt:
        acquired = AcquiredMember(KEY, 2, receipt, uuid4().hex if supplied else None, quarantine_ids=links)
        return PendingAttempt(self.authority, uuid4().hex, (acquired,))


@pytest.fixture
def root(tmp_path: Path) -> Iterator[_Root]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        binding = provision_payload_root(db, tmp_path / "payloads")
        with db.write_connection() as conn:
            authority = reserve_holder_on(
                conn,
                binding,
                kind=PayloadHolderKind.RUN,
                holder_id="owner",
                owner_id="worker",
                request_id="reservation",
                expires_at=read_landscape_decision_time(conn) + timedelta(hours=1),
            )
        yield _Root(db, binding, authority)


def _verify(root: _Root, pending: PendingAttempt) -> VerifiedMember:
    (member,) = pending.members
    return files.verify_member(root.binding, pending, member, content=DATA if member.temp_id else None, policy=LOCAL)


def _temp(root: _Root, pending: PendingAttempt) -> Path:
    return root.path.with_name(f".{KEY}.{pending.members[0].temp_id}.tmp")


def _held() -> VerifiedMember:
    return VerifiedMember(KEY, 2, "current", attempt_id=uuid4().hex, quarantine_ids=("original",))


def test_claim_install_seal_dedup_and_adopt(root: _Root) -> None:
    first, competing = root.claim(), root.claim()
    proof = _verify(root, first)
    # The first install of a digest carries the digest as its receipt, whichever writer installs it.
    assert proof.byte_receipt == KEY != first.members[0].temp_id
    assert proof.incarnation == 1 and proof.attempt_id == first.attempt_id
    with root.db.write_connection() as conn:
        sealed = seal_on(conn, root.binding, first, verified=(proof,))
        require_seal_on(conn, root.binding, sealed)
    competing_proof = _verify(root, competing)
    with root.db.write_connection() as conn:
        second = seal_on(conn, root.binding, competing, verified=(competing_proof,))
        assert second.members[0].byte_receipt == proof.byte_receipt
    assert root.path.read_bytes() == DATA
    original = root.path.stat()
    for supplied in (True, False):
        pending = root.claim(supplied=supplied)
        with patch.object(os, "replace") as replace_file:
            hit = _verify(root, pending)
            replace_file.assert_not_called()
        assert os.path.samestat(original, root.path.stat())
        assert hit.byte_receipt == proof.byte_receipt
        assert files.read_held(root.binding, hit, policy=LOCAL) == DATA
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, pending, verified=(hit,))


@pytest.mark.parametrize("orphan", [True, False])
def test_install_verifies_closed_temp_then_installed_bytes_and_syncs_directories(
    root: _Root, monkeypatch: pytest.MonkeyPatch, orphan: bool
) -> None:
    pending = root.pending()
    if orphan:
        root.plant()
    temp = _temp(root, pending)
    original_open, original_read, original_write = os.open, os.read, os.write
    sync, close, rename = os.fsync, os.close, os.replace
    events: list[str] = []
    writer: int | None = None
    installed = False

    def track_open(name: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        nonlocal writer
        if name in (KEY, temp.name):
            assert dir_fd is not None and os.path.samestat(os.fstat(dir_fd), root.path.parent.stat())
            assert flags & os.O_NOFOLLOW
        fd = original_open(name, flags, mode, dir_fd=dir_fd)
        if name == temp.name:
            if flags & os.O_CREAT:
                assert flags & os.O_EXCL and mode == 0o600 and writer is None
                writer = fd
                events.append("exclusive")
            else:
                assert writer is None and flags & os.O_ACCMODE == os.O_RDONLY
        return fd

    def track_close(fd: int) -> None:
        nonlocal writer
        close(fd)
        if fd == writer:
            events.append("writer closed")
            writer = None

    def short_write(fd: int, data: bytes) -> int:
        return original_write(fd, data[:3] if fd == writer else data)

    def short_read(fd: int, count: int) -> bytes:
        target = os.fstat(fd)
        if temp.exists() and os.path.samestat(target, temp.stat()):
            if not events or events[-1] != "temp read":
                events.append("temp read")
            return original_read(fd, min(3, count))
        if installed and os.path.samestat(target, root.path.stat()):
            if events[-1] != "canonical read":
                events.append("canonical read")
            return original_read(fd, min(3, count))
        return original_read(fd, count)

    def track_sync(fd: int) -> None:
        sync(fd)
        if fd == writer:
            events.append("temp sync")
        elif installed:
            target = os.fstat(fd)
            for path, label in ((root.path, "file sync"), (root.path.parent, "shard sync"), (root.binding.root, "root sync")):
                if os.path.samestat(target, path.stat()):
                    events.append(label)

    def track_install(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        nonlocal installed
        assert (src, dst) == (temp.name, KEY)
        assert src_dir_fd == dst_dir_fd
        assert os.path.samestat(os.fstat(src_dir_fd), root.path.parent.stat())
        assert temp.read_bytes() == DATA
        assert writer is None
        rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        installed = True
        events.append("install")

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "read", short_read)
    monkeypatch.setattr(os, "write", short_write)
    monkeypatch.setattr(os, "fsync", track_sync)
    monkeypatch.setattr(os, "replace", track_install)
    result = _verify(root, pending)
    assert events == [
        "exclusive",
        "temp sync",
        "writer closed",
        "temp read",
        "install",
        "canonical read",
        "file sync",
        "shard sync",
        "root sync",
    ]
    temp_id = pending.members[0].temp_id
    assert temp_id is not None
    assert result == VerifiedMember(KEY, 2, temp_id, attempt_id=pending.attempt_id, quarantine_ids=())
    assert root.path.read_bytes() == DATA and not temp.exists()


@pytest.mark.parametrize("stage", ["temp", "installed"])
def test_corruption_never_grants_evidence(root: _Root, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    root.plant()
    sync, rename = os.fsync, os.replace
    installs: list[str] = []

    def damage_after_sync(fd: int) -> None:
        sync(fd)
        if stage == "temp" and temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
            temp.write_bytes(b"X" * len(DATA))

    def damage_after_replace(src: str, dst: str, **kwargs: Any) -> None:
        rename(src, dst, **kwargs)
        installs.append(dst)
        if stage == "installed":
            root.path.write_bytes(b"X" * len(DATA))

    monkeypatch.setattr(os, "fsync", damage_after_sync)
    monkeypatch.setattr(os, "replace", damage_after_replace)
    with pytest.raises(IntegrityError):
        _verify(root, pending)
    if stage == "temp":
        assert not installs
        assert root.path.read_bytes() == DATA
        assert temp.read_bytes() == b"X" * len(DATA)
    else:
        assert installs == [KEY]
        assert root.path.read_bytes() == b"X" * len(DATA)


@pytest.mark.parametrize("stage", ["temp", "canonical", "shard", "root"])
def test_sync_failure_has_no_receipt_or_cleanup(root: _Root, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    sync = os.fsync
    failure = OSError(errno.EIO, "sync failure")

    def fail(fd: int) -> None:
        path = {"temp": temp, "canonical": root.path, "shard": root.path.parent, "root": root.binding.root}[stage]
        if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            raise failure
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(files.PayloadUnavailableError) as refused:
        _verify(root, pending)
    assert refused.value.__cause__ is failure
    assert refused.value.observation is None
    if stage == "temp":
        assert temp.read_bytes() == DATA and not root.path.exists()
    else:
        assert root.path.read_bytes() == DATA


def test_exact_bound_temp_is_exclusive(root: _Root) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    temp.parent.mkdir(mode=0o700)
    temp.write_bytes(b"wrong")
    with pytest.raises(files.PayloadUnavailableError) as failure:
        _verify(root, pending)
    assert isinstance(failure.value.__cause__, FileExistsError)
    assert temp.read_bytes() == b"wrong" and not root.path.exists()
    assert list(temp.parent.iterdir()) == [temp]


@pytest.mark.parametrize("stage", ["adopt", "hit", "install", "held"])
@pytest.mark.parametrize("kind", ["corrupt", "symlink", "fifo", "directory", "hardlink", "shard-link", "writable-shard"])
def test_wrong_types_and_mismatches_are_never_replaced_or_returned(root: _Root, stage: str, kind: str) -> None:
    outside = root.binding.root.parent / "outside"
    outside.mkdir(mode=0o700)
    (outside / KEY).write_bytes(DATA)
    path = root.path
    if kind == "shard-link":
        path.parent.symlink_to(outside, target_is_directory=True)
    else:
        path.parent.mkdir(mode=0o700)
        if kind == "corrupt":
            path.write_bytes(b"bad")
        elif kind == "symlink":
            path.symlink_to(outside / KEY)
        elif kind == "fifo":
            os.mkfifo(path)
        elif kind == "directory":
            path.mkdir()
        elif kind == "hardlink":
            path.hardlink_to(outside / KEY)
        else:
            path.write_bytes(DATA)
            path.parent.chmod(0o777)
    inode = path.lstat()
    expected = {
        "corrupt": "differs from the acquired digest",
        "symlink": "Unexpected payload entry type",
        "shard-link": "Unexpected payload entry type",
        "writable-shard": "private payload directory",
    }.get(kind, "single regular payload file")
    with pytest.raises(IntegrityError, match=expected):
        if stage == "held":
            files.read_held(root.binding, _held(), policy=LOCAL)
        else:
            _verify(root, root.pending(receipt=None if stage == "install" else "receipt", supplied=stage != "adopt"))
    assert os.path.samestat(path.lstat(), inode)
    assert (outside / KEY).read_bytes() == DATA


@pytest.mark.parametrize("case", ["wrong-member", "wrong-bytes", "not-supplied", "missing-content"])
def test_invalid_member_or_bytes_refused_before_io(root: _Root, case: str) -> None:
    pending = root.pending(receipt="receipt", supplied=case != "not-supplied")
    member = pending.members[0]
    if case == "wrong-member":
        member = replace(member, temp_id=uuid4().hex)
    content = {"wrong-bytes": b"wrong", "missing-content": None}.get(case, DATA)
    with patch.object(os, "open") as opened:
        with pytest.raises(IntegrityError if case == "wrong-bytes" else PayloadAttemptError):
            files.verify_member(root.binding, pending, member, policy=LOCAL, content=content)
        opened.assert_not_called()


@pytest.mark.parametrize("case", ["root", "identity", "alias"])
def test_verifies_bound_directory_before_using_shard(root: _Root, case: str) -> None:
    binding = root.binding
    if case == "root":
        binding = replace(binding, root_id="0" * 32)
    elif case == "identity":
        (binding.root / ".elspeth-payload-identity").write_bytes(b"broken")
    else:
        alias = binding.root.parent / "alias"
        alias.symlink_to(binding.root, target_is_directory=True)
        binding = replace(binding, root=alias)
    pending = root.pending()
    with pytest.raises(PayloadBindingError):
        files.verify_member(binding, pending, pending.members[0], policy=LOCAL, content=DATA)
    assert not root.path.parent.exists()


@pytest.mark.parametrize("max_bytes", [0, 4, len(DATA) - 1, len(DATA), len(DATA) + 1])
def test_held_bounded_reads_do_not_prefetch(root: _Root, monkeypatch: pytest.MonkeyPatch, max_bytes: int) -> None:
    root.plant()
    target = root.path.stat()
    read = os.read
    consumed = 0

    def observe(fd: int, count: int) -> bytes:
        nonlocal consumed
        if not os.path.samestat(os.fstat(fd), target):
            return read(fd, count)
        assert count + consumed <= max_bytes + 1
        chunk = read(fd, min(3, count))
        consumed += len(chunk)
        return chunk

    monkeypatch.setattr(os, "read", observe)
    assert files.read_held(root.binding, _held(), policy=LOCAL, max_bytes=max_bytes) == (None if max_bytes < len(DATA) else DATA)
    assert consumed == min(len(DATA), max_bytes + 1)


@pytest.mark.parametrize("name", [KEY[:2], KEY])
@pytest.mark.parametrize("number", [errno.ENOENT, errno.ESTALE])
@pytest.mark.parametrize("reader", ["claim", "held", "installed"])
def test_reopens_shard_and_name_after_visibility_issue(
    root: _Root, monkeypatch: pytest.MonkeyPatch, name: str, number: int, reader: str
) -> None:
    if reader != "installed":
        root.plant()
    open_fd = os.open
    attempted: list[str] = []

    def transient(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == name and root.path.exists():
            assert dir_fd is not None
            attempted.append(path)
            if len(attempted) <= 2:
                raise OSError(number, "not yet visible")
        return open_fd(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", transient)
    if reader == "held":
        assert files.read_held(root.binding, _held(), policy=SHARED) == DATA
    else:
        pending = root.pending(receipt="current" if reader == "claim" else None)
        result = files.verify_member(root.binding, pending, pending.members[0], policy=SHARED, content=DATA)
        assert result.attempt_id == pending.attempt_id
    assert attempted == [name] * 3


@pytest.mark.parametrize("name", [KEY[:2], KEY])
@pytest.mark.parametrize("number", [errno.ENOENT, errno.ESTALE])
@pytest.mark.parametrize("policy", [SHARED, LOCAL])
def test_exhausted_lookups_distinguish_visibility_from_confirmed_missing(
    root: _Root, monkeypatch: pytest.MonkeyPatch, name: str, number: int, policy: ReopenPolicy
) -> None:
    root.plant()
    open_fd = os.open
    attempts = 0
    proof = _held()

    def miss(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        nonlocal attempts
        if path == name:
            attempts += 1
            raise OSError(number, "miss")
        return open_fd(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", miss)
    confirmed = not policy.shared and number == errno.ENOENT
    with pytest.raises((files.MissingPayloadError, files.PayloadUnavailableError)) as failure:
        files.read_held(root.binding, proof, policy=policy)
    if confirmed:
        assert isinstance(failure.value, files.MissingPayloadError)
    else:
        assert isinstance(failure.value, files.PayloadUnavailableError)
    event = failure.value.observation
    assert event is not None
    assert event.kind is (files.MissKind.MISSING if confirmed else files.MissKind.VISIBILITY)
    assert event.attempt_id == proof.attempt_id
    assert event.sha256 == proof.sha256 and event.incarnation == proof.incarnation
    assert event.byte_receipt == proof.byte_receipt and event.quarantine_ids == proof.quarantine_ids
    assert event.binding == root.binding and event.temp_id is None
    assert attempts == 3


def test_reopen_budget_exhaustion_cannot_confirm_absence(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    policy = replace(LOCAL, retry_seconds=0.25, budget_seconds=0.375)

    monkeypatch.setattr(files, "sleep", waits.append)
    with pytest.raises(files.PayloadUnavailableError):
        files.read_held(root.binding, _held(), policy=policy)
    assert waits == [0.25, 0.125]


@pytest.mark.parametrize("shared", [False, True])
def test_reading_that_takes_longer_than_the_budget_does_not_end_the_lookup(
    root: _Root, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Another writer installs the same payload while a slow storage reads it. The count of reopens stays the limit."""
    policy = replace(RunPayloadPolicy.for_storage(shared=shared).reopen_policy, budget_seconds=0.5, retry_seconds=0.05 if shared else 0)
    root.plant()
    verify = files._verify_bytes
    replacements = 3
    reads: list[bytes | None] = []

    def slow(fd: int, *args: Any, **kwargs: Any) -> bytes | None:
        content = verify(fd, *args, **kwargs)
        sleep(0.3)
        if len(reads) < replacements:
            other = root.path.with_name("peer")
            other.write_bytes(DATA)
            other.replace(root.path)
        reads.append(content)
        return content

    monkeypatch.setattr(files, "_verify_bytes", slow)
    assert files.read_held(root.binding, _held(), policy=policy) == DATA
    assert len(reads) == replacements + 1
    replacements = len(reads) + 100
    with pytest.raises(files.PayloadUnavailableError):
        files.read_held(root.binding, _held(), policy=policy)
    assert len(reads) == 4 + policy.max_reopens + 1


def test_a_bounded_read_that_went_stale_before_its_bound_starts_again(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    root.plant()
    target = root.path.stat()
    read = os.read
    calls: list[int] = []

    def partial(fd: int, count: int) -> bytes:
        if os.path.samestat(target, os.fstat(fd)):
            calls.append(count)
            if len(calls) == 1:
                return read(fd, 2)
            if len(calls) == 2:
                raise OSError(errno.ESTALE, "stale during read")
        return read(fd, count)

    monkeypatch.setattr(os, "read", partial)
    # The two bytes of the first try are dropped: the second one reads the whole file under the whole bound.
    assert files.read_held(root.binding, _held(), max_bytes=len(DATA), policy=SHARED) == DATA
    assert calls[:3] == [len(DATA) + 1, len(DATA) - 1, len(DATA) + 1]


def test_a_read_that_stopped_at_its_bound_is_not_repeated_for_a_stale_handle(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    root.plant()
    target = root.path.stat()
    read, stat = os.read, os.stat
    calls: list[int] = []

    def count_reads(fd: int, count: int) -> bytes:
        if os.path.samestat(target, os.fstat(fd)):
            calls.append(count)
        return read(fd, count)

    def stale(path: Any, **options: Any) -> os.stat_result:
        if path == KEY:
            raise OSError(errno.ESTALE, "stale after the bound")
        return stat(path, **options)

    monkeypatch.setattr(os, "read", count_reads)
    monkeypatch.setattr(os, "stat", stale)
    with pytest.raises(files.PayloadUnavailableError) as refused:
        files.read_held(root.binding, _held(), max_bytes=4, policy=SHARED)
    assert refused.value.observation is None
    assert calls == [5]


@pytest.mark.parametrize("step", ["file", "shard", "root"])
def test_an_installation_that_goes_stale_during_its_sync_is_verified_and_synced_again(
    root: _Root, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    sync = os.fsync
    synced: list[str] = []

    def stale(fd: int) -> None:
        info = os.fstat(fd)
        places = {"file": root.path, "shard": root.path.parent, "root": root.binding.root}
        for name, path in places.items():
            if path.exists() and os.path.samestat(info, path.stat()) and root.path.exists():
                synced.append(name)
                if name == step and synced.count(name) == 1:
                    raise OSError(errno.ESTALE, "stale during sync")
        sync(fd)

    monkeypatch.setattr(os, "fsync", stale)
    proof = files.verify_member(root.binding, (pending := root.pending()), pending.members[0], policy=SHARED, content=DATA)
    assert files.read_held(root.binding, proof, policy=LOCAL) == DATA
    order = ["file", "shard", "root"]
    assert synced == [*order[: order.index(step) + 1], *order]


def test_repair_requires_new_committed_discrepancy_and_fresh_attempt(root: _Root) -> None:
    first = root.claim()
    proof = _verify(root, first)
    with root.db.write_connection() as conn:
        seal_on(conn, root.binding, first, verified=(proof,))
    reader = root.claim()
    root.path.rename(root.path.with_name("unavailable"))
    with pytest.raises(files.MissingPayloadError) as refused:
        files.verify_member(root.binding, reader, reader.members[0], content=DATA, policy=LOCAL)
    observed = refused.value.observation
    assert observed.kind is files.MissKind.MISSING
    assert observed.attempt_id == reader.attempt_id
    assert observed.temp_id == reader.members[0].temp_id
    assert observed.byte_receipt == proof.byte_receipt
    assert not root.path.exists() and not _temp(root, reader).exists()

    # Stand in for the caller's durable discrepancy decision, outside all byte operations.
    with root.db.write_connection() as conn:
        conn.execute(
            payload_audit_events_table.insert().values(
                event_id=observed.event_id,
                namespace=root.binding.namespace,
                sha256=KEY,
                event_kind=PayloadAuditEventKind.DISCREPANCY,
                operation_id=observed.attempt_id,
                actor_id="worker",
                recorded_at=read_landscape_decision_time(conn),
                evidence_json=json.dumps(
                    {
                        "kind": observed.kind.value,
                        "incarnation": observed.incarnation,
                        "byte_receipt": observed.byte_receipt,
                        "temp_id": observed.temp_id,
                        "quarantine_ids": observed.quarantine_ids,
                    }
                ),
            )
        )
        conn.execute(
            payload_quarantine_table.insert().values(
                original_event_id=observed.event_id,
                namespace=root.binding.namespace,
                sha256=KEY,
            )
        )
    fresh = root.claim()
    assert fresh.members[0].quarantine_ids == (observed.event_id,)
    assert fresh.members[0].temp_id != observed.temp_id
    repaired = files.repair_member(
        root.binding,
        fresh,
        fresh.members[0],
        content=DATA,
        policy=LOCAL,
        observation=observed,
        event_id=observed.event_id,
    )
    assert root.path.read_bytes() == DATA
    assert repaired.original_event_id == observed.event_id
    assert repaired.temp_id == fresh.members[0].temp_id
    assert repaired.verified.attempt_id == fresh.attempt_id
    assert repaired.verified.byte_receipt == proof.byte_receipt and repaired.verified.quarantine_ids == (observed.event_id,)
    with root.db.write_connection() as conn:
        sealed = seal_on(conn, root.binding, fresh, verified=(repaired.verified,))
        require_seal_on(conn, root.binding, sealed)


@pytest.mark.parametrize(
    "fault",
    [
        "attempt",
        "temp",
        "receipt",
        "incarnation",
        "event",
        "binding",
        "digest",
        "missing-event",
        "other-event",
        "lost-prior",
        "adoption",
    ],
)
def test_repair_refuses_stale_or_unbound_evidence_before_io(root: _Root, fault: str) -> None:
    reader = root.pending(receipt="current", links=("original",))
    with pytest.raises(files.MissingPayloadError) as refused:
        _verify(root, reader)
    observed = refused.value.observation
    event_id = observed.event_id
    links = tuple(sorted(("original", event_id)))
    binding = root.binding
    fresh = root.pending(receipt="current", links=links)
    (acquired,) = fresh.members
    content = DATA
    if fault == "attempt":
        fresh = replace(fresh, attempt_id=reader.attempt_id)
    elif fault == "temp":
        acquired = replace(acquired, temp_id=observed.temp_id)
    elif fault == "receipt":
        acquired = replace(acquired, byte_receipt="other")
    elif fault == "incarnation":
        acquired = replace(acquired, incarnation=3)
    elif fault == "event":
        event_id = uuid4().hex
    elif fault == "binding":
        binding = replace(binding, namespace="other")
    elif fault == "digest":
        content = b"other"
        acquired = replace(acquired, sha256=hashlib.sha256(content).hexdigest())
    elif fault == "missing-event":
        acquired = replace(acquired, quarantine_ids=("original",))
    elif fault == "other-event":
        acquired = replace(acquired, quarantine_ids=tuple(sorted((*links, "newer"))))
    elif fault == "lost-prior":
        acquired = replace(acquired, quarantine_ids=(event_id,))
    elif fault == "adoption":
        acquired = replace(acquired, temp_id=None)
    fresh = replace(fresh, members=(acquired,))
    with patch.object(os, "open") as opened:
        with pytest.raises(PayloadAttemptError):
            files.repair_member(binding, fresh, acquired, content=content, policy=LOCAL, observation=observed, event_id=event_id)
        opened.assert_not_called()
    assert not root.path.parent.exists()


def _not_shown(root: _Root, pending: PendingAttempt) -> files.PayloadObservation:
    with pytest.raises(files.PayloadUnavailableError) as refused:
        files.verify_member(root.binding, pending, pending.members[0], content=DATA, policy=SHARED)
    observed = refused.value.observation
    assert observed is not None and observed.kind is files.MissKind.VISIBILITY
    return observed


def test_bytes_at_hand_are_installed_again_for_a_file_that_is_not_shown(root: _Root) -> None:
    observed = _not_shown(root, root.pending(receipt="current"))
    # Another holder may have opened a quarantine since. It neither blocks nor is cleared by these bytes.
    fresh = root.pending(receipt="current", links=("other-holder",))
    verified = files.install_again(root.binding, fresh, fresh.members[0], content=DATA, observation=observed, policy=SHARED)
    assert root.path.read_bytes() == DATA
    assert (verified.attempt_id, verified.byte_receipt, verified.incarnation) == (fresh.attempt_id, "current", 2)
    assert verified.quarantine_ids == ("other-holder",)


@pytest.mark.parametrize("fault", ["attempt", "temp", "receipt", "incarnation", "binding", "digest", "adoption", "missing"])
def test_installing_again_refuses_stale_or_unbound_evidence_before_io(root: _Root, fault: str) -> None:
    reader = root.pending(receipt="current")
    observed = _not_shown(root, reader)
    binding, content = root.binding, DATA
    fresh = root.pending(receipt="current")
    (acquired,) = fresh.members
    if fault == "attempt":
        fresh = replace(fresh, attempt_id=reader.attempt_id)
    elif fault == "temp":
        acquired = replace(acquired, temp_id=observed.temp_id)
    elif fault == "receipt":
        acquired = replace(acquired, byte_receipt="other")
    elif fault == "incarnation":
        acquired = replace(acquired, incarnation=3)
    elif fault == "binding":
        binding = replace(binding, namespace="other")
    elif fault == "digest":
        content = b"other"
        acquired = replace(acquired, sha256=hashlib.sha256(content).hexdigest())
    elif fault == "adoption":
        acquired = replace(acquired, temp_id=None)
    elif fault == "missing":
        # A confirmed absence takes the repair route, which records the repair.
        observed = replace(observed, kind=files.MissKind.MISSING)
    fresh = replace(fresh, members=(acquired,))
    with patch.object(os, "open") as opened:
        with pytest.raises(PayloadAttemptError):
            files.install_again(binding, fresh, acquired, content=content, observation=observed, policy=SHARED)
        opened.assert_not_called()
    assert not root.path.parent.exists()


def test_repair_refuses_a_file_that_is_only_not_shown(root: _Root) -> None:
    observed = _not_shown(root, root.pending(receipt="current"))
    fresh = root.pending(receipt="current", links=(observed.event_id,))
    with patch.object(os, "open") as opened:
        with pytest.raises(PayloadAttemptError):
            files.repair_member(
                root.binding, fresh, fresh.members[0], content=DATA, observation=observed, event_id=observed.event_id, policy=SHARED
            )
        opened.assert_not_called()


@pytest.mark.parametrize("boundary", ["temp-read", "installed-sync", "shard-sync", "root-sync"])
def test_file_change_after_readback_prevents_evidence(root: _Root, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    root.plant()
    original_read, original_sync = os.read, os.fsync
    changed: list[Path] = []

    def swap_after_read(fd: int, count: int) -> bytes:
        data = original_read(fd, count)
        if boundary == "temp-read" and not data and temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
            temp.write_bytes(b"changed")
            changed.append(temp)
        return data

    def swap_after_sync(fd: int) -> None:
        original_sync(fd)
        if boundary == "temp-read":
            return
        target = {"installed-sync": root.path, "shard-sync": root.path.parent, "root-sync": root.binding.root}[boundary]
        if os.path.samestat(os.fstat(fd), target.stat()):
            root.path.write_bytes(b"changed")
            changed.append(root.path)

    monkeypatch.setattr(os, "read", swap_after_read)
    monkeypatch.setattr(os, "fsync", swap_after_sync)
    with pytest.raises(IntegrityError):
        _verify(root, pending)
    if boundary == "temp-read":
        assert changed == [temp]
        assert root.path.read_bytes() == DATA
    else:
        assert changed == [root.path]


@pytest.mark.parametrize("entry", ["regular", "symlink"])
def test_canonical_change_during_write_is_not_overwritten(root: _Root, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    pending = root.pending()
    outside = root.binding.root.parent / "outside"
    outside.write_bytes(b"other")
    temp = _temp(root, pending)
    original_sync = os.fsync

    def plant_during_write(fd: int) -> None:
        original_sync(fd)
        if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
            if entry == "regular":
                root.path.write_bytes(b"other")
            else:
                root.path.symlink_to(outside)

    monkeypatch.setattr(os, "fsync", plant_during_write)
    with pytest.raises(IntegrityError):
        _verify(root, pending)
    assert root.path.read_bytes() == b"other" and outside.read_bytes() == b"other"
    assert root.path.is_symlink() is (entry == "symlink")


def test_directory_rebound_during_preparation_cannot_receive_a_receipt(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    moved = root.binding.root.with_name("moved")
    original_sync = os.fsync

    def move_root(fd: int) -> None:
        original_sync(fd)
        if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
            root.binding.root.rename(moved)
            root.binding.root.mkdir(mode=0o700)

    monkeypatch.setattr(os, "fsync", move_root)
    with pytest.raises(PayloadBindingError):
        _verify(root, pending)
    assert not root.path.exists()
    assert not (moved / KEY[:2] / KEY).exists()
    assert (moved / KEY[:2] / temp.name).read_bytes() == DATA


def test_identical_late_install_can_only_publish_verified_bytes(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    late, current = root.claim(), root.claim()
    waiting, resume = Event(), Event()
    held_temp = _temp(root, late)
    rename = os.replace

    def pause_before_install(src: str, dst: str, **kwargs: Any) -> None:
        if src == held_temp.name:
            waiting.set()
            assert resume.wait(10)
        rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", pause_before_install)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(_verify, root, late)
        try:
            assert waiting.wait(5)
            other = _verify(root, current)
            with root.db.write_connection() as conn:
                seal_on(conn, root.binding, current, verified=(other,))
            assert root.path.read_bytes() == DATA
        finally:
            resume.set()
        proof = work.result()
    assert root.path.read_bytes() == DATA
    with root.db.write_connection() as conn:
        sealed = seal_on(conn, root.binding, late, verified=(proof,))
    assert sealed.members[0].byte_receipt == other.byte_receipt


@pytest.mark.parametrize("value", [-1, True, 1.2])
def test_invalid_bound_precedes_io(root: _Root, value: Any) -> None:
    with patch.object(os, "open") as opened:
        with pytest.raises(ValueError):
            files.read_held(root.binding, _held(), policy=LOCAL, max_bytes=value)
        opened.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("shared", 1),
        ("max_reopens", True),
        ("max_reopens", 0),
        ("budget_seconds", float("inf")),
        ("retry_seconds", float("nan")),
        ("retry_seconds", -1),
        ("budget_seconds", 10**400),
    ],
)
def test_reopen_policy_refuses_invalid_values(key: str, value: Any) -> None:
    with pytest.raises(ValueError):
        replace(LOCAL, **{key: value})


@pytest.mark.parametrize("data", [b"", b"large" * 20000], ids=["empty", "multichunk"])
def test_exact_bound_round_trip(root: _Root, data: bytes) -> None:
    key = hashlib.sha256(data).hexdigest()
    pending = root.pending()
    member = replace(pending.members[0], sha256=key)
    pending = replace(pending, members=(member,))
    proof = files.verify_member(root.binding, pending, member, policy=LOCAL, content=data)
    assert files.read_held(root.binding, proof, max_bytes=len(data), policy=LOCAL) == data
    if data:
        assert files.read_held(root.binding, proof, max_bytes=len(data) - 1, policy=LOCAL) is None


@pytest.mark.parametrize("competing", [DATA, b"other"])
def test_competing_replacement_during_sync_requires_fresh_readback(root: _Root, monkeypatch: pytest.MonkeyPatch, competing: bytes) -> None:
    sync = os.fsync
    synced: list[os.stat_result] = []

    def swap_once(fd: int) -> None:
        sync(fd)
        if root.path.exists() and os.path.samestat(os.fstat(fd), root.path.stat()):
            synced.append(os.fstat(fd))
            if len(synced) == 1:
                other = root.path.with_name("peer")
                other.write_bytes(competing)
                other.replace(root.path)

    monkeypatch.setattr(os, "fsync", swap_once)
    if competing == DATA:
        proof = _verify(root, root.pending())
        assert proof.sha256 == KEY and len(synced) == 2
        assert os.path.samestat(synced[1], root.path.stat())
    else:
        with pytest.raises(IntegrityError):
            _verify(root, root.pending())
        assert len(synced) == 1
    assert not os.path.samestat(synced[0], root.path.stat())


@pytest.mark.parametrize("limit", ["within", "slow", "count"])
def test_four_writers_reverify_each_replacement_within_runtime_budget(root: _Root, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """Every replacement is verified again, until the count of reopens ends it.

    The budget counts pauses only. In the slow case each verification takes longer than the
    whole budget, and every replacement is still verified again and accepted.
    """
    policy = RunPayloadPolicy().reopen_policy
    if limit == "slow":
        policy = replace(policy, budget_seconds=0.05)
    pending = root.claim()
    competing = policy.max_reopens + 1 if limit == "count" else 3
    assert competing <= policy.max_reopens or limit == "count"
    sync = os.fsync
    synced: list[os.stat_result] = []

    def install_peer(fd: int) -> None:
        sync(fd)
        if root.path.exists() and os.path.samestat(os.fstat(fd), root.path.stat()):
            synced.append(os.fstat(fd))
            if limit == "slow":
                sleep(policy.budget_seconds * 2)
            if len(synced) <= competing:
                other = root.path.with_name("peer")
                other.write_bytes(DATA)
                other.replace(root.path)

    monkeypatch.setattr(os, "fsync", install_peer)
    if limit in ("within", "slow"):
        proof = files.verify_member(root.binding, pending, pending.members[0], content=DATA, policy=policy)
        assert len(synced) == competing + 1
        assert os.path.samestat(synced[-1], root.path.stat())
        with root.db.write_connection() as conn:
            seal_on(conn, root.binding, pending, verified=(proof,))
    else:
        with pytest.raises(files.PayloadUnavailableError, match="Cannot verify the installed payload") as refusal:
            files.verify_member(root.binding, pending, pending.members[0], content=DATA, policy=policy)
        assert refusal.value.observation is None
        assert len(synced) == competing
        assert not os.path.samestat(synced[-1], root.path.stat())


@pytest.mark.parametrize("where", ["orphan", "postinstall", "held", "bounded"])
@pytest.mark.parametrize("competing", [DATA, b"other"])
def test_concurrent_rename_requires_verified_replacement(
    root: _Root, monkeypatch: pytest.MonkeyPatch, where: str, competing: bytes
) -> None:
    pending = root.pending()
    if where != "postinstall":
        root.plant()
    original_open, original_read = os.open, os.read
    replaced: list[os.stat_result] = []
    consumed: list[bytes] = []

    def install_peer(fd: int) -> None:
        replaced.append(os.fstat(fd))
        other = root.path.with_name("peer")
        other.write_bytes(competing)
        other.replace(root.path)

    def race_open(name: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = original_open(name, flags, mode, dir_fd=dir_fd)
        if where == "postinstall" and name == KEY and not replaced:
            install_peer(fd)
        return fd

    def race_read(fd: int, count: int) -> bytes:
        chunk = original_read(fd, count)
        if where != "postinstall" and root.path.exists() and os.path.samestat(os.fstat(fd), root.path.stat()):
            consumed.append(chunk)
            if chunk and not replaced:
                install_peer(fd)
        return chunk

    monkeypatch.setattr(os, "open", race_open)
    monkeypatch.setattr(os, "read", race_read)
    if where == "bounded":
        with pytest.raises(files.PayloadUnavailableError, match="replaced during held read"):
            files.read_held(root.binding, _held(), policy=LOCAL, max_bytes=len(DATA) - 1)
        assert consumed == [DATA]
    elif where == "held":
        if competing == DATA:
            assert files.read_held(root.binding, _held(), policy=LOCAL) == DATA
            assert b"".join(consumed) == DATA * 2
        else:
            with pytest.raises(IntegrityError, match="differs from the acquired digest"):
                files.read_held(root.binding, _held(), policy=LOCAL)
    elif competing == DATA:
        assert _verify(root, pending).sha256 == KEY
    else:
        with pytest.raises(IntegrityError, match="differs from the acquired digest"):
            _verify(root, pending)
        assert root.path.read_bytes() == competing
    assert len(replaced) == 1


def test_replaced_open_descriptor_must_still_match_before_retry(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    root.plant(b"corrupt")
    pending = root.pending()
    original_open = os.open
    replaced: list[os.stat_result] = []

    def replace_at_open(name: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = original_open(name, flags, mode, dir_fd=dir_fd)
        if name == KEY and not replaced:
            other = root.path.with_name("peer")
            other.write_bytes(DATA)
            other.replace(root.path)
            replaced.append(os.fstat(fd))
        return fd

    monkeypatch.setattr(os, "open", replace_at_open)
    with pytest.raises(IntegrityError, match="differs from the acquired digest"):
        _verify(root, pending)
    assert len(replaced) == 1 and replaced[0].st_nlink == 0
    assert root.path.read_bytes() == DATA and _temp(root, pending).read_bytes() == DATA


def test_preinstall_descriptor_error_cannot_be_treated_as_an_absent_name(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    root.plant(b"corrupt")
    original = root.path.stat()
    fstat = os.fstat
    failures: list[int] = []

    def fail_once(fd: int) -> os.stat_result:
        info = fstat(fd)
        if not failures and os.path.samestat(original, info):
            failures.append(fd)
            raise FileNotFoundError(errno.ENOENT, "descriptor unavailable")
        return info

    monkeypatch.setattr(os, "fstat", fail_once)
    with pytest.raises(IntegrityError, match="differs from the acquired digest"):
        _verify(root, root.pending())
    assert len(failures) == 1
    assert os.path.samestat(original, root.path.stat())
    assert root.path.read_bytes() == b"corrupt"


@pytest.mark.parametrize("limit", ["count", "deadline"])
def test_rename_retries_share_one_budget_across_precheck_and_install(root: _Root, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    pending = root.pending()
    root.plant()
    read, sync = os.read, os.fsync
    waits: list[float] = []
    swaps: list[str] = []

    def install_peer(stage: str) -> None:
        other = root.path.with_name("peer")
        other.write_bytes(DATA)
        other.replace(root.path)
        swaps.append(stage)

    def swap_precheck(fd: int, count: int) -> bytes:
        chunk = read(fd, count)
        if not chunk and not swaps and os.path.samestat(os.fstat(fd), root.path.stat()):
            install_peer("precheck")
        return chunk

    def swap_installed(fd: int) -> None:
        sync(fd)
        if swaps == ["precheck"] and os.path.samestat(os.fstat(fd), root.path.stat()):
            install_peer("installed")

    monkeypatch.setattr(files, "sleep", waits.append)
    monkeypatch.setattr(os, "read", swap_precheck)
    monkeypatch.setattr(os, "fsync", swap_installed)
    policy = replace(LOCAL, max_reopens=1) if limit == "count" else replace(LOCAL, retry_seconds=0.25, budget_seconds=0.375)
    with pytest.raises(files.PayloadUnavailableError, match="Cannot verify the installed payload") as failure:
        files.verify_member(root.binding, pending, pending.members[0], content=DATA, policy=policy)
    assert swaps == ["precheck", "installed"]
    assert failure.value.observation is None
    assert waits == ([] if limit == "count" else [0.25, 0.125])


def test_replaced_temp_inode_refuses_even_matching_content(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    pending = root.pending()
    temp = _temp(root, pending)
    sync = os.fsync

    def swap(fd: int) -> None:
        sync(fd)
        if temp.exists() and os.path.samestat(os.fstat(fd), temp.stat()):
            other = temp.with_name("replacement")
            other.write_bytes(DATA)
            other.replace(temp)

    monkeypatch.setattr(os, "fsync", swap)
    with pytest.raises(files.PayloadUnavailableError, match="replaced during open"):
        _verify(root, pending)
    assert not root.path.exists() and temp.read_bytes() == DATA


def test_postinstall_shared_miss_is_transient_without_a_receipt(root: _Root, monkeypatch: pytest.MonkeyPatch) -> None:
    pending = root.pending()
    open_fd = os.open

    def hide_installed(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == KEY and root.path.exists():
            raise FileNotFoundError(errno.ENOENT, "visibility delay")
        return open_fd(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", hide_installed)
    with pytest.raises(files.PayloadUnavailableError) as refused:
        files.verify_member(root.binding, pending, pending.members[0], policy=SHARED, content=DATA)
    assert refused.value.observation is None
    assert root.path.read_bytes() == DATA
