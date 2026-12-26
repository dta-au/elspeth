"""What a plugin gets for a file that storage has not shown yet, and how a stale handle is read again."""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

import pytest

from elspeth.contracts.errors import PluginRetryableError
from elspeth.contracts.payload_policy import ReopenPolicy, RunPayloadPolicy
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.payload_ledger import files, inline
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.unit.core.landscape.test_call_payload_publication import _Run, _run

_CONTENT = b"registered bytes"
_DIGEST = sha256(_CONTENT).hexdigest()
_NOT_SHOWN = "has not shown this file yet"


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "sleep", lambda _: None)


def _shared(run: _Run) -> RunPayloadStore:
    """A second worker of the same RUN on shared storage. It holds nothing yet."""
    return RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token, policy=RunPayloadPolicy.for_storage(shared=True))


def _registered(store: RunPayloadStore) -> None:
    """Commit the claims of this process, as another server's are when its file is late here."""
    inline.settle_naming(store._ledger, [_DIGEST], deadline=monotonic() + 10)


def _file(root: Path, digest: str) -> Path:
    return root / "payloads" / digest[:2] / digest


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("method", ["retrieve", "retrieve_bounded", "exists"])
def test_the_plugin_port_reports_a_late_file_as_a_row_error_and_reads_it_later(tmp_path: Path, held: bool, method: str) -> None:
    calls: dict[str, Callable[[PluginPayloadStore], object]] = {
        "retrieve": lambda port: port.retrieve(_DIGEST),
        "retrieve_bounded": lambda port: port.retrieve_bounded(_DIGEST, max_bytes=1024),
        "exists": lambda port: port.exists(_DIGEST),
    }
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        assert run.store.store(_CONTENT) == _DIGEST
        store = _shared(run)
        port = PluginPayloadStore(store)
        if held:
            assert port.retrieve(_DIGEST) == _CONTENT
        _registered(store)
        path = _file(tmp_path, _DIGEST)
        hidden = path.with_name("not-shown-yet")
        path.rename(hidden)
        with pytest.raises(PluginRetryableError, match=_NOT_SHOWN) as refused:
            calls[method](port)
        # The same call would only wait again, so the engine does not repeat it.
        assert refused.value.retryable is False
        assert not isinstance(refused.value, PayloadNotFoundError)
        hidden.rename(path)
        assert calls[method](port) == (True if method == "exists" else _CONTENT)


def test_the_plugin_port_keeps_a_storage_failure_without_a_lookup_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        port = PluginPayloadStore(_shared(run))
        assert port.retrieve(_DIGEST) == _CONTENT

        def fail(fd: int, count: int) -> bytes:
            raise OSError(errno.EIO, "injected")

        monkeypatch.setattr(os, "read", fail)
        with pytest.raises(files.PayloadUnavailableError) as refused:
            port.retrieve(_DIGEST)
        assert refused.value.observation is None


@pytest.mark.parametrize("step", ["read", "stat"])
@pytest.mark.parametrize("max_bytes", [None, 1024])
def test_a_stale_handle_is_looked_up_again_from_the_first_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, max_bytes: int | None
) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        store = _shared(run)
        store.hold_registered(_DIGEST)
        target = _file(tmp_path, _DIGEST).stat()
        read, stat = os.read, os.stat
        seen: list[str] = []

        def stale_read(fd: int, count: int) -> bytes:
            if step == "read" and os.path.samestat(target, os.fstat(fd)):
                seen.append("read")
                if len(seen) == 1:
                    return read(fd, 4)
                if len(seen) == 2:
                    raise OSError(errno.ESTALE, "stale during read")
            return read(fd, count)

        def stale_stat(path: Any, **options: Any) -> os.stat_result:
            if step == "stat" and path == _DIGEST and not seen:
                seen.append("stat")
                raise OSError(errno.ESTALE, "stale after read")
            return stat(path, **options)

        monkeypatch.setattr(os, "read", stale_read)
        monkeypatch.setattr(os, "stat", stale_stat)
        content = store.retrieve(_DIGEST) if max_bytes is None else store.retrieve_bounded(_DIGEST, max_bytes=max_bytes)
        assert content == _CONTENT
        assert seen


def test_a_file_that_goes_away_after_a_stale_read_is_late_and_not_missing_on_local_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale handle shows that the storage is shared, whatever the setting says."""
    policy = ReopenPolicy(shared=False, max_reopens=2, retry_seconds=0, budget_seconds=1)
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        store = _shared(run)
        (member,) = store._ledger.adopt(_DIGEST, deadline=monotonic() + 10).members
        path = _file(tmp_path, _DIGEST)
        target = path.stat()
        read = os.read

        def stale(fd: int, count: int) -> bytes:
            if path.exists() and os.path.samestat(target, os.fstat(fd)):
                path.rename(path.with_name("gone"))
                raise OSError(errno.ESTALE, "stale during read")
            return read(fd, count)

        monkeypatch.setattr(os, "read", stale)
        with pytest.raises(files.PayloadUnavailableError) as refused:
            files.read_held(store.binding, member, policy=policy)
        assert refused.value.observation is not None
        assert refused.value.observation.kind is files.MissKind.VISIBILITY


def test_a_handle_that_stays_stale_ends_as_not_shown_yet_inside_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = ReopenPolicy(shared=True, max_reopens=2, retry_seconds=0, budget_seconds=1)
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        store = _shared(run)
        (member,) = store._ledger.adopt(_DIGEST, deadline=monotonic() + 10).members
        target = _file(tmp_path, _DIGEST).stat()
        read = os.read
        attempts: list[int] = []

        def stale(fd: int, count: int) -> bytes:
            if os.path.samestat(target, os.fstat(fd)):
                attempts.append(count)
                raise OSError(errno.ESTALE, "stale during read")
            return read(fd, count)

        monkeypatch.setattr(os, "read", stale)
        with pytest.raises(files.PayloadUnavailableError) as refused:
            files.read_held(store.binding, member, policy=policy)
        assert refused.value.observation is not None
        assert refused.value.observation.kind is files.MissKind.VISIBILITY
        assert len(attempts) == policy.max_reopens + 1
