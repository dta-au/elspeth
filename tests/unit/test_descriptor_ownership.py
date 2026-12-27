"""Failures during descriptor acquisition and transfer must leave no handle open."""

import os
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.core.audit_export_content_store import FilesystemAuditExportContentStore
from elspeth.plugins.sinks import _audit_export_bundle_effects as bundle
from elspeth.web.blobs.service import _open_custody_content, _open_stable_custody_root
from tests.unit.core.test_audit_export_content_store import _store_settings


@pytest.mark.parametrize("owner", ["content", "csv", "custody", "blob"])
@pytest.mark.parametrize("close_error", [False, True])
def test_failed_first_fstat_releases_descriptor_and_keeps_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, close_error: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    store = FilesystemAuditExportContentStore(_store_settings(Path(".elspeth/audit-export-content-store/test")))
    blob = tmp_path / "content"
    blob.touch()
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    spool = bundle._RecordSpool("run.csv", StringIO(), {"run_id"})
    storage = bundle._BundleStorageAdmission(tmp_path, 0)
    original = OSError("identity read failed")
    real_close = os.close
    failed_fd: int | None = None

    def fail_read(fd: int) -> None:
        nonlocal failed_fd
        failed_fd = fd
        raise original

    def close(fd: int) -> None:
        real_close(fd)
        if close_error and fd == failed_fd:
            raise OSError("secondary close failure")

    try:
        before = len(os.listdir("/proc/self/fd"))
        with monkeypatch.context() as patch, pytest.raises(OSError) as caught:
            patch.setattr(os, "fstat", fail_read)
            patch.setattr(os, "close", close)
            if owner == "content":
                store._open_root()
            elif owner == "csv":
                bundle._write_csv_file_at(directory, "run.csv", spool, [], storage)
            elif owner == "custody":
                _open_stable_custody_root(tmp_path)
            else:
                with _open_custody_content(blob, blob_id="blob", session_fd=directory):
                    pytest.fail("accepted an unchecked file")
        assert caught.value is original
        assert len(os.listdir("/proc/self/fd")) == before
    finally:
        real_close(directory)


def test_failed_spool_rewind_releases_output(tmp_path: Path) -> None:
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        before = len(os.listdir("/proc/self/fd"))
        source = BytesIO(b"data")
        with patch.object(source, "seek", side_effect=OSError("rewind failed")), pytest.raises(OSError, match="rewind failed"):
            bundle._write_spooled_file_at(directory, "data", source, [], bundle._BundleStorageAdmission(tmp_path, 0))
        assert len(os.listdir("/proc/self/fd")) == before
    finally:
        os.close(directory)


def test_failed_parent_close_releases_child_without_retrying_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = FilesystemAuditExportContentStore(_store_settings(Path(".elspeth/audit-export-content-store/test")))
    original = OSError("parent close failed")
    real_close = os.close
    closed: list[int] = []

    def fail_close(fd: int) -> None:
        real_close(fd)
        closed.append(fd)
        if len(closed) == 1:
            raise original
        raise OSError("secondary close failure")

    before = len(os.listdir("/proc/self/fd"))
    with patch.object(os, "close", fail_close), pytest.raises(OSError) as caught:
        store._open_root()
    assert caught.value is original
    assert len(closed) == 2
    assert len(os.listdir("/proc/self/fd")) == before


def test_failed_store_sync_releases_both_directories_even_if_close_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = _store_settings(Path(".elspeth/audit-export-content-store/test"))
    original = OSError("sync failed")
    real_close = os.close
    syncing: int | None = None

    def fail_sync(fd: int) -> None:
        nonlocal syncing
        syncing = fd
        raise original

    def close(fd: int) -> None:
        real_close(fd)
        if fd == syncing:
            raise OSError("secondary close failure")

    before = len(os.listdir("/proc/self/fd"))
    with patch.object(os, "fsync", fail_sync), patch.object(os, "close", close), pytest.raises(OSError) as caught:
        FilesystemAuditExportContentStore(settings)
    assert caught.value is original
    assert len(os.listdir("/proc/self/fd")) == before


def test_failed_area_open_releases_namespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = FilesystemAuditExportContentStore(_store_settings(Path(".elspeth/audit-export-content-store/test")))
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(FileNotFoundError):
        store._open_area("absent")
    assert len(os.listdir("/proc/self/fd")) == before
