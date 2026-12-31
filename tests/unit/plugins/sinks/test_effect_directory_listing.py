"""An unreadable staging directory must not look empty to the operator."""

import logging
import os
from pathlib import Path

import pytest

from elspeth.plugins.sinks._local_file_effects import local_file_storage_bytes
from elspeth.plugins.sinks._remote_object_effects import cleanup_stale_remote_spool_building_files


@pytest.mark.parametrize("case", ["remote", "local", "stage_only"])
def test_failed_listing_warns_once_and_keeps_known_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    target = tmp_path / "rows.csv"
    if case != "stage_only":
        target.write_bytes(b"abc")
    known = 0 if case == "stage_only" else 3
    (tmp_path / ".rows.csv.elspeth-1.stage").write_bytes(b"staged")
    assert local_file_storage_bytes(target) == known + 6

    def denied(path: object) -> None:
        raise PermissionError("listing denied")

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(os, "scandir", denied)
        if case == "remote":
            assert cleanup_stale_remote_spool_building_files(tmp_path) == 0
        else:
            assert local_file_storage_bytes(target) == known
    (warning,) = caplog.messages
    assert str(tmp_path) in warning and "listing denied" in warning
    assert ("cleanup" if case == "remote" else "incomplete") in warning.lower()


def test_a_folder_that_is_not_there_yet_is_empty_without_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    missing = tmp_path / "not-yet"
    with caplog.at_level(logging.WARNING):
        assert local_file_storage_bytes(missing / "rows.csv") == 0
        assert cleanup_stale_remote_spool_building_files(missing) == 0
    assert caplog.messages == []
