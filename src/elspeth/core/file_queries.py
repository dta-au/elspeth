"""Ask whether a file is there, without taking a failed query for "no"."""

import os
from pathlib import Path


def stat_if_present(path: Path) -> os.stat_result | None:
    """Return the status of ``path``, or None when nothing is there.

    ``Path.exists`` answers False for every OSError. Here an error that is not
    "not found", such as an I/O error or a refused access, goes to the caller.
    That includes a parent which is a file: nothing is there, but no file can
    be made there either.
    """
    try:
        return os.stat(path)
    except FileNotFoundError:
        return None


def lstat_if_present(path: Path, *, directory_fd: int | None = None) -> os.stat_result | None:
    """Inspect the entry itself, using its basename inside a pinned directory."""
    try:
        return os.stat(path if directory_fd is None else path.name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
