"""SQLite reads during a synchronous, externally locked deployment inspection.

SQLite can create WAL sidecars even with mode=ro. Only the deployment lock
can establish that a writable directory contains a static database. Never
ignore a WAL. It may contain the only copy of a committed transaction.
"""

from __future__ import annotations

import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_static_files: ContextVar[set[Path] | None] = ContextVar("static_sqlite_inspection", default=None)


@contextmanager
def inspect_locked_files(files: tuple[Path, ...], *, restore: bool = False) -> Iterator[None]:
    """Scope static reads to enrolled files through the last connection close."""
    static: set[Path] = set()
    for path in files:
        if not path.is_file() or path.is_symlink():
            raise ValueError("Expected an existing SQLite database for inspection")
        if _has_wal_frames(path):
            if not restore:
                raise ValueError("SQLite preview requires a checkpointed database")
            # Restore must inspect the current authority, including committed
            # frames. Leave it on the ordinary WAL-aware reader.
            continue
        static.add(path)
    token = _static_files.set(static)
    try:
        yield
    finally:
        static.clear()  # invalidate any context copied while the lock was held
        _static_files.reset(token)


def _sidecar_size(path: Path, suffix: str) -> int | None:
    try:
        info = Path(f"{path}{suffix}").lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Unexpected SQLite sidecar type")
    return info.st_size


def _has_wal_frames(path: Path) -> bool:
    """Under the exclusive deployment lock an empty WAL holds no committed data."""
    wal = _sidecar_size(path, "-wal")
    shm = _sidecar_size(path, "-shm")
    if _sidecar_size(path, "-journal") is not None or (wal is None) != (shm is None):
        raise ValueError("Incomplete SQLite shutdown")
    return wal is not None and wal > 0


def static_sqlite_read(path: Path) -> bool:
    """Use only when opening a read-only connection inside the inspection."""
    static = _static_files.get()
    if not static or path.resolve() not in static:
        return False
    if _has_wal_frames(path):
        raise ValueError("Unexpected WAL data during offline inspection")
    return True
