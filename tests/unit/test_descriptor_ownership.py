"""A failed first identity read must leave no file or directory open."""

import os
from io import StringIO
from pathlib import Path

import pytest

from elspeth.core.audit_export_content_store import FilesystemAuditExportContentStore
from elspeth.plugins.sinks import _audit_export_bundle_effects as bundle
from elspeth.web.blobs.service import _open_stable_custody_root
from tests.unit.core.test_audit_export_content_store import _store_settings


@pytest.mark.parametrize("owner", ["content", "csv", "custody"])
@pytest.mark.parametrize("close_error", [False, True])
def test_failed_first_fstat_releases_descriptor_and_keeps_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, close_error: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    store = FilesystemAuditExportContentStore(_store_settings(Path(".elspeth/audit-export-content-store/test")))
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
            else:
                _open_stable_custody_root(tmp_path)
        assert caught.value is original
        assert len(os.listdir("/proc/self/fd")) == before
    finally:
        real_close(directory)
