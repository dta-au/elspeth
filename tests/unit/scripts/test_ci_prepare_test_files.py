"""The folder for the test files of a CI job obeys the umask, whatever the folder above it says."""

from __future__ import annotations

import errno
import os
import stat
import struct
from collections.abc import Iterator
from pathlib import Path

import pytest
from scripts import ci_prepare_test_files

_NO_ID = 0xFFFFFFFF
# Version 2, then owner rwx, group rwx, others r-x: what `setfacl -d -m g::rwx` stores.
_GROUP_WRITABLE = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, rights, _NO_ID) for tag, rights in ((1, 7), (4, 7), (32, 5)))


@pytest.fixture(autouse=True)
def _umask() -> Iterator[None]:
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.fixture
def parent(tmp_path: Path) -> Path:
    """A folder with a default ACL, like the work folder of a runner."""
    folder = tmp_path / "work"
    folder.mkdir()
    try:
        os.setxattr(folder, ci_prepare_test_files.DEFAULT_ACL, _GROUP_WRITABLE)
    except OSError as exc:
        if exc.errno != errno.ENOTSUP:
            raise
        pytest.skip("this file system has no POSIX ACLs")
    assert _mode_of_new(folder / "plain") == 0o775, "the default ACL must override the umask"
    return folder


def _mode_of_new(folder: Path) -> int:
    folder.mkdir()
    return stat.S_IMODE(folder.stat().st_mode)


def test_a_folder_below_a_default_acl_obeys_the_umask_again(parent: Path) -> None:
    folder = parent / "test-files"

    said = ci_prepare_test_files.prepare(folder)

    assert said == f"{folder}: new folder, took the default ACL from it; the umask applies"
    assert list(folder.iterdir()) == []
    assert _mode_of_new(folder / "run") == 0o755
    assert _mode_of_new(folder / "run" / "payloads") == 0o755
    assert os.getxattr(parent, ci_prepare_test_files.DEFAULT_ACL) == _GROUP_WRITABLE, "only the test folder changes"


def test_files_of_an_earlier_run_are_removed(tmp_path: Path) -> None:
    folder = tmp_path / "test-files"
    (folder / "run").mkdir(parents=True)
    (folder / "run" / "left").write_text("left")

    said = ci_prepare_test_files.prepare(folder)

    assert said == f"{folder}: replaced an earlier folder, it had no default ACL; the umask applies"
    assert list(folder.iterdir()) == []
    assert list(tmp_path.iterdir()) == [folder]


def test_a_folder_that_still_ignores_the_umask_stops_the_job(parent: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "removexattr", lambda *_args: None)

    with pytest.raises(SystemExit, match="has mode 0775 under umask 0022, expected 0755"):
        ci_prepare_test_files.prepare(parent / "test-files")
